# test_laser_head.py -- the laser test head (socket_classify.HEAD_LASER): a
# head with only its laser side built, run as a production test point.
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import *  # noqa: E402
import channel_gate
import heads_cc
import panel
import ring
import socket_classify
import threshold_refresh
import tower_build
import tune
import align_scope as A
from pt_level import PtLevel
from signal_bands import (LASER_EXPECTED_MA, LASER_PRESENT_FRAC, LASER_FAULT_MA,
                          UNLOADED_MIN)

C = socket_classify.classify_socket
LASER = socket_classify.HEAD_LASER
ON_MA = 25.0                       # a laser step well inside the bands
# laser side only on the real board: Blue/White held high by the 4.7 k pull-up
# with either internal pull, Orange unloaded
LASER_ONLY = dict(di_ma=ON_MA, sense_hi=True, pull_follow=False)


@case
def test_laser_only_signature_is_the_laser_test_kind_with_its_ma():
    k, why = C(sig(**LASER_ONLY))
    assert k == LASER == "head_laser", (k, why)
    assert "laser test" in why[0] and "25.0 mA" in why[0], why
    # the low laser band: just above "a laser is there" still counts
    lo = LASER_PRESENT_FRAC * LASER_EXPECTED_MA
    assert C(sig(**dict(LASER_ONLY, di_ma=lo)))[0] == LASER
    assert C(sig(**dict(LASER_ONLY, di_ma=lo * 0.9)))[0] == "empty"   # no laser: empty socket


@case
def test_a_full_new_head_is_still_new_and_other_heads_unchanged():
    assert C(sig(**dict(LASER_ONLY, thr_toggle=True)))[0] == "head_new"
    assert C(sig(di_ma=ON_MA, thr_toggle=True))[0] == "head_new"
    # Blue/White pulled low by the head (an old head's emitter): still old
    assert C(sig(di_ma=ON_MA, pull_follow=False))[0] == "head_old"
    # something on Orange (below unloaded): not a laser-only head
    assert C(sig(**dict(LASER_ONLY, l50=UNLOADED_MIN * 0.9)))[0] == "head_old"


@case
def test_fault_and_empty_paths_are_kept():
    for f in (dict(LASER_ONLY, di_ma=LASER_FAULT_MA + 1),     # over-current / short
              dict(LASER_ONLY, dark=4000),                     # drive stuck on
              dict(LASER_ONLY, x=0.1),                         # crossed pairs
              dict(LASER_ONLY, r50=0.99, l50=0.84),            # inter-pair short
              dict(LASER_ONLY, l0=0.5),                        # Orange to +V
              dict(LASER_ONLY, l50=0.01),                      # Orange to 0 V
              dict(LASER_ONLY, l50=0.33),                      # 10 k on Orange
              dict(di_ma=ON_MA)):                              # no board pull-up: open
        k, why = C(sig(**f))
        assert k == "fault", (f, k, why)
    k, why = C(sig(**dict(LASER_ONLY, di_ma=LASER_FAULT_MA + 1)))
    assert "%d" % LASER_FAULT_MA in why[0], why
    assert C(sig(sense_hi=True, pull_follow=False))[0] == "empty"
    assert C(sig())[0] == "empty"


@case
def test_gate_lets_it_drive_and_the_refresher_gives_it_no_threshold():
    g = channel_gate.ChannelGate(2)
    g.set_kind(0, LASER)
    assert g.may_drive(0)
    mux_select.reset_registry()
    bank = FakePinBank()
    tower, bells = tower_build.build_from_pins(PINS, bank)
    r = threshold_refresh.ThresholdRefresher(tower, bells[0].drive, bells, clock=bank.clock)
    r.seed_kinds({0: LASER, 1: "head_new"})
    assert 0 not in r.target and 1 in r.target, r.target


class Pin:
    def __init__(self, v=True):
        self.value = v


class Laser:
    duty_cycle = 0


