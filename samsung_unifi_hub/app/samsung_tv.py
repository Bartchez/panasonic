import base64
import json
import logging
import socket
import ssl
import threading
import time
import uuid
from typing import Any, Callable, Dict, Optional

import requests
import websocket

logger = logging.getLogger("SamsungTV")


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def send_wake_on_lan(mac: str, ip: str = "") -> bool:
    """Wysyła pakiet Wake-on-LAN (Magic Packet) na broadcast oraz podsieć TV."""
    clean_mac = (mac or "").replace(":", "").replace("-", "").replace(".", "").strip()
    if len(clean_mac) != 12:
        return False
    try:
        mac_bytes = bytes.fromhex(clean_mac)
        packet = b"\xff" * 6 + mac_bytes * 16
        targets = ["255.255.255.255"]
        if ip and ip.count(".") == 3:
            parts = ip.split(".")
            targets.append(f"{parts[0]}.{parts[1]}.{parts[2]}.255")
            targets.append(ip)

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for tgt in targets:
                for port in (9, 7):
                    try:
                        sock.sendto(packet, (tgt, port))
                    except Exception:
                        pass
        logger.info(f"Wyslano Wake-on-LAN do MAC={mac} (targets={targets})")
        return True
    except Exception as e:
        logger.error(f"Blad Wake-on-LAN dla {mac}: {e}")
        return False


