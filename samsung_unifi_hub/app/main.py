import concurrent.futures
import logging
import os
import time
import uuid
from typing import Any, Dict, List

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from denon_avr import DENON_SOURCES, DenonAVRManager, probe_denon_avr
from google_cast import GoogleCastATVManager, probe_google_device
from mqtt_discovery import MQTTDiscoveryBuilder
from mqtt_service import MQTTService
from samsung_nasa import SamsungHVACManager
from samsung_smartthings import SmartThingsClient, SmartThingsManager, classify_smartthings_device, parse_smartthings_status
from samsung_tv import SamsungTVManager, pair_samsung_tv, probe_samsung_tv
from storage import DATA_DIR, Storage
from unifi_service import UniFiManager, scan_lan_arp

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("SamsungLocalHub")

app = FastAPI(title="Player Local Hub", root_path_in_servers=False)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

HTML_FILE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "index.html")

settings = Storage.load_settings()
devices = Storage.load_devices()
gateways = Storage.load_gateways()
mappings = Storage.load_mappings()

mqtt_service = MQTTService(
    host=settings.get("mqtt_host", "192.168.1.21"),
    port=settings.get("mqtt_port", 1883),
    user=settings.get("mqtt_user", ""),
    password=settings.get("mqtt_password", ""),
    prefix=settings.get("mqtt_prefix", "samsung_hub"),
)


def _build_climate_payload(state: Dict[str, Any], prop_key: str) -> Dict[str, Any]:
    if prop_key == "dhw_climate":
        is_on = bool(state.get("dhw_power", False))
        t_cur = state.get("dhw_current_temp", state.get("dhw_target_temp", 45.0))
        t_tgt = state.get("dhw_target_temp", t_cur)
        return {
            "in_temp": round(float(t_cur), 1),
            "target_temp": round(float(t_tgt), 1),
            "work_mode": "heat" if is_on else "off",
        }
    is_on = bool(state.get("power", False))
    mode = str(state.get("mode") or "heat").lower()
    if not is_on:
        work_mode = "off"
    elif mode in ("cool", "cooling"):
        work_mode = "cool"
    else:
        work_mode = "heat"
    t_cur = state.get("current_temp", state.get("water_out_temp", state.get("target_temp", 21.0)))
    t_tgt = state.get("target_temp", t_cur)
    return {
        "in_temp": round(float(t_cur), 1),
        "target_temp": round(float(t_tgt), 1),
        "work_mode": work_mode,
    }


def publish_device_mappings(dev_id: str):
    dev = devices.get(dev_id)
    if not dev:
        return
    state = dev.get("state") or {}
    mqtt_service.publish_status_online()
    mqtt_service.publish_raw_state(dev_id, state)

    for m in list(mappings.values()):
        if m.get("device_id") != dev_id:
            continue
        prop = m.get("prop_key", "")
        comp = m.get("component", "sensor")
        extra = m.get("extra") or {}

        if comp == "climate":
            val = _build_climate_payload(state, prop)
            mqtt_service.publish_mapped_value(dev_id, prop, val, extra, component="climate")
        elif comp == "fan":
            val = state.get("power", False)
            preset = state.get("fan_speed", "auto")
            mqtt_service.publish_mapped_value(dev_id, prop, val, extra, component="fan", preset_mode=preset)
        else:
            if prop in state:
                mqtt_service.publish_mapped_value(dev_id, prop, state[prop], extra, component=comp)


def on_tv_status_update(dev_id: str, new_state: Dict[str, Any]):
    dev = devices.get(dev_id)
    if not dev:
        return
    st = dev.setdefault("state", {})
    st.update(new_state)
    if new_state.get("mac") and not dev.get("mac"):
        dev["mac"] = new_state["mac"]
    if new_state.get("model"):
        dev["model"] = new_state["model"]
    if "frame_tv" in new_state:
        dev["frame_tv"] = new_state["frame_tv"]
    dev["last_seen"] = time.time()
    Storage.save_devices(devices)
    publish_device_mappings(dev_id)


def on_hvac_update(dev_id: str, meta: Dict[str, Any], new_state: Dict[str, Any]):
    if dev_id not in devices:
        devices[dev_id] = {**meta, "state": {}, "last_seen": time.time()}
        logger.info(f"Wykryto nowe urzadzenie HVAC: {meta['name']} ({dev_id})")
    dev = devices[dev_id]
    st = dev.setdefault("state", {})
    st.update(new_state)
    dev["last_seen"] = time.time()
    Storage.save_devices(devices)
    publish_device_mappings(dev_id)


