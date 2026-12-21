#!/usr/bin/env python3
"""Touchscreen status panel for the DNP print server (Raspberry Pi + 3.5" SPI LCD).

Draws with Pillow straight into the LCD's framebuffer and reads the resistive touch
panel with evdev: no X, no SDL, no browser, about 40 MB of RAM. Runs as root under
systemd (dnp-ui.service), which restarts it if it exits or stops answering the watchdog.

    dnp_ui.py                      run on the Pi
    dnp_ui.py --screenshots DIR    render sample screens to PNGs (no Pi, CUPS or touch needed)
"""
from __future__ import annotations

import glob
import json
import logging
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

try:
    import cups  # python3-cups
except ImportError:  # screenshot mode on a laptop
    cups = None

log = logging.getLogger("dnp-ui")

QUEUE = os.environ.get("DNP_QUEUE", "dnp")
BOOT_DIR = "/boot/firmware" if os.path.isdir("/boot/firmware") else "/boot"
CONFIG_PATH = os.environ.get("DNP_UI_CONFIG", f"{BOOT_DIR}/dnp-ui.json")
RUN_DIR = "/run/dnp"
PAUSE_FLAG = f"{RUN_DIR}/paused"          # dnp-heal leaves a paused queue alone while this exists
BASELINE_FILE = f"{RUN_DIR}/baseline-job-id"
LEVELS_IDS_FILE = f"{RUN_DIR}/levels-job-ids"   # so a UI restart still leaves them out of PRINTED
LEVELS_JOB = "dnp-ui-levels"               # CUPS command job that asks the backend for media levels
DNP_USB_VENDORS = {"1343", "1452"}        # Dai Nippon Printing (DS-RX1/DS40/DS80 use 1343; DS620/DS820/QW410 1452)
LOW_MEDIA = 50
LONG_PRESS_S = 6.0                         # hold anywhere this long to recalibrate touch
MENU_TIMEOUT_S = 30.0

W, H = 480, 320
BG = (12, 14, 18)
PANEL = (30, 34, 42)
TEXT = (243, 244, 246)
DIM = (150, 157, 170)
GREEN = (21, 150, 70)
RED = (205, 35, 35)
AMBER = (214, 125, 8)
BLUE = (37, 99, 215)
GREY = (70, 78, 92)
BOOT = (58, 64, 120)       # "starting up": calm indigo, so it isn't mistaken for an error or for printing
BOOT_HI = (140, 150, 230)
TYPICAL_BOOT_S = 30        # power-on to READY, measured on the 3B+ (2026-11-19)
BOOT_GRACE_S = 120         # while the Pi has been up less than this, "not ready yet" is booting, not a fault

# --------------------------------------------------------------------------- fonts / drawing

_FONT_FILES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
]
_fonts: dict[int, ImageFont.ImageFont] = {}


def font(size: int):
    if size not in _fonts:
        for path in _FONT_FILES:
            if os.path.exists(path):
                _fonts[size] = ImageFont.truetype(path, size)
                break
        else:
            _fonts[size] = ImageFont.load_default(size)
    return _fonts[size]


def fit(text: str, max_w: int, sizes=(56, 48, 40, 34, 28, 24, 20, 17, 15, 13)):
    for size in sizes:
        if font(size).getlength(text) <= max_w:
            return font(size)
    return font(sizes[-1])


def ellipsize(text: str, f, max_w: int) -> str:
    if f.getlength(text) <= max_w:
        return text
    while text and f.getlength(text + "…") > max_w:
        text = text[:-1]
    return text + "…"


def centered(d: ImageDraw.ImageDraw, box, text, f, fill=TEXT):
    x0, y0, x1, y1 = box
    d.text(((x0 + x1) / 2, (y0 + y1) / 2), text, font=f, fill=fill, anchor="mm")


def shade(color, k=0.55):
    return tuple(int(c * k) for c in color)


# --------------------------------------------------------------------------- system helpers


def run(cmd, timeout=5) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def sd_notify(msg: str):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass


def as_list(v) -> list:
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


MOCK_DIR = os.environ.get("DNP_MOCK_DIR")      # simulator only: the mock printer's state directory


def printer_on_usb() -> bool:
    if MOCK_DIR:
        return os.path.exists(f"{MOCK_DIR}/connected")
    for dev in glob.glob("/sys/bus/usb/devices/*"):
        try:
            if open(f"{dev}/idVendor").read().strip() in DNP_USB_VENDORS:
                return True
            if "dai nippon" in open(f"{dev}/manufacturer").read().lower():
                return True
        except OSError:
            continue
    return False


def network_info() -> dict:
    info = {"host": socket.gethostname(), "ip": "", "iface": "", "gw_ok": False, "signal": None}
    route = run(["ip", "-4", "route", "show", "default"]).split()
    gw = route[route.index("via") + 1] if "via" in route else ""
    gw_dev = route[route.index("dev") + 1] if "dev" in route else ""
    for line in run(["ip", "-4", "-o", "addr", "show", "scope", "global"]).splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "inet":
            iface, ip = parts[1], parts[3].split("/")[0]
            if not info["ip"] or iface == gw_dev:
                info["ip"], info["iface"] = ip, iface
    if info["iface"].startswith("wl"):
        try:
            for line in open("/proc/net/wireless").read().splitlines()[2:]:
                f = line.split()
                if f[0].rstrip(":") == info["iface"]:
                    info["signal"] = int(float(f[3]))
        except (OSError, IndexError, ValueError):
            pass
    if gw:
        info["gw_ok"] = subprocess.call(["ping", "-c1", "-W1", gw], stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL) == 0
    return info


def power_info() -> tuple[str, float | None]:
    warn = ""
    m = re.search(r"throttled=(0x[0-9a-fA-F]+)", run(["vcgencmd", "get_throttled"]))
    if m:
        bits = int(m.group(1), 16)
        if bits & 0x1:
            warn = "LOW POWER"
        elif bits & 0x10000:
            warn = "POWER DIPPED"
    try:
        temp = int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
    except (OSError, ValueError):
        temp = None
    return warn, temp


def root_locked() -> bool:
    try:
        for line in open("/proc/mounts"):
            dev, mnt, fstype = line.split()[:3]
            if mnt == "/":
                return fstype == "overlay"
    except OSError:
        pass
    return False


def uptime_text() -> str:
    try:
        secs = int(float(open("/proc/uptime").read().split()[0]))
    except (OSError, ValueError):
        return "?"
    h, m = divmod(secs // 60, 60)
    return f"{h}h{m:02d}" if h else f"{m} min"


# --------------------------------------------------------------------------- config (touch calibration)


def load_config() -> dict:
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _mount_opts(path: str) -> list[str] | None:
    try:
        for line in open("/proc/mounts"):
            parts = line.split()
            if parts[1] == path:
                return parts[3].split(",")
    except OSError:
        pass
    return None


def save_config(cfg: dict):
    """Write the config to the boot partition, which is normally mounted read-only."""
    opts = _mount_opts(BOOT_DIR)
    remount = opts is not None and "ro" in opts
    if remount:
        subprocess.call(["mount", "-o", "remount,rw", BOOT_DIR])
    try:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_PATH)
        os.sync()
    finally:
        if remount:
            subprocess.call(["mount", "-o", "remount,ro", BOOT_DIR])


# --------------------------------------------------------------------------- status


