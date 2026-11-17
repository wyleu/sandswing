#!/usr/bin/env python3
# deploy_stamp.py -- which build is this tree?  The answer deploy.sh writes
# into src/build_info.py (GIT, the short hash, "+" when src/ differs from it).
#
# In a git checkout git answers.  A copy without .git (raspberrypi's rsync
# copy, made by tools/deploy-remote.sh) answers from build_stamp.txt, which
# deploy-remote.sh writes on sandbells2 from git just before the rsync:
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


def current(root):
    """-> (stamp dict, source, note).  git first; else build_stamp.txt, with
    "+" added when the files differ from the digest it recorded."""
    st = from_git(root)
    if st is not None:
        return st, SOURCE_GIT, "from git"
    st = read_stamp(root)
    if st is None:
        return ({K_GIT: UNKNOWN, K_DESCRIBE: UNKNOWN, K_DIRTY: "?"}, SOURCE_NONE,
                "no .git and no %s: build unknown" % STAMP_NAME)
    note = "from %s (written %s on %s)" % (STAMP_NAME, st.get(K_WRITTEN, "?"),
                                          st.get(K_HOST, "?"))
    st = dict(st)
    if st.get(K_DIGEST) and st[K_DIGEST] != src_digest(root):
        if not st[K_GIT].endswith(DIRTY_MARK):
            st[K_GIT] += DIRTY_MARK
        st[K_DIRTY] = "1"
        note += "; src/ here differs from it, so marked " + DIRTY_MARK
    return st, SOURCE_STAMP, note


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
