#!/usr/bin/env python3
# Copyright (c) 2026 mikehailodev
# SPDX-License-Identifier: MIT
#
# Patches Frigate (MIT licensed, Copyright Frigate, Inc.) at Docker build time:
#
#   1. frigate/video.py            no motion detection, no regions: every frame
#                                  is sent whole (letterboxed square) to the
#                                  detector, so the Hailo sees the entire image
#   2. frigate/track/norfair_tracker.py
#                                  Norfair's Tracker is replaced by ByteTrack
#                                  (frigate/track/bytetrack_tracker.py); all of
#                                  Frigate's event / stationary / zone logic is
#                                  unchanged
#
# The script FAILS THE BUILD if a marker is not found (e.g. after a Frigate
# upgrade changed the code) instead of silently producing a broken image.
#
# usage: fullframe_bytetrack_patch.py <frigate_root> <bytetrack_tracker.py>
#        (frigate_root contains the "frigate" package, e.g. /opt/frigate)

import os
import shutil
import sys

root, tracker_src = sys.argv[1], sys.argv[2]
# Frigate <= 0.17: frigate/video.py    Frigate >= 0.18: frigate/video/detect.py
video = next(
    (
        p
        for p in (
            os.path.join(root, "frigate", "video.py"),
            os.path.join(root, "frigate", "video", "detect.py"),
        )
        if os.path.exists(p)
    ),
    os.path.join(root, "frigate", "video.py"),
)
norfair = os.path.join(root, "frigate", "track", "norfair_tracker.py")
tracker_dst = os.path.join(root, "frigate", "track", "bytetrack_tracker.py")

for p in (video, norfair, tracker_src):
    if not os.path.exists(p):
        sys.exit(f"ERROR: {p} not found")


def read(p):
    with open(p, encoding="utf-8") as fh:
        return fh.read()


def write(p, s):
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(s)


def once(src, old, new, what):
    if src.count(old) != 1:
        sys.exit(f"ERROR: marker for '{what}' found {src.count(old)}x "
                 f"(expected 1) - Frigate code changed, patch needs updating")
    return src.replace(old, new)


# ── 1. video.py ─────────────────────────────────────────────────────────────
v = read(video)
if "HAILO_FULLFRAME" in v:
    sys.exit("video.py already patched")

# 1a. no motion detection
v = once(v, "        motion_boxes = motion_detector.detect(frame)\n",
         "        motion_boxes = []  # HAILO_FULLFRAME: motion detection disabled\n",
         "motion detect")

# 1b. replace stationary/regions/motion block with one full-frame detection
START = "            # get stationary object ids\n"
# the block ends where the attribute assignment / detections dict starts
ENDS = (
    "        # group the attribute detections based on what label they apply to\n",  # 0.17
    "        # build detections\n",  # 0.18
)
END = next((e for e in ENDS if v.count(e) == 1), None)
if v.count(START) != 1 or END is None:
    sys.exit("ERROR: region block markers not found - Frigate code changed")
i, j = v.index(START), v.index(END)
old_block = v[i:j]
for needle in ("get_cluster_region", "reduce_detections", "match_and_update"):
    if needle not in old_block:
        sys.exit(f"ERROR: unexpected region block (no '{needle}')")

NEW_BLOCK = '''            # HAILO_FULLFRAME: no regions, no motion boxes. The whole frame is
            # letterboxed into one square region (origin 0,0; the part beyond
            # the frame is padded black by yuv_crop_and_resize) and sent to
            # the detector on every frame.
            _side = (max(frame_shape[0], frame_shape[1]) + 3) // 4 * 4
            regions = [(0, 0, _side, _side)]
            detections = detect(
                camera_config.detect,
                object_detector,
                frame,
                model_config,
                regions[0],
                camera_config.objects.track,
                camera_config.objects.filters,
            )
            consolidated_detections = reduce_detections(frame_shape, detections)
            tracked_detections = [
                d for d in consolidated_detections if d[0] not in all_attributes
            ]
            object_tracker.match_and_update(
                frame_name, frame_time, tracked_detections
            )

'''
v = v[:i] + NEW_BLOCK + v[j:]
write(video, v)

# ── 2. norfair_tracker.py -> ByteTrack ──────────────────────────────────────
n = read(norfair)
n = once(n, "from norfair.tracker import Detection, TrackedObject, Tracker\n",
         "from norfair.tracker import Detection, TrackedObject\n"
         "from frigate.track.bytetrack_tracker import (  # HAILO_FULLFRAME\n"
         "    ByteTrackTracker as Tracker,\n"
         ")\n", "norfair Tracker import")

# 2b. give the trackers the frame size so tracks that walk out of the picture
#     are dropped at once (otherwise their box stays for max_disappeared
#     frames). Optional: without it ByteTrack just keeps the old behaviour.
FRAME_MARK = "        # Update all configured trackers\n"
if n.count(FRAME_MARK) == 1:
    n = n.replace(FRAME_MARK,
                  "        # HAILO_FULLFRAME: frame size / fps for ByteTrack exit detection\n"
                  "        for _trk in [*(t for _m in self.trackers.values()\n"
                  "                       for t in _m.values()),\n"
                  "                     *self.default_tracker.values()]:\n"
                  "            _trk.frame_size = (self.detect_config.width,\n"
                  "                               self.detect_config.height)\n"
                  "            _trk.fps = self.detect_config.fps\n"
                  + FRAME_MARK)
else:
    print("WARNING: tracker frame-size marker not found - exit detection off")
write(norfair, n)
shutil.copyfile(tracker_src, tracker_dst)

# ── 3. debug view: do not draw frozen boxes of lost tracks ──────────────────
# A tracked object that was not detected in the current frame keeps its LAST
# detection box and is drawn thin blue until max_disappeared runs out. Only the
# drawing is skipped; the track (id, event, zones) is untouched.
state = os.path.join(root, "frigate", "camera", "state.py")
if os.path.exists(state):
    s = read(state)
    if "HAILO_FULLFRAME" not in s:
        s = once(
            s,
            "                else:\n"
            "                    thickness = 1\n"
            "                    color = (255, 0, 0)\n",
            "                else:\n"
            "                    # HAILO_FULLFRAME: lost track, its box would be frozen\n"
            "                    continue\n",
            "stale box drawing",
        )
        write(state, s)
else:
    print("WARNING: frigate/camera/state.py not found - stale boxes still drawn")

print("Patched: full-frame detection + ByteTrack tracker + no stale boxes in debug view")
