#!/usr/bin/env python3
# deploy_stamp.py -- which build is this tree?  The answer deploy.sh writes
# into src/build_info.py (GIT, the short hash, "+" when src/ differs from it).
#
# build_stamp.txt answers first: deploy-remote.sh writes it on sandbells2
# from git just before the rsync, and raspberrypi's copy may hold an old .git
# of its own that rsync never updates (it stamped "33ff692+").  git answers
# only with no stamp, or when the stamp is older than this repo's own HEAD:
#
#   python3 tools/deploy_stamp.py write ROOT        # sandbells2: write the stamp
#   python3 tools/deploy_stamp.py hash ROOT         # print GIT ("87fd39e", "87fd39e+")
#   python3 tools/deploy_stamp.py build-info ROOT PROJECT BUILT
#                                   # write ROOT/src/build_info.py, print GIT
#
# The stamp also holds a digest of the deployed files (tools/files.txt), so a
# copy edited after the rsync is stamped "+" as a dirty checkout would be.
# Nothing here reads src/settings.json (it holds the Wi-Fi password).
import hashlib
import os
import subprocess
import sys
import time

STAMP_NAME = "build_stamp.txt"          # in the repo root, gitignored
FILES_LIST = os.path.join("tools", "files.txt")
SRC = "src"
BUILD_INFO = "build_info.py"
NEVER_DIGESTED = ("settings.json", BUILD_INFO)   # secrets / generated
DIRTY_MARK = "+"
UNKNOWN = "unknown"
SHORT_HASH = 7                           # git's default short hash length
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# stamp keys
K_GIT, K_COMMIT, K_DESCRIBE, K_DIRTY, K_DIGEST, K_WRITTEN, K_HOST = (
    "GIT", "COMMIT", "DESCRIBE", "DIRTY", "DIGEST", "WRITTEN", "HOST")
SOURCE_GIT, SOURCE_STAMP, SOURCE_NONE = "git", "stamp", "none"


def _git(root, *args):
    """git output (stripped) or None when git or the repo is not there."""
    try:
        p = subprocess.run(["git", "-C", root] + list(args), capture_output=True, text=True)
    except OSError:
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def _git_ok(root, *args):
    try:
        return subprocess.run(["git", "-C", root] + list(args),
                              capture_output=True).returncode == 0
    except OSError:
        return False


def deployed_files(root):
    """The names in tools/files.txt (comments and blanks skipped)."""
    names = []
    with open(os.path.join(root, FILES_LIST)) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                names.append(line)
    return names


