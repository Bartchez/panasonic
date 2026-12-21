import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import requests

logger = logging.getLogger("SmartThings")

ST_API_BASE = "https://api.smartthings.com/v1"


def _safe_get(d: dict, *keys, default=None):
    cur = d
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur


class SmartThingsClient:
    """Klient REST API v1 Samsung SmartThings (Bearer PAT Token)."""

    def __init__(self, token: str, timeout: float = 10.0):
        self.token = (token or "").strip()
        self.timeout = timeout
        self.session = requests.Session()
        if self.token:
            self.session.headers.update({
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            })

    def test_connection(self) -> Dict[str, Any]:
        if not self.token:
            return {"ok": False, "error": "Brak tokenu SmartThings (PAT)"}
        try:
            r = self.session.get(f"{ST_API_BASE}/locations", timeout=self.timeout)
            if r.status_code == 200:
                locs = r.json().get("items", [])
                names = [l.get("name", "") for l in locs]
                return {"ok": True, "locations": names}
            if r.status_code == 401:
                return {"ok": False, "error": "Token SmartThings wygasł lub jest nieprawidłowy (401 Unauthorized)"}
            return {"ok": False, "error": f"SmartThings HTTP {r.status_code}: {r.text[:200]}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def list_devices(self) -> List[Dict[str, Any]]:
        if not self.token:
            return []
        items_by_id: Dict[str, Dict[str, Any]] = {}
        url: Optional[str] = f"{ST_API_BASE}/devices?includeRestricted=true&max=200"
        while url:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code != 200:
                raise RuntimeError(f"SmartThings /devices HTTP {r.status_code}: {r.text[:200]}")
            data = r.json()
            for item in data.get("items", []):
                did = item.get("deviceId")
                if did:
                    items_by_id[did] = item
            url = _safe_get(data, "_links", "next", "href")
        return list(items_by_id.values())

    def list_rooms_map(self) -> Dict[str, str]:
        """Zwraca mapę roomId -> nazwa pokoju dla wszystkich lokalizacji."""
        rooms: Dict[str, str] = {}
        if not self.token:
            return rooms
        try:
            r_loc = self.session.get(f"{ST_API_BASE}/locations", timeout=self.timeout)
            if r_loc.status_code != 200:
                return rooms
            for loc in r_loc.json().get("items", []):
                loc_id = loc.get("locationId")
                if not loc_id:
                    continue
                r_rm = self.session.get(f"{ST_API_BASE}/locations/{loc_id}/rooms", timeout=self.timeout)
                if r_rm.status_code == 200:
                    for rm in r_rm.json().get("items", []):
                        rid = rm.get("roomId")
                        if rid:
                            rooms[rid] = rm.get("name", "")
        except Exception as e:
            logger.debug(f"Blad pobierania pokoi SmartThings: {e}")
        return rooms

    def get_device_status(self, st_device_id: str) -> Optional[Dict[str, Any]]:
        if not self.token:
            return None
        r = self.session.get(f"{ST_API_BASE}/devices/{st_device_id}/status", timeout=self.timeout)
        if r.status_code != 200:
            logger.debug(f"SmartThings status {st_device_id} HTTP {r.status_code}")
            return None
        return r.json()

    def send_commands(self, st_device_id: str, commands: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not self.token:
            return {"ok": False, "error": "Brak tokenu SmartThings"}
        try:
            r = self.session.post(
                f"{ST_API_BASE}/devices/{st_device_id}/commands",
                json={"commands": commands},
                timeout=self.timeout,
            )
            if r.status_code in (200, 202):
                return {"ok": True, "response": r.json() if r.text else {}}
            return {"ok": False, "error": f"SmartThings HTTP {r.status_code}: {r.text[:200]}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}


def parse_smartthings_status(raw_status: Dict[str, Any]) -> Dict[str, Any]:
    """Konwertuje strukturę components z SmartThings /status na płaski słownik właściwości."""
    comps = raw_status.get("components") or {}
    main = comps.get("main") or {}
    state: Dict[str, Any] = {"online": True}

    # Zasilanie (switch)
    sw = _safe_get(main, "switch", "switch", "value")
    if sw is not None:
        state["power"] = str(sw).lower() == "on"

    # Temperatura aktualna
    curr_t = _safe_get(main, "temperatureMeasurement", "temperature", "value")
    if curr_t is not None:
        state["current_temp"] = round(float(curr_t), 1)

    # Temperatura zadana (cooling / heating)
    cool_sp = _safe_get(main, "thermostatCoolingSetpoint", "coolingSetpoint", "value")
    heat_sp = _safe_get(main, "thermostatHeatingSetpoint", "heatingSetpoint", "value")
    if heat_sp is not None:
        state["target_temp"] = round(float(heat_sp), 1)
        state["has_heat_setpoint"] = True
    if cool_sp is not None:
        if "target_temp" not in state:
            state["target_temp"] = round(float(cool_sp), 1)
        state["cooling_setpoint"] = round(float(cool_sp), 1)
        state["has_cool_setpoint"] = True

    # Tryb klimatyzacji / pompy
    ac_mode = _safe_get(main, "airConditionerMode", "airConditionerMode", "value")
    th_mode = _safe_get(main, "thermostatMode", "thermostatMode", "value")
    if ac_mode is not None:
        state["mode"] = str(ac_mode).lower()
    elif th_mode is not None:
        state["mode"] = str(th_mode).lower()

    # Prędkość wentylatora (AC / ERV)
    fan_mode = _safe_get(main, "airConditionerFanMode", "fanMode", "value")
    fan_speed = _safe_get(main, "fanSpeed", "fanSpeed", "value")
    if fan_mode is not None:
        m = str(fan_mode).lower()
        state["fan_speed"] = "mid" if m == "medium" else m
    elif fan_speed is not None:
        state["fan_speed"] = str(fan_speed)

    # Tryb opcjonalny (WindFree / quiet / sleep)
    opt_mode = _safe_get(main, "custom.airConditionerOptionalMode", "acOptionalMode", "value")
    if opt_mode is not None:
        state["optional_mode"] = str(opt_mode)
        state["windfree"] = str(opt_mode).lower() == "windfree"

    # Wilgotność, moc, energia
    hum = _safe_get(main, "relativeHumidityMeasurement", "humidity", "value")
    if hum is not None:
        state["humidity"] = round(float(hum), 1)

    pwr = _safe_get(main, "powerMeter", "power", "value")
    if pwr is not None:
        state["power_w"] = round(float(pwr), 1)

    en = _safe_get(main, "energyMeter", "energy", "value")
    if en is not None:
        state["energy_kwh"] = round(float(en), 2)

    # Dodatkowe komponenty (np. EHS Split: INDOOR / OUTDOOR / hotWater / dhw)
    for cname, cdata in comps.items():
        if cname == "main" or not isinstance(cdata, dict):
            continue
        clow = cname.lower()
        c_sw = _safe_get(cdata, "switch", "switch", "value")
        c_temp = _safe_get(cdata, "temperatureMeasurement", "temperature", "value")
        c_hsp = _safe_get(cdata, "thermostatHeatingSetpoint", "heatingSetpoint", "value")
        c_csp = _safe_get(cdata, "thermostatCoolingSetpoint", "coolingSetpoint", "value")

        if clow in ("hotwater", "dhw", "waterheater"):
            if c_sw is not None:
                state["dhw_power"] = str(c_sw).lower() == "on"
            if c_temp is not None:
                state["dhw_current_temp"] = round(float(c_temp), 1)
            if c_hsp is not None:
                state["dhw_target_temp"] = round(float(c_hsp), 1)
            state["dhw_component"] = cname
        elif clow == "outdoor":
            if c_temp is not None:
                state["outdoor_temp"] = round(float(c_temp), 1)
        elif clow == "indoor":
            if c_temp is not None and "current_temp" not in state:
                state["current_temp"] = round(float(c_temp), 1)
            if c_hsp is not None and "target_temp" not in state:
                state["target_temp"] = round(float(c_hsp), 1)
            if c_csp is not None and "target_temp" not in state:
                state["target_temp"] = round(float(c_csp), 1)

    return state


def classify_smartthings_device(raw_dev: Dict[str, Any], rooms_map: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Rozpoznaje typ urządzenia ze SmartThings (EHS, ERV, klimatyzacja, TV, AGD, inne)."""
    st_id = raw_dev.get("deviceId", "")
    name = raw_dev.get("label") or raw_dev.get("name") or f"SmartThings {st_id[:8]}"
    ocf = raw_dev.get("ocf") or {}
    model = ocf.get("modelNumber") or raw_dev.get("deviceTypeName") or "SmartThings"
    ocf_type = str(ocf.get("ocfDeviceType") or "").lower()
    room_id = raw_dev.get("roomId") or ""
    room_name = (rooms_map or {}).get(room_id, "")

    caps = set()
    comp_names = []
    for comp in raw_dev.get("components") or []:
        comp_names.append(comp.get("id", "main"))
        for c in comp.get("capabilities") or []:
            caps.add(c.get("id", ""))

    model_up = str(model).upper()
    comp_lows = {c.lower() for c in comp_names}
    if "SAC_ERV" in model_up or "ERV" in model_up:
        st_kind = "erv"
    elif "SAC_EHS" in model_up or "EHS" in model_up or "hotwater" in comp_lows or "dhw" in comp_lows:
        st_kind = "ehs"
    elif "airConditionerMode" in caps or "oic.d.airconditioner" in ocf_type or "SAC_" in model_up or "MIM-H04" in model_up or "MIM-H05" in model_up:
        st_kind = "ac"
    elif "oic.d.tv" in ocf_type or "samsungvd.mediaInputSource" in caps:
        st_kind = "tv"
    else:
        st_kind = "other"

    # WAŻNE: pełne 32 znaki UUID (bez ucinania do 16!), bo urządzenia podrzędne MIM-H04EN dzielą wspólny prefiks UUID!
    full_hex = st_id.replace("-", "").strip()
    return {
        "id": f"st_{full_hex}",
        "st_device_id": st_id,
        "name": name,
        "room": room_name,
        "type": "smartthings",
        "st_kind": st_kind,
        "model": model,
        "capabilities": sorted(caps),
        "components": comp_names,
    }


class SmartThingsManager:
    """Cyklicznie odpytuje urządzenia SmartThings i wysyła komendy sterujące."""

    def __init__(
        self,
        get_settings_fn: Callable[[], Dict[str, Any]],
        get_devices_fn: Callable[[], Dict[str, Any]],
        on_status_update: Callable[[str, Dict[str, Any]], None],
    ):
        self.get_settings_fn = get_settings_fn
        self.get_devices_fn = get_devices_fn
        self.on_status_update = on_status_update
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_error = ""
        self.last_poll_at = 0.0

    def _client(self) -> SmartThingsClient:
        s = self.get_settings_fn()
        return SmartThingsClient(s.get("smartthings_token", ""))

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="SmartThingsPoller")
        self._thread.start()
        logger.info("Uruchomiono SmartThingsManager")

    def stop(self):
        self._stop_event.set()

    def _poll_loop(self):
        while not self._stop_event.is_set():
            s = self.get_settings_fn()
            token = (s.get("smartthings_token") or "").strip()
            interval = max(10, int(s.get("smartthings_poll_interval") or 30))
            if token:
                try:
                    self.poll_all()
                except Exception as e:
                    self.last_error = str(e)
                    logger.error(f"Blad pollingu SmartThings: {e}")
            self._stop_event.wait(float(interval))

    def poll_all(self):
        client = self._client()
        if not client.token:
            return
        devs = dict(self.get_devices_fn())
        for dev_id, dev in devs.items():
            if dev.get("type") != "smartthings":
                continue
            st_id = dev.get("st_device_id")
            if not st_id:
                continue
            raw = client.get_device_status(st_id)
            if raw:
                parsed = parse_smartthings_status(raw)
                self.on_status_update(dev_id, parsed)
        self.last_poll_at = time.time()
        self.last_error = ""

    def poll_single(self, dev_id: str, dev: Dict[str, Any]) -> Dict[str, Any]:
        client = self._client()
        st_id = dev.get("st_device_id")
        if not client.token or not st_id:
            return dev.get("state", {})
        raw = client.get_device_status(st_id)
        if raw:
            parsed = parse_smartthings_status(raw)
            self.on_status_update(dev_id, parsed)
            return parsed
        return dev.get("state", {})

    def handle_command(self, dev: Dict[str, Any], prop: str, value: Any, sub_cmd: Optional[str] = None) -> Dict[str, Any]:
        client = self._client()
        st_id = dev.get("st_device_id")
        if not st_id:
            return {"ok": False, "error": "Brak st_device_id"}

        caps = set(dev.get("capabilities") or [])
        state = dev.get("state") or {}
        val_str = str(value).strip().lower()
        cmds: List[Dict[str, Any]] = []

        if prop == "power":
            want_on = val_str in ("1", "on", "true", "yes")
            cmds.append({"component": "main", "capability": "switch", "command": "on" if want_on else "off", "arguments": []})

        elif prop == "windfree":
            want_wf = val_str in ("1", "on", "true", "yes", "windfree")
            cmds.append({
                "component": "main",
                "capability": "custom.airConditionerOptionalMode",
                "command": "setAcOptionalMode",
                "arguments": ["windFree" if want_wf else "off"],
            })

        elif prop == "fan_speed":
            if sub_cmd is None and val_str in ("0", "off", "false", "1", "on", "true"):
                want_on = val_str in ("1", "on", "true")
                cmds.append({"component": "main", "capability": "switch", "command": "on" if want_on else "off", "arguments": []})
            else:
                mode_val = "medium" if val_str == "mid" else val_str
                if "airConditionerFanMode" in caps:
                    cmds.append({"component": "main", "capability": "airConditionerFanMode", "command": "setFanMode", "arguments": [mode_val]})
                elif "fanSpeed" in caps:
                    sp_map = {"off": 0, "low": 1, "mid": 2, "medium": 2, "high": 3, "turbo": 4, "auto": 2}
                    cmds.append({"component": "main", "capability": "fanSpeed", "command": "setFanSpeed", "arguments": [sp_map.get(val_str, 1)]})

        elif prop == "target_temp" or (prop == "climate" and sub_cmd == "temp"):
            temp_val = round(float(value), 1)
            # Klimatyzatory używają thermostatCoolingSetpoint, pompy EHS często heatingSetpoint
            if "thermostatHeatingSetpoint" in caps and (dev.get("st_kind") == "ehs" or state.get("mode") == "heat"):
                cmds.append({"component": "main", "capability": "thermostatHeatingSetpoint", "command": "setHeatingSetpoint", "arguments": [temp_val]})
            elif "thermostatCoolingSetpoint" in caps:
                cmds.append({"component": "main", "capability": "thermostatCoolingSetpoint", "command": "setCoolingSetpoint", "arguments": [temp_val]})
            elif "thermostatHeatingSetpoint" in caps:
                cmds.append({"component": "main", "capability": "thermostatHeatingSetpoint", "command": "setHeatingSetpoint", "arguments": [temp_val]})

        elif prop == "mode" or (prop == "climate" and sub_cmd in ("mode", None)):
            if val_str == "off":
                cmds.append({"component": "main", "capability": "switch", "command": "off", "arguments": []})
            else:
                cmds.append({"component": "main", "capability": "switch", "command": "on", "arguments": []})
                st_mode = "wind" if val_str in ("fan", "fan_only") else val_str
                if "airConditionerMode" in caps:
                    cmds.append({"component": "main", "capability": "airConditionerMode", "command": "setAirConditionerMode", "arguments": [st_mode]})
                elif "thermostatMode" in caps:
                    cmds.append({"component": "main", "capability": "thermostatMode", "command": "setThermostatMode", "arguments": [st_mode]})

        elif prop == "climate" and sub_cmd == "power":
            want_on = val_str in ("1", "on", "true", "yes")
            cmds.append({"component": "main", "capability": "switch", "command": "on" if want_on else "off", "arguments": []})

        elif prop == "dhw_climate":
            dhw_comp = state.get("dhw_component") or "hotWater"
            if sub_cmd == "temp":
                cmds.append({"component": dhw_comp, "capability": "thermostatHeatingSetpoint", "command": "setHeatingSetpoint", "arguments": [round(float(value), 1)]})
            elif sub_cmd in ("mode", "power"):
                want_on = val_str not in ("off", "0", "false")
                cmds.append({"component": dhw_comp, "capability": "switch", "command": "on" if want_on else "off", "arguments": []})

        if not cmds:
            return {"ok": False, "error": f"Nieobsługiwana komenda SmartThings: {prop}/{sub_cmd}={value}"}

        res = client.send_commands(st_id, cmds)
        if res.get("ok"):
            # Odśwież stan w tle po 1.5s
            threading.Timer(1.5, self.poll_single, args=(dev["id"], dev)).start()
        return res
