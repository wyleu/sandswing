# test_deploy_easy.py -- the one-command deploy from sandbells2:
# tools/deploy_stamp.py (the build stamp where there is no .git),
# tools/pico_usb.py (which mount / USB device / tty is the pinned Pico, on a
# fake /sys /dev /proc tree), tools/deploy.sh (stamp from build_stamp.txt;
# read-only drive: one "press RUN" retry) and tools/deploy-remote.sh
# (dirty refusal, --dry-run).  No ssh, no real Pico; HOME is a temp dir.
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import deploy_stamp as DS          # noqa: E402
import pico_usb as PU              # noqa: E402

SECRET = "hunter2-not-a-real-password"
BOARD_SETTINGS = {"wifi": {"ssid": "net", "password": SECRET},
                  "startup": {"program": "concentrator.py"}}
UID = "7091CDAB9DBD5305"
OTHER_UID = "0F8A68C934D3A61C"          # the sandtest Pico
USB_ID = "239a:8162"
RUN_TIMEOUT_S = 120
PTY_TIMEOUT_S = 60

results = []


def case(fn):
    try:
        fn()
        results.append(True)
        print("  ok  ", fn.__name__)
    except Exception as e:
        results.append(False)
        print("  FAIL", fn.__name__, repr(e))
    return fn


def git(root, *args):
    return subprocess.run(["git", "-C", root] + list(args), capture_output=True,
                          text=True, check=True).stdout.strip()


