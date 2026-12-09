# test_bench.py -- "Ignore tower (bench)": the lease that lifts the tower refusals
# (bench_lease.py, tune.Tuner.adjust_via, align_scope's "bench" command)
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import *  # noqa: E402
import channel_gate
import threshold_refresh
import tower_build
import tune
import align_scope as A
from pt_level import PtLevel


class Clock:
    def __init__(self):
        self.t = 1000

    def __call__(self):
        return self.t


class ConstADC:
    def __init__(self, v):
        self.value = v


def make(kinds=None, mem=100000):
    """Host like test_tune.make_host plus what Aligner reads; ch1 new head
    with a PT wire on GP27 (here a constant ADC)."""
    mux_select.reset_registry()
    bank = FakePinBank()
    tower, bells = tower_build.build_from_pins(PINS, bank)
    for i, b in enumerate(bells):
        b.laser = bank.pwm_out(8 + i, frequency=1000, duty_cycle=65535 if i < 2 else 0)
    gate = channel_gate.ChannelGate(4)
    kinds = kinds or {0: "head_new", 1: "head_old", 2: "empty", 3: "trigger"}
    for i, k in kinds.items():
        gate.set_kind(i, k)
    r = threshold_refresh.ThresholdRefresher(tower, bells[0].drive, bells, gate=gate,
                                             clock=bank.clock)
    clock = Clock()

    class Tower:
        tower = "inactive"

    class Survey:
        phase = "idle"
        last_result = {}

    class Host:
        n = 4
    h = Host()
    h.bells, h.mux, h.tower, h.gate, h.refresher = bells, tower, Tower(), gate, r
    h.survey_state = Survey()
    h._prev_held = [False] * 4
    h.pt_level = PtLevel(ConstADC(20000), 0, 27)
    h.tune = tune.Tuner(h, None, clock_ms=clock)
    sent = []

    def send_to(cid, obj):
        sent.append((cid, json.loads(json.dumps(obj))))
        return True
    al = A.Aligner(h, send_to, clock, ("sandswing", "pico", "b00t"),
                   mem_free=lambda: mem, log=lambda s: None)
    return h, al, sent, clock


def say(al, cid=7, **kw):
    d = {"cmd": "align"}
    d.update(kw)
    al.on_message(cid, json.dumps(d))
    al.tick()


def of(sent, typ):
    return [o for c, o in sent if o["type"] == typ]


class FakeRing:
    """The bit of ring.Ring that laser_on / lasers_on touch."""

    def __init__(self, dark):
        self.dark = set(dark)
        self.lit = []

    def laser_on(self, ch, duty, settle_ms):
        self.dark.discard(ch)
        self.lit.append((ch, duty))
        return True

    def laser_off(self, ch):
        self.dark.add(ch)


def strokes(h, on=True):
    h.tower.tower = "active" if on else "inactive"


def stuck_only(h, on=True):
    h.tune.stuck.allows = lambda now: on


def bench(al, on, cid=7):
    say(al, cid=cid, bench=on)


def acks(sent):
    return of(sent, "align_ack")


@case
def test_the_one_predicate_every_case():
    h, al, sent, clock = make()
    t = h.tune
    assert t.adjust_via() == A.ADJ_QUIET and t.may_adjust() and t.may_adjust(stuck_ok=False)
    strokes(h)
    assert t.adjust_via() is None and not t.may_adjust() and not t.may_adjust(stuck_ok=False)
    stuck_only(h)
    assert t.adjust_via() == "stuck" and t.may_adjust()
    assert t.adjust_via(stuck_ok=False) is None and not t.may_adjust(stuck_ok=False)
    stuck_only(h, False)
    say(al, ch=1, scope=True)
    bench(al, True)
    assert al.bench.held
    assert t.adjust_via() == "bench" and t.may_adjust() and t.may_adjust(stuck_ok=False)
    stuck_only(h)                                  # stuck AND leased: stuck is the reason
    assert t.adjust_via() == "stuck" and t.may_adjust(stuck_ok=False)   # the lease still lets it
    strokes(h, False)
    assert t.adjust_via() == "quiet"               # a really quiet tower is just quiet
    assert A.ADJ_QUIET == tune.ADJ_QUIET and A.ADJ_STUCK == tune.ADJ_STUCK


@case
def test_no_lease_means_no_change_to_the_refusals():
    h, al, sent, clock = make()
    say(al, ch=1, scope=True)
    strokes(h)
    say(al, ch=1, thr=1)
    a = acks(sent)[-1]["body"]
    assert not a["ok"] and a["why"].startswith("tower not quiet") and a["bench"] is False