def probe_samsung_tv(ip: str, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    """Odpytuje lokalne REST API telewizora Samsung (http://<ip>:8001/api/v2/)."""
    ip = (ip or "").strip()
    if not ip:
        return None
    url = f"http://{ip}:8001/api/v2/"
    try:
        resp = requests.get(url, timeout=timeout)
        if resp.status_code != 200:
            return None
        data = resp.json()
        dev = data.get("device") or {}
        if not dev and "name" not in data:
            return None

        power_state = str(dev.get("PowerState") or "on").lower()
        frame_support = str(dev.get("FrameTVSupport") or "false").lower() == "true"
        token_support = str(dev.get("TokenAuthSupport") or "true").lower() == "true"
        mac = str(dev.get("wifiMac") or "").upper().replace("-", ":")
        model = str(dev.get("modelName") or dev.get("model") or "Samsung TV")
        name = str(dev.get("name") or data.get("name") or model)
        tv_id = str(dev.get("id") or data.get("id") or f"tv_{ip.replace('.', '_')}")
        # Wyczyść prefix "uuid:" jeśli występuje
        if tv_id.startswith("uuid:"):
            tv_id = tv_id[5:]

        return {
            "id": f"tv_{tv_id[:16]}",
            "raw_id": tv_id,
            "name": name,
            "model": model,
            "ip": ip,
            "mac": mac,
            "power_state": power_state,
            "power": power_state == "on",
            "frame_tv": frame_support,
            "token_auth": token_support,
            "os": str(dev.get("OS") or "Tizen"),
            "online": True,
        }
    except Exception:
        return None


def _ws_url(ip: str, channel: str, client_name: str = "SamsungLocalHub", token: str = "", secure: bool = True) -> str:
    proto = "wss" if secure else "ws"
    port = 8002 if secure else 8001
    url = f"{proto}://{ip}:{port}/api/v2/channels/{channel}?name={_b64(client_name)}"
    if token:
        url += f"&token={token}"
    return url


def pair_samsung_tv(ip: str, client_name: str = "SamsungLocalHub", timeout: float = 25.0) -> Dict[str, Any]:
    """
    Łączy się z TV przez WebSocket (wss:8002) i czeka na akceptację na ekranie TV,
    zwracając zapisany token autoryzacyjny.
    """
    url = _ws_url(ip, "samsung.remote.control", client_name=client_name, secure=True)
    ws = None
    try:
        ws = websocket.create_connection(
            url,
            timeout=timeout,
            sslopt={"cert_reqs": ssl.CERT_NONE, "check_hostname": False},
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = ws.recv()
            if not raw:
                continue
            msg = json.loads(raw)
            event = msg.get("event")
            if event == "ms.channel.connect":
                token = (msg.get("data") or {}).get("token", "")
                return {"ok": True, "token": token, "message": "Sparowano z TV!" if token else "Połączono (TV nie wymagał tokenu)."}
            if event in ("ms.channel.unauthorized", "ms.channel.timeOut"):
                return {"ok": False, "error": f"TV odrzucił parowanie ({event}). Zaakceptuj komunikat na ekranie TV."}
        return {"ok": False, "error": "Upłynął czas oczekiwania na akceptację na ekranie TV."}
    except Exception as e:
        return {"ok": False, "error": f"Błąd połączenia WebSocket z TV {ip}: {e}"}
    finally:
        if ws:
            try:
                ws.close()
            except Exception:
                pass


def send_tv_key(ip: str, key: str, token: str = "", client_name: str = "SamsungLocalHub", timeout: float = 6.0) -> Dict[str, Any]:
    """Wysyła klawisz pilota (np. KEY_POWER, KEY_VOLUP, KEY_MUTE) do TV Samsung."""
    key = (key or "").strip().upper()
    if not key.startswith("KEY_"):
        key = f"KEY_{key}"
    url = _ws_url(ip, "samsung.remote.control", client_name=client_name, token=token, secure=True)
    ws = None
    try:
        ws = websocket.create_connection(
            url,
            timeout=timeout,
            sslopt={"cert_reqs": ssl.CERT_NONE, "check_hostname": False},
        )
        # Odbierz powitanie ms.channel.connect
        try:
            welcome_raw = ws.recv()
            welcome = json.loads(welcome_raw) if welcome_raw else {}
            new_token = (welcome.get("data") or {}).get("token")
            if welcome.get("event") == "ms.channel.unauthorized":
                return {"ok": False, "error": "Brak autoryzacji (wymagane parowanie TV)."}
        except Exception:
            new_token = None

        payload = {
            "method": "ms.remote.control",
            "params": {
                "Cmd": "Click",
                "DataOfCmd": key,
                "Option": "false",
                "TypeOfRemote": "SendRemoteKey",
            },
        }
        ws.send(json.dumps(payload))
        time.sleep(0.15)
        return {"ok": True, "key": key, "token": new_token or token}
    except Exception as e:
        return {"ok": False, "error": f"Błąd wysyłania klawisza {key} do {ip}: {e}"}
    finally:
        if ws:
            try:
                ws.close()
            except Exception:
                pass


def _art_mode_request(ip: str, token: str, request_payload: dict, timeout: float = 6.0) -> Dict[str, Any]:
    """Komunikacja z kanałem Art Mode (Samsung The Frame)."""
    url = _ws_url(ip, "com.samsung.art-app", client_name="SamsungLocalHub", token=token, secure=True)
    ws = None
    try:
        ws = websocket.create_connection(
            url,
            timeout=timeout,
            sslopt={"cert_reqs": ssl.CERT_NONE, "check_hostname": False},
        )
        # Odbierz ms.channel.connect i ms.channel.ready
        for _ in range(2):
            try:
                raw = ws.recv()
                msg = json.loads(raw)
                if msg.get("event") == "ms.channel.unauthorized":
                    return {"ok": False, "error": "Brak autoryzacji Art Mode (sparuj TV)."}
                if msg.get("event") == "ms.channel.ready":
                    break
            except Exception:
                break

        req_id = str(uuid.uuid4())
        request_payload["id"] = req_id
        emit_msg = {
            "method": "ms.channel.emit",
            "params": {
                "event": "art_app_request",
                "to": "host",
                "data": json.dumps(request_payload),
            },
        }
        ws.send(json.dumps(emit_msg))

        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = ws.recv()
            if not raw:
                continue
            msg = json.loads(raw)
            if msg.get("event") == "d2d_service_message":
                inner = json.loads(msg.get("data") or "{}")
                return {"ok": True, "data": inner}
        return {"ok": True, "data": {}}
    except Exception as e:
        return {"ok": False, "error": f"Błąd Art Mode ({ip}): {e}"}
    finally:
        if ws:
            try:
                ws.close()
            except Exception:
                pass


def set_tv_art_mode(ip: str, token: str, enabled: bool) -> Dict[str, Any]:
    return _art_mode_request(
        ip,
        token,
        {"request": "set_artmode_status", "value": "on" if enabled else "off"},
    )


def get_tv_art_mode(ip: str, token: str) -> Optional[bool]:
    res = _art_mode_request(ip, token, {"request": "get_artmode_status"}, timeout=3.0)
    if res.get("ok"):
        val = str((res.get("data") or {}).get("value") or "").lower()
        if val in ("on", "true", "1"):
            return True
        if val in ("off", "false", "0"):
            return False
    return None


class SamsungTVManager:
    """Zarządza cyklicznym odpytywaniem TV Samsung w sieci LAN i wysyłaniem komend."""

    def __init__(self, get_devices_fn: Callable[[], Dict[str, Any]], on_status_update: Callable[[str, Dict[str, Any]], None]):
        self.get_devices_fn = get_devices_fn
        self.on_status_update = on_status_update
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="SamsungTVPoller")
        self._thread.start()
        logger.info("Uruchomiono SamsungTVManager (polling LAN co 10s)")

    def stop(self):
        self._stop_event.set()

    def _poll_loop(self):
        while not self._stop_event.is_set():
            try:
                devs = dict(self.get_devices_fn())
                for dev_id, dev in devs.items():
                    if dev.get("type") != "tv":
                        continue
                    ip = (dev.get("ip") or "").strip()
                    if not ip:
                        continue
                    self.poll_single(dev_id, dev)
            except Exception as e:
                logger.error(f"Blad petli SamsungTVManager: {e}")
            self._stop_event.wait(10.0)

    def poll_single(self, dev_id: str, dev: Dict[str, Any]) -> Dict[str, Any]:
        ip = (dev.get("ip") or "").strip()
        info = probe_samsung_tv(ip, timeout=2.0)
        if info:
            state = {
                "online": True,
                "power": info["power"],
                "power_state": info["power_state"],
                "model": info["model"],
                "frame_tv": info["frame_tv"],
            }
            if info["mac"] and not dev.get("mac"):
                state["mac"] = info["mac"]
            if info["frame_tv"] and dev.get("token") and info["power_state"] == "standby":
                # W The Frame w stanie standby może być aktywny Art Mode
                art = get_tv_art_mode(ip, dev.get("token", ""))
                if art is not None:
                    state["art_mode"] = art
            elif info["frame_tv"] and info["power"]:
                state["art_mode"] = False
            self.on_status_update(dev_id, state)
            return state
        else:
            state = {
                "online": False,
                "power": False,
                "power_state": "off",
            }
            self.on_status_update(dev_id, state)
            return state

    def handle_command(self, dev: Dict[str, Any], prop: str, value: str) -> Dict[str, Any]:
        ip = (dev.get("ip") or "").strip()
        mac = (dev.get("mac") or "").strip()
        token = (dev.get("token") or "").strip()
        val_low = str(value).strip().lower()

        if prop == "power":
            want_on = val_low in ("1", "on", "true", "yes")
            if want_on:
                if mac:
                    send_wake_on_lan(mac, ip)
                # Jeśli TV odpowiada po HTTP w standby, wyślij dodatkowo KEY_POWER
                info = probe_samsung_tv(ip, timeout=1.5)
                if info and not info["power"]:
                    return send_tv_key(ip, "KEY_POWER", token=token)
                return {"ok": True, "action": "wol_sent"}
            else:
                info = probe_samsung_tv(ip, timeout=1.5)
                if info and info["power"]:
                    return send_tv_key(ip, "KEY_POWER", token=token)
                return {"ok": True, "action": "already_off"}

        if prop == "art_mode":
            want_art = val_low in ("1", "on", "true", "yes")
            return set_tv_art_mode(ip, token, want_art)

        if prop == "mute":
            return send_tv_key(ip, "KEY_MUTE", token=token)

        if prop == "volume_up":
            return send_tv_key(ip, "KEY_VOLUP", token=token)

        if prop == "volume_down":
            return send_tv_key(ip, "KEY_VOLDOWN", token=token)

        if prop == "key":
            return send_tv_key(ip, value, token=token)

        return {"ok": False, "error": f"Nieznana właściwość TV: {prop}"}
