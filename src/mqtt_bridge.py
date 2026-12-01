#!/usr/bin/env python3
"""
MQTT Bridge - publishes readings to Mosquitto with Home Assistant discovery.

Topic layout:
    solar/<device_slug>/<metric>                      state (retained per poll)
    homeassistant/sensor/<device_slug>_<metric>/config  HA discovery config
    homeassistant/binary_sensor/<device_slug>_online/config
    solar/<device_slug>/availability                    LWT / birth

HA discovery payloads include device registry entries, so each monitored
device (inverter / battery) appears as one HA device with all its sensors.

MQTT connection config comes from environment variables (see .env.example);
if MQTT_HOST is unset the bridge is a no-op (platform stays standalone).
"""
import asyncio
import json
import logging
import os
import re
import threading
from typing import Dict, Optional

logger = logging.getLogger(__name__)

# Unit + device-class metadata for HA, keyed by metric name.
# Falls back to (unit, None) unknown class - HA still creates the sensor.
_METRIC_META = {
    # electrical
    "voltage": ("V", "voltage"), "current": ("A", "current"),
    "power": ("W", "power"), "apparent": ("VA", "apparent_power"),
    "frequency": ("Hz", "frequency"), "energy": ("kWh", "energy"),
    # battery
    "battery_soc": ("%", "battery"), "battery_soh": ("%", None),
    "battery_voltage": ("V", "voltage"), "battery_current": ("A", "current"),
    "battery_power": ("W", "power"),
    "battery_charge_power": ("W", "power"),
    "battery_discharge_power": ("W", "power"),
    "battery_temperature": ("°C", "temperature"),
    # temperature
    "temperature": ("°C", "temperature"),
    "temp1": ("°C", "temperature"), "temp2": ("°C", "temperature"),
    "dc_temperature": ("°C", "temperature"),
    "ac_temperature": ("°C", "temperature"),
    "inverter_temp": ("°C", "temperature"),
    "mos_temp": ("°C", "temperature"),
    # battery detail
    "avg_cell_v": ("V", "voltage"), "volt_delta": ("V", "voltage"),
    "balance_current": ("A", "current"),
    "full_capacity": ("Ah", None), "remaining_capacity": ("Ah", None),
    "today_battery_charge_ah": ("Ah", None),
    "today_battery_discharge_ah": ("Ah", None),
    "total_battery_charge_ah": ("Ah", None),
    "total_battery_discharge_ah": ("Ah", None),
}

# Metrics that are totals for the HA Energy dashboard (kWh)
_ENERGY_TOTALS = ("today_export_kwh", "today_import_kwh",
                 "today_production_kwh", "today_load_kwh",
                 "total_export_kwh", "total_import_kwh",
                 "total_production_kwh", "total_load_kwh")

_KWH_METRICS = {m for m in _ENERGY_TOTALS if m.endswith("_kwh")}


def metric_meta(metric: str, unit_hint: Optional[str] = None):
    """Return (unit, device_class, state_class) for a metric name."""
    # explicit kWh totals first (also catches any *_kwh)
    if metric in _KWH_METRICS or metric.endswith("_kwh"):
        return "kWh", "energy", "total_increasing"
    if metric in _METRIC_META:
        unit, dc = _METRIC_META[metric]
    else:
        unit, dc = unit_hint, None
    if unit is None:
        # substring rules for the long tail of metric names
        m = metric
        if "apparent" in m:
            unit, dc = "VA", "apparent_power"
        elif "power" in m:
            unit, dc = "W", "power"
        elif "voltage" in m or m.endswith("_v"):
            unit, dc = "V", "voltage"
        elif "current" in m:
            unit, dc = "A", "current"
        elif "frequency" in m:
            unit, dc = "Hz", "frequency"
        elif "capacity" in m:
            unit, dc = "Ah", None
        elif "soc" in m:
            unit, dc = "%", "battery"
    # cell_XX_v pattern
    if re.fullmatch(r"cell_\d+_v", metric):
        return "V", "voltage", "measurement"
    return unit, dc, "measurement"


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


