"""Read /config/hailo_vlm.yml and print shell `export` lines for server.py.

The Frigate add-on has no options schema (its config lives in
/config/config.yml), so optional overrides go in their own file next to it:
/addon_configs/<slug>/hailo_vlm.yml. The file and every key are optional;
the defaults watch all cameras and all Frigate zones.
"""
import json
import os
import shlex
import urllib.request

PATH = os.environ.get("HAILO_VLM_CONFIG", "/config/hailo_vlm.yml")

DEFAULTS = {
    "enabled": True,
    "camera_source": "none",
    "api_token": "",
    "frigate_camera": "",
    "frigate_url": "http://127.0.0.1:5000",
    "frigate_zones": [],
    "poll_interval": 1.0,
    "cooldown_seconds": 0,
    "describe_gap_seconds": 1.0,
    "write_to_frigate": True,
    "mqtt_host": "",
    "mqtt_port": 1883,
    "mqtt_user": "",
    "mqtt_password": "",
    "retention_days": 7,
    "model_url": "https://dev-public.hailo.ai/v5.5.0/blob/Qwen2-VL-2B-Instruct.hef",
    "model_path": "",
    "door_prompt": ("Describe the person at the front door in one or two short "
                    "sentences: what they are wearing, whether they are "
                    "carrying a package or wearing a delivery uniform, and "
                    "what they appear to be doing. Do not guess their name "
                    "or identity."),
    "image_fit": "pad",
    "max_tokens": 200,
    "temperature": 0.1,
    "default_prompt": "Describe the image",
    "system_prompt": ("You are a helpful assistant that analyzes images and "
                      "answers questions about them."),
}

ENV = {  # option -> environment variable read by server.py
    "camera_source": "CAMERA_SOURCE", "api_token": "API_TOKEN",
    "frigate_camera": "FRIGATE_CAMERA", "frigate_url": "FRIGATE_URL",
    "frigate_zones": "FRIGATE_ZONES", "poll_interval": "POLL_INTERVAL",
    "cooldown_seconds": "COOLDOWN_SECONDS",
    "describe_gap_seconds": "DESCRIBE_GAP_SECONDS",
    "write_to_frigate": "WRITE_TO_FRIGATE",
    "mqtt_host": "MQTT_HOST",
    "mqtt_port": "MQTT_PORT", "mqtt_user": "MQTT_USER",
    "mqtt_password": "MQTT_PASSWORD",
    "retention_days": "RETENTION_DAYS", "model_url": "MODEL_URL",
    "model_path": "MODEL_PATH", "door_prompt": "DOOR_PROMPT",
    "image_fit": "IMAGE_FIT", "max_tokens": "MAX_TOKENS",
    "temperature": "TEMPERATURE", "default_prompt": "DEFAULT_PROMPT",
    "system_prompt": "SYSTEM_PROMPT",
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        with open(PATH, encoding="utf-8") as fh:
            text = fh.read()
        try:
            import yaml
            user = yaml.safe_load(text) or {}
        except ImportError:
            user = json.loads(text or "{}")
        cfg.update({k: v for k, v in user.items() if k in DEFAULTS})
    except FileNotFoundError:
        pass
    return cfg


def supervisor_mqtt() -> dict:
    """Broker credentials from the Supervisor (Mosquitto add-on)."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return {}
    try:
        req = urllib.request.Request(
            "http://supervisor/services/mqtt",
            headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r).get("data", {})
    except Exception:
        return {}


def main():
    cfg = load()
    if not cfg["enabled"]:
        print("echo 'hailo_vlm.yml: enabled is false'; exit 1")
        return
    if not cfg["mqtt_host"]:
        d = supervisor_mqtt()
        cfg["mqtt_host"] = d.get("host", "")
        cfg["mqtt_port"] = d.get("port", cfg["mqtt_port"])
        cfg["mqtt_user"] = d.get("username", "")
        cfg["mqtt_password"] = d.get("password", "")
    for key, var in ENV.items():
        val = cfg[key]
        if isinstance(val, (list, tuple)):
            val = ",".join(str(v) for v in val)
        print(f"export {var}={shlex.quote(str(val))}")


if __name__ == "__main__":
    main()
