#!/usr/bin/env python3
# pico_usb.py -- find the sandswing Pico by its pinned UID, on either Pi.
# CircuitPython's USB serial number is the board UID (as boot_out.txt's
# "UID:"), so the Pico is the USB device / disk / tty with that serial.
#
#   pico_usb.py wait     --timeout S [--uid U] [--usb-id VID:PID]
#       wait until the Pico is on USB here (exit EXIT_NOT_FOUND if not)
#   pico_usb.py mount    [--label CIRCUITPY] [--uid U] [--wait S]
#       which mount is the Pico's drive; one tab-separated line:
#         mount<TAB>/dev/sdb1<TAB>/media/u/CIRCUITPY<TAB>rw|ro
#         need<TAB>/dev/sdb1            (the Pico's drive, not mounted)
#         none
#       A stale CIRCUITPYn (device gone, or another board) is ignored and
#       said so on stderr.
#   pico_usb.py readback --timeout S [--uid U]
#       read the build stamp from the serial heartbeat on the data port
#       ("build=87fd39e project=sandswing built=..."); EXIT_NOT_FOUND if none
#
# --uid defaults to the pin file ~/.config/sandpico/<project>.uid (the one
# board_guard.py uses).  PICO_SYS_ROOT (tests) prefixes every /sys, /dev and
# /proc path.  Nothing here writes to the Pico or reads settings.json.
import argparse
import glob
import json
import os
import re
import select
import sys
import time

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_FOUND = 4

PROJECT = "sandswing"
LABEL = "CIRCUITPY"
USB_ID = "239a:8162"                   # Adafruit Pico 2 W (CircuitPython)
UID_DIR = os.path.join("~", ".config", "sandpico")
UID_SUFFIX = ".uid"
BOOT_OUT = "boot_out.txt"
UID_RX = re.compile(r"\bUID:([0-9A-Fa-f]+)")

SYS_USB = "/sys/bus/usb/devices"
SYS_TTY = "/sys/class/tty"
DEV_BY_ID = "/dev/disk/by-id"
DEV_BY_LABEL = "/dev/disk/by-label"
PROC_MOUNTS = "/proc/mounts"
PART_MARK = "-part"                    # by-id name of a partition
POLL_S = 0.5                           # how often wait / mount --wait look
AUTOMOUNT_GRACE_S = 30.0               # drive seen but not mounted: give the desktop this long
                                       # (over ssh udisksctl mount asks for a password)
DATA_PORT_INDEX = 1                    # CDC ports in interface order: console, data (boot.py)
READ_CHUNK = 4096
HEARTBEAT_KEYS = ("build", "project", "built")


def sysroot():
    return os.environ.get("PICO_SYS_ROOT", "/")


def R(path):
    return os.path.join(sysroot(), path.lstrip("/"))


def unR(path):
    """A path under PICO_SYS_ROOT back to the path it stands for."""
    root = os.path.realpath(sysroot())
    path = os.path.realpath(path)
    if root != "/" and (path == root or path.startswith(root + os.sep)):
        return "/" + os.path.relpath(path, root)
    return path


def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def pinned_uids(project, uid=None):
    if uid:
        return {uid.upper()}
    text = read(os.path.expanduser(os.path.join(UID_DIR, project + UID_SUFFIX)))
    uids = set()
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            uids.add(line.upper())
    return uids


# ---- USB devices -----------------------------------------------------------

def usb_devices():
    """[(sysfs dir, "vid:pid", serial)] of every USB device here."""
    out = []
    for d in sorted(glob.glob(os.path.join(R(SYS_USB), "*"))):
        vid, pid = read(os.path.join(d, "idVendor")), read(os.path.join(d, "idProduct"))
        if vid and pid:
            out.append((d, "%s:%s" % (vid.lower(), pid.lower()),
                        (read(os.path.join(d, "serial")) or "").upper()))
    return out


def find_pico(uids, usb_id=USB_ID):
    """-> (match or None, [(vid:pid, serial)] of same-id devices seen).
    With uids, only a device whose serial is one of them matches."""
    seen, match = [], None
    for d, vp, serial in usb_devices():
        if vp != usb_id.lower():
            continue
        seen.append((vp, serial))
        if match is None and (not uids or serial in uids):
            match = (d, vp, serial)
    return match, seen