def src_digest(root):
    """sha256 over the deployed src/ files (name and bytes), sorted."""
    h = hashlib.sha256()
    for name in sorted(set(deployed_files(root))):
        if name in NEVER_DIGESTED:
            continue
        path = os.path.join(root, SRC, name)
        h.update(name.encode() + b"\0")
        try:
            with open(path, "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(b"\0missing\0")
        h.update(b"\0")
    return h.hexdigest()


def is_git(root):
    return _git(root, "rev-parse", "--short=%d" % SHORT_HASH, "HEAD") is not None


def tracked_dirty(root):
    """Tracked files with uncommitted changes (git status lines), [] if clean."""
    out = _git(root, "status", "--porcelain", "--untracked-files=no")
    return [l for l in (out or "").splitlines() if l.strip()]


def from_git(root):
    """-> stamp dict from git.  DIRTY: src/ differs from HEAD (as deploy.sh
    always marked it)."""
    short = _git(root, "rev-parse", "--short=%d" % SHORT_HASH, "HEAD")
    if short is None:
        return None
    dirty = not _git_ok(root, "diff", "--quiet", "HEAD", "--", SRC)
    return {
        K_GIT: short + (DIRTY_MARK if dirty else ""),
        K_COMMIT: _git(root, "rev-parse", "HEAD") or UNKNOWN,
        K_DESCRIBE: _git(root, "describe", "--tags", "--always", "--dirty") or short,
        K_DIRTY: "1" if dirty else "0",
        K_DIGEST: src_digest(root),
    }


def read_stamp(root):
    path = os.path.join(root, STAMP_NAME)
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return None
    out = {}
    for line in text.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out if out.get(K_GIT) else None


def write_stamp(root, host=None, now=None):
    """Write ROOT/build_stamp.txt from git.  -> the dict, or None (no git)."""
    st = from_git(root)
    if st is None:
        return None
    st[K_WRITTEN] = time.strftime(TIME_FORMAT, time.gmtime(now))
    st[K_HOST] = host or os.uname().nodename
    lines = ["# written by tools/deploy-remote.sh; read by tools/deploy.sh where there is no .git"]
    lines += ["%s=%s" % (k, st[k]) for k in (K_GIT, K_COMMIT, K_DESCRIBE, K_DIRTY,
                                             K_DIGEST, K_WRITTEN, K_HOST)]
    with open(os.path.join(root, STAMP_NAME), "w") as f:
        f.write("\n".join(lines) + "\n")
    return st


def stamp_is_older_than_head(root, st):
    """True when this checkout's own git has the stamp's commit as a strict
    ancestor of HEAD: a stamp left behind in a live repo (sandbells2 after
    more commits), so git knows better.  A stale .git that has never seen the
    stamp's commit (raspberrypi's old copy) -> False: the stamp wins."""
    commit = st.get(K_COMMIT)
    head = _git(root, "rev-parse", "HEAD")
    if not commit or not head or head == commit:
        return False
    return _git_ok(root, "merge-base", "--is-ancestor", commit, head)


def current(root):
    """-> (stamp dict, source, note).  build_stamp.txt first, with "+" added
    when the files differ from the digest it recorded; git only when there
    is no stamp (or the stamp is older than this repo's own HEAD)."""
    st = read_stamp(root)
    if st is not None and not stamp_is_older_than_head(root, st):
        note = "from %s (%s, written %s on %s)" % (
            STAMP_NAME, st.get(K_DESCRIBE, st[K_GIT]), st.get(K_WRITTEN, "?"), st.get(K_HOST, "?"))
        st = dict(st)
        if st.get(K_DIGEST) and st[K_DIGEST] != src_digest(root):
            if not st[K_GIT].endswith(DIRTY_MARK):
                st[K_GIT] += DIRTY_MARK
            st[K_DIRTY] = "1"
            note += "; src/ here differs from it, so marked " + DIRTY_MARK
        if is_git(root):
            note += "; this folder's own .git (HEAD %s) not used" % _git(
                root, "rev-parse", "--short=%d" % SHORT_HASH, "HEAD")
        return st, SOURCE_STAMP, note
    gst = from_git(root)
    if gst is not None:
        note = "from git (%s)" % gst[K_DESCRIBE]
        if st is not None:
            note += "; %s is older than HEAD, not used" % STAMP_NAME
        return gst, SOURCE_GIT, note
    return ({K_GIT: UNKNOWN, K_DESCRIBE: UNKNOWN, K_DIRTY: "?"}, SOURCE_NONE,
            "no %s and no .git: build unknown" % STAMP_NAME)


def build_info_text(st, project, built):
    return ('GIT="%s"\nBUILT="%s"\nPROJECT="%s"\nDESCRIBE="%s"\n'
            % (st[K_GIT], built, project, st.get(K_DESCRIBE, UNKNOWN)))


def main(argv):
    if len(argv) >= 2 and argv[0] == "write":
        st = write_stamp(argv[1])
        if st is None:
            print("not a git checkout: %s" % argv[1], file=sys.stderr)
            return 1
        print(st[K_GIT])
        return 0
    if len(argv) >= 2 and argv[0] == "hash":
        st, _, note = current(argv[1])
        print(note, file=sys.stderr)
        print(st[K_GIT])
        return 0
    if len(argv) >= 4 and argv[0] == "build-info":
        root, project, built = argv[1:4]
        st, _, note = current(root)
        with open(os.path.join(root, SRC, BUILD_INFO), "w") as f:
            f.write(build_info_text(st, project, built))
        print("build: %s" % note, file=sys.stderr)
        print(st[K_GIT])
        return 0
    print("usage: deploy_stamp.py write ROOT | hash ROOT | build-info ROOT PROJECT BUILT",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
