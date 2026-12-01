#!/usr/bin/env python3
"""
Phase 2 inverter profiles: EG4 6000XP and Sungold Power 10K (SRNE ASF).

Import this module to register the new profiles into INVERTER_PROFILES
(side effect). Register maps are taken from verified community sources,
NOT invented:

- EG4 6000XP (LuxPower SNA-US-6000 "EG4_OFFGRID" family): input registers
  via Modbus function 0x04. Source: joyfulhouse/eg4_web_monitor
  docs/DATA_MAPPING.md + pylxpweb register definitions (registers 0-27,
  127-130, 170, 193-194 apply to the SNA/XP family).
- Sungold Power SPH10048P / 10K split-phase (SRNE "ASF" rebrand):
  holding registers via Modbus function 0x03, SRNE MODBUS Protocol v1.96.
  Source: sooth/ha-solarman-sungold-sph10048p srne_asf_extended.yaml
  (2026-11 corrections verified against live register reads).

Each profile also carries `read_blocks`: a list of (function_code,
start_addr, count) tuples the Modbus poller walks each cycle.
"""
from typing import Callable, Dict, List, Optional, Tuple

from modbus_handler import INVERTER_PROFILES, InverterProfile, ModbusRegister


def _mk(name, manufacturer, baudrate, slave_id, registers, read_blocks,
        poll_interval, post_decode=None):
    return InverterProfile(
        name=name,
        manufacturer=manufacturer,
        protocol="modbus_rtu",
        baudrate=baudrate,
        slave_id=slave_id,
        registers=registers,
        read_blocks=read_blocks,
        poll_interval=poll_interval,
        post_decode=post_decode,
    )


# ---------------------------------------------------------------------------
# EG4 6000XP - split-phase off-grid hybrid (LuxPower SNA platform)
# RS485 on the inverter's 485A/485B (meter) pins, or via Waveshare
# RS485-to-Ethernet in TCP mode. All telemetry is INPUT registers (FC 0x04).
# ---------------------------------------------------------------------------
_EG4_REGISTERS = [
    ModbusRegister(0,   "device_status", "", scale=1, category="general",
                   description="Inverter status code"),
    ModbusRegister(1,   "pv1_voltage", "V", scale=0.1, category="pv"),
    ModbusRegister(2,   "pv2_voltage", "V", scale=0.1, category="pv"),
    ModbusRegister(4,   "battery_voltage", "V", scale=0.1, category="battery"),
    # reg 5 packs SOC (low byte) and SOH (high byte) - split in post_decode
    ModbusRegister(5,   "_soc_soh_raw", "%", scale=1, category="battery"),
    ModbusRegister(7,   "pv1_power", "W", scale=1, category="pv"),
    ModbusRegister(8,   "pv2_power", "W", scale=1, category="pv"),
    ModbusRegister(10,  "battery_charge_power", "W", scale=1, category="battery"),
    ModbusRegister(11,  "battery_discharge_power", "W", scale=1, category="battery"),
    ModbusRegister(12,  "grid_voltage_l1", "V", scale=0.1, category="grid"),
    ModbusRegister(13,  "grid_voltage_l2", "V", scale=0.1, category="grid"),
    ModbusRegister(15,  "grid_frequency", "Hz", scale=0.01, category="grid"),
    ModbusRegister(16,  "ac_power", "W", scale=1, category="load",
                   description="Inverter AC output power"),
    ModbusRegister(17,  "rectifier_power", "W", scale=1, category="grid",
                   description="AC->DC rectifier power (not grid power)"),
    ModbusRegister(18,  "grid_current_l1", "A", scale=0.01, category="grid"),
    ModbusRegister(23,  "eps_frequency", "Hz", scale=0.01, category="load"),
    ModbusRegister(24,  "eps_power", "W", scale=1, category="load",
                   description="Backup/EPS output power"),
    ModbusRegister(26,  "grid_export_power", "W", scale=1, category="grid",
                   description="Power selling to grid (positive=export)"),
    ModbusRegister(27,  "grid_import_power", "W", scale=1, category="grid",
                   description="Power bought from grid (positive=import)"),
    ModbusRegister(127, "eps_voltage_l1", "V", scale=0.1, category="load"),
    ModbusRegister(128, "eps_voltage_l2", "V", scale=0.1, category="load"),
    ModbusRegister(129, "eps_power_l1", "W", scale=1, category="load"),
    ModbusRegister(130, "eps_power_l2", "W", scale=1, category="load"),
    ModbusRegister(170, "load_power", "W", scale=1, category="load",
                   description="Output/load power (SNA off-grid)"),
    ModbusRegister(193, "grid_input_voltage_l1", "V", scale=0.1, category="grid"),
    ModbusRegister(194, "grid_input_voltage_l2", "V", scale=0.1, category="grid"),
]

_EG4_READ_BLOCKS = [
    (0x04, 0, 28),      # 0-27: status, PV, battery, grid, EPS
    (0x04, 127, 4),     # 127-130: EPS legs
    (0x04, 170, 1),     # 170: output power
    (0x04, 193, 2),     # 193-194: split-phase grid input
]

