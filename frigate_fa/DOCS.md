This add-on provides Frigate NVR with Hailo-10H AI accelerator support.

You must create a config file at `/addon_configs/<slug>/config.yml`
([click here to learn more](https://docs.frigate.video/configuration/#accessing-add-on-config-dir)).

## Hailo-10H Specific Notes

- Uses HailoRT 5.5.0 (replacing the default 4.21.0 for Hailo-8)
- Requires HAOS built with `hailo10h-pci` driver
- Disable **Protection Mode** in the add-on's Info tab
- Detector type in Frigate config is still `hailo8l` (for compatibility)
- The detector auto-detects Hailo-10H hardware

## Hailo VLM intrusion detection (built in)

**Enabled by default, no extra config file needed.** A second service in the
same container runs a Vision-Language Model on the Hailo-10H. It uses Frigate's
**own tracking, zones and HTTP API** (the unauthenticated `127.0.0.1:5000` port
inside the container):

```text
Frigate tracks persons, assigns one event id each, decides which zones were entered
   VLM service polls  GET /api/events  every second
      event in a Frigate zone and id never seen before  -> intrusion
         GET /api/events/<id>/snapshot.jpg -> Hailo VLM -> description
            -> saved to /media/hailo_vlm/intrusions + published to MQTT
```

Each Frigate event id is handled **exactly once**, even if the person leaves and
re-enters the zone (ids survive restarts). `cooldown_seconds` merges events
Frigate splits from one visit.

### Frigate config (`config.yml`) — the only thing you must have

```yaml
snapshots:
  enabled: true            # the image comes from /api/events/<id>/snapshot.jpg
objects:
  track:
    - person
cameras:
  front_door:
    zones:
      door_zone:           # draw: Frigate UI -> Settings -> Masks / Zones
        coordinates: 0.1,0.5,0.9,0.5,0.9,1,0.1,1   # normalised x,y pairs
        objects:
          - person
        inertia: 5         # frames inside before the zone counts as entered
        loitering_time: 0  # seconds a person must stay; 0 = on entry
```

By default **every camera and every Frigate zone** counts. Limit it with the
options below. MQTT in Frigate is only needed for Home Assistant.

### Full-frame detection and ByteTrack (patched Frigate)

This add-on patches Frigate at build time (`patches/fullframe_bytetrack_patch.py`):

- **No motion detection, no regions.** Every detect frame is sent *whole* (padded
  to a square) to the Hailo detector. Motion boxes, motion masks and regions no
  longer exist in the debug view. Use `fps: 5` or so, detection runs every frame.
- **ByteTrack replaces Norfair** as the tracker. Event ids, zones, snapshots,
  recordings and MQTT are still produced by Frigate as before, only the id
  matching is done by ByteTrack (IoU + Kalman, low-score detections keep tracks alive).
- Zones still come from Frigate's own config (`cameras.<cam>.zones`).

Consequences: `record.*.mode: motion` and motion-based features do not work
(use `active_objects`), PTZ autotracking is not supported, and the person
"path" in the event view is still stored by Frigate. The build stops with an
error if a Frigate upgrade changes the patched code.

### Tuning tracking

These Frigate settings still decide how stable ids are (fewer split events
means fewer photos):

```yaml
detect:
  fps: 5
  min_initialized: 2      # frames before a new object counts as real
  max_disappeared: 50     # frames ByteTrack keeps a lost track alive (default fps x 5)
objects:
  filters:
    person:
      min_score: 0.5      # single-frame score to start tracking
      threshold: 0.7      # median score to confirm the object
      min_area: 5000      # ignore tiny / far persons
```

### Optional overrides (`/addon_configs/<slug>/hailo_vlm.yml`)

All keys are optional; without the file the defaults below apply.

```yaml
frigate_camera: front_door      # default: all cameras
frigate_zones: [door_zone]      # default: any Frigate zone
cooldown_seconds: 30
```

| Option | Default | Description |
|--------|---------|-------------|
| `frigate_camera` | *(empty = all)* | Only this Frigate camera |
| `frigate_zones` | *(empty = any)* | Only these zone names |
| `frigate_url` | `http://127.0.0.1:5000` | Frigate API |
| `poll_interval` | `1.0` | Seconds between event polls |
| `cooldown_seconds` | `30` | After an alert, further events within this time are ignored (`0` = one alert per event id only) |
| `camera_source` | `none` | Optional own live source (go2rtc restream URL, USB). `none` = Frigate's latest frame with its boxes and zones |
| `mqtt_host`, `mqtt_port`, `mqtt_user`, `mqtt_password` | *(empty)* | Where results are published; empty = Mosquitto add-on automatically |
| `model_url` | Qwen2-VL-2B (Hailo v5.5.0) | VLM `.hef` downloaded if missing; `""` = use your own file |
| `model_path` | `/media/hailo_vlm/models/<file>` | Where the model is stored |
| `retention_days` | `7` | Delete saved crops older than this (0 = keep) |
| `door_prompt` | *(front-door prompt)* | Question the VLM answers for each intruder |
| `api_token` | *(empty)* | Token for the `/api/describe` API on port 8100 |
| `image_fit`, `max_tokens`, `temperature`, `default_prompt`, `system_prompt` | | VLM tuning |
| `enabled` | `true` | `false` disables the service |

### VLM model

Downloaded automatically on first start (about 2 GB, kept in
`/media/hailo_vlm/models/`, so it survives updates). To avoid the download copy
the file there yourself (`curl --limit-rate 2M -C - -O <model_url>`), or set
`model_url: ""` and place a `.hef` with `vlm` or `qwen` in its name in `/media`,
`/share` or the config folder. Without a model the service runs in demo mode
with simulated descriptions.

### Screen

In **Network**, publish port `8099` (no login, keep it on your LAN) and open
`http://<ha-host>:8099`: Frigate's latest frame with its boxes and zones, an
INTRUSION DETECTED banner, a counter, and the list of intruders with thumbnail
and description.

### MQTT output and Home Assistant

| Topic | Payload |
|-------|---------|
| `hailo_vlm/status` | `online` / `offline` (retained) |
| `hailo_vlm/<camera>/intrusion` | JSON: `time, camera, event_id, zones, score, image_path, image_source` |
| `hailo_vlm/<camera>/intrusion/description` | same + `description`, `hints`, `inference_time` |

```yaml
# Home Assistant automation
alias: Intrusion - describe person (Hailo VLM)
mode: queued
triggers:
  - trigger: mqtt
    topic: hailo_vlm/+/intrusion/description
conditions:
  - condition: template
    value_template: "{{ trigger.payload_json.description is string }}"
actions:
  - action: persistent_notification.create
    data:
      title: "Intruder on {{ trigger.payload_json.camera }}"
      message: "{{ trigger.payload_json.description }}"
```

Notes: Frigate writes zone changes to its database with a short delay, so an
intrusion is raised about 1-3 s after the zone is entered. If the event
snapshot is not available after 4 tries, the latest camera frame is used
(`image_source: latest_frame`).

## Required Dependencies

- MQTT: Frigate communicates with Home Assistant via MQTT

## Support

Please [open an issue](https://github.com/mikehailodev/frigate-hass-addons-h10/issues/new) if you need support.
