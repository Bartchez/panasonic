import asyncio
import logging
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional

import requests

logger = logging.getLogger("GoogleCastATV")

try:
    import pychromecast
except Exception:
    pychromecast = None

try:
    from androidtvremote2 import AndroidTVRemote
except Exception:
    AndroidTVRemote = None


def _check_tcp(ip: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except Exception:
        return False


def probe_google_device(ip: str, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    """
    Wykrywa urządzenia Google Cast (Chromecast, Nest, głośniki) oraz Android TV / Google TV
    (np. Mi Projector, Chromecast z Google TV) po lokalnym API :8008 i portach :6466/:6467.
    """
    ip = (ip or "").strip()
    if not ip:
        return None

    cast_name = ""
    mac = ""
    model = ""
    has_cast = False

    try:
        r = requests.get(f"http://{ip}:8008/setup/eureka_info", timeout=timeout)
        if r.status_code == 200:
            data = r.json()
            cast_name = (data.get("name") or "").strip()
            mac = (data.get("mac_address") or "").upper().replace("-", ":")
            if mac == "00:00:00:00:00:00":
                mac = ""
            model = (data.get("detail") or {}).get("model_name") or data.get("model_name") or ""
            has_cast = True
    except Exception:
        pass

    has_atv = _check_tcp(ip, 6466, timeout=0.6) or _check_tcp(ip, 6467, timeout=0.6)
    if not has_cast and not has_atv:
        return None

    is_atv = has_atv
    dev_kind = "androidtv" if is_atv else "chromecast"
    if not model:
        model = "Android TV / Google TV" if is_atv else "Google Cast"
    name = cast_name or f"{model} ({ip})"
    dev_id = f"google_{mac.replace(':', '')[:12].lower()}" if mac else f"google_{ip.replace('.', '_')}"

    return {
        "id": dev_id,
        "name": name,
        "type": "google",
        "google_kind": dev_kind,
        "has_androidtv": is_atv,
        "has_cast": has_cast,
        "model": model,
        "ip": ip,
        "mac": mac,
        "atv_paired": False,
        "state": {"online": True},
    }


class GoogleCastATVManager:
    """
    Zarządza lokalnym sterowaniem:
    - Google Cast (pychromecast) dla Chromecastów / głośników / projektorów
    - Android TV Remote v2 (androidtvremote2) dla projektora Mi (MiProjA1) i Google TV (Pergola)
    """

    def __init__(
        self,
        data_dir: str,
        get_devices_fn: Callable[[], Dict[str, Any]],
        on_status_update: Callable[[str, Dict[str, Any]], None],
    ):
        self.data_dir = data_dir
        self.cert_path = os.path.join(data_dir, "androidtv_cert.pem")
        self.key_path = os.path.join(data_dir, "androidtv_key.pem")
        self.get_devices_fn = get_devices_fn
        self.on_status_update = on_status_update

        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._atv_clients: Dict[str, Any] = {}
        self._atv_pairing: Dict[str, Any] = {}

    def start(self):
        self._stop_event.clear()
        if not self._loop_thread or not self._loop_thread.is_alive():
            self._loop = asyncio.new_event_loop()
            self._loop_thread = threading.Thread(target=self._run_async_loop, daemon=True, name="AndroidTVLoop")
            self._loop_thread.start()
        if not self._poll_thread or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True, name="GoogleCastPoller")
            self._poll_thread.start()
        logger.info("Uruchomiono GoogleCastATVManager")

    def stop(self):
        self._stop_event.set()
        if self._loop and self._loop.is_running():
            for client in list(self._atv_clients.values()):
                try:
                    self._loop.call_soon_threadsafe(client.disconnect)
                except Exception:
                    pass
            self._loop.call_soon_threadsafe(self._loop.stop)

    def _run_async_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _run_coro(self, coro, timeout: float = 15.0):
        if not self._loop or not self._loop.is_running():
            return {"ok": False, "error": "Pętla Android TV nie działa"}
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    # -------------------------------------------------------------------------
    # Android TV Remote v2 (MiProjA1, Pergola)
    # -------------------------------------------------------------------------

    async def _ensure_atv_connected(self, dev_id: str, ip: str):
        if AndroidTVRemote is None:
            raise RuntimeError("Brak biblioteki androidtvremote2")
        os.makedirs(self.data_dir, exist_ok=True)
        client = self._atv_clients.get(dev_id)
        if client and getattr(client, "is_on", None) is not None:
            return client

        client = AndroidTVRemote(
            client_name="SamsungLocalHub",
            certfile=self.cert_path,
            keyfile=self.key_path,
            host=ip,
        )
        await client.async_generate_cert_if_missing()

        def _on_is_on(is_on: bool):
            self.on_status_update(dev_id, {"online": True, "power": bool(is_on)})

        def _on_app(app_name: str):
            self.on_status_update(dev_id, {"online": True, "app_name": app_name or ""})

        def _on_vol(vol_info: dict):
            upd = {"online": True}
            if isinstance(vol_info, dict):
                if "volume_level" in vol_info:
                    upd["volume"] = int(vol_info["volume_level"])
                if "volume_muted" in vol_info:
                    upd["mute"] = bool(vol_info["volume_muted"])
            self.on_status_update(dev_id, upd)

        client.add_is_on_updated_callback(_on_is_on)
        client.add_current_app_updated_callback(_on_app)
        client.add_volume_info_updated_callback(_on_vol)

        await client.async_connect()
        self._atv_clients[dev_id] = client
        # Opublikuj początkowy stan
        self.on_status_update(dev_id, {
            "online": True,
            "power": bool(client.is_on),
            "app_name": client.current_app or "",
        })
        return client

    def start_atv_pairing(self, dev_id: str, ip: str) -> Dict[str, Any]:
        if AndroidTVRemote is None:
            return {"ok": False, "error": "Brak biblioteki androidtvremote2 w kontenerze"}

        async def _do():
            os.makedirs(self.data_dir, exist_ok=True)
            remote = AndroidTVRemote(
                client_name="SamsungLocalHub",
                certfile=self.cert_path,
                keyfile=self.key_path,
                host=ip,
            )
            await remote.async_generate_cert_if_missing()
            await remote.async_start_pairing()
            self._atv_pairing[dev_id] = remote
            return {"ok": True, "message": "Na ekranie urządzenia pojawił się 6-znakowy kod PIN. Wpisz go poniżej."}

        try:
            return self._run_coro(_do(), timeout=15.0)
        except Exception as e:
            return {"ok": False, "error": f"Błąd rozpoczęcia parowania Android TV ({ip}): {e}"}

    def finish_atv_pairing(self, dev_id: str, ip: str, pin: str) -> Dict[str, Any]:
        pin = (pin or "").strip()
        if not pin:
            return {"ok": False, "error": "Wpisz kod PIN z ekranu"}

        async def _do():
            remote = self._atv_pairing.pop(dev_id, None)
            if not remote:
                return {"ok": False, "error": "Najpierw kliknij 'Paruj Android TV', aby wyświetlić kod PIN"}
            await remote.async_finish_pairing(pin)
            await self._ensure_atv_connected(dev_id, ip)
            return {"ok": True, "message": "Sparowano z Android TV! Certyfikat zapisany na stałe."}

        try:
            return self._run_coro(_do(), timeout=15.0)
        except Exception as e:
            return {"ok": False, "error": f"Błąd potwierdzenia PIN ({ip}): {e}"}

    def _send_atv_command(self, dev: Dict[str, Any], prop: str, value: Any) -> Dict[str, Any]:
        dev_id = dev["id"]
        ip = dev["ip"]
        val_str = str(value).strip()
        val_low = val_str.lower()

        async def _do():
            client = await self._ensure_atv_connected(dev_id, ip)
            if prop == "power":
                want_on = val_low in ("1", "on", "true", "yes")
                if client.is_on != want_on:
                    client.send_key_command("POWER")
                return {"ok": True, "power": want_on}
            if prop == "mute":
                client.send_key_command("MUTE")
                return {"ok": True}
            if prop == "volume_up":
                client.send_key_command("VOLUME_UP")
                return {"ok": True}
            if prop == "volume_down":
                client.send_key_command("VOLUME_DOWN")
                return {"ok": True}
            if prop == "key":
                client.send_key_command(val_str.upper())
                return {"ok": True, "key": val_str.upper()}
            if prop == "launch_app":
                client.send_launch_app_command(val_str)
                return {"ok": True, "app": val_str}
            return {"ok": False, "error": f"Nieznana komenda Android TV: {prop}"}

        try:
            return self._run_coro(_do(), timeout=12.0)
        except Exception as e:
            self._atv_clients.pop(dev_id, None)
            return {"ok": False, "error": f"Błąd Android TV ({ip}): {e}"}

    # -------------------------------------------------------------------------
    # Google Cast (Chromecast / głośniki / fallback)
    # -------------------------------------------------------------------------

    def _get_cast(self, ip: str, timeout: float = 5.0):
        if pychromecast is None:
            return None
        try:
            cast = pychromecast.get_chromecast_from_host((ip, 8009, None, None, None), timeout=timeout)
            cast.wait(timeout=timeout)
            return cast
        except Exception as e:
            logger.debug(f"Blad polaczenia Google Cast {ip}: {e}")
            return None

    def poll_single(self, dev_id: str, dev: Dict[str, Any]) -> Dict[str, Any]:
        ip = (dev.get("ip") or "").strip()
        if not ip:
            return dev.get("state", {})

        # Jeśli sparowany Android TV — upewnij się, że ma połączenie live
        if dev.get("has_androidtv") and dev.get("atv_paired") and dev_id not in self._atv_clients:
            try:
                self._run_coro(self._ensure_atv_connected(dev_id, ip), timeout=8.0)
            except Exception as e:
                logger.debug(f"ATV reconnect {ip}: {e}")

        # Odpytaj Google Cast (działa zawsze bez parowania!)
        cast = self._get_cast(ip, timeout=4.0)
        if cast:
            try:
                st = cast.status
                mc = cast.media_controller
                app_name = (st.display_name if st else "") or ""
                is_active = bool(app_name and app_name.lower() not in ("backdrop", "ambient mode"))
                vol = int(round((st.volume_level if st else 0.0) * 100))
                muted = bool(st.volume_muted) if st else False
                title = (mc.status.title if mc and mc.status else "") or ""
                update: Dict[str, Any] = {
                    "online": True,
                    "is_active": is_active,
                    "app_name": app_name or "Bezczynny",
                    "media_title": title,
                    "volume": vol,
                    "mute": muted,
                }
                if not dev.get("has_androidtv"):
                    update["power"] = is_active
                self.on_status_update(dev_id, update)
                return update
            finally:
                try:
                    cast.disconnect()
                except Exception:
                    pass
        else:
            # Sprawdź chociaż port 8008 lub 6466
            alive = _check_tcp(ip, 8008, 0.8) or _check_tcp(ip, 6466, 0.8)
            update = {"online": alive}
            if not alive:
                update["is_active"] = False
                if not dev.get("has_androidtv"):
                    update["power"] = False
            self.on_status_update(dev_id, update)
            return update

    def _poll_loop(self):
        while not self._stop_event.is_set():
            try:
                devs = dict(self.get_devices_fn())
                for dev_id, dev in devs.items():
                    if dev.get("type") != "google":
                        continue
                    self.poll_single(dev_id, dev)
            except Exception as e:
                logger.error(f"Blad petli GoogleCastATVManager: {e}")
            self._stop_event.wait(15.0)

    def handle_command(self, dev: Dict[str, Any], prop: str, value: Any) -> Dict[str, Any]:
        ip = (dev.get("ip") or "").strip()
        val_str = str(value).strip()
        val_low = val_str.lower()

        # Dla sparowanego Android TV: power, key, launch_app, volume_up/down idą przez Android TV Remote v2
        if dev.get("has_androidtv") and dev.get("atv_paired") and prop in ("power", "key", "launch_app", "volume_up", "volume_down"):
            return self._send_atv_command(dev, prop, value)

        # Pozostałe komendy (volume 0-100, mute, play, pause, stop, quit, play_url) przez Google Cast
        cast = self._get_cast(ip, timeout=5.0)
        if not cast:
            if dev.get("has_androidtv") and not dev.get("atv_paired"):
                return {"ok": False, "error": "Urządzenie nie odpowiada po Cast — sparuj Android TV przyciskiem 'Paruj PIN'."}
            return {"ok": False, "error": f"Nie można połączyć z Google Cast {ip}"}

        try:
            if prop == "volume":
                lvl = max(0.0, min(1.0, float(val_str) / 100.0))
                cast.set_volume(lvl)
            elif prop == "mute":
                want_mute = val_low in ("1", "on", "true", "yes")
                cast.set_volume_muted(want_mute)
            elif prop == "play":
                cast.media_controller.play()
            elif prop == "pause":
                cast.media_controller.pause()
            elif prop == "stop":
                cast.media_controller.stop()
            elif prop == "quit" or (prop == "power" and val_low in ("0", "off", "false")):
                cast.quit_app()
            elif prop == "play_url":
                cast.media_controller.play_media(val_str, "audio/mp3")
                cast.media_controller.block_until_active(timeout=5.0)
            else:
                return {"ok": False, "error": f"Nieobsługiwana komenda Google Cast: {prop}"}
            threading.Timer(0.8, self.poll_single, args=(dev["id"], dev)).start()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": f"Błąd Google Cast ({ip}): {e}"}
        finally:
            try:
                cast.disconnect()
            except Exception:
                pass