def on_st_status_update(dev_id: str, new_state: Dict[str, Any]):
    dev = devices.get(dev_id)
    if not dev:
        return
    st = dev.setdefault("state", {})
    st.update(new_state)
    dev["last_seen"] = time.time()
    Storage.save_devices(devices)
    publish_device_mappings(dev_id)


def on_generic_status_update(dev_id: str, new_state: Dict[str, Any]):
    dev = devices.get(dev_id)
    if not dev:
        return
    st = dev.setdefault("state", {})
    st.update(new_state)
    dev["last_seen"] = time.time()
    Storage.save_devices(devices)
    publish_device_mappings(dev_id)


tv_manager = SamsungTVManager(lambda: devices, on_tv_status_update)
hvac_manager = SamsungHVACManager(lambda: gateways, on_hvac_update)
st_manager = SmartThingsManager(lambda: settings, lambda: devices, on_st_status_update)
denon_manager = DenonAVRManager(lambda: devices, on_generic_status_update)
google_manager = GoogleCastATVManager(DATA_DIR, lambda: devices, on_generic_status_update)


def on_mqtt_command(dev_id: str, prop_key: str, payload: str, sub_cmd: str = None):
    dev = devices.get(dev_id)
    if not dev:
        return
    dev_type = dev.get("type")
    if dev_type == "tv":
        res = tv_manager.handle_command(dev, prop_key, payload)
        logger.info(f"TV cmd {dev_id} {prop_key}={payload} -> {res}")
        if res.get("token") and res["token"] != dev.get("token"):
            dev["token"] = res["token"]
            Storage.save_devices(devices)
        tv_manager.poll_single(dev_id, dev)
    elif dev_type == "hvac":
        if prop_key == "climate":
            if sub_cmd == "temp":
                res = hvac_manager.send_hvac_command(dev, "target_temp", payload)
            elif sub_cmd == "mode":
                res = hvac_manager.send_hvac_command(dev, "mode", payload)
            elif sub_cmd == "power":
                res = hvac_manager.send_hvac_command(dev, "power", payload)
            else:
                res = hvac_manager.send_hvac_command(dev, "mode", payload)
        elif prop_key == "dhw_climate":
            if sub_cmd == "temp":
                res = hvac_manager.send_hvac_command(dev, "dhw_target_temp", payload)
            elif sub_cmd in ("mode", "power"):
                want_on = payload.strip().lower() not in ("off", "0", "false")
                res = hvac_manager.send_hvac_command(dev, "dhw_power", "1" if want_on else "0")
            else:
                res = {"ok": False, "error": "Nieznana podkomenda DHW"}
        elif prop_key == "fan_speed" and sub_cmd == "preset":
            res = hvac_manager.send_hvac_command(dev, "fan_speed", payload)
        elif prop_key == "fan_speed" and sub_cmd is None:
            res = hvac_manager.send_hvac_command(dev, "power", payload)
        else:
            res = hvac_manager.send_hvac_command(dev, prop_key, payload)
        logger.info(f"HVAC cmd {dev_id} {prop_key}/{sub_cmd}={payload} -> {res}")
    elif dev_type == "smartthings":
        res = st_manager.handle_command(dev, prop_key, payload, sub_cmd=sub_cmd)
        logger.info(f"SmartThings cmd {dev_id} {prop_key}/{sub_cmd}={payload} -> {res}")
    elif dev_type == "denon":
        res = denon_manager.handle_command(dev, prop_key, payload)
        logger.info(f"Denon cmd {dev_id} {prop_key}={payload} -> {res}")
    elif dev_type == "google":
        res = google_manager.handle_command(dev, prop_key, payload)
        logger.info(f"Google cmd {dev_id} {prop_key}={payload} -> {res}")


def republish_all_discovery():
    prefix = settings.get("mqtt_prefix", "samsung_hub")
    for m in list(mappings.values()):
        dev = devices.get(m.get("device_id", ""))
        if not dev:
            continue
        extra = dict(m.get("extra") or {})
        extra["model"] = dev.get("model", "Samsung Local")
        disc_topic, cfg = MQTTDiscoveryBuilder.build_config(
            prefix=prefix,
            component=m.get("component", "sensor"),
            device_id=dev["id"],
            device_name=dev.get("name", dev["id"]),
            prop_key=m.get("prop_key", ""),
            prop_name=m.get("prop_name", ""),
            extra_options=extra,
        )
        mqtt_service.publish_discovery(disc_topic, cfg)
    for dev_id in list(devices.keys()):
        publish_device_mappings(dev_id)


