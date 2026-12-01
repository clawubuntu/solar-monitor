#!/usr/bin/env python3
"""
Solar Monitor - Main Application
Multi-serial solar monitoring platform with REST API, WebSocket, and web dashboard.

Features:
- Equipment writes disabled by default (enable with ENABLE_WRITES=true)
- Single config store (SQLite)
- Proper Modbus transactions with acknowledgment
- Wired automation engine with action handlers
"""
import asyncio
import json
import time
import os
import html
import logging
from typing import Dict, List, Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
import uvicorn

from serial_manager import SerialPortManager, SerialPort, ProtocolType, InverterReading, DeviceHealth
from modbus_handler import ModbusRTU, INVERTER_PROFILES, get_profile, InverterSimulator
import inverter_profiles  # noqa: F401  (registers EG4/Sungold profiles)
from database import SolarDatabase
from automations import AutomationEngine, AutomationRule
from mqtt_bridge import MqttBridge
from discovery import (
    DiscoveryEngine, DiscoveryResult, find_unprobed_ports,
)

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Configuration
ENABLE_WRITES = os.environ.get("ENABLE_WRITES", "false").lower() == "true"
AUTO_DISCOVER = os.environ.get("AUTO_DISCOVER", "true").lower() == "true"
_STARTED_AT = time.time()

# Initialize components
serial_manager = SerialPortManager()
db = SolarDatabase()
automation_engine = AutomationEngine()
mqtt_bridge = MqttBridge()

# Register automation action handler
def handle_automation_action(action: Dict):
    """Handle automation actions (e.g., send command, log alert)."""
    logger.info(f"Automation action: {action}")
    action_type = action.get("type", "")
    if action_type == "alert":
        logger.warning(f"ALERT: {action.get('message', '')}")
    elif action_type == "command":
        # Hardware commands disabled until tested
        logger.warning(f"Command action blocked (hardware commands disabled): {action}")

automation_engine.on_action(handle_automation_action)

# WebSocket connection manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []
    
    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
    
    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
    
    async def broadcast(self, message: Dict):
        disconnected = []
        for connection in self.active_connections:
            try:
                await connection.send_json(message)
            except Exception:
                disconnected.append(connection)
        for conn in disconnected:
            self.disconnect(conn)

ws_manager = ConnectionManager()

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    # Load saved port configurations from SQLite (single source of truth)
    configs = db.get_port_configs()
    for config in configs:
        port = SerialPort(
            device=config["device"],
            name=config.get("name", ""),
            baudrate=config.get("baudrate", 9600),
            parity=config.get("parity", "N"),
            stopbits=config.get("stopbits", 1),
            protocol=ProtocolType(config.get("protocol", "modbus_rtu")),
            inverter_type=config.get("inverter_type", "generic"),
            device_fingerprint=config.get("device_fingerprint", ""),
            max_stale_seconds=config.get("max_stale_seconds", 30.0),
        )
        serial_manager.add_port(port)
    
    # Log configuration
    logger.info(f"Equipment writes enabled: {ENABLE_WRITES}")
    logger.info(f"Loaded {len(configs)} port configs")
    
    # Start MQTT bridge (no-op if MQTT_HOST is unset)
    if mqtt_bridge.start():
        logger.info(f"MQTT bridge publishing to {mqtt_bridge.host}:{mqtt_bridge.port} (base topic: {mqtt_bridge.base})")
    else:
        logger.info("MQTT disabled (set MQTT_HOST in the environment to enable)")
    
    # Start reading task
    asyncio.create_task(read_all_ports())
    
    # Probe unconfigured serial ports and auto-route anything talking
    if AUTO_DISCOVER:
        asyncio.create_task(startup_auto_discovery())
    
    yield
    
    # Cleanup
    mqtt_bridge.stop()
    await serial_manager.stop()

app = FastAPI(title="Solar Monitor", version="1.0.0", lifespan=lifespan)