class MqttBridge:
    """Threaded paho-mqtt client fed from the asyncio event loop."""

    def __init__(self, host=None, port=None, username=None, password=None,
                 base_topic="solar", discovery_prefix="homeassistant"):
        self.host = host or os.environ.get("MQTT_HOST", "")
        self.port = int(port or os.environ.get("MQTT_PORT", "1883"))
        self.username = username or os.environ.get("MQTT_USERNAME", "")
        self.password = password or os.environ.get("MQTT_PASSWORD", "")
        self.base = base_topic or os.environ.get("MQTT_BASE_TOPIC", "solar")
        self.discovery = discovery_prefix
        self._client = None
        self._thread = None
        self._loop = None
        self._queue = None
        self._announced = set()
        self.enabled = bool(self.host)

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        if not self.enabled or self._thread:
            return False
        import paho.mqtt.client as mqtt

        client = mqtt.Client(client_id="solar-monitor")
        if self.username:
            client.username_pw_set(self.username, self.password)
        client.will_set(f"{self.base}/bridge/availability", "offline",
                        qos=1, retain=True)
        client.on_connect = self._on_connect
        self._client = client
        try:
            client.connect_async(self.host, self.port)
        except Exception as e:
            logger.error(f"MQTT connect failed: {e}")
            self.enabled = False
            return False
        self._loop = asyncio.get_event_loop() if self._loop is None else self._loop
        self._thread = threading.Thread(target=client.loop_forever,
                                        daemon=True, name="mqtt-bridge")
        self._thread.start()
        logger.info(f"MQTT bridge started -> {self.host}:{self.port}")
        return True

    def stop(self):
        if self._client:
            try:
                self._client.publish(f"{self.base}/bridge/availability",
                                     "offline", qos=1, retain=True)
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self._thread = None

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc == 0:
            client.publish(f"{self.base}/bridge/availability", "online",
                           qos=1, retain=True)
        else:
            logger.error(f"MQTT connect rejected (rc={rc})")

    # -- publishing --------------------------------------------------------

    def publish_reading(self, port_name: str, device_type: str,
                         device_id: str, metrics: Dict[str, float]):
        """Publish one reading's metrics with discovery. Safe no-op if down."""
        if not (self.enabled and self._client):
            return
        dev = slugify(port_name)
        device_payload = {
            "identifiers": [f"solar_monitor_{dev}"],
            "name": port_name,
            "manufacturer": "solar-monitor",
            "model": device_type,
        }
        for metric, value in metrics.items():
            # state topic
            topic = f"{self.base}/{dev}/{metric}"
            # discovery config (once per device+metric)
            key = (dev, metric)
            if key not in self._announced:
                unit, dc, sc = metric_meta(metric)
                cfg = {
                    "name": metric.replace("_", " ").title(),
                    "unique_id": f"solar_monitor_{dev}_{metric}",
                    "state_topic": topic,
                    "value_template": "{{ value }}",
                    "device": device_payload,
                    "availability_topic": f"{self.base}/bridge/availability",
                }
                if unit:
                    cfg["unit_of_measurement"] = unit
                if dc:
                    cfg["device_class"] = dc
                if sc:
                    cfg["state_class"] = sc
                dtopic = f"{self.discovery}/sensor/{dev}_{metric}/config"
                self._client.publish(dtopic, json.dumps(cfg), qos=1, retain=True)
                self._announced.add(key)
            self._client.publish(topic, round(float(value), 3), qos=0)

    def publish_offline(self, port_name: str):
        """Mark a device's sensors unavailable via MQTT (data goes stale)."""
        if not (self.enabled and self._client):
            return
        self._client.publish(f"{self.base}/{slugify(port_name)}/status",
                             "offline", qos=1, retain=True)
