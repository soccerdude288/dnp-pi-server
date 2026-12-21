#!/usr/bin/env bash
# Runs INSIDE the test container after install.sh: swaps the hardware for stand-ins.
#   - the mock DNP backend instead of USB (dnpmock://dnp-dsrx1/<serial>)
#   - the LCD becomes /run/dnp/screen.png, touch becomes the FIFO /run/dnp/touch.fifo
#   - the UI writes what it shows to /run/dnp/ui-state.json for the tests
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

install -m 700 "$HERE/dnpmock" /usr/lib/cups/backend/dnpmock
printf 'd /run/dnpmock 0755 root root -\nf /run/dnpmock/connected 0644 root root -\n' > /etc/tmpfiles.d/dnpmock.conf
systemd-tmpfiles --create /etc/tmpfiles.d/dnpmock.conf

install -d /etc/dnp
# Identity calibration: FIFO taps are in screen pixels.
echo '{"touch": {"swap_xy": false, "x0": 0, "x1": 480, "y0": 0, "y1": 320}}' > /etc/dnp/dnp-ui.json

for unit in dnp-ui dnp-heal dnp-queue; do
  install -d "/etc/systemd/system/$unit.service.d"
done
cat > /etc/systemd/system/dnp-ui.service.d/sim.conf <<'EOF'
[Service]
Environment=DNP_MOCK_DIR=/run/dnpmock DNP_FB_PNG=/run/dnp/screen.png DNP_TOUCH_FIFO=/run/dnp/touch.fifo
Environment=DNP_STATE_JSON=/run/dnp/ui-state.json DNP_UI_CONFIG=/etc/dnp/dnp-ui.json
EOF
printf '[Service]\nEnvironment=DNP_MOCK_DIR=/run/dnpmock\n' > /etc/systemd/system/dnp-heal.service.d/sim.conf
printf '[Service]\nEnvironment=DNP_MOCK_DIR=/run/dnpmock\n' > /etc/systemd/system/dnp-queue.service.d/sim.conf

systemctl daemon-reload
systemctl restart cups
/usr/local/bin/dnp-queue
systemctl enable --now dnp-heal.timer >/dev/null
systemctl restart dnp-ui
sleep 3
systemctl is-active cups dnp-ui dnp-heal.timer
lpstat -v