# ---- the drive -------------------------------------------------------------

def _unescape(field):
    """/proc/mounts octal escapes (\\040 = space)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def read_mounts(text=None):
    """-> [(dev, mountpoint, options)] from /proc/mounts."""
    if text is None:
        text = read(R(PROC_MOUNTS)) or ""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 4:
            out.append((_unescape(parts[0]), _unescape(parts[1]), parts[3]))
    return out


def pico_devices(uids, label=LABEL):
    """-> ([partition devices of the Pico], how found).  By UID in
    /dev/disk/by-id; with no UID (or none there) the disk labelled LABEL."""
    devs = []
    if uids:
        for p in sorted(glob.glob(os.path.join(R(DEV_BY_ID), "usb-*"))):
            name = os.path.basename(p).upper()
            if PART_MARK.upper() in name and any(u in name for u in uids):
                dev = unR(os.path.realpath(p))
                if dev not in devs:
                    devs.append(dev)
        if devs:
            return devs, "uid"
    p = os.path.join(R(DEV_BY_LABEL), label)
    if os.path.lexists(p):
        return [unR(os.path.realpath(p))], "label"
    return [], "none"


def board_uid(mountpoint):
    m = UID_RX.search(read(os.path.join(mountpoint, BOOT_OUT)) or "")
    return m.group(1).upper() if m else None


def dev_exists(dev):
    return os.path.exists(R(dev))


def choose_mount(mounts, devs, uids, label=LABEL, uid_of=board_uid, exists=dev_exists):
    """-> (kind, dev, mountpoint, read_only, notes).  kind "mount" (use
    it), "need" (dev is the Pico's drive, not mounted) or "none"."""
    notes = []
    label_rx = re.compile(r"^%s\d*$" % re.escape(label))
    good = []
    for dev, mp, opts in mounts:
        named = bool(label_rx.match(os.path.basename(mp.rstrip("/"))))
        if dev not in devs:
            if named:
                why = "its device %s is gone" % dev if not exists(dev) else \
                      "%s is not the pinned Pico" % dev
                notes.append("ignoring stale mount %s (%s)" % (mp, why))
            continue
        uid = uid_of(mp)
        if uids and uid and uid not in uids:
            notes.append("ignoring %s: its boot_out.txt UID %s is not pinned" % (mp, uid))
            continue
        ro = "ro" in opts.split(",")
        good.append((ro, os.path.basename(mp.rstrip("/")) != label, len(mp), dev, mp))
    if good:
        ro, _, _, dev, mp = sorted(good)[0]
        if len(good) > 1:
            notes.append("the Pico is mounted %d times; using %s" % (len(good), mp))
        return "mount", dev, mp, ro, notes
    live = [d for d in devs if exists(d)]
    if live:
        return "need", live[0], None, False, notes
    return "none", None, None, False, notes


def locate(uids, label=LABEL):
    devs, how = pico_devices(uids, label)
    kind, dev, mp, ro, notes = choose_mount(read_mounts(), devs, uids, label)
    if uids and how == "label":
        notes.append("no disk with the pinned UID in %s; using the %s label" % (DEV_BY_ID, label))
    return kind, dev, mp, ro, notes


# ---- the data port ---------------------------------------------------------

def data_tty(uids):
    """/dev path of the Pico's usb_cdc data port, or None."""
    ports = []
    for t in sorted(glob.glob(os.path.join(R(SYS_TTY), "ttyACM*"))):
        iface = os.path.realpath(os.path.join(t, "device"))
        num = read(os.path.join(iface, "bInterfaceNumber"))
        serial = (read(os.path.join(os.path.dirname(iface), "serial")) or "").upper()
        if num is None or (uids and serial not in uids):
            continue
        ports.append((int(num, 16), "/dev/" + os.path.basename(t)))
    ports.sort()
    return ports[DATA_PORT_INDEX][1] if len(ports) > DATA_PORT_INDEX else None


def stamp_from_line(line):
    """The build stamp of one heartbeat line, or None."""
    try:
        doc = json.loads(line)
    except ValueError:
        return None
    body = doc.get("body") if isinstance(doc, dict) else None
    if isinstance(body, dict) and isinstance(body.get("build"), str):
        return {k: body.get(k) for k in HEARTBEAT_KEYS}
    return None


def read_heartbeat(path, timeout):
    import termios
    import tty
    fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        try:
            tty.setraw(fd)
        except termios.error:
            pass                       # not a tty (tests): read as a file
        buf, end = b"", time.monotonic() + timeout
        while time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], max(0.0, min(POLL_S, end - time.monotonic())))
            if not r:
                continue
            try:
                chunk = os.read(fd, READ_CHUNK)
            except BlockingIOError:
                continue
            if not chunk:
                time.sleep(POLL_S)
                continue
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                st = stamp_from_line(line.decode("utf-8", "replace"))
                if st:
                    return st
        return None
    finally:
        os.close(fd)


