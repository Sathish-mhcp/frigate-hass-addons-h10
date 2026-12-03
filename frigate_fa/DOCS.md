This add-on provides Frigate NVR with Hailo-10H AI accelerator support.

You must create a config file at `/addon_configs/<slug>/config.yml`
([click here to learn more](https://docs.frigate.video/configuration/#accessing-add-on-config-dir)).

## Hailo-10H Specific Notes

- Uses HailoRT 5.5.0 (replacing the default 4.23.0 for Hailo-8)
- Requires HAOS built with `hailo10h-pci` driver
- Disable **Protection Mode** in the add-on's Info tab
- Detector type in Frigate config is still `hailo8l` (for compatibility)
- The detector auto-detects Hailo-10H hardware

## Hailo VLM intrusion detection (built in)

A second service in the same container runs a Vision-Language Model on the
Hailo-10H. It uses Frigate's **own tracking, zones and HTTP API** (the
unauthenticated `127.0.0.1:5000` port inside the container):

```text
Frigate tracks persons, assigns one event id each, decides which zones were entered
   VLM service polls  GET /api/events  every second
      event in a configured zone and id never seen before  -> intrusion
         GET /api/events/<id>/snapshot.jpg -> Hailo VLM -> description
            -> saved to /media/hailo_vlm/intrusions + published to MQTT
```

Each Frigate event id is handled **exactly once**, even if the person leaves and
re-enters the zone. Handled ids survive restarts (read back from the saved files).

### 1. Frigate config (`config.yml`)

```yaml
snapshots:
  enabled: true            # required: the image comes from /api/events/<id>/snapshot.jpg
objects:
  track:
    - person
cameras:
  front_door:
    zones:
      door_zone:           # draw it in Frigate's UI (Settings -> Masks / Zones)
        coordinates: 0.1,0.5,0.9,0.5,0.9,1,0.1,1
        objects:
          - person
        inertia: 3         # frames inside before Frigate counts the zone as entered
```

MQTT in Frigate is only needed for Home Assistant, not for this feature.

### 2. VLM config (`hailo_vlm.yml`, same folder as `config.yml`)

Without this file the service stays idle.

```yaml
frigate_camera: front_door
frigate_zones: [door_zone]     # empty = any zone
```

| Option | Default | Description |
|--------|---------|-------------|
| `frigate_camera` | *(empty)* | Frigate camera to watch |
| `frigate_zones` | *(empty)* | Zone names that count as intrusion (empty = any zone) |
| `frigate_url` | `http://127.0.0.1:5000` | Frigate API |
| `poll_interval` | `1.0` | Seconds between event polls |
| `cooldown_seconds` | `30` | After an alert, further events in the zone within this time are ignored (Frigate often splits one visit into several event ids). `0` = one alert per event id only |
| `camera_source` | `none` | Optional own live source (go2rtc restream URL, USB). `none` = show Frigate's latest frame with its boxes and zones |
| `mqtt_host`, `mqtt_port`, `mqtt_user`, `mqtt_password` | *(empty)* | Where results are published; empty = Mosquitto add-on automatically |
| `model_url` | Qwen2-VL-2B (Hailo v5.5.0) | VLM `.hef` downloaded at startup if missing; empty = use your own file |
| `model_path` | `/media/hailo_vlm/models/<file>` | Where the downloaded model is stored |
| `retention_days` | `7` | Delete saved crops older than this (0 = keep) |
| `door_prompt` | *(front-door prompt)* | Question the VLM answers for each intruder |
| `api_token` | *(empty)* | Token for the `/api/describe` API on port 8100 |
| `image_fit`, `max_tokens`, `temperature`, `default_prompt`, `system_prompt` | | VLM tuning |
| `enabled` | `true` | `false` disables the service |

The model is downloaded automatically on first start (`model_url`, kept in
`/media/hailo_vlm/models/`, so it survives updates). To use your own, set
`model_url: ""` and put a `.hef` with `vlm` or `qwen` in its name in `/media`,
`/share` or the config folder. If no model is found or the download fails, the
service runs in demo mode with simulated descriptions.

### 3. Screen

In **Network**, publish port `8099` (no login, keep it on your LAN) and open
`http://<ha-host>:8099`. It shows Frigate's latest frame with Frigate's boxes
and zones, an INTRUSION DETECTED banner, a counter, and the list of intruders
with thumbnail and description.

### MQTT output

| Topic | Payload |
|-------|---------|
| `hailo_vlm/status` | `online` / `offline` (retained) |
| `hailo_vlm/<camera>/intrusion` | JSON: `time, camera, event_id, zones, score, image_path, image_source` |
| `hailo_vlm/<camera>/intrusion/description` | same + `description`, `hints`, `inference_time` |

Example automation: [examples/intrusion_mqtt.yaml](../examples/intrusion_mqtt.yaml).

Notes: Frigate writes zone changes to its database with a short delay, so an
intrusion is raised about 1-3 s after the zone is entered. If the event
snapshot is not available after 4 tries, the latest camera frame is used
(`image_source: latest_frame`).

## Required Dependencies

- MQTT: Frigate communicates with Home Assistant via MQTT

## Support

Please [open an issue](https://github.com/mikehailodev/frigate-hass-addons-h10/issues/new) if you need support.
