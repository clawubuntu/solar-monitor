#!/usr/bin/env bash
# bootstrap.sh — idempotent on-Pi base configuration.
# Runs from firstrun.sh on first boot, or manually: sudo deploy/bootstrap.sh
# Safe to re-run: every step checks before changing.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG="${SOLAR_CONFIG:-$SCRIPT_DIR/pi-config.env}"
if [ ! -f "$CONFIG" ]; then
    echo "NOTE: $CONFIG missing — using defaults from pi-config.env.example"
    CONFIG="$SCRIPT_DIR/pi-config.env.example"
fi
# shellcheck disable=SC1090
source "$CONFIG"

SOLAR_INSTALL_DIR="${SOLAR_INSTALL_DIR:-/home/pi/solar-monitor}"
SOLAR_INSTALL_DIR="${SOLAR_INSTALL_DIR//PI_USER/${PI_USER:-pi}}"
[ "$(id -u)" -eq 0 ] || { echo "bootstrap needs root (sudo)" >&2; exit 1; }

changed() { echo "  * $*"; }

echo ">> Bootstrap $PI_HOSTNAME ($(date -u +%FT%TZ))"

# 1. Hostname ------------------------------------------------------------
if [ "$(hostname)" != "$PI_HOSTNAME" ]; then
    raspi-config nonint do_hostname "$PI_HOSTNAME" 2>/dev/null || hostnamectl set-hostname "$PI_HOSTNAME"
    changed "hostname -> $PI_HOSTNAME"
fi

# 2. Locale / timezone ---------------------------------------------------
if [ -n "${PI_TIMEZONE:-}" ] && [ ! -e "/usr/share/zoneinfo/$PI_TIMEZONE" ]; then
    echo "  ! timezone $PI_TIMEZONE not found, skipping"
elif [ -n "${PI_TIMEZONE:-}" ] && [ "$(readlink /etc/localtime 2>/dev/null)" != "/usr/share/zoneinfo/$PI_TIMEZONE" ]; then
    timedatectl set-timezone "$PI_TIMEZONE"
    changed "timezone -> $PI_TIMEZONE"
fi
if [ -n "${PI_LOCALE:-}" ] && ! locale -a 2>/dev/null | grep -q "^${PI_LOCALE}\$"; then
    echo "$PI_LOCALE UTF-8" > /etc/locale.gen
    locale-gen >/dev/null
    update-locale LANG="$PI_LOCALE" 2>/dev/null || true
    changed "locale -> $PI_LOCALE"
fi

# 3. Static IP (NetworkManager, Bookworm) --------------------------------
NM_CONN=/etc/NetworkManager/system-connections/solar-static.nmconnection
if [ -n "${PI_IP:-}" ] && [ ! -f "$NM_CONN" ]; then
    mkdir -p "$(dirname "$NM_CONN")"
    cat > "$NM_CONN" <<EOF
[connection]
id=solar-static
type=ethernet
interface-name=${PI_IFACE:-eth0}
[ipv4]
method=manual
address1=${PI_IP}/${PI_PREFIX:-24},${PI_GATEWAY}
dns=${PI_DNS}
[ipv6]
method=disabled
EOF
    chmod 600 "$NM_CONN"
    nmcli connection reload 2>/dev/null || true
    nmcli connection up solar-static 2>/dev/null || true
    changed "static IP ${PI_IP}/${PI_PREFIX:-24} gw ${PI_GATEWAY} on ${PI_IFACE:-eth0}"
fi

# 3b. WiFi (NetworkManager keyfile) ---------------------------------------
if [ -n "${PI_WIFI_SSID:-}" ] && ! nmcli -t -f NAME connection show 2>/dev/null | grep -q '^solar-wifi$'; then
    nmcli device wifi connect "$PI_WIFI_SSID" password "$PI_WIFI_PSK" name solar-wifi 2>/dev/null \
        && changed "wifi -> $PI_WIFI_SSID" \
        || echo "  ! wifi connect failed (wired fallback)"
fi

# 4. Serial environment ---------------------------------------------------
# Pi 3: disable BT so the full PL011 UART is free for RS485 adapters
if grep -q "Raspberry Pi 3" /proc/device-tree/model 2>/dev/null; then
    if ! grep -q "disable-bt" /boot/firmware/config.txt 2>/dev/null; then
        sed -i '1i dtoverlay=disable-bt' /boot/firmware/config.txt
        changed "disabled BT (full UART for RS485)"
    fi
fi
if ! grep -q "console=serial0" /boot/firmware/cmdline.txt 2>/dev/null; then
    :   # serial console already free
else
    sed -i 's/console=serial0,115200 //g' /boot/firmware/cmdline.txt
    changed "freed serial console"
fi
CMDLINE_CLEAR="console=serial0,115600"
# (cmdline edited at image time by provision-image.sh; this is the belt to its braces)

# dialout group for the app user
if ! groups "${PI_USER:-pi}" | grep -qw dialout; then
    usermod -aG dialout "${PI_USER:-pi}"
    changed "added ${PI_USER:-pi} to dialout"
fi

# 5. Tailscale (optional, unattended) ------------------------------------
if [ -n "${TAILSCALE_AUTHKEY:-}" ] && ! command -v tailscale >/dev/null 2>&1; then
    curl -fsSL https://tailscale.com/install.sh | sh >/dev/null 2>&1 \
        && changed "tailscale installed" || echo "  ! tailscale install failed"
fi
if command -v tailscale >/dev/null 2>&1 && ! tailscale status >/dev/null 2>&1; then
    tailscale up --authkey "$TAILSCALE_AUTHKEY" --hostname "$PI_HOSTNAME" \
        && changed "tailscale joined" || echo "  ! tailscale join failed"
fi

# 6. Platform --------------------------------------------------------------
if [ ! -d "$SOLAR_INSTALL_DIR" ]; then
    git clone --branch "${SOLAR_REPO_BRANCH:-main}" "${SOLAR_REPO_URL:-https://github.com/clawubuntu/solar-monitor.git}" "$SOLAR_INSTALL_DIR"
    changed "cloned platform -> $SOLAR_INSTALL_DIR"
fi

echo ">> bootstrap done — launching install.sh"
bash "$SOLAR_INSTALL_DIR/deploy/install.sh"
