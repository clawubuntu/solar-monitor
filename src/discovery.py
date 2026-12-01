#!/usr/bin/env python3
"""
Serial Device Discovery — probe, fingerprint, and auto-route.

For any serial port (or sim:// channel), discovery:
  1. Passive-listens for chattering devices at each candidate baud rate.
  2. Actively sweeps Modbus RTU slave IDs 1-16 (FC 0x03 + 0x04) to find
     responders.
  3. Deep-probes responders at protocol-signature register windows
     (EG4 SNA input regs @0, SRNE ASF @0x0100/0x0210, JK-PB cells
     @0x1200, generic 48V BMS @0x0100-0x010F).
  4. Triggers the JK 5AA5 protocol (Modbus write 01 06 0020 0005) and
     looks for the 300-byte 55AA EB90 frame.
  5. Scores each known profile's signature against the captured
     responses (semantic plausibility: SOC 0-100, 48V battery ranges,
     45-65 Hz, 3.0-3.7V LiFePO4 cells, ...). Best score >= ROUTE_THRESHOLD
     identifies the device.
  6. Unknown-but-talking devices are fingerprinted (frame delimiters,
     stable lengths, checksum analysis) and their raw frames are kept
     so a profile can be written later - they are never guessed into a
     wrong route.

Auto-routing then registers the port with the detected inverter_type,
baudrate and slave ID so the poller (and through it MQTT/HA) starts
immediately.
"""
import logging
import struct
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from modbus_handler import INVERTER_PROFILES, ModbusRTU, get_profile
from jk_bms_handler import (
    build_query as jk_build_query,
    parse_frame as jk_parse_frame,
    FRAME_RUNTIME_DATA,
)

logger = logging.getLogger(__name__)

DEFAULT_BAUDS = [9600, 115200, 19200, 57600, 4800, 38400, 2400]
PROBE_SLAVES = list(range(1, 17))
ROUTE_THRESHOLD = 0.60          # score needed to auto-route
SUSPECT_THRESHOLD = 0.35        # below this: "unknown", not "possible"

# Deep-probe windows used for fingerprinting: (fc, start, count)
PROBE_WINDOWS = [
    (0x04, 0x0000, 28),     # EG4/SNA input registers
    (0x03, 0x0100, 18),     # SRNE inverter + generic BMS cluster
    (0x03, 0x0210, 19),     # SRNE machine state / grid / output
    (0x03, 0x1200, 20),     # JK-PB cell voltages
    (0x03, 0x1290, 24),     # JK-PB voltage/current/soc/temps
]


# ---------------------------------------------------------------------------
# Channels: transport abstraction (real serial port or test responder)
# ---------------------------------------------------------------------------

class PySerialChannel:
    """A real serial port at one baud rate."""

    def __init__(self, device: str, baudrate: int,
                 parity: str = "N", stopbits: int = 1, timeout: float = 0.25):
        import serial as pyserial
        self.device = device
        self.baudrate = baudrate
        self._serial_mod = pyserial
        self._args = (device, baudrate, parity, stopbits, timeout)
        self._conn = None

    def open(self) -> bool:
        try:
            device, baud, parity, stopbits, timeout = self._args
            self._conn = self._serial_mod.Serial(
                port=device, baudrate=baud, parity=parity,
                stopbits=stopbits, timeout=timeout)
            return True
        except Exception as e:
            logger.debug(f"open {self.device}@{self.baudrate} failed: {e}")
            return False

    def write(self, data: bytes):
        if self._conn:
            self._conn.write(data)

    def read(self, max_bytes: int = 512, timeout: float = 0.3) -> bytes:
        if not self._conn:
            return b""
        buf = b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            waiting = self._conn.in_waiting
            if waiting:
                buf += self._conn.read(min(waiting, max_bytes - len(buf)))
                if len(buf) >= max_bytes:
                    break
            time.sleep(0.005)
        return buf

    def drain(self):
        if self._conn and self._conn.in_waiting:
            self._conn.read(self._conn.in_waiting)

    def close(self):
        if self._conn:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


