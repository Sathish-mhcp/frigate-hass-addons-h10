"""
Hailo-10H VLM Chat — Flask Web Server

Two servers run in one process:

  Port 8099 (HA ingress only, NOT published) — the web UI:
    /              — Web UI (served via HA ingress)
    /video_feed    — MJPEG camera stream
    /api/capture   — Freeze the current frame
    /api/ask       — Send a prompt, get a VLM response
    /api/resume    — Resume live video
    /api/status    — Health / device info
    /api/intrusions            — recent intrusion events + descriptions
    /intrusion_image/<name>    — saved person crop

  Intrusion pipeline (Frigate HTTP API -> VLM):
    Frigate tracks persons and decides which zones they entered. This add-on
    polls http://127.0.0.1:5000/api/events, and the first time a Frigate
    event id shows up in a configured zone it fetches that event's snapshot,
    describes it with the Hailo VLM and publishes the result to MQTT
    (hailo_vlm/<cam>/intrusion[/description]).

  Port 8100 (published, for Home Assistant automations) — Phase 1 API:
    POST /api/describe — describe an image (image_url or image_b64)
    GET  /api/health   — health / device info
"""

import os
import json
import time
import base64
import logging
import signal
import sys
import threading
import glob
import hmac
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from flask import Flask, Response, request, jsonify, send_from_directory

from vlm_backend import VLMBackend, HAILO_AVAILABLE
from intrusion import FrigateClient, IntrusionPoller, IntrusionStore
from mqtt_bridge import MqttBridge, TOPIC_ROOT

# ── Configuration (from environment, set by run.sh) ─────────────────────────
# camera_source: USB device path (/dev/video0) or network URL (rtsp://...)
CAMERA_SOURCE = os.environ.get("CAMERA_SOURCE",
                               os.environ.get("CAMERA_DEVICE", "/dev/video0"))
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "100"))
TEMPERATURE = float(os.environ.get("TEMPERATURE", "0.1"))
DEFAULT_PROMPT = os.environ.get("DEFAULT_PROMPT", "Describe the image")
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "You are a helpful assistant that analyzes images and answers questions about them.",
)
PORT = 8099          # ingress UI (not published)
API_PORT = 8100      # automation API (published)
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
DOOR_PROMPT = os.environ.get(
    "DOOR_PROMPT",
    "Describe the person at the front door in one or two short sentences: "
    "Is they are wearing a delivery uniform or not and whether they are carrying a package or not "
    "finally what they appear to be doing. "
    "Do not guess their name or identity.",
)
IMAGE_FIT = os.environ.get("IMAGE_FIT", "pad")
MAX_IMAGE_BYTES = 10 * 1024 * 1024
FETCH_TIMEOUT = 10

# Intrusion detection (Frigate HTTP API) / MQTT output
FRIGATE_URL = os.environ.get("FRIGATE_URL", "http://127.0.0.1:5000")
FRIGATE_CAMERA = os.environ.get("FRIGATE_CAMERA", "").strip()
FRIGATE_ZONES = [z.strip() for z in
                 os.environ.get("FRIGATE_ZONES", "").split(",") if z.strip()]
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "1.0") or 1.0)
COOLDOWN_SECONDS = float(os.environ.get("COOLDOWN_SECONDS", "0") or 0)
DESCRIBE_GAP_SECONDS = float(os.environ.get("DESCRIBE_GAP_SECONDS", "1") or 0)
WRITE_TO_FRIGATE = os.environ.get("WRITE_TO_FRIGATE", "True").lower() in (
    "1", "true", "yes", "on")
MQTT_HOST = os.environ.get("MQTT_HOST", "")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883") or 1883)
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")
INTRUSION_PROMPT = os.environ.get("INTRUSION_PROMPT", "") or DOOR_PROMPT
SAVE_DIR = os.environ.get("SAVE_DIR", "/media/hailo_vlm/intrusions")
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "7") or 0)

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("hailo_vlm")

