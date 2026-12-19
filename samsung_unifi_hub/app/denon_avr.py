import logging
import socket
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, Optional

import requests

logger = logging.getLogger("DenonAVR")

DENON_SOURCES = [
    "SAT/CBL", "BD", "DVD", "GAME", "MPLAY", "TV", "CD",
    "TUNER", "NET", "BT", "PHONO", "AUX1", "AUX2", "IRP",
]


def _xml_val(root: ET.Element, tag: str) -> Optional[str]:
    el = root.find(f".//{tag}/value")
    if el is not None and el.text is not None:
        return el.text.strip()
    el2 = root.find(f".//{tag}")
    if el2 is not None and el2.text is not None:
        return el2.text.strip()
    return None


def _format_mac(raw_mac: str) -> str:
    clean = (raw_mac or "").replace(":", "").replace("-", "").strip().upper()
    if len(clean) == 12:
        return ":".join(clean[i:i + 2] for i in range(0, 12, 2))
    return raw_mac.upper()


def _parse_denon_volume(raw_vol: Optional[str]) -> tuple[Optional[float], Optional[int]]:
    """Konwertuje MasterVolume z XML (np. '-39.0' dB lub '--') na (volume_db, volume_abs 0..98)."""
    if not raw_vol or raw_vol == "--":
        return (-80.0, 0)
    try:
        db = float(raw_vol)
        # W Denon: 0.0 dB = 80 na skali 0..98, -80.0 dB = 0
        vol_abs = max(0, min(98, int(round(db + 80.0))))
        return (round(db, 1), vol_abs)
    except (ValueError, TypeError):
        return (None, None)


def probe_denon_avr(ip: str, timeout: float = 1.8) -> Optional[Dict[str, Any]]:
    """Wykrywa amplituner Denon/Marantz po HTTP XML (port 8080 lub 80)."""
    ip = (ip or "").strip()
    if not ip:
        return None

    for port in (8080, 80):
        try:
            r = requests.get(f"http://{ip}:{port}/goform/formMainZone_MainZoneXmlStatusLite.xml", timeout=timeout)
            if r.status_code != 200 or "<Power>" not in r.text:
                continue
            root = ET.fromstring(r.text)
            pwr = (_xml_val(root, "Power") or "STANDBY").upper()
            src = _xml_val(root, "InputFuncSelect") or ""
            mute = (_xml_val(root, "Mute") or "off").lower()
            vol_db, vol_abs = _parse_denon_volume(_xml_val(root, "MasterVolume"))

            model = "Denon AVR"
            mac = ""
            try:
                r_info = requests.get(f"http://{ip}:{port}/goform/Deviceinfo.xml", timeout=timeout)
                if r_info.status_code == 200 and "<ModelName>" in r_info.text:
                    info_root = ET.fromstring(r_info.text)
                    model = _xml_val(info_root, "ModelName") or model
                    mac = _format_mac(_xml_val(info_root, "MacAddress") or "")
            except Exception:
                pass

            # Opcjonalnie strefa 2
            z2_pwr = None
            try:
                r_z2 = requests.get(f"http://{ip}:{port}/goform/formZone2_Zone2XmlStatusLite.xml", timeout=1.0)
                if r_z2.status_code == 200 and "<Power>" in r_z2.text:
                    z2_root = ET.fromstring(r_z2.text)
                    z2_pwr = (_xml_val(z2_root, "Power") or "OFF").upper() == "ON"
            except Exception:
                pass

            dev_id = f"denon_{mac.replace(':', '')[:12].lower()}" if mac else f"denon_{ip.replace('.', '_')}"
            state: Dict[str, Any] = {
                "online": True,
                "power": pwr == "ON",
                "source": src,
                "mute": mute == "on",
            }
            if vol_abs is not None:
                state["volume"] = vol_abs
                state["volume_db"] = vol_db
            if z2_pwr is not None:
                state["zone2_power"] = z2_pwr

            return {
                "id": dev_id,
                "name": f"Denon {model}" if not model.lower().startswith("denon") else model,
                "type": "denon",
                "model": model,
                "ip": ip,
                "http_port": port,
                "mac": mac,
                "state": state,
            }
        except Exception:
            continue
    return None