class SimChannel:
    """Test channel backed by a responder(request_bytes) -> response_bytes."""

    def __init__(self, responder: Callable[[bytes], bytes],
                 latency: float = 0.0):
        self.responder = responder
        self.latency = latency
        self.sent: List[bytes] = []
        self.baudrate = 0

    def open(self) -> bool:
        return True

    def write(self, data: bytes):
        self.sent.append(data)

    def read(self, max_bytes: int = 512, timeout: float = 0.3) -> bytes:
        if self.latency:
            time.sleep(self.latency)
        return self.responder(self.sent[-1]) if self.sent else b""

    def drain(self):
        pass

    def close(self):
        pass


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass
class DiscoveryResult:
    device: str
    identified: Optional[str] = None      # inverter_type key, or None
    label: str = "unknown"                # human-readable guess
    confidence: float = 0.0
    baudrate: int = 0
    slave_id: int = 0
    parity: str = "N"
    stopbits: int = 1
    auto_route: bool = False
    signature_scores: Dict[str, float] = field(default_factory=dict)
    evidence: List[str] = field(default_factory=list)
    raw_frames: List[str] = field(default_factory=list)   # hex, for unknowns
    passive_bytes: int = 0

    def to_dict(self) -> Dict:
        return {
            "device": self.device,
            "identified": self.identified,
            "label": self.label,
            "confidence": round(self.confidence, 3),
            "baudrate": self.baudrate,
            "slave_id": self.slave_id,
            "parity": self.parity,
            "stopbits": self.stopbits,
            "auto_route": self.auto_route,
            "signature_scores": self.signature_scores,
            "evidence": self.evidence,
            "raw_frames": self.raw_frames,
            "passive_bytes": self.passive_bytes,
        }


# ---------------------------------------------------------------------------
# Profile signatures — score captured register blocks, 0.0 .. 1.0
# ---------------------------------------------------------------------------

def _ratio_ok(value, lo, hi) -> float:
    """1.0 if value within [lo, hi], else 0."""
    return 1.0 if value is not None and lo <= value <= hi else 0.0


def sig_eg4(regs: Dict[Tuple[int, int], List[int]]) -> Tuple[float, List[str]]:
    """EG4 6000XP (SNA): input registers via FC 0x04 @0."""
    key = (0x04, 0x0000)
    if key not in regs:
        return 0.0, []
    r = regs[key]
    notes = []
    checks = [
        ("pv1_voltage", _ratio_ok(r[1] * 0.1, 0, 600)),
        ("battery_voltage", _ratio_ok(r[4] * 0.1, 40, 62)),
        ("soc_low_byte", _ratio_ok(r[5] & 0xFF, 0, 100)),
        ("grid_frequency", _ratio_ok(r[15] * 0.01, 45, 65)),
        ("grid_voltage_l1", _ratio_ok(r[12] * 0.1, 0, 300)),
        ("status_code", _ratio_ok(r[0], 0, 0x7FFF)),
    ]
    # SRNE-style inverters never answer FC04 @0 (they are FC03 devices),
    # so a valid FC04 @0 response is already strong EG4/SNA evidence.
    score = (sum(c for _, c in checks) + 2.0) / (len(checks) + 2.0)
    for name, ok in checks:
        notes.append(f"eg4.{name}={'ok' if ok else 'bad'}")
    return score, notes


def sig_sungold(regs: Dict[Tuple[int, int], List[int]]) -> Tuple[float, List[str]]:
    """Sungold/SRNE ASF: FC 0x03 @0x0100 (battery) AND @0x0210 (inverter).
    The 0x0210 block is what separates an inverter from a lookalike BMS."""
    b = regs.get((0x03, 0x0100))
    inv = regs.get((0x03, 0x0210))
    if not b:
        return 0.0, []
    notes = []
    checks = [
        ("battery_soc", _ratio_ok(b[0], 0, 100)),
        ("battery_voltage", _ratio_ok(b[1] * 0.1, 40, 62)),
    ]
    if inv:
        checks += [
            ("machine_state", _ratio_ok(inv[0], 0, 10)),
            ("grid_frequency", _ratio_ok(inv[5] * 0.01, 45, 65)),
            ("output_frequency", _ratio_ok(inv[8] * 0.01, 45, 65)),
        ]
    else:
        checks.append(("inverter_block", 0.0))   # BMS-like: not an SRNE inverter
    score = sum(c for _, c in checks) / len(checks)
    for name, ok in checks:
        notes.append(f"srne.{name}={'ok' if ok else 'bad'}")
    return score, notes


