# Documentation

| Document | Content |
|----------|---------|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Complete architecture, data flow, patched detection pipeline, interfaces, storage, failure behaviour |
| [PATCHES.md](PATCHES.md) | What is patched in Frigate at build time, how to upgrade Frigate, how to verify |
| [TROUBLESHOOTING.md](TROUBLESHOOTING.md) | Log messages and fixes |
| [../frigate_fa/DOCS.md](../frigate_fa/DOCS.md) | Add-on setup: Frigate config, `hailo_vlm.yml` options, model, MQTT, Home Assistant automation |
| [../frigate_fa/CHANGELOG.md](../frigate_fa/CHANGELOG.md) | Version history |

## At a glance

- One Home Assistant add-on, one container: **Frigate 0.17.0** + HailoRT 5.5.0 for Hailo-10H + a built-in VLM service.
- Frigate detects on the whole frame (no motion boxes / regions) and tracks with ByteTrack.
- The VLM service polls Frigate's HTTP API (`127.0.0.1:5000`), and for each Frigate event id that enters a zone (once) it fetches the snapshot, describes it with the Hailo VLM and publishes the result to MQTT.
- Everything is enabled by default; `/config/hailo_vlm.yml` is optional.
- Runs on the unmodified Home Assistant OS build that provides the Hailo-10H driver and firmware; nothing here needs an OS change.
