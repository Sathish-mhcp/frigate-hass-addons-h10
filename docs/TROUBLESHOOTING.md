# Troubleshooting

Read the add-on log first (Settings -> Add-ons -> Hailo-10H for Frigate -> Log).
The VLM service logs under `hailo_vlm`, Frigate under `frigate.*`.

## Startup checks

| Expected log line | Meaning |
|-------------------|---------|
| `s6-rc: info: service hailo_vlm successfully started` | VLM service was started next to Frigate |
| `[hailo_vlm] starting: camera='all' zones='any' mqtt=...` | settings in effect |
| `Intrusion detection: camera ..., zones ..., Frigate http://127.0.0.1:5000` | poller created |
| `Frigate API reachable` | polling works |
| `Using VLM model: ...` or `Found VLM HEF: ...` | the VLM model was found |
| `VLM model loaded successfully` | model is on the Hailo-10H |
| `MQTT connected` | result topics will be published |

## Problems

| Symptom | Cause | Fix |
|---------|-------|-----|
| UI on port 8099 does not open | port not published | Add-on -> Network: set 8099 (no login, LAN only) |
| UI shows "Frigate API unreachable" | Frigate not started yet, or `frigate_url` wrong | wait for Frigate; the default `http://127.0.0.1:5000` is correct inside the container |
| `Running in demo mode` / description starts with `[DEMO MODE]` | no VLM model found, or no Hailo device | copy the `.hef` to `/media/hailo_vlm/models/` (see below) and check `/dev/hailo0`, Protection mode off |
| Model download hurts the network | 2 GB download at first start | download once with a speed limit and copy it: `curl --limit-rate 2M -C - -O <model_url>`, then set `model_url: ""` |
| `Model download failed` | no internet, wrong URL | check `model_url`, or copy the file manually |
| No intrusion is raised | zone name wrong, snapshots disabled, person never entered the zone | `snapshots: enabled: true`; check `frigate_zones` names match `cameras.<cam>.zones`; open the Frigate UI event: its zones must list your zone; lower zone `inertia` |
| Intrusion comes 1-3 s late | Frigate writes zone changes to its DB before they show in `/api/events` | expected; lower `poll_interval` does not help |
| Some images have no description | `cooldown_seconds` > 0 suppressed the event (log: `suppressed (cooldown ...)`), or the VLM is still working through the queue | set `cooldown_seconds: 0` (default); the UI chip shows how many are waiting; each description takes about 5 s |
| Frigate shows `Description: None` | the event is still running (Frigate overwrites a running event), or `write_to_frigate: false` | wait until the person has left; the log shows `event ...: description is in Frigate`; `.json` and `_described.jpg` have the text immediately |
| Many photos within seconds | Frigate split one visit into several event ids | set `cooldown_seconds: 30`, raise `detect.max_disappeared`, `objects.filters.person.threshold`, zone `inertia` |
| Detection fps drops while the VLM runs | VLM and detector share the Hailo-10H | raise `describe_gap_seconds`; check detect fps in Frigate's System page |
| Every restart sends old alerts | saved JSON files were removed | handled ids come from `/media/hailo_vlm/intrusions/*.json`; do not delete them manually |
| `description failed` / `Timeout` | VLM busy or model stuck | restart the add-on; descriptions are one at a time |
| Alerts but no phone notification | MQTT not connected or automation not matching | check `MQTT connected` in the log and the topic `hailo_vlm/<camera>/intrusion/description` with an MQTT client |
| Small / far people not detected | whole 1280x720 frame is resized to 640x640 | closer camera view, higher-resolution detect model, lower `min_area`, `min_score` |
| Recording by motion does not work | motion detection is removed by the patch | use `record.*.mode: active_objects` |
| Docker build stops with `ERROR: marker ... found 0x` | Frigate code changed in the new base image | follow "Upgrading Frigate" in [PATCHES.md](PATCHES.md) |
| Docker build stops with `already patched` | the patch script ran twice on the same image layer | build from a clean base image |

## Harmless log lines

| Line | Why |
|------|-----|
| `frigate.comms.mqtt ERROR : MQTT disconnected` during shutdown | Frigate is stopping |
| `Did not detect hwaccel, using a GPU ...` | no GPU video decode available on the Pi |
| `Failed to convert HomeKit config to JSON` | go2rtc/HomeKit cleanup on first start |
| `127.0.0.1 ... "" 400` once a minute | Home Assistant watchdog probe |
| `resource_tracker: ... leaked semaphore objects` at shutdown | Python multiprocessing cleanup |

## Useful checks

```bash
# events Frigate reports for a camera (from inside the add-on container)
curl "http://127.0.0.1:5000/api/events?cameras=front_door&labels=person&limit=5"
# exact snapshot of one event
curl -o test.jpg "http://127.0.0.1:5000/api/events/<event_id>/snapshot.jpg?crop=1"
# saved intrusions
ls /media/hailo_vlm/intrusions/
```

Home Assistant MQTT: subscribe to `hailo_vlm/#` to watch `status`, `.../intrusion` and `.../intrusion/description`.