def sig_jk_pb(regs: Dict[Tuple[int, int], List[int]]) -> Tuple[float, List[str]]:
    """JK-PB over standard Modbus: cell voltages @0x1200 (LiFePO4 2.5-3.7V),
    pack voltage @0x1290 in the 48V range."""
    cells = regs.get((0x03, 0x1200))
    pack = regs.get((0x03, 0x1290))
    if not cells:
        return 0.0, []
    notes = []
    valid_cells = sum(1 for i in range(min(16, len(cells)))
                      if 2500 <= cells[i] <= 3700)   # mV scale=0.001 -> raw mV
    checks = [("cell_voltages", min(valid_cells / 8.0, 1.0))]
    if pack:
        checks.append(("pack_voltage", _ratio_ok(pack[0] * 0.001, 40, 62)))
    score = sum(c for _, c in checks) / len(checks)
    notes.append(f"jk_pb.cells_valid={valid_cells}/16")
    return score, notes


def sig_bms_generic(regs: Dict[Tuple[int, int], List[int]]) -> Tuple[float, List[str]]:
    """Generic 48V BMS cluster @0x0100-0x010F (PACE/Pylontech/Growatt/EG4
    BMS/Ruixu/Seplos...): plausible but ambiguous - flagged, not routed."""
    b = regs.get((0x03, 0x0100))
    if not b:
        return 0.0, []
    notes = []
    checks = [
        ("voltage", _ratio_ok(b[0] * 0.1, 40, 62)),
        ("soc", _ratio_ok(b[2], 0, 100)),
    ]
    score = sum(c for _, c in checks) / len(checks)
    for name, ok in checks:
        notes.append(f"bms48v.{name}={'ok' if ok else 'bad'}")
    return score, notes


SIGNATURES = {
    "eg4_6000xp": sig_eg4,
    "sungold_sph_10k": sig_sungold,
    "jk_pb": sig_jk_pb,
    "bms_48v_generic": sig_bms_generic,
}

# Generic 48V BMS is deliberately not auto-routed (ambiguous family)
NON_ROUTABLE = {"bms_48v_generic"}


# ---------------------------------------------------------------------------
# Unknown-device fingerprinting
# ---------------------------------------------------------------------------

KNOWN_DELIMITERS = {
    b"\x55\xaa": "55AA (JK/BMS-style)",
    b"\x5a\xa5": "5AA5 (JK custom)",
    b"\xa5\x01": "A501 (PZEM/energy meter)",
    b"\xaa\x55": "AA55",
}

def fingerprint_frames(frames: List[bytes]) -> List[str]:
    """Describe unknown captured frames: delimiters, lengths, checksum hints."""
    evidence = []
    for raw in frames:
        if not raw:
            continue
        note = f"{len(raw)}B frame: {raw[:24].hex()}{'...' if len(raw) > 24 else ''}"
        for delim, label in KNOWN_DELIMITERS.items():
            if raw.startswith(delim):
                note += f" [delimiter {label}]"
                break
        if len(raw) == 300 and raw[:4] == b"\x55\xaa\xeb\x90":
            if (sum(raw[:299]) & 0xFF) == raw[299]:
                note += " [JK 300B frame, valid sum8]"
        evidence.append(note)
    return evidence


# ---------------------------------------------------------------------------
# Discovery engine
# ---------------------------------------------------------------------------

