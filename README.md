# DNP print server (Raspberry Pi 3B+)

A Raspberry Pi that sits between a photo booth iPad and a DNP dye-sub photo printer. It runs CUPS and Gutenprint and
shares one queue, `dnp`, over IPP and AirPrint. A status screen on the 3.5" touchscreen shows what the
printer is doing. It is built to run with no keyboard, to fix itself, and to survive having its
plug pulled at the end of the night.

![Six screens from the touchscreen: ready, printing, out of paper, menu, printer info and starting up](docs/screens.png)

*The touchscreen, drawn by the UI code with sample data.*

I built it for my own iPad photo booth app ("the booth app" below), which prints to
`ipp://dnp-pi.local:631/printers/dnp`. Any app that prints over IPP or AirPrint can use the same queue.

This is an independent project, not affiliated with or endorsed by DNP.

```
iPad (booth app) ──Wi-Fi──> travel router <──Ethernet/Wi-Fi── Pi 3B+ ──USB──> DNP printer
                                                              └─ 3.5" touchscreen: status + controls
```

## What's in here

| Path | What it does |
|---|---|
| `install.sh` | Sets up a fresh Pi OS Lite once, at home with internet. Safe to run again. |
| `ui/dnp_ui.py` | The touchscreen UI. Pillow draws straight to the LCD framebuffer and evdev reads touch. It doesn't use X, SDL or a browser, and needs about 40 MB of RAM. |
| `bin/dnp-queue` | Points the `dnp` queue at whichever DNP is plugged in. Runs at boot and on every USB plug-in, so a backup printer just works. |
| `bin/dnp-heal` | Runs every 20 s. Restarts CUPS if it hangs, and re-enables a stopped or rejecting queue unless you paused it on the screen. |
| `bin/dnp-boot-anim` | Keeps the boot splash's countdown and progress bar moving until the UI starts. |
| `bin/dnp-maint` | `status`, `lock`, `unlock`, `update`, `calibrate`, `logs`. |
| `sim/` | A mock printer and end-to-end tests, so everything but the hardware can be tested without it. |
| `vm/run.sh` | Runs the server in a VM on a Mac, with a real printer over USB. |
| `tools/` | A 4x6 test image that shows how much the printer trims from each edge. |
| `systemd/`, `etc/` | Services, the 20 s timer, and the udev rule for DNP USB vendors `1343` (DS-RX1HS) and `1452`. |

## Self-healing, layer by layer

- **The screen** is a systemd service (`Restart=always`). It pings the systemd watchdog, so if it freezes for 30 s it gets killed and restarted.
- **CUPS and Avahi** have `Restart=always` with no limit on restarts. `dnp-heal` also restarts CUPS if it stops answering.
- **The queue** uses `retry-current-job`, so a printer that is off or jammed holds the job instead of dropping it. `dnp-heal` re-enables the queue if CUPS stops it.
- **Printer swap:** plug in another DNP printer and the queue repoints at its serial number within seconds. Swapping between a DS40 and a DS-RX1HS also switches the driver.
- **The whole Pi:** the hardware watchdog reboots it if the kernel or systemd hangs for 15 s.
- **Network:** Wi-Fi power saving is off, and NetworkManager retries known networks forever.
- **Power pull:** after `dnp-maint lock` the root filesystem is a RAM overlay, so nothing writes to the SD card. The boot partition stays read-only, and logs are kept in RAM.

## Setup (once, at home)

### 1. Flash the card

In **Raspberry Pi Imager**: device **Raspberry Pi 3**, OS **Raspberry Pi OS (other) → Raspberry Pi OS Lite
(64-bit)**. 32-bit also works and uses a little less RAM. Then in **Edit settings**:

- Hostname: **`dnp-pi`**
- Username and password: your choice (examples below use `pi`)
- Wi-Fi: the **travel router's** SSID and password, country US. Ethernet to the router is more reliable if you can run a cable.
- Services: **enable SSH**

### 2. Travel router

