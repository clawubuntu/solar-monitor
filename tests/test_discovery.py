#!/usr/bin/env python3
"""Discovery tests: EG4/SRNE/JK identification, unknown fingerprinting, routing."""
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import inverter_profiles  # noqa: F401  (registers profiles)
from modbus_handler import INVERTER_PROFILES, ModbusRTU, InverterSimulator, get_profile
from jk_bms_handler import parse_frame as jk_parse_frame, FRAME_RUNTIME_DATA
from discovery import (
    DiscoveryEngine, SimChannel, ROUTE_THRESHOLD, fingerprint_frames,
)


def _modbus_response(slave, fc, values):
    payload = struct.pack(">BBB", slave, fc, len(values) * 2)
    for v in values:
        payload += struct.pack(">H", v & 0xFFFF)
    return payload + ModbusRTU.calculate_crc(payload)


def _modbus_exception(slave, fc, code=2):
    payload = struct.pack(">BBB", slave, (fc | 0x80), code)
    return payload + ModbusRTU.calculate_crc(payload)


class Factory:
    """Builds channel factories backed by a responder function."""

    def __init__(self, responder, only_baud=None):
        self.responder = responder
        self.only_baud = only_baud
        self.seen_bauds = []

    def __call__(self, device, baud):
        f = self
        f.seen_bauds.append(baud)      # every probed baud, silent or not
        if f.only_baud is not None and baud != f.only_baud:
            responder = lambda req: b""          # noqa: E731
        else:
            responder = f.responder

        ch = SimChannel(responder)
        ch.baudrate = baud
        return ch


def make_jk_frame(frame_code=FRAME_RUNTIME_DATA, counter=0, payload=b""):
    """A valid 300-byte JK 55AA frame with correct sum8."""
    frame = bytearray(300)
    frame[0:4] = b"\x55\xaa\xeb\x90"
    frame[4] = frame_code
    frame[5] = counter
    if payload:
        frame[6:6 + len(payload)] = payload
    frame[299] = sum(frame[0:299]) & 0xFF
    return bytes(frame)


class TestDiscoveryEG4(unittest.TestCase):
    def test_eg4_identified_and_routed(self):
        sim = InverterSimulator(get_profile("eg4_6000xp"))
        # deterministic, semantically plausible values
        sim.registers.update({
            0: 9, 1: 4210, 2: 4190, 4: 5230, 5: (100 << 8) | 97,
            7: 3200, 8: 2900, 10: 1800, 11: 0, 12: 2410, 13: 2420,
            15: 6000, 26: 0, 27: 450, 170: 2100,
        })
        engine = DiscoveryEngine()
        result = engine.discover("/dev/ttyUSB0",
                                 channel_factory=Factory(sim.handle_request))
        self.assertEqual(result.identified, "eg4_6000xp")
        self.assertTrue(result.auto_route)
        self.assertGreaterEqual(result.confidence, ROUTE_THRESHOLD)
        self.assertEqual(result.baudrate, 9600)
        self.assertEqual(result.slave_id, 1)
        # EG4 should beat the generic BMS signature
        self.assertGreater(result.signature_scores.get("eg4_6000xp", 0),
                           result.signature_scores.get("bms_48v_generic", 0))


class TestDiscoverySungold(unittest.TestCase):
    def test_srne_identified_with_slave(self):
        values = {
            0x0100: [92, 534, 0xFF85] + [0x0103 + i - 0x0103 for i in range(0x0103, 0x0112)],
            0x0210: [3] + [0x0211 + i - 0x0211 for i in range(0x0211, 0x0216)] + [6000]
                    + [0x0216 + i - 0x0216 for i in range(0x0216, 0x0218)] + [6000]
                    + [0x0219 + i - 0x0219 for i in range(0x0219, 0x0223)],
            0x1200: [0] * 20,
        }

        def responder(req):
            slave, fc = req[0], req[1]
            if fc != 0x03 or slave != 2:
                return b""
            start = (req[2] << 8) | req[3]
            count = (req[4] << 8) | req[5]
            for base, vals in values.items():
                if base <= start < base + len(vals):
                    return _modbus_response(slave, fc, vals[start - base:start - base + count])
            return _modbus_exception(slave, fc)

        engine = DiscoveryEngine()
        result = engine.discover("/dev/ttyUSB1", channel_factory=Factory(responder))
        self.assertEqual(result.identified, "sungold_sph_10k")
        self.assertTrue(result.auto_route)
        self.assertEqual(result.slave_id, 2)
        # SRNE inverter must win over the ambiguous BMS family on a tie
        self.assertGreaterEqual(result.signature_scores.get("sungold_sph_10k", 0),
                                result.signature_scores.get("bms_48v_generic", 0))


