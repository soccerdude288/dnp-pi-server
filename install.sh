#!/usr/bin/env bash
# Turns a fresh Raspberry Pi OS Lite install (Pi 3B+ or newer) into the booth's DNP print server:
#   - CUPS + Gutenprint, one shared IPP/AirPrint queue "dnp" (what the booth app expects)
#   - the 3.5" SPI touchscreen (ILI9486 + XPT2046) and the status UI on it
#   - self-healing: systemd restarts, hardware watchdog, queue auto-repair, printer hot-swap
#   - power-pull safety: volatile logs, read-only boot partition, ready for `dnp-maint lock`
#
#   sudo ./install.sh                          run once at home, with internet
#   ROTATE=270 sudo -E ./install.sh            screen mounted the other way up
#   PI_HOSTNAME=dnp-pi2 sudo -E ./install.sh   second kit
#
#   DNP_SIM=1 sudo -E ./install.sh             test container (sim/): skip the Pi-only hardware steps
#
# Safe to run again. Reboot afterwards.
set -euo pipefail
SIM="${DNP_SIM:-0}"

QUEUE="${DNP_QUEUE:-dnp}"
PI_HOSTNAME="${PI_HOSTNAME:-dnp-pi}"
ROTATE="${ROTATE:-90}"
# 16 MHz left this panel white on the first hardware test (2026-11-19); 12 MHz works.
LCD_SPEED="${LCD_SPEED:-12000000}"
HERE="$(cd "$(dirname "$0")" && pwd)"
BOOT=/boot/firmware; [ -d "$BOOT" ] || BOOT=/boot

say() { printf '\n==> %s\n' "$*"; }
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo $0" >&2; exit 1; }
if [ "$(findmnt -n -o FSTYPE /)" = "overlay" ]; then
  echo "The SD card is locked (read-only). Run 'sudo dnp-maint unlock', then run this again." >&2
  exit 1
fi
[ "$SIM" = 1 ] || mount -o remount,rw "$BOOT"

say "Installing packages (CUPS, Gutenprint, Python UI libraries)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq cups cups-ipp-utils printer-driver-gutenprint avahi-daemon \
  python3-pil python3-numpy python3-evdev python3-cups fonts-dejavu-core
# raspi-config installs this when the SD card is locked; get it now while there's internet.
apt-get install -y -qq overlayroot >/dev/null 2>&1 || echo "    (overlayroot not available; 'dnp-maint lock' will fetch it)"
gp="$(dpkg-query -W -f='${Version}' printer-driver-gutenprint)"
echo "    Gutenprint $gp"

say "Hostname: $PI_HOSTNAME (the booth app prints to ipp://$PI_HOSTNAME.local:631/printers/$QUEUE)"
if [ "$(hostname)" != "$PI_HOSTNAME" ]; then
  hostnamectl set-hostname "$PI_HOSTNAME"
  sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$PI_HOSTNAME/" /etc/hosts
fi

say "Installing the screen, queue and heal services"
install -d /opt/dnp-pi-server
install -m 755 "$HERE/ui/dnp_ui.py" /opt/dnp-pi-server/dnp_ui.py
install -m 755 "$HERE/bin/dnp-queue" "$HERE/bin/dnp-heal" "$HERE/bin/dnp-maint" "$HERE/bin/dnp-boot-anim" /usr/local/bin/
install -m 644 "$HERE"/systemd/*.service "$HERE"/systemd/*.timer /etc/systemd/system/
install -m 644 "$HERE/etc/99-dnp-printer.rules" /etc/udev/rules.d/

if [ "$SIM" = 1 ]; then say "Simulator: skipping config.txt"; else
say "Display and hardware ($BOOT/config.txt)"
cfg="$BOOT/config.txt"
sed -i '/^# >>> dnp-pi-server/,/^# <<< dnp-pi-server/d' "$cfg"
cat >> "$cfg" <<EOF
# >>> dnp-pi-server (managed by install.sh; edit there)
[all]
dtparam=spi=on
# Generic 3.5" RPi LCD (A): ILI9486 display + XPT2046/ADS7846 touch, DC=GPIO24 RST=GPIO25 PENIRQ=GPIO17.
dtoverlay=piscreen,speed=$LCD_SPEED,rotate=$ROTATE
dtparam=watchdog=on
dtparam=audio=off
dtoverlay=disable-bt
# <<< dnp-pi-server
EOF

# Keep the Linux text console off the LCD. Otherwise boot messages and the tty1 login prompt draw
# over the status UI on the same framebuffer. fbcon=map:9 points the console at a framebuffer that
# doesn't exist, so it never claims fb0; the serial console stays.
cmd="$BOOT/cmdline.txt"
sed -i -E 's/ ?console=tty1//; s/ ?fbcon=[^ ]*//g; s/ ?vt\.global_cursor_default=[^ ]*//g' "$cmd"
sed -i -E '1s/$/ fbcon=map:9 vt.global_cursor_default=0/' "$cmd"

