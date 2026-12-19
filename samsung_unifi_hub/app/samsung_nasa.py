import logging
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("SamsungHVAC")

# =============================================================================
# Protokół Samsung NASA (magistrala RS485 F1/F2 przez bramkę RS485 -> TCP)
# Obsługuje: Pompy ciepła EHS Split (SAC_EHS_SPLIT), Rekuperatory ERV (SAC_ERV),
# Klimatyzatory RAC / CAC / DVM / WindFree.
# =============================================================================

NASA_START = 0x32
NASA_END = 0x34

# Klasy adresowe NASA
CLASS_OUTDOOR = 0x10
CLASS_INDOOR = 0x20       # EHS Split / Klimatyzatory wewnętrzne
CLASS_ERV = 0x30          # Rekuperatory SAC_ERV
CLASS_NASA_CTRL = 0x80    # Nasz kontroler / mostek

# Najważniejsze rejestry NASA (Message ID)
MSG_POWER = 0x4000          # enum: 0=off, 1=on
MSG_OP_MODE = 0x4001        # enum: 0=auto, 1=cool, 2=dry, 3=fan, 4=heat
MSG_ERV_MODE = 0x4002       # enum: 0=normal, 1=bypass, 2=sleep, 3=away
MSG_FAN_MODE = 0x4006       # enum: 0=auto, 1=low, 2=mid, 3=high, 4=turbo
MSG_DHW_POWER = 0x4065      # enum: 0=off, 1=on (CWU pompa EHS)
MSG_ERV_FAN = 0x407E        # enum: bieg wentylatora ERV
MSG_TARGET_TEMP = 0x4201    # int16 / 10 (°C)
MSG_ROOM_TEMP = 0x4203      # int16 / 10 (°C)
MSG_DHW_TARGET = 0x4235     # int16 / 10 (°C)
MSG_WATER_IN = 0x4236       # int16 / 10 (°C) - powrót CO
MSG_DHW_CURRENT = 0x4237    # int16 / 10 (°C) - aktualna temp CWU
MSG_WATER_OUT = 0x4238      # int16 / 10 (°C) - zasilanie CO
MSG_OUTDOOR_TEMP = 0x8204   # int16 / 10 (°C) - temp zewnętrzna

OP_MODE_TO_STR = {0: "auto", 1: "cool", 2: "dry", 3: "fan", 4: "heat"}
STR_TO_OP_MODE = {v: k for k, v in OP_MODE_TO_STR.items()}

FAN_MODE_TO_STR = {0: "auto", 1: "low", 2: "mid", 3: "high", 4: "turbo"}
STR_TO_FAN_MODE = {v: k for k, v in FAN_MODE_TO_STR.items()}

ERV_MODE_TO_STR = {0: "normal", 1: "bypass", 2: "sleep", 3: "away"}
STR_TO_ERV_MODE = {v: k for k, v in ERV_MODE_TO_STR.items()}


def crc16_ccitt(data: bytes) -> int:
    crc = 0x0000
    for b in data:
        crc ^= (b << 8)
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _msg_value_size(msg_id: int) -> int:
    """Rozmiar wartości w bajtach wg bitów 9-10 NASA Message ID."""
    msg_type = (msg_id >> 9) & 0x03
    if msg_type == 0:
        return 1  # enum
    if msg_type == 1:
        return 2  # variable (int16)
    if msg_type == 2:
        return 4  # long variable (int32)
    return 0      # structure (pomijamy przy prostym dekodowaniu)


def decode_nasa_frame(frame: bytes) -> Optional[Dict[str, Any]]:
    """Dekoduje pojedynczą ramkę Samsung NASA (0x32 ... 0x34)."""
    if len(frame) < 14 or frame[0] != NASA_START or frame[-1] != NASA_END:
        return None
    size = (frame[1] << 8) | frame[2]
    if size + 2 != len(frame):
        return None

    # CRC obejmuje bajty od offsetu 3 do len-3 (bez 0x32, bez 2B size, bez 2B CRC i 0x34)
    body = frame[3:-3]
    expected_crc = (frame[-3] << 8) | frame[-2]
    if crc16_ccitt(body) != expected_crc:
        return None

    src = (body[0], body[1], body[2])
    dst = (body[3], body[4], body[5])
    # body[6] = packet_info, body[7] = packet_type/data_type, body[8] = packet_number, body[9] = dataset_count
    pkt_type = (body[7] >> 4) & 0x0F
    data_type = body[7] & 0x0F
    count = body[9]

    datasets: List[Tuple[int, int]] = []
    pos = 10
    for _ in range(count):
        if pos + 2 > len(body):
            break
        msg_id = (body[pos] << 8) | body[pos + 1]
        pos += 2
        val_size = _msg_value_size(msg_id)
        if val_size == 0 or pos + val_size > len(body):
            break
        raw_bytes = body[pos:pos + val_size]
        pos += val_size
        if val_size == 1:
            val = raw_bytes[0]
        elif val_size == 2:
            val = struct.unpack(">h", raw_bytes)[0]
        else:
            val = struct.unpack(">i", raw_bytes)[0]
        datasets.append((msg_id, val))

    return {
        "src": src,
        "dst": dst,
        "src_str": f"{src[0]:02X}.{src[1]:02X}.{src[2]:02X}",
        "dst_str": f"{dst[0]:02X}.{dst[1]:02X}.{dst[2]:02X}",
        "packet_type": pkt_type,
        "data_type": data_type,
        "datasets": datasets,
    }


