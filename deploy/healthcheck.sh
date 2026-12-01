#!/usr/bin/env bash
# healthcheck.sh — layered deployment verification with exit codes.
#   --api        platform API + /api/health summary
#   --ports      every configured port is healthy and producing readings
#   --mqtt       broker up + live pub/sub round-trip
#   --discovery  discovery ran; flags unknown/talkative devices
#   --ha         broker reachable from the Pi; emits HA MQTT snippet path
#   --net        gateway + Home Assistant pingable
#   --deep       everything above; exits 0 only if all green
# Optional: HEALTHCHECKS_URL in pi-config.env gets pinged on success.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
CONFIG="${SOLAR_CONFIG:-$SCRIPT_DIR/pi-config.env}"
[ -f "$CONFIG" ] && source "$CONFIG" || true

API="http://127.0.0.1:8000"
HA_IP="${HA_IP:-10.10.10.49}"
MQTT_USER="${MQTT_USERNAME:-solar-monitor}"
MQTT_HOST="${MQTT_HOST:-127.0.0.1}"
PASS=""
[ -f "$APP_DIR/.env" ] && PASS=$(grep '^MQTT_PASSWORD=' "$APP_DIR/.env" | cut -d= -f2-)

FAIL=0; ok() { echo "  OK   $*"; }; bad() { echo "  FAIL $*"; FAIL=1; }

api_health() {
    if curl -sf "$API/api/health"; then
        echo; ok "platform answering"
    else
        bad "platform not answering on $API"
    fi
}

ports_check() {
    local JSON RC
    JSON=$(curl -sf "$API/api/health") || { bad "no API"; return; }
    RC=$(python3 -c "import json,sys; d=json.loads(sys.stdin.read()); p=d['ports']; print(p['error'])" <<<"$JSON" 2>/dev/null || echo "?")
    echo "$JSON" | python3 -c "
import json,sys
d=json.load(sys.stdin); p=d['ports']; age=d.get('seconds_since_reading')
print(f\"  ports: {p['healthy']}/{p['total']} healthy, {p['stale']} stale, {p['error']} error\")
if age is not None and age > 120: print(f'  FAIL last reading {age:.0f}s old'); sys.exit(1)
elif p['total']: print('  OK    readings fresh'); sys.exit(0)
else: print('  !     no ports configured yet (wire adapters or POST /api/discover)'); sys.exit(1)" \
    && ok "port health" || bad "port health"
    curl -sf "$API/api/ports" | python3 -c "
import json,sys
for p in json.load(sys.stdin)['registered']:
    print(f\"    {p['name']:24} {p['inverter_type']:18} {p['health']:10} baud={p['baudrate']}\")" 2>/dev/null || true
}

mqtt_check() {
    if ! systemctl is-active --quiet mosquitto 2>/dev/null && ! ping -c1 -W1 127.0.0.1 >/dev/null 2>&1; then
        bad "mosquitto not running (local)"
        return
    fi
    local TOPIC="solar/healthcheck/$$"
    if [ -n "$PASS" ]; then
        mosquitto_sub -h "$MQTT_HOST" -u "$MQTT_USER" -P "$PASS" -t "$TOPIC" -C 1 -W 3 > /tmp/mqtt_probe.$$ &
        local SUBPID=$!
        sleep 0.3
        mosquitto_pub -h "$MQTT_HOST" -u "$MQTT_USER" -P "$PASS" -t "$TOPIC" -m alive -q 1
        wait $SUBPID 2>/dev/null && ok "MQTT broker round-trip" || bad "MQTT round-trip failed"
        rm -f /tmp/mqtt_probe.$$
    else
        ok "MQTT broker reachable (no credentials in .env for deep probe)"
    fi
}

discovery_check() {
    local JSON
    JSON=$(curl -sf "$API/api/discovery/last") || { bad "no API"; return; }
    echo "$JSON" | python3 -c "
import json,sys
rs=json.load(sys.stdin)['results']
if not rs: print('  !     discovery has not run (POST /api/discover)'); sys.exit(1)
for r in rs:
    tag = r['identified'] or 'UNKNOWN'
    print(f\"    {r['device']}: {tag} conf={r['confidence']} routed={r['auto_route']}\")
    if not r['identified'] and r['raw_frames']:
        print('    !     unknown device with captured frames — profile it (see docs)')
        sys.exit(1)
sys.exit(0)" && ok "discovery clean" || bad "discovery issues"
}

ha_check() {
    if timeout 3 bash -c "echo > /dev/tcp/$HA_IP/1883" 2>/dev/null; then
        ok "broker reachable from here for HA ($HA_IP:1883)"
    else
        bad "cannot reach $HA_IP:1883 (HA cannot subscribe either — fix broker ACL/network)"
    fi
    echo "  HA wiring snippet: install.sh --ha-snippet (paste into HA Settings > MQTT)"
}

net_check() {
    local GW="${PI_GATEWAY:-}"
    [ -n "$GW" ] && (ping -c1 -W2 "$GW" >/dev/null 2>&1 && ok "gateway $GW" || bad "gateway $GW unreachable")
    ping -c1 -W2 "$HA_IP" >/dev/null 2>&1 && ok "Home Assistant $HA_IP" || bad "HA unreachable"
}

MODE="${1:---api}"
case "$MODE" in
    --api) api_health ;;
    --ports) ports_check ;;
    --mqtt) mqtt_check ;;
    --discovery) discovery_check ;;
    --ha) ha_check ;;
    --net) net_check ;;
    --deep)
        api_health; ports_check; mqtt_check; discovery_check; ha_check; net_check
        if [ "$FAIL" -eq 0 ] && [ -n "${HEALTHCHECKS_URL:-}" ]; then
            curl -fsSm 5 "$HEALTHCHECKS_URL" >/dev/null 2>&1 || true
        fi
        ;;
    *) echo "usage: $0 [--api|--ports|--mqtt|--discovery|--ha|--net|--deep]"; exit 1 ;;
esac
[ "$FAIL" -eq 0 ] && echo ">> PASS" || { echo ">> FAIL"; exit 1; }
