#!/usr/bin/env python3
"""USB stick preparation for Raspberry Pi: pick a stick, pick a name, format, eject.

Start it as your normal user (no sudo):   python3 usb_prep.py

The window runs unprivileged. Only the formatting part is started as root, through
sudo (if it needs no password) or the desktop password dialog (pkexec).

Uses the Python standard library only, plus tools the old shell script already
needed: lsblk, wipefs, parted, mkfs.ext4, udisksctl.

Everything that happens is shown in the window and printed in the terminal.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import pwd
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

# ---------------------------------------------------------------- settings
PRESET_LABELS = ["usb_boot", "elancell", "rachel"]   # game stages 1, 2, 3
OTHER = "Other…"
SELECT = "Select name…"
ENTRY_HINT = f"Choose {OTHER} to type your own"
LOG_LINES = 500                 # the activity list in the window keeps this many lines
LARGE_DISK = 256 * 10**9        # from this size on, the confirmation warns extra
TEST_POINTS = 32                # places written and read back in the quick test
TEST_BLOCK = 64 * 1024
TEST_DEADLINE = 180             # seconds

STEPS = [
    ("check", "Check the stick"),
    ("unmount", "Unmount"),
    ("wipe", "Erase old file system"),
    ("test", "Write / read test"),
    ("partition", "Create partition"),
    ("format", "Format as ext4"),
    ("verify", "Verify result"),
    ("eject", "Eject safely"),
    ("cleanup", "Remove leftover folder"),
]

ENV = dict(os.environ, LC_ALL="C",
           PATH=os.environ.get("PATH", "") + ":/usr/local/sbin:/usr/sbin:/sbin:/usr/bin:/bin")


# ---------------------------------------------------------------- helpers
def run(cmd, timeout=15):
    """Run a command, return (exit code, combined output). Never raises, never hangs.

    A broken stick can leave a process unkillable inside the kernel, so after a
    timeout the process is abandoned instead of waited for.
    """
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=ENV, text=True, errors="replace")
    except OSError as e:
        return 127, f"{cmd[0]}: {e.strerror}"
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out.strip()
    except subprocess.TimeoutExpired:
        p.kill()
        try:
            p.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        return 124, f"{cmd[0]}: timed out after {timeout} s"


def human(size):
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.0f} {unit}" if unit in ("B", "KB", "MB") else f"{value:.1f} {unit}"
        value /= 1000
    return ""


def validate_label(text):
    """Return an error message, or None if the name is usable."""
    if not text:
        return "Enter a name."
    if text != text.strip():
        return "Remove spaces at the start or end."
    if re.search(r"\s", text):
        return "Spaces are not allowed. Use _ or - instead."
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        return "Only letters A-Z, digits, _ and - are allowed."
    if not re.match(r"[A-Za-z0-9]", text):
        return "Start with a letter or a digit."
    if len(text) > 16:
        return f"Too long: {len(text)} characters, ext4 allows 16."
    return None


def target_user():
    """The person using the program, also when it runs through sudo or pkexec."""
    uid = os.getuid()
    if uid == 0:
        uid = int(os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID") or 0)
    return pwd.getpwuid(uid)


def media_dirs(user):
    return [Path("/media") / user, Path("/run/media") / user]


def read_text(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""


# ---------------------------------------------------------------- mounts and disks
def read_mounts():
    """[(major:minor, mount point, source)] as the kernel sees them."""
    def unescape(s):
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)
    result = []
    for line in read_text("/proc/self/mountinfo").splitlines():
        left, _, right = line.partition(" - ")
        a, b = left.split(), right.split()
        if len(a) >= 5 and len(b) >= 2:
            result.append((a[2], unescape(a[4]), unescape(b[1])))
    return result


def lsblk_tree():
    cols = ("NAME,PATH,MAJ:MIN,TYPE,SIZE,RO,TRAN,VENDOR,MODEL,SERIAL,"
            "FSTYPE,LABEL,MOUNTPOINT,FSUSED")
    rc, out = run(["lsblk", "-J", "-b", "-o", cols], timeout=8)
    if rc:
        raise RuntimeError(out or f"lsblk failed with code {rc}")
    return json.loads(out)["blockdevices"]


def usb_parent(sys_path):
    """Walk up in /sys to the USB device that a disk or interface belongs to."""
    p = Path(os.path.realpath(sys_path))
    while p != p.parent:
        if (p / "idVendor").exists():
            return p
        p = p.parent
    return None


def describe_disk(node, mounts):
    name, path = node["name"], node["path"]
    parts, numbers, paths = [], set(), set()

    def walk(n, top):
        numbers.add(n["maj:min"])
        paths.add(n["path"])
        if not top or n.get("fstype"):
            parts.append({"path": n["path"], "size": int(n["size"] or 0),
                          "fstype": n.get("fstype"), "label": n.get("label"),
                          "used": int(n["fsused"]) if n.get("fsused") else None})
        points = [m[1] for m in mounts if m[0] == n["maj:min"] or m[2] == n["path"]]
        if n.get("mountpoint"):
            points.append(n["mountpoint"])          # also catches [SWAP]
        for child in n.get("children", []):
            points += walk(child, False)
        return points

    mounted = sorted(set(walk(node, True)))
    disk = {
        "path": path, "name": name, "size": int(node["size"] or 0),
        "read_only": str(node["ro"]).lower() in ("1", "true"),
        "vendor": (node.get("vendor") or "").strip(),
        "model": (node.get("model") or "").strip(),
        "serial": (node.get("serial") or "").strip(),
        "plug_id": read_text(f"/sys/block/{name}/diskseq"),   # new value on every plug-in
        "partitions": parts, "mounted": mounted,
        "usb_id": "", "usb_speed": "", "problem": None,
    }
    usb = usb_parent(f"/sys/block/{name}")
    if usb:
        disk["usb_id"] = read_text(usb / "idVendor") + ":" + read_text(usb / "idProduct")
        disk["usb_speed"] = read_text(usb / "speed")

    # Anything mounted outside the places for removable media means: not a spare stick.
    foreign = [m for m in mounted if not m.startswith(("/media/", "/run/media/", "/mnt/"))]
    if foreign:
        disk["problem"] = f"Protected: this disk is in use by the system ({', '.join(foreign)})."
    elif disk["size"] == 0:
        disk["problem"] = ("The stick is detected but reports no capacity. It is most likely "
                           "broken (or an empty card reader).")
    elif disk["read_only"]:
        disk["problem"] = ("The stick is write-protected. Check for a lock switch. Without one, "
                           "the stick has probably failed and locked itself.")
    return disk


def list_usb_disks():
    mounts = read_mounts()
    return [describe_disk(n, mounts) for n in lsblk_tree()
            if n["type"] == "disk" and n.get("tran") == "usb"]


def silent_usb_storage():
    """USB storage devices that are plugged in but never produced a disk."""
    disks = [os.path.realpath(p) + "/" for p in Path("/sys/block").glob("*")]
    silent = {}
    for cls in Path("/sys/bus/usb/devices").glob("*/bInterfaceClass"):
        if read_text(cls) != "08":
            continue
        dev = usb_parent(cls.parent)
        if dev and not any(d.startswith(f"{dev}/") for d in disks):
            title = f"{read_text(dev / 'manufacturer')} {read_text(dev / 'product')}".strip()
            silent[str(dev)] = title or read_text(dev / "idVendor") + ":" + read_text(dev / "idProduct")
    return silent


def kernel_messages(pattern, seconds=120):
    """Recent kernel log lines matching pattern. Empty if this user may not read the log."""
    rc, out = run(["dmesg"], timeout=5)
    if rc == 0:
        now = float((read_text("/proc/uptime") or "0").split()[0])
        lines = []
        for line in out.splitlines():
            m = re.match(r"\[\s*([\d.]+)\]\s*(.*)", line)
            if m and now - float(m.group(1)) <= seconds:
                lines.append(m.group(2))
    else:
        rc, out = run(["journalctl", "-k", "-q", "--no-pager", "-o", "cat",
                       "--since", f"{seconds} seconds ago"], timeout=5)
        lines = out.splitlines() if rc == 0 else []
    return [x for x in lines if re.search(pattern, x, re.I)][-6:]


USB_ERRORS = (r"usb.*(unable to enumerate|not accepting address|descriptor read.*error|"
              r"cannot enable|over-?current|device not responding)")


def find_leftovers(user):
    """Folders in /media/<user> that no longer belong to a connected stick."""
    mounts = {m[1]: m[2] for m in read_mounts()}
    found = []
    for base in media_dirs(user):
        try:
            entries = [e for e in os.scandir(base) if e.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for e in entries:
            source = mounts.get(e.path)
            if source is not None:
                if source.startswith("/dev/") and not os.path.exists(source):
                    found.append({"path": e.path, "kind": "stale"})
                continue
            try:
                kind = "files" if os.listdir(e.path) else "empty"
            except OSError:
                continue
            found.append({"path": e.path, "kind": kind})
    return found


def remove_leftover(path, user):
    """Remove one leftover folder. Never deletes files. Returns None or an error text."""
    if Path(path).parent not in media_dirs(user) or Path(path).name in ("", ".", ".."):
        return f"{path}: not a removable-media folder"
    entry = next((x for x in find_leftovers(user) if x["path"] == str(path)), None)
    if entry is None:
        return None                                  # gone already, or in use
    if entry["kind"] == "files":
        return (f"{path} contains files, so it was kept. They are stored on this computer, "
                "not on a stick.")
    if entry["kind"] == "stale":
        rc, out = run(["umount", "-l", path])
        if rc:
            return f"{path}: {out}"
    try:
        os.rmdir(path)                               # only ever succeeds on an empty folder
    except FileNotFoundError:
        pass
    except OSError as e:
        return f"{path}: {e.strerror}"
    return None


# ---------------------------------------------------------------- root part
class StepError(Exception):
    def __init__(self, message, detail=""):
        super().__init__(message)
        self.message, self.detail = message, detail


def explain(detail, device):
    """Turn tool output into a sentence that says what is wrong with the stick."""
    text = detail.lower()
    if not os.path.exists(f"/sys/block/{os.path.basename(device)}"):
        return ("The stick disconnected during the process. Try another USB port. If it "
                "happens again, the stick is broken.")
    if "timed out" in text:
        return "The stick stopped responding. It is probably broken."
    if "read-only" in text or "write-protect" in text or "write protect" in text:
        return "The stick refuses to be written (write-protected). It has probably failed."
    if "input/output error" in text or "i/o error" in text:
        return "The stick reports read/write errors. It is broken and should be replaced."
    if "no medium" in text:
        return "The stick reports no storage inside. It is broken."
    if "busy" in text or "in use" in text:
        return ("The stick is still in use. Close file managers, terminals and programs that "
                "have it open, then try again.")
    if "no such file or directory" in text and re.match(r"[\w.]+: ", detail):
        return f"The program '{detail.split(':')[0]}' is missing on this computer."
    return "This step failed. See the technical detail below."


class Worker:
    """Runs as root, reports every step as one JSON line on stdout."""

    def __init__(self, request):
        self.request = request
        self.device = request.get("device", "")
        self.user = target_user()
        self.step = "check"
        self.report: dict = {"steps": {}, "warnings": []}

    def emit(self, **event):
        try:
            print(json.dumps(event), flush=True)
        except OSError:
            pass                                     # window gone: finish the job anyway

    def status(self, state, text=""):
        self.report["steps"][self.step] = {"status": state, "info": text}
        self.emit(event="step", id=self.step, status=state, text=text)

    def warn(self, text):
        self.report["warnings"].append(text)

    def command(self, cmd, timeout=60):
        rc, out = run(cmd, timeout)
        if rc:
            raise StepError(explain(out, self.device), f"{' '.join(cmd)}\n{out} (code {rc})")
        return out

    def disk(self):
        try:
            found = next((d for d in list_usb_disks() if d["path"] == self.device), None)
        except RuntimeError as e:
            raise StepError("The list of disks could not be read. A broken stick may be "
                            "blocking it: unplug it and try again.", str(e))
        if not found:
            raise StepError("The stick is no longer connected.", f"{self.device} not found")
        return found

    # --- steps
    def do_check(self):
        problem = validate_label(self.request.get("label", ""))
        if problem:
            raise StepError(f"Invalid name: {problem}")
        self.label = self.request["label"]
        disk = self.disk()
        for key in ("plug_id", "size", "serial", "model"):
            if disk[key] != self.request["expect"].get(key):
                raise StepError("The connected stick is not the one you selected. "
                                "Nothing was changed. Select it again.", f"{key} differs")
        if disk["problem"]:
            raise StepError(disk["problem"])
        missing = [t for t in ("wipefs", "parted", "mkfs.ext4", "e2fsck", "blkid", "umount")
                   if not shutil.which(t, path=ENV["PATH"])]
        if missing:
            raise StepError(f"Missing programs: {', '.join(missing)}. Nothing was changed.",
                            "sudo apt install parted e2fsprogs util-linux")
        self.old_labels = [p["label"] for p in disk["partitions"] if p["label"]]
        self.size = disk["size"]
        return human(self.size)

    def do_unmount(self):
        count, out = 0, ""
        for attempt in range(6):
            disk = self.disk()
            if disk["problem"]:
                raise StepError(disk["problem"])
            if not disk["mounted"]:
                return f"{count} unmounted" if count else "was not mounted"
            sources = {m[1]: m[2] for m in read_mounts()}
            for point in disk["mounted"]:
                # udisks also removes the /media folder it created; umount does not
                rc, out = run(["udisksctl", "unmount", "--no-user-interaction",
                               "-b", sources.get(point, "")], 60)
                if rc:
                    rc, out = run(["umount", point], 60)
                count += rc == 0
            if attempt:
                time.sleep(1)
        raise StepError(explain(out, self.device), out)

    def do_wipe(self):
        for part in self.disk()["partitions"]:
            if part["path"] != self.device:
                self.command(["wipefs", "-a", part["path"]])
        self.command(["wipefs", "-a", self.device])

    def open_exclusive(self):
        for attempt in range(10):
            try:                                     # O_EXCL fails while any partition is in use
                return os.open(self.device, os.O_RDWR | os.O_EXCL)
            except OSError as e:
                if e.errno != errno.EBUSY or attempt == 9:
                    raise
                time.sleep(0.5)
        raise OSError(errno.EBUSY, "Device or resource busy")

    def write_read_test(self):
        last = (self.size - TEST_BLOCK) // 4096 * 4096
        # Evenly spread, plus powers of two: a fake with a typical real capacity wraps
        # those back onto offset 0 and is caught because the first block changed.
        offsets = sorted({last * i // (TEST_POINTS - 1) // 4096 * 4096
                          for i in range(TEST_POINTS)}
                         | {2**k for k in range(24, 50) if 2**k <= last})
        self.tested = len(offsets)
        fd = self.open_exclusive()
        try:
            blocks = {}
            for off in offsets:
                blocks[off] = os.urandom(TEST_BLOCK)
                if os.pwrite(fd, blocks[off], off) != TEST_BLOCK:
                    raise OSError(errno.EIO, "Input/output error (short write)")
            os.fsync(fd)
            fcntl.ioctl(fd, 0x1261)                  # BLKFLSBUF: read from the stick, not from RAM
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            return [off for off in offsets if os.pread(fd, TEST_BLOCK, off) != blocks[off]]
        finally:
            os.close(fd)

    def do_test(self):
        box = {}

        def target():
            try:
                box["bad"] = self.write_read_test()
            except OSError as e:
                box["error"] = str(e)
        t = threading.Thread(target=target, daemon=True)
        t.start()
        t.join(TEST_DEADLINE)
        if t.is_alive():
            raise StepError("The stick stopped responding. It is probably broken.",
                            f"write/read test exceeded {TEST_DEADLINE} s")
        if "error" in box:
            raise StepError(explain(box["error"], self.device), box["error"])
        if box["bad"]:
            raise StepError("The stick does not return the data written to it. It is broken, or "
                            "a fake with less capacity than it claims. Do not use it.",
                            f"{len(box['bad'])} of {self.tested} test blocks wrong, first at "
                            f"{human(box['bad'][0])}")
        return f"{self.tested} spots ok"

    def do_partition(self):
        self.command(["parted", "-s", self.device, "mklabel", "gpt"])
        self.command(["parted", "-s", "-a", "optimal", self.device,
                      "mkpart", "primary", "ext4", "0%", "100%"])
        parts = []
        for _ in range(20):
            run(["udevadm", "settle", "--timeout=5"], 10)
            parts = [p["path"] for p in self.disk()["partitions"] if p["path"] != self.device]
            if len(parts) == 1 and os.path.exists(parts[0]):
                self.partition = parts[0]
                return self.partition
            time.sleep(0.5)
        raise StepError("The new partition did not appear. Unplug the stick, plug it in again "
                        "and retry.", f"partitions seen: {parts}")

    def do_format(self):
        self.unmount_again()
        # root_owner: without it only root can write to the finished stick
        self.command(["mkfs.ext4", "-F", "-q", "-L", self.label, "-E",
                      f"root_owner={self.user.pw_uid}:{self.user.pw_gid}", self.partition], 900)
        return f"'{self.label}'"

    def do_verify(self):
        self.unmount_again()
        self.command(["blockdev", "--flushbufs", self.device], 120)
        self.command(["e2fsck", "-f", "-n", self.partition], 600)
        found = self.command(["blkid", "-p", "-o", "value", "-s", "LABEL", self.partition])
        if found != self.label:
            raise StepError("The name read back from the stick is wrong. It is probably broken.",
                            f"expected {self.label!r}, found {found!r}")
        return "file system clean"

    def unmount_again(self):
        """The desktop may auto-mount the stick at any time; undo that quietly."""
        self.do_unmount()

    def do_eject(self):
        out = ""
        gone = f"/sys/block/{os.path.basename(self.device)}"
        for _ in range(5):
            run(["udevadm", "settle", "--timeout=5"], 10)
            self.unmount_again()
            rc, out = run(["udisksctl", "power-off", "--no-user-interaction",
                           "-b", self.device], 60)
            if rc == 0:
                for _ in range(40):
                    if not os.path.exists(gone):
                        return "powered off"
                    time.sleep(0.25)
                break
            time.sleep(1)
        # Could not cut the power: make sure that at least nothing is pending or mounted.
        self.unmount_again()
        self.command(["blockdev", "--flushbufs", self.device], 120)
        self.warn("The stick is unmounted and all data is written, but its power could not be "
                  "switched off. " + out)
        self.status("warn", "unmounted only")
        return None

    def do_cleanup(self):
        removed, kept = [], []
        for name in dict.fromkeys([self.label] + self.old_labels):
            if "/" in name:
                continue
            for base in media_dirs(self.user.pw_name):
                path = str(base / name)
                if not os.path.isdir(path):
                    continue
                error = remove_leftover(path, self.user.pw_name)
                if error:
                    kept.append(error)
                elif not os.path.isdir(path):
                    removed.append(path)
        if kept:
            for text in kept:
                self.warn(text)
            self.status("warn", "folder kept")
            return None
        self.report["removed_folders"] = removed
        return "removed" if removed else "none left behind"

    # --- entry points
    def format(self):
        try:
            for self.step, _ in STEPS:
                self.status("run")
                info = getattr(self, "do_" + self.step)()
                if self.report["steps"][self.step]["status"] == "run":
                    self.status("ok", info or "")
            self.finish(True, f"'{self.label}' is ready. You can remove the stick now.")
        except Exception as e:                       # report everything, never die silently
            if not isinstance(e, StepError):
                e = StepError(explain(str(e), self.device), f"{type(e).__name__}: {e}")
            self.status("fail")
            base = re.escape(os.path.basename(self.device))
            self.report["kernel"] = kernel_messages(rf"\b{base}\d*\b|{USB_ERRORS}")
            message = e.message
            if self.step in ("eject", "cleanup"):
                message = ("The stick was formatted, but not ejected cleanly. Do not pull it "
                           "out yet. " + message)
            self.finish(False, message, e.detail)

    def cleanup(self):
        errors = [remove_leftover(p, self.user.pw_name) for p in self.request["paths"]]
        errors = [e for e in errors if e]
        self.finish(not errors, "\n".join(errors) or "Leftover folders removed.")

    def finish(self, ok, message, detail=""):
        self.emit(event="result", ok=ok, message=message, detail=detail, report=self.report)


def worker_main(argument):
    if os.geteuid() != 0:
        sys.exit("The worker part must run as root.")
    worker = Worker(json.loads(argument))
    if worker.request["op"] == "format":
        worker.format()
    else:
        worker.cleanup()
    sys.stdout.flush()
    os._exit(0)                                      # do not wait for a hung test thread


# ---------------------------------------------------------------- calling the root part
def root_prefix():
    if os.geteuid() == 0:
        return []
    if shutil.which("sudo") and run(["sudo", "-n", "true"], 5)[0] == 0:
        return ["sudo", "-n"]
    if shutil.which("pkexec"):
        return ["pkexec"]
    return None


def call_worker(request, on_event):
    """Start the root part and pass on its events. Always ends with a 'result' event."""
    def fail(message, detail=""):
        on_event({"event": "result", "ok": False, "message": message, "detail": detail,
                  "report": {"steps": {}, "warnings": []}})
    prefix = root_prefix()
    if prefix is None:
        return fail("Root rights are needed, but neither sudo nor pkexec can be used here.",
                    "Start it as: sudo python3 usb_prep.py")
    cmd = prefix + [sys.executable, "-I", os.path.abspath(__file__), "--worker", json.dumps(request)]
    noise = []
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace")
    except OSError as e:
        return fail("The formatting part could not be started.", str(e))
    assert p.stdout
    for line in p.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            noise.append(line.strip())
            continue
        on_event(event)
        if event["event"] == "result":
            return
    rc = p.wait()
    if prefix == ["pkexec"] and rc in (126, 127):
        return fail("No permission: the password dialog was cancelled or not available. "
                    "Nothing was changed.", "\n".join(noise[-5:]))
    fail("The formatting part stopped unexpectedly. The stick may be unusable until it is "
         "formatted again.", "\n".join(noise[-8:]) or f"exit code {rc}")


def scan():
    """Everything the window shows about connected sticks. Runs in a background thread."""
    result: dict = {"disks": [], "silent": {}, "kernel": [], "leftovers": [], "error": None}
    try:
        result["disks"] = list_usb_disks()
        result["silent"] = silent_usb_storage()
        if not result["disks"]:
            result["kernel"] = kernel_messages(USB_ERRORS)
        result["leftovers"] = find_leftovers(target_user().pw_name)
    except Exception as e:
        result["error"] = str(e)
    return result


# ---------------------------------------------------------------- window
TAG = "#dcebf1"
BG, CARD, TEXT, MUTED, LINE = "#eef1f4", "#ffffff", "#1b2733", "#5f6f7f", "#d5dce3"
ACCENT, GREEN, AMBER, RED = "#12688a", "#1d7a46", "#9a5b00", "#b3261e"
SPINNER = "◐◓◑◒"
MARKS = {"wait": ("○", MUTED), "run": ("▸", ACCENT), "ok": ("✓", GREEN),
         "warn": ("!", AMBER), "fail": ("✗", RED)}
LOG_STYLE = {"info": ("INFO", MUTED), "plug": ("PLUGGED IN", ACCENT), "gone": ("REMOVED", ACCENT),
             "ok": ("OK", GREEN), "warn": ("WARNING", AMBER), "fail": ("ERROR", RED)}
DETAILS = ["Device", "Capacity", "Model", "Serial", "Connection", "Contents", "Mounted at"]


class App:
    def __init__(self, root, tk, ttk, messagebox, font):
        self.root, self.tk, self.messagebox = root, tk, messagebox
        self.events: queue.Queue = queue.Queue()
        self.disks, self.leftovers, self.silent_since = [], [], {}
        self.selected: dict | None = None
        self.busy = False
        self.scanning, self.scan_started = False, 0.0
        self.names: dict = {}
        self.typed = ""                              # free text, kept while a preset is shown
        self.running, self.run_started, self.frame = "", 0.0, 0
        self.known_leftovers: set = set()
        self.build(tk, ttk, font)
        self.refresh()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.log("info", "Ready. Waiting for USB sticks.")
        self.start_scan()
        self.tick()

    # --- layout
    def build(self, tk, ttk, font):
        root = self.root
        root.title("USB stick preparation")
        root.configure(bg=BG)
        root.geometry("780x660")
        root.minsize(700, 460)
        base = font.nametofont("TkDefaultFont")
        base.configure(size=10)
        family = base.actual("family")
        bold, head = (family, 10, "bold"), (family, 12, "bold")

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TCombobox", padding=5, arrowsize=14, bordercolor=LINE)
        style.map("TCombobox", fieldbackground=[("disabled", BG), ("readonly", CARD)],
                  foreground=[("disabled", MUTED), ("readonly", TEXT)],
                  selectbackground=[("readonly", CARD)], selectforeground=[("readonly", TEXT)])
        style.configure("TEntry", padding=5, bordercolor=LINE)
        style.configure("Go.TButton", font=bold, padding=9, background=ACCENT,
                        foreground="#ffffff", bordercolor=ACCENT)
        style.map("Go.TButton", background=[("disabled", LINE), ("active", "#0d5270")],
                  foreground=[("disabled", MUTED)], bordercolor=[("disabled", LINE)])
        style.configure("Small.TButton", padding=4)
        style.configure("Run.Horizontal.TProgressbar", thickness=6, troughcolor=BG, background=ACCENT,
                        bordercolor=CARD, lightcolor=ACCENT, darkcolor=ACCENT)

        def label(parent, text="", color=TEXT, **kw):
            return tk.Label(parent, text=text, fg=color, bg=parent["bg"], anchor="w",
                            justify="left", **kw)

        def card(parent, title):
            f = tk.Frame(parent, bg=CARD, padx=14, pady=10, highlightthickness=1,
                         highlightbackground=LINE)
            label(f, title, font=head).pack(fill="x", pady=(0, 6))
            return f

        # result line at the bottom, always visible
        self.banner = tk.Frame(root, bg=BG, padx=14, pady=8)
        self.banner.pack(side="bottom", fill="x")
        self.banner_text = label(self.banner, font=bold)
        self.banner_text.pack(fill="x")

        # leftover folders, only shown when there are any
        self.left_bar = tk.Frame(root, bg=BG, padx=14)
        self.left_text = label(self.left_bar, color=AMBER)
        self.left_text.pack(side="left", fill="x", expand=True)
        self.left_button = ttk.Button(self.left_bar, text="Remove", style="Small.TButton",
                                      command=self.clean_leftovers)
        self.left_button.pack(side="right")

        body = tk.Frame(root, bg=BG, padx=12, pady=10)
        body.pack(side="top", fill="x")
        self.body = body
        body.columnconfigure(0, weight=3, uniform="c")
        body.columnconfigure(1, weight=2, uniform="c")
        body.rowconfigure(0, weight=1)

        # left: the stick
        left = card(body, "USB stick")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self.disk_box = ttk.Combobox(left, state="disabled")
        self.disk_box.pack(fill="x", pady=(0, 8))
        self.disk_box.bind("<<ComboboxSelected>>", self.on_select)
        tag = tk.Frame(left, bg=TAG, padx=12, pady=6)
        tag.pack(fill="x", pady=(0, 8))
        label(tag, "Current name", MUTED).pack(fill="x")
        self.name_big = label(tag, font=(family, 22, "bold"))
        self.name_big.pack(fill="x")
        grid = tk.Frame(left, bg=CARD)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        self.detail = {}
        for i, name in enumerate(DETAILS):
            label(grid, name, MUTED).grid(row=i, column=0, sticky="nw", padx=(0, 12), pady=2)
            self.detail[name] = label(grid, "–", wraplength=290)
            self.detail[name].grid(row=i, column=1, sticky="ew", pady=2)
        self.disk_note = label(left, color=RED, wraplength=400)
        self.disk_note.pack(fill="x", pady=(8, 0))

        # right: name, button, progress
        right = card(body, "New name")
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        self.preset = tk.StringVar(value=SELECT)
        self.preset_box = ttk.Combobox(right, state="readonly", textvariable=self.preset,
                                       values=PRESET_LABELS + [OTHER])
        self.preset_box.pack(fill="x")
        self.preset_box.bind("<<ComboboxSelected>>", self.on_preset)
        self.custom = tk.StringVar(value=ENTRY_HINT)
        self.custom.trace_add("write", lambda *_: self.on_text())
        self.entry = ttk.Entry(right, textvariable=self.custom, state="disabled")
        self.entry.pack(fill="x", pady=(6, 0))
        self.entry.bind("<Return>", lambda _e: self.start_format())
        self.name_note = label(right, color=RED, wraplength=260)
        self.name_note.pack(fill="x", pady=(2, 4))
        self.go = ttk.Button(right, text="Erase and format", style="Go.TButton",
                             command=self.start_format)
        self.go.pack(fill="x", pady=(0, 6))
        self.bar = ttk.Progressbar(right, mode="determinate", style="Run.Horizontal.TProgressbar")
        self.bar.pack(fill="x", pady=(0, 6))
        self.rows = {}
        for key, title in STEPS:
            row = tk.Frame(right, bg=CARD)
            row.pack(fill="x")
            mark = label(row, width=2)
            mark.pack(side="left")
            text = label(row, title)
            text.pack(side="left", fill="x")
            self.rows[key] = (mark, text, title)
        self.reset_steps()

        # activity: what was plugged in, removed, done or went wrong
        panel = card(root, "Activity")
        panel.pack(side="top", fill="both", expand=True, padx=12)
        scroll = ttk.Scrollbar(panel, orient="vertical")
        scroll.pack(side="right", fill="y")
        self.log_box = tk.Text(panel, height=5, wrap="word", state="disabled", bg=CARD, fg=TEXT,
                               font=base, relief="flat", borderwidth=0, highlightthickness=0,
                               yscrollcommand=scroll.set)
        self.log_box.pack(side="left", fill="both", expand=True)
        scroll.configure(command=self.log_box.yview)
        for state, (_tag, color) in LOG_STYLE.items():
            self.log_box.tag_configure(state, foreground=color, lmargin2=70)

        def rewrap(event):
            width = event.width - 24
            self.disk_note.configure(wraplength=max(200, width * 3 // 5 - 45))
            for w in self.detail.values():
                w.configure(wraplength=max(150, width * 3 // 5 - 150))
            self.name_note.configure(wraplength=max(150, width * 2 // 5 - 45))
            self.banner_text.configure(wraplength=width - 10)
        body.bind("<Configure>", rewrap)

    def set_step(self, key, state, info=""):
        if state == "run":
            self.running, self.run_started = key, time.monotonic()
        elif key == self.running:
            self.running = ""
        mark, text, title = self.rows[key]
        symbol, color = MARKS[state]
        mark.configure(text=symbol, fg=color)
        text.configure(text=f"{title} – {info}" if info else title,
                       fg=TEXT if state != "wait" else MUTED)

    def reset_steps(self):
        for key, _ in STEPS:
            self.set_step(key, "wait")

    def animate(self):
        """Spinner and running time on the active step, so a slow step does not look frozen."""
        if not self.busy or not self.running:
            return
        self.frame += 1
        mark, text, title = self.rows[self.running]
        seconds = int(time.monotonic() - self.run_started)
        mark.configure(text=SPINNER[self.frame % len(SPINNER)], fg=ACCENT)
        text.configure(text=f"{title} – {seconds} s", fg=ACCENT)
        self.show_banner(f"Working: {title}, {seconds} s. Do not unplug the stick.", ACCENT)

    def show_banner(self, text, color=MUTED):
        self.banner_text.configure(text=text, fg=color)

    def log(self, state, text):
        """One entry in the activity list and the same line in the terminal."""
        clock = time.strftime("%H:%M:%S")
        try:
            print(f"{clock}  {LOG_STYLE[state][0]:<10}  " + text.replace("\n", "\n" + " " * 22),
                  flush=True)
        except OSError:
            pass                                     # terminal was closed
        box = self.log_box
        box.configure(state="normal")
        box.insert("end", f"{clock}  {LOG_STYLE[state][0]}: {text}\n", state)
        extra = int(box.index("end-1c").split(".")[0]) - 1 - LOG_LINES
        if extra > 0:
            box.delete("1.0", f"{extra + 1}.0")
        box.configure(state="disabled")
        box.see("end")

    def set_note(self, text, state="fail"):
        if text and text != self.scan_note:
            self.log(state, text)
        self.scan_note = text

    def log_changes(self, old, new):
        """Report sticks that appeared, disappeared or whose name became readable."""
        before = {self.disk_id(d): d for d in old}
        after = {self.disk_id(d): d for d in new}
        for key, d in before.items():
            if key not in after:
                name = f", name '{self.names[key]}'" if self.names.get(key) else ""
                self.log("gone", self.disk_title(d) + name)
                self.names.pop(key, None)
        for key, d in after.items():
            name = self.disk_name(d)
            if key not in before:
                self.reset_steps()                   # marks of the previous stick are history
                self.show_banner("")
                self.log("plug", self.disk_title(d) + (f", name '{name}'" if name else ""))
                if d["problem"]:
                    self.log("fail", d["problem"])
            elif name and name != self.names.get(key):
                self.log("info", f"Name on {d['path']}: '{name}'")   # read a moment later
            self.names[key] = name

    # --- name
    def chosen_label(self):
        choice = self.preset.get()
        return self.custom.get() if choice == OTHER else "" if choice == SELECT else choice

    def on_text(self):
        if self.preset.get() == OTHER:
            self.typed = self.custom.get()
        self.refresh()

    def on_preset(self, _event=None):
        self.preset_box.selection_clear()
        choice = self.preset.get()
        self.custom.set(self.typed if choice == OTHER else choice)     # field follows the list
        self.refresh()
        if choice == OTHER:
            self.entry.focus_set()

    # --- stick
    def on_select(self, _event=None):
        self.disk_box.selection_clear()
        index = self.disk_box.current()
        if 0 <= index < len(self.disks):
            self.selected = self.disks[index]
        self.refresh()

    @staticmethod
    def disk_id(disk):
        return disk and (disk["path"], disk["plug_id"], disk["serial"], disk["size"])

    @staticmethod
    def disk_name(d):
        return ", ".join(p["label"] for p in d["partitions"] if p["label"])

    @staticmethod
    def disk_title(d):
        name = f"{d['vendor']} {d['model']}".strip() or "USB stick"
        return f"{name}  ·  {human(d['size'])}  ·  {d['path']}"

    def show_scan(self, result):
        if not result["error"]:
            self.log_changes(self.disks, result["disks"])
            self.disks = result["disks"]
        self.leftovers = result["leftovers"]
        folders = {x["path"]: x["kind"] for x in self.leftovers}
        for path in sorted(set(folders) - self.known_leftovers):
            self.log("warn", f"Folder without a stick: {path}"
                     + (" (contains files, will be kept)" if folders[path] == "files" else ""))
        self.known_leftovers = set(folders)
        keep = self.disk_id(self.selected)
        same = [d for d in self.disks if self.disk_id(d) == keep]
        # One stick is selected automatically; with several, the user has to choose.
        self.selected = same[0] if same else self.disks[0] if len(self.disks) == 1 else None

        now = time.monotonic()
        self.silent_since = {k: self.silent_since.get(k, now) for k in result["silent"]}
        dead = [result["silent"][k] for k, t in self.silent_since.items() if now - t > 8]
        note = ""
        if result["error"]:
            note = ("Reading the disks failed. A broken stick may be blocking it: unplug it.\n"
                    + result["error"])
        elif dead:
            note = (f"Plugged in but not usable: {', '.join(dead)}. The stick answers on USB but "
                    "offers no storage. Try another port; if it stays like this, it is broken.")
        elif result["silent"]:
            note = "New stick found, waiting for it to get ready…"
        elif result["kernel"]:
            note = ("A USB device was plugged in but could not be started. Try another port; if "
                    "it stays like this, it is broken.\n" + result["kernel"][-1])
        waiting = bool(result["silent"]) and not dead and not result["error"]
        self.set_note(note, "info" if waiting else "fail")
        self.refresh()

    scan_note = ""

    def refresh(self):
        """Bring all widgets in line with the current state."""
        d = self.selected
        titles = [f"{self.disk_name(x) or 'no name'}  ·  {self.disk_title(x)}" for x in self.disks]
        self.disk_box.configure(values=titles)
        name = self.disk_name(d) if d else ""
        self.name_big.configure(text=name or ("no name" if d else "–"),
                                fg=ACCENT if name else MUTED)
        if d:
            self.disk_box.set(f"{name or 'no name'}  ·  {self.disk_title(d)}")
        else:
            self.disk_box.set("Select a stick…" if self.disks else "No USB stick connected")
        self.disk_box.configure(state="readonly" if self.disks and not self.busy else "disabled")

        values = dict.fromkeys(DETAILS, "–")
        if d:
            speed = f" · {d['usb_speed']} Mbit/s" if d["usb_speed"] else ""
            contents = []
            for p in d["partitions"]:
                line = f"{p['fstype'] or 'no file system'}, {human(p['size'])}"
                if p["used"] is not None:
                    line += f", {human(p['used'])} used"
                contents.append(line)
            values = {
                "Device": d["path"], "Capacity": human(d["size"]),
                "Model": f"{d['vendor']} {d['model']}".strip() or "–",
                "Serial": d["serial"] or "–",
                "Connection": f"USB {d['usb_id']}{speed}",
                "Contents": "\n".join(contents[:4]) or "empty, no file system",
                "Mounted at": "\n".join(d["mounted"]) or "not mounted"}
        for name, value in values.items():
            self.detail[name].configure(text=value)

        note = (d["problem"] if d else "") or ""
        if not self.busy:
            note = "\n".join(x for x in (note, self.scan_note) if x)
        if not note and not self.disks and not self.busy:
            note = "Plug in a stick. If nothing appears after about 10 seconds, try another port."
        serious = bool(d and d["problem"]) or bool(self.scan_note)
        self.disk_note.configure(text=note, fg=RED if serious else MUTED)

        other = self.preset.get() == OTHER
        self.preset_box.configure(state="disabled" if self.busy else "readonly")
        self.entry.configure(state="normal" if other and not self.busy else "disabled")
        problem = validate_label(self.chosen_label())
        if not other:
            hint, color = f"For any other name choose {OTHER} in the list.", MUTED
        else:
            hint, color = problem or "", RED if self.custom.get() else MUTED
        self.name_note.configure(text=hint, fg=color)
        ready = d is not None and not d["problem"] and not problem and not self.busy
        self.go.configure(state="normal" if ready else "disabled",
                          text="Working, do not unplug…" if self.busy else "Erase and format")
        self.ready = ready

        removable = [x for x in self.leftovers if x["kind"] != "files"]
        if removable and not self.busy:
            names = ", ".join(x["path"] for x in removable[:3])
            more = f" and {len(removable) - 3} more" if len(removable) > 3 else ""
            self.left_text.configure(text=f"Leftover folders without a stick: {names}{more}")
            self.left_bar.pack(side="bottom", fill="x", before=self.body)
        else:
            self.left_bar.pack_forget()

    # --- background work
    def start_scan(self):
        self.scanning, self.scan_started = True, time.monotonic()
        threading.Thread(target=lambda: self.events.put({"event": "scan", "data": scan()}),
                         daemon=True).start()

    def tick(self):
        try:
            while True:
                self.handle(self.events.get_nowait())
        except queue.Empty:
            pass
        since = time.monotonic() - self.scan_started
        if not self.busy and not self.scanning and since > 2:
            self.start_scan()
        elif self.scanning and since > 15 and not self.busy:
            self.set_note("Reading the disks takes unusually long. A connected stick may be broken.")
            self.refresh()
        self.animate()
        self.root.after(150, self.tick)

    def handle(self, event):
        kind = event["event"]
        if kind == "scan":
            self.scanning = False
            if not self.busy:
                self.show_scan(event["data"])
        elif kind == "step":
            self.set_step(event["id"], event["status"], event["text"])
            if event["status"] != "run":
                title = dict(STEPS)[event["id"]]
                self.log(event["status"], f"{title}: {event['text']}" if event["text"] else title)
        elif kind == "result":
            self.finished(event)

    def launch(self, request):
        self.busy = True
        self.bar.configure(mode="indeterminate")
        self.bar.start(15)
        self.refresh()
        threading.Thread(target=call_worker, args=(request, self.events.put), daemon=True).start()

    def start_format(self):
        self.refresh()
        d, name = self.selected, self.chosen_label()
        if not self.ready or d is None:
            return
        text = (f"Everything on this stick will be erased:\n\n{self.disk_title(d)}\n"
                f"Serial: {d['serial'] or 'unknown'}\n\nNew name: {name}")
        if d["size"] >= LARGE_DISK:
            text += (f"\n\nCAUTION: {human(d['size'])} is large for a stick. "
                     "Make sure this is not an external hard disk.")
        if not self.messagebox.askyesno("Erase this stick?", text, icon="warning", default="no"):
            return
        self.reset_steps()
        self.show_banner("Working. Do not unplug the stick.", ACCENT)
        self.log("info", f"Formatting {self.disk_title(d)} as '{name}'")
        self.launch({"op": "format", "device": d["path"], "label": name,
                     "expect": {k: d[k] for k in ("plug_id", "size", "serial", "model")}})

    def clean_leftovers(self):
        if not self.busy:
            self.launch({"op": "cleanup",
                         "paths": [x["path"] for x in self.leftovers if x["kind"] != "files"]})

    def finished(self, event):
        self.busy, self.running = False, ""
        self.bar.stop()
        self.bar.configure(mode="determinate", value=0)
        report = event["report"]
        for text in report["warnings"]:
            self.log("warn", text)
        lines = [event["message"], event["detail"]] + report.get("kernel", [])
        self.log("ok" if event["ok"] else "fail", "\n".join(x for x in lines if x))
        color = RED if not event["ok"] else AMBER if report["warnings"] else GREEN
        self.show_banner(event["message"], color)
        if report["steps"].get("eject", {}).get("status") == "ok" and self.selected:
            # Powered off by us: not worth a second "removed" line.
            done = self.disk_id(self.selected)
            self.disks = [d for d in self.disks if self.disk_id(d) != done]
            self.names.pop(done, None)
            self.selected = None
        self.refresh()
        if not self.scanning:
            self.start_scan()

    def close(self):
        if self.busy:
            self.messagebox.showwarning("Still working", "Please wait until the stick is finished. "
                                        "Closing now could leave it unusable.")
        else:
            self.root.destroy()


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker_main(sys.argv[2])
        return
    try:
        import tkinter as tk
        from tkinter import font, messagebox, ttk
    except ImportError:
        sys.exit("Python's window toolkit is missing. Install it once with:\n"
                 "  sudo apt install python3-tk")
    try:
        root = tk.Tk(className="usb_prep")
    except tk.TclError as e:
        sys.exit(f"No desktop available for the window: {e}")
    try:
        root.iconphoto(True, tk.PhotoImage(file=str(Path(__file__).resolve().with_name("usb_prep.png"))))
    except tk.TclError:
        pass                                         # works without the icon file too
    App(root, tk, ttk, messagebox, font)
    root.mainloop()


if __name__ == "__main__":
    main()