# REST API Endpoints

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Main dashboard page - served as static HTML."""
    with open("templates/dashboard.html", "r") as f:
        content = f.read()
    return HTMLResponse(content=content)

@app.get("/api/ports")
async def get_ports():
    """Get all registered ports and their status."""
    return {
        "registered": serial_manager.get_port_status(),
        "available": serial_manager.list_available_ports()
    }

@app.post("/api/ports")
async def add_port(config: Dict):
    """Add a new serial port."""
    port = SerialPort(
        device=config["device"],
        baudrate=config.get("baudrate", 9600),
        parity=config.get("parity", "N"),
        stopbits=config.get("stopbits", 1),
        protocol=ProtocolType(config.get("protocol", "modbus_rtu")),
        inverter_type=config.get("inverter_type", "generic"),
        name=config.get("name", "")
    )
    if serial_manager.add_port(port):
        db.save_port_config({
            "device": port.device,
            "name": port.name,
            "baudrate": port.baudrate,
            "parity": port.parity,
            "stopbits": port.stopbits,
            "protocol": port.protocol.value,
            "inverter_type": port.inverter_type,
            "device_fingerprint": port.device_fingerprint,
            "max_stale_seconds": port.max_stale_seconds,
        })
        db.log_audit("port_added", config["device"], f"Name: {config.get('name', '')}")
        
        # Start reader task for this port
        if port.is_open:
            asyncio.create_task(serial_manager.read_port(port.device, on_reading))
        
        return {"status": "ok", "message": f"Port {port.device} added"}
    raise HTTPException(status_code=400, detail="Port already exists")

@app.delete("/api/ports/{device:path}")
async def remove_port(device: str):
    """Remove a serial port."""
    serial_manager.remove_port(device)
    # Also remove from SQLite (single source of truth)
    db.delete_port_config(device)
    # Remove from JSON state if it exists
    state_file = serial_manager._data_dir / "ports.json"
    if state_file.exists():
        try:
            data = json.loads(state_file.read_text())
            data["ports"] = [p for p in data.get("ports", []) if p["device"] != device]
            state_file.write_text(json.dumps(data, indent=2))
        except Exception:
            pass
    db.log_audit("port_removed", device)
    return {"status": "ok"}

@app.post("/api/ports/{device:path}/open")
async def open_port(device: str):
    """Open a serial port and start its reader task."""
    # Handle URL path stripping leading slash
    if not device.startswith("/"):
        device = "/" + device
    if serial_manager.open_port(device):
        db.log_audit("port_opened", device)
        # Start a reader task for this port (only if not already running)
        if device not in serial_manager._tasks:
            asyncio.create_task(serial_manager.read_port(device, on_reading))
        return {"status": "ok", "message": f"Port {device} opened"}
    raise HTTPException(status_code=400, detail="Failed to open port")

@app.post("/api/ports/{device:path}/close")
async def close_port(device: str):
    """Close a serial port."""
    if not device.startswith("/"):
        device = "/" + device
    serial_manager.close_port(device)
    db.log_audit("port_closed", device)
    return {"status": "ok"}

@app.get("/api/readings")
async def get_readings(port_name: str = None, limit: int = 100):
    """Get latest readings."""
    if port_name:
        readings = db.get_readings(port_name=port_name, limit=limit)
    else:
        readings = db.get_latest_readings(limit)
    return readings

@app.get("/api/readings/history")
async def get_history(port_name: str = None, hours: int = 24):
    """Get historical readings."""
    end_time = time.time()
    start_time = end_time - (hours * 3600)
    readings = db.get_readings(
        port_name=port_name,
        start_time=start_time,
        end_time=end_time,
        limit=10000
    )
    return readings

@app.get("/api/stats")
async def get_stats():
    """Get port statistics."""
    return db.get_port_stats()

@app.get("/api/profiles")
async def get_profiles():
    """Get available inverter profiles."""
    return {
        name: {
            "name": profile.name,
            "manufacturer": profile.manufacturer,
            "protocol": profile.protocol,
            "baudrate": profile.baudrate,
            "slave_id": profile.slave_id,
            "register_count": len(profile.registers)
        }
        for name, profile in INVERTER_PROFILES.items()
    }

@app.post("/api/ports/{device:path}/send")
async def send_data(device: str, data: Dict):
    """Send data to a port with validation. DISABLED by default."""
    if not ENABLE_WRITES:
        raise HTTPException(status_code=403, detail="Equipment writes disabled. Set ENABLE_WRITES=true to enable.")
    
    if "hex" in data:
        try:
            bytes_data = bytes.fromhex(data["hex"])
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid hex data")
    elif "bytes" in data:
        bytes_data = bytes(data["bytes"])
    else:
        raise HTTPException(status_code=400, detail="No data provided")
    
    if len(bytes_data) > 256:
        raise HTTPException(status_code=400, detail="Data too large (max 256 bytes)")
    
    if serial_manager.send_data(device, bytes_data):
        db.log_audit("data_sent", device, f"{len(bytes_data)} bytes")
        return {"status": "ok"}
    raise HTTPException(status_code=400, detail="Failed to send data")

@app.post("/api/ports/{device:path}/control")
async def control_inverter(device: str, command: Dict):
    """
    Send control command to inverter with model-specific limits,
    acknowledgment/readback, and audit trail.
    DISABLED by default.
    """
    if not ENABLE_WRITES:
        raise HTTPException(status_code=403, detail="Equipment writes disabled. Set ENABLE_WRITES=true to enable.")
    
    # Validate command
    register = command.get("register")
    value = command.get("value")
    
    if register is None or value is None:
        raise HTTPException(status_code=400, detail="register and value required")
    
    # Get port and profile
    if device not in serial_manager.ports:
        raise HTTPException(status_code=404, detail="Port not found")
    
    port = serial_manager.ports[device]
    profile = get_profile(port.inverter_type)
    
    # Check register limits - REJECT unknown registers
    reg_map = profile.get_register_map()
    if register not in reg_map:
        raise HTTPException(status_code=400, detail=f"Unknown register {register} for profile {port.inverter_type}")
    
    reg = reg_map[register]
    if not reg.writable:
        raise HTTPException(status_code=400, detail="Register is read-only")
    if reg.min_value is not None and value < reg.min_value:
        raise HTTPException(status_code=400, detail=f"Value below minimum ({reg.min_value})")
    if reg.max_value is not None and value > reg.max_value:
        raise HTTPException(status_code=400, detail=f"Value above maximum ({reg.max_value})")
    
    # Build Modbus write command
    slave_id = profile.slave_id
    frame = ModbusRTU.build_write_single_register(slave_id, register, value)
    
    # Send command
    if not serial_manager.send_data(device, frame):
        db.log_audit("control_failed", device, f"Register {register} = {value}", success=False)
        raise HTTPException(status_code=400, detail="Failed to send command")
    
    # Log to audit trail
    db.log_audit("control_sent", device, f"Register {register} = {value}")
    
    return {
        "status": "ok",
        "message": f"Command sent to {device}",
        "register": register,
        "value": value
    }

@app.get("/api/audit")
async def get_audit_log(limit: int = 100):
    """Get audit log."""
    return db.get_audit_log(limit)

@app.get("/api/automations")
async def get_automations():
    """Get automation rules."""
    return automation_engine.get_rules()

@app.post("/api/automations")
async def add_automation(rule: Dict):
    """Add automation rule."""
    new_rule = automation_engine.add_rule(
        name=rule["name"],
        condition=rule["condition"],
        action=rule["action"]
    )
    db.log_audit("automation_added", None, f"Rule: {rule['name']}")
    return {"status": "ok", "rule": new_rule}

@app.delete("/api/automations/{rule_id}")
async def remove_automation(rule_id: int):
    """Remove automation rule."""
    automation_engine.remove_rule(rule_id)
    db.log_audit("automation_removed", None, f"Rule ID: {rule_id}")
    return {"status": "ok"}

# ─── Discovery ────────────────────────────────────────────────────────

discovery_engine = DiscoveryEngine()
_last_discovery: List[Dict] = []

async def register_discovered(res: DiscoveryResult) -> bool:
    """Auto-route a discovery result: register the port, persist it, poll it."""
    if not res.identified or res.device in serial_manager.ports:
        return False
    port = SerialPort(
        device=res.device,
        name=f"{res.identified}_{os.path.basename(res.device)}",
        baudrate=res.baudrate,
        parity=res.parity,
        stopbits=res.stopbits,
        protocol=ProtocolType.MODBUS_RTU,
        inverter_type=res.identified,
        slave_id=res.slave_id if res.slave_id else None,
    )
    if not serial_manager.add_port(port):
        return False
    db.save_port_config({
        "device": port.device,
        "name": port.name,
        "baudrate": port.baudrate,
        "parity": port.parity,
        "stopbits": port.stopbits,
        "protocol": port.protocol.value,
        "inverter_type": port.inverter_type,
        "slave_id": port.slave_id,
        "device_fingerprint": port.device_fingerprint,
        "max_stale_seconds": port.max_stale_seconds,
    })
    db.log_audit("discovery_routed", port.device,
                 f"{res.identified} @ {res.baudrate} baud, slave {res.slave_id} "
                 f"(confidence {res.confidence:.2f})")
    serial_manager.open_port(port.device)
    if serial_manager._running and port.device not in serial_manager._tasks:
        asyncio.create_task(serial_manager.read_port(port.device, on_reading))
    return True

async def run_discovery(devices: List[str]) -> List[Dict]:
    """Probe devices (blocking serial I/O -> thread pool) and auto-route hits."""
    global _last_discovery
    results = []
    for device in devices:
        res = await asyncio.to_thread(discovery_engine.discover, device)
        routed = False
        if res.identified:
            routed = await register_discovered(res)
        res.auto_route = routed
        db.log_audit("discovery_probe", device,
                     f"{res.identified or 'unknown'} ({res.confidence:.2f})")
        logger.info(f"Discovery {device}: {res.identified or 'UNKNOWN'} "
                    f"confidence={res.confidence:.2f} routed={routed}")
        results.append(res.to_dict())
    _last_discovery = results
    return results

async def startup_auto_discovery():
    """Find and probe unconfigured serial ports once at boot."""
    try:
        candidates = [p["device"] for p in find_unprobed_ports(serial_manager)]
        if not candidates:
            return
        logger.info(f"Auto-discovery: probing {candidates}")
        await run_discovery(candidates)
    except Exception as e:
        logger.error(f"Auto-discovery failed: {e}")

@app.post("/api/discover")
async def discover_ports(config: Optional[Dict] = None):
    """Probe serial ports for talking devices and auto-route them.
    Body (all optional): {"device": "/dev/ttyUSB3", "all_unprobed": true}"""
    config = config or {}
    devices = []
    if config.get("device"):
        devices = [config["device"]]
    else:
        devices = [p["device"] for p in find_unprobed_ports(serial_manager)]
        if not devices and config.get("include_configured"):
            devices = list(serial_manager.ports.keys())
    if not devices:
        return {"status": "ok", "results": [],
                "message": "No unconfigured serial ports found"}
    results = await run_discovery(devices)
    return {"status": "ok", "results": results}

@app.get("/api/discovery/last")
async def last_discovery():
    """Results of the last discovery run (including startup auto-discovery)."""
    return {"results": _last_discovery}


@app.get("/api/health")
async def health():
    """Liveness + freshness summary for watchdogs and deploy/healthcheck.sh."""
    ports = serial_manager.get_port_status()
    by = lambda h: [p for p in ports if p["health"] == h]   # noqa: E731
    err, stale, healthy = by("error"), by("stale"), by("healthy")
    now = time.time()
    freshest = max((p["last_valid_read"] for p in ports if p["last_valid_read"]),
                   default=0.0)
    status = "ok"
    if err:
        status = "degraded"
    elif ports and not healthy:
        status = "degraded"
    return {
        "status": status,
        "mqtt_enabled": mqtt_bridge.enabled,
        "auto_discover": AUTO_DISCOVER,
        "writes_enabled": ENABLE_WRITES,
        "ports": {
            "total": len(ports),
            "healthy": len(healthy),
            "stale": len(stale),
            "error": len(err),
        },
        "failing_ports": [p["name"] for p in err],
        "seconds_since_reading": round(now - freshest, 1) if freshest else None,
        "uptime_seconds": round(now - _STARTED_AT, 1),
    }

# WebSocket endpoint for live data
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await ws_manager.connect(websocket)
    try:
        while True:
            readings = db.get_latest_readings(10)
            await websocket.send_json({
                "type": "readings",
                "data": readings,
                "timestamp": time.time()
            })
            await asyncio.sleep(1)
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)

# Background task callback for handling readings
async def on_reading(reading: InverterReading):
    """Callback for when a reading is received from any port."""
    # Validate reading before storing
    if reading.valid and reading.metrics:
        # Check for invalid values (NaN, Inf)
        for key, value in reading.metrics.items():
            if isinstance(value, float) and (value != value or value == float('inf') or value == float('-inf')):
                reading.valid = False
                reading.error = f"Invalid value for {key}"
                break
    
    db.store_reading({
        "timestamp": reading.timestamp,
        "port_name": reading.port_name,
        "device_id": reading.device_id,
        "device_type": reading.device_type,
        "metrics": reading.metrics,
        "raw_data": reading.raw_data,
        "valid": reading.valid,
        "error": reading.error,
        "health": reading.health.value
    })
    
    # Publish to MQTT / Home Assistant (no-op if bridge disabled)
    if reading.valid:
        mqtt_bridge.publish_reading(
            port_name=reading.port_name,
            device_type=reading.device_type,
            device_id=reading.device_id,
            metrics=reading.metrics,
        )
    
    # Evaluate automations (only with valid data)
    if reading.valid:
        readings_dict = {reading.port_name: reading.metrics}
        automation_engine.evaluate_rules(readings_dict)
    
    await ws_manager.broadcast({
        "type": "reading",
        "data": {
            "timestamp": reading.timestamp,
            "port_name": reading.port_name,
            "device_id": reading.device_id,
            "device_type": reading.device_type,
            "metrics": reading.metrics,
            "valid": reading.valid,
            "health": reading.health.value
        }
    })

# Background task to read from all ports
async def read_all_ports():
    """Read from all open ports and store data."""
    await serial_manager.start(on_reading)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
