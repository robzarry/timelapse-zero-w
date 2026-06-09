#!/bin/bash
# =============================================================================
# Timelapse Camera - Initial Setup Script
# Target hardware: Raspberry Pi Zero W v1.1 (BCM2835, 512 MB RAM)
# Run once on first boot to configure WiFi and enable SSH.
# Must be run as root: sudo bash setup.sh
# =============================================================================

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

if [[ $EUID -ne 0 ]]; then
    echo -e "${RED}This script must be run as root (sudo bash setup.sh)${NC}"
    exit 1
fi

echo -e "${CYAN}"
echo "  ████████╗██╗███╗   ███╗███████╗██╗      █████╗ ██████╗ ███████╗███████╗"
echo "  ╚══██╔══╝██║████╗ ████║██╔════╝██║     ██╔══██╗██╔══██╗██╔════╝██╔════╝"
echo "     ██║   ██║██╔████╔██║█████╗  ██║     ███████║██████╔╝███████╗█████╗  "
echo "     ██║   ██║██║╚██╔╝██║██╔══╝  ██║     ██╔══██║██╔═══╝ ╚════██║██╔══╝  "
echo "     ██║   ██║██║ ╚═╝ ██║███████╗███████╗██║  ██║██║     ███████║███████╗"
echo "     ╚═╝   ╚═╝╚═╝     ╚═╝╚══════╝╚══════╝╚═╝  ╚═╝╚═╝     ╚══════╝╚══════╝"
echo -e "${NC}"
echo -e "${GREEN}  Raspberry Pi Zero W v1.1 Timelapse Camera — Initial Setup${NC}"
echo -e "${YELLOW}  (Legacy camera stack / picamera / BCM2835)${NC}"
echo ""

# ---------------------------------------------------------------------------
# 0. Verify we are actually running on Pi Zero W v1.1 hardware
# ---------------------------------------------------------------------------
if [[ -f /proc/device-tree/model ]]; then
    MODEL=$(tr -d '\0' < /proc/device-tree/model)
    echo -e "  Detected: ${CYAN}${MODEL}${NC}"
    if [[ "$MODEL" != *"Zero W"* ]] && [[ "$MODEL" != *"Zero 1"* ]]; then
        echo -e "  ${YELLOW}Warning: This setup is tuned for Pi Zero W v1.1."
        echo -e "  Detected model may differ — proceeding anyway.${NC}"
    fi
    echo ""
fi

# ---------------------------------------------------------------------------
# 1. Enable legacy camera stack (required for picamera on Bullseye+)
# ---------------------------------------------------------------------------
echo -e "${YELLOW}── Legacy Camera Stack ─────────────────────────────────────────────────${NC}"
echo ""

CONFIG="/boot/config.txt"
# Newer Bookworm path
[[ -f /boot/firmware/config.txt ]] && CONFIG="/boot/firmware/config.txt"

if grep -q "^start_x=1" "$CONFIG" 2>/dev/null; then
    echo -e "  ${GREEN}Legacy camera already enabled in ${CONFIG}.${NC}"
else
    # Disable auto-detect (conflicts with legacy stack on Bullseye)
    sed -i 's/^camera_auto_detect=1/camera_auto_detect=0/' "$CONFIG" 2>/dev/null || true
    # Remove any libcamera overlay line
    sed -i '/^dtoverlay=imx/d' "$CONFIG" 2>/dev/null || true

    # Add legacy entries if not present
    grep -q "^gpu_mem=" "$CONFIG" || echo "gpu_mem=128" >> "$CONFIG"
    grep -q "^start_x="  "$CONFIG" || echo "start_x=1"  >> "$CONFIG"

    echo -e "  ${GREEN}Legacy camera enabled in ${CONFIG}.${NC}"
    echo -e "  ${YELLOW}A reboot is required after setup completes.${NC}"
    NEED_REBOOT=1
fi
echo ""

# ---------------------------------------------------------------------------
# 2. WiFi Configuration
#    Pi Zero W v1.1 runs Raspberry Pi OS Bullseye (or earlier) which uses
#    wpa_supplicant — not NetworkManager.
# ---------------------------------------------------------------------------
echo -e "${YELLOW}── WiFi Configuration ──────────────────────────────────────────────────${NC}"
echo ""

read -rp "  WiFi SSID: " WIFI_SSID
read -rsp "  WiFi Password: " WIFI_PASSWORD
echo ""

# Country code — required for Pi Zero W WiFi radio to be unblocked
read -rp "  Country code (e.g. US, GB, CA): " COUNTRY
echo ""

WPA_CONF="/etc/wpa_supplicant/wpa_supplicant.conf"

