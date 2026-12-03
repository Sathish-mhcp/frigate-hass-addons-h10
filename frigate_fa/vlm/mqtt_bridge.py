"""
MQTT publisher for intrusion results (Home Assistant automations).

Frigate is read over its HTTP API, so this module only *publishes*:

  hailo_vlm/status                            "online"/"offline" (retained, LWT)
  hailo_vlm/<camera>/intrusion                JSON, once per Frigate event id
  hailo_vlm/<camera>/intrusion/description    JSON, after the VLM answered
"""

import json
import logging
from typing import Optional

logger = logging.getLogger("hailo_vlm.mqtt")

try:
    import paho.mqtt.client as mqtt
    PAHO_AVAILABLE = True
except ImportError:  # pragma: no cover
    PAHO_AVAILABLE = False

TOPIC_ROOT = "hailo_vlm"


class MqttBridge:
    def __init__(self, host: str, port: int, user: str, password: str):
        self.host, self.port = host, port
        self._user, self._password = user, password
        self.connected = False
        self._client: Optional["mqtt.Client"] = None

    def start(self) -> bool:
        if not PAHO_AVAILABLE:
            logger.error("paho-mqtt is not installed — MQTT output disabled")
            return False
        if not self.host:
            logger.warning("No MQTT broker configured — MQTT output disabled")
            return False
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                        client_id="hailo_vlm", clean_session=True)
        if self._user:
            c.username_pw_set(self._user, self._password or None)
        c.will_set(f"{TOPIC_ROOT}/status", "offline", retain=True)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client = c
        c.connect_async(self.host, self.port, keepalive=30)
        c.loop_start()
        logger.info(f"MQTT publishing to {self.host}:{self.port}")
        return True

    def stop(self):
        if self._client:
            try:
                self.publish(f"{TOPIC_ROOT}/status", "offline", retain=True)
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if getattr(reason_code, "is_failure", False):
            logger.error(f"MQTT connect refused: {reason_code}")
            return
        self.connected = True
        logger.info("MQTT connected")
        client.publish(f"{TOPIC_ROOT}/status", "online", retain=True)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False
        logger.warning(f"MQTT disconnected ({reason_code}); will retry")

    def publish(self, topic: str, payload, retain: bool = False) -> None:
        if not self._client or not self.connected:
            return
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload)
        self._client.publish(topic, payload, qos=0, retain=retain)