def send_denon_raw(ip: str, cmd: str, http_port: int = 8080, timeout: float = 3.0) -> Dict[str, Any]:
    """Wysyła komendę Denon (np. PWON, PWSTANDBY, MV45, MUON, SISAT/CBL) przez HTTP lub Telnet:23."""
    cmd = (cmd or "").strip()
    if not cmd:
        return {"ok": False, "error": "Pusta komenda Denon"}

    # 1. HTTP Direct API
    try:
        url = f"http://{ip}:{http_port}/goform/formiPhoneAppDirect.xml?{cmd}"
        r = requests.get(url, timeout=timeout)
        if r.status_code == 200:
            return {"ok": True, "via": "http", "cmd": cmd}
    except Exception as e:
        logger.debug(f"Denon HTTP {ip}:{http_port} {cmd} blad: {e}")

    # 2. Fallback Telnet port 23
    try:
        with socket.create_connection((ip, 23), timeout=timeout) as s:
            s.sendall(f"{cmd}\r".encode("ascii"))
            time.sleep(0.1)
        return {"ok": True, "via": "telnet", "cmd": cmd}
    except Exception as e:
        return {"ok": False, "error": f"Błąd wysyłania komendy {cmd} do Denon {ip}: {e}"}


class DenonAVRManager:
    """Cyklicznie odpytuje amplitunery Denon/Marantz po LAN i obsługuje komendy z MQTT/UI."""

    def __init__(self, get_devices_fn: Callable[[], Dict[str, Any]], on_status_update: Callable[[str, Dict[str, Any]], None]):
        self.get_devices_fn = get_devices_fn
        self.on_status_update = on_status_update
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="DenonAVRPoller")
        self._thread.start()
        logger.info("Uruchomiono DenonAVRManager (polling LAN co 6s)")

    def stop(self):
        self._stop_event.set()

    def _poll_loop(self):
        while not self._stop_event.is_set():
            try:
                devs = dict(self.get_devices_fn())
                for dev_id, dev in devs.items():
                    if dev.get("type") != "denon":
                        continue
                    self.poll_single(dev_id, dev)
            except Exception as e:
                logger.error(f"Blad petli DenonAVRManager: {e}")
            self._stop_event.wait(6.0)

    def poll_single(self, dev_id: str, dev: Dict[str, Any]) -> Dict[str, Any]:
        ip = (dev.get("ip") or "").strip()
        info = probe_denon_avr(ip, timeout=2.0)
        if info:
            st = info["state"]
            self.on_status_update(dev_id, st)
            return st
        st = {"online": False}
        self.on_status_update(dev_id, st)
        return st

    def handle_command(self, dev: Dict[str, Any], prop: str, value: Any) -> Dict[str, Any]:
        ip = (dev.get("ip") or "").strip()
        port = int(dev.get("http_port") or 8080)
        val_str = str(value).strip()
        val_low = val_str.lower()

        if prop == "power":
            cmd = "PWON" if val_low in ("1", "on", "true", "yes") else "PWSTANDBY"
        elif prop == "zone2_power":
            cmd = "Z2ON" if val_low in ("1", "on", "true", "yes") else "Z2OFF"
        elif prop == "mute":
            cmd = "MUON" if val_low in ("1", "on", "true", "yes") else "MUOFF"
        elif prop == "volume_up":
            cmd = "MVUP"
        elif prop == "volume_down":
            cmd = "MVDOWN"
        elif prop == "volume":
            try:
                v = max(0, min(98, int(round(float(val_str)))))
                cmd = f"MV{v:02d}"
            except ValueError:
                return {"ok": False, "error": f"Nieprawidłowa głośność: {value}"}
        elif prop == "source":
            src_up = val_str.upper()
            cmd = src_up if src_up.startswith("SI") else f"SI{src_up}"
        elif prop == "sound_mode":
            sm_up = val_str.upper()
            cmd = sm_up if sm_up.startswith("MS") else f"MS{sm_up}"
        elif prop == "raw":
            cmd = val_str.upper()
        else:
            return {"ok": False, "error": f"Nieobsługiwana komenda Denon: {prop}"}

        res = send_denon_raw(ip, cmd, http_port=port)
        if res.get("ok"):
            threading.Timer(0.6, self.poll_single, args=(dev["id"], dev)).start()
        return res