# ── Flask app ────────────────────────────────────────────────────────────────
app = Flask(__name__, static_folder="static")

# ── Globals ──────────────────────────────────────────────────────────────────
camera_lock = threading.Lock()
state_lock = threading.Lock()
cap = None               # cv2.VideoCapture
backend = None            # VLMBackend
current_frame = None      # Latest BGR frame from camera
frozen_frame = None       # Captured frame (BGR) for VLM
is_frozen = False         # Whether we're in freeze/capture mode
camera_ok = False
_rtsp_reader_running = False  # Background RTSP reader thread active
infer_gate = threading.Semaphore(1)  # one /api/describe at a time

# Intrusion pipeline objects (created in __main__)
frigate = None            # intrusion.FrigateClient
poller = None             # intrusion.IntrusionPoller
store = None              # intrusion.IntrusionStore
bridge = None             # mqtt_bridge.MqttBridge
intrusion_queue = None    # queue.Queue: events waiting for snapshot/save
describe_queue = None     # queue.Queue: saved images waiting for the VLM
_latest_cache = {"ts": 0.0, "img": None}


# ── Camera helpers ───────────────────────────────────────────────────────────
def _is_network_url(source: str) -> bool:
    """Return True if the camera source is a network stream (RTSP/HTTP)."""
    return source.startswith(("rtsp://", "rtsps://", "http://", "https://"))


def _rtsp_reader_loop():
    """Background thread: continuously reads frames from the RTSP stream
    so OpenCV's internal buffer never stalls."""
    global current_frame, camera_ok, cap, _rtsp_reader_running
    logger.info("RTSP reader thread started")
    consecutive_failures = 0
    while _rtsp_reader_running:
        if cap is None or not cap.isOpened():
            # Try to reconnect
            logger.warning("RTSP stream lost — reconnecting in 2s…")
            time.sleep(2)
            try:
                os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
                cap = cv2.VideoCapture(CAMERA_SOURCE, cv2.CAP_FFMPEG)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                if cap.isOpened():
                    camera_ok = True
                    consecutive_failures = 0
                    logger.info("RTSP stream reconnected")
            except Exception as e:
                logger.error(f"RTSP reconnect error: {e}")
            continue

        ret, frame = cap.read()
        if ret:
            current_frame = frame
            camera_ok = True
            consecutive_failures = 0
        else:
            consecutive_failures += 1
            if consecutive_failures > 50:
                logger.warning("RTSP: too many read failures, forcing reconnect")
                try:
                    cap.release()
                except Exception:
                    pass
                cap = None
                consecutive_failures = 0
            time.sleep(0.01)  # back off briefly on failure
            continue
        # Pace to ~30 fps max to avoid busy-spinning
        time.sleep(0.03)


def hailo_device_present() -> bool:
    """True if a Hailo device node exists (/dev/hailo* or /dev/h1x-*)."""
    return bool(glob.glob("/dev/hailo*") or glob.glob("/dev/h1x-*"))


def camera_enabled() -> bool:
    return CAMERA_SOURCE.strip().lower() not in ("", "none", "off", "disabled")


def open_camera():
    global cap, camera_ok, _rtsp_reader_running
    if not camera_enabled():
        logger.info("Camera disabled (camera_source is empty/none) — "
                    "API-only mode, UI live view will show a placeholder")
        camera_ok = False
        return
    try:
        src = CAMERA_SOURCE
        if _is_network_url(src):
            # Network stream — force TCP transport to avoid UDP packet loss
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
            logger.info(f"Opening network camera (TCP): {src}")
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG)
            # Minimal buffer so we always get the latest frame
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            camera_ok = cap.isOpened()
            if camera_ok:
                logger.info(f"Camera opened successfully: {src}")
                # Start background reader to keep the stream drained
                _rtsp_reader_running = True
                t = threading.Thread(target=_rtsp_reader_loop, daemon=True)
                t.start()
            else:
                logger.warning(f"Camera could not be opened: {src}")
        else:
            # USB / V4L2 device
            if src.startswith("/dev/video"):
                idx = int(src.replace("/dev/video", ""))
            else:
                idx = int(src) if src.isdigit() else 0
            logger.info(f"Opening USB camera: {src} (index {idx})")
            cap = cv2.VideoCapture(idx)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            cap.set(cv2.CAP_PROP_FPS, 15)
            camera_ok = cap.isOpened()
            if camera_ok:
                logger.info(f"Camera opened successfully: {src}")
            else:
                logger.warning(f"Camera could not be opened: {src}")
    except Exception as e:
        logger.error(f"Camera error: {e}")
        camera_ok = False