def _eg4_post_decode(metrics: Dict[str, float]) -> Dict[str, float]:
    """Split the packed SOC/SOH register and derive totals."""
    raw = int(metrics.pop("_soc_soh_raw", 0))
    metrics["battery_soc"] = float(raw & 0xFF)
    metrics["battery_soh"] = float((raw >> 8) & 0xFF)
    # Derived: net battery power (charge positive, discharge negative)
    metrics["battery_power"] = round(
        metrics.get("battery_charge_power", 0) - metrics.get("battery_discharge_power", 0), 1)
    metrics["pv_power"] = round(
        metrics.get("pv1_power", 0) + metrics.get("pv2_power", 0), 1)
    return metrics


# ---------------------------------------------------------------------------
# Sungold Power 10K (SPH10048P) - SRNE ASF split-phase hybrid
# RS485 on the RJ45 "WiFi dongle" port, 9600 8N1, Modbus RTU FC 0x03
# (holding registers). Register addresses from SRNE MODBUS v1.96.
# ---------------------------------------------------------------------------
_SRNE_REGISTERS = [
    # -- battery (0x0100 block) --
    ModbusRegister(0x0100, "battery_soc", "%", scale=1, category="battery",
                   min_value=0, max_value=100),
    ModbusRegister(0x0101, "battery_voltage", "V", scale=0.1, category="battery"),
    ModbusRegister(0x0102, "battery_current", "A", scale=0.1, signed=True,
                   category="battery", description="Positive = charging"),
    # -- PV (0x0107-0x0111) --
    ModbusRegister(0x0107, "pv1_voltage", "V", scale=0.1, category="pv"),
    ModbusRegister(0x0108, "pv1_current", "A", scale=0.1, category="pv"),
    ModbusRegister(0x0109, "pv1_power", "W", scale=1, category="pv"),
    ModbusRegister(0x010B, "charge_state", "", scale=1, category="battery",
                   description="0=off 1=quick 2=CV 4=float 6=li activate 8=full"),
    ModbusRegister(0x010E, "pv_ac_power", "W", scale=1, category="pv",
                   description="PV + AC charge power"),
    ModbusRegister(0x010F, "pv2_voltage", "V", scale=0.1, category="pv"),
    ModbusRegister(0x0110, "pv2_current", "A", scale=0.1, category="pv"),
    ModbusRegister(0x0111, "pv2_power", "W", scale=1, category="pv"),
    # -- faults (0x0204-0x0205), machine state (0x0210) --
    ModbusRegister(0x0204, "fault_code_1", "", scale=1, category="general"),
    ModbusRegister(0x0205, "fault_code_2", "", scale=1, category="general"),
    ModbusRegister(0x0210, "machine_state", "", scale=1, category="general",
                   description="0=init 1=standby 2=mains 3=inverter"),
    # -- grid / output / load (0x0213-0x0222) --
    ModbusRegister(0x0213, "grid_voltage_l1", "V", scale=0.1, category="grid"),
    ModbusRegister(0x0214, "grid_current_l1", "A", scale=0.1, category="grid"),
    ModbusRegister(0x0215, "grid_frequency", "Hz", scale=0.01, category="grid"),
    ModbusRegister(0x0216, "output_voltage_l1", "V", scale=0.1, category="load"),
    ModbusRegister(0x0217, "output_current_l1", "A", scale=0.1, category="load"),
    ModbusRegister(0x0218, "output_frequency", "Hz", scale=0.01, category="load"),
    ModbusRegister(0x0219, "load_current_l1", "A", scale=0.1, category="load"),
    ModbusRegister(0x021B, "load_power_l1", "W", scale=1, category="load"),
    ModbusRegister(0x021C, "load_apparent_l1", "VA", scale=1, category="load"),
    ModbusRegister(0x0220, "dc_temperature", "°C", scale=0.1, category="temperature"),
    ModbusRegister(0x0221, "ac_temperature", "°C", scale=0.1, category="temperature"),
    ModbusRegister(0x0222, "temperature", "°C", scale=0.1, category="temperature"),
    # -- L2 legs (0x022A-0x0239, split-phase) --
    ModbusRegister(0x022A, "grid_voltage_l2", "V", scale=0.1, category="grid"),
    ModbusRegister(0x022C, "output_voltage_l2", "V", scale=0.1, category="load"),
    ModbusRegister(0x022E, "output_current_l2", "A", scale=0.1, category="load"),
    ModbusRegister(0x0230, "load_current_l2", "A", scale=0.1, category="load"),
    ModbusRegister(0x0232, "load_power_l2", "W", scale=1, category="load"),
    ModbusRegister(0x0234, "load_apparent_l2", "VA", scale=1, category="load"),
    ModbusRegister(0x0238, "grid_current_l2", "A", scale=0.1, category="grid"),
    # -- daily energy counters (0xF02C-0xF030, kWh/Ah x0.1) --
    ModbusRegister(0xF02C, "today_export_kwh", "kWh", scale=0.1, category="energy"),
    ModbusRegister(0xF02D, "today_battery_charge_ah", "Ah", scale=1, category="energy"),
    ModbusRegister(0xF02E, "today_battery_discharge_ah", "Ah", scale=1, category="energy"),
    ModbusRegister(0xF02F, "today_production_kwh", "kWh", scale=0.1, category="energy"),
    ModbusRegister(0xF030, "today_load_kwh", "kWh", scale=0.1, category="energy"),
    ModbusRegister(0xF03D, "today_import_kwh", "kWh", scale=0.1, category="energy"),
    # -- totals (32-bit register pairs, rule 3) --
    ModbusRegister(0xF032, "total_export_kwh", "kWh", scale=0.1, size=2, category="energy"),
    ModbusRegister(0xF034, "total_battery_charge_ah", "Ah", scale=1, size=2, category="energy"),
    ModbusRegister(0xF036, "total_battery_discharge_ah", "Ah", scale=1, size=2, category="energy"),
    ModbusRegister(0xF038, "total_production_kwh", "kWh", scale=0.1, size=2, category="energy"),
    ModbusRegister(0xF03A, "total_load_kwh", "kWh", scale=0.1, size=2, category="energy"),
    ModbusRegister(0xF048, "total_import_kwh", "kWh", scale=0.1, size=2, category="energy"),
]

