#!/usr/bin/env python3
"""End-to-end tests for the DNP print server running in an Incus test container
(built by sim/make-container.sh).

Runs on the container's HOST. Prints arrive over the network with ipptool, the way the booth iPad
sends them; taps go into the UI's touch FIFO; faults are injected by flipping the mock printer's files.

    python3 sim/run_tests.py [container] [only-test-substring]
Screenshots land in sim-results/<container>/.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time

CT = sys.argv[1] if len(sys.argv) > 1 else "dnp-pi"
ONLY = sys.argv[2] if len(sys.argv) > 2 else ""
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(os.getcwd(), "sim-results", CT)
os.makedirs(OUT, exist_ok=True)
results: list[tuple[str, bool, str]] = []
shot_n = [0]


def cx(cmd: str, check=False, timeout=120) -> str:
    p = subprocess.run(["sudo", "incus", "exec", CT, "--", "bash", "-c", cmd],
                       capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(f"{cmd}: {p.stderr.strip()}")
    return p.stdout.strip()


IP = cx("hostname -I").split()[0]
URI = f"ipp://{IP}:631/printers/dnp"


def state() -> dict:
    try:
        return json.loads(cx("cat /run/dnp/ui-state.json"))
    except ValueError:
        return {}


def wait(pred, timeout: float, what: str):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = state()
        try:
            if pred(last):
                return last
        except (KeyError, TypeError):
            pass
        time.sleep(0.5)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}; screen: "
                         f"{ {k: last.get(k) for k in ('mode', 'title', 'subtitle', 'queued', 'prints_left', 'toast')} if last else last}")


def wait_cmd(cmd: str, pattern: str, timeout: float, what: str) -> str:
    end = time.time() + timeout
    out = ""
    while time.time() < end:
        out = cx(cmd)
        if re.search(pattern, out):
            return out
        time.sleep(1)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}; last output: {out[-300:]!r}")


def shot(name: str):
    shot_n[0] += 1
    dest = f"{OUT}/{shot_n[0]:02d}-{name}.png"
    cx("cp /run/dnp/screen.png /root/shot.png")
    subprocess.run(["sudo", "incus", "file", "pull", "-q", f"{CT}/root/shot.png", dest], check=True)
    subprocess.run(["sudo", "chown", f"{os.getuid()}:{os.getgid()}", dest])


def tap_xy(x: int, y: int):
    cx(f"echo 'tap {x} {y}' > /run/dnp/touch.fifo")


def tap(action: str):
    s = wait(lambda s: action in s["buttons"], 10, f"button {action}")
    x0, y0, x1, y1 = s["buttons"][action]
    tap_xy((x0 + x1) // 2, (y0 + y1) // 2)


def confirm(action: str):
    tap(action)
    wait(lambda s: s["armed"] == action, 5, f"{action} armed")
    tap(action)


def mock(field: str, value):
    cx(f"echo {shlex.quote(str(value))} > /run/dnpmock/{field}")


def plug(on: bool):
    cx("touch /run/dnpmock/connected" if on else "rm -f /run/dnpmock/connected")


def ipp_print(name: str, media="w288h432") -> int:
    p = subprocess.run(["ipptool", "-t", "-d", f"job={name}", "-d", f"media={media}", "-f", PHOTO, URI,
                        os.path.join(HERE, "print-job.test")], capture_output=True, text=True, timeout=60)
    m = re.search(r"job-id\s*(?:\([^)]*\))?\s*=\s*(\d+)", p.stdout)
    if not m:
        raise AssertionError(f"Print-Job failed: {p.stdout[-400:]} {p.stderr[-200:]}")
    return int(m.group(1))


def job_state(job: int) -> int:
    out = cx(f"python3 -c 'import cups; print(cups.Connection().getJobAttributes({job})[\"job-state\"])'")
    return int(out) if out.isdigit() else -1


def wait_job(job: int, want: int, timeout: float):
    end = time.time() + timeout
    st = -1
    while time.time() < end:
        st = job_state(job)
        if st == want:
            return
        time.sleep(1)
    raise AssertionError(f"job {job} state {st}, wanted {want} within {timeout:.0f}s")


def printer_attr(name: str):
    return cx(f"python3 -c 'import cups; print(cups.Connection().getPrinterAttributes(\"dnp\").get(\"{name}\"))'")


def test(fn):
    if ONLY and ONLY not in fn.__name__:
        return fn
    print(f"--- {fn.__name__}: {fn.__doc__}", flush=True)
    t0 = time.time()
    try:
        detail = fn() or ""
        results.append((fn.__name__, True, f"{detail} ({time.time() - t0:.0f}s)"))
        print(f"    PASS {detail}", flush=True)
    except Exception as e:
        results.append((fn.__name__, False, str(e)))
        print(f"    FAIL {e}", flush=True)
        try:
            shot(f"FAIL-{fn.__name__}")
        except Exception:
            pass
    finally:
        reset()
    return fn


def reset():
    """Healthy printer, empty queue, unpaused, main screen."""
    plug(True)
    mock("fault", "none")
    mock("print_secs", 4)
    cx("[ -s /run/dnpmock/media ] && [ $(cat /run/dnpmock/media) -gt 0 ] || echo 700 > /run/dnpmock/media")
    cx("cancel -a dnp 2>/dev/null; rm -f /run/dnp/paused; cupsenable dnp; cupsaccept dnp")
    if state().get("mode") not in ("main", None):
        tap("back") if state().get("mode") == "menu" else None


# --------------------------------------------------------------------------- setup

cx("python3 -c \"from PIL import Image; Image.new('RGB',(1200,1800),(200,120,60)).save('/root/photo.jpg',quality=90)\"")
PHOTO = os.path.join(OUT, "photo.jpg")
subprocess.run(["sudo", "incus", "file", "pull", "-q", f"{CT}/root/photo.jpg", PHOTO], check=True)
subprocess.run(["sudo", "chown", f"{os.getuid()}:{os.getgid()}", PHOTO])
reset()


@test
def t01_boot_state():
    """services up, one cupsd, screen READY with prints left from ReportLevels"""
    assert cx("systemctl is-active cups dnp-ui dnp-heal.timer").split() == ["active"] * 3
    assert cx("pgrep -c -x cupsd") == "1", "more than one cupsd"
    s = wait(lambda s: s["title"] == "READY" and s["prints_left"] is not None, 180, "READY with prints left")
    shot("ready")
    return f"prints_left={s['prints_left']}"


@test
def t02_print_4x6_over_ipp():
    """a 4x6 sent like the app prints, shows PRINTING, completes, counts down"""
    before = state()
    mock("print_secs", 8)
    job = ipp_print("Session 0001")
    wait(lambda s: s["title"] == "PRINTING", 30, "PRINTING")
    shot("printing")
    wait_job(job, 9, 90)
    s = wait(lambda s: s["title"] == "READY" and s["printed"] == before["printed"] + 1, 20, "printed +1")
    opts = cx("tail -1 /run/dnpmock/printed.log")
    assert "w288h432" in opts and "div2" not in opts, opts
    return f"job {job}, prints_left {before['prints_left']} -> {s['prints_left']}"


@test
def t03_strip_media_reaches_driver():
    """media=w288h432-div2 (not listed in media-supported) still reaches Gutenprint"""
    job = ipp_print("Strips 0001", media="w288h432-div2")
    wait_job(job, 9, 90)
    opts = cx("tail -1 /run/dnpmock/printed.log")
    assert "w288h432-div2" in opts, f"driver got: {opts}"
    return "PageSize/media w288h432-div2 passed to the backend"


@test
def t04_pause_holds_and_heal_respects_it():
    """PAUSE stops the queue, the app sees it stopped, heal leaves it paused, RESUME prints"""
    confirm("pause")
    wait(lambda s: s["title"] == "PAUSED", 10, "PAUSED")
    job = ipp_print("Held while paused")
    shot("paused")
    assert printer_attr("printer-state") == "5", "IPP printer-state should be 5 (stopped)"
    time.sleep(45)  # two heal runs
    assert "disabled" in cx("lpstat -p dnp"), "heal re-enabled a paused queue"
    assert job_state(job) in (3, 4), "job should be held"
    tap("resume")
    wait_job(job, 9, 60)
    return "held through 2 heal runs, printed after RESUME"


@test
def t05_cancel_stuck_job():
    """CANCEL JOB kills a job that hangs in the backend"""
    mock("fault", "hang")
    job = ipp_print("Stuck")
    wait(lambda s: s["title"] == "PRINTING", 30, "PRINTING")
    confirm("cancel")
    wait_job(job, 7, 20)
    wait(lambda s: s["title"] == "READY", 20, "READY after cancel")
    return f"job {job} cancelled"


@test
def t06_clear_queue():
    """MENU > CLEAR QUEUE empties a queue of 3"""
    confirm("pause")
    jobs = [ipp_print(f"Queued {i}") for i in range(3)]
    wait(lambda s: s["queued"] == 3, 15, "3 queued")
    tap("menu")
    wait(lambda s: s["mode"] == "menu", 5, "menu")
    shot("menu")
    confirm("clear")
    wait(lambda s: s["queued"] == 0, 15, "queue empty")
    assert all(job_state(j) == 7 for j in jobs)
    return "3 cancelled"


@test
def t07_out_of_media():
    """media runs out: OUT OF PAPER on screen and media-empty over IPP; reload prints the held job"""
    mock("media", 0)
    job = ipp_print("No paper")
    wait(lambda s: s["title"] == "OUT OF PAPER", 40, "OUT OF PAPER")
    shot("out-of-paper")
    reasons = printer_attr("printer-state-reasons")
    assert "media-empty" in reasons, reasons
    mock("media", 700)
    wait_job(job, 9, 90)
    return f"IPP reasons {reasons}; printed after reload"


@test
def t08_paper_jam():
    """jam shows PAPER JAM; clearing it prints the job"""
    mock("fault", "jam")
    job = ipp_print("Jammed")
    wait(lambda s: s["title"] == "PAPER JAM", 40, "PAPER JAM")
    shot("jam")
    mock("fault", "none")
    wait_job(job, 9, 90)
    return "recovered"


@test
def t09_printer_off_then_on():
    """printer switched off: PRINTER OFF, job held; switched on: job prints (measures recovery time)"""
    plug(False)
    wait(lambda s: s["title"] == "PRINTER OFF", 10, "PRINTER OFF")
    shot("printer-off")
    job = ipp_print("While off")
    time.sleep(20)
    assert job_state(job) in (3, 4), f"job state {job_state(job)}, should be held"
    plug(True)
    t0 = time.time()
    wait_job(job, 9, 400)
    return f"printed {time.time() - t0:.0f}s after the printer came back"


@test
def t10_printer_swap():
    """a different printer (new serial) is adopted by dnp-queue and prints"""
    mock("serial", "MOCK0002")
    cx("systemctl start dnp-queue.service")
    out = cx("lpstat -v dnp")
    assert "MOCK0002" in out, out
    job = ipp_print("After swap")
    wait_job(job, 9, 60)
    mock("serial", "MOCK0001")
    cx("systemctl start dnp-queue.service")
    return out


@test
def t11_heal_reenables_stopped_queue():
    """a queue stopped by CUPS (not the operator) is re-enabled within ~20 s"""
    cx("cupsdisable -r 'simulated backend stop' dnp")
    t0 = time.time()
    wait_cmd("lpstat -p dnp", r"enabled", 60, "queue re-enabled")
    return f"re-enabled after {time.time() - t0:.0f}s"


@test
def t12_cups_killed():
    """cupsd killed with SIGKILL: back (socket activation / Restart=always) and printing"""
    old = cx("pgrep -x cupsd")
    cx("pkill -9 -x cupsd")
    t0 = time.time()
    wait_cmd("pgrep -x cupsd", r"^\d+$", 60, "one cupsd running")
    new = cx("pgrep -x cupsd")
    assert new != old, "cupsd pid unchanged"
    job = ipp_print("After CUPS crash")
    wait_job(job, 9, 60)
    wait(lambda s: s["title"] == "READY", 30, "READY again")
    return f"cupsd {old} -> {new}, printing again after {time.time() - t0:.0f}s"


@test
def t13_ui_crash_and_hang():
    """UI killed: restarted; UI frozen: systemd watchdog restarts it"""
    pid = state()["pid"]
    cx(f"kill -9 {pid}")
    s = wait(lambda s: s["pid"] != pid, 20, "new UI pid after kill")
    pid2 = s["pid"]
    cx(f"kill -STOP {pid2}")
    t0 = time.time()
    s = wait(lambda s: s["pid"] != pid2, 60, "watchdog restart after freeze")
    return f"crash -> pid {pid2}; freeze -> pid {s['pid']} after {time.time() - t0:.0f}s"


@test
def t14_calibration():
    """hold 6 s -> calibration; 4 taps on a swapped+inverted panel; buttons then map right"""
    cx("cp /etc/dnp/dnp-ui.json /root/cal-backup.json")
    try:
        cx("echo long > /run/dnp/touch.fifo")
        wait(lambda s: s["mode"] == "calibrate", 5, "calibrate mode")
        shot("calibrate")

        def raw(x, y):  # a panel with swapped axes, X inverted, offset and scaled like an XPT2046
            return int(300 + y / 320 * 3500), int(3900 - x / 480 * 3600)

        for tx, ty in [(40, 40), (440, 40), (440, 280), (40, 280)]:
            rx, ry = raw(tx, ty)
            tap_xy(rx, ry)
            time.sleep(0.6)
        wait(lambda s: s["mode"] == "main", 5, "back to main")
        cal = json.loads(cx("cat /etc/dnp/dnp-ui.json"))["touch"]
        x0, y0, x1, y1 = state()["buttons"]["menu"]
        tap_xy(*raw((x0 + x1) // 2, (y0 + y1) // 2))
        wait(lambda s: s["mode"] == "menu", 5, "MENU opened through calibrated touch")
        x0, y0, x1, y1 = state()["buttons"]["back"]
        tap_xy(*raw((x0 + x1) // 2, (y0 + y1) // 2))
        wait(lambda s: s["mode"] == "main", 5, "BACK through calibrated touch")
    finally:  # a failure here mustn't leave later tests with a miscalibrated screen
        cx("cp /root/cal-backup.json /etc/dnp/dnp-ui.json && systemctl restart dnp-ui")
        wait(lambda s: s["title"] == "READY", 30, "UI back with identity calibration")
    return f"swap_xy={cal['swap_xy']}"


@test
def t15_test_print_from_menu():
    """MENU > TEST PRINT prints a 4x6"""
    n = int(cx("wc -l < /run/dnpmock/printed.log") or 0)
    tap("menu")
    wait(lambda s: s["mode"] == "menu", 5, "menu")
    confirm("test")
    wait_cmd("wc -l < /run/dnpmock/printed.log", rf"^{n + 1}$", 60, "test print in mock log")
    return cx("tail -1 /run/dnpmock/printed.log | grep -o 'title=[^=]*bytes'")


@test
def t16_memory():
    """RAM use of the UI and CUPS (Pi 3B+ has 1 GB)"""
    ui = int(cx("ps -o rss= -p $(systemctl show -p MainPID --value dnp-ui)") or 0) // 1024
    cups = int(cx("ps -o rss= -C cupsd | head -1") or 0) // 1024
    assert ui < 120, f"UI uses {ui} MB"
    return f"UI {ui} MB, cupsd {cups} MB"


@test
def t17_reboot():
    """container reboot: everything comes back on its own"""
    subprocess.run(["sudo", "incus", "restart", CT], check=True, timeout=120)
    time.sleep(5)
    s = wait(lambda s: s["title"] == "READY", 120, "READY after reboot")
    job = ipp_print("After reboot")
    wait_job(job, 9, 60)
    return f"READY, printed={s['printed']} after reboot"


print("\n==== results for", CT)
for name, ok, detail in results:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
print(f"{sum(ok for _, ok, _ in results)}/{len(results)} passed; screenshots in {OUT}")
sys.exit(0 if all(ok for _, ok, _ in results) else 1)
