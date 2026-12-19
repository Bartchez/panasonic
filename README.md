# Samsung Local UniFi Hub – Home Assistant Add-on Repository

Lokalny mostek **Samsung LAN / RS485 NASA / Modbus TCP → MQTT** z **Home Assistant & F&Home MQTT Discovery** oraz integracją **UniFi OS** — bez chmury SmartThings.

## 🚀 Instalacja w Home Assistancie (1 kliknięcie)

[![Dodaj repozytorium do mojego Home Assistanta](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FBartchez%2Fpanasonic)

### Lub ręcznie:
1. W Home Assistancie przejdź do **Ustawienia → Dodatki → Sklep z dodatkami**.
2. W prawym górnym rogu kliknij **⋮ (trzy kropki) → Repozytoria**.
3. Wklej adres repozytorium:
   ```
   https://github.com/Bartchez/panasonic
   ```
4. Kliknij **Dodaj**, odśwież stronę sklepu i zainstaluj **Samsung Local UniFi Hub**.

## ✨ Główne funkcje
- **Lokalne sterowanie TV Samsung (Tizen 2016–2026, w tym The Frame & QLED)** po sieci LAN:
  - Wykrywanie automatyczne z sieci LAN / UniFi (`http://<IP>:8001/api/v2/`).
  - Parowanie 1 kliknięciem (WebSocket `wss://<IP>:8002` + zapis tokenu).
  - Wake-on-LAN (włączanie z uśpienia), Power, Volume, Mute, Source, klawisze pilota.
  - Obsługa **Art Mode** dla Samsung The Frame.
- **Lokalne sterowanie HVAC Samsung bez chmury SmartThings** — pompy ciepła **EHS Split (`SAC_EHS_SPLIT`)**, rekuperatory **ERV (`SAC_ERV`)** i klimatyzatory (**RAC / DVM / WindFree**):
  - **Protokół Samsung NASA po bramce RS485 → TCP** (np. Waveshare RS485-to-ETH, Elfin EW11, ESP32 Serial-TCP podpięte równolegle pod zaciski **F1/F2**).
  - **Modbus TCP** (dla modułów interfejsu **Samsung MIM-B19N**).
  - Automatyczne wykrywanie jednostek z magistrali (temperatura zadana, aktualna, CWU/DHW, zasilanie/powrót wody, zewnętrzna, tryby pracy, biegi wentylacji ERV).
- **Integracja UniFi OS & Fixed IP**: podgląd klientów sieci, filtrowanie urządzeń Samsung po adresie MAC (OUI) i stała rezerwacja DHCP jednym kliknięciem.
- **Mostek MQTT + Home Assistant / F&Home MQTT Discovery**:
  - Kompatybilny z formatem F&Home (`r1s1_wp` dla `switch`, `thermo_w_lcd` dla `climate`) oraz natywnym HA (`sensor`, `binary_sensor`, `fan`, `light`).
  - Wbudowany przycisk **Test** dla każdego mapowania i test zbiorczy.
- **Pełna integracja z panelem bocznym HA (Ingress)**.