def encode_nasa_frame(
    dst: Tuple[int, int, int],
    datasets: List[Tuple[int, int]],
    data_type: int = 0x02,  # 0x01=READ, 0x02=WRITE
    packet_num: int = 1,
    src: Tuple[int, int, int] = (CLASS_NASA_CTRL, 0xFF, 0x00),
) -> bytes:
    """Buduje poprawną ramkę NASA z CRC16-CCITT."""
    body = bytearray()
    body.extend(src)
    body.extend(dst)
    body.append(0xC0)  # Packet info (protocol v2, retry=0)
    body.append((0x01 << 4) | (data_type & 0x0F))  # PacketType=Normal(1), DataType=READ/WRITE
    body.append(packet_num & 0xFF)
    body.append(len(datasets) & 0xFF)

    for msg_id, val in datasets:
        body.extend(struct.pack(">H", msg_id))
        val_size = _msg_value_size(msg_id)
        if val_size == 1:
            body.append(int(val) & 0xFF)
        elif val_size == 2:
            body.extend(struct.pack(">h", int(val)))
        elif val_size == 4:
            body.extend(struct.pack(">i", int(val)))

    crc = crc16_ccitt(bytes(body))
    size = len(body) + 4  # 2B size + body + 2B CRC
    frame = bytearray([NASA_START])
    frame.extend(struct.pack(">H", size))
    frame.extend(body)
    frame.extend(struct.pack(">H", crc))
    frame.append(NASA_END)
    return bytes(frame)


def parse_nasa_address(addr_str: str) -> Tuple[int, int, int]:
    parts = [p.strip() for p in addr_str.replace(":", ".").split(".") if p.strip()]
    if len(parts) == 3:
        return (int(parts[0], 16), int(parts[1], 16), int(parts[2], 16))
    return (CLASS_INDOOR, 0x00, 0x00)


# =============================================================================
# Lekki klient Modbus TCP (dla modułów Samsung MIM-B19N bez zależności C)
# =============================================================================

class SimpleModbusTCPClient:
    def __init__(self, host: str, port: int = 502, timeout: float = 3.0):
        self.host = host
        self.port = int(port)
        self.timeout = timeout
        self._tx_id = 1

    def _exchange(self, unit_id: int, pdu: bytes) -> Optional[bytes]:
        self._tx_id = (self._tx_id % 65000) + 1
        mbap = struct.pack(">HHHB", self._tx_id, 0, len(pdu) + 1, unit_id)
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as s:
                s.sendall(mbap + pdu)
                hdr = s.recv(7)
                if len(hdr) < 7:
                    return None
                _, _, length, _ = struct.unpack(">HHHB", hdr)
                resp_pdu = s.recv(max(0, length - 1))
                return resp_pdu
        except Exception as e:
            logger.debug(f"Modbus TCP {self.host}:{self.port} blad: {e}")
            return None

    def read_holding_registers(self, unit_id: int, address: int, count: int) -> Optional[List[int]]:
        pdu = struct.pack(">BHH", 3, address, count)
        resp = self._exchange(unit_id, pdu)
        if not resp or len(resp) < 2 or resp[0] != 3:
            return None
        byte_count = resp[1]
        data = resp[2:2 + byte_count]
        return [struct.unpack(">H", data[i:i + 2])[0] for i in range(0, len(data), 2)]

    def write_single_register(self, unit_id: int, address: int, value: int) -> bool:
        pdu = struct.pack(">BHH", 6, address, value & 0xFFFF)
        resp = self._exchange(unit_id, pdu)
        return bool(resp and len(resp) >= 5 and resp[0] == 6)


# =============================================================================
# Menadżer bramek HVAC (RS485 NASA TCP + Modbus TCP)
# =============================================================================

