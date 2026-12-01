#!/usr/bin/env python3
"""Phase 2 tests: EG4 6000XP + Sungold SRNE profiles, Modbus poller, MQTT bridge."""
import asyncio
import json
import os
import sys
import struct
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import inverter_profiles  # noqa: F401  (registers profiles)
from modbus_handler import INVERTER_PROFILES, ModbusRTU, InverterSimulator
from mqtt_bridge import MqttBridge, metric_meta, slugify
from serial_manager import SerialPortManager, SerialPort, ProtocolType


class TestProfilesRegistered(unittest.TestCase):
    def test_eg4_profile_exists(self):
        p = INVERTER_PROFILES["eg4_6000xp"]
        self.assertEqual(p.manufacturer, "EG4")
        self.assertEqual(p.baudrate, 9600)
        names = {r.name for r in p.registers}
        self.assertIn("battery_voltage", names)
        self.assertIn("grid_import_power", names)
        self.assertIn("load_power", names)

    def test_sungold_profile_exists(self):
        p = INVERTER_PROFILES["sungold_sph_10k"]
        names = {r.name for r in p.registers}
        self.assertIn("battery_soc", names)
        self.assertIn("pv1_power", names)
        self.assertIn("today_production_kwh", names)
        # 32-bit totals must be size=2
        reg = p.get_register_map()[0xF038]
        self.assertEqual(reg.size, 2)

    def test_read_blocks_cover_registers(self):
        for key in ("eg4_6000xp", "sungold_sph_10k"):
            p = INVERTER_PROFILES[key]
            addrs = {r.address for r in p.registers}
            covered = set()
            for fc, start, count in p.read_blocks:
                covered.update(range(start, start + count))
            missing = addrs - covered
            # 32-bit pairs consume two raw addresses; only the base must be in a block
            missing = {a for a in missing
                       if a - 1 not in addrs}
            self.assertEqual(missing, set(), f"{key}: registers not covered by read blocks: {missing}")


class TestEg4Decode(unittest.TestCase):
    """Decode a crafted EG4 input-register frame through the full stack."""

    def _build_response(self, values_by_addr, fc=0x04):
        """Build read blocks response frames from a dict of register values."""
        profile = INVERTER_PROFILES["eg4_6000xp"]
        reg_map = profile.get_register_map()
        metrics = {}
        for fc_code, start, count in profile.read_blocks:
            regs = [values_by_addr.get(start + i, 0) for i in range(count)]
            payload = struct.pack(">BBB", 1, fc_code, count * 2)
            for v in regs:
                payload += struct.pack(">H", v & 0xFFFF)
            frame = payload + ModbusRTU.calculate_crc(payload)
            parsed = ModbusRTU.parse_response(frame)
            self.assertIsNotNone(parsed)
            self.assertFalse(parsed.get("error"))
            metrics.update(ModbusRTU.decode_registers(parsed["registers"], reg_map, start))
        return metrics

    def test_eg4_decode_and_derive(self):
        profile = INVERTER_PROFILES["eg4_6000xp"]
        metrics = self._build_response({
            0: 9,           # device status
            1: 4210,        # pv1 421.0 V
            2: 4190,
            4: 5230,        # battery 523.0 V? (scaled 0.1)
            5: (100 << 8) | 97,  # SOH 100, SOC 97
            7: 3200,        # pv1 power
            8: 2900,        # pv2 power
            10: 1800,       # charge power
            11: 0,          # discharge
            15: 6000,       # 60.00 Hz
            26: 0, 27: 450, # import 450 W
            170: 2100,      # load
        })
        metrics = profile.post_decode(metrics)
        self.assertAlmostEqual(metrics["pv1_voltage"], 421.0)
        self.assertAlmostEqual(metrics["battery_soc"], 97.0)
        self.assertAlmostEqual(metrics["battery_soh"], 100.0)
        self.assertAlmostEqual(metrics["battery_power"], 1800.0)
        self.assertAlmostEqual(metrics["pv_power"], 6100.0)
        self.assertAlmostEqual(metrics["load_power"], 2100.0)
        self.assertAlmostEqual(metrics["grid_import_power"], 450.0)
        self.assertNotIn("_soc_soh_raw", metrics)


class TestSrneDecode(unittest.TestCase):
    def test_srne_signed_current_and_derive(self):
        profile = INVERTER_PROFILES["sungold_sph_10k"]
        reg_map = profile.get_register_map()
        # Block 0x0100: SOC=92, V=53.4 (534), I=-12.3A (raw -123 -> 0xFF85)
        values = {0x0100: 92, 0x0101: 534, 0x0102: 0xFF85,
                  0x0109: 1500, 0x0111: 900,
                  0x021B: 1100, 0x0232: 700,
                  0xF02F: 4567}
        metrics = {}
        for fc, start, count in profile.read_blocks:
            regs = [values.get(start + i, 0) for i in range(count)]
            payload = struct.pack(">BBB", 1, fc, count * 2)
            for v in regs:
                payload += struct.pack(">H", v & 0xFFFF)
            frame = payload + ModbusRTU.calculate_crc(payload)
            parsed = ModbusRTU.parse_response(frame)
            metrics.update(ModbusRTU.decode_registers(parsed["registers"], reg_map, start))
        metrics = profile.post_decode(metrics)
        self.assertAlmostEqual(metrics["battery_soc"], 92.0)
        self.assertAlmostEqual(metrics["battery_voltage"], 53.4)
        self.assertAlmostEqual(metrics["battery_current"], -12.3)
        self.assertAlmostEqual(metrics["battery_power"], -656.8, places=1)  # discharging
        self.assertAlmostEqual(metrics["pv_power"], 2400.0)
        self.assertAlmostEqual(metrics["load_power"], 1800.0)
        self.assertAlmostEqual(metrics["today_production_kwh"], 456.7)

    def test_srne_32bit_total(self):
        profile = INVERTER_PROFILES["sungold_sph_10k"]
        reg_map = profile.get_register_map()
        # total_production 0xF038/39 = 0x0001 0x86A0 = 100000 -> 10000.0 kWh
        regs = {0xF038: 0x0001, 0xF039: 0x86A0}
        metrics = {}
        for fc, start, count in profile.read_blocks:
            vals = [regs.get(start + i, 0) for i in range(count)]
            payload = struct.pack(">BBB", 1, fc, count * 2)
            for v in vals:
                payload += struct.pack(">H", v & 0xFFFF)
            frame = payload + ModbusRTU.calculate_crc(payload)
            parsed = ModbusRTU.parse_response(frame)
            metrics.update(ModbusRTU.decode_registers(parsed["registers"], reg_map, start))
        self.assertAlmostEqual(metrics["total_production_kwh"], 10000.0)