@app.on_event("startup")
def on_startup():
    mqtt_service.register_command_handler("*", on_mqtt_command)
    mqtt_service.on_connected_callback = republish_all_discovery
    mqtt_service.start()
    tv_manager.start()
    hvac_manager.start()
    st_manager.start()
    denon_manager.start()
    google_manager.start()


@app.on_event("shutdown")
def on_shutdown():
    tv_manager.stop()
    hvac_manager.stop()
    st_manager.stop()
    denon_manager.stop()
    google_manager.stop()
    mqtt_service.stop()


def _get_unifi() -> UniFiManager:
    return UniFiManager(
        host=settings.get("unifi_host", ""),
        port=int(settings.get("unifi_port", 443) or 443),
        api_key=settings.get("unifi_api_key", ""),
        user=settings.get("unifi_user", ""),
        password=settings.get("unifi_password", ""),
        site=settings.get("unifi_site", "default"),
        verify_ssl=bool(settings.get("unifi_verify_ssl", False)),
    )


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    with open(HTML_FILE_PATH, "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/api/status")
def api_status():
    tv_count = sum(1 for d in devices.values() if d.get("type") == "tv")
    hvac_count = sum(1 for d in devices.values() if d.get("type") == "hvac")
    st_count = sum(1 for d in devices.values() if d.get("type") == "smartthings")
    google_count = sum(1 for d in devices.values() if d.get("type") == "google")
    denon_count = sum(1 for d in devices.values() if d.get("type") == "denon")
    return {
        "mqtt_connected": mqtt_service.is_connected,
        "mqtt_host": settings.get("mqtt_host"),
        "mqtt_prefix": settings.get("mqtt_prefix", "samsung_hub"),
        "tv_count": tv_count,
        "hvac_count": hvac_count,
        "smartthings_count": st_count,
        "google_count": google_count,
        "denon_count": denon_count,
        "smartthings_configured": bool((settings.get("smartthings_token") or "").strip()),
        "smartthings_error": st_manager.last_error,
        "gateway_count": len(gateways),
        "mapping_count": len(mappings),
        "gateway_status": hvac_manager.gateway_status,
    }


@app.get("/api/settings")
def get_settings():
    safe = dict(settings)
    return safe


@app.post("/api/settings")
async def save_settings(request: Request):
    data = await request.json()
    settings.update(data)
    Storage.save_settings(settings)

    mqtt_service.host = settings.get("mqtt_host", "192.168.1.21")
    mqtt_service.port = int(settings.get("mqtt_port", 1883) or 1883)
    mqtt_service.user = settings.get("mqtt_user", "")
    mqtt_service.password = settings.get("mqtt_password", "")
    mqtt_service.prefix = (settings.get("mqtt_prefix") or "samsung_hub").strip().strip("/")
    mqtt_service.start()
    return {"ok": True}


@app.get("/api/unifi/clients")
def api_unifi_clients():
    unifi = _get_unifi()
    clients = unifi.get_clients()
    source = "unifi"
    if not clients:
        clients = scan_lan_arp()
        source = "arp"
    return {"ok": True, "source": source, "clients": clients}


@app.post("/api/unifi/fixed_ip")
async def api_unifi_fixed_ip(request: Request):
    body = await request.json()
    mac = (body.get("mac") or "").strip()
    ip = (body.get("ip") or "").strip()
    name = (body.get("name") or "").strip()
    if not mac or not ip:
        return JSONResponse({"ok": False, "error": "Wymagany adres MAC oraz IP"}, status_code=400)
    return _get_unifi().set_fixed_ip(mac, ip, name)