@dataclass
class Snapshot:
    cups_ok: bool = False
    queue_ok: bool = False
    usb: bool = False
    state: int = 0                      # IPP printer-state: 3 idle, 4 processing, 5 stopped
    message: str = ""
    reasons: list = field(default_factory=list)
    accepting: bool = True
    paused: bool = False
    prints_left: int | None = None
    left_is_percent: bool = False
    queued: int = 0
    current_job: str = ""
    printed: int = 0
    net: dict = field(default_factory=dict)
    power_warn: str = ""
    temp: float | None = None
    hw_code: int | None = None          # the printer's own status code (Gutenprint backend -s), None if unknown
    hw_status: str = ""
    hw_media: str = ""
    printer_info: dict = field(default_factory=dict)   # model, serial, firmware, counters (INFO page)


def active_reasons(s: Snapshot) -> list[str]:
    return [r for r in s.reasons if r != "none" and not r.endswith("-report")
            and not r.startswith("org.gutenprint.") and r != "paused"]


def headline(s: Snapshot) -> tuple[str, str, tuple]:
    if not s.cups_ok:
        return "SERVER DOWN", "Print service is restarting…", RED
    if not s.usb:
        return "PRINTER OFF", "Switch the DNP on and check its USB cable", RED
    if not s.queue_ok:
        return "SETTING UP", "Creating the print queue…", AMBER
    if s.paused:
        return "PAUSED", "The booth can't print. Tap RESUME.", AMBER
    if s.hw_code is not None and s.hw_code >= 1000:
        title, hint = HW_FAULTS.get(s.hw_code, ("PRINTER ERROR", ""))
        return title, hint or s.hw_status, RED
    r = active_reasons(s)
    if s.hw_code is not None:
        # The printer just told us directly that it's fine. CUPS only updates its supply flags when a
        # job or level check runs, so a "media-empty" from before the roll was changed can linger.
        r = [x for x in r if not any(k in x for k in STALE_WHEN_HEALTHY)]
    has = lambda *keys: any(k in x for x in r for k in keys)  # noqa: E731
    if has("media-empty", "media-needed") or (s.prints_left == 0 and not s.left_is_percent):
        return "OUT OF PAPER", "Load a new media roll and ribbon", RED
    if has("marker-supply-empty", "marker-supply-needed"):
        return "RIBBON OUT", "Replace the ribbon", RED
    if has("media-jam"):
        return "PAPER JAM", "Open the printer and clear the jam", RED
    if has("door-open", "cover-open"):
        return "DOOR OPEN", "Close the printer door", RED
    if s.state == 5:
        return "STOPPED", s.message or "Retrying automatically…", RED
    if any(x.endswith("-error") for x in r):
        return "PRINTER ERROR", s.message or ", ".join(r), RED
    if not s.accepting:
        return "NOT ACCEPTING", "Tap MENU, then RETRY PRINTER", AMBER
    if s.state == 4:
        return "PRINTING", s.current_job or s.message or "", BLUE
    return "READY", "Waiting for the booth", GREEN


# CUPS reasons that the printer's own live status overrides (see headline()).
STALE_WHEN_HEALTHY = ("media-empty", "media-needed", "marker-supply", "media-jam", "door-open", "cover-open")


# DNP status codes as the Gutenprint backend reports them ("Printer Status: Ribbon Error (1400)").
# Below 1000 is normal (idle, printing, cooling, standby); 1000 and up needs a person.
HW_FAULTS = {
    1000: ("DOOR OPEN", "Close the printer door"),
    1010: ("SCRAP BOX", "Put the scrap box back in"),
    1100: ("OUT OF PAPER", "Load a new paper roll and ribbon"),
    1200: ("RIBBON OUT", "Load a new ribbon and paper roll"),
    1300: ("PAPER JAM", "Open the printer, clear the paper, close it"),
    1400: ("RIBBON ERROR", "Ribbon torn or loose: reload it, wind it taut"),
    1500: ("WRONG MEDIA", "Paper and ribbon don't match: load a matching set"),
    1600: ("DATA ERROR", "Switch the printer off and on"),
    2300: ("CUTTER ERROR", "Clear scraps from the cutter, switch off and on"),
    2700: ("RIBBON ERROR", "Ribbon tension: reload the ribbon, wind it taut"),
}
HW_POLL_S = 15          # while idle
HW_POLL_FAULT_S = 5     # while a fault is showing, so the screen clears soon after it's fixed


def backend_env(backend: str) -> dict:
    # Standalone mode: BACKEND names the printer family. DEVICE_URI must NOT be set, or the backend
    # runs as a CUPS job and rejects -s/-i/-n ("Insufficient arguments"). It finds the printer by USB ID.
    return {k: v for k, v in os.environ.items() if k != "DEVICE_URI"} | {"BACKEND": backend}


def query_printer(device_uri: str) -> dict | None:
    """Ask the printer itself for its status through the Gutenprint backend's standalone mode.

    CUPS only hears about faults while a job is being sent, but the DNP keeps printing (and can jam,
    tear a ribbon or fail to cut) after CUPS has called the job done. Only call this when the queue
    is idle: it opens the USB device, and a job starting at the same moment would wait for a retry.
    """
    m = re.match(r"(gutenprint\d*\+usb)://([^/]+)/", device_uri or "")
    if not m:
        return None
    try:
        out = subprocess.run([f"/usr/lib/cups/backend/{m.group(1)}", "-s"], capture_output=True, text=True,
                             timeout=12, env=backend_env(m.group(2)))
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout + out.stderr
    st = re.search(r"Printer Status:\s*(.*?)\s*\((\d+)\)", text)
    if not st:
        return None
    info = {"status": st.group(1), "code": int(st.group(2))}
    media = re.search(r"Media Type:\s*(.+)", text)
    if media:
        info["media"] = media.group(1).strip()
    cap = re.search(r"Native Prints Available on New Media:\s*(\d+)", text)
    if cap:
        info["capacity"] = cap.group(1)
    left = re.search(r"Native Prints Remaining on Media:\s*(-?\d+)", text)
    if left:
        info["prints_left"] = max(0, int(left.group(1)))
    return info


INFO_REFRESH_S = 600


def query_printer_info(device_uri: str) -> dict:
    """Model, serial, firmware, media lot and the lifetime counters (backend -i and -n). Idle only."""
    m = re.match(r"(gutenprint\d*\+usb)://([^/]+)/", device_uri or "")
    if not m:
        return {}
    info = {}
    for flag in ("-i", "-n"):
        try:
            out = subprocess.run([f"/usr/lib/cups/backend/{m.group(1)}", flag], capture_output=True, text=True,
                                 timeout=12, env=backend_env(m.group(2)))
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in (out.stdout + out.stderr).splitlines():
            kv = re.match(r"INFO:\s*([^:]+?)\s*:\s*(.*)$", line)
            if kv:
                info[kv.group(1)] = kv.group(2).strip()
    return info