# Ensure header exists
if [[ ! -f "$WPA_CONF" ]]; then
    cat > "$WPA_CONF" <<EOF
ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev
update_config=1
country=${COUNTRY^^}
EOF
else
    # Update/add country line
    if grep -q "^country=" "$WPA_CONF"; then
        sed -i "s/^country=.*/country=${COUNTRY^^}/" "$WPA_CONF"
    else
        sed -i "1a country=${COUNTRY^^}" "$WPA_CONF"
    fi
fi

PSK=$(wpa_passphrase "$WIFI_SSID" "$WIFI_PASSWORD" | grep -v "#psk" | grep "psk=" | awk -F= '{print $2}')

# Remove existing entry for this SSID if present
python3 - "$WPA_CONF" "$WIFI_SSID" <<'PYEOF'
import sys, re
path, ssid = sys.argv[1], sys.argv[2]
with open(path) as f:
    content = f.read()
pattern = r'network=\{[^}]*ssid="' + re.escape(ssid) + r'"[^}]*\}\n?'
content = re.sub(pattern, '', content, flags=re.DOTALL)
with open(path, 'w') as f:
    f.write(content)
PYEOF

cat >> "$WPA_CONF" <<EOF

network={
    ssid="$WIFI_SSID"
    psk=$PSK
    key_mgmt=WPA-PSK
}
EOF

rfkill unblock wifi 2>/dev/null || true
wpa_cli -i wlan0 reconfigure &>/dev/null || true
echo -e "  ${GREEN}WiFi configuration written to ${WPA_CONF}.${NC}"
echo ""

# ---------------------------------------------------------------------------
# 3. Enable & Start SSH
# ---------------------------------------------------------------------------
echo -e "${YELLOW}── SSH Configuration ───────────────────────────────────────────────────${NC}"
echo ""

systemctl enable ssh
systemctl start ssh
echo -e "  ${GREEN}SSH enabled and running.${NC}"

HOSTNAME=$(hostname)
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo -e "  Connect with: ${CYAN}ssh $(logname)@${IP:-<ip-address>}${NC}  (hostname: ${HOSTNAME})"
echo ""

# ---------------------------------------------------------------------------
# 4. System dependencies
#    - python3-picamera  : legacy camera Python bindings (NOT picamera2)
#    - ffmpeg            : video compilation (slow on BCM2835 — expect minutes)
#    - tqdm              : optional progress bar
# ---------------------------------------------------------------------------
echo -e "${YELLOW}── Installing Dependencies ─────────────────────────────────────────────${NC}"
echo ""
echo -e "  ${YELLOW}Note: ffmpeg compilation will be slow on the single-core BCM2835.${NC}"
echo -e "  ${YELLOW}Encoding a 1-hour session at 1080p can take 20-30 minutes.${NC}"
echo ""

apt-get update -qq
apt-get install -y --no-install-recommends \
    python3-picamera \
    python3-pip \
    ffmpeg \
    2>&1 | grep -E "(Unpacking|Setting up|already)" || true

pip3 install --break-system-packages --quiet tqdm 2>/dev/null || \
pip3 install --quiet tqdm

echo -e "  ${GREEN}Dependencies installed.${NC}"
echo ""

# ---------------------------------------------------------------------------
# 5. Mark setup complete + optional systemd service
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
touch "$SCRIPT_DIR/.setup_complete"

read -rp "  Install timelapse as a systemd service for easy launch? [y/N] " INSTALL_SERVICE
if [[ "$INSTALL_SERVICE" =~ ^[Yy]$ ]]; then
    ACTUAL_USER=$(logname)
    cat > /etc/systemd/system/timelapse.service <<EOF
[Unit]
Description=Timelapse Camera Application (Pi Zero W v1.1)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$ACTUAL_USER
WorkingDirectory=$SCRIPT_DIR
ExecStart=/usr/bin/python3 $SCRIPT_DIR/timelapse.py
StandardInput=tty
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes
Restart=no

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    echo -e "  ${GREEN}Service installed. Start with: ${CYAN}sudo systemctl start timelapse${NC}"
fi

echo ""
echo -e "${GREEN}══ Setup complete! ════════════════════════════════════════════════════${NC}"

if [[ -n "$NEED_REBOOT" ]]; then
    echo -e "  ${YELLOW}⚠  Reboot required to activate the legacy camera stack.${NC}"
    read -rp "  Reboot now? [y/N] " DO_REBOOT
    if [[ "$DO_REBOOT" =~ ^[Yy]$ ]]; then
        reboot
    else
        echo -e "  Reboot manually with: ${CYAN}sudo reboot${NC}"
    fi
else
    echo -e "  Run the timelapse app with: ${CYAN}python3 timelapse.py${NC}"
fi
echo ""
