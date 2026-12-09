### 0.17.0.12
Hide stale debug boxes and add vlm_enabled add-on option

- Debug view: skip drawing tracks not detected in the current frame.
  They were drawn as a frozen thin blue box at the last detected
  position until detect.max_disappeared ran out (e.g. a person walking
  through a door inside the frame). Only the drawing changes; track id,
  events and zones are untouched. Implemented as a build-time patch of
  frigate/camera/state.py in fullframe_bytetrack_patch.py and added to
  the py_compile check in the Dockerfile.
- Add add-on option `vlm_enabled` (Configuration tab). When false, the
  hailo_vlm s6 service idles and never loads the VLM, so the detector
  has the Hailo-10H to itself. Default stays enabled.
- Bump version to 0.17.0.12, update CHANGELOG and docs/PATCHES.md.

### 0.17.0.11

- Fix: a detector model given as a URL (`model.path: https://...`) was downloaded again on
  every start. Without internet or DNS, the detector crashed and Frigate shut down
  ("Detection appears to have stopped"). It is now downloaded once to
  `/config/model_cache` and reused. Interrupted downloads are no longer kept as a broken file

### 0.17.0.10

- Smoother boxes: ByteTrack now smooths the box Frigate shows and uses with an adaptive
  One Euro filter. It removes detector jitter on still people while following moving people
  closely. Zones, snapshots and stationary detection use the same smoothed box
- A person who walks out of the frame is dropped at once. Before, their box stayed in the
  debug view for `max_disappeared` frames. People hidden behind something inside the frame
  still keep their id

### 0.17.0.9

- Fix: the description was not visible in Frigate's Tracked Object Details. Frigate rewrites a
  running event's database row on every update and erased it. The text is now written after the
  event has ended and checked again (retried until it is there)

### 0.17.0.8

- Every Frigate event in a zone is now described (`cooldown_seconds` default `0`); descriptions
  are queued and processed one by one, images are saved immediately, undescribed images are
  described again after a restart
- The VLM text is written into `<name>_described.jpg` (caption below the image) and into the
  Frigate event description (`write_to_frigate`)
- `describe_gap_seconds` pause between descriptions

### 0.17.0.7

- Back on **Frigate 0.17.0** (the 0.18.3 upgrade was reverted). The full-frame /
  ByteTrack patch still contains support for the 0.18 source layout but is built
  against 0.17.0 only.
- If you already ran 0.18.x: its database migration cannot be undone, so restore
  the `config.yml` and `frigate.db` you backed up before updating

### 0.17.0.6 (previous)

- **Full-frame detection:** Frigate no longer runs motion detection or builds
  regions. Every detect frame is sent whole to the Hailo detector
- **ByteTrack** replaces Norfair as Frigate's object tracker (events, zones,
  stationary logic unchanged; `detect.max_disappeared` / `min_initialized` still apply)
- Build fails with a clear message if a Frigate upgrade breaks the patch

- Hailo VLM intrusion detection now runs **inside this container** as an extra
  s6 service (no second add-on). Enabled by default; optional overrides in `/addon_configs/<slug>/hailo_vlm.yml`
- Uses Frigate's own tracking, zones and HTTP API (`127.0.0.1:5000`): the first
  time a Frigate event id enters a configured zone, its snapshot is described by
  the VLM, saved to `/media/hailo_vlm/intrusions` and published to
  `hailo_vlm/<camera>/intrusion[/description]`

### 0.17.5-h10.1

- updated Hailo-10H release based on Frigate 0.17.5
- Replaced HailoRT 4.23.0 with HailoRT 5.5.0
- Patched hailo8l.py detector to recognize Hailo-10H architecture
- Added Hailo-10H default model URLs
