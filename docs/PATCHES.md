# Build-time patches

The Docker image starts from the official Frigate image
(`ghcr.io/blakeblackshear/frigate:<version>`, see `frigate_fa/build.yaml`) and
changes it with scripts that run during `docker build`. Every script **stops the
build with an error** if the Frigate code it expects is not found, so a Frigate
upgrade can never silently produce a broken add-on.

## Overview

| Order | Script | Changes | Files in the image |
|-------|--------|---------|--------------------|
| 1 | Dockerfile (HailoRT) | removes HailoRT 4.x, installs HailoRT 5.5.0 (`.deb` + `.whl`) | `/usr/lib`, `hailort` Python package |
| 2 | `frigate_fa/hailo10h_patch.py` | Hailo-10H support in the detector plugin | `frigate/detectors/plugins/hailo8l.py` |
| 3 | `frigate_fa/patches/fullframe_bytetrack_patch.py` | full-frame detection + ByteTrack | `frigate/video.py` (<= 0.17) or `frigate/video/detect.py` (>= 0.18), `frigate/track/norfair_tracker.py`, new `frigate/track/bytetrack_tracker.py` |
| 4 | Dockerfile (VLM) | copies `frigate_fa/vlm/` to `/opt/hailo_vlm`, adds the s6 service `hailo_vlm` | `/opt/hailo_vlm`, `/etc/s6-overlay/s6-rc.d/hailo_vlm` |

## Full-frame + ByteTrack patch

`fullframe_bytetrack_patch.py <frigate_root> <bytetrack_tracker.py>` does three things.

1. **No motion detection.** `motion_boxes = motion_detector.detect(frame)` becomes `motion_boxes = []`.
2. **One whole-frame region.** The block in `process_frames` that picks stationary objects, builds tracked-object regions, motion regions and startup-scan regions is replaced with:
   - `side = longer frame side, rounded up to a multiple of 4`
   - `region = (0, 0, side, side)` (the part outside the frame is padded black by Frigate's `yuv_crop_and_resize`)
   - `detect()` on that region, `reduce_detections()`, then `object_tracker.match_and_update()`
3. **ByteTrack instead of Norfair.** In `norfair_tracker.py` the import `from norfair.tracker import ... Tracker` is replaced by `ByteTrackTracker as Tracker`. `bytetrack_tracker.py` provides the same small interface Frigate uses:

   | Norfair `Tracker` | `ByteTrackTracker` |
   |-------------------|--------------------|
   | `Tracker(distance_function, distance_threshold, initialization_delay, hit_counter_max, filter_factory, past_detections_length, ...)` | same arguments; `initialization_delay` = `detect.min_initialized`, `hit_counter_max` = `detect.max_disappeared`, the others are ignored |
   | `update(detections, coord_transformations)` returns tracked objects | same; returns confirmed tracks, including lost-but-alive ones |
   | tracked object: `global_id`, `estimate` (2x2), `estimate_velocity`, `last_detection`, `past_detections`, `hit_counter` | same attributes |
   | `tracker.tracked_objects` (Frigate clears it when a camera is disabled) | same, assignable list |

All of Frigate's own logic around the tracker (event ids, stationary handling, zones, snapshots, recordings, MQTT) is unchanged.

### Markers the patch looks for

| What | Expected text (once) |
|------|----------------------|
| motion call | `        motion_boxes = motion_detector.detect(frame)` |
| start of region block | `            # get stationary object ids` |
| end of region block | `        # group the attribute detections ...` (0.17) or `        # build detections` (0.18) |
| tracker import | `from norfair.tracker import Detection, TrackedObject, Tracker` |

## Upgrading Frigate

1. Read the release notes of the new version (breaking changes: config/zone formats, API, database).
2. Back up `config.yml` and `frigate.db` (the database migration cannot be undone).
3. Check that the patches still apply, without Docker, on a copy of the three source files:
   ```bash
   V=v0.18.3
   mkdir -p /tmp/f/frigate/track /tmp/f/frigate/video /tmp/f/frigate/detectors/plugins
   for f in frigate/video/detect.py frigate/track/norfair_tracker.py frigate/detectors/plugins/hailo8l.py; do
     curl -fsSL https://raw.githubusercontent.com/blakeblackshear/frigate/$V/$f -o /tmp/f/$f; done
   python3 frigate_fa/patches/fullframe_bytetrack_patch.py /tmp/f frigate_fa/patches/bytetrack_tracker.py
   python3 -m py_compile /tmp/f/frigate/video/detect.py /tmp/f/frigate/track/*.py
   ```
   (For a version that still has `frigate/video.py`, download that file instead of `video/detect.py`.)
4. If a marker is missing, update the markers in the script and re-run step 3.
5. Check `docker/main/Dockerfile` of the new version: it must still be Debian 12 with Python 3.11 (the HailoRT wheel is `cp311`).
6. Change the version in `build.yaml`, the `ARG BUILD_FROM` in the `Dockerfile` and `config.yaml` (`version`, `breaking_versions`), then add a changelog entry.
7. Build, start, and check the log (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)).

## Versions

| Component | Version |
|-----------|---------|
| Frigate base image | 0.17.0 (the patch script also supports the 0.18.3 source layout, tested on a source copy only) |
| HailoRT | 5.5.0 (`hailort_5.5.0_arm64.deb`, `hailort-5.5.0-cp311-cp311-linux_aarch64.whl`) |
| Detector model | YOLOv8m `.hef` for Hailo-10H (Hailo Model Zoo v5.5.0) |
| VLM model | `Qwen2-VL-2B-Instruct.hef` (Hailo v5.5.0) |
| Home Assistant OS | unchanged; needs the build that provides the Hailo-10H PCIe driver and firmware |
