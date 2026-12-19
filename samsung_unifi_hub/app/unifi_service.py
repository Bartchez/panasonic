import logging
import subprocess
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger("UniFiManager")

# Popularne prefiksy MAC (OUI) Samsung Electronics
SAMSUNG_OUI_PREFIXES = (
    "00:07:AB", "00:12:47", "00:12:FB", "00:15:99", "00:16:32", "00:16:6B",
    "00:17:C9", "00:17:D5", "00:18:AF", "00:1A:8A", "00:1B:98", "00:1C:43",
    "00:1D:25", "00:1E:7D", "00:1F:CC", "00:21:19", "00:21:4C", "00:23:39",
    "00:23:99", "00:24:54", "00:24:90", "00:24:91", "00:25:66", "00:25:67",
    "00:26:37", "00:26:5D", "00:26:5F", "10:1D:C0", "14:49:E0", "18:3A:2D",
    "1C:62:B8", "20:13:E0", "24:4B:81", "28:98:7B", "2C:44:01", "30:CD:A7",
    "34:23:BA", "38:01:97", "3C:5A:37", "40:0E:85", "44:4E:1A", "48:44:F7",
    "4C:BC:A5", "50:01:BB", "50:32:75", "50:85:69", "54:40:AD", "54:88:0E",
    "58:C3:8B", "5C:0A:5B", "5C:3C:27", "60:6B:BD", "60:A1:0A", "64:77:91",
    "64:B3:10", "68:27:37", "68:48:98", "6C:2F:2C", "6C:83:36", "70:F9:27",
    "74:45:CE", "78:1F:DB", "78:25:AD", "78:47:1D", "78:52:1A", "78:9E:D0",
    "78:AB:BB", "78:BD:BC", "7C:0B:C6", "80:18:A7", "84:11:9E", "84:25:DB",
    "84:38:38", "84:A4:66", "88:32:9B", "8C:71:F8", "8C:77:12", "90:18:7C",
    "94:35:0A", "94:51:03", "98:52:B1", "9C:02:98", "9C:3A:AF", "A0:07:98",
    "A0:21:95", "A0:82:1F", "A4:07:B6", "A4:EB:D3", "A8:06:00", "AC:36:13",
    "AC:5F:3E", "B0:47:BF", "B0:72:BF", "B4:07:F9", "B4:3A:28", "B4:79:A7",
    "B8:5E:7B", "BC:14:85", "BC:20:A4", "BC:44:86", "BC:72:B1", "BC:8C:CD",
    "C0:65:99", "C0:97:27", "C4:42:02", "C4:57:6E", "C4:73:1E", "C8:19:F7",
    "C8:BA:94", "CC:07:AB", "CC:3A:61", "CC:B1:1A", "D0:17:6A", "D0:22:BE",
    "D0:59:E4", "D0:66:7B", "D0:87:E2", "D0:DF:C7", "D4:87:D8", "D4:E8:B2",
    "D8:31:CF", "D8:57:EF", "D8:90:E8", "DC:71:44", "E0:99:71", "E4:12:1D",
    "E4:40:E2", "E4:58:E7", "E4:7C:F9", "E4:92:FB", "E4:E0:C5", "E8:03:9A",
    "E8:50:8B", "EC:1F:72", "EC:9B:F3", "F0:08:F1", "F0:25:B7", "F0:5A:09",
    "F0:6B:CA", "F0:72:8C", "F4:09:D8", "F4:42:8F", "F4:7B:5E", "F4:9F:54",
    "F8:04:2E", "F8:D0:BD", "FC:03:9F", "FC:19:10", "FC:A1:3E",
)


def is_likely_samsung(mac: str, name: str = "", oui: str = "") -> bool:
    mac_up = (mac or "").upper().replace("-", ":")
    if any(mac_up.startswith(p) for p in SAMSUNG_OUI_PREFIXES):
        return True
    blob = f"{name} {oui}".lower()
    return any(k in blob for k in ("samsung", "tizen", "the frame", "qled", "smartthings", "mim-h", "ehs", "erv"))