- Give the Pi a **DHCP reservation**. Its IP shows in the screen's header bar.
- Turn **client/AP isolation off**, or the iPad can't see the Pi.
- Use a private, password-protected network. Anyone on it can print and see the queue.
- The Pi only needs internet during this setup (the router's WAN, or a phone hotspot).

### 3. Install

Attach the touchscreen to the GPIO header, plug the printer into a Pi USB port, switch the printer on and boot the Pi.

```sh
scp -r dnp-pi-server pi@dnp-pi.local:
ssh pi@dnp-pi.local
cd dnp-pi-server && sudo ./install.sh
sudo reboot
```

If the screen looks upside down, run `ROTATE=270 sudo -E ./install.sh` and reboot.

### 4. First boot

1. The screen shows **TOUCH SETUP**. Tap the four crosses with the stylus. The calibration is saved to `/boot/firmware/dnp-ui.json`.
2. The screen should go green with **READY**. Tap **MENU → TEST PRINT** (tap twice to confirm).
3. Point your app at `ipp://dnp-pi.local:631/printers/dnp`.
4. When everything works, lock the SD card:
   ```sh
   sudo dnp-maint lock      # reboots read-only; after this, nothing writes to the card
   ```

## At an event

Power up the **router, then the Pi**, **then the printer**. The screen is white for the first few seconds
(the LCD isn't set up yet), then shows **STARTING UP** with a countdown and a progress bar, then a live checklist (System, Print service,
Network, Printer) that ticks off as each comes up, then the normal status screen after about 30 s. The order
only matters for speed; any order recovers.

**Reading the screen:**

| Big panel | Meaning / what to do |
|---|---|
| 🟢 **READY** | Waiting for the booth. |
| 🔵 **PRINTING** | Shows which job is printing. |
| 🟠 **PAUSED** | You paused it. New jobs wait. Tap **RESUME**. |
| 🔴 **PRINTER OFF** | No DNP on USB. Check the power switch and the cable. |
| 🔴 **OUT OF PAPER / RIBBON OUT / PAPER JAM / DOOR OPEN** | Fix it at the printer. The held job prints afterwards. |
| 🔴 **STOPPED** | CUPS stopped the queue. It is re-enabled automatically within 20 s. If it keeps happening, check the printer. |
| 🔴 **SERVER DOWN** | CUPS crashed. It restarts by itself. |

- **Prints left** comes from the printer through Gutenprint: "N native prints remaining". It turns amber at 50 or fewer. It shows "—" until the printer has reported, which happens after the first print or when the Pi asks while the printer is idle.
- **Printed** counts sheets since power-on.
- **Header pills:** `LAN`/`WiFi -55` means OK. `NO ROUTER` means there's no reply from the router. `NO NETWORK` means the Pi has no IP. `LOW POWER` means under-voltage: use a proper 5 V / 2.5 A supply, because a weak supply is the top cause of flaky Pis.

**Buttons:** red and amber buttons need a second tap within 4 s, so a stray stylus tap can't cancel anything.

- Main screen: **CANCEL JOB** (the one printing), **PAUSE/RESUME**, **MENU**.
- Menu: **RETRY PRINTER**, **CLEAR QUEUE**, **TEST PRINT**, **CALIBRATE TOUCH**, **REBOOT**, **SHUT DOWN**, **INFO** (printer, media and network details). The menu also shows uptime, CPU temperature and whether the SD card is locked.
- If touch is ever misaligned, **hold anywhere for 6 seconds** to recalibrate.

**End of the night:** tap **SHUT DOWN**, or just pull the plug. Pulling the plug is only meant for a locked card (see [Status](#status)).

## Maintenance

```sh
sudo dnp-maint status      # SD lock, queue, printer, power, temperature
sudo dnp-maint unlock      # reboot writable, e.g. to update or change config
sudo dnp-maint update      # apt full-upgrade (when unlocked)
sudo dnp-maint lock        # back to read-only
sudo dnp-maint logs        # screen, queue, heal and CUPS logs since boot
sudo dnp-maint calibrate   # redo touch calibration
```

While the card is locked, any change (including `lpadmin` options) disappears on reboot. Unlock first,
change the setting, then lock again. The CUPS web page is at `http://dnp-pi.local:631`.

## Troubleshooting

| Problem | Fix |
|---|---|
| Screen shows **boot logs / a login prompt** over the UI | The text console is on the LCD. `install.sh` now sets `fbcon=map:9` in `cmdline.txt` and disables `getty@tty1`; re-run it. |
| Screen stays **white** after install | The overlay doesn't match the panel. 12 MHz (now the default) fixed it on my panel; try `LCD_SPEED=8000000 sudo -E ./install.sh`. Some clones need the vendor `waveshare35a` overlay: copy only the `.dtbo` into `/boot/firmware/overlays/` and swap it in for `piscreen` in `config.txt`. Don't run the vendor's LCD-show script. |
| Screen works, **touch doesn't** (`NO TOUCH` pill) | `ls /dev/input/` should list an event device, and `dmesg \| grep -i ads7846` should show the touch chip. |
| `.local` doesn't resolve on the iPad | Use the IP address shown in the header. Reserve it on the router. |
| iPad share sheet doesn't list the printer | AirPrint needs `urf-supported`. `install.sh` says whether the queue advertises it. Apps that print straight to the IPP address don't need AirPrint. |
| Prints crop wrongly | `lpoptions -p dnp -l \| grep PageSize` should show `*w288h432`. |
| Wrong driver (colors off, sizes missing) | `lpoptions -p dnp \| grep -o "printer-make-and-model=[^ ]*"` should name the printer on USB (DS40 or DS-RX1HS). `dnp-queue` checks this at boot and rebuilds the queue with the right driver. `DNP_PRINTER=ds40` or `rx1` forces one. |
| iPad shows "105 x 162.6 mm" sizes, or white bands on photos | `dnp-queue` trims the PPD to 4x6 and the 2x6 strip sheet and resizes them to exact borderless inches, so AirPrint offers "4 x 6 in" and iOS fills the page. `DNP_KEEP_SIZES` can add others, such as 6x8. Check: `ipptool -tv ipp://localhost/printers/dnp get-printer-attributes.test \| grep media-supported` shows `na_index-4x6_4x6in`. The iPad caches sizes: force-quit Photos or restart it. |

## Tests

`sim/run_tests.py` runs 17 end-to-end tests against a mock printer: printing over the network, pausing,
jams, empty paper, a swapped printer, a killed CUPS, a frozen screen, touch calibration and a reboot.
It needs a Linux machine with [Incus](https://linuxcontainers.org/incus/) and `ipptool`.

```sh
sim/make-container.sh dnp-pi debian/12   # replaces any container with this name
python3 sim/run_tests.py dnp-pi
```

`python3 ui/dnp_ui.py --screenshots DIR` draws every screen to PNG files, with only Pillow installed.

## Status

Developed with a Pi 3B+, a generic 3.5" ILI9486 touchscreen, and used with a DS-RX1HS and a DS40.
`bin/dnp-queue` picks Gutenprint's driver for whichever of the two is plugged in. Any other DNP printer gets
the DS40 driver and is untested. Still to confirm on the hardware:

- [ ] `dnp-maint lock` on both Bookworm and Trixie.
- [ ] Pulling the power mid-print, repeatedly, with a clean boot each time.

## License

[MIT](LICENSE)