@app.post("/api/scan/lan")
async def api_scan_lan(request: Request):
    """Skanuje urządzenia z UniFi/ARP (lub podaną podsieć) w poszukiwaniu TV Samsung na porcie 8001."""
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    candidate_ips: List[str] = []
    subnet = (body.get("subnet") or "").strip()
    if subnet:
        # np. "192.168.1" -> 192.168.1.1..254
        base = subnet.rstrip(".")
        if base.count(".") == 2:
            candidate_ips = [f"{base}.{i}" for i in range(1, 255)]
    else:
        clients = _get_unifi().get_clients() or scan_lan_arp()
        # Najpierw Samsungi, potem reszta aktywnych z IP
        seen = set()
        for c in clients:
            ip = (c.get("ip") or "").strip()
            if ip and ip not in seen:
                seen.add(ip)
                candidate_ips.append(ip)

    found = []

    def _probe_all(ip: str):
        hits = []
        tv = probe_samsung_tv(ip, 1.3)
        if tv:
            hits.append(("tv", tv))
        g = probe_google_device(ip, 1.3)
        if g:
            hits.append(("google", g))
        dn = probe_denon_avr(ip, 1.3)
        if dn:
            hits.append(("denon", dn))
        return hits

    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as ex:
        futures = {ex.submit(_probe_all, ip): ip for ip in candidate_ips}
        for fut in concurrent.futures.as_completed(futures):
            for kind, info in fut.result():
                dev_id = info["id"]
                existing = devices.get(dev_id, {})
                if kind == "tv":
                    devices[dev_id] = {
                        "id": dev_id,
                        "name": existing.get("name") or info["name"],
                        "type": "tv",
                        "model": info["model"],
                        "ip": info["ip"],
                        "mac": info["mac"] or existing.get("mac", ""),
                        "token": existing.get("token", ""),
                        "frame_tv": info["frame_tv"],
                        "state": {
                            "online": True,
                            "power": info["power"],
                            "power_state": info["power_state"],
                        },
                        "last_seen": time.time(),
                    }
                elif kind == "google":
                    devices[dev_id] = {
                        **info,
                        "name": existing.get("name") or info["name"],
                        "mac": info["mac"] or existing.get("mac", ""),
                        "atv_paired": existing.get("atv_paired", False),
                        "state": {**(existing.get("state") or {}), **info["state"]},
                        "last_seen": time.time(),
                    }
                elif kind == "denon":
                    devices[dev_id] = {
                        **info,
                        "name": existing.get("name") or info["name"],
                        "last_seen": time.time(),
                    }
                found.append(devices[dev_id])

    if found:
        Storage.save_devices(devices)
    return {"ok": True, "scanned": len(candidate_ips), "found": found}


@app.get("/api/devices")
def api_get_devices():
    return {"devices": list(devices.values())}


@app.post("/api/devices/tv")
async def api_add_tv(request: Request):
    body = await request.json()
    ip = (body.get("ip") or "").strip()
    name = (body.get("name") or "").strip()
    mac = (body.get("mac") or "").strip().upper().replace("-", ":")
    if not ip:
        return JSONResponse({"ok": False, "error": "Podaj adres IP telewizora"}, status_code=400)

    info = probe_samsung_tv(ip, timeout=2.5)
    if info:
        dev_id = info["id"]
        devices[dev_id] = {
            "id": dev_id,
            "name": name or info["name"],
            "type": "tv",
            "model": info["model"],
            "ip": ip,
            "mac": mac or info["mac"],
            "token": devices.get(dev_id, {}).get("token", ""),
            "frame_tv": info["frame_tv"],
            "state": {"online": True, "power": info["power"], "power_state": info["power_state"]},
            "last_seen": time.time(),
        }
    else:
        dev_id = f"tv_{ip.replace('.', '_')}"
        devices[dev_id] = {
            "id": dev_id,
            "name": name or f"Samsung TV ({ip})",
            "type": "tv",
            "model": "Samsung TV",
            "ip": ip,
            "mac": mac,
            "token": devices.get(dev_id, {}).get("token", ""),
            "frame_tv": False,
            "state": {"online": False, "power": False, "power_state": "off"},
            "last_seen": time.time(),
        }
    Storage.save_devices(devices)
    return {"ok": True, "device": devices[dev_id]}


@app.post("/api/devices/hvac")
async def api_add_hvac(request: Request):
    """Ręczne dodanie jednostki HVAC (EHS / ERV / AC) powiązanej z bramką NASA lub Modbus."""
    body = await request.json()
    gw_id = (body.get("gateway_id") or "").strip()
    name = (body.get("name") or "Samsung HVAC").strip()
    hvac_kind = (body.get("hvac_kind") or "ehs_ac").strip()
    nasa_addr = (body.get("nasa_address") or "20.00.00").strip().upper()
    modbus_unit = int(body.get("modbus_unit_id") or 1)
    gw = gateways.get(gw_id, {})
    protocol = gw.get("protocol", "nasa_tcp")

    if protocol == "modbus_tcp":
        dev_id = f"modbus_{gw_id}_u{modbus_unit}"
        model = "MIM-B19N"
    else:
        dev_id = f"nasa_{gw_id}_{nasa_addr.replace('.', '_')}"
        model = "SAC_ERV" if hvac_kind == "erv" else "SAC_EHS_SPLIT"

    devices[dev_id] = {
        "id": dev_id,
        "name": name,
        "type": "hvac",
        "hvac_kind": hvac_kind,
        "model": model,
        "gateway_id": gw_id,
        "nasa_address": nasa_addr,
        "modbus_unit_id": modbus_unit,
        "protocol": protocol,
        "state": {},
        "last_seen": time.time(),
    }
    Storage.save_devices(devices)
    return {"ok": True, "device": devices[dev_id]}