class TestModbusPollerSim(unittest.TestCase):
    """End-to-end poller test against the built-in simulator."""

    def test_sim_poll_produces_valid_readings(self):
        async def run():
            mgr = SerialPortManager(data_dir=tempfile.mkdtemp())
            mgr._running = True
            port = SerialPort(device="sim://eg4", name="eg4-test",
                               protocol=ProtocolType.MODBUS_RTU,
                               inverter_type="eg4_6000xp")
            mgr.add_port(port)
            received = []

            async def cb(reading):
                received.append(reading)
                mgr._running = False

            task = asyncio.create_task(mgr.read_port("sim://eg4", cb))
            try:
                await asyncio.wait_for(task, timeout=10)
            except asyncio.TimeoutError:
                task.cancel()
            self.assertTrue(received, "poller produced no readings")
            r = received[0]
            self.assertTrue(r.valid, f"invalid reading: {r.error}")
            self.assertIn("battery_soc", r.metrics)
            self.assertIn("pv_power", r.metrics)

        asyncio.run(run())

    def test_sim_sungold_readings(self):
        async def run():
            mgr = SerialPortManager(data_dir=tempfile.mkdtemp())
            mgr._running = True
            port = SerialPort(device="sim://sg", name="sungold-test",
                               protocol=ProtocolType.MODBUS_RTU,
                               inverter_type="sungold_sph_10k")
            mgr.add_port(port)
            received = []

            async def cb(reading):
                received.append(reading)
                mgr._running = False

            task = asyncio.create_task(mgr.read_port("sim://sg", cb))
            try:
                await asyncio.wait_for(task, timeout=10)
            except asyncio.TimeoutError:
                task.cancel()
            self.assertTrue(received)
            r = received[0]
            self.assertTrue(r.valid, f"invalid: {r.error}")
            self.assertIn("battery_power", r.metrics)
            self.assertIn("today_production_kwh", r.metrics)

        asyncio.run(run())


class TestMqttBridge(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(slugify("EG4 6000XP"), "eg4_6000xp")
        self.assertEqual(slugify("JK Battery #1"), "jk_battery_1")

    def test_metric_meta(self):
        unit, dc, sc = metric_meta("today_production_kwh")
        self.assertEqual((unit, dc, sc), ("kWh", "energy", "total_increasing"))
        unit, dc, sc = metric_meta("battery_soc")
        self.assertEqual((unit, dc, sc), ("%", "battery", "measurement"))
        unit, dc, sc = metric_meta("cell_03_v")
        self.assertEqual((unit, dc, sc), ("V", "voltage", "measurement"))
        unit, dc, sc = metric_meta("load_power")
        self.assertEqual((unit, dc, sc), ("W", "power", "measurement"))

    def test_bridge_disabled_without_host(self):
        os.environ.pop("MQTT_HOST", None)
        bridge = MqttBridge()
        self.assertFalse(bridge.enabled)
        # Must be a safe no-op
        bridge.start()
        bridge.publish_reading("eg4", "eg4_6000xp", "id1", {"pv_power": 123.0})
        bridge.publish_offline("eg4")
        bridge.stop()

    def test_discovery_payload_shape(self):
        os.environ.pop("MQTT_HOST", None)
        bridge = MqttBridge()
        # Force-enable with a fake client to capture publishes
        published = []

        class FakeClient:
            def publish(self, topic, payload=None, qos=0, retain=False):
                published.append((topic, payload, retain))

            def username_pw_set(self, *a):
                pass

            def will_set(self, *a, **k):
                pass

            def connect_async(self, *a):
                pass

            def loop_forever(self):
                pass

            def disconnect(self):
                pass

        bridge.enabled = True
        bridge._client = FakeClient()
        bridge.publish_reading("EG4 Main", "eg4_6000xp", "id1",
                               {"pv_power": 1234.5, "today_production_kwh": 45.2})
        # Discovery + state for both metrics
        topics = [t for t, _, _ in published]
        self.assertIn("homeassistant/sensor/eg4_main_pv_power/config", topics)
        self.assertIn("homeassistant/sensor/eg4_main_today_production_kwh/config", topics)
        self.assertIn("solar/eg4_main/pv_power", topics)
        cfg = json.loads(published[0][1])
        self.assertEqual(cfg["device"]["identifiers"], ["solar_monitor_eg4_main"])
        self.assertIn("availability_topic", cfg)
        # discovery announced only once
        bridge.publish_reading("EG4 Main", "eg4_6000xp", "id1", {"pv_power": 1300.0})
        n_cfg = [t for t, _, _ in published if t.endswith("/config")]
        self.assertEqual(len(n_cfg), 2)


if __name__ == "__main__":
    unittest.main()
