# Phase 2 — Single Interface via Home Assistant

Goal: EG4 6000XP + Sungold Power 10K + JK battery bank + (later) whole-home
CT sensors, all visible in **one** interface — Home Assistant at
`10.10.10.49` — with the Pi at `10.10.10.33` as the polling hub.

## Architecture

```
EG4 6000XP ── RS485 (485A/485B meter pins) ── USB-RS485 #1 ─┐
Sungold 10K ── RS485 (RJ45 dongle port) ─── USB-RS485 #2 ───┤
JK-PB batteries ── RS485-2 bus ── ZK-U10/CH340 ─────────────┤
                                                             ▼
                    Pi 10.10.10.33: solar-monitor + Mosquitto
                                                             │ MQTT discovery
                                                             ▼
                    Home Assistant 10.10.10.49 (single dashboard)
```

## What changed in this repo

- `src/inverter_profiles.py` — **EG4 6000XP** (LuxPower SNA platform,
  input registers FC 0x04; packed SOC/SOH split + derived battery/PV power)
  and **Sungold Power SPH10048P 10K** (SRNE ASF split-phase, holding
  registers FC 0x03, SRNE MODBUS v1.96; signed battery current, 32-bit
  energy totals, derived battery/PV/load power). Register maps sourced
  from joyfulhouse/eg4_web_monitor DATA_MAPPING.md and the verified
  ha-solarman SRNE ASF profile — every address is sourced, none invented.
- `src/serial_manager.py` — real Modbus RTU polling (`_read_modbus`):
  walks per-profile read blocks, CRC-validated transactions, per-block
  error isolation, health/staleness tracking, sim:// support for
  hardware-free testing.
- `src/mqtt_bridge.py` — Mosquitto publishing with **HA auto-discovery**:
  each device becomes one HA device with sensors carrying proper
  units/device_class/state_class; kWh totals are `total_increasing` so
  they feed the HA Energy dashboard directly. No-op if `MQTT_HOST` unset
  (the platform stays standalone).
- `deploy/` — systemd unit + mosquitto config.

## Wiring

| Device | Port on equipment | Adapter | Baud | Notes |
|---|---|---|---|---|
| EG4 6000XP | 485A/485B (meter) pins | USB-RS485 (CH340/FTDI) | 9600 8N1 | RS485 A→A, B→B; **remove** if a smart meter uses those pins |
| Sungold 10K | RJ45 dongle port | USB-RS485 (CH340) | 9600 8N1 | RJ45 pinout per SRNE: RS485 uses pins 4/5 (verify with dongle pinout) |
| JK batteries | RS485-2 bus | ZK-U10 + CH340 (existing) | 115200 | unchanged from phase 1 |

⚠️ One USB-RS485 adapter per bus. The EG4 RS485 meter pins and the JK
battery RS485-2 bus are **separate buses** — never bridge them.

If any inverter's RS485 port is already occupied by BMS↔inverter comms,
poll through a Waveshare RS485-to-Ethernet adapter instead (the poller
speaks Modbus RTU over the USB side transparently; TCP mode is a future
addition).

## Pi setup (10.10.10.33)

```bash
sudo apt install -y mosquitto mosquitto-clients
sudo cp deploy/mosquitto.conf /etc/mosquitto/conf.d/solar.conf
sudo systemctl enable --now mosquitto

python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env   # set MQTT_HOST=10.10.10.33

# Add ports via the API or ports.json, e.g.:
#   /dev/ttyUSB0 → inverter_type=eg4_6000xp
#   /dev/ttyUSB1 → inverter_type=sungold_sph_10k
#   /dev/ttyUSB2 → inverter_type=jk_bms (existing JK pair)
python src/main.py

sudo cp deploy/solar-monitor.service /etc/systemd/system/
sudo systemctl enable --now solar-monitor
```

Verify the bridge:

```bash
mosquitto_sub -h 10.10.10.33 -t 'solar/#' -v
mosquitto_sub -h 10.10.10.33 -t 'homeassistant/#' -v   # discovery payloads
```

## Home Assistant (10.10.10.49)

1. Settings → Devices & Services → **Add Integration → MQTT**
   (broker `10.10.10.33:1883`).
2. Every polled device appears automatically as a **device** with all its
   sensors — no YAML. Entity IDs: `sensor.<device>_<metric>`.
3. Energy dashboard: Settings → Dashboards → Energy.
   - EG4: grid import/export from `grid_import_power`/`grid_export_power`
     (power sensors → configure "grid consumption" with both);
     solar from `pv_power`; battery from `battery_charge_power` /
     `battery_discharge_power`.
   - Sungold: use `today_*_kwh` / `total_*_kwh` totals directly.
4. The existing FastAPI dashboard (`http://10.10.10.33:8000`) stays up as
   the ops/service view.

## Status codes (numeric metrics; map in HA if desired)

- EG4 `device_status`, Sungold `machine_state` / `charge_state` /
  `fault_code_1/2`: raw protocol values — see the lookup tables in the
  ha-solarman SRNE ASF profile and eg4_web_monitor docs. Exposing them as
  HA template sensors with friendly names is a Phase 3 nicety.

## Roadmap

- Phase 3: whole-home CT sensors (user has hardware) — likely ESPHome or
  Shelly EM → MQTT → same HA Energy dashboard.
- Modbus TCP transport for Waveshare adapters (optional).
- 7 batteries / 4 BMS types: JK pair done; add profiles per bank as
  protocols are identified (JK 5AA5, PACE, Daly, JK-BT are common).
- Control (charge/discharge registers) stays disabled behind ENABLE_WRITES.