@app.put("/api/devices/{dev_id}")
async def api_update_device(dev_id: str, request: Request):
    if dev_id not in devices:
        return JSONResponse({"ok": False, "error": "Nie znaleziono urządzenia"}, status_code=404)
    body = await request.json()
    for field in ("name", "ip", "mac", "token", "frame_tv", "hvac_kind", "nasa_address"):
        if field in body:
            devices[dev_id][field] = body[field]
    Storage.save_devices(devices)
    return {"ok": True, "device": devices[dev_id]}


@app.delete("/api/devices/{dev_id}")
def api_delete_device(dev_id: str):
    devices.pop(dev_id, None)
    Storage.save_devices(devices)
    return {"ok": True}


@app.post("/api/devices/{dev_id}/pair")
def api_pair_tv(dev_id: str):
    dev = devices.get(dev_id)
    if not dev or dev.get("type") != "tv":
        return JSONResponse({"ok": False, "error": "To nie jest telewizor"}, status_code=400)
    res = pair_samsung_tv(dev["ip"])
    if res.get("ok") and res.get("token"):
        dev["token"] = res["token"]
        Storage.save_devices(devices)
    return res


@app.post("/api/devices/denon")
async def api_add_denon(request: Request):
    body = await request.json()
    ip = (body.get("ip") or "").strip()
    name = (body.get("name") or "").strip()
    if not ip:
        return JSONResponse({"ok": False, "error": "Podaj adres IP amplitunera Denon"}, status_code=400)
    info = probe_denon_avr(ip, timeout=2.5)
    if not info:
        return JSONResponse({"ok": False, "error": f"Nie wykryto amplitunera Denon pod adresem {ip}"}, status_code=404)
    dev_id = info["id"]
    devices[dev_id] = {**info, "name": name or info["name"], "last_seen": time.time()}
    Storage.save_devices(devices)
    return {"ok": True, "device": devices[dev_id]}


@app.post("/api/devices/google")
async def api_add_google(request: Request):
    body = await request.json()
    ip = (body.get("ip") or "").strip()
    name = (body.get("name") or "").strip()
    if not ip:
        return JSONResponse({"ok": False, "error": "Podaj adres IP urządzenia Google / Android TV"}, status_code=400)
    info = probe_google_device(ip, timeout=2.5)
    if not info:
        return JSONResponse({"ok": False, "error": f"Nie wykryto urządzenia Google Cast / Android TV pod adresem {ip}"}, status_code=404)
    dev_id = info["id"]
    existing = devices.get(dev_id, {})
    devices[dev_id] = {
        **info,
        "name": name or existing.get("name") or info["name"],
        "atv_paired": existing.get("atv_paired", False),
        "last_seen": time.time(),
    }
    Storage.save_devices(devices)
    return {"ok": True, "device": devices[dev_id]}


@app.post("/api/devices/{dev_id}/androidtv/pair_start")
def api_atv_pair_start(dev_id: str):
    dev = devices.get(dev_id)
    if not dev or dev.get("type") != "google":
        return JSONResponse({"ok": False, "error": "To nie jest urządzenie Android TV"}, status_code=400)
    return google_manager.start_atv_pairing(dev_id, dev["ip"])


@app.post("/api/devices/{dev_id}/androidtv/pair_finish")
async def api_atv_pair_finish(dev_id: str, request: Request):
    dev = devices.get(dev_id)
    if not dev or dev.get("type") != "google":
        return JSONResponse({"ok": False, "error": "To nie jest urządzenie Android TV"}, status_code=400)
    body = await request.json()
    pin = (body.get("pin") or "").strip()
    res = google_manager.finish_atv_pairing(dev_id, dev["ip"], pin)
    if res.get("ok"):
        dev["atv_paired"] = True
        Storage.save_devices(devices)
    return res


@app.post("/api/devices/{dev_id}/poll")
def api_poll_device(dev_id: str):
    dev = devices.get(dev_id)
    if not dev:
        return JSONResponse({"ok": False, "error": "Nie znaleziono urządzenia"}, status_code=404)
    if dev.get("type") == "tv":
        st = tv_manager.poll_single(dev_id, dev)
        return {"ok": True, "state": st}
    if dev.get("type") == "smartthings":
        st = st_manager.poll_single(dev_id, dev)
        return {"ok": True, "state": st}
    if dev.get("type") == "denon":
        st = denon_manager.poll_single(dev_id, dev)
        return {"ok": True, "state": st}
    if dev.get("type") == "google":
        st = google_manager.poll_single(dev_id, dev)
        return {"ok": True, "state": st}
    publish_device_mappings(dev_id)
    return {"ok": True, "state": dev.get("state", {})}