def read_frame():
    """Read a frame from the camera, return BGR numpy array or None.

    For RTSP sources the background reader thread updates *current_frame*
    continuously — we just return the latest frame.  For USB cameras we
    read synchronously as before.
    """
    global current_frame
    if not camera_ok or cap is None:
        return current_frame  # may still have a last-good frame

    if _rtsp_reader_running:
        # Background thread keeps current_frame fresh
        return current_frame

    # USB: synchronous read
    with camera_lock:
        ret, frame = cap.read()
    if ret:
        current_frame = frame
        return frame
    return current_frame  # return last good frame instead of None


def generate_placeholder():
    """Generate a placeholder frame when no camera is available."""
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    cv2.putText(img, "No Camera", (180, 230),
                cv2.FONT_HERSHEY_SIMPLEX, 1.5, (100, 100, 100), 3)
    cv2.putText(img, f"Looking for {CAMERA_SOURCE}", (120, 280),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (80, 80, 80), 2)
    return img


_cam_cache = {"ts": 0.0, "name": ""}


def _display_camera() -> str:
    """Camera shown in the UI: configured one, else the camera of the last
    intrusion, else the first camera in Frigate's config."""
    if FRIGATE_CAMERA:
        return FRIGATE_CAMERA
    if store and store.items and store.items[-1].get("camera"):
        return store.items[-1]["camera"]
    if not _cam_cache["name"] or time.time() - _cam_cache["ts"] > 60:
        names = frigate.cameras() if frigate else []
        _cam_cache.update(ts=time.time(), name=names[0] if names else "")
    return _cam_cache["name"]


def _frigate_frame(draw: bool):
    """Latest Frigate detect frame (optionally with Frigate's boxes+zones).
    Cached for 0.5 s so the 10 fps UI poll does not hammer Frigate."""
    cam = _display_camera()
    if frigate is None or not cam:
        return None
    if draw and time.time() - _latest_cache["ts"] < 0.5:
        return _latest_cache["img"]
    jpg = frigate.latest(cam, draw=draw)
    img = _decode_image(jpg) if jpg else None
    if draw:
        _latest_cache.update(ts=time.time(), img=img)
    return img


def raw_frame():
    """Undrawn frame for capture/ask: own camera, else Frigate's latest."""
    frame = read_frame()
    return frame if frame is not None else _frigate_frame(False)


def display_frame():
    """Frame shown in the UI: own camera if configured, else Frigate's latest
    frame with Frigate's own boxes and zones drawn on it."""
    frame = read_frame()
    if frame is None:
        frame = _frigate_frame(True)
    return frame if frame is not None else generate_placeholder()


