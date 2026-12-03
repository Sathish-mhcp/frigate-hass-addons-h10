### 0.18.3.1

- Based on **Frigate 0.18.3** (was 0.17.0). **Back up `config.yml` and `frigate.db` before updating**:
  the database migration cannot be undone and Frigate migrates zones/masks in your config automatically
  (see the [0.18.0 release notes](https://github.com/blakeblackshear/frigate/releases/tag/v0.18.0))
- Full-frame / ByteTrack patch updated for the new `frigate/video/detect.py` layout
  (still works with 0.17)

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