class Collector(threading.Thread):
    """Polls CUPS and the system every 2 s and keeps the latest Snapshot."""

    def __init__(self):
        super().__init__(daemon=True, name="collector")
        self.lock = threading.Lock()
        self.snap = Snapshot()
        self.conn = None
        self.slow_at = 0.0
        self.net: dict = {}
        self.power = ("", None)
        self.baseline: int | None = None
        self.levels_at = 0.0
        self.levels_jobs: set[int] = set()
        try:
            self.levels_jobs = {int(x) for x in open(LEVELS_IDS_FILE).read().split()}
        except (OSError, ValueError):
            pass
        self.usb_before = False
        self.hw: dict | None = None
        self.hw_at = 0.0
        self.busy_at = 0.0
        self.info: dict = {}
        self.info_at = -INFO_REFRESH_S
        self.info_wanted = False      # the INFO page is open: fetch now (when idle)
        self.capacity = ""

    def latest(self) -> Snapshot:
        with self.lock:
            return self.snap

    def run(self):
        while True:
            try:
                snap = self.collect()
            except Exception:
                log.exception("status poll failed")
                snap = Snapshot(net=self.net)
            with self.lock:
                self.snap = snap
            time.sleep(2)

    def collect(self) -> Snapshot:
        s = Snapshot(usb=printer_on_usb(), paused=os.path.exists(PAUSE_FLAG))
        now = time.monotonic()
        if now >= self.slow_at:
            self.net, self.power = network_info(), power_info()
            # Every 2 s while the Pi is still coming up, so the boot screen's Network step ticks promptly.
            self.slow_at = now + (2 if uptime_s() < BOOT_GRACE_S and not self.net.get("gw_ok") else 10)
        s.net, (s.power_warn, s.temp) = self.net, self.power
        if cups is None:
            return s
        try:
            if self.conn is None:
                self.conn = cups.Connection()
            c = self.conn
            a = c.getPrinterAttributes(QUEUE, requested_attributes=[
                "printer-state", "printer-state-message", "printer-state-reasons",
                "printer-is-accepting-jobs", "marker-levels", "marker-message", "device-uri"])
        except cups.IPPError as e:
            s.cups_ok = True
            if e.args and e.args[0] != cups.IPP_NOT_FOUND:
                self.conn = None
                s.cups_ok = False
            return s
        except Exception:
            self.conn = None
            return s
        s.cups_ok = s.queue_ok = True
        s.state = int(a.get("printer-state", 0))
        s.message = str(a.get("printer-state-message", "") or "")
        s.reasons = [str(x) for x in as_list(a.get("printer-state-reasons"))]
        s.accepting = bool(a.get("printer-is-accepting-jobs", True))
        self._media(s, a)
        self._jobs(s, c)
        self._printer_status(s, str(a.get("device-uri", "")), now)
        cap = (self.hw or {}).get("capacity") or self.capacity
        self.capacity = cap
        s.printer_info = ({**self.info, "Native Prints Available on New Media": cap} if cap else self.info) \
            if s.usb else {}
        self._maybe_refresh_levels(s, c, now)
        return s

    def _printer_status(self, s: Snapshot, uri: str, now: float):
        if not (s.usb and s.state == 3 and s.queued == 0):
            # A job (or a stopped queue) owns the printer; CUPS reports on it until it's idle again.
            self.hw, self.busy_at = None, now
            return
        fault = bool(self.hw and self.hw["code"] >= 1000)
        # Jams, torn ribbons and cutter faults show up just after CUPS calls a job done: look often then.
        every = HW_POLL_FAULT_S if fault or now - self.busy_at < 60 else HW_POLL_S
        if now - self.hw_at >= every:
            self.hw_at = now
            got = query_printer(uri)
            if got is not None:
                if got["code"] >= 1000 and not fault:
                    log.warning("printer reports %s (%s)", got["status"], got["code"])
                if fault and got["code"] < 1000:
                    # Fixed at the printer: have CUPS re-read the levels now so its stale
                    # media-empty/ribbon flags clear for the booth app too.
                    log.info("printer fault cleared: %s", got["status"])
                    self.levels_at = 0.0
                self.hw = got
        if self.info_wanted or now - self.info_at >= INFO_REFRESH_S:
            got_info = query_printer_info(uri)
            self.info_at, self.info_wanted = now, False
            if got_info:
                self.info = got_info
        if self.hw:
            s.hw_code, s.hw_status = self.hw["code"], self.hw["status"]
            s.hw_media = self.hw.get("media", "")
            if "prints_left" in self.hw and not s.left_is_percent:
                s.prints_left = self.hw["prints_left"]

    @staticmethod
    def _media(s: Snapshot, a: dict):
        msg = " ".join(str(x) for x in as_list(a.get("marker-message")))
        m = re.search(r"(-?\d+)\s+native prints remaining", msg)
        if m:
            s.prints_left = max(0, int(m.group(1)))
            return
        levels = [int(x) for x in as_list(a.get("marker-levels")) if str(x).lstrip("-").isdigit()]
        if levels and levels[0] >= 0:
            s.prints_left, s.left_is_percent = levels[0], True

    def _jobs(self, s: Snapshot, c):
        attrs = ["job-id", "job-name", "job-state", "job-printer-uri", "job-media-sheets-completed"]
        mine = lambda j: (str(j.get("job-printer-uri", "")).endswith("/" + QUEUE)  # noqa: E731
                          and j.get("job-name") != LEVELS_JOB)
        pending = {i: j for i, j in c.getJobs(which_jobs="not-completed",
                                              requested_attributes=attrs).items() if mine(j)}
        done = {i: j for i, j in c.getJobs(which_jobs="completed",
                                           requested_attributes=attrs).items() if mine(j)}
        s.queued = len(pending)
        for i in sorted(pending):
            if pending[i].get("job-state") == 5:
                s.current_job = f"Job {i}: {pending[i].get('job-name', '')}"
                break
        if self.baseline is None:
            self.baseline = self._load_baseline(max(list(pending) + list(done) + [0]))
        # CUPS drops job-name from finished jobs and job-media-sheets-completed is unreliable,
        # so count finished jobs and skip the ReportLevels jobs this UI submitted itself.
        s.printed = sum(1 for i, j in done.items()
                        if i > self.baseline and j.get("job-state") == 9 and i not in self.levels_jobs)

    @staticmethod
    def _load_baseline(current_max: int) -> int:
        """Jobs after this id count as 'printed since power-on'. Kept in /run so a UI restart keeps it."""
        try:
            return int(open(BASELINE_FILE).read())
        except (OSError, ValueError):
            os.makedirs(RUN_DIR, exist_ok=True)
            with open(BASELINE_FILE, "w") as f:
                f.write(str(current_max))
            return current_max

    def _maybe_refresh_levels(self, s: Snapshot, c, now: float):
        """Ask the backend for media levels through CUPS when idle, so we never fight it for the USB port."""
        just_plugged = s.usb and not self.usb_before
        self.usb_before = s.usb
        if not (s.usb and s.state == 3 and s.queued == 0 and s.accepting and not s.paused):
            return
        # CUPS still says out of paper/ribbon but the printer says it's fine: re-read so CUPS catches up.
        stale = (s.hw_code is not None and s.hw_code < 1000
                 and any(k in x for x in s.reasons for k in STALE_WHEN_HEALTHY))
        due = ((s.prints_left is None or stale) and now - self.levels_at > 120) or now - self.levels_at > 900
        if not (due or (just_plugged and now - self.levels_at > 20)):
            return
        self.levels_at = now
        if not ppd_supports_report_levels():
            return
        with tempfile.NamedTemporaryFile("w", suffix=".cmd", delete=False) as f:
            f.write("#CUPS-COMMAND\nReportLevels\n")
        try:
            job = c.printFile(QUEUE, f.name, LEVELS_JOB, {})
            self.levels_jobs.add(job)
            os.makedirs(RUN_DIR, exist_ok=True)
            with open(LEVELS_IDS_FILE, "a") as ids:
                ids.write(f"{job}\n")
        except Exception as e:
            log.info("ReportLevels not sent: %s", e)
        finally:
            os.unlink(f.name)