_SRNE_READ_BLOCKS = [
    (0x03, 0x0100, 0x12),   # 0x0100-0x0111: battery + PV runtime
    (0x03, 0x0204, 0x02),    # faults
    (0x03, 0x0210, 0x13),    # 0x0210-0x0222: state + grid/output/load L1
    (0x03, 0x022A, 0x10),    # 0x022A-0x0239: L2 legs
    (0x03, 0xF02C, 0x05),    # daily counters
    (0x03, 0xF032, 0x02),    # total export (32-bit)
    (0x03, 0xF034, 0x08),    # total batt charge/discharge/production/load (0xF034-0xF03B)
    (0x03, 0xF03D, 0x01),    # today import
    (0x03, 0xF048, 0x02),    # total import (32-bit)
]

def _srne_post_decode(metrics: Dict[str, float]) -> Dict[str, float]:
    """Derived values the inverter does not expose directly."""
    v = metrics.get("battery_voltage", 0)
    i = metrics.get("battery_current", 0)
    metrics["battery_power"] = round(v * i, 1)  # positive = charging
    metrics["pv_power"] = round(
        metrics.get("pv1_power", 0) + metrics.get("pv2_power", 0), 1)
    metrics["load_power"] = round(
        metrics.get("load_power_l1", 0) + metrics.get("load_power_l2", 0), 1)
    return metrics


INVERTER_PROFILES["eg4_6000xp"] = _mk(
    name="EG4 6000XP", manufacturer="EG4", baudrate=9600, slave_id=1,
    registers=_EG4_REGISTERS, read_blocks=_EG4_READ_BLOCKS,
    poll_interval=5.0, post_decode=_eg4_post_decode)

INVERTER_PROFILES["sungold_sph_10k"] = _mk(
    name="Sungold Power SPH10048P 10K", manufacturer="Sungold Power (SRNE)",
    baudrate=9600, slave_id=1,
    registers=_SRNE_REGISTERS, read_blocks=_SRNE_READ_BLOCKS,
    poll_interval=5.0, post_decode=_srne_post_decode)

# Upgrade the stock "jk_pb" entry from cells-only to the fuller JK-PB
# Modbus register set (0x1200 cells + 0x1290 pack telemetry, per the
# reverse-engineered map in battery_profiles.py) so discovery can route
# JK-PB batteries speaking standard Modbus RTU.
INVERTER_PROFILES["jk_pb"] = _mk(
    name="JK-PB (Modbus RTU)", manufacturer="JK", baudrate=9600, slave_id=1,
    registers=[
        ModbusRegister(0x1200 + i, f"cell_{i+1:02d}_v", "V", scale=0.001,
                       category="battery", description=f"Cell {i+1} voltage")
        for i in range(16)
    ] + [
        ModbusRegister(0x1290, "voltage", "V", scale=0.001, category="battery",
                       description="Pack voltage"),
        ModbusRegister(0x1294, "current", "A", scale=0.001, category="battery",
                       description="Pack current"),
        ModbusRegister(0x12A6, "soc", "%", scale=1, category="battery",
                       min_value=0, max_value=100),
        ModbusRegister(0x12A0, "temp1", "°C", scale=0.1, category="battery"),
        ModbusRegister(0x12A1, "temp2", "°C", scale=0.1, category="battery"),
    ],
    read_blocks=[
        (0x03, 0x1200, 0x10),
        (0x03, 0x1290, 0x18),      # covers 0x1290..0x12A7 incl. soc/temp
    ],
    poll_interval=5.0)


def get_registered_names() -> List[str]:
    return list(INVERTER_PROFILES.keys())