def annotate(frame, overlay=True):
    """Add the intrusion banner and counter (copy)."""
    if not overlay or poller is None:
        return frame
    out = frame.copy()
    h, w = out.shape[:2]
    if time.time() - poller.last_alert_ts < 8.0:
        cv2.rectangle(out, (0, 0), (w - 1, h - 1), (0, 0, 255), 6)
        cv2.putText(out, "INTRUSION DETECTED", (12, h - 14),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 3)
    cv2.putText(out, f"Intrusions: {poller.alert_count}", (12, 24),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
    return out


# ── MJPEG generator ─────────────────────────────────────────────────────────
def mjpeg_stream():
    """Yield MJPEG frames continuously."""
    while True:
        with state_lock:
            frozen = is_frozen
            ff = frozen_frame

        if frozen and ff is not None:
            frame = ff
        else:
            frame = annotate(display_frame())

        _, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
        yield (b"--frame\r\n"
               b"Content-Type: image/jpeg\r\n\r\n" + jpeg.tobytes() + b"\r\n")
        time.sleep(0.066)  # ~15 fps


# ── Routes ───────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/video_feed")
def video_feed():
    # If ?snapshot=1, return a single JPEG frame (for polling fallback)
    if request.args.get("snapshot"):
        with state_lock:
            frozen = is_frozen
            ff = frozen_frame
        if frozen and ff is not None:
            frame = ff
        else:
            frame = annotate(display_frame(),
                             overlay=request.args.get("overlay", "1") != "0")
        _, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
        return Response(jpeg.tobytes(), mimetype="image/jpeg",
                        headers={"Cache-Control": "no-cache, no-store"})
    # Otherwise return MJPEG stream
    return Response(mjpeg_stream(),
                    mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/api/capture", methods=["POST"])
def api_capture():
    global frozen_frame, is_frozen
    frame = raw_frame()
    if frame is None:
        return jsonify({"ok": False, "error": "No frame available"}), 500

    with state_lock:
        frozen_frame = frame.copy()
        is_frozen = True

    # Return base64 JPEG of the captured frame
    _, jpeg = cv2.imencode(".jpg", frozen_frame)
    b64 = base64.b64encode(jpeg.tobytes()).decode("utf-8")
    return jsonify({"ok": True, "image": b64})


@app.route("/api/ask", methods=["POST"])
def api_ask():
    data = request.get_json(force=True)
    prompt = data.get("prompt", "").strip() or DEFAULT_PROMPT

    with state_lock:
        frame = frozen_frame

    if frame is None:
        return jsonify({"ok": False, "error": "No captured frame. Press Capture first."}), 400

    if backend is None:
        return jsonify({"ok": False, "error": "VLM backend not initialised"}), 500

    logger.info(f"VLM prompt: {prompt}")
    result = backend.infer(frame, prompt, timeout=90)
    logger.info(f"VLM response ({result.get('time', '?')}): {result.get('answer', '')[:80]}...")
    return jsonify({"ok": True, "answer": result["answer"], "time": result["time"]})


@app.route("/api/resume", methods=["POST"])
def api_resume():
    global is_frozen, frozen_frame
    with state_lock:
        is_frozen = False
        frozen_frame = None
    return jsonify({"ok": True})


@app.route("/api/status")
def api_status():
    return jsonify({
        "hailo_available": HAILO_AVAILABLE,
        "hailo_device": hailo_device_present(),
        "camera_ok": camera_ok,
        "camera_enabled": camera_enabled(),
        "camera_source": CAMERA_SOURCE,
        "frozen": is_frozen,
        "mqtt_connected": bool(bridge and bridge.connected),
        "frigate_camera": FRIGATE_CAMERA or "all cameras",
        "frigate_zones": FRIGATE_ZONES,
        "frigate_ok": bool(poller and poller.frigate_ok),
        "intrusion_count": poller.alert_count if poller else 0,
        "describe_pending": describe_queue.qsize() if describe_queue else 0,
    })


@app.route("/api/intrusions")
def api_intrusions():
    return jsonify({"ok": True, "items": store.list() if store else []})


@app.route("/intrusion_image/<path:name>")
def intrusion_image(name):
    if store is None:
        return "", 404
    return send_from_directory(store.dir, name, mimetype="image/jpeg")


# ── Phase 1: automation API (separate app / port) ───────────────────────────
api_app = Flask("hailo_vlm_api")

HINT_WORDS = {
    "package_likely": ("package", "parcel", "box", "delivery", "courier",
                       "envelope"),
    "uniform_likely": ("uniform", "high-vis", "hi-vis", "vest", "reflective"),
}


def _authorized() -> bool:
    """Bearer / X-API-Token check. If no token is configured, allow all."""
    if not API_TOKEN:
        return True
    supplied = request.headers.get("X-API-Token", "")
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        supplied = auth[7:].strip()
    return hmac.compare_digest(supplied.encode(), API_TOKEN.encode())


def _decode_image(raw: bytes):
    arr = np.frombuffer(raw, dtype=np.uint8)
    return cv2.imdecode(arr, cv2.IMREAD_COLOR)


def _fetch_image(url: str):
    """Download an image from an http(s) URL (e.g. a Frigate snapshot)."""
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("image_url must start with http:// or https://")
    req = urllib.request.Request(url, headers={"User-Agent": "hailo-vlm-addon"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        raw = resp.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("image too large")
    return _decode_image(raw)


def _hints(text: str) -> dict:
    t = text.lower()
    return {k: any(w in t for w in words) for k, words in HINT_WORDS.items()}


@api_app.route("/api/health")
def api_health():
    return jsonify({
        "ok": True,
        "hailo_available": HAILO_AVAILABLE,
        "hailo_device": hailo_device_present(),
        "demo_mode": backend.is_demo if backend else True,
        "busy": infer_gate._value == 0,   # noqa: SLF001 (informational only)
    })


@api_app.route("/api/describe", methods=["POST"])
def api_describe():
    """Describe an image.

    JSON body (one of image_url / image_b64 is required):
      image_url : http(s) URL of a JPEG/PNG (e.g. a Frigate event snapshot)
      image_b64 : base64-encoded JPEG/PNG
      prompt    : optional custom question (default: the front-door prompt)

    Response: {ok, description, time, prompt, demo, hints{...}}
    """
    if not _authorized():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    if backend is None:
        return jsonify({"ok": False, "error": "VLM backend not initialised"}), 503

    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip() or DOOR_PROMPT

    try:
        if data.get("image_url"):
            image = _fetch_image(str(data["image_url"]))
        elif data.get("image_b64"):
            image = _decode_image(base64.b64decode(data["image_b64"]))
        else:
            return jsonify({"ok": False,
                            "error": "provide image_url or image_b64"}), 400
    except (ValueError, urllib.error.URLError, OSError) as e:
        logger.warning(f"describe: could not load image: {e}")
        return jsonify({"ok": False, "error": f"could not load image: {e}"}), 400

    if image is None:
        return jsonify({"ok": False, "error": "could not decode image"}), 400

    if not infer_gate.acquire(blocking=False):
        return jsonify({"ok": False, "error": "busy — another description is running"}), 503
    try:
        logger.info(f"describe: {image.shape[1]}x{image.shape[0]} image, "
                    f"prompt={prompt[:60]!r}")
        result = backend.infer(image, prompt, timeout=90)
    finally:
        infer_gate.release()

    answer = result.get("answer", "")
    failed = answer.startswith(("Error:", "VLM error:", "Timeout"))
    body = {
        "ok": not failed,
        "description": answer,
        "time": result.get("time"),
        "prompt": prompt,
        "demo": backend.is_demo,
        "hints": _hints(answer),
    }
    return jsonify(body), (200 if not failed else 500)


def _run_api_server():
    api_app.run(host="0.0.0.0", port=API_PORT, threaded=True)


# ── Intrusion pipeline ──────────────────────────────────────────────────────
# Two stages so a slow VLM never delays saving images:
#   stage 1  _intrusion_worker : fetch snapshot, save, publish ".../intrusion"
#   stage 2  _describe_worker  : VLM description of EVERY saved image, one at
#                                a time, in order; no image is skipped
def _on_intrusion(info: dict):
    """Called from the poller thread — keep it cheap, hand off to worker."""
    intrusion_queue.put(info)


def _intrusion_worker():
    while True:
        info = intrusion_queue.get()
        try:
            _handle_intrusion(info)
        except Exception as e:
            logger.error(f"intrusion handling failed: {e}", exc_info=True)


def _handle_intrusion(info: dict):
    """Stage 1: get the image, save it, announce it, queue the description."""
    eid = info["event_id"]
    # Preferred: the exact person's cropped snapshot from Frigate's API. The
    # snapshot of a brand-new event can take a moment to exist, so retry.
    image, source = None, "event_snapshot"
    for _ in range(4):
        jpg = frigate.snapshot(eid)
        if jpg:
            image = _decode_image(jpg)
            if image is not None:
                break
        time.sleep(1.0)
    if image is None:
        source, image = "latest_frame", _frigate_frame(False)
    if image is None and current_frame is not None:
        source, image = "camera", current_frame.copy()
    if image is None:
        logger.warning(f"intrusion {eid}: no image available")
        return

    stamp = datetime.fromtimestamp(info["ts"]).strftime("%Y%m%d_%H%M%S")
    safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in eid)
    name = f"{stamp}_{info['camera']}_{safe_id}.jpg"
    os.makedirs(store.dir, exist_ok=True)
    cv2.imwrite(store.path_for(name), image, [cv2.IMWRITE_JPEG_QUALITY, 90])

    item = {
        "time": datetime.fromtimestamp(info["ts"]).isoformat(timespec="seconds"),
        "camera": info["camera"],
        "event_id": eid,
        "zones": info["zones"],
        "score": info["score"],
        "image": name,
        "image_path": store.path_for(name),
        "image_source": source,
        "description": None,
    }
    store.add(item)
    if bridge:
        bridge.publish(f"{TOPIC_ROOT}/{info['camera']}/intrusion", item)
    describe_queue.put(item)
    logger.info(f"intrusion {eid}: saved {name}, {describe_queue.qsize()} "
                f"waiting for a description")


def _caption_image(image, text: str):
    """Image with the VLM text written in a bar below it."""
    h, w = image.shape[:2]
    if w < 480:                                   # make the text readable
        scale = 480 / w
        image = cv2.resize(image, (480, int(h * scale)))
        h, w = image.shape[:2]
    font, fs, th = cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1
    lines, line = [], ""
    for word in text.split():
        trial = (line + " " + word).strip()
        if cv2.getTextSize(trial, font, fs, th)[0][0] > w - 16 and line:
            lines.append(line)
            line = word
        else:
            line = trial
    lines.append(line)
    bar = np.full((len(lines) * 22 + 14, w, 3), 30, np.uint8)
    for k, ln in enumerate(lines):
        cv2.putText(bar, ln, (8, 22 + k * 22), font, fs, (255, 255, 255), th,
                    cv2.LINE_AA)
    return np.vstack([image, bar])


def _describe_worker():
    """Stage 2: describe every queued image, one VLM inference at a time."""
    while True:
        item = describe_queue.get()
        try:
            _describe_item(item)
        except Exception as e:
            logger.error(f"description failed: {e}", exc_info=True)
        # a short pause between images leaves the Hailo to Frigate's detector
        time.sleep(max(0.0, DESCRIBE_GAP_SECONDS))


def _describe_item(item: dict):
    path = item.get("image_path") or store.path_for(item["image"])
    image = cv2.imread(path)
    if image is None or backend is None:
        logger.warning(f"cannot describe {item.get('image')}: no image/backend")
        return
    topic = f"{TOPIC_ROOT}/{item['camera']}/intrusion"

    answer, result = "", {}
    for attempt in (1, 2):                      # one retry on a VLM error
        with infer_gate:                        # waits for any running inference
            result = backend.infer(image, INTRUSION_PROMPT, timeout=180)
        answer = result.get("answer", "")
        if not answer.startswith(("Error:", "VLM error:", "Timeout")):
            break
        logger.warning(f"description attempt {attempt} failed: {answer}")
        time.sleep(5)
    item["inference_time"] = result.get("time")
    if answer.startswith(("Error:", "VLM error:", "Timeout")):
        item["description_error"] = answer
        store.save(item)
        return
    item.pop("description_error", None)
    item["description"] = answer
    item["hints"] = _hints(answer)
    item["demo"] = backend.is_demo

    # 1) caption copy of the image: <name>_described.jpg
    described = item["image"].rsplit(".", 1)[0] + "_described.jpg"
    cv2.imwrite(store.path_for(described), _caption_image(image, answer),
                [cv2.IMWRITE_JPEG_QUALITY, 90])
    item["image_described"] = described
    # 2) description on the Frigate event (visible in Frigate's UI). Frigate
    #    rewrites a running event's database row on every update, which would
    #    erase it, so the writer thread waits until the event has ended.
    if WRITE_TO_FRIGATE and frigate and item.get("event_id"):
        item["frigate_description_saved"] = False
        _queue_frigate_description(item)
    store.save(item)
    if bridge:
        bridge.publish(topic + "/description", item)
    logger.info(f"intrusion {item['event_id']}: {answer[:100]} "
                f"({describe_queue.qsize()} still waiting)")


_frigate_pending = {}          # event_id -> {"item", "since", "posted"}
_frigate_pending_lock = threading.Lock()


def _queue_frigate_description(item: dict):
    with _frigate_pending_lock:
        _frigate_pending[item["event_id"]] = {
            "item": item, "since": time.time(), "posted": 0.0}


def _frigate_writer():
    """Write the VLM text into the Frigate event once the event has ended and
    check that it is still there afterwards (Frigate may overwrite the row)."""
    while True:
        time.sleep(5)
        with _frigate_pending_lock:
            jobs = list(_frigate_pending.items())
        for eid, job in jobs:
            item = job["item"]
            text = item.get("description") or ""
            try:
                ev = frigate.event(eid)
                if ev is None:                          # unknown event / error
                    if time.time() - job["since"] > 3600:
                        raise TimeoutError("event not found")
                    continue
                stored = ((ev.get("data") or {}).get("description") or "")
                if stored == text:                      # verified
                    item["frigate_description_saved"] = True
                    store.save(item)
                    with _frigate_pending_lock:
                        _frigate_pending.pop(eid, None)
                    logger.info(f"event {eid}: description is in Frigate")
                    continue
                if ev.get("end_time") is None:          # still running: wait
                    if time.time() - job["since"] > 4 * 3600:
                        raise TimeoutError("event never ended")
                    continue
                if time.time() - job["posted"] > 8:     # ended: (re)write it
                    frigate.set_description(eid, text)
                    job["posted"] = time.time()
            except TimeoutError as e:
                logger.warning(f"event {eid}: description not saved in "
                               f"Frigate ({e})")
                with _frigate_pending_lock:
                    _frigate_pending.pop(eid, None)
            except Exception as e:
                logger.warning(f"event {eid}: Frigate description error: {e}")


def _requeue_undescribed():
    """After a restart, describe saved images that never got a description."""
    if WRITE_TO_FRIGATE:                 # descriptions not yet confirmed in Frigate
        for i in store.items:
            if i.get("description") and i.get("event_id") and                     not i.get("frigate_description_saved"):
                _queue_frigate_description(i)
    todo = [i for i in store.items if not i.get("description")
            and os.path.exists(i.get("image_path", ""))]
    for item in todo:
        describe_queue.put(item)
    if todo:
        logger.info(f"{len(todo)} saved image(s) without description queued")


# ── Main ─────────────────────────────────────────────────────────────────────
MODEL_URL = os.environ.get("MODEL_URL", "").strip()
MODEL_PATH = os.environ.get("MODEL_PATH", "").strip()


def ensure_model():
    """Download the VLM HEF from model_url to model_path if it is missing."""
    if not MODEL_URL:
        return None
    dest = Path(MODEL_PATH or "/media/hailo_vlm/models/" +
                MODEL_URL.rsplit("/", 1)[-1])
    if dest.exists() and dest.stat().st_size > 0:
        return str(dest)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        logger.info(f"Downloading VLM model {MODEL_URL} -> {dest} (may take a while)")
        req = urllib.request.Request(MODEL_URL, headers={"User-Agent": "hailo-vlm-addon"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done, last = 0, time.time()
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if time.time() - last > 10:
                    last = time.time()
                    pct = f" ({done * 100 // total}%)" if total else ""
                    logger.info(f"  downloaded {done // 1048576} MB{pct}")
        tmp.replace(dest)           # only complete files get the final name
        logger.info(f"Model downloaded: {dest}")
        return str(dest)
    except Exception as e:
        logger.error(f"Model download failed: {e}")
        return None


def find_hef_path():
    """Configured/downloaded model first, else search common locations."""
    p = ensure_model()
    if p:
        return p
    search_dirs = [
        Path("/data"),
        Path("/config"),
        Path("/media"),
        Path("/share"),
        Path.home(),
    ]
    for d in search_dirs:
        if not d.exists():
            continue
        for hef in d.rglob("*.hef"):
            if "vlm" in hef.name.lower() or "qwen" in hef.name.lower():
                logger.info(f"Found VLM HEF: {hef}")
                return str(hef)
    return None


if __name__ == "__main__":
    # Graceful shutdown — release Hailo device on SIGTERM/SIGINT
    def _shutdown(sig, frame):
        logger.info(f"Received signal {sig}, shutting down...")
        if backend:
            backend.close()
        if poller:
            poller.stop()
        if bridge:
            bridge.stop()
        if cap and cap.isOpened():
            cap.release()
        logger.info("Cleanup complete, exiting.")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    open_camera()

    # Initialise VLM backend
    hef_path = find_hef_path()
    if hef_path:
        logger.info(f"Using VLM model: {hef_path}")
    elif HAILO_AVAILABLE:
        logger.warning("No VLM HEF file found — place a .hef model in /media or /share")
    else:
        logger.info("Running in demo mode (hailo_platform not installed)")

    backend = VLMBackend(
        hef_path=hef_path,
        max_tokens=MAX_TOKENS,
        temperature=TEMPERATURE,
        system_prompt=SYSTEM_PROMPT,
        image_fit=IMAGE_FIT,
    )

    if not API_TOKEN:
        logger.warning("api_token is empty — the automation API on port "
                       f"{API_PORT} is OPEN to your whole network. "
                       "Set api_token in the add-on options.")
    # Intrusion detection: Frigate HTTP API (events + zones) -> VLM -> MQTT
    if True:       # always on; limit with frigate_camera / frigate_zones
        import queue
        intrusion_queue = queue.Queue()
        describe_queue = queue.Queue()
        frigate = FrigateClient(FRIGATE_URL)
        store = IntrusionStore(SAVE_DIR, RETENTION_DAYS)
        bridge = MqttBridge(MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASSWORD)
        bridge.start()
        poller = IntrusionPoller(frigate, FRIGATE_CAMERA, FRIGATE_ZONES,
                                 _on_intrusion, POLL_INTERVAL,
                                 handled_ids=store.known_event_ids(),
                                 cooldown=COOLDOWN_SECONDS)
        threading.Thread(target=poller.run, daemon=True).start()
        threading.Thread(target=_intrusion_worker, daemon=True).start()
        threading.Thread(target=_describe_worker, daemon=True).start()
        threading.Thread(target=_frigate_writer, daemon=True).start()
        _requeue_undescribed()
        logger.info(f"Intrusion detection: camera '{FRIGATE_CAMERA or 'all'}', zones "
                    f"{FRIGATE_ZONES or 'any'}, Frigate {FRIGATE_URL}, "
                    f"crops -> {SAVE_DIR}")

    threading.Thread(target=_run_api_server, daemon=True).start()
    logger.info(f"Automation API starting on 0.0.0.0:{API_PORT}")

    logger.info(f"Server starting on 0.0.0.0:{PORT}")
    app.run(host="0.0.0.0", port=PORT, threaded=True)