@app.post("/api/devices/{dev_id}/command")
async def api_device_command(dev_id: str, request: Request):
    dev = devices.get(dev_id)
    if not dev:
        return JSONResponse({"ok": False, "error": "Nie znaleziono urządzenia"}, status_code=404)
    body = await request.json()
    prop = (body.get("prop") or "").strip()
    value = body.get("value", "")
    sub_cmd = body.get("sub_cmd")
    if dev.get("type") == "tv":
        res = tv_manager.handle_command(dev, prop, str(value))
        if res.get("token") and res["token"] != dev.get("token"):
            dev["token"] = res["token"]
            Storage.save_devices(devices)
        return res
    if dev.get("type") == "smartthings":
        return st_manager.handle_command(dev, prop, value, sub_cmd=sub_cmd)
    if dev.get("type") == "denon":
        return denon_manager.handle_command(dev, prop, value)
    if dev.get("type") == "google":
        return google_manager.handle_command(dev, prop, value)
    return hvac_manager.send_hvac_command(dev, prop, value)


@app.post("/api/smartthings/test")
def api_smartthings_test():
    client = SmartThingsClient(settings.get("smartthings_token", ""))
    return client.test_connection()


@app.post("/api/smartthings/sync")
def api_smartthings_sync():
    client = SmartThingsClient(settings.get("smartthings_token", ""))
    if not client.token:
        return JSONResponse({"ok": False, "error": "Wpisz token SmartThings (PAT) w zakładce Ustawienia"}, status_code=400)
    try:
        raw_list = client.list_devices()
        rooms_map = client.list_rooms_map()
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    # Usuń stare skrócone wpisy st_<16hex> (z wersji <=1.2.1), żeby nie było duplikatów po przejściu na pełne 32-znakowe ID
    old_names_by_st_id: Dict[str, str] = {}
    for k in list(devices.keys()):
        d = devices[k]
        if d.get("type") == "smartthings" and len(k) <= 19:
            if d.get("st_device_id"):
                old_names_by_st_id[d["st_device_id"]] = d.get("name", "")
            devices.pop(k, None)

    metas = [classify_smartthings_device(raw, rooms_map=rooms_map) for raw in raw_list]

    def _fetch_status(m: Dict[str, Any]):
        try:
            st_status = client.get_device_status(m["st_device_id"])
            return m["id"], (parse_smartthings_status(st_status) if st_status else None)
        except Exception:
            return m["id"], None

    statuses: Dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for dev_id, parsed in ex.map(_fetch_status, metas):
            if parsed:
                statuses[dev_id] = parsed

    synced = []
    for meta in metas:
        dev_id = meta["id"]
        existing = devices.get(dev_id, {})
        parsed_state = statuses.get(dev_id) or existing.get("state", {})
        preserved_name = existing.get("name") or old_names_by_st_id.get(meta["st_device_id"]) or meta["name"]

        devices[dev_id] = {
            **meta,
            "name": preserved_name,
            "state": parsed_state,
            "last_seen": time.time(),
        }
        synced.append(devices[dev_id])

    Storage.save_devices(devices)
    for d in synced:
        publish_device_mappings(d["id"])
    return {"ok": True, "count": len(synced), "devices": synced}


