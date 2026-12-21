import hashlib
import logging
from typing import Any, Dict

logger = logging.getLogger("MQTTDiscovery")


class MQTTDiscoveryBuilder:
    """
    Standard MQTT Discovery kompatybilny 1:1 z Tuya UniFi Hub oraz F&Home (F&F Filipowski):
    - switch  -> F&Home r1s1_wp (JSON {"RCH1":"1"} / {"RCH1":"0"})
    - climate -> F&Home thermo_w_lcd (JSON {"in_temp":...,"target_temp":...,"work_mode":...})
    - sensor / binary_sensor / fan / light -> natywny Home Assistant MQTT Discovery
    """

    @staticmethod
    def build_config(
        prefix: str,
        component: str,
        device_id: str,
        device_name: str,
        prop_key: str,
        prop_name: str,
        extra_options: Dict[str, Any] = None,
    ) -> tuple[str, dict]:
        extra = extra_options or {}
        prefix = (prefix or "samsung_hub").strip().strip("/")
        base_topic = f"{prefix}/{device_id}"
        lwt_topic = f"{prefix}/status"

        device_hex_id = hashlib.md5(str(device_id).encode("utf-8")).hexdigest()[:12].upper()
        safe_prop = str(prop_key).replace("/", "_").replace(" ", "_")
        unique_id = f"samsung_{device_id}_{safe_prop}"
        discovery_topic = f"homeassistant/{component}/{unique_id}/config"
        state_topic = f"{base_topic}/mapped/{safe_prop}"
        cmd_topic = f"{base_topic}/set/{safe_prop}"

        dev_name = (device_name or "").strip() or f"Samsung {device_id}"
        entity_display_name = (prop_name or "").strip() or f"{dev_name} {prop_key}"
        model = extra.get("model") or "Samsung Local"

        device_info = {
            "identifiers": [device_hex_id],
            "name": dev_name,
            "manufacturer": "Samsung (Local MQTT Hub)",
            "model": model,
        }

        config: Dict[str, Any] = {
            "name": entity_display_name,
            "unique_id": unique_id,
            "state_topic": state_topic,
            "availability_topic": lwt_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device_info,
        }

        custom_on = (extra.get("payload_on") or "").strip() or "ON"
        custom_off = (extra.get("payload_off") or "").strip() or "OFF"

        if component == "switch":
            ch_num = str((int(hashlib.md5(safe_prop.encode("utf-8")).hexdigest()[:4], 16) % 99) + 1)
            sw_uid = f"{device_hex_id}_ch-{ch_num}"
            sw_disc_topic = f"homeassistant/switch/{sw_uid}/config"
            sw_cfg = {
                "device": {
                    "name": dev_name,
                    "mdl": "r1s1_wp",
                    "ids": device_hex_id,
                    "mf": "F&F Filipowski Sp. k.",
                    "hw": "0.1",
                    "sw": "v1.18.23_dev",
                },
                "name": entity_display_name,
                "uniq_id": sw_uid,
                "ret": False,
                "val_tpl": "{{value_json.RCH1|default('')}}",
                "stat_t": state_topic,
                "avty_t": lwt_topic,
                "cmd_t": cmd_topic,
                "opt": False,
                "pl_on": "1",
                "pl_off": "0",
                "stat_on": "1",
                "stat_off": "0",
            }
            return sw_disc_topic, sw_cfg

        if component == "climate":
            # F&Home (thermo_w_lcd) wymaga dokładnie 12-znakowego HEX ID jako object_id w topicu, device.ids oraz uniq_id (<HEX>_climate)
            if safe_prop == "climate":
                clim_hex_id = device_hex_id
            else:
                clim_hex_id = hashlib.md5(f"{device_id}_{safe_prop}".encode("utf-8")).hexdigest()[:12].upper()
            clim_disc_topic = f"homeassistant/climate/{clim_hex_id}/config"
            try:
                min_t = float(extra.get("min_temp")) if str(extra.get("min_temp", "")).strip() != "" else 5.0
            except (ValueError, TypeError):
                min_t = 5.0
            try:
                max_t = float(extra.get("max_temp")) if str(extra.get("max_temp", "")).strip() != "" else 35.0
            except (ValueError, TypeError):
                max_t = 35.0
            try:
                step_t = float(extra.get("temp_step")) if str(extra.get("temp_step", "")).strip() != "" else 0.5
            except (ValueError, TypeError):
                step_t = 0.5
            clim_cfg = {
                "device": {
                    "name": dev_name if safe_prop == "climate" else (entity_display_name or dev_name),
                    "mdl": "thermo_w_lcd",
                    "ids": clim_hex_id,
                    "mf": "F&F Filipowski Sp. k.",
                    "hw": "1.0",
                    "sw": "v1.19.0_dev",
                },
                "name": entity_display_name or "THERMO",
                "uniq_id": f"{clim_hex_id}_climate",
                "avty_t": lwt_topic,
                "curr_temp_t": state_topic,
                "curr_temp_tpl": "{{value_json.in_temp}}",
                "temp_cmd_t": f"{cmd_topic}/temp",
                "temp_stat_t": state_topic,
                "temp_stat_tpl": "{{value_json.target_temp}}",
                "max_temp": max_t,
                "min_temp": min_t,
                "temp_step": step_t,
                "temp_unit": "C",
                "mode_stat_t": state_topic,
                "mode_cmd_t": f"{cmd_topic}/mode",
                "mode_stat_tpl": "{{value_json.work_mode}}",
                "opt": False,
                "power_command_topic": f"{cmd_topic}/power",
                "act_t": f"{state_topic}/action",
                "act_tpl": "{{value_json.action}}",
                "modes": ["off", "heat", "cool"],
            }
            return clim_disc_topic, clim_cfg

        if component == "fan":
            config.update({
                "command_topic": cmd_topic,
                "payload_on": "ON",
                "payload_off": "OFF",
                "preset_mode_state_topic": f"{state_topic}/preset",
                "preset_mode_command_topic": f"{cmd_topic}/preset",
                "preset_modes": ["auto", "low", "mid", "high", "turbo"],
            })
            return discovery_topic, config

        if component == "light":
            config.update({
                "command_topic": cmd_topic,
                "payload_on": custom_on,
                "payload_off": custom_off,
            })
            return discovery_topic, config

        if component == "number":
            config.update({
                "command_topic": cmd_topic,
                "min": float(extra.get("min", 0)),
                "max": float(extra.get("max", 100)),
                "step": float(extra.get("step", 1)),
            })
            if extra.get("unit"):
                config["unit_of_measurement"] = extra["unit"]
            return discovery_topic, config

        if component == "select":
            config.update({
                "command_topic": cmd_topic,
                "options": extra.get("options") or ["SAT/CBL", "BD", "DVD", "GAME", "MPLAY", "TV", "CD", "NET", "BT"],
            })
            return discovery_topic, config

        if component in ("sensor", "binary_sensor"):
            unit = (extra.get("unit") or "").strip()
            dev_class = (extra.get("device_class") or "").strip()
            if unit:
                config["unit_of_measurement"] = unit
            if dev_class:
                config["device_class"] = dev_class
            if component == "binary_sensor":
                config["payload_on"] = custom_on
                config["payload_off"] = custom_off

        return discovery_topic, config
