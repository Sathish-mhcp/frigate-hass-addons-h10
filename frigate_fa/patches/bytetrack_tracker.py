# Copyright (c) 2026 mikehailodev
# SPDX-License-Identifier: MIT
#
# ByteTrack (Zhang et al., ECCV 2022; reference implementation MIT licensed)
# packaged as a drop-in replacement for ``norfair.tracker.Tracker`` inside
# Frigate's NorfairTracker. It exposes the small part of the Norfair API that
# frigate/track/norfair_tracker.py uses:
#
#   tracker.update(detections=[norfair Detection], coord_transformations=None)
#       -> list of tracked objects with .global_id .estimate .estimate_velocity
#          .last_detection .past_detections .hit_counter
#   tracker.tracked_objects   (assignable list; Frigate clears it on disable)
#
# Installed to <frigate>/frigate/track/bytetrack_tracker.py at build time by
# fullframe_bytetrack_patch.py.

import itertools
from collections import deque
from typing import Any, List, Optional, Tuple

import numpy as np

try:  # optional, improves assignment quality
    from scipy.optimize import linear_sum_assignment as _lsa
except Exception:  # pragma: no cover
    _lsa = None

_global_ids = itertools.count(1)


# ── Kalman filter: constant velocity on (cx, cy, aspect, height) ────────────
class _Kalman:
    _P = 1.0 / 20
    _V = 1.0 / 160

    def __init__(self):
        self._F = np.eye(8)
        for i in range(4):
            self._F[i, 4 + i] = 1.0
        self._H = np.eye(4, 8)

    def initiate(self, xyah):
        mean = np.r_[xyah, np.zeros(4)]
        h = xyah[3]
        std = [2 * self._P * h, 2 * self._P * h, 1e-2, 2 * self._P * h,
               10 * self._V * h, 10 * self._V * h, 1e-5, 10 * self._V * h]
        return mean, np.diag(np.square(std))

    def predict(self, mean, cov):
        h = mean[3]
        q = np.diag(np.square([self._P * h, self._P * h, 1e-2, self._P * h,
                               self._V * h, self._V * h, 1e-5, self._V * h]))
        return self._F @ mean, self._F @ cov @ self._F.T + q

    def update(self, mean, cov, xyah):
        h = mean[3]
        r = np.diag(np.square([self._P * h, self._P * h, 1e-1, self._P * h]))
        s = self._H @ cov @ self._H.T + r
        k = cov @ self._H.T @ np.linalg.inv(s)
        return (mean + k @ (xyah - self._H @ mean), cov - k @ s @ k.T)


_KF = _Kalman()


