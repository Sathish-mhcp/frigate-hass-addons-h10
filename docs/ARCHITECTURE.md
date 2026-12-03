# Architecture

Hailo-10H add-on for Frigate with a built-in Vision-Language Model (VLM)
that describes every person who enters a Frigate zone.

One add-on, one container, built on **Frigate 0.17.0** (Debian 12, Python 3.11).
Frigate and the VLM service run side by side under the s6 init system and share
the Hailo-10H through HailoRT 5.5.0. Frigate itself is patched at build time:
full-frame detection (no motion boxes or regions) and ByteTrack instead of
Norfair, see [PATCHES.md](PATCHES.md).

Other docs: [README.md](README.md) (index), [PATCHES.md](PATCHES.md),
[TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## 1. Deployment view

```mermaid
flowchart LR
    CAM[IP camera] -- RTSP --> FR

    subgraph HAOS["Home Assistant OS - Raspberry Pi 5"]
        subgraph C["Add-on container: frigate-fa-h10 (s6-overlay)"]
            FR["Frigate (patched)<br/>full-frame detect, ByteTrack,<br/>zones, events, recordings"]
            GO[go2rtc :8554]
            NG["nginx :5000 / :8971<br/>HA ingress"]
            VLM["hailo_vlm service<br/>server.py<br/>UI :8099 - API :8100"]
        end
        HW[("Hailo-10H<br/>/dev/hailo0")]
        MQ[Mosquitto add-on]
        HA[Home Assistant<br/>automations / notifications]
        ST[("/media/hailo_vlm<br/>crops + models<br/>/config yml files")]
    end

    FR -- "YOLOv8m detector (hailo8l plugin, patched)" --> HW
    VLM -- "Qwen2-VL (HailoRT genai, shared VDevice)" --> HW
    VLM -- "HTTP 127.0.0.1:5000<br/>/api/events, snapshot.jpg, latest.jpg" --> FR
    FR -- "MQTT frigate/*" --> MQ
    VLM -- "MQTT hailo_vlm/*" --> MQ
    MQ --> HA
    VLM --> ST
    GO -. "optional camera_source" .-> VLM
    CAM --> GO
```

```text
 Camera --RTSP--> Frigate --whole frame, every frame------> Hailo-10H  (object detection, YOLOv8m)
                    |  ByteTrack tracking -> event id per person      ^
                    |  zones -> event.zones = [door_zone]             |
                    v                                                 |
          HTTP API 127.0.0.1:5000  <---- poll 1 s ---- hailo_vlm -----+ (VLM inference, Qwen2-VL)
                                                            |
                                          crop + description saved to /media/hailo_vlm/intrusions
                                                            |
                                                            v
                                              MQTT hailo_vlm/<cam>/intrusion[/description]
                                                            |
                                                            v
                                            Home Assistant automation -> phone / notification
```

## 2. End-to-end process

```mermaid
sequenceDiagram
    autonumber
    participant Cam as Camera
    participant Fr as Frigate
    participant H as Hailo-10H
    participant V as hailo_vlm service
    participant Q as MQTT broker
    participant HA as Home Assistant

    Cam->>Fr: RTSP video
    Fr->>H: whole frame, no motion/regions (YOLOv8m)
    H-->>Fr: person boxes + scores
    Fr->>Fr: ByteTrack -> event id, zone check (inertia)
    loop every poll_interval (1 s)
        V->>Fr: GET /api/events?cameras=..&labels=person&after=..
        Fr-->>V: events with zones
    end
    Note over V: event in frigate_zones AND id not handled?<br/>AND cooldown elapsed? -> intrusion
    V->>Fr: GET /api/events/{id}/snapshot.jpg?crop=1 (retry x4)
    Fr-->>V: person image (fallback: latest.jpg)
    V->>V: save crop + JSON to /media/hailo_vlm/intrusions
    V->>Q: hailo_vlm/<cam>/intrusion
    Note over V: stage 2: description queue, one image at a time, nothing skipped
    V->>H: VLM inference (about 5 s per image)
    H-->>V: description text
    V->>V: save JSON, caption image (_described.jpg), hints
    Note over V,Fr: after the event has ended (Frigate overwrites running events)
    V->>Fr: POST /api/events/{id}/description, then GET to verify
    V->>Q: hailo_vlm/<cam>/intrusion/description
    Q->>HA: automation trigger
    HA->>HA: notification
```

### Decision flow inside the poller

```text
 poll /api/events
   for each event (oldest first):
     camera/label match?                    -- no --> skip
     event.zones intersects frigate_zones?  -- no --> skip     (empty list = any zone)
     event id already handled?              -- yes -> skip     (ONCE per Frigate id)
     mark id handled
     cooldown_seconds > 0 and within it?    -- yes -> suppress (default 0: never)
     otherwise                              --------> ALERT
```

### What "once per person" means

| Layer | Guarantee |
|-------|-----------|
| Frigate (ByteTrack) | one event id per tracked person. If tracking is lost, a new id is created |
| `hailo_vlm` | each event id is handled once, also across restarts (ids re-read from saved JSON files) |
| `cooldown_seconds` | optional (default 0 = off); merges several ids created for one visit into one alert |

Tune the first layer in Frigate (`detect.max_disappeared`, `detect.min_initialized`,
person `threshold` / `min_area`, zone `inertia`). See
[DOCS](../frigate_fa/DOCS.md#tuning-tracking).

## 3. Inside the patched Frigate detection pipeline

```text
 stock Frigate (per camera, per detect frame)        this add-on
 ---------------------------------------------       ---------------------------------------------
 motion detection -> motion boxes                     (removed)
 + tracked-object regions + startup scan regions      (removed)
 -> several square crops -> detector                  -> ONE region = whole frame, padded to a square
 Norfair matches detections to tracks                 ByteTrack matches detections to tracks
 events / zones / snapshots / recordings / MQTT       unchanged (Frigate code)
```

```mermaid
flowchart LR
    F["detect frame (YUV)"] --> R["region (0,0,S,S)<br/>S = longer side, black padding"]
    R --> T["create_tensor_input<br/>resize to model 640x640"]
    T --> D["Hailo-10H YOLOv8m"]
    D --> M["map boxes back to frame,<br/>filters, reduce overlaps"]
    M --> B["ByteTrack<br/>(drop-in for norfair Tracker)"]
    B --> O["NorfairTracker bookkeeping:<br/>ids, stationary, disappeared"]
    O --> E["events, zones, MQTT, snapshots"]
```

ByteTrack per frame: Kalman prediction of every track, then
1. all tracks vs high-score detections by IoU,
2. still-visible confirmed tracks vs low-score detections,
3. unmatched high-score detections start new tracks (id exposed after
   `detect.min_initialized` hits), unmatched tracks are kept for
   `detect.max_disappeared` frames and re-linked if the person reappears.

## 4. Inside the VLM service

```mermaid
flowchart TB
    S6["s6 service hailo_vlm/run"] --> LC["load_config.py<br/>/config/hailo_vlm.yml + Supervisor MQTT"]
    LC -- env vars --> SRV["server.py"]

    subgraph SRVG["server.py (one process)"]
        POLL["IntrusionPoller thread<br/>intrusion.py"]
        Q["intrusion_queue"]
        WK["_intrusion_worker thread"]
        BK["VLMBackend<br/>vlm_backend.py<br/>infer_gate: 1 at a time"]
        ST["IntrusionStore<br/>JSON + JPG, retention"]
        MB["MqttBridge<br/>mqtt_bridge.py (publish only)"]
        UI["Flask :8099<br/>UI, /video_feed, /api/intrusions,<br/>/api/capture, /api/ask"]
        API["Flask :8100<br/>/api/describe, /api/health"]
        DL["ensure_model()<br/>downloads .hef if missing"]
    end

    SRV --> DL --> BK
    POLL -- alert --> Q --> WK
    WK --> ST
    WK --> MB
    WK --> BK
    UI --> ST
    UI -. latest frame .-> FR[(Frigate API)]
    POLL --> FR
    WK --> FR
```

| File | Role |
|------|------|
| `frigate_fa/patches/fullframe_bytetrack_patch.py` | build-time patch of Frigate (full frame + ByteTrack) |
| `frigate_fa/patches/bytetrack_tracker.py` | ByteTrack implementation with Norfair's `Tracker` interface |
| `frigate_fa/hailo10h_patch.py` | build-time patch of Frigate's Hailo detector plugin for Hailo-10H |
| `frigate_fa/rootfs/etc/s6-overlay/s6-rc.d/hailo_vlm/` | s6 service definition (starts next to Frigate) |
| `frigate_fa/vlm/load_config.py` | reads `/config/hailo_vlm.yml`, gets MQTT credentials from the Supervisor |
| `frigate_fa/vlm/server.py` | wiring, UI/API routes, intrusion worker, model download |
| `frigate_fa/vlm/intrusion.py` | Frigate HTTP client, event poller, event store |
| `frigate_fa/vlm/mqtt_bridge.py` | MQTT publisher |
| `frigate_fa/vlm/vlm_backend.py` | Hailo VLM wrapper (demo mode without device/model) |
| `frigate_fa/vlm/static/index.html` | web UI |

## 5. Interfaces

| Interface | Direction | Purpose |
|-----------|-----------|---------|
| `http://127.0.0.1:5000/api/events` | VLM -> Frigate | find person events + entered zones |
| `/api/events/<id>/snapshot.jpg` | VLM -> Frigate | exact person image |
| `/api/<cam>/latest.jpg?bbox=1&zones=1` | VLM -> Frigate | live view with Frigate boxes/zones |
| `hailo_vlm/status` | VLM -> MQTT | online/offline (retained) |
| `hailo_vlm/<cam>/intrusion` | VLM -> MQTT | alert, immediately |
| `hailo_vlm/<cam>/intrusion/description` | VLM -> MQTT | alert + VLM text + hints |
| Port 8099 | user -> VLM | web UI (not authenticated, LAN only) |
| Port 8100 | HA -> VLM | `POST /api/describe` (token protected) |

## 6. Storage

| Path | Content |
|------|---------|
| `/config/config.yml` | Frigate config (cameras, zones, tracking) |
| `/config/hailo_vlm.yml` | VLM service config |
| `/media/hailo_vlm/models/` | downloaded VLM `.hef` (survives updates) |
| `/media/hailo_vlm/intrusions/` | `<time>_<cam>_<eventid>.jpg` + `.json` (deleted after `retention_days`) |

## 7. Failure behaviour

| Situation | Behaviour |
|-----------|-----------|
| `hailo_vlm.yml` missing | defaults apply (all cameras, any zone); the file is optional |
| Frigate API unreachable | poller retries every interval, UI shows "Frigate API unreachable" |
| Event snapshot not ready | 4 retries, then latest frame (`image_source: latest_frame`) |
| No VLM model / device | demo mode, simulated description, alerts still published |
| VLM busy / many events | images are saved at once; descriptions queue and run one by one (about 5 s each); a failed one is retried once and again after a restart |
| MQTT down | alerts still saved and shown in UI, publish skipped, auto-reconnect |
| Add-on restart | handled event ids restored from saved JSON, no duplicate alerts |

## 8. Known limits

- Detection of zone entry has a delay of about 1-3 s (Frigate writes zone changes to its database before they appear in `/api/events`).
- Quality of "once per person" depends on Frigate's tracker stability, see section 2.
- The Frigate patches depend on Frigate's source layout; a Frigate upgrade can make the build stop (by design), see [PATCHES.md](PATCHES.md).
- Full-frame detection runs on every detect frame: small or distant people are smaller in the 640x640 model input than with Frigate's cropped regions. `record` mode `motion` and PTZ autotracking are not supported.
- The Hailo-10H is shared between detection and the VLM. Inference of the VLM takes seconds, detection continues independently.
- Port 8099 has no login; do not expose it outside the LAN.