class SamsungHVACManager:
    """
    Zarządza połączeniami z bramkami RS485->TCP (Samsung NASA na F1/F2) oraz Modbus TCP (MIM-B19N).
    Automatycznie odkrywa pompy ciepła (EHS), rekuperatory (ERV) i klimatyzatory.
    """

    def __init__(
        self,
        get_gateways_fn: Callable[[], Dict[str, Any]],
        on_hvac_update: Callable[[str, Dict[str, Any], Dict[str, Any]], None],
    ):
        self.get_gateways_fn = get_gateways_fn
        self.on_hvac_update = on_hvac_update
        self._stop_event = threading.Event()
        self._workers: Dict[str, threading.Thread] = {}
        self._sockets: Dict[str, socket.socket] = {}
        self._lock = threading.Lock()
        self._pkt_num = 1
        self.gateway_status: Dict[str, Dict[str, Any]] = {}

    def start(self):
        self._stop_event.clear()
        self.sync_gateways()

    def stop(self):
        self._stop_event.set()
        with self._lock:
            for s in list(self._sockets.values()):
                try:
                    s.close()
                except Exception:
                    pass
            self._sockets.clear()

    def sync_gateways(self):
        gateways = self.get_gateways_fn()
        for gw_id, gw in gateways.items():
            if not gw.get("enabled", True):
                continue
            if gw_id not in self._workers or not self._workers[gw_id].is_alive():
                t = threading.Thread(target=self._gateway_loop, args=(gw_id,), daemon=True, name=f"HVAC-{gw_id}")
                self._workers[gw_id] = t
                t.start()

    def _update_gw_status(self, gw_id: str, **kwargs):
        st = self.gateway_status.setdefault(
            gw_id,
            {"connected": False, "frames_rx": 0, "frames_tx": 0, "last_frame_at": 0, "last_error": ""},
        )
        st.update(kwargs)

    def _gateway_loop(self, gw_id: str):
        while not self._stop_event.is_set():
            gateways = self.get_gateways_fn()
            gw = gateways.get(gw_id)
            if not gw or not gw.get("enabled", True):
                self._update_gw_status(gw_id, connected=False)
                break

            protocol = gw.get("protocol", "nasa_tcp")
            if protocol == "modbus_tcp":
                self._poll_modbus_gateway(gw_id, gw)
                self._stop_event.wait(float(gw.get("poll_interval", 10)))
            else:
                self._run_nasa_tcp_session(gw_id, gw)
                self._stop_event.wait(5.0)

    def _run_nasa_tcp_session(self, gw_id: str, gw: Dict[str, Any]):
        host = (gw.get("host") or "").strip()
        port = int(gw.get("port") or 502)
        if not host:
            self._update_gw_status(gw_id, connected=False, last_error="Brak adresu IP bramki")
            return

        sock = None
        try:
            logger.info(f"[NASA:{gw_id}] Laczenie z bramka RS485-TCP {host}:{port}...")
            sock = socket.create_connection((host, port), timeout=10.0)
            sock.settimeout(2.0)
            with self._lock:
                self._sockets[gw_id] = sock
            self._update_gw_status(gw_id, connected=True, last_error="")
            logger.info(f"[NASA:{gw_id}] Polaczono z {host}:{port}!")

            buf = bytearray()
            while not self._stop_event.is_set():
                # Sprawdź, czy bramka nadal istnieje
                if gw_id not in self.get_gateways_fn():
                    break
                try:
                    chunk = sock.recv(1024)
                    if not chunk:
                        raise ConnectionError("Bramka zamknęła połączenie TCP")
                    buf.extend(chunk)
                    self._process_nasa_buffer(gw_id, buf)
                except socket.timeout:
                    continue
        except Exception as e:
            self._update_gw_status(gw_id, connected=False, last_error=str(e))
            logger.warning(f"[NASA:{gw_id}] Rozlaczono z {host}:{port}: {e}")
        finally:
            with self._lock:
                if self._sockets.get(gw_id) is sock:
                    self._sockets.pop(gw_id, None)
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass

    def _process_nasa_buffer(self, gw_id: str, buf: bytearray):
        while len(buf) >= 14:
            try:
                start_idx = buf.index(NASA_START)
            except ValueError:
                buf.clear()
                return
            if start_idx > 0:
                del buf[:start_idx]
            if len(buf) < 4:
                return
            size = (buf[1] << 8) | buf[2]
            if size < 12 or size > 1500:
                del buf[0]
                continue
            total_len = size + 2
            if len(buf) < total_len:
                return
            frame = bytes(buf[:total_len])
            if frame[-1] != NASA_END:
                del buf[0]
                continue
            del buf[:total_len]

            parsed = decode_nasa_frame(frame)
            if not parsed:
                continue

            st = self.gateway_status.setdefault(gw_id, {"frames_rx": 0, "frames_tx": 0})
            st["frames_rx"] = st.get("frames_rx", 0) + 1
            st["last_frame_at"] = time.time()
            self._handle_nasa_packet(gw_id, parsed)

    def _handle_nasa_packet(self, gw_id: str, parsed: Dict[str, Any]):
        src = parsed["src"]
        src_class = src[0]
        src_str = parsed["src_str"]

        if src_class == CLASS_NASA_CTRL:
            return

        if src_class == CLASS_ERV:
            hvac_kind = "erv"
            default_name = f"Samsung ERV {src_str}"
            model = "SAC_ERV"
        elif src_class == CLASS_OUTDOOR:
            hvac_kind = "outdoor"
            default_name = f"Samsung Outdoor {src_str}"
            model = "SAC_OUTDOOR"
        else:
            hvac_kind = "ehs_ac"
            default_name = f"Samsung EHS/AC {src_str}"
            model = "SAC_EHS_SPLIT"

        dev_id = f"nasa_{gw_id}_{src_str.replace('.', '_')}"
        state: Dict[str, Any] = {"online": True}

        for msg_id, val in parsed["datasets"]:
            if msg_id == MSG_POWER:
                state["power"] = bool(val)
            elif msg_id == MSG_OP_MODE:
                state["mode"] = OP_MODE_TO_STR.get(val, str(val))
            elif msg_id == MSG_ERV_MODE:
                state["erv_mode"] = ERV_MODE_TO_STR.get(val, str(val))
            elif msg_id in (MSG_FAN_MODE, MSG_ERV_FAN):
                state["fan_speed"] = FAN_MODE_TO_STR.get(val, str(val))
            elif msg_id == MSG_TARGET_TEMP:
                state["target_temp"] = round(val / 10.0, 1)
            elif msg_id == MSG_ROOM_TEMP:
                state["current_temp"] = round(val / 10.0, 1)
            elif msg_id == MSG_DHW_POWER:
                state["dhw_power"] = bool(val)
            elif msg_id == MSG_DHW_TARGET:
                state["dhw_target_temp"] = round(val / 10.0, 1)
            elif msg_id == MSG_DHW_CURRENT:
                state["dhw_current_temp"] = round(val / 10.0, 1)
            elif msg_id == MSG_WATER_OUT:
                state["water_out_temp"] = round(val / 10.0, 1)
            elif msg_id == MSG_WATER_IN:
                state["water_in_temp"] = round(val / 10.0, 1)
            elif msg_id == MSG_OUTDOOR_TEMP:
                state["outdoor_temp"] = round(val / 10.0, 1)
            else:
                state[f"reg_{msg_id:04X}"] = val

        meta = {
            "id": dev_id,
            "name": default_name,
            "type": "hvac",
            "hvac_kind": hvac_kind,
            "model": model,
            "gateway_id": gw_id,
            "nasa_address": src_str,
            "protocol": "nasa_tcp",
        }
        self.on_hvac_update(dev_id, meta, state)

    def _poll_modbus_gateway(self, gw_id: str, gw: Dict[str, Any]):
        host = (gw.get("host") or "").strip()
        port = int(gw.get("port") or 502)
        unit_id = int(gw.get("modbus_unit_id") or 1)
        if not host:
            self._update_gw_status(gw_id, connected=False, last_error="Brak IP bramki Modbus")
            return

        client = SimpleModbusTCPClient(host, port)
        # Standardowa mapa MIM-B19N (rejestry bazowe dla jednostki 0)
        regs = client.read_holding_registers(unit_id, 0, 12)
        if regs is None:
            self._update_gw_status(gw_id, connected=False, last_error=f"Brak odpowiedzi Modbus TCP z {host}:{port}")
            return

        st = self.gateway_status.setdefault(gw_id, {"frames_rx": 0, "frames_tx": 0})
        st["frames_rx"] = st.get("frames_rx", 0) + 1
        st["last_frame_at"] = time.time()
        self._update_gw_status(gw_id, connected=True, last_error="")

        dev_id = f"modbus_{gw_id}_u{unit_id}"
        state = {
            "online": True,
            "power": bool(regs[0]) if len(regs) > 0 else False,
            "mode": OP_MODE_TO_STR.get(regs[1], "heat") if len(regs) > 1 else "heat",
            "target_temp": round(regs[2] / 10.0, 1) if len(regs) > 2 else 21.0,
            "current_temp": round(regs[3] / 10.0, 1) if len(regs) > 3 else 21.0,
            "water_out_temp": round(regs[4] / 10.0, 1) if len(regs) > 4 else 0.0,
            "dhw_power": bool(regs[5]) if len(regs) > 5 else False,
            "dhw_target_temp": round(regs[6] / 10.0, 1) if len(regs) > 6 else 45.0,
            "dhw_current_temp": round(regs[7] / 10.0, 1) if len(regs) > 7 else 45.0,
        }
        meta = {
            "id": dev_id,
            "name": f"{gw.get('name', 'Samsung Modbus')} (ID {unit_id})",
            "type": "hvac",
            "hvac_kind": "ehs_ac",
            "model": "MIM-B19N",
            "gateway_id": gw_id,
            "modbus_unit_id": unit_id,
            "protocol": "modbus_tcp",
        }
        self.on_hvac_update(dev_id, meta, state)

    def send_hvac_command(self, dev: Dict[str, Any], prop: str, value: Any) -> Dict[str, Any]:
        gw_id = dev.get("gateway_id", "")
        gateways = self.get_gateways_fn()
        gw = gateways.get(gw_id)
        if not gw:
            return {"ok": False, "error": f"Nie znaleziono bramki {gw_id}"}

        protocol = dev.get("protocol") or gw.get("protocol", "nasa_tcp")
        val_str = str(value).strip().lower()

        if protocol == "modbus_tcp":
            client = SimpleModbusTCPClient(gw["host"], int(gw.get("port") or 502))
            unit_id = int(dev.get("modbus_unit_id") or gw.get("modbus_unit_id") or 1)
            if prop == "power":
                ok = client.write_single_register(unit_id, 0, 1 if val_str in ("1", "on", "true") else 0)
            elif prop == "mode":
                ok = client.write_single_register(unit_id, 1, STR_TO_OP_MODE.get(val_str, 4))
            elif prop == "target_temp":
                ok = client.write_single_register(unit_id, 2, int(round(float(value) * 10)))
            elif prop == "dhw_power":
                ok = client.write_single_register(unit_id, 5, 1 if val_str in ("1", "on", "true") else 0)
            elif prop == "dhw_target_temp":
                ok = client.write_single_register(unit_id, 6, int(round(float(value) * 10)))
            else:
                return {"ok": False, "error": f"Nieobsługiwana komenda Modbus: {prop}"}
            return {"ok": ok, "error": "" if ok else "Błąd zapisu Modbus TCP"}

        # Protokół NASA RS485-TCP
        dst = parse_nasa_address(dev.get("nasa_address", "20.00.00"))
        datasets: List[Tuple[int, int]] = []

        if prop == "power":
            datasets.append((MSG_POWER, 1 if val_str in ("1", "on", "true") else 0))
        elif prop == "mode":
            if val_str == "off":
                datasets.append((MSG_POWER, 0))
            else:
                datasets.append((MSG_POWER, 1))
                datasets.append((MSG_OP_MODE, STR_TO_OP_MODE.get(val_str, 4)))
        elif prop == "target_temp":
            datasets.append((MSG_TARGET_TEMP, int(round(float(value) * 10))))
        elif prop == "fan_speed":
            reg = MSG_ERV_FAN if dev.get("hvac_kind") == "erv" else MSG_FAN_MODE
            datasets.append((reg, STR_TO_FAN_MODE.get(val_str, 0)))
        elif prop == "erv_mode":
            datasets.append((MSG_ERV_MODE, STR_TO_ERV_MODE.get(val_str, 0)))
        elif prop == "dhw_power":
            datasets.append((MSG_DHW_POWER, 1 if val_str in ("1", "on", "true") else 0))
        elif prop == "dhw_target_temp":
            datasets.append((MSG_DHW_TARGET, int(round(float(value) * 10))))
        else:
            return {"ok": False, "error": f"Nieobsługiwana właściwość NASA: {prop}"}

        self._pkt_num = (self._pkt_num % 254) + 1
        frame = encode_nasa_frame(dst, datasets, data_type=0x02, packet_num=self._pkt_num)

        with self._lock:
            sock = self._sockets.get(gw_id)
        if not sock:
            return {"ok": False, "error": f"Bramka NASA {gw_id} nie jest połączona"}
        try:
            sock.sendall(frame)
            st = self.gateway_status.setdefault(gw_id, {"frames_rx": 0, "frames_tx": 0})
            st["frames_tx"] = st.get("frames_tx", 0) + 1
            logger.info(f"[NASA:{gw_id}] Wyslano WRITE do {dev.get('nasa_address')}: {prop}={value}")
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": f"Błąd wysyłania ramki NASA: {e}"}