class TestDiscoveryJK(unittest.TestCase):
    def test_jk_5aa5_identified_at_115200(self):
        def responder(req):
            if len(req) >= 300 and req[:4] == b"\x55\xaa\xeb\x90":
                return make_jk_frame()
            return b""

        engine = DiscoveryEngine()
        factory = Factory(responder, only_baud=115200)
        result = engine.discover("/dev/ttyUSB2", channel_factory=factory)
        self.assertEqual(result.identified, "jk_bms")
        self.assertTrue(result.auto_route)
        self.assertEqual(result.baudrate, 115200)
        self.assertIn(9600, factory.seen_bauds)      # it probed the common baud first
        self.assertIn(115200, factory.seen_bauds)

    def test_jk_pb_modbus_identified(self):
        def responder(req):
            slave, fc = req[0], req[1]
            if fc != 0x03 or slave != 1:
                return b""
            start = (req[2] << 8) | req[3]
            count = (req[4] << 8) | req[5]
            if start == 0x1200:
                return _modbus_response(slave, fc, [3312 + (i % 5) for i in range(count)])
            if start == 0x1290:
                vals = [0] * 24
                vals[0] = 53200       # 53.2 V pack
                vals[4] = 0xFF38      # -20.0 A
                vals[22] = 91         # soc @0x12A6
                vals[16] = 251        # temp1 @0x12A0
                return _modbus_response(slave, fc, vals[:count])
            return _modbus_exception(slave, fc)

        engine = DiscoveryEngine()
        result = engine.discover("/dev/ttyUSB3", channel_factory=Factory(responder))
        self.assertEqual(result.identified, "jk_pb")
        self.assertTrue(result.auto_route)
        self.assertGreaterEqual(result.confidence, ROUTE_THRESHOLD)


class TestDiscoveryUnknown(unittest.TestCase):
    def test_garbage_talker_fingerprinted_not_routed(self):
        def responder(req):
            return b"\xa5\x01\x11\x02" + b"\x00" * 16

        engine = DiscoveryEngine()
        result = engine.discover("/dev/ttyUSB4", channel_factory=Factory(responder))
        self.assertIsNone(result.identified)
        self.assertFalse(result.auto_route)
        self.assertTrue(result.raw_frames, "garbage responses must be captured")
        # fingerprinter should name the A501 delimiter
        self.assertTrue(any("A501" in e for e in result.evidence) or
                        any("A501" in e for e in fingerprint_frames(
                            [bytes.fromhex(h.split(":", 1)[-1]) for h in result.raw_frames])),
                        f"evidence should mention the A501 delimiter: {result.evidence}")

    def test_silent_port_is_unknown_with_no_frames(self):
        engine = DiscoveryEngine()
        result = engine.discover("/dev/ttyUSB5",
                                 channel_factory=Factory(lambda req: b""))
        self.assertIsNone(result.identified)
        self.assertEqual(result.confidence, 0.0)
        self.assertEqual(result.raw_frames, [])


class TestJkFrameHelper(unittest.TestCase):
    def test_make_jk_frame_parses(self):
        frame = make_jk_frame()
        parsed = jk_parse_frame(frame)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["frame_code"], FRAME_RUNTIME_DATA)


if __name__ == "__main__":
    unittest.main()