@case
def test_ring_lights_it_but_never_sends_a_note():
    sent = []
    lasers = [Laser() for _ in range(4)]
    rg = ring.Ring([Pin() for _ in range(4)], lasers,
                   send_fn=lambda ch, note, on: sent.append((ch, on)), clock_ms=lambda: 0)
    rg.start({0: LASER, 1: "head_new", 2: "empty"}, duty={0: 30000})
    assert [l.duty_cycle for l in lasers] == [30000, ring.FULL, 0, 0]
    t = 1000
    for held in (True, False, True, False):
        rg.edge(0, held, t)
        t += 1000
    assert sent == [] and rg.strokes[0] == 0 and rg.tripped() == set()
    rg.edge(1, True, t)
    assert sent == [(1, True)], sent
    st = rg.status()
    assert st["laser_only"] == [1] and 1 not in st["heads"], st
    rg.stop()
    assert lasers[0].duty_cycle == 0


class Clock:
    def __init__(self):
        self.t = 1000

    def __call__(self):
        return self.t


class ConstADC:
    def __init__(self, v):
        self.value = v


def make():
    """ch1 a laser test head (on the PT-wire channel), ch2 a new head."""
    mux_select.reset_registry()
    bank = FakePinBank()
    tower, bells = tower_build.build_from_pins(PINS, bank)
    for i, b in enumerate(bells):
        b.laser = bank.pwm_out(8 + i, frequency=1000, duty_cycle=ring.FULL if i < 2 else 0)
    gate = channel_gate.ChannelGate(4)
    for i, k in {0: LASER, 1: "head_new", 2: "empty", 3: "empty"}.items():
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
                   mem_free=lambda: 100000, log=lambda s: None)
    return h, al, sent, clock


def say(al, clock, cid=7, **kw):
    d = {"cmd": "align"}
    d.update(kw)
    clock.t += 1000                        # past tune.min_gap_ms
    al.on_message(cid, json.dumps(d))
    al.tick()


def last_ack(sent):
    return [o for c, o in sent if o["type"] == "align_ack"][-1]["body"]


@case
def test_page_drive_and_scope_work_threshold_and_pt_things_are_refused():
    h, al, sent, clock = make()
    assert 1 in al.active()
    say(al, clock, ch=1, scope=True)
    assert last_ack(sent)["ok"] is True
    say(al, clock, ch=1, drive=-1)
    a = last_ack(sent)
    assert a["ok"] is True, a
    assert 0 < h.bells[0].laser.duty_cycle < ring.FULL
    for kw in ({"thr": 1}, {"thr_mid": True}, {"sweep": True}, {"use": [20000, 30000]},
               {"save": 1, "label": "6"}, {"chatter": "start"}):
        say(al, clock, ch=1, **kw)
        a = last_ack(sent)
        assert a["ok"] is False and a["why"] == tune.WHY_LASER_TEST, (kw, a)
    assert h.tune.chatter is None
    # the GP27 PT wire is on ch1, but a laser test head has no PT: no reading
    assert h.tune.read_pt(0) is None and 0 not in h.tune.pt
    # the full head on ch2 keeps its threshold
    say(al, clock, ch=2, thr=1)
    assert last_ack(sent)["ok"] is True, last_ack(sent)


@case
def test_refusal_code_panel_colour_and_constants_line_up():
    assert heads_cc.why_code(tune.WHY_LASER_TEST) == 24
    assert tune.WHY_LASER_TEST == A.WHY_LASER_TEST
    assert tune.LASER_TEST_KINDS == A.LASER_TEST_KINDS == ring.LASER_ONLY == (LASER,)
    assert LASER in tune.ACTIVE_KINDS and LASER in tune.NO_THRESHOLD_KINDS
    assert LASER in channel_gate.DRIVE_OK and LASER not in ring.HEADS
    assert LASER not in threshold_refresh.SEED_KINDS
    assert LASER in panel.LED_KIND
    assert LASER_FAULT_MA == tune.LASER_MAX_MA


finish()