say "Boot splash (drawn from the initramfs as soon as the LCD driver loads)"
case "$ROTATE" in 90|270) dims=480x320 ;; *) dims=320x480 ;; esac
# splash.raw for the initramfs, plus the countdown strips dnp-boot-anim redraws until the UI starts.
python3 /opt/dnp-pi-server/dnp_ui.py --boot-frames /opt/dnp-pi-server "$dims"
systemctl enable dnp-boot-anim.service >/dev/null
install -m 755 "$HERE/etc/initramfs-tools/hooks/dnp-splash" /etc/initramfs-tools/hooks/
install -m 755 "$HERE/etc/initramfs-tools/scripts/init-premount/dnp-splash" \
  /etc/initramfs-tools/scripts/init-premount/
update-initramfs -u -k all >/dev/null
# Read the whole listing (no grep -q): stopping early kills unzstd and pipefail reports a failure.
lsinitramfs "/boot/initrd.img-$(uname -r)" | grep dnp-splash.raw >/dev/null \
  && echo "    splash is in the initramfs" || echo "    WARNING: splash missing from the initramfs" >&2
fi
systemctl disable --now getty@tty1.service 2>/dev/null || true

say "CUPS: share the queue, keep job history (the app reads finished jobs), small logs"
cupsd=/etc/cups/cupsd.conf
set_directive() {  # set_directive Name Value: replace a top-level directive or add it
  if grep -q -E "^$1( |$)" "$cupsd"; then sed -i -E "s|^$1( .*)?$|$1 $2|" "$cupsd"; else sed -i "1i $1 $2" "$cupsd"; fi
}
set_directive LogLevel warn
set_directive MaxLogSize 1m
set_directive MaxJobs 300
set_directive PreserveJobHistory Yes
set_directive PreserveJobFiles No
# A job sent while the printer is off gets "retry later" from Gutenprint. Retry every 10 s (not the
# default 5 min, longer than the booth app waits) and keep trying for an hour instead of 5 attempts.
set_directive JobRetryInterval 10
set_directive JobRetryLimit 360
# Gutenprint's DNP driver normally waits for each print to come out before CUPS sends the next, so
# the printer sits idle during every hand-off. FAST_RETURN lets the next job stream into the printer's
# second buffer while the current one prints. A fault after the hand-off then isn't reported against
# the job, so the screen asks the printer for its status directly whenever the queue is idle.
grep -q '^SetEnv FAST_RETURN ' "$cupsd" || sed -i '1i SetEnv FAST_RETURN 1' "$cupsd"
# CUPS asks colord for a colour profile at the start of every job. On a headless install colord
# can't take its D-Bus name and exits, so each job stalled 25 s waiting for it. Gutenprint does
# its own colour for the DNP; masking colord makes the lookup fail instantly instead.
systemctl mask --now colord.service >/dev/null 2>&1 || true
systemctl enable --now cups avahi-daemon >/dev/null
cupsctl --share-printers --remote-any WebInterface=yes
if [ -n "${SUDO_USER:-}" ]; then usermod -aG lpadmin "$SUDO_USER"; fi
for svc in cups avahi-daemon; do
  install -d "/etc/systemd/system/$svc.service.d"
  printf '[Unit]\nStartLimitIntervalSec=0\n\n[Service]\nRestart=always\nRestartSec=3\n' \
    > "/etc/systemd/system/$svc.service.d/dnp-restart.conf"
