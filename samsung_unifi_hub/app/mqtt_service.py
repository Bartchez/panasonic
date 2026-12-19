import json
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

import paho.mqtt.client as mqtt

logger = logging.getLogger("MQTTService")


class MQTTService:
    def __init__(
        self,
        host: str = "192.168.1.21",
        port: int = 1883,
        user: str = "",
        password: str = "",
        prefix: str = "samsung_hub",
    ):
        self.host = host or "192.168.1.21"
        self.port = int(port or 1883)
        self.user = user or ""
        self.password = password or ""
        self.prefix = (prefix or "samsung_hub").strip().strip("/")
        self.client: Optional[mqtt.Client] = None
        self.is_connected = False
        self.command_handlers: Dict[str, Callable] = {}
        self._lock = threading.Lock()
        self.on_connected_callback: Optional[Callable] = None

    def start(self):
        self.stop()
        try:
            self.client = mqtt.Client(client_id="SamsungLocalHub_HA", protocol=mqtt.MQTTv311)
            if self.user:
                self.client.username_pw_set(self.user, self.password)

            self.client.will_set(f"{self.prefix}/status", "offline", qos=1, retain=True)
            self.client.on_connect = self._on_connect
            self.client.on_disconnect = self._on_disconnect
            self.client.on_message = self._on_message

            logger.info(f"Laczenie z brokerem MQTT {self.host}:{self.port} (prefix={self.prefix})...")
            self.client.connect_async(self.host, self.port, 60)
            self.client.loop_start()
        except Exception as e:
            logger.error(f"Blad uruchomienia klienta MQTT: {e}")

    def stop(self):
        if self.client:
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
            self.client = None
        self.is_connected = False

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self.is_connected = True
            logger.info("Polaczono z brokerem MQTT!")
            self.client.publish(f"{self.prefix}/status", "online", qos=1, retain=True)
            self.client.subscribe(f"{self.prefix}/+/set/#")
            if self.on_connected_callback:
                threading.Thread(target=self.on_connected_callback, daemon=True).start()
        else:
            logger.error(f"Blad polaczenia z MQTT, kod: {rc}")

    def _on_disconnect(self, client, userdata, rc):
        self.is_connected = False
        logger.warning(f"Rozlaczono z brokerem MQTT (kod: {rc})")

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        payload_raw = msg.payload.decode("utf-8", errors="ignore").strip()
        logger.info(f"Odebrano komende MQTT [{topic}]: {payload_raw}")

        parts = topic.split("/")
        # <prefix>/<dev_id>/set/<prop_key>[/<sub_cmd>]
        if len(parts) >= 4 and parts[0] == self.prefix and parts[2] == "set":
            dev_id = parts[1]
            prop_key = parts[3]
            sub_cmd = parts[4] if len(parts) >= 5 else None
            handler = self.command_handlers.get(dev_id) or self.command_handlers.get("*")
            if handler:
                try:
                    handler(dev_id, prop_key, payload_raw, sub_cmd)
                except Exception as e:
                    logger.error(f"Blad obslugi komendy MQTT {topic}: {e}")

    def register_command_handler(self, dev_id: str, callback: Callable):
        with self._lock:
            self.command_handlers[dev_id] = callback

    def publish_status_online(self):
        if self.client and self.is_connected:
            self.client.publish(f"{self.prefix}/status", "online", qos=1, retain=True)

    @staticmethod
    def format_mapped_payload(value: Any, extra_options: Optional[dict] = None, component: str = "sensor") -> str:
        extra = extra_options or {}
        raw_str = str(value).strip()
        raw_low = raw_str.lower()

        if component == "switch":
            is_on = (value is True) or (raw_low in ("true", "on", "1", "yes"))
            return json.dumps({"RCH1": "1" if is_on else "0"})

        if component == "climate":
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False)
            try:
                t_val = round(float(value), 1)
            except (ValueError, TypeError):
                t_val = 21.0
            return json.dumps({"in_temp": t_val, "target_temp": t_val, "work_mode": "heat"}, ensure_ascii=False)

        if component == "fan":
            is_on = (value is True) or (raw_low in ("true", "on", "1", "low", "mid", "high", "turbo", "auto"))
            return "ON" if is_on else "OFF"

        custom_on = (extra.get("payload_on") or "").strip() or "ON"
        custom_off = (extra.get("payload_off") or "").strip() or "OFF"

        if isinstance(value, bool):
            return custom_on if value else custom_off
        if component in ("binary_sensor", "light"):
            if raw_low in ("true", "on", "1", "yes"):
                return custom_on
            if raw_low in ("false", "off", "0", "no", "standby"):
                return custom_off
        return raw_str

    def publish_mapped_value(
        self,
        device_id: str,
        prop_key: str,
        value: Any,
        extra_options: Optional[dict] = None,
        component: str = "sensor",
        preset_mode: Optional[str] = None,
    ) -> str:
        payload = self.format_mapped_payload(value, extra_options, component=component)
        if not self.client or not self.is_connected:
            return payload

        topic = f"{self.prefix}/{device_id}/mapped/{prop_key}"
        self.client.publish(topic, payload, retain=True)
        if component == "climate":
            try:
                st = json.loads(payload)
                wm = str(st.get("work_mode", "off")).lower()
                act = "off" if wm == "off" else ("cooling" if wm == "cool" else "heating")
                self.client.publish(f"{topic}/action", json.dumps({"action": act}), retain=True)
            except Exception:
                pass
        elif component == "fan" and preset_mode:
            self.client.publish(f"{topic}/preset", str(preset_mode), retain=True)
        return payload

    def publish_raw_state(self, device_id: str, state: dict):
        if not self.client or not self.is_connected or not state:
            return
        topic = f"{self.prefix}/{device_id}/state"
        self.client.publish(topic, json.dumps(state, ensure_ascii=False), retain=True)

    def publish_discovery(self, topic: str, config_dict: dict):
        if not self.client or not self.is_connected:
            return
        self.client.publish(topic, json.dumps(config_dict, ensure_ascii=False), retain=True)

    def remove_discovery(self, topic: str):
        if not self.client or not self.is_connected:
            return
        self.client.publish(topic, "", retain=True)

    def wait_for_connection(self, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.is_connected:
                return True
            time.sleep(0.2)
        return False