class UniFiManager:
    def __init__(
        self,
        host: str,
        port: int = 443,
        api_key: str = "",
        user: str = "",
        password: str = "",
        site: str = "default",
        verify_ssl: bool = False,
    ):
        self.host = host.rstrip("/") if host else ""
        self.port = int(port or 443)
        self.api_key = (api_key or "").strip()
        self.user = (user or "").strip()
        self.password = (password or "").strip()
        self.site = site or "default"
        self.verify_ssl = verify_ssl
        self.session = requests.Session()
        self.site_id = "default"
        self.auth_mode = None

        if self.api_key:
            self.session.headers.update({
                "X-API-KEY": self.api_key,
                "Accept": "application/json",
                "Content-Type": "application/json",
            })

    def _get_base_url(self) -> str:
        base = self.host
        if not (base.startswith("http://") or base.startswith("https://")):
            base = f"https://{base}"
        if not (":443" in base or ":8443" in base) and self.port != 443:
            base = f"{base}:{self.port}"
        return base

    def login(self) -> bool:
        if not self.host:
            return False
        base_url = self._get_base_url()

        if self.api_key:
            for test_url in (
                f"{base_url}/proxy/network/integration/v1/sites",
                f"{base_url}/proxy/network/api/s/{self.site}/stat/sta",
            ):
                try:
                    resp = self.session.get(test_url, verify=self.verify_ssl, timeout=4)
                    if resp.status_code == 200:
                        self.auth_mode = "api_key"
                        return True
                except Exception:
                    pass

        if self.user and self.password:
            try:
                resp = self.session.post(
                    f"{base_url}/api/auth/login",
                    json={"username": self.user, "password": self.password},
                    verify=self.verify_ssl,
                    timeout=5,
                )
                if resp.status_code == 200:
                    self.auth_mode = "cookie"
                    return True
            except Exception:
                pass
        return False

    def get_clients(self) -> list:
        if not self.login():
            return []
        base_url = self._get_base_url()
        clients_by_mac = {}

        try:
            resp_all = self.session.get(
                f"{base_url}/proxy/network/api/s/{self.site}/stat/alluser",
                verify=self.verify_ssl,
                timeout=6,
            )
            if resp_all.status_code == 200:
                for u in resp_all.json().get("data", []):
                    mac = u.get("mac", "").upper().replace("-", ":")
                    if not mac:
                        continue
                    name = u.get("name") or u.get("hostname") or f"Klient-{mac[-5:]}"
                    ip = u.get("fixed_ip") or u.get("last_ip") or u.get("ip") or ""
                    oui = u.get("oui") or ""
                    clients_by_mac[mac] = {
                        "mac": mac,
                        "ip": ip,
                        "name": name,
                        "oui": oui,
                        "fixed": bool(u.get("use_fixedip", False)),
                        "online": False,
                        "user_id": u.get("_id", ""),
                        "is_samsung": is_likely_samsung(mac, name, oui),
                    }
        except Exception as e:
            logger.debug(f"Blad stat/alluser: {e}")

        try:
            resp_sta = self.session.get(
                f"{base_url}/proxy/network/api/s/{self.site}/stat/sta",
                verify=self.verify_ssl,
                timeout=6,
            )
            if resp_sta.status_code == 200:
                for s in resp_sta.json().get("data", []):
                    mac = s.get("mac", "").upper().replace("-", ":")
                    if not mac:
                        continue
                    name = s.get("name") or s.get("hostname") or f"Klient-{mac[-5:]}"
                    ip = s.get("ip") or s.get("fixed_ip") or ""
                    oui = s.get("oui") or ""
                    if mac in clients_by_mac:
                        clients_by_mac[mac]["ip"] = ip or clients_by_mac[mac]["ip"]
                        clients_by_mac[mac]["online"] = True
                        if s.get("name"):
                            clients_by_mac[mac]["name"] = s["name"]
                    else:
                        clients_by_mac[mac] = {
                            "mac": mac,
                            "ip": ip,
                            "name": name,
                            "oui": oui,
                            "fixed": bool(s.get("use_fixedip", False)),
                            "online": True,
                            "user_id": s.get("user_id", s.get("_id", "")),
                            "is_samsung": is_likely_samsung(mac, name, oui),
                        }
        except Exception as e:
            logger.debug(f"Blad stat/sta: {e}")

        result = list(clients_by_mac.values())
        result.sort(key=lambda c: (not c["is_samsung"], not c["online"], c["name"].lower()))
        return result

    def set_fixed_ip(self, mac: str, fixed_ip: str, name: str = "") -> dict:
        if not self.login():
            return {"ok": False, "error": "Brak autoryzacji w UniFi OS"}
        mac_low = mac.lower().replace("-", ":")
        base_url = self._get_base_url()

        try:
            resp_all = self.session.get(
                f"{base_url}/proxy/network/api/s/{self.site}/stat/alluser",
                verify=self.verify_ssl,
                timeout=6,
            )
            user_id = None
            if resp_all.status_code == 200:
                for u in resp_all.json().get("data", []):
                    if u.get("mac", "").lower() == mac_low:
                        user_id = u.get("_id")
                        break

            payload = {"use_fixedip": True, "fixed_ip": fixed_ip}
            if name:
                payload["name"] = name

            if user_id:
                url = f"{base_url}/proxy/network/api/s/{self.site}/rest/user/{user_id}"
                r = self.session.put(url, json=payload, verify=self.verify_ssl, timeout=6)
            else:
                url = f"{base_url}/proxy/network/api/s/{self.site}/rest/user"
                payload["mac"] = mac_low
                r = self.session.post(url, json=payload, verify=self.verify_ssl, timeout=6)

            if r.status_code in (200, 201):
                return {"ok": True, "message": f"Zarezerwowano stałe IP {fixed_ip} dla {mac.upper()}"}
            return {"ok": False, "error": f"UniFi zwróciło kod {r.status_code}: {r.text[:200]}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}


def scan_lan_arp() -> list:
    """Fallback skanowania lokalnej tablicy ARP (Linux / Windows)."""
    clients = []
    try:
        out = subprocess.check_output(["arp", "-a"], text=True, timeout=4, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            parts = line.replace("(", "").replace(")", "").split()
            ip = ""
            mac = ""
            for p in parts:
                if p.count(".") == 3 and all(x.isdigit() for x in p.split(".")):
                    ip = p
                elif (p.count(":") == 5 or p.count("-") == 5) and len(p) == 17:
                    mac = p.upper().replace("-", ":")
            if ip and mac and mac != "FF:FF:FF:FF:FF:FF":
                clients.append({
                    "mac": mac,
                    "ip": ip,
                    "name": f"ARP-{ip}",
                    "oui": "",
                    "fixed": False,
                    "online": True,
                    "is_samsung": is_likely_samsung(mac),
                })
    except Exception:
        pass
    return clients
