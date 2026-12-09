# Hailo-10H for Frigate
# Based on official Frigate Docker image (MIT licensed, Copyright Frigate, Inc.)
# Replaces HailoRT 4.x with 5.5.0 for Hailo-10H support
ARG BUILD_FROM=ghcr.io/blakeblackshear/frigate:0.17.0
FROM ${BUILD_FROM}

ENV DEBIAN_FRONTEND=noninteractive

# Copy Hailo-10H packages
COPY packages/hailort_5.5.0_arm64.deb /tmp/
COPY packages/hailort-5.5.0-cp311-cp311-linux_aarch64.whl /tmp/

# Remove the HailoRT 4.x files shipped with Frigate. Files in /usr/local
# would otherwise take priority over the new ones in /usr.
RUN pip3 uninstall -y hailort 2>/dev/null || true
RUN rm -f /usr/local/bin/hailortcli /usr/local/lib/libhailort.so*

# Install HailoRT 5.5.0 native libraries (errors stop the build)
RUN apt-get update \
    && apt-get install -y --no-install-recommends /tmp/hailort_5.5.0_arm64.deb \
    && ldconfig \
    && rm -rf /var/lib/apt/lists/* /tmp/hailort_5.5.0_arm64.deb

# Install the matching Python package
RUN pip3 install --break-system-packages /tmp/hailort-5.5.0-cp311-cp311-linux_aarch64.whl \
    && rm /tmp/hailort-5.5.0-cp311-cp311-linux_aarch64.whl

# Stop the build if the CLI or Python package is wrong
RUN command -v hailortcli \
    && hailortcli --version \
    && hailortcli --version | grep -F '5.5.0' \
    && python3 -c "import hailo_platform as h; print(h.__version__); assert h.__version__ == '5.5.0'"

# Patch the Hailo detector plugin to support Hailo-10H
COPY hailo10h_patch.py /tmp/
RUN python3 /tmp/hailo10h_patch.py && rm /tmp/hailo10h_patch.py

# Full-frame detection (no motion boxes / regions) + ByteTrack instead of Norfair.
# The script fails the build if Frigate's code no longer matches the patch.
COPY patches/ /tmp/patches/
RUN python3 /tmp/patches/fullframe_bytetrack_patch.py /opt/frigate /tmp/patches/bytetrack_tracker.py \
    && python3 -m py_compile /opt/frigate/frigate/video.py \
       /opt/frigate/frigate/camera/state.py \
       /opt/frigate/frigate/track/norfair_tracker.py \
       /opt/frigate/frigate/track/bytetrack_tracker.py \
    && rm -rf /tmp/patches

# ── Hailo VLM + intrusion detection, as an extra s6 service ───────────────
# Same container as Frigate: shares HailoRT 5.5.0, OpenCV, numpy and the
# go2rtc restream. Settings live in /config/hailo_vlm.yml.
COPY vlm/ /opt/hailo_vlm/
RUN pip3 install --break-system-packages --no-cache-dir -r /opt/hailo_vlm/requirements.txt
COPY rootfs/ /
RUN chmod a+x /etc/s6-overlay/s6-rc.d/hailo_vlm/run     && test -d /etc/s6-overlay/s6-rc.d/user/contents.d     && python3 -c "import cv2, numpy, flask, paho.mqtt.client; print('vlm deps ok', cv2.__version__)"

# Labels
ARG BUILD_ARCH
ARG BUILD_DATE
ARG BUILD_DESCRIPTION
ARG BUILD_NAME
ARG BUILD_REF
ARG BUILD_REPOSITORY
ARG BUILD_VERSION

LABEL \
    io.hass.name="${BUILD_NAME}" \
    io.hass.description="${BUILD_DESCRIPTION}" \
    io.hass.arch="${BUILD_ARCH}" \
    io.hass.type="addon" \
    io.hass.version=${BUILD_VERSION} \
    org.opencontainers.image.title="Hailo-10H for Frigate" \
    org.opencontainers.image.description="Hailo-10H AI accelerator support for Frigate NVR" \
    org.opencontainers.image.licenses="MIT" \
    org.opencontainers.image.source="https://github.com/mikehailodev/frigate-hass-addons-h10"