class Repo:
    """A temp git repo with src/ + tools/ (+ settings_example as settings.json)."""
    def __init__(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.join(self.tmp, "home")
        os.mkdir(self.home)
        self.root = os.path.join(self.tmp, "repo")
        shutil.copytree(os.path.join(ROOT, "src"), os.path.join(self.root, "src"),
                        ignore=shutil.ignore_patterns("__pycache__", "tests", "build_info.py",
                                                      "settings.json"))
        shutil.copytree(os.path.join(ROOT, "tools"), os.path.join(self.root, "tools"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        with open(os.path.join(self.root, ".gitignore"), "w") as f:
            f.write("src/settings.json\nsrc/build_info.py\nbuild_stamp.txt\n")
        git(self.root, "init", "-q")
        git(self.root, "add", "-A")
        git(self.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        shutil.copy(os.path.join(ROOT, "settings_example.json"),
                    os.path.join(self.root, "src", "settings.json"))
        self.short = git(self.root, "rev-parse", "--short=7", "HEAD")

    def copy(self, name="copy"):
        """raspberrypi's rsync copy: everything but .git."""
        dst = os.path.join(self.tmp, name)
        shutil.copytree(self.root, dst, ignore=shutil.ignore_patterns(".git"))
        return dst

    def edit(self, root, name="code.py"):
        with open(os.path.join(root, "src", name), "a") as f:
            f.write("\n# edited\n")

    def env(self, **kw):
        e = dict(os.environ, HOME=self.home)
        e.update(kw)
        return e

    def done(self):
        shutil.rmtree(self.tmp, True)


# ---- the stamp ---------------------------------------------------------------

@case
def test_stamp_written_from_git_and_used_by_the_copy_without_git():
    r = Repo()
    st = DS.write_stamp(r.root, host="sandbells2")
    assert st[DS.K_GIT] == r.short and st[DS.K_DIRTY] == "0", st
    cp = r.copy()
    got, source, note = DS.current(cp)
    assert source == DS.SOURCE_STAMP and got[DS.K_GIT] == r.short, (got, note)
    assert "sandbells2" in note, note
    assert DS.main(["build-info", cp, "sandswing", "2026-11-17T18:00:00Z"]) == 0
    text = open(os.path.join(cp, "src", "build_info.py")).read()
    assert 'GIT="%s"' % r.short in text and 'PROJECT="sandswing"' in text, text
    assert 'DESCRIBE="%s"' % r.short in text, text           # no tags: describe = hash
    r.done()


@case
def test_copy_edited_after_the_stamp_is_marked_plus():
    r = Repo()
    DS.write_stamp(r.root)
    cp = r.copy()
    r.edit(cp)
    got, _, note = DS.current(cp)
    assert got[DS.K_GIT] == r.short + "+" and "differs" in note, (got, note)
    r.done()


@case
def test_dirty_src_at_stamp_time_stays_plus_on_the_copy():
    r = Repo()
    r.edit(r.root)
    st = DS.write_stamp(r.root)
    assert st[DS.K_GIT] == r.short + "+" and st[DS.K_DIRTY] == "1", st
    got, _, _ = DS.current(r.copy())
    assert got[DS.K_GIT] == r.short + "+", got
    r.done()


@case
def test_git_wins_over_a_stale_stamp_and_no_stamp_is_unknown():
    r = Repo()
    DS.write_stamp(r.root)
    with open(os.path.join(r.root, "src", "code.py"), "a") as f:
        f.write("\n")
    git(r.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "next")
    new = git(r.root, "rev-parse", "--short=7", "HEAD")
    got, source, _ = DS.current(r.root)
    assert source == DS.SOURCE_GIT and got[DS.K_GIT] == new != r.short, got
    cp = r.copy()
    os.remove(os.path.join(cp, DS.STAMP_NAME))
    got, source, _ = DS.current(cp)
    assert source == DS.SOURCE_NONE and got[DS.K_GIT] == DS.UNKNOWN, got
    r.done()


def stale_git_copy(r):
    """raspberrypi's copy: the fresh rsync plus an old .git of its own
    (unrelated history rsync never updates)."""
    cp = r.copy("stale")
    git(cp, "init", "-q")
    git(cp, "add", "tools/files.txt")
    git(cp, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "old copy")
    return cp, git(cp, "rev-parse", "--short=7", "HEAD")


@case
def test_stale_git_plus_fresh_stamp_gives_the_stamp():
    r = Repo()
    DS.write_stamp(r.root)
    cp, old = stale_git_copy(r)
    got, source, note = DS.current(cp)
    assert source == DS.SOURCE_STAMP and got[DS.K_GIT] == r.short != old, (got, note)
    assert "own .git (HEAD %s) not used" % old in note, note
    r.edit(cp)                                         # changed since the stamp: "+"
    got, source, note = DS.current(cp)
    assert source == DS.SOURCE_STAMP and got[DS.K_GIT] == r.short + "+", (got, note)
    os.remove(os.path.join(cp, DS.STAMP_NAME))         # no stamp: git, said so
    got, source, note = DS.current(cp)
    assert source == DS.SOURCE_GIT and got[DS.K_GIT].startswith(old) and note.startswith("from git"), note
    r.done()


@case
def test_stamp_of_head_in_the_live_repo_is_used():
    r = Repo()
    DS.write_stamp(r.root)
    got, source, _ = DS.current(r.root)
    assert source == DS.SOURCE_STAMP and got[DS.K_GIT] == r.short, got
    r.done()


@case
def test_settings_json_never_digested():
    r = Repo()
    DS.write_stamp(r.root)
    cp = r.copy()
    with open(os.path.join(cp, "src", "settings.json"), "w") as f:
        json.dump(BOARD_SETTINGS, f)          # the copy's own settings differ: still clean
    got, _, _ = DS.current(cp)
    assert got[DS.K_GIT] == r.short, got
    assert SECRET not in open(os.path.join(r.root, DS.STAMP_NAME)).read()
    r.done()


def fake_board(tmp, uid=UID):
    dest = os.path.join(tmp, "CIRCUITPY")
    os.mkdir(dest)
    with open(os.path.join(dest, "boot_out.txt"), "w") as f:
        f.write("Adafruit CircuitPython 10.0.3; Pico 2 W\nUID:%s\n" % uid)
    with open(os.path.join(dest, "build_info.py"), "w") as f:
        f.write('GIT="abc1234"\nBUILT="x"\nPROJECT="sandswing"\n')
    with open(os.path.join(dest, "settings.json"), "w") as f:
        json.dump(BOARD_SETTINGS, f)
    return dest


@case
def test_deploy_from_the_copy_stamps_the_real_build():
    r = Repo()
    DS.write_stamp(r.root)
    cp = r.copy()
    dest = fake_board(r.tmp)
    p = subprocess.run(["bash", os.path.join(cp, "tools", "deploy.sh"), "--dest", dest],
                       capture_output=True, text=True, timeout=RUN_TIMEOUT_S, env=r.env(),
                       stdin=subprocess.DEVNULL)
    out = p.stdout + p.stderr
    assert p.returncode == 0, out
    assert SECRET not in out
    text = open(os.path.join(dest, "build_info.py")).read()
    assert 'GIT="%s"' % r.short in text, text
    assert "build: from build_stamp.txt" in out and "33ff692" not in out, out
    assert "Ctrl-D" not in out or "not Ctrl-D" in out, out
    r.done()


@case
def test_deploy_on_a_copy_with_a_stale_git_stamps_the_real_build():
    r = Repo()
    DS.write_stamp(r.root)
    cp, old = stale_git_copy(r)
    dest = fake_board(r.tmp)
    p = subprocess.run(["bash", os.path.join(cp, "tools", "deploy.sh"), "--dest", dest],
                       capture_output=True, text=True, timeout=RUN_TIMEOUT_S, env=r.env(),
                       stdin=subprocess.DEVNULL)
    out = p.stdout + p.stderr
    assert p.returncode == 0, out
    assert "build: from build_stamp.txt" in out and "build %s " % r.short in out, out
    assert 'GIT="%s"' % r.short in open(os.path.join(dest, "build_info.py")).read()
    assert SECRET not in out
    r.done()


# ---- read-only: one "press RUN" retry ------------------------------------------

FAKE_CP = r'''#!/bin/bash
# fails like a read-only CIRCUITPY while $RO_FLAG exists
last="${@: -1}"
if [[ -f "$RO_FLAG" && "$last" == "$RO_DEST"* ]]; then
  echo "cp: cannot create regular file '$last': Read-only file system" >&2
  exit 1
fi
exec /bin/cp "$@"
'''


def ro_rig(r):
    DS.write_stamp(r.root)
    cp = r.copy()
    dest = fake_board(r.tmp)
    bindir = os.path.join(r.tmp, "bin")
    os.mkdir(bindir)
    with open(os.path.join(bindir, "cp"), "w") as f:
        f.write(FAKE_CP)
    os.chmod(os.path.join(bindir, "cp"), 0o755)
    flag = os.path.join(r.tmp, "ro")
    open(flag, "w").close()
    env = r.env(PATH=bindir + os.pathsep + os.environ["PATH"], RO_FLAG=flag, RO_DEST=dest)
    return cp, dest, flag, env


@case
def test_read_only_without_a_terminal_says_press_run_and_stops():
    r = Repo()
    cp, dest, flag, env = ro_rig(r)
    p = subprocess.run(["bash", os.path.join(cp, "tools", "deploy.sh"), "--no-toml", "--dest", dest],
                       capture_output=True, text=True, timeout=RUN_TIMEOUT_S, env=env,
                       stdin=subprocess.DEVNULL)
    out = p.stdout + p.stderr
    assert p.returncode == 1 and "Read-only file system" in out, out
    assert "Press RUN on the concentrator" in out and "press Enter" not in out, out
    r.done()


def run_pty(argv, env, answers):
    """Run argv on a pty; each time a prompt in answers shows, press Enter
    (after its action).  -> (exit code, output)."""
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(argv[0], argv, env)
    out, todo, end = b"", list(answers), time.monotonic() + PTY_TIMEOUT_S
    while time.monotonic() < end:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        if todo and todo[0][0].encode() in out:
            todo.pop(0)[1]()
            os.write(fd, b"\n")
    _, status = os.waitpid(pid, 0)
    os.close(fd)
    return os.waitstatus_to_exitcode(status), out.decode("utf-8", "replace")


@case
def test_read_only_asks_for_run_once_then_copies():
    r = Repo()
    cp, dest, flag, env = ro_rig(r)
    code, out = run_pty(["bash", os.path.join(cp, "tools", "deploy.sh"), "--no-toml", "--dest", dest],
                        env, [("Press RUN on the concentrator, then press Enter",
                               lambda: os.remove(flag))])
    assert code == 0, out
    assert out.count("Press RUN on the concentrator, then press Enter") == 1, out
    assert 'GIT="%s"' % r.short in open(os.path.join(dest, "build_info.py")).read()
    assert SECRET not in out
    r.done()


@case
def test_read_only_twice_stops_after_one_retry():
    r = Repo()
    cp, dest, flag, env = ro_rig(r)
    code, out = run_pty(["bash", os.path.join(cp, "tools", "deploy.sh"), "--no-toml", "--dest", dest],
                        env, [("Press RUN on the concentrator, then press Enter", lambda: None)])
    assert code == 1 and "still read-only after a RUN press" in out, out
    assert out.count("then press Enter") == 1, out
    r.done()


# ---- which mount -----------------------------------------------------------------

def no_uid(mp):
    return None


@case
def test_stale_circuitpy_ignored_for_the_pico_on_circuitpy1():
    # today's case: the old mount kept /media/wyleu/CIRCUITPY, the Pico is sdd1 on CIRCUITPY1
    mounts = [("/dev/sdb1", "/media/wyleu/CIRCUITPY", "rw,nosuid"),
              ("/dev/sdd1", "/media/wyleu/CIRCUITPY1", "rw,nosuid")]
    kind, dev, mp, ro, notes = PU.choose_mount(mounts, ["/dev/sdd1"], {UID}, uid_of=no_uid,
                                               exists=lambda d: d == "/dev/sdd1")
    assert (kind, dev, mp, ro) == ("mount", "/dev/sdd1", "/media/wyleu/CIRCUITPY1", False), (kind, mp)
    assert any("stale mount /media/wyleu/CIRCUITPY " in n and "gone" in n for n in notes), notes


@case
def test_other_boards_drive_is_not_chosen():
    mounts = [("/dev/sdc1", "/media/wyleu/CIRCUITPY", "rw"),      # sandtest Pico
              ("/dev/sdb1", "/media/wyleu/CIRCUITPY1", "rw")]
    kind, dev, mp, _, notes = PU.choose_mount(mounts, ["/dev/sdb1"], {UID}, uid_of=no_uid,
                                              exists=lambda d: True)
    assert (kind, mp) == ("mount", "/media/wyleu/CIRCUITPY1"), (kind, mp)
    assert any("not the pinned Pico" in n for n in notes), notes
    # and a drive whose boot_out.txt UID is another board's, even on the device found
    kind, _, _, _, notes = PU.choose_mount([("/dev/sdb1", "/media/wyleu/CIRCUITPY", "rw")],
                                           ["/dev/sdb1"], {UID}, uid_of=lambda mp: OTHER_UID,
                                           exists=lambda d: True)
    assert kind == "need" and any("not pinned" in n for n in notes), (kind, notes)


@case
def test_read_only_flag_unmounted_and_nothing():
    kind, _, _, ro, _ = PU.choose_mount([("/dev/sdb1", "/media/u/CIRCUITPY", "ro,nosuid")],
                                        ["/dev/sdb1"], {UID}, uid_of=no_uid, exists=lambda d: True)
    assert kind == "mount" and ro, (kind, ro)
    # mounted twice: the rw one
    kind, _, mp, ro, _ = PU.choose_mount([("/dev/sdb1", "/media/u/CIRCUITPY1", "ro"),
                                          ("/dev/sdb1", "/media/u/CIRCUITPY", "rw")],
                                         ["/dev/sdb1"], {UID}, uid_of=no_uid, exists=lambda d: True)
    assert mp == "/media/u/CIRCUITPY" and not ro, mp
    assert PU.choose_mount([], ["/dev/sdb1"], {UID}, exists=lambda d: True)[:2] == ("need", "/dev/sdb1")
    assert PU.choose_mount([("/dev/sdd1", "/media/u/CIRCUITPY1", "rw")], [], {UID},
                           exists=lambda d: False)[0] == "none"


class FakeSys:
    """PICO_SYS_ROOT tree: /dev, /dev/disk/by-id, /proc/mounts, /sys USB + tty."""
    def __init__(self):
        self.root = tempfile.mkdtemp()
        for d in ("dev/disk/by-id", "dev/disk/by-label", "proc", "sys/bus/usb/devices",
                  "sys/class/tty", "media"):
            os.makedirs(os.path.join(self.root, d))
        self.mounts = []

    def p(self, path):
        return os.path.join(self.root, path.lstrip("/"))

    def disk(self, name, serial, label="CIRCUITPY"):
        open(self.p("/dev/" + name), "w").close()
        os.symlink("../../" + name, self.p("/dev/disk/by-id/usb-Adafruit_Pico_2_W_%s-0:0-part1" % serial))
        lbl = self.p("/dev/disk/by-label/" + label)
        if os.path.lexists(lbl):
            os.remove(lbl)
        os.symlink("../../" + name, lbl)

    def mount(self, dev, mp, opts="rw,nosuid", uid=None):
        path = self.p(mp)
        os.makedirs(path, exist_ok=True)
        if uid:
            with open(os.path.join(path, "boot_out.txt"), "w") as f:
                f.write("UID:%s\n" % uid)
        self.mounts.append("%s %s vfat %s 0 0" % (dev, path.replace(" ", "\\040"), opts))
        with open(self.p("/proc/mounts"), "w") as f:
            f.write("\n".join(self.mounts) + "\n")
        return path

    def usb(self, bus, serial, usb_id=USB_ID, ttys=()):
        d = self.p("/sys/bus/usb/devices/" + bus)
        os.makedirs(d)
        vid, pid = usb_id.split(":")
        for name, val in (("idVendor", vid), ("idProduct", pid), ("serial", serial)):
            open(os.path.join(d, name), "w").write(val + "\n")
        for num, tty in ttys:
            iface = os.path.join(d, "%s:1.%d" % (bus, num))
            os.makedirs(iface)
            open(os.path.join(iface, "bInterfaceNumber"), "w").write("%02x\n" % num)
            t = self.p("/sys/class/tty/" + tty)
            os.makedirs(t)
            os.symlink(iface, os.path.join(t, "device"))

    def run(self, *args, **env):
        e = dict(os.environ, PICO_SYS_ROOT=self.root, HOME=self.root)
        e.pop("PICO_UID", None)
        e.update(env)
        return subprocess.run([sys.executable, os.path.join(ROOT, "tools", "pico_usb.py")] + list(args),
                              capture_output=True, text=True, timeout=RUN_TIMEOUT_S, env=e)

    def done(self):
        shutil.rmtree(self.root, True)


@case
def test_mount_cli_on_a_fake_tree():
    fs = FakeSys()
    fs.disk("sdd1", UID)
    fs.mount("/dev/sdb1", "/media/wyleu/CIRCUITPY")                 # stale: sdb1 is gone
    good = fs.mount("/dev/sdd1", "/media/wyleu/CIRCUITPY1", uid=UID)
    p = fs.run("mount", "--uid", UID)
    assert p.stdout.strip() == "mount\t/dev/sdd1\t%s\trw" % good, (p.stdout, p.stderr)
    assert "ignoring stale mount" in p.stderr, p.stderr
    # a path with a space survives /proc/mounts' \040
    fs2 = FakeSys()
    fs2.disk("sdb1", UID)
    sp = fs2.mount("/dev/sdb1", "/media/wyleu/CIRCUITPY", opts="ro")
    os.rename(sp, sp + " X")
    fs2.mounts[-1] = fs2.mounts[-1].replace("CIRCUITPY ", "CIRCUITPY\\040X ", 1)
    open(fs2.p("/proc/mounts"), "w").write("\n".join(fs2.mounts) + "\n")
    p = fs2.run("mount", "--uid", UID)
    assert p.stdout.strip().endswith(sp + " X\tro"), p.stdout
    fs.done()
    fs2.done()


@case
def test_mount_cli_pin_file_and_unmounted_drive():
    fs = FakeSys()
    os.makedirs(fs.p("/.config/sandpico"))
    open(fs.p("/.config/sandpico/sandswing.uid"), "w").write("# pin\n%s\n" % UID.lower())
    fs.disk("sdb1", UID)
    p = fs.run("mount")
    assert p.stdout.strip() == "need\t/dev/sdb1", (p.stdout, p.stderr)
    fs.done()


@case
def test_wait_finds_the_pinned_pico_not_the_sandtest_one():
    fs = FakeSys()
    fs.usb("3-1", OTHER_UID)
    p = fs.run("wait", "--uid", UID, "--timeout", "0")
    assert p.returncode == PU.EXIT_NOT_FOUND and OTHER_UID in p.stderr, p.stderr
    fs.usb("3-2", UID.lower())
    p = fs.run("wait", "--uid", UID, "--timeout", "0")
    assert p.returncode == 0 and UID in p.stdout, (p.stdout, p.stderr)
    p = fs.run("wait", "--timeout", "0", PICO_UID=UID)            # from the environment
    assert p.returncode == 0, p.stderr
    fs.done()


@case
def test_readback_reads_the_build_from_the_data_port():
    fs = FakeSys()
    fs.usb("3-1", OTHER_UID, ttys=((0, "ttyACM0"), (2, "ttyACM1")))
    fs.usb("3-2", UID, ttys=((0, "ttyACM2"), (2, "ttyACM3")))
    lines = ['{"t":"led","n":1}',
             'garbage',
             json.dumps({"schema": "sand.panel/v1", "body": {"build": "87fd39e", "project": "sandswing",
                                                             "built": "2026-11-17T18:00:00Z"}})]
    open(fs.p("/dev/ttyACM3"), "w").write("\n".join(lines) + "\n")
    open(fs.p("/dev/ttyACM1"), "w").write("")
    p = fs.run("readback", "--uid", UID, "--timeout", "2")
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == "build=87fd39e project=sandswing built=2026-11-17T18:00:00Z", p.stdout
    assert PU.data_tty({"FFFF"}) is None
    fs.done()


# ---- deploy-remote.sh ---------------------------------------------------------------

def remote(r, *args):
    return subprocess.run(["bash", os.path.join(r.root, "tools", "deploy-remote.sh")] + list(args),
                          capture_output=True, text=True, timeout=RUN_TIMEOUT_S,
                          env=r.env(PICO_UID=UID), stdin=subprocess.DEVNULL)


@case
def test_remote_refuses_dirty_tracked_files_before_anything():
    r = Repo()
    r.edit(r.root)
    p = remote(r)
    out = p.stdout + p.stderr
    assert p.returncode == 1 and "commit them first" in out and "src/code.py" in out, out
    assert not os.path.exists(os.path.join(r.root, DS.STAMP_NAME))
    assert "ssh" not in out.split("Stopped")[0].split("== 1.")[-1]
    r.done()


@case
def test_remote_needs_a_terminal_and_dry_run_prints_the_steps():
    r = Repo()
    p = remote(r)
    assert p.returncode == 2 and "run this in a terminal" in p.stderr, p.stdout + p.stderr
    p = remote(r, "--dry-run")
    out = p.stdout
    assert p.returncode == 0, out + p.stderr
    for want in ("rsync -a --exclude src/settings.json --exclude .git",
                 "systemctl --user stop pico-log",
                 "(asks) Move the Pico USB to raspberrypi, then press Enter",
                 "./tools/deploy.sh",
                 "(asks) Press RUN, move the USB back to",
                 "systemctl --user start pico-log",
                 "sudo systemctl restart sandbells-ingest-serial sandbells-ingest-midi",
                 "would stamp %s" % r.short,
                 "dry run: nothing was done"):
        assert want in out, (want, out)
    assert not os.path.exists(os.path.join(r.root, DS.STAMP_NAME))
    p = subprocess.run(["bash", os.path.join(r.root, "tools", "deploy-remote.sh"), "--dry-run"],
                       capture_output=True, text=True, timeout=RUN_TIMEOUT_S,
                       env=r.env(DEPLOY_HOST="pi@otherpi", DEPLOY_DIR="~/sw"))
    assert "pi@otherpi:sw/" in p.stdout and "to otherpi, then press Enter" in p.stdout, p.stdout
    r.done()


n_fail = results.count(False)
print("\n%d passed, %d failed" % (len(results) - n_fail, n_fail))
sys.exit(1 if n_fail else 0)
