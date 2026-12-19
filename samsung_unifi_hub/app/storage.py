import os
import json
import logging
from typing import Dict, Any

logger = logging.getLogger("ConfigManager")

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
CONFIG_FILE = os.path.join(DATA_DIR, "settings.json")
DEVICES_FILE = os.path.join(DATA_DIR, "devices.json")
GATEWAYS_FILE = os.path.join(DATA_DIR, "gateways.json")
MAPPINGS_FILE = os.path.join(DATA_DIR, "mappings.json")
GROUPS_FILE = os.path.join(DATA_DIR, "groups.json")


def ensure_data_dir():
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR, exist_ok=True)


class Storage:
    @staticmethod
    def load_settings() -> Dict[str, Any]:
        ensure_data_dir()
        ha_options_file = "/data/options.json"
        defaults = {
            "mqtt_host": "192.168.1.21",
            "mqtt_port": 1883,
            "mqtt_user": "",
            "mqtt_password": "",
            "mqtt_prefix": "samsung_hub",
            "unifi_host": "192.168.1.2",
            "unifi_port": 443,
            "unifi_api_key": "",
            "unifi_user": "",
            "unifi_password": "",
            "unifi_site": "default",
            "unifi_verify_ssl": False,
            "smartthings_token": "",
            "smartthings_poll_interval": 30,
        }

        if os.path.exists(ha_options_file):
            try:
                with open(ha_options_file, "r", encoding="utf-8") as f:
                    ha_opts = json.load(f)
                    defaults.update(ha_opts)
            except Exception as e:
                logger.error(f"Blad odczytu /data/options.json: {e}")

        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    defaults.update(saved)
            except Exception as e:
                logger.error(f"Blad odczytu settings.json: {e}")

        return defaults

    @staticmethod
    def save_settings(data: Dict[str, Any]):
        ensure_data_dir()
        current = Storage.load_settings()
        current.update(data)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(current, f, indent=2, ensure_ascii=False)

    @staticmethod
    def _load_json(path: str) -> Dict[str, Any]:
        ensure_data_dir()
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, dict) else {}
            except Exception as e:
                logger.error(f"Blad odczytu {path}: {e}")
        return {}

    @staticmethod
    def _save_json(path: str, data: Dict[str, Any]):
        ensure_data_dir()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    @staticmethod
    def load_devices() -> Dict[str, Any]:
        return Storage._load_json(DEVICES_FILE)

    @staticmethod
    def save_devices(devices: Dict[str, Any]):
        Storage._save_json(DEVICES_FILE, devices)

    @staticmethod
    def load_gateways() -> Dict[str, Any]:
        return Storage._load_json(GATEWAYS_FILE)

    @staticmethod
    def save_gateways(gateways: Dict[str, Any]):
        Storage._save_json(GATEWAYS_FILE, gateways)

    @staticmethod
    def load_mappings() -> Dict[str, Any]:
        return Storage._load_json(MAPPINGS_FILE)

    @staticmethod
    def save_mappings(mappings: Dict[str, Any]):
        Storage._save_json(MAPPINGS_FILE, mappings)

    @staticmethod
    def load_groups() -> Dict[str, Any]:
        return Storage._load_json(GROUPS_FILE)

    @staticmethod
    def save_groups(groups: Dict[str, Any]):
        Storage._save_json(GROUPS_FILE, groups)