_ppd_cache: dict = {}


def ppd_supports_report_levels() -> bool:
    """Only send command jobs to a queue whose PPD handles them; otherwise CUPS could turn one into a page."""
    path = f"/etc/cups/ppd/{QUEUE}.ppd"
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    if _ppd_cache.get("mtime") != mtime:
        text = open(path, errors="replace").read()
        _ppd_cache.update(mtime=mtime, ok=bool(re.search(r"\*cupsCommands:.*ReportLevels", text)))
    return _ppd_cache["ok"]


# --------------------------------------------------------------------------- actions


def _conn():
    return cups.Connection()


def _my_pending(c) -> list[int]:
    jobs = c.getJobs(which_jobs="not-completed", requested_attributes=["job-id", "job-name", "job-printer-uri"])
    return sorted(i for i, j in jobs.items()
                  if str(j.get("job-printer-uri", "")).endswith("/" + QUEUE) and j.get("job-name") != LEVELS_JOB)


def act_cancel() -> str:
    c = _conn()
    jobs = c.getJobs(which_jobs="not-completed", requested_attributes=["job-id", "job-state", "job-printer-uri"])
    ids = _my_pending(c)
    if not ids:
        return "Nothing to cancel"
    target = next((i for i in ids if jobs[i].get("job-state") == 5), ids[0])
    c.cancelJob(target, purge_job=False)
    return f"Cancelled job {target}"


def act_clear() -> str:
    c = _conn()
    ids = _my_pending(c)
    for i in ids:
        c.cancelJob(i, purge_job=False)
    return f"Cleared {len(ids)} job(s)" if ids else "Queue is already empty"


def act_pause() -> str:
    os.makedirs(RUN_DIR, exist_ok=True)
    open(PAUSE_FLAG, "w").close()
    _conn().disablePrinter(QUEUE, reason="Paused on the touchscreen")
    return "Paused: the booth can't print"


def act_resume() -> str:
    if os.path.exists(PAUSE_FLAG):
        os.unlink(PAUSE_FLAG)
    c = _conn()
    c.enablePrinter(QUEUE)
    c.acceptJobs(QUEUE)
    return "Printing resumed"


def act_retry() -> str:
    subprocess.call(["systemctl", "start", "--no-block", "dnp-queue.service"])
    try:
        return act_resume().replace("Printing resumed", "Printer re-enabled")
    except Exception:
        return "Re-checking the printer…"


def act_test_print() -> str:
    img = Image.new("RGB", (1200, 1800), (255, 255, 255))
    d = ImageDraw.Draw(img)
    bars = [(0, 0, 0), (255, 255, 255), (0, 255, 255), (255, 0, 255), (255, 255, 0), (255, 0, 0),
            (0, 160, 0), (0, 0, 255)]
    for i, col in enumerate(bars):
        d.rectangle((i * 150, 300, (i + 1) * 150, 900), fill=col, outline=(0, 0, 0))
    for x in range(1200):
        g = int(x / 1199 * 255)
        d.line((x, 950, x, 1150), fill=(g, g, g))
    d.text((600, 150), "DNP TEST PRINT", font=font(110), fill=(0, 0, 0), anchor="mm")
    d.text((600, 1350), socket.gethostname(), font=font(80), fill=(0, 0, 0), anchor="mm")
    d.rectangle((8, 8, 1191, 1791), outline=(0, 0, 0), width=6)
    path = os.path.join(RUN_DIR, "test-print.jpg")
    os.makedirs(RUN_DIR, exist_ok=True)
    img.save(path, quality=92)
    job = _conn().printFile(QUEUE, path, "Test print (touchscreen)", {"media": "w288h432"})
    return f"Test print sent (job {job})"


# --------------------------------------------------------------------------- touch


