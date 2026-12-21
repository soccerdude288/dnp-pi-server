#!/usr/bin/env bash
# A stand-in "Pi" on this Mac: a 1 GB arm64 Debian 12 VM (QEMU + Apple's hypervisor) with the real
# DNP printer passed through over USB, so the whole stack can be tried before the Pi is ready.
#
#   vm/run.sh start     create on first run, then boot (prints how to reach it)
#   vm/run.sh ssh       shell on the VM
#   vm/run.sh install   copy this checkout in and run install.sh (DNP_SIM=1: no config.txt/fstab steps)
#   vm/run.sh stop
#   vm/run.sh destroy   delete the VM disk (the downloaded image stays in vm/.cache)
#
# The booth app prints to ipp://<this Mac's IP>:8631/printers/dnp (8631 because macOS uses 631).
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"; ROOT="$(cd .. && pwd)"
STATE="$HERE/.state"; CACHE="$HERE/.cache"
IMG="$CACHE/debian-12-generic-arm64.qcow2"
DISK="$STATE/disk.qcow2"; SEED="$STATE/seed.iso"; PID="$STATE/qemu.pid"
USB_VENDOR="${DNP_USB_VENDOR:-0x1343}"; USB_PRODUCT="${DNP_USB_PRODUCT:-0x0005}"   # DS-RX1HS
SSH_PORT=2222; IPP_PORT=8631
KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519.pub}"
ssh_vm() { ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=error -p $SSH_PORT pi@localhost "$@"; }
running() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }

create() {
  mkdir -p "$STATE" "$STATE/seed"
  [ -f "$IMG" ] || curl -fL -o "$IMG" https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-generic-arm64.qcow2
  qemu-img create -q -f qcow2 -F qcow2 -b "$IMG" "$DISK" 8G
  cat > "$STATE/seed/meta-data" <<EOF
instance-id: dnp-pi-vm
local-hostname: dnp-pi
EOF
  cat > "$STATE/seed/user-data" <<EOF
#cloud-config
users:
  - name: pi
    groups: [sudo]
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys: ["$(cat "$KEY")"]
EOF
  rm -f "$SEED"
  hdiutil makehybrid -quiet -o "$SEED" -iso -joliet -default-volume-name cidata "$STATE/seed"
}

start() {
  running && { echo "Already running."; return; }
  [ -f "$DISK" ] || create
  local usb=()
  if ioreg -p IOUSB -l -w0 | grep -q "\"idVendor\" = $((USB_VENDOR))"; then
    usb=(-device usb-host,vendorid=$USB_VENDOR,productid=$USB_PRODUCT)
  else
    echo "Printer not found on this Mac's USB; booting without it (plug it in, then: vm/run.sh restart)."
  fi
  qemu-system-aarch64 -machine virt -accel hvf -cpu host -smp 4 -m 1024 \
    -bios "$(brew --prefix qemu)/share/qemu/edk2-aarch64-code.fd" \
    -drive if=virtio,file="$DISK" -drive if=virtio,format=raw,readonly=on,file="$SEED" \
    -netdev user,id=n0,hostfwd=tcp:127.0.0.1:$SSH_PORT-:22,hostfwd=tcp:0.0.0.0:$IPP_PORT-:631 \
    -device virtio-net-pci,netdev=n0 \
    -device qemu-xhci "${usb[@]}" \
    -display none -serial file:"$STATE/serial.log" -pidfile "$PID" \
    > "$STATE/qemu.log" 2>&1 &   # not -daemonize: QEMU's fork crashes on macOS
  sleep 2; running || { cat "$STATE/qemu.log"; exit 1; }
  printf 'Booting'
  for _ in $(seq 1 90); do ssh_vm -o ConnectTimeout=2 true 2>/dev/null && break; printf .; sleep 2; done; echo
  ssh_vm true || { echo "No SSH yet; see $STATE/serial.log"; exit 1; }
  local ip; ip="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo '<mac-ip>')"
  ssh_vm "dpkg -s avahi-utils >/dev/null 2>&1" && advertise
  echo "Up.  vm/run.sh ssh      Booth app: ipp://$ip:$IPP_PORT/printers/dnp      CUPS: http://127.0.0.1:$IPP_PORT"
}