@app.post("/api/devices/{dev_id}/auto_map")
def api_auto_map_device(dev_id: str):
    """Jednym kliknięciem tworzy domyślne mapowania MQTT Discovery dla TV lub HVAC."""
    dev = devices.get(dev_id)
    if not dev:
        return JSONResponse({"ok": False, "error": "Nie znaleziono urządzenia"}, status_code=404)

    created = []
    specs = []
    if dev.get("type") == "tv":
        specs.append(("power", f"{dev['name']} Zasilanie", "switch", {}))
        if dev.get("frame_tv"):
            specs.append(("art_mode", f"{dev['name']} Art Mode", "switch", {}))
    elif dev.get("type") == "denon":
        specs.append(("power", f"{dev['name']} Zasilanie", "switch", {}))
        specs.append(("mute", f"{dev['name']} Wyciszenie", "switch", {}))
        specs.append(("volume", f"{dev['name']} Głośność", "number", {"min": 0, "max": 98, "step": 1}))
        specs.append(("source", f"{dev['name']} Źródło", "select", {"options": DENON_SOURCES}))
        if "zone2_power" in (dev.get("state") or {}):
            specs.append(("zone2_power", f"{dev['name']} Strefa 2", "switch", {}))
    elif dev.get("type") == "google":
        if dev.get("has_androidtv"):
            specs.append(("power", f"{dev['name']} Zasilanie", "switch", {}))
        else:
            specs.append(("is_active", f"{dev['name']} Aktywny", "binary_sensor", {}))
        specs.append(("mute", f"{dev['name']} Wyciszenie", "switch", {}))
        specs.append(("volume", f"{dev['name']} Głośność", "number", {"min": 0, "max": 100, "step": 2, "unit": "%"}))
        specs.append(("app_name", f"{dev['name']} Aplikacja", "sensor", {}))
    elif dev.get("type") == "smartthings":
        st_kind = dev.get("st_kind", "other")
        st_state = dev.get("state") or {}
        if st_kind == "erv":
            specs.append(("power", f"{dev['name']} Zasilanie", "switch", {}))
            specs.append(("fan_speed", f"{dev['name']} Wentylator", "fan", {}))
            if "current_temp" in st_state:
                specs.append(("current_temp", f"{dev['name']} Temperatura", "sensor", {"unit": "°C", "device_class": "temperature"}))
        elif st_kind in ("ehs", "ac"):
            specs.append(("climate", f"{dev['name']} Klimatyzacja/Ogrzewanie", "climate", {"min_temp": 16, "max_temp": 35, "temp_step": 0.5}))
            if "dhw_current_temp" in st_state or "dhw_target_temp" in st_state or st_kind == "ehs":
                specs.append(("dhw_climate", f"{dev['name']} CWU", "climate", {"min_temp": 30, "max_temp": 60, "temp_step": 1.0}))
            if "windfree" in st_state:
                specs.append(("windfree", f"{dev['name']} WindFree", "switch", {}))
            if "fan_speed" in st_state:
                specs.append(("fan_speed", f"{dev['name']} Nawiew", "fan", {}))
            if "outdoor_temp" in st_state:
                specs.append(("outdoor_temp", f"{dev['name']} Temp. zewnętrzna", "sensor", {"unit": "°C", "device_class": "temperature"}))
            if "humidity" in st_state:
                specs.append(("humidity", f"{dev['name']} Wilgotność", "sensor", {"unit": "%", "device_class": "humidity"}))
        else:
            specs.append(("power", f"{dev['name']} Zasilanie", "switch", {}))
    elif dev.get("hvac_kind") == "erv":
        specs.append(("power", f"{dev['name']} Zasilanie", "switch", {}))
        specs.append(("fan_speed", f"{dev['name']} Wentylator", "fan", {}))
        specs.append(("current_temp", f"{dev['name']} Temperatura", "sensor", {"unit": "°C", "device_class": "temperature"}))
    else:
        specs.append(("climate", f"{dev['name']} Ogrzewanie/Klima", "climate", {"min_temp": 16, "max_temp": 35, "temp_step": 0.5}))
        specs.append(("dhw_climate", f"{dev['name']} CWU", "climate", {"min_temp": 30, "max_temp": 60, "temp_step": 1.0}))
        specs.append(("water_out_temp", f"{dev['name']} Temp. zasilania CO", "sensor", {"unit": "°C", "device_class": "temperature"}))
        specs.append(("water_in_temp", f"{dev['name']} Temp. powrotu CO", "sensor", {"unit": "°C", "device_class": "temperature"}))
        specs.append(("outdoor_temp", f"{dev['name']} Temp. zewnętrzna", "sensor", {"unit": "°C", "device_class": "temperature"}))

    for prop_key, prop_name, comp, extra in specs:
        map_id = f"{dev_id}__{prop_key}"
        mappings[map_id] = {
            "id": map_id,
            "device_id": dev_id,
            "prop_key": prop_key,
            "prop_name": prop_name,
            "component": comp,
            "extra": extra,
        }
        created.append(mappings[map_id])

    Storage.save_mappings(mappings)
    republish_all_discovery()
    return {"ok": True, "created": len(created)}


@app.get("/api/gateways")
def api_get_gateways():
    out = []
    for gw_id, gw in gateways.items():
        item = dict(gw)
        item["status"] = hvac_manager.gateway_status.get(gw_id, {"connected": False, "frames_rx": 0, "frames_tx": 0})
        out.append(item)
    return {"gateways": out}