@case
def test_nudge_drive_pwm_and_use_are_let_through_by_the_lease_while_strokes_run():
    h, al, sent, clock = make()
    say(al, ch=1, scope=True)
    strokes(h)
    clock.t += 1000
    bench(al, True)
    a = acks(sent)[-1]["body"]
    assert a == {**a, "what": "bench", "ok": True, "why": None, "bench": True}, a
    clock.t += 1000
    say(al, ch=1, thr=1)
    assert acks(sent)[-1]["body"]["ok"], acks(sent)[-1]
    clock.t += 1000
    say(al, ch=1, drive=-1)
    assert acks(sent)[-1]["body"]["ok"], acks(sent)[-1]
    clock.t += 1000
    say(al, ch=1, use=[30000, 40000])
    assert acks(sent)[-1]["body"]["ok"], acks(sent)[-1]
    clock.t += 1000
    say(al, ch=1, thr_mid=True)
    assert acks(sent)[-1]["body"]["ok"], acks(sent)[-1]
    clock.t += 1000
    say(al, ch=1, pwm_hz=1500)             # the rig has no PWM lasers: past the tower check
    assert acks(sent)[-1]["body"]["why"] == "pwm not changed: no lasers", acks(sent)[-1]
    assert h.tune.stuck.unlocks == 0          # not counted as a stuck unlock


@case
def test_a_survey_is_still_refused_under_the_lease():
    h, al, sent, clock = make()
    say(al, ch=1, scope=True)
    strokes(h)
    bench(al, True)
    h.survey_state.phase = "running"
    clock.t += 1000
    say(al, ch=1, thr=1)
    a = acks(sent)[-1]["body"]
    assert not a["ok"] and a["why"] == "survey running", a
    assert not h.tune.may_adjust() or h.tune.adjust_via() == "bench"
    assert al._via() is None                      # the scope's own gate also holds back


@case
def test_laser_on_and_lasers_on_are_allowed_under_the_lease():
    h, al, sent, clock = make()
    h.ring = FakeRing({0, 1})
    say(al, ch=1, scope=True)
    strokes(h)
    r = h.tune.laser_on(0)
    assert not r["ok"] and r["why"].startswith("tower not quiet"), r
    r = h.tune.lasers_on()
    assert not r["ok"] and r["why"].startswith("tower not quiet"), r
    bench(al, True)
    r = h.tune.laser_on(0)
    assert r["ok"] and h.ring.lit[0][0] == 0 and h.ring.dark == {1}, (r, h.ring.dark)
    r = h.tune.lasers_on()
    assert r["ok"] and not h.ring.dark, r
    # and over the page's commands
    h.ring.dark = {0, 1}
    say(al, lasers=True)
    assert acks(sent)[-1]["body"]["ok"] and not h.ring.dark
    h.ring.dark = {0}
    bench(al, False)
    say(al, ch=1, laser=True)
    a = acks(sent)[-1]["body"]
    assert not a["ok"] and a["why"].startswith("tower not quiet") and 0 in h.ring.dark, a


@case
def test_the_measurement_gate_follows_the_lease():
    h, al, sent, clock = make()
    measured = []
    h.tune._measure = lambda ch: measured.append(ch)
    strokes(h)
    say(al, ch=1, scope=True)
    clock.t += A.FRAME_BUSY_MS
    al.sample()
    al.tick()
    assert not measured
    assert of(sent, "align")[-1]["body"]["busy"] is True
    bench(al, True)
    clock.t += A.FRAME_BUSY_MS
    al.sample()
    al.tick()
    assert measured == [0], measured                   # the mux read runs during strokes
    b = of(sent, "align")[-1]["body"]
    assert b["bench"] is True
    assert al.period_s() == A.FRAME_BUSY_MS / 1000      # the frame rate is the tower's, not the lease's


@case
def test_a_sweep_is_allowed_under_the_lease_and_aborts_when_it_lapses():
    h, al, sent, clock = make()
    say(al, ch=1, scope=True)
    strokes(h)
    say(al, ch=1, sweep=True)
    assert not acks(sent)[-1]["body"]["ok"]
    bench(al, True)
    assert al._busy_why() is None
    bench(al, False)
    assert al._busy_why() == "tower not quiet"
    stuck_only(h)                                       # stuck heads alone: still no line-up
    assert al._busy_why() == "tower not quiet"