# ── Display smoothing: One Euro filter (Casiez et al., CHI 2012) ───────────
class _OneEuro:
    """Adaptive low-pass filter on the box corners.

    A still box is smoothed strongly (removes detector jitter); a moving box
    is followed with little lag. Speed is measured in box-heights per second,
    so the behaviour does not depend on object size, resolution or detect fps.
    """

    MIN_CUTOFF = 0.3   # Hz: smoothing of a still box (lower = smoother)
    BETA = 4.0         # cutoff increase per box-height/s of motion
    D_CUTOFF = 1.0     # Hz: smoothing of the speed estimate

    def __init__(self, box, t):
        self.x = np.asarray(box, dtype=float)
        self.dx = np.zeros(4)
        self.t = t

    @staticmethod
    def _alpha(cutoff, dt):
        tau = 1.0 / (2.0 * np.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def __call__(self, box, t) -> np.ndarray:
        box = np.asarray(box, dtype=float)
        if t is None or self.t is None:
            dt = 0.2
        else:
            dt = t - self.t
            if dt <= 0:            # same frame fed twice: keep current value
                return self.x
        h = max(self.x[3] - self.x[1], 1.0)
        a_d = self._alpha(self.D_CUTOFF, dt)
        self.dx = a_d * (box - self.x) / dt + (1 - a_d) * self.dx
        speed = float(np.max(np.abs(self.dx))) / h
        a = self._alpha(self.MIN_CUTOFF + self.BETA * speed, dt)
        self.x = a * box + (1 - a) * self.x
        self.t = t
        return self.x


def _publish(det, box):
    """Write a (smoothed) box into the detection data Frigate reads.

    Frigate draws / zones / snapshots use data["box"], so area, ratio and
    centroid are kept consistent with it.
    """
    x1, y1, x2, y2 = (int(round(v)) for v in box)
    x2, y2 = max(x2, x1 + 1), max(y2, y1 + 1)
    d = det.data
    d["box"] = (x1, y1, x2, y2)
    d["area"] = (x2 - x1) * (y2 - y1)
    d["ratio"] = (x2 - x1) / max(1, y2 - y1)
    d["centroid"] = (int((x1 + x2) / 2), int((y1 + y2) / 2))


def _xyah(b) -> np.ndarray:
    w, h = b[2] - b[0], max(b[3] - b[1], 1e-6)
    return np.array([b[0] + w / 2, b[1] + h / 2, w / h, h], dtype=float)


def _iou(a: List[np.ndarray], b: List[np.ndarray]) -> np.ndarray:
    if not a or not b:
        return np.zeros((len(a), len(b)))
    A, B = np.asarray(a), np.asarray(b)
    x1 = np.maximum(A[:, None, 0], B[None, :, 0])
    y1 = np.maximum(A[:, None, 1], B[None, :, 1])
    x2 = np.minimum(A[:, None, 2], B[None, :, 2])
    y2 = np.minimum(A[:, None, 3], B[None, :, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    aa = (A[:, 2] - A[:, 0]) * (A[:, 3] - A[:, 1])
    bb = (B[:, 2] - B[:, 0]) * (B[:, 3] - B[:, 1])
    return inter / np.maximum(aa[:, None] + bb[None, :] - inter, 1e-9)


def _match(tracks, boxes, min_iou) -> Tuple[list, list, list]:
    """IoU association -> (pairs, unmatched track idx, unmatched det idx)."""
    if not tracks or not boxes:
        return [], list(range(len(tracks))), list(range(len(boxes)))
    iou = _iou([t.box for t in tracks], boxes)
    if _lsa is not None:
        rows, cols = _lsa(1.0 - iou)
        pairs = [(r, c) for r, c in zip(rows, cols) if iou[r, c] >= min_iou]
    else:
        pairs, ur, uc = [], set(), set()
        flat = sorted(((iou[r, c], r, c) for r in range(iou.shape[0])
                       for c in range(iou.shape[1])), reverse=True)
        for v, r, c in flat:
            if v < min_iou:
                break
            if r in ur or c in uc:
                continue
            ur.add(r)
            uc.add(c)
            pairs.append((r, c))
    mt, md = {p[0] for p in pairs}, {p[1] for p in pairs}
    return (pairs, [i for i in range(len(tracks)) if i not in mt],
            [i for i in range(len(boxes)) if i not in md])


# ── Track (looks like a norfair TrackedObject to Frigate) ───────────────────
class _Track:
    def __init__(self, det, box, score, hit_counter_max, past_len):
        self.mean, self.cov = _KF.initiate(_xyah(box))
        self.score = score
        self.hits = 1
        self.lost_frames = 0
        self.global_id: Optional[int] = None      # set once confirmed
        self.id = None
        self.last_box = np.asarray(box, dtype=float)   # raw, unsmoothed
        self._smooth = _OneEuro(box, det.data.get("frame_time"))
        self.last_detection = det
        self.past_detections = deque([det], maxlen=past_len)
        self._max = hit_counter_max

    # corners as [x1, y1, x2, y2]
    @property
    def box(self) -> np.ndarray:
        cx, cy, a, h = self.mean[:4]
        w = a * h
        return np.array([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2])

    @property
    def estimate(self) -> np.ndarray:             # shape (2, 2) like norfair
        b = self.box
        return np.array([[b[0], b[1]], [b[2], b[3]]])

    @property
    def estimate_velocity(self) -> np.ndarray:
        vx, vy = self.mean[4], self.mean[5]
        return np.array([[vx, vy], [vx, vy]])

    @property
    def hit_counter(self) -> int:                 # < 0 means expired
        return self._max - self.lost_frames

    def predict(self):
        mean = self.mean.copy()
        if self.lost_frames > 0:
            mean[7] = 0                           # don't grow a lost box
        self.mean, self.cov = _KF.predict(mean, self.cov)

    def hit(self, det, box, score, past_len):
        self.mean, self.cov = _KF.update(self.mean, self.cov, _xyah(box))
        self.score = score
        self.hits += 1
        self.lost_frames = 0
        self.last_box = np.asarray(box, dtype=float)
        _publish(det, self._smooth(box, det.data.get("frame_time")))
        self.last_detection = det
        self.past_detections.append(det)


# ── Tracker ─────────────────────────────────────────────────────────────────
class ByteTrackTracker:
    """Drop-in for norfair.tracker.Tracker (see module docstring).

    initialization_delay : detections needed before an id is exposed
    hit_counter_max      : frames a lost track is kept alive (Frigate's
                           detect.max_disappeared)
    """

    HIGH = 0.4            # score above which a detection can start a track
    LOW = 0.1             # lower detections only help keep existing tracks
    MATCH_IOU = 0.2       # first association (reference: distance < 0.8)
    LOW_MATCH_IOU = 0.5   # second association with low-score detections

    # Exit handling: a lost track that has walked out of the picture is
    # dropped at once instead of being kept (and drawn) for max_disappeared
    # frames. Needs frame_size, set by the patched NorfairTracker.
    frame_size: Optional[Tuple[int, int]] = None   # (width, height)
    fps: Optional[float] = None                    # Frigate detect.fps
    EXIT_VISIBLE = 0.5    # predicted box less than this fraction inside frame
    EXIT_EDGE = 0.02      # last box this close (fraction) to left/right/top...
    EXIT_LOST_S = 0.5     # ...and lost for this many seconds (min 3 frames)

    def _left_frame(self, t: "_Track") -> bool:
        if not self.frame_size:
            return False
        W, H = self.frame_size
        b = t.box
        area = max((b[2] - b[0]) * (b[3] - b[1]), 1e-6)
        iw = max(0.0, min(b[2], W) - max(b[0], 0.0))
        ih = max(0.0, min(b[3], H) - max(b[1], 0.0))
        if iw * ih / area < self.EXIT_VISIBLE:
            return True
        exit_lost = max(3, round(self.EXIT_LOST_S * (self.fps or 5)))
        if t.lost_frames < exit_lost:
            return False
        # bottom edge is left out on purpose: people close to the camera
        # often have their feet cut off and must not lose their id
        lb, mx, my = t.last_box, self.EXIT_EDGE * W, self.EXIT_EDGE * H
        return lb[0] <= mx or lb[2] >= W - mx or lb[1] <= my

    def __init__(self, distance_function: Any = None,
                 distance_threshold: float = 0.0,
                 initialization_delay: int = 0, hit_counter_max: int = 15,
                 filter_factory: Any = None, past_detections_length: int = 4,
                 **_ignored: Any):
        self.initialization_delay = max(0, int(initialization_delay or 0))
        self.hit_counter_max = max(1, int(hit_counter_max or 15))
        self.past_len = max(1, int(past_detections_length or 4))
        self.tracked_objects: List[_Track] = []

    def update(self, detections: Optional[list] = None,
               period: int = 1, coord_transformations: Any = None):
        detections = detections or []
        items = []
        for d in detections:
            p = np.asarray(d.points, dtype=float)
            box = np.array([p[0, 0], p[0, 1], p[1, 0], p[1, 1]])
            items.append((d, box, float(d.data.get("score", 0.0))))
        high = [i for i in items if i[2] >= self.HIGH]
        low = [i for i in items if self.LOW < i[2] < self.HIGH]

        tracks = self.tracked_objects
        for t in tracks:
            t.predict()

        # 1) every track vs high-score detections
        pairs, u_trk, u_det = _match(tracks, [i[1] for i in high],
                                     self.MATCH_IOU)
        for ti, di in pairs:
            d, box, score = high[di]
            tracks[ti].hit(d, box, score, self.past_len)

        # 2) still-unmatched *confirmed, currently visible* tracks vs low scores
        left = [tracks[i] for i in u_trk
                if tracks[i].global_id is not None and tracks[i].lost_frames == 0]
        pairs2, _, _ = _match(left, [i[1] for i in low], self.LOW_MATCH_IOU)
        matched2 = set()
        for ti, di in pairs2:
            d, box, score = low[di]
            left[ti].hit(d, box, score, self.past_len)
            matched2.add(id(left[ti]))

        # misses
        survivors = []
        matched1 = {id(tracks[ti]) for ti, _ in pairs}
        for t in tracks:
            if id(t) in matched1 or id(t) in matched2:
                survivors.append(t)
                continue
            if t.global_id is None:
                continue                          # unconfirmed + missed: drop
            t.lost_frames += 1
            if t.lost_frames <= self.hit_counter_max and not self._left_frame(t):
                survivors.append(t)

        # 3) new tracks from unmatched high-score detections
        for di in u_det:
            d, box, score = high[di]
            survivors.append(_Track(d, box, score, self.hit_counter_max,
                                    self.past_len))

        # confirm tracks that have enough hits
        for t in survivors:
            if t.global_id is None and t.hits > self.initialization_delay:
                t.global_id = next(_global_ids)
                t.id = t.global_id

        self.tracked_objects = survivors
        return [t for t in survivors if t.global_id is not None]