class Touch(threading.Thread):
    """Reads the XPT2046/ADS7846 panel. Posts ('tap', rx, ry) and ('long',) to the event queue in raw units."""

    def __init__(self, events: queue.Queue):
        super().__init__(daemon=True, name="touch")
        self.events = events
        self.present = False

    @staticmethod
    def find():
        import evdev
        from evdev import ecodes
        best = None
        for path in evdev.list_devices():
            dev = evdev.InputDevice(path)
            caps = dev.capabilities()
            if ecodes.EV_ABS in caps and ecodes.BTN_TOUCH in caps.get(ecodes.EV_KEY, []):
                if "ads7846" in dev.name.lower() or "touch" in dev.name.lower():
                    return dev
                best = best or dev
        return best

    def run(self):
        try:
            from evdev import ecodes
        except ImportError:
            log.warning("python3-evdev missing: touch disabled")
            return
        while True:
            dev = None
            try:
                dev = self.find()
                if dev is None:
                    self.present = False
                    time.sleep(5)
                    continue
                self.present = True
                log.info("touch: %s (%s)", dev.name, dev.path)
                x = y = 0
                down_at = None
                samples: list[tuple[int, int]] = []
                long_fired = False
                for ev in dev.read_loop():
                    if ev.type == ecodes.EV_ABS:
                        if ev.code == ecodes.ABS_X:
                            x = ev.value
                        elif ev.code == ecodes.ABS_Y:
                            y = ev.value
                    elif ev.type == ecodes.EV_KEY and ev.code == ecodes.BTN_TOUCH:
                        if ev.value:
                            down_at, samples, long_fired = time.monotonic(), [], False
                        else:
                            if down_at and samples and not long_fired:
                                xs = sorted(p[0] for p in samples)
                                ys = sorted(p[1] for p in samples)
                                self.events.put(("tap", xs[len(xs) // 2], ys[len(ys) // 2]))
                            down_at = None
                    elif ev.type == ecodes.EV_SYN and down_at is not None:
                        samples.append((x, y))
                        if not long_fired and time.monotonic() - down_at > LONG_PRESS_S:
                            long_fired = True
                            self.events.put(("long",))
            except OSError as e:
                log.warning("touch device lost: %s", e)
                self.present = False
                time.sleep(2)
            finally:
                if dev is not None:
                    try:
                        dev.close()
                    except Exception:
                        pass


def map_touch(cal: dict, rx: int, ry: int) -> tuple[int, int]:
    if cal.get("swap_xy"):
        rx, ry = ry, rx
    sx = (rx - cal["x0"]) / (cal["x1"] - cal["x0"]) * W
    sy = (ry - cal["y0"]) / (cal["y1"] - cal["y0"]) * H
    return int(sx), int(sy)


CAL_INSET = 40
CAL_TARGETS = [(CAL_INSET, CAL_INSET), (W - CAL_INSET, CAL_INSET),
               (W - CAL_INSET, H - CAL_INSET), (CAL_INSET, H - CAL_INSET)]


def solve_calibration(raw: list[tuple[int, int]]) -> dict | None:
    """raw[i] is the touch reading for CAL_TARGETS[i] (TL, TR, BR, BL)."""
    (a0, b0), (a1, b1) = raw[0], raw[1]
    swap = abs(b1 - b0) > abs(a1 - a0)        # moving right on screen changed the raw Y axis
    pts = [(b, a) if swap else (a, b) for a, b in raw]
    left = (pts[0][0] + pts[3][0]) / 2
    right = (pts[1][0] + pts[2][0]) / 2
    top = (pts[0][1] + pts[1][1]) / 2
    bottom = (pts[2][1] + pts[3][1]) / 2
    if abs(right - left) < 150 or abs(bottom - top) < 100:
        return None
    sx = (right - left) / (W - 2 * CAL_INSET)
    sy = (bottom - top) / (H - 2 * CAL_INSET)
    return {"swap_xy": swap, "x0": left - CAL_INSET * sx, "x1": left + (W - CAL_INSET) * sx,
            "y0": top - CAL_INSET * sy, "y1": top + (H - CAL_INSET) * sy}


# --------------------------------------------------------------------------- framebuffer


class PngScreen:
    """Simulator stand-in for the LCD: each new frame is saved as a PNG (DNP_FB_PNG=path)."""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def show(self, img: Image.Image):
        tmp = self.path + ".tmp.png"
        img.save(tmp)
        os.replace(tmp, self.path)


class FifoTouch(threading.Thread):
    """Simulator stand-in for the touch panel: reads 'tap RX RY' / 'long' lines from DNP_TOUCH_FIFO."""

    def __init__(self, events: queue.Queue, path: str):
        super().__init__(daemon=True, name="fifo-touch")
        self.events, self.path, self.present = events, path, True
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            os.mkfifo(path)

    def run(self):
        while True:
            with open(self.path) as f:
                for line in f:
                    parts = line.split()
                    if parts[:1] == ["tap"] and len(parts) == 3:
                        self.events.put(("tap", int(parts[1]), int(parts[2])))
                    elif parts[:1] == ["long"]:
                        self.events.put(("long",))


class Framebuffer:
    def __init__(self):
        self.path = self.find()
        name = os.path.basename(self.path)
        sysd = f"/sys/class/graphics/{name}"
        self.w, self.h = (int(v) for v in open(f"{sysd}/virtual_size").read().strip().split(","))
        self.bpp = int(open(f"{sysd}/bits_per_pixel").read())
        try:
            self.stride = int(open(f"{sysd}/stride").read())
        except (OSError, ValueError):
            self.stride = self.w * self.bpp // 8
        self.fd = os.open(self.path, os.O_RDWR)
        try:    # tells dnp-boot-anim to stop: the UI owns the screen from here
            open("/run/dnp-ui.started", "w").close()
        except OSError:
            pass
        log.info("framebuffer %s %dx%d %dbpp", self.path, self.w, self.h, self.bpp)

    @staticmethod
    def find() -> str:
        if os.environ.get("DNP_FB"):
            return os.environ["DNP_FB"]
        for d in sorted(glob.glob("/sys/class/graphics/fb*")):
            try:
                name = open(f"{d}/name").read().strip().lower()
            except OSError:
                continue
            if name.startswith("fb_") or "ili9" in name or "st77" in name:
                return "/dev/" + os.path.basename(d)
        return "/dev/fb1" if os.path.exists("/dev/fb1") else "/dev/fb0"

    def show(self, img: Image.Image):
        os.pwrite(self.fd, fb_bytes(img, self.w, self.h, self.bpp, self.stride), 0)


def fb_bytes(img: Image.Image, w: int, h: int, bpp: int = 16, stride: int | None = None) -> bytes:
    """Pack an image into raw framebuffer bytes (RGB565 or BGRA), rotated and padded to fit."""
    import numpy as np
    stride = stride or w * bpp // 8
    if w < h:
        img = img.rotate(90, expand=True)
    if img.size != (w, h):
        img = img.resize((w, h))
    a = np.asarray(img.convert("RGB"), dtype=np.uint16)
    if bpp == 16:
        px = ((a[..., 0] >> 3) << 11) | ((a[..., 1] >> 2) << 5) | (a[..., 2] >> 3)
        rows = px.astype("<u2")
    else:
        rows = np.dstack([a[..., 2], a[..., 1], a[..., 0], np.full(a.shape[:2], 255, np.uint16)]
                         ).astype(np.uint8).reshape(h, -1)
    rows = rows.view(np.uint8).reshape(h, -1)
    if rows.shape[1] < stride:
        rows = np.pad(rows, ((0, 0), (0, stride - rows.shape[1])))
    return rows.tobytes()


def render_splash(up: float = 4.2) -> Image.Image:
    """The boot splash. install.sh pre-renders it to raw pixels; the initramfs draws it about 4 s into
    the kernel, as soon as the LCD driver loads, long before Python can start."""
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 34), fill=PANEL)
    d.text((10, 17), "DNP print server", font=font(17), fill=DIM, anchor="lm")
    draw_boot_panel(d, up)
    draw_boot_steps(d, [("System", "wait"), ("Print service", "todo"), ("Network", "todo"), ("Printer", "todo")])
    return img


# The rows of the boot panel that change over time (countdown + progress bar). dnp-boot-anim redraws just
# this strip twice a second between the static splash and the UI's first frame.
STRIP_TOP, STRIP_BOT = 124, 174
ANIM_FPS, ANIM_MAX_S = 2, 60


def draw_boot_panel(d, up: float):
    """The indigo STARTING UP panel: a countdown and a progress bar driven by uptime, so it visibly
    moves even before anything else is up."""
    d.rectangle((0, 34, W, 174), fill=BOOT)
    centered(d, (0, 40, W, 122), "STARTING UP", font(52))
    left = int(TYPICAL_BOOT_S - up + 0.999)
    sub = f"Ready in about {left} seconds" if left > 3 else "Almost ready…"
    centered(d, (0, 124, W, 152), sub, font(20))
    x0, x1, y0, y1 = 60, W - 60, 158, 166
    frac = min(max(up / TYPICAL_BOOT_S, 0.03), 0.97)
    d.rounded_rectangle((x0, y0, x1, y1), 4, fill=shade(BOOT, 0.6))
    d.rounded_rectangle((x0, y0, x0 + (x1 - x0) * frac, y1), 4, fill=BOOT_HI)


def write_boot_frames(out_dir: str, w: int, h: int):
    """splash.raw (full screen, for the initramfs) plus boot-frames.raw: one STRIP_TOP..STRIP_BOT strip
    per 1/ANIM_FPS s of uptime, for dnp-boot-anim. Strips only work when the framebuffer is landscape
    (rows run across the screen); otherwise no frames are written and the splash just stays put."""
    with open(f"{out_dir}/splash.raw", "wb") as f:
        f.write(fb_bytes(render_splash(), w, h, 16))
    frames = f"{out_dir}/boot-frames.raw"
    if w < h:
        if os.path.exists(frames):
            os.remove(frames)
        return
    with open(frames, "wb") as f:
        for i in range(ANIM_MAX_S * ANIM_FPS):
            raw = fb_bytes(render_splash(i / ANIM_FPS), w, h, 16)
            f.write(raw[STRIP_TOP * w * 2:STRIP_BOT * w * 2])
    with open(f"{out_dir}/boot-frames.env", "w") as f:
        f.write(f"STRIP_BYTES={(STRIP_BOT - STRIP_TOP) * w * 2}\nSTRIP_OFFSET={STRIP_TOP * w * 2}\n"
                f"FPS={ANIM_FPS}\nCOUNT={ANIM_MAX_S * ANIM_FPS}\n")


def draw_boot_steps(d, steps: list[tuple[str, str]], tick: int = 0):
    """A row of boot steps under the big panel. Each step is (label, 'done' | 'wait' | 'todo'):
    done is green with a tick, wait is outlined with animated dots, todo is dim."""
    n, gap, top, bot = len(steps), 8, 192, 306
    cw = (W - 20 - gap * (n - 1)) / n
    for i, (label, state) in enumerate(steps):
        x0 = 10 + i * (cw + gap)
        box = (x0, top, x0 + cw, bot)
        if state == "done":
            d.rounded_rectangle(box, 10, fill=shade(GREEN, 0.8))
            cx, cy = x0 + cw / 2, top + 34      # a drawn tick: no font needs the ✓ glyph
            d.line([(cx - 14, cy), (cx - 4, cy + 10), (cx + 15, cy - 11)], fill=TEXT, width=5, joint="curve")
            mark, col = "", TEXT
        elif state == "wait":
            d.rounded_rectangle(box, 10, fill=PANEL, outline=BOOT_HI, width=2)
            mark, col = "•" * (tick % 3 + 1), TEXT
        else:
            d.rounded_rectangle(box, 10, fill=PANEL)
            mark, col = "", DIM
        centered(d, (x0, top + 8, x0 + cw, top + 60), mark, font(32), col)
        centered(d, (x0, top + 60, x0 + cw, bot - 8), label, fit(label, int(cw) - 12, (17, 15, 13)), col)


def uptime_s() -> float:
    if os.environ.get("DNP_UPTIME"):          # simulator / screenshots
        return float(os.environ["DNP_UPTIME"])
    try:
        return float(open("/proc/uptime").read().split()[0])
    except (OSError, ValueError):
        return 1e9


def booting(s: Snapshot) -> bool:
    """Show the boot screen instead of the status screen: only in the first couple of minutes, and only
    until CUPS answers and the Pi has an address. After that, real faults show as usual."""
    return uptime_s() < BOOT_GRACE_S and not (s.cups_ok and (s.net or {}).get("ip"))


# --------------------------------------------------------------------------- UI


@dataclass
class Button:
    box: tuple
    label: str
    action: str
    color: tuple = GREY
    confirm: bool = False


class App:
    def __init__(self, collector: Collector | None):
        self.collector = collector
        self.events: queue.Queue = queue.Queue()
        self.cfg = load_config()
        self.mode = "main" if self.cfg.get("touch") else "calibrate"
        self.cal_raw: list = []
        self.buttons: list[Button] = []
        self.armed: tuple[str, float] | None = None
        self.toast: tuple[str, float, tuple] | None = None
        self.menu_since = 0.0
        self.message = ""
        self.touch_present = True

    # ---- drawing

    def render(self, s: Snapshot) -> Image.Image:
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        self.buttons = []
        if self.mode == "calibrate":
            self.draw_calibrate(d)
        elif self.mode == "message":
            d.rectangle((0, 0, W, H), fill=PANEL)
            lines = self.message.split("\n")
            centered(d, (0, 60, W, 150), lines[0], fit(lines[0], W - 30, (40, 34, 28)))
            for i, line in enumerate(lines[1:]):
                centered(d, (0, 170 + i * 30, W, 200 + i * 30), line, fit(line, W - 30, (20, 17, 15)), DIM)
        elif self.mode == "menu":
            self.draw_menu(d, s)
        elif self.mode == "info":
            self.draw_info(d, s)
        elif booting(s):
            self.draw_boot(d, s)
        else:
            self.draw_main(d, s)
        if self.toast and time.monotonic() < self.toast[1]:
            text, _, col = self.toast
            f = fit(text, W - 60, (20, 17, 15))
            d.rounded_rectangle((20, 196, W - 20, 240), 10, fill=col, outline=TEXT, width=2)
            centered(d, (20, 196, W - 20, 240), text, f)
        return img

    def draw_header(self, d, s: Snapshot):
        d.rectangle((0, 0, W, 34), fill=PANEL)
        net = s.net or {}
        left = f"{net.get('host', '?')}  {net.get('ip') or 'no IP'}"
        d.text((10, 17), ellipsize(left, font(17), 260), font=font(17), fill=TEXT, anchor="lm")
        pills = []
        if not net.get("ip"):
            pills.append(("NO NETWORK", RED))
        elif not net.get("gw_ok"):
            pills.append(("NO ROUTER", AMBER))
        else:
            kind = "WiFi" if net.get("iface", "").startswith("wl") else "LAN"
            sig = f" {net['signal']}" if net.get("signal") is not None else ""
            pills.append((kind + sig, GREEN))
        if s.power_warn:
            pills.append((s.power_warn, AMBER))
        if not self.touch_present:
            pills.append(("NO TOUCH", AMBER))
        x = W - 6
        for text, col in pills:
            tw = font(14).getlength(text) + 14
            d.rounded_rectangle((x - tw, 6, x, 28), 6, fill=col)
            centered(d, (x - tw, 6, x, 28), text, font(14))
            x -= tw + 6

    def draw_boot(self, d, s: Snapshot):
        """Same layout as the splash, now live: each step ticks off as the Pi comes up."""
        tick = int(time.monotonic() * 2)
        net = s.net or {}
        d.rectangle((0, 0, W, 34), fill=PANEL)
        d.text((10, 17), f"{net.get('host') or 'DNP print server'}  {net.get('ip') or ''}".strip(),
               font=font(17), fill=DIM, anchor="lm")
        draw_boot_panel(d, uptime_s())
        net_ok = bool(net.get("ip")) and net.get("gw_ok")
        draw_boot_steps(d, [("System", "done"),
                            ("Print service", "done" if s.cups_ok else "wait"),
                            ("Network", "done" if net_ok else "wait"),
                            ("Printer", "done" if s.usb else "wait")], tick)

    def draw_main(self, d, s: Snapshot):
        self.draw_header(d, s)
        title, sub, col = headline(s)
        d.rectangle((0, 34, W, 174), fill=col)
        centered(d, (0, 40, W, 128), title, fit(title, W - 24, (60, 52, 44, 38)))
        if sub:
            f = fit(sub, W - 24, (20, 18, 16, 14))
            centered(d, (0, 128, W, 166), ellipsize(sub, f, W - 24), f)

        if s.prints_left is None:
            left, left_col = "—", TEXT
        else:
            left = f"{s.prints_left}%" if s.left_is_percent else str(s.prints_left)
            low = s.prints_left <= (10 if s.left_is_percent else LOW_MEDIA)
            left_col = AMBER if low else TEXT
        cells = [("PRINTS LEFT", left, left_col), ("IN QUEUE", str(s.queued), TEXT),
                 ("PRINTED", str(s.printed), TEXT)]
        cw = W // 3
        for i, (label, value, vcol) in enumerate(cells):
            x0 = i * cw
            d.rectangle((x0 + 3, 178, x0 + cw - 3, 246), fill=PANEL)
            centered(d, (x0, 180, x0 + cw, 222), value, fit(value, cw - 16, (36, 30, 24)), vcol)
            centered(d, (x0, 222, x0 + cw, 244), label, font(13), DIM)

        pause = Button((0, 0, 0, 0), "RESUME", "resume", GREEN) if s.paused else \
            Button((0, 0, 0, 0), "PAUSE", "pause", AMBER, confirm=True)
        row = [Button((0, 0, 0, 0), "CANCEL JOB", "cancel", RED, confirm=True), pause,
               Button((0, 0, 0, 0), "MENU", "menu", GREY)]
        self.layout_row(d, row, 252, H - 4)

    def draw_menu(self, d, s: Snapshot):
        d.rectangle((0, 0, W, 34), fill=PANEL)
        d.text((10, 17), "MENU", font=font(18), fill=TEXT, anchor="lm")
        locked = root_locked()
        info = f"up {uptime_text()}"
        if s.temp is not None:
            info += f" · {s.temp:.0f}°C"
        info += " · SD locked" if locked else " · SD WRITABLE"
        d.text((W - 10, 17), info, font=font(14), fill=DIM if locked else AMBER, anchor="rm")
        grid = [
            Button((0, 0, 0, 0), "RETRY\nPRINTER", "retry", BLUE),
            Button((0, 0, 0, 0), "CLEAR\nQUEUE", "clear", RED, confirm=True),
            Button((0, 0, 0, 0), "TEST\nPRINT", "test", GREY, confirm=True),
            Button((0, 0, 0, 0), "CALIBRATE\nTOUCH", "calibrate", GREY),
            Button((0, 0, 0, 0), "REBOOT", "reboot", AMBER, confirm=True),
            Button((0, 0, 0, 0), "SHUT\nDOWN", "poweroff", RED, confirm=True),
        ]
        self.layout_row(d, grid[:3], 40, 140)
        self.layout_row(d, grid[3:], 146, 246)
        self.layout_row(d, [Button((0, 0, 0, 0), "INFO", "info", BLUE),
                            Button((0, 0, 0, 0), "BACK", "back", GREY)], 252, H - 4)

    def draw_info(self, d, s: Snapshot):
        """Read-only diagnostics: what you'd want to read out over the phone."""
        d.rectangle((0, 0, W, 34), fill=PANEL)
        d.text((10, 17), "INFO", font=font(18), fill=TEXT, anchor="lm")
        pi = s.printer_info
        net = s.net or {}
        left = "?" if s.prints_left is None else str(s.prints_left)
        new = pi.get("Native Prints Available on New Media")
        status = s.hw_status or ("not connected" if not s.usb else "busy" if s.state == 4 else "?")
        if s.hw_code:
            status += f" ({s.hw_code})"
        rows = [
            ("Printer", " · ".join(x for x in (pi.get("Model", "DNP" if s.usb else "not connected"),
                                                pi.get("Serial Number", ""),
                                                ("fw " + pi["Firmware Version"].split()[-1])
                                                if pi.get("Firmware Version") else "") if x)),
            ("Status", status),
            ("Media", " · ".join(x for x in (s.hw_media, f"{left} left" + (f" of {new}" if new else ""),
                                             pi.get("Media Lot Code", "")) if x)),
            ("Lifetime", (f"{pi['Lifetime Counter']} prints" if pi.get("Lifetime Counter") else "?")
             + (f" · A {pi['A Counter']}" if pi.get("A Counter") else "")
             + (f" · matte {pi['Matte Counter']}" if pi.get("Matte Counter") not in (None, "0") else "")),
            ("This boot", f"{s.printed} printed · {s.queued} in queue"),
            ("Network", " · ".join(x for x in (net.get("host", ""), net.get("ip") or "no IP", net.get("iface", ""),
                                               (f"signal {net['signal']}" if net.get("signal") is not None else ""),
                                               ("router OK" if net.get("gw_ok") else "NO ROUTER")) if x)),
            ("Booth URL", f"ipp://{net.get('host', 'dnp-pi')}.local:631/printers/{QUEUE}"),
            ("Pi", " · ".join(x for x in (f"up {uptime_text()}", (f"{s.temp:.0f}°C" if s.temp is not None else ""),
                                          s.power_warn, "SD locked" if root_locked() else "SD WRITABLE") if x)),
        ]
        y = 40
        for label, value in rows:
            d.text((8, y), label, font=font(13), fill=DIM)
            d.text((92, y - 1), ellipsize(value or "?", font(15), W - 100), font=font(15), fill=TEXT)
            y += 26
        self.layout_row(d, [Button((0, 0, 0, 0), "BACK", "menu", GREY)], 252, H - 4)

    def layout_row(self, d, row: list[Button], y0: int, y1: int, gap=6):
        bw = (W - gap * (len(row) + 1)) / len(row)
        for i, b in enumerate(row):
            x0 = gap + i * (bw + gap)
            b.box = (int(x0), y0, int(x0 + bw), y1)
            armed = self.armed and self.armed[0] == b.action and time.monotonic() < self.armed[1]
            fill = TEXT if armed else shade(b.color, 0.8)
            d.rounded_rectangle(b.box, 12, fill=fill, outline=b.color, width=3)
            label = "TAP AGAIN" if armed else b.label
            fg = b.color if armed else TEXT
            lines = label.split("\n")
            f = fit(max(lines, key=len), int(bw) - 16, (26, 22, 19, 16))
            lh = f.size + 4
            top = (y0 + y1) / 2 - lh * (len(lines) - 1) / 2
            for j, line in enumerate(lines):
                d.text(((b.box[0] + b.box[2]) / 2, top + j * lh), line, font=f, fill=fg, anchor="mm")
            self.buttons.append(b)

    def draw_calibrate(self, d):
        step = len(self.cal_raw)
        tx, ty = CAL_TARGETS[min(step, 3)]
        d.line((tx - 22, ty, tx + 22, ty), fill=RED, width=3)
        d.line((tx, ty - 22, tx, ty + 22), fill=RED, width=3)
        d.ellipse((tx - 8, ty - 8, tx + 8, ty + 8), outline=TEXT, width=2)
        centered(d, (0, 110, W, 150), "TOUCH SETUP", font(30))
        centered(d, (0, 155, W, 185), f"Tap the red cross with the stylus ({step + 1}/4)", font(17), DIM)
        centered(d, (0, 190, W, 215), f"Redo any time: hold the screen for {LONG_PRESS_S:.0f} s", font(14), DIM)

    # ---- input

    def handle(self, ev):
        if ev[0] == "long":
            self.cal_raw, self.mode = [], "calibrate"
            return
        _, rx, ry = ev
        if self.mode == "calibrate":
            self.cal_raw.append((rx, ry))
            if len(self.cal_raw) == 4:
                cal = solve_calibration(self.cal_raw)
                self.cal_raw = []
                if cal is None:
                    self.flash("Didn't look right, try again", RED)
                    return
                self.cfg["touch"] = cal
                try:
                    save_config(self.cfg)
                    self.flash("Touch calibrated", GREEN)
                except OSError as e:
                    log.error("could not save calibration: %s", e)
                    self.flash("Calibrated (not saved!)", AMBER)
                self.mode = "main"
            return
        if self.mode not in ("main", "menu", "info"):
            return
        x, y = map_touch(self.cfg["touch"], rx, ry)
        for b in self.buttons:
            x0, y0, x1, y1 = b.box
            if x0 - 4 <= x <= x1 + 4 and y0 - 4 <= y <= y1 + 4:
                self.press(b)
                return

    def press(self, b: Button):
        now = time.monotonic()
        if b.confirm and not (self.armed and self.armed[0] == b.action and now < self.armed[1]):
            self.armed = (b.action, now + 4)
            return
        self.armed = None
        if b.action == "menu":
            self.mode, self.menu_since = "menu", now
        elif b.action == "back":
            self.mode = "main"
        elif b.action == "info":
            self.mode, self.menu_since = "info", now
            if self.collector:
                self.collector.info_wanted = True
        elif b.action == "calibrate":
            self.mode, self.cal_raw = "calibrate", []
        elif b.action in ("reboot", "poweroff"):
            self.power(b.action)
        else:
            fn = {"cancel": act_cancel, "clear": act_clear, "pause": act_pause, "resume": act_resume,
                  "retry": act_retry, "test": act_test_print}[b.action]
            threading.Thread(target=self.run_action, args=(fn,), daemon=True).start()
            if self.mode == "menu":
                self.mode = "main"

    def run_action(self, fn):
        try:
            self.flash(fn(), GREY)
        except Exception as e:
            log.exception("action failed")
            self.flash(f"Failed: {e}", RED)

    def power(self, what: str):
        if what == "poweroff":
            self.message = "SHUTTING DOWN\nUnplug when the Pi's green light stops blinking\n(about 15 seconds)"
        else:
            self.message = "REBOOTING\nBack in about a minute"
        self.mode = "message"
        threading.Timer(1.0, lambda: subprocess.call(["systemctl", what])).start()

    def flash(self, text: str, color=GREY, secs=3.0):
        self.toast = (text, time.monotonic() + secs, color)

    # ---- loop

    def loop(self, fb: Framebuffer, touch: Touch):
        last = b""
        sd_notify("READY=1")
        while True:
            try:
                ev = self.events.get(timeout=0.4)
                self.handle(ev)
            except queue.Empty:
                pass
            except Exception:
                log.exception("input handling failed")
            if self.mode in ("menu", "info") and time.monotonic() - self.menu_since > MENU_TIMEOUT_S:
                self.mode = "main"
            self.touch_present = touch.present
            snap = self.collector.latest()
            img = self.render(snap)
            raw = img.tobytes()
            if raw != last:
                fb.show(img)
                last = raw
                self.dump_state(snap)
            sd_notify("WATCHDOG=1")

    def dump_state(self, s: Snapshot):
        """Simulator only (DNP_STATE_JSON=path): what the screen shows, for scripted tests."""
        path = os.environ.get("DNP_STATE_JSON")
        if not path:
            return
        title, sub, _ = headline(s)
        state = {"mode": self.mode, "title": title, "subtitle": sub, "prints_left": s.prints_left,
                 "queued": s.queued, "printed": s.printed, "paused": s.paused,
                 "armed": self.armed[0] if self.armed and time.monotonic() < self.armed[1] else None,
                 "toast": self.toast[0] if self.toast and time.monotonic() < self.toast[1] else None,
                 "buttons": {b.action: b.box for b in self.buttons}, "pid": os.getpid()}
        with open(path + ".tmp", "w") as f:
            json.dump(state, f)
        os.replace(path + ".tmp", path)


def system_stopping() -> bool:
    return run(["systemctl", "is-system-running"], timeout=2).strip() == "stopping"


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(threadName)s: %(message)s")
    if len(sys.argv) >= 3 and sys.argv[1] == "--screenshots":
        return screenshots(sys.argv[2])
    if len(sys.argv) >= 3 and sys.argv[1] == "--boot-frames":
        # --boot-frames DIR [WxH]: the raw splash and countdown strips drawn before Python can start.
        w, h = (int(v) for v in (sys.argv[3] if len(sys.argv) > 3 else f"{W}x{H}").split("x"))
        return write_boot_frames(sys.argv[2], w, h)
    fb = PngScreen(os.environ["DNP_FB_PNG"]) if os.environ.get("DNP_FB_PNG") else Framebuffer()
    collector = Collector()
    collector.start()
    app = App(collector)
    fifo = os.environ.get("DNP_TOUCH_FIFO")
    touch = FifoTouch(app.events, fifo) if fifo else Touch(app.events)
    touch.start()

    def stop(*_):
        if app.mode != "message":
            app.message = ("SHUTTING DOWN\nUnplug when the Pi's green light stops blinking" if system_stopping()
                           else "DISPLAY RESTARTING\nBack in a few seconds")
            app.mode = "message"
            fb.show(app.render(collector.latest()))
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    app.loop(fb, touch)


def screenshots(out: str):
    """Render sample screens so the layout can be checked without a Pi."""
    os.makedirs(out, exist_ok=True)
    net = {"host": "dnp-pi", "ip": "192.0.2.20", "iface": "eth0", "gw_ok": True, "signal": None}
    base = dict(cups_ok=True, queue_ok=True, usb=True, state=3, net=net, prints_left=612, printed=37)
    samples = {
        "ready": Snapshot(**base),
        "printing": Snapshot(**{**base, "state": 4, "queued": 2, "current_job": "Job 88: Session 0412"}),
        "low-media": Snapshot(**{**base, "prints_left": 23}),
        "out-of-paper": Snapshot(**{**base, "state": 5, "reasons": ["media-empty-error"], "prints_left": 0,
                                    "queued": 1}),
        "printer-off": Snapshot(**{**base, "usb": False, "power_warn": "LOW POWER"}),
        "paused": Snapshot(**{**base, "state": 5, "paused": True, "queued": 1}),
        "no-router": Snapshot(**{**base, "net": {**net, "gw_ok": False}}),
    }
    app = App(None)
    app.cfg["touch"] = {"swap_xy": False, "x0": 0, "x1": W, "y0": 0, "y1": H}
    for name, snap in samples.items():
        app.mode = "main"
        app.render(snap).resize((W * 2, H * 2), Image.LANCZOS).save(f"{out}/{name}.png")
    render_splash().resize((W * 2, H * 2), Image.LANCZOS).save(f"{out}/boot-splash.png")
    os.environ["DNP_UPTIME"] = "16"
    app.render(Snapshot(net={"host": "dnp-pi"})).resize((W * 2, H * 2), Image.LANCZOS) \
        .save(f"{out}/boot-early.png")
    os.environ["DNP_UPTIME"] = "21"
    app.render(Snapshot(cups_ok=True, queue_ok=True, usb=True, net={"host": "dnp-pi"})) \
        .resize((W * 2, H * 2), Image.LANCZOS).save(f"{out}/boot-late.png")
    del os.environ["DNP_UPTIME"]
    app.mode = "info"
    app.render(Snapshot(**{**base, "hw_status": "Idle", "hw_code": 0, "hw_media": "6x4 (PC)", "temp": 51.0,
                           "printer_info": {"Model": "DSRX1", "Serial Number": "SAMPLE000001",
                                            "Firmware Version": "DS-RX1 02.07", "Media Lot Code": "SAMPLE-LOT",
                                            "Native Prints Available on New Media": "700",
                                            "Lifetime Counter": "2837", "A Counter": "2822",
                                            "Matte Counter": "0"}})).resize((W * 2, H * 2), Image.LANCZOS) \
        .save(f"{out}/info.png")
    app.mode = "menu"
    app.render(samples["ready"]).resize((W * 2, H * 2), Image.LANCZOS).save(f"{out}/menu.png")
    app.mode, app.armed = "main", ("cancel", time.monotonic() + 10)
    app.render(samples["printing"]).resize((W * 2, H * 2), Image.LANCZOS).save(f"{out}/confirm.png")
    app.mode, app.armed = "calibrate", None
    app.render(samples["ready"]).resize((W * 2, H * 2), Image.LANCZOS).save(f"{out}/calibrate.png")
    print(f"wrote screenshots to {out}")


if __name__ == "__main__":
    main()