@app.post("/api/gateways")
async def api_add_gateway(request: Request):
    body = await request.json()
    gw_id = (body.get("id") or f"gw_{uuid.uuid4().hex[:6]}").strip()
    gateways[gw_id] = {
        "id": gw_id,
        "name": (body.get("name") or "Bramka RS485 F1/F2").strip(),
        "protocol": (body.get("protocol") or "nasa_tcp").strip(),
        "host": (body.get("host") or "").strip(),
        "port": int(body.get("port") or 502),
        "modbus_unit_id": int(body.get("modbus_unit_id") or 1),
        "poll_interval": int(body.get("poll_interval") or 10),
        "enabled": bool(body.get("enabled", True)),
    }
    Storage.save_gateways(gateways)
    hvac_manager.sync_gateways()
    return {"ok": True, "gateway": gateways[gw_id]}


@app.delete("/api/gateways/{gw_id}")
def api_delete_gateway(gw_id: str):
    gateways.pop(gw_id, None)
    Storage.save_gateways(gateways)
    return {"ok": True}


@app.get("/api/mappings")
def api_get_mappings():
    res = []
    for m in mappings.values():
        item = dict(m)
        dev = devices.get(m.get("device_id", ""), {})
        item["device_name"] = dev.get("name", m.get("device_id"))
        item["device_type"] = dev.get("type", "")
        res.append(item)
    return {"mappings": res}


@app.post("/api/mappings")
async def api_add_mapping(request: Request):
    body = await request.json()
    dev_id = (body.get("device_id") or "").strip()
    prop_key = (body.get("prop_key") or "").strip()
    if not dev_id or not prop_key:
        return JSONResponse({"ok": False, "error": "Wymagane urządzenie oraz właściwość"}, status_code=400)
    map_id = f"{dev_id}__{prop_key}"
    mappings[map_id] = {
        "id": map_id,
        "device_id": dev_id,
        "prop_key": prop_key,
        "prop_name": (body.get("prop_name") or f"{dev_id} {prop_key}").strip(),
        "component": (body.get("component") or "sensor").strip(),
        "extra": body.get("extra") or {},
    }
    Storage.save_mappings(mappings)
    republish_all_discovery()
    return {"ok": True, "mapping": mappings[map_id]}


@app.delete("/api/mappings/{map_id}")
def api_delete_mapping(map_id: str):
    m = mappings.pop(map_id, None)
    if m:
        dev = devices.get(m.get("device_id", ""), {"id": m.get("device_id", ""), "name": ""})
        disc_topic, _ = MQTTDiscoveryBuilder.build_config(
            prefix=settings.get("mqtt_prefix", "samsung_hub"),
            component=m.get("component", "sensor"),
            device_id=dev["id"],
            device_name=dev.get("name", dev["id"]),
            prop_key=m.get("prop_key", ""),
            prop_name=m.get("prop_name", ""),
            extra_options=m.get("extra") or {},
        )
        mqtt_service.remove_discovery(disc_topic)
        Storage.save_mappings(mappings)
    return {"ok": True}


@app.post("/api/mappings/{map_id}/test")
def api_test_mapping(map_id: str):
    m = mappings.get(map_id)
    if not m:
        return JSONResponse({"ok": False, "error": "Nie znaleziono mapowania"}, status_code=404)
    dev_id = m["device_id"]
    dev = devices.get(dev_id)
    if not dev:
        return JSONResponse({"ok": False, "error": "Brak urządzenia"}, status_code=404)
    # Republikuj discovery + online status tak jak w Tuya UniFi Hub
    extra = dict(m.get("extra") or {})
    extra["model"] = dev.get("model", "Samsung Local")
    disc_topic, cfg = MQTTDiscoveryBuilder.build_config(
        prefix=settings.get("mqtt_prefix", "samsung_hub"),
        component=m.get("component", "sensor"),
        device_id=dev["id"],
        device_name=dev.get("name", dev["id"]),
        prop_key=m.get("prop_key", ""),
        prop_name=m.get("prop_name", ""),
        extra_options=extra,
    )
    mqtt_service.publish_status_online()
    mqtt_service.publish_discovery(disc_topic, cfg)
    if dev.get("type") == "tv":
        tv_manager.poll_single(dev_id, dev)
    elif dev.get("type") == "smartthings":
        st_manager.poll_single(dev_id, dev)
    elif dev.get("type") == "denon":
        denon_manager.poll_single(dev_id, dev)
    elif dev.get("type") == "google":
        google_manager.poll_single(dev_id, dev)
    publish_device_mappings(dev_id)
    return {"ok": True, "discovery_topic": disc_topic, "state": dev.get("state", {})}


@app.post("/api/mappings/republish_all")
def api_republish_all():
    republish_all_discovery()
    return {"ok": True, "count": len(mappings)}