# The VM's own Bonjour announcement leaks onto the LAN through QEMU's NAT but points at its private
# 10.0.2.15, so the iPad finds a printer it can't reach. Silence it and announce from the Mac instead,
# pointing at this Mac's address and port 8631, with CUPS's AirPrint TXT record.
advertise() {
  unadvertise
  ssh_vm 'sudo systemctl stop avahi-daemon.socket avahi-daemon.service' 2>/dev/null || true
  local ip; ip="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1)"
  local txt; txt="$(ssh_vm 'timeout 5 avahi-browse -rpt _ipp._tcp 2>/dev/null' | grep -m1 '^=.*;IPv4;dnp' | cut -d';' -f10- | tr -d '"' | sed 's/ \([a-zA-Z-]*=\)/\n\1/g')" || true
  [ -n "$txt" ] || txt="$(printf '%s\n' txtvers=1 qtotal=1 rp=printers/dnp 'ty=Dai Nippon Printing DSRX1 - CUPS+Gutenprint v5.3.4' \
    'pdl=application/pdf,image/jpeg,image/png,image/pwg-raster,image/urf' URF=V1.4,CP1,W8,PQ4-5,SRGB24,RS300,FN3 Color=T Copies=T)"
  txt="$(echo "$txt" | grep -v -E '^(adminurl|TLS)=')"
  local args=(); while IFS= read -r l; do [ -n "$l" ] && args+=("$l"); done <<< "$txt"
  nohup dns-sd -P "dnp @ dnp-pi" _ipp._tcp,_universal,_print local $IPP_PORT dnp-pi-vm.local "$ip" "${args[@]}" \
    > "$STATE/dns-sd.log" 2>&1 &
  echo "Announcing 'dnp @ dnp-pi' on the LAN at dnp-pi-vm.local ($ip:$IPP_PORT)"
}
unadvertise() { pkill -f '^dns-sd -P dnp @ dnp-pi ' 2>/dev/null || true; }

stop() {
  unadvertise
  running || { echo "Not running."; return; }
  ssh_vm sudo poweroff 2>/dev/null || true
  for _ in $(seq 1 20); do running || break; sleep 1; done
  running && kill "$(cat "$PID")"; rm -f "$PID"; echo "Stopped."
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  ssh) shift; ssh_vm "$@" ;;
  install)
    tar -C "$ROOT" --exclude=.git --exclude=sim-results --exclude=vm -cf - . | ssh_vm 'rm -rf dnp-pi-server && mkdir dnp-pi-server && tar -C dnp-pi-server -xf -'
    ssh_vm 'cd dnp-pi-server && sudo DNP_SIM=1 ./install.sh'
    # No LCD in the VM: the screen goes to /run/dnp/screen.png (vm/run.sh screen copies it here).
    ssh_vm 'sudo bash -s' <<'EOF'
install -d /etc/dnp /etc/systemd/system/dnp-ui.service.d
[ -f /etc/dnp/dnp-ui.json ] || echo '{"touch": {"swap_xy": false, "x0": 0, "x1": 480, "y0": 0, "y1": 320}}' > /etc/dnp/dnp-ui.json
printf '[Service]\nEnvironment=DNP_FB_PNG=/run/dnp/screen.png DNP_TOUCH_FIFO=/run/dnp/touch.fifo\nEnvironment=DNP_STATE_JSON=/run/dnp/ui-state.json DNP_UI_CONFIG=/etc/dnp/dnp-ui.json\n' \
  > /etc/systemd/system/dnp-ui.service.d/vm.conf
systemctl daemon-reload; systemctl restart dnp-ui; systemctl enable --now dnp-heal.timer >/dev/null
sleep 3; systemctl is-active cups dnp-ui dnp-heal.timer; lpstat -v
EOF
    ;;
  advertise) advertise ;;
  screen) ssh_vm 'cat /run/dnp/screen.png' > "$STATE/screen.png" && echo "$STATE/screen.png" ;;
  destroy) stop || true; rm -rf "$STATE"; echo "VM deleted." ;;
  *) sed -n 2,12p "$0"; exit 1 ;;
esac