class DiscoveryEngine:
    """Probes one channel at a time; safe to run on demand."""

    def __init__(self, bauds: List[int] = None, probe_slaves=None,
                 response_timeout: float = 0.3, passive_time: float = 0.4):
        self.bauds = bauds or list(DEFAULT_BAUDS)
        self.probe_slaves = probe_slaves if probe_slaves is not None else list(PROBE_SLAVES)
        self.response_timeout = response_timeout
        self.passive_time = passive_time

    # -- transport helpers --------------------------------------------------

    def _transact(self, channel, request: bytes, expect: int) -> Optional[bytes]:
        channel.drain()
        channel.write(request)
        buf = channel.read(max_bytes=expect + 32, timeout=self.response_timeout)
        if not buf:
            return None
        if len(buf) >= 5 and (buf[1] & 0x80):
            return buf[:5]     # Modbus exception (still a live device)
        if len(buf) >= expect:
            return buf[:expect]
        return buf

    def _read_window(self, channel, slave: int, fc: int, start: int,
                     count: int) -> Optional[List[int]]:
        """Read one window. Returns None = no response, [] = device answered
        with a Modbus exception (alive, wrong address for it), else registers."""
        if fc == 0x03:
            req = ModbusRTU.build_read_holding_registers(slave, start, count)
        else:
            req = ModbusRTU.build_read_input_registers(slave, start, count)
        expect = 5 + count * 2
        resp = self._transact(channel, req, expect)
        if not resp:
            return None
        parsed = ModbusRTU.parse_response(resp)
        if not parsed:
            return None
        if parsed.get("error"):
            return []          # alive but register not supported
        registers: List[int] = parsed.get("registers", [])
        return registers if registers else None

    # -- probe phases --------------------------------------------------------

    def _probe_baud(self, channel) -> Optional[DiscoveryResult]:
        """One baud rate: JK trigger, slave sweep, deep probe, signatures."""
        result = DiscoveryResult(device="probe", baudrate=channel.baudrate)

        # 1) passive listen (catches broadcast/chatter)
        passive = channel.read(max_bytes=2048, timeout=self.passive_time)
        result.passive_bytes = len(passive)
        if passive:
            result.raw_frames.append(passive[:300].hex())

        # 2) JK 5AA5 trigger (custom protocol, 300-byte frames)
        try:
            trigger = jk_build_query(FRAME_RUNTIME_DATA, 0)
            channel.drain()
            channel.write(trigger)
            jk_resp = channel.read(max_bytes=320, timeout=self.response_timeout + 0.3)
            if len(jk_resp) >= 300 and jk_resp[:4] == b"\x55\xaa\xeb\x90":
                parsed = jk_parse_frame(jk_resp[:300])
                if parsed:
                    result.identified = "jk_bms"
                    result.label = "JK BMS (5AA5 custom protocol)"
                    result.confidence = 1.0
                    result.slave_id = 0
                    result.evidence.append("300-byte 55AA EB90 frame with valid checksum")
                    return result
        except Exception as e:
            logger.debug(f"JK probe failed: {e}")

        # 3) Modbus slave sweep: FC03 + FC04, 1 register @0, per slave.
        # A Modbus exception also counts - the device is alive even when
        # register 0 is not supported. Garbage (non-Modbus) responses are
        # kept as evidence for the unknown-device fingerprinter.
        responders: List[Tuple[int, int]] = []       # (slave, fc)
        for slave in self.probe_slaves:
            for fc in (0x03, 0x04):
                if fc == 0x03:
                    req = ModbusRTU.build_read_holding_registers(slave, 0, 1)
                else:
                    req = ModbusRTU.build_read_input_registers(slave, 0, 1)
                resp = self._transact(channel, req, 7)
                if not resp:
                    continue
                parsed = ModbusRTU.parse_response(resp)
                if parsed is not None:
                    responders.append((slave, fc))
                elif len(resp) >= 2:
                    result.raw_frames.append(f"garbage@slave{slave}:{resp.hex()}")
            if len(responders) >= 4:
                break       # found plenty; deep-probe the first ones
        if not responders:
            # keep any garbage/passive evidence for the fingerprinter
            return result if (result.raw_frames or result.passive_bytes) else None

        # 4) deep probe each responder across signature windows
        best: Optional[DiscoveryResult] = None
        for slave, fc in responders[:4]:
            regs: Dict[Tuple[int, int], List[int]] = {}
            for wfc, start, count in PROBE_WINDOWS:
                values = self._read_window(channel, slave, wfc, start, count)
                if values:                      # skip no-response AND exceptions
                    regs[(wfc, start)] = list(values)
            if not regs:
                continue
            scores: Dict[str, float] = {}
            notes: List[str] = []
            for name, sig in SIGNATURES.items():
                try:
                    s, n = sig(regs)
                except Exception:
                    s, n = 0.0, []
                if s > 0:
                    scores[name] = round(s, 3)
                    notes.extend(n[:8])
            for (wfc, start), values in regs.items():
                notes.append(f"fc{wfc:02X}@0x{start:04X}:{len(values)}regs")
            if not scores:
                scores = {"unknown_protocol": round(0.3, 3)}
            # ties prefer routable profiles over the ambiguous BMS family
            top_name, top_score = max(
                scores.items(),
                key=lambda kv: (kv[1], kv[0] not in NON_ROUTABLE))
            cand = DiscoveryResult(
                device="probe", baudrate=channel.baudrate, slave_id=slave,
                signature_scores=scores, evidence=notes,
                identified=top_name if top_score >= ROUTE_THRESHOLD else None,
                label=top_name if top_score >= SUSPECT_THRESHOLD else "unknown",
                confidence=top_score,
                raw_frames=[],
            )
            # unknown-but-talking: keep raw frames for later profiling
            if cand.identified is None and regs:
                cand.raw_frames = [
                    f"fc{fc:02X}@0x{start:04X}:" +
                    b"".join(struct.pack(">H", v) for v in values[:28]).hex()
                    for (fc, start), values in regs.items()
                ]
            if best is None or cand.confidence > best.confidence:
                best = cand
        if best:
            best.passive_bytes = result.passive_bytes
            if result.raw_frames:
                best.raw_frames.extend(result.raw_frames)
        return best

    # -- public API -----------------------------------------------------------

    def discover(self, device: str,
                  channel_factory: Optional[Callable] = None) -> DiscoveryResult:
        """Probe a device across baud rates; returns the best identification."""
        final = DiscoveryResult(device=device)
        for baud in self.bauds:
            try:
                if channel_factory:
                    channel = channel_factory(device, baud)
                else:
                    channel = PySerialChannel(device, baud)
                if not channel.open():
                    continue
                res = self._probe_baud(channel)
                channel.close()
            except Exception as e:
                logger.debug(f"probe {device}@{baud}: {e}")
                continue
            if res is None:
                continue
            res.device = device
            if res.identified:
                if res.identified in NON_ROUTABLE:
                    res.identified = None
                    res.auto_route = False
                    res.label = f"possible {res.label} (ambiguous BMS family, not routed)"
                else:
                    res.auto_route = True
                final = res
                break
            if res.confidence > final.confidence or res.raw_frames:
                # keep the most talkative unknown result for fingerprinting
                if res.confidence >= final.confidence:
                    final = res
        final.device = device
        if not final.identified and final.raw_frames:
            try:
                frames = [bytes.fromhex(h.split(":", 1)[-1]) if ":" in h else bytes.fromhex(h)
                          for h in final.raw_frames]
                final.evidence.extend(fingerprint_frames(frames))
            except Exception:
                pass
        return final


# ---------------------------------------------------------------------------
# Auto-discovery over the platform's serial ports
# ---------------------------------------------------------------------------

def looks_like_serial_port(port_info: Dict) -> bool:
    """Filter list_available_ports() entries worth probing."""
    if port_info.get("is_rs485"):
        return True
    desc = str(port_info.get("description", "")).upper()
    return any(x in desc for x in ("TTYUSB", "CH340", "FTDI", "PL2303", "CP210", "UART"))


def find_unprobed_ports(manager) -> List[Dict]:
    """Available serial ports that have no registered config."""
    out = []
    for info in manager.list_available_ports():
        if info.get("device", "").startswith("sim://"):
            continue
        if info.get("device") in manager.ports:
            continue
        if looks_like_serial_port(info):
            out.append(info)
    return out