# ---- CLI -------------------------------------------------------------------

def cmd_wait(a, uids):
    end = time.monotonic() + a.timeout
    while True:
        match, seen = find_pico(uids, a.usb_id)
        if match:
            print("the Pico (%s, UID %s) is on USB here" % (match[1], match[2] or "?"))
            return EXIT_OK
        if time.monotonic() >= end:
            print("the Pico did not appear on USB here in %g s" % a.timeout, file=sys.stderr)
            if not uids:
                print("(no UID pinned: looking for any %s)" % a.usb_id, file=sys.stderr)
            for vp, serial in seen:
                print("  seen %s serial %s (not the pinned UID %s)"
                      % (vp, serial or "?", ", ".join(sorted(uids))), file=sys.stderr)
            return EXIT_NOT_FOUND
        time.sleep(POLL_S)


def cmd_mount(a, uids):
    end = time.monotonic() + a.wait
    need_since = None
    while True:
        kind, dev, mp, ro, notes = locate(uids, a.label)
        now = time.monotonic()
        if kind == "need" and need_since is None:
            need_since = now
        done = kind == "mount" or now >= end or (
            kind == "need" and now - need_since >= min(a.automount, a.wait))
        if done:
            break
        time.sleep(POLL_S)
    for n in notes:
        print("mount: " + n, file=sys.stderr)
    if kind == "mount":
        print("mount\t%s\t%s\t%s" % (dev, mp, "ro" if ro else "rw"))
    elif kind == "need":
        print("need\t%s" % dev)
    else:
        print("none")
    return EXIT_OK


def cmd_readback(a, uids):
    path = data_tty(uids)
    if path is None:
        print("no data port of the pinned Pico found here", file=sys.stderr)
        return EXIT_NOT_FOUND
    try:
        st = read_heartbeat(R(path), a.timeout)
    except OSError as e:
        print("could not read %s: %s" % (path, e.strerror), file=sys.stderr)
        return EXIT_NOT_FOUND
    if not st:
        print("no heartbeat with a build stamp on %s in %g s" % (path, a.timeout), file=sys.stderr)
        return EXIT_NOT_FOUND
    print(" ".join("%s=%s" % (k, st.get(k)) for k in HEARTBEAT_KEYS))
    return EXIT_OK


def main(argv):
    ap = argparse.ArgumentParser(prog="pico_usb.py")
    ap.add_argument("what", choices=("wait", "mount", "readback"))
    ap.add_argument("--uid", default=os.environ.get("PICO_UID") or None)
    ap.add_argument("--project", default=PROJECT)
    ap.add_argument("--usb-id", default=os.environ.get("PICO_USB_ID") or USB_ID)
    ap.add_argument("--label", default=os.environ.get("PICO_LABEL", LABEL))
    ap.add_argument("--timeout", type=float, default=0.0)
    ap.add_argument("--wait", type=float, default=0.0)
    ap.add_argument("--automount", type=float,
                    default=float(os.environ.get("DEPLOY_AUTOMOUNT_S") or AUTOMOUNT_GRACE_S))
    a = ap.parse_args(argv)
    uids = pinned_uids(a.project, a.uid)
    return {"wait": cmd_wait, "mount": cmd_mount, "readback": cmd_readback}[a.what](a, uids)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
