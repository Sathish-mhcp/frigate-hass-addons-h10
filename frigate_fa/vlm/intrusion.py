"""
Intrusion detection from Frigate's own tracking, zones and HTTP API.

Frigate already tracks every person (one stable event id per tracked object)
and decides which zones that object has entered. This module only:

  1. polls   GET http://127.0.0.1:5000/api/events   for recent person events
  2. keeps   events whose ``zones`` contain one of the configured zones
  3. fires   exactly once per Frigate event id  (the "once per person" rule)
  4. fetches GET /api/events/<id>/snapshot.jpg      for the image

Dwell time before a zone counts as entered is Frigate's zone ``inertia``
setting, not something configured here.
"""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Set

logger = logging.getLogger("hailo_vlm.intrusion")


# ── Frigate HTTP client ─────────────────────────────────────────────────────
class FrigateClient:
    def __init__(self, base_url: str = "http://127.0.0.1:5000",
                 timeout: float = 5.0):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def _open(self, path: str, params: Optional[dict] = None) -> bytes:
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "hailo-vlm"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read(20 * 1024 * 1024)

    def events(self, camera: str, after: float, limit: int = 100) -> List[dict]:
        params = {"labels": "person", "after": f"{after:.3f}", "limit": limit}
        if camera:                       # empty = all cameras
            params["cameras"] = camera
        raw = self._open("/api/events", params)
        data = json.loads(raw)
        return data if isinstance(data, list) else []

    def snapshot(self, event_id: str) -> Optional[bytes]:
        """Cropped best snapshot of one event (None if not available)."""
        try:
            return self._open(f"/api/events/{event_id}/snapshot.jpg",
                              {"crop": 1, "quality": 90})
        except (urllib.error.URLError, OSError):
            return None

    def event(self, event_id: str) -> Optional[dict]:
        """One event from the database (None if unknown/unreachable)."""
        try:
            data = json.loads(self._open(
                f"/api/events/{urllib.parse.quote(event_id)}"))
            return data if isinstance(data, dict) else None
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def set_description(self, event_id: str, text: str) -> bool:
        """Store the VLM text as the event description in Frigate
        (POST /api/events/<id>/description) - shown in Frigate's UI."""
        url = f"{self.base}/api/events/{urllib.parse.quote(event_id)}/description"
        req = urllib.request.Request(
            url, data=json.dumps({"description": text}).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "hailo-vlm"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, OSError):
            return False

    def cameras(self) -> List[str]:
        """Camera names from Frigate's running config."""
        try:
            cfg = json.loads(self._open("/api/config"))
            return list((cfg.get("cameras") or {}).keys())
        except (urllib.error.URLError, OSError, ValueError):
            return []

    def latest(self, camera: str, draw: bool = False) -> Optional[bytes]:
        """Latest detect frame; draw=True adds Frigate's boxes + zones."""
        params = {"bbox": 1, "zones": 1} if draw else {}
        try:
            return self._open(f"/api/{camera}/latest.jpg", params)
        except (urllib.error.URLError, OSError):
            return None


# ── Poller ──────────────────────────────────────────────────────────────────
class IntrusionPoller:
    def __init__(self, client: FrigateClient, camera: str, zones: List[str],
                 on_intrusion: Callable[[dict], None],
                 interval: float = 1.0, handled_ids: Optional[Set[str]] = None,
                 cooldown: float = 0.0):
        self.client = client
        self.camera = camera             # empty = every Frigate camera
        self.zones = set(zones)          # empty = any zone counts
        self.on_intrusion = on_intrusion
        self.interval = interval
        self.cooldown = cooldown         # min seconds between two alerts
        self._last_fire = 0.0
        self.suppressed = 0
        self.handled: Set[str] = set(handled_ids or ())
        self.alert_count = 0
        self.last_alert_ts = 0.0
        self.frigate_ok = False
        self._since = time.time()        # no backfill of old events at start
        self._stop = threading.Event()

    def poll_once(self) -> None:
        now = time.time()
        events = self.client.events(self.camera, after=self._since - 10)
        self._since = now
        # oldest first so alerts are raised in order
        for ev in sorted(events, key=lambda e: e.get("start_time", 0)):
            eid = str(ev.get("id", ""))
            if not eid or eid in self.handled:
                continue
            cam = ev.get("camera") or ""
            if (self.camera and cam != self.camera) or \
                    ev.get("label") != "person":
                continue
            entered = ev.get("zones") or []
            hit = [z for z in entered if not self.zones or z in self.zones]
            if not hit:
                continue
            self.handled.add(eid)        # once per Frigate event id
            if self.cooldown and now - self._last_fire < self.cooldown:
                self.suppressed += 1     # Frigate split one visit into events
                logger.info(f"event {eid} suppressed (cooldown "
                            f"{self.cooldown:.0f}s)")
                continue
            self._last_fire = now
            self.alert_count += 1
            self.last_alert_ts = now
            data = ev.get("data") or {}
            logger.info(f"INTRUSION: person event {eid} entered {hit} "
                        f"on {cam}")
            try:
                self.on_intrusion({
                    "event_id": eid,
                    "camera": cam,
                    "zones": hit,
                    "ts": float(ev.get("start_time") or now),
                    "score": data.get("top_score") or data.get("score"),
                })
            except Exception as e:
                logger.error(f"on_intrusion failed: {e}", exc_info=True)
        if len(self.handled) > 5000:     # bounded memory; ids age out of `after`
            self.handled = set(list(self.handled)[-1000:])

    def run(self):
        while not self._stop.is_set():
            try:
                self.poll_once()
                if not self.frigate_ok:
                    logger.info("Frigate API reachable")
                self.frigate_ok = True
            except Exception as e:
                if self.frigate_ok:
                    logger.warning(f"Frigate API error: {e}")
                self.frigate_ok = False
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()


# ── Event store (saved crops + descriptions) ────────────────────────────────
class IntrusionStore:
    def __init__(self, directory: str, retention_days: int = 7,
                 max_items: int = 100):
        self.dir = directory
        self.retention_days = retention_days
        self.max_items = max_items
        self._lock = threading.Lock()
        self.items: List[dict] = []
        os.makedirs(self.dir, exist_ok=True)
        self._load_existing()

    def _load_existing(self):
        files = sorted(f for f in os.listdir(self.dir) if f.endswith(".json"))
        for f in files[-self.max_items:]:
            try:
                with open(os.path.join(self.dir, f)) as fh:
                    self.items.append(json.load(fh))
            except Exception:
                pass

    def known_event_ids(self) -> Set[str]:
        return {str(i["event_id"]) for i in self.items if i.get("event_id")}

    def path_for(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def add(self, item: dict) -> None:
        with self._lock:
            self.items.append(item)
            del self.items[:-self.max_items]
        self.save(item)
        self.prune()

    def save(self, item: dict) -> None:
        sidecar = self.path_for(item["image"].rsplit(".", 1)[0] + ".json")
        try:
            with open(sidecar, "w") as fh:
                json.dump(item, fh)
        except OSError as e:
            logger.warning(f"could not write {sidecar}: {e}")

    def list(self) -> List[dict]:
        with self._lock:
            return [dict(i) for i in reversed(self.items)]

    def prune(self):
        if self.retention_days <= 0:
            return
        cutoff = time.time() - self.retention_days * 86400
        try:
            for f in os.listdir(self.dir):
                p = os.path.join(self.dir, f)
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
        except OSError:
            pass