done

say "Self-healing and power-pull safety"
# Hardware watchdog: if the whole system hangs for 15 s, the Pi reboots itself.
install -d /etc/systemd/system.conf.d
printf '[Manager]\nRuntimeWatchdogSec=15\nRebootWatchdogSec=2min\n' > /etc/systemd/system.conf.d/dnp-watchdog.conf
# Logs live in RAM: no SD writes during an event.
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nStorage=volatile\nRuntimeMaxUse=16M\n' > /etc/systemd/journald.conf.d/dnp.conf
# Wi-Fi power saving is the usual cause of a Pi dropping off the network.
if [ -d /etc/NetworkManager/conf.d ]; then
  printf '[connection]\nwifi.powersave = 2\n' > /etc/NetworkManager/conf.d/dnp-wifi-powersave.conf
  # Never stop retrying a known network (default gives up after 4 tries).
  nmcli -t -f NAME con show 2>/dev/null | grep -v '^lo$' | while IFS= read -r c; do
    nmcli con mod "$c" connection.autoconnect yes connection.autoconnect-retries 0 2>/dev/null || true
  done
fi
# Nothing that writes to the SD card or eats RAM in the background.
for unit in dphys-swapfile hciuart bluetooth ModemManager triggerhappy \
            apt-daily.timer apt-daily-upgrade.timer man-db.timer; do
  systemctl disable --now "$unit" >/dev/null 2>&1 || true
done

say "Enabling services"
systemctl daemon-reload
udevadm control --reload-rules 2>/dev/null || echo "    (udev not running; the printer rule loads at next boot)"
systemctl enable dnp-ui.service dnp-queue.service dnp-heal.timer >/dev/null
systemctl restart cups

say "Setting up the print queue"
if /usr/local/bin/dnp-queue && lpstat -p "$QUEUE" >/dev/null 2>&1; then
  lpstat -p "$QUEUE"
  if command -v ipptool >/dev/null; then
    attrs="$(ipptool -tv "ipp://localhost:631/printers/$QUEUE" get-printer-attributes.test 2>/dev/null || true)"
    echo "$attrs" | grep -q -i 'urf-supported' \
      && echo "    AirPrint: URF advertised, iPads should see the printer in the share sheet." \
      || echo "    AirPrint: no urf-supported attribute. Use the booth app's IPP setting (it doesn't need AirPrint)."
    echo "$attrs" | grep -q 'w288h432-div2' && echo "    2x6 strips: w288h432-div2 offered." \
      || echo "    2x6 strips: w288h432-div2 NOT offered by this driver."
  fi
else
  echo "    No DNP printer found yet. That's fine: plug it in and switch it on, and the queue sets itself up."
fi

if [ "$SIM" = 1 ]; then say "Simulator: skipping read-only boot partition"; else
say "Boot partition read-only"
if ! grep -E "[[:space:]]$BOOT[[:space:]]" /etc/fstab | grep -q -E '[[:space:],]ro[,[:space:]]'; then
  sed -i -E "s|^([^#][^[:space:]]*[[:space:]]+$BOOT[[:space:]]+[^[:space:]]+[[:space:]]+)([^[:space:]]+)|\1\2,ro|" /etc/fstab
fi
grep -E "[[:space:]]$BOOT[[:space:]]" /etc/fstab
fi
sync

cat <<EOF

Done. Next:
  1. sudo reboot
  2. The screen asks you to tap four crosses (touch calibration).
  3. Print a test: MENU > TEST PRINT on the screen, or the booth app's Test connection.
     Booth app printer address: ipp://$PI_HOSTNAME.local:631/printers/$QUEUE
     CUPS web page:             http://$PI_HOSTNAME.local:631
  4. When it all works:  sudo dnp-maint lock    (SD card read-only)
EOF
