#!/usr/bin/env bash
# Runs on the Incus HOST: builds a fresh test "Pi" container from this checkout.
#   sim/make-container.sh dnp-pi debian/12      Raspberry Pi OS Bookworm equivalent
#   sim/make-container.sh dnp-pi-trixie debian/13
# Privileged because systemd in an unprivileged container on newer Ubuntu hosts can't stop its own
# processes (a restarted cupsd left the old one holding port 631). The container is disposable.
set -euo pipefail
CT="${1:?container name}"
IMAGE="${2:-debian/12}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"

sudo incus delete -f "$CT" >/dev/null 2>&1 || true
sudo incus launch "images:$IMAGE" "$CT" -c security.privileged=true -q
for _ in $(seq 1 30); do sudo incus exec "$CT" -- systemctl is-system-running 2>/dev/null | grep -q -E 'running|degraded' && break; sleep 2; done
sudo incus exec "$CT" -- mkdir -p /root/dnp-pi-server
tar -C "$SRC" --exclude=.git --exclude=sim-results -cf - . | sudo incus exec "$CT" -- tar -C /root/dnp-pi-server -xf -
sudo incus exec "$CT" -- bash -c "cd /root/dnp-pi-server && DNP_SIM=1 ./install.sh > /root/install.log 2>&1" \
  || { echo "install.sh failed:"; sudo incus exec "$CT" -- tail -30 /root/install.log; exit 1; }
sudo incus exec "$CT" -- /root/dnp-pi-server/sim/setup-container.sh
sudo incus exec "$CT" -- bash -c 'echo "$(. /etc/os-release; echo $PRETTY_NAME): CUPS $(dpkg-query -W -f="\${Version}" cups), Gutenprint $(dpkg-query -W -f="\${Version}" printer-driver-gutenprint), Python $(python3 -V | cut -d" " -f2), Pillow $(dpkg-query -W -f="\${Version}" python3-pil)"'
