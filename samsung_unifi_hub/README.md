# Samsung Local UniFi Hub

Lokalny mostek urządzeń Samsung do MQTT (Home Assistant & F&Home Discovery) bez chmury SmartThings.

## Obsługiwane urządzenia
1. **Telewizory Samsung Tizen (The Frame, QLED, Crystal UHD)** — lokalnie przez sieć LAN (HTTP `:8001`, WebSocket `:8002`, Art Mode, Wake-on-LAN).
2. **Pompy ciepła Samsung EHS Split (`SAC_EHS_SPLIT`), rekuperatory (`SAC_ERV`) i klimatyzatory (`SAC_RAC`/`DVM`)** — lokalnie przez bramkę **RS485 → TCP** podpiętą do zacisków **F1/F2** (protokół Samsung NASA) lub przez **Modbus TCP** (`MIM-B19N`).
