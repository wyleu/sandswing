# test_files_list.py -- tools/files.txt is the deploy list (tools/deploy.sh copies
# only the names in it), so every module in src/ must be named there, or the
# Pico boots without it and fails on the import.
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import *  # noqa: E402

ROOT = os.path.dirname(SRC)
GENERATED = {"build_info.py"}        # written by tools/deploy.sh at deploy time


def listed():
    lines = open(os.path.join(ROOT, "tools", "files.txt")).read().splitlines()
    return [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")]


@case
def test_every_src_module_is_deployed():
    modules = {f for f in os.listdir(SRC) if f.endswith(".py")} - GENERATED
    missing = sorted(modules - set(listed()))
    assert not missing, "not in tools/files.txt: %s" % missing


@case
def test_bench_lease_is_deployed():
    assert "bench_lease.py" in listed()


@case
def test_every_listed_file_exists():
    gone = [f for f in listed() if not os.path.isfile(os.path.join(SRC, f))]
    assert not gone, gone


@case
def test_no_name_listed_twice():
    names = listed()
    assert len(names) == len(set(names))


finish()