@case
def test_the_lease_lapses_with_the_keepalive_and_logs_both_ends():
    log = []
    h, al, sent, clock = make()
    al.bench.log = log.append
    say(al, ch=1, scope=True)
    bench(al, True)
    assert al.bench.held and len(log) == 1 and "tower ignored" in log[0], log
    clock.t += A.KEEPALIVE_MS - 1
    al.tick()
    assert al.bench.held                                # inside the keep-alive
    say(al, ch=1, scope=True)                           # the page's keep-alive renews it
    clock.t += A.KEEPALIVE_MS - 1
    al.tick()
    assert al.bench.held
    clock.t += 2
    al.tick()
    assert not al.bench.held and al.ch is None
    assert len(log) == 2 and "listened to again" in log[1] and "keep-alive lapsed" in log[1], log
    assert h.tune.adjust_via() == "quiet"
    strokes(h)
    assert not h.tune.may_adjust()                      # refused again at once
    assert (al.bench.taken, al.bench.lapsed) == (1, 1)


@case
def test_the_lease_survives_a_head_switch_but_not_the_scope_stopping():
    h, al, sent, clock = make()
    say(al, ch=1, scope=True)
    bench(al, True)
    clock.t += 50
    say(al, ch=1, scope=False)                          # the page switching heads ...
    clock.t += 50
    say(al, ch=2, scope=True)                           # ... asks again at once
    assert al.bench.held and al.ch == 1
    clock.t += A.KEEPALIVE_MS + 1
    al.tick()
    assert not al.bench.held
    say(al, ch=1, scope=True)
    bench(al, True)
    assert al.bench.held
    al._stop(None)                                      # what a lost client / head / low memory does
    assert not al.bench.held


@case
def test_asking_for_the_lease_without_a_scope_is_refused_and_off_is_always_fine():
    h, al, sent, clock = make()
    bench(al, True)
    a = acks(sent)[-1]["body"]
    assert not a["ok"] and a["why"] == "scope not running" and a["bench"] is False, a
    assert not al.bench.held
    bench(al, False)
    assert acks(sent)[-1]["body"]["ok"]


@case
def test_the_bench_command_is_parsed_strictly():
    assert A.parse_command('{"cmd":"align","bench":true}', 8) == ("bench", None, True)
    assert A.parse_command('{"cmd":"align","bench":false}', 8) == ("bench", None, False)
    for bad in ('{"cmd":"align","bench":1}', '{"cmd":"align","bench":"yes"}',
                '{"cmd":"align","bench":true,"ch":1}'):
        try:
            A.parse_command(bad, 8)
        except ValueError:
            continue
        assert False, bad


@case
def test_every_report_says_whether_the_lease_is_held():
    h, al, sent, clock = make()
    say(al, ch=1, scope=True)
    assert of(sent, "align")[-1]["body"]["bench"] is False
    bench(al, True)
    clock.t += A.FRAME_MS
    al.sample()
    al.tick()
    assert of(sent, "align")[-1]["body"]["bench"] is True
    say(al, info=True)
    assert of(sent, "align_info")[-1]["body"]["bench"] is True


@case
def test_over_usb_the_lease_is_a_flag_in_every_frame_and_ack():
    import heads_cc as CC
    out = []

    class Port2:
        def write(self, b):
            out.append(bytes(b))
            return len(b)
    cc = CC.CcOut(Port2())
    cc.frame(1, 0, 40000, 40000, 65535, 1.0, 1.0, 0.1)
    cc.frame(1, 0, 40000, 40000, 65535, 1.0, 1.0, 0.1, True)
    cc.ack(None, "bench", None, None, None, 0, None, True)
    msgs = [{b[i + 1]: b[i + 2] for i in range(0, len(b), 3)} for b in out]
    assert msgs[0][CC.CC_BENCH] == 0 and msgs[1][CC.CC_BENCH] == 1 and msgs[2][CC.CC_BENCH] == 1
    assert msgs[2][CC.CC_ACK_WHAT] == CC.WHAT["bench"] and msgs[2][CC.CC_ACK_WHY] == 0
    assert len(out[1]) == 16 * 3 <= 3 * CC.MAX_MSGS
    assert CC.why_code("scope not running") == 25


@case
def test_the_lease_is_never_written_anywhere():
    import ast
    tree = ast.parse(open(os.path.join(SRC, "bench_lease.py")).read())
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert "open" not in {n.func.id for n in ast.walk(tree)
                          if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "open(" not in open(os.path.join(SRC, "align_scope.py")).read()
    h, al, sent, clock = make()
    assert not hasattr(h.tune, "save")
    say(al, ch=1, scope=True)
    bench(al, True)
    assert "bench" not in json.dumps(getattr(h.tune, "settings", {}))


finish()
