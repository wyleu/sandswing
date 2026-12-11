# test_midi_marks.py -- the MIDI marks for the sandheads graph: midi_marks.MidiMarks
# (a small preallocated ring), Ring recording each note AFTER every port has had it,
# and the scope frame carrying the scoped head's marks as ages.
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import *  # noqa: E402
import midi_marks as M
import ring as R
import align_scope as A
import channel_gate
import threshold_refresh
import tower_build
import tune
from pt_level import PtLevel


# make / say / of: the scope rig of test_align_scope.py (copied: that file runs its tests on import)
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


def A_(rec):
    """one mark as the dict the page reads"""
    return dict(zip(("age", "on", "note", "vel", "lag", "went"), rec))


@case
def test_record_and_since_by_head_oldest_first():
    m = M.MidiMarks(8)
    m.record(0, True, 60, 100, 1000, 3, True)
    m.record(1, True, 62, 100, 1010, 2, True)
    m.record(0, False, 60, 0, 1500, 1, True)
    out, upto = m.since(0, 0, 1600)
    assert [A_(o) for o in out] == [
        {"age": 600, "on": 1, "note": 60, "vel": 100, "lag": 3, "went": 1},
        {"age": 100, "on": 0, "note": 60, "vel": 0, "lag": 1, "went": 1}], out
    assert upto == m.count == 3
    out, upto = m.since(3, 0, 1700)
    assert out == [] and upto == 3                      # nothing new: nothing again
    assert [A_(o)["note"] for o in m.since(0, 1, 1600)[0]] == [62]


@case
def test_limit_keeps_the_rest_for_the_next_frame():
    m = M.MidiMarks(32)
    for i in range(10):
        m.record(0, i % 2 == 0, 60 + i, 100, 1000 + i, 0, True)
    out, upto = m.since(0, 0, 1100, limit=4)
    assert [o[M.MK_NOTE] for o in out] == [60, 61, 62, 63] and upto == 4
    out, upto = m.since(upto, 0, 1100, limit=4)
    assert [o[M.MK_NOTE] for o in out] == [64, 65, 66, 67] and upto == 8
    out, upto = m.since(upto, 0, 1100, limit=4)
    assert [o[M.MK_NOTE] for o in out] == [68, 69] and upto == 10


@case
def test_limit_cut_skips_other_heads_correctly():
    m = M.MidiMarks(32)
    for i in range(6):
        m.record(i % 2, True, 60 + i, 100, 1000, 0, True)   # heads 0, 1, 0, 1, 0, 1
    out, upto = m.since(0, 0, 1001, limit=2)
    assert [o[M.MK_NOTE] for o in out] == [60, 62] and upto == 4, (out, upto)
    out, upto = m.since(upto, 0, 1001, limit=2)
    assert [o[M.MK_NOTE] for o in out] == [64] and upto == 6


@case
def test_ring_overwrites_the_oldest_and_counts_what_was_lost_unsent():
    m = M.MidiMarks(4)
    for i in range(10):
        m.record(0, True, i, 100, 1000 + i, 0, True)
    assert m.count == 10 and len(m.t) == 4                # fixed size, never grows
    out, upto = m.since(0, 0, 1020)
    assert [o[M.MK_NOTE] for o in out] == [6, 7, 8, 9] and upto == 10
    assert m.lost == 6
    out, upto = m.since(upto, 0, 1020)
    assert out == [] and m.lost == 6


@case
def test_old_records_are_dropped_and_ages_survive_the_32_bit_wrap():
    m = M.MidiMarks(8)
    m.record(0, True, 60, 100, 1000, 0, True)
    assert m.since(0, 0, 1000 + M.MARK_MAX_AGE_MS)[0] != []
    out, upto = m.since(0, 0, 1000 + M.MARK_MAX_AGE_MS + 1)
    assert out == [] and upto == 1                        # too old: given up, not retried
    m = M.MidiMarks(8)
    t = M.MASK29 - 5                                      # sent just before the tick counter wraps
    m.record(0, True, 60, 100, t, 0, True)
    out, _ = m.since(0, 0, 20)                            # the frame, just after the wrap
    assert out[0][M.MK_AGE] == 26, out


@case
def test_lag_is_clamped_and_values_fit_a_byte():
    m = M.MidiMarks(8)
    m.record(0, True, 200, 300, 1000, -5, True)
    m.record(0, True, 60, 100, 1000, 10 ** 9, False)
    a, b = [A_(o) for o in m.since(0, 0, 1000)[0]]
    assert a["lag"] == 0 and a["note"] == 200 & 0x7F and a["vel"] == 300 & 0x7F
    assert b["lag"] == M.LAG_MAX_MS and b["went"] == 0


@case
def test_size_must_be_a_power_of_two():
    expect(ValueError, M.MidiMarks, 6)


# ---- the Ring ---------------------------------------------------------------

class Pin:
    def __init__(self, v=True):
        self.value = v


class Pwm:
    duty_cycle = 0


class Out:
    """A MidiOut stand-in: logs the marks count at the moment it is handed a note."""
    def __init__(self, name, marks, take=True):
        self.name, self.marks, self.take, self.notes = name, marks, take, list(R.NOTES)
        self.sent = []

    def send(self, ch, on, t):
        self.sent.append((ch, on, t, self.marks.count))
        return self.take

    def clock(self):
        pass


def ring_rig(takes=(True, True)):
    marks = M.MidiMarks(8)
    t = [5000]
    outs = [Out("five_pin", marks, takes[0]), Out("usb", marks, takes[1])]
    r = R.Ring([Pin(True) for _ in range(4)], [Pwm() for _ in range(4)], outputs=outs,
               clock_ms=lambda: t[0], marks=marks)
    r.start({0: "head_new", 1: "head_new"})
    return r, marks, outs, t


@case
def test_a_note_is_recorded_only_after_every_port_has_had_it():
    r, marks, outs, t = ring_rig()
    t[0] = 5010                                           # the sense loop got to it 10 ms after the edge
    r.edge(0, True, 5000)                                 # beam broken at 5000: NoteOn
    assert [o.sent[0][3] for o in outs] == [0, 0], "the marks were still empty when each port was given the note"
    assert marks.count == 1
    on = A_(marks.since(0, 0, 5010)[0][0])
    assert on == {"age": 0, "on": 1, "note": R.NOTES[0], "vel": R.VEL_ON, "lag": 10, "went": 1}, on


@case
def test_note_off_uses_its_own_edge_stamp_for_the_lag():
    r, marks, outs, t = ring_rig()
    t[0] = 5000
    r.edge(0, True, 5000)
    t[0] = 6012
    r.edge(0, False, 6000)                                # beam back at 6000, handled at 6012
    off = A_(marks.since(1, 0, 6012)[0][0])
    assert off["on"] == 0 and off["vel"] == R.VEL_OFF and off["lag"] == 12 and off["note"] == R.NOTES[0], off
    assert outs[0].sent[-1][:3] == (0, False, 6000)       # and still the same call to the ports


@case
def test_went_is_false_when_no_port_took_the_note():
    r, marks, outs, t = ring_rig(takes=(False, False))
    r.edge(0, True, 5000)
    assert A_(marks.since(0, 0, 5000)[0][0])["went"] == 0
    r, marks, outs, t = ring_rig(takes=(False, True))     # the 5-pin gone, USB took it
    r.edge(0, True, 5000)
    assert A_(marks.since(0, 0, 5000)[0][0])["went"] == 1


@case
def test_a_bounce_double_and_an_idle_head_record_nothing():
    r, marks, outs, t = ring_rig()
    r.edge(0, True, 5000)
    r.edge(0, False, 5020)
    n = marks.count
    r.edge(0, True, 5100)                                 # 100 ms after the last NoteOn: a double
    assert marks.count == n
    r.edge(2, True, 5200)                                 # head 3 is not a head
    assert marks.count == n


@case
def test_a_marks_failure_never_stops_the_note():
    class Boom:
        count = 0

        def record(self, *a):
            raise RuntimeError("boom")
    r, marks, outs, t = ring_rig()
    r.marks = Boom()
    r.edge(0, True, 5000)
    assert len(outs[0].sent) == 1 and len(outs[1].sent) == 1 and r.mark_errors == 1


@case
def test_ring_without_marks_and_the_legacy_send_path():
    sent = []
    r = R.Ring([Pin(True)], [Pwm()], send_fn=lambda ch, note, on: sent.append((ch, note, on)),
               clock_ms=lambda: 100)
    r.start({0: "head_new"})
    r.edge(0, True, 100)
    assert sent == [(0, R.NOTES[0], True)] and r.marks is None
    marks = M.MidiMarks(4)
    r = R.Ring([Pin(True)], [Pwm()], send_fn=lambda ch, note, on: sent.append((ch, note, on)),
               clock_ms=lambda: 100, marks=marks)
    r.start({0: "head_new"})
    r.edge(0, True, 100)
    assert A_(marks.since(0, 0, 100)[0][0])["went"] == 1

    def bad(ch, note, on):
        raise OSError("port gone")
    marks = M.MidiMarks(4)
    r = R.Ring([Pin(True)], [Pwm()], send_fn=bad, clock_ms=lambda: 100, marks=marks)
    r.start({0: "head_new"})
    r.edge(0, True, 100)
    assert A_(marks.since(0, 0, 100)[0][0])["went"] == 0 and r.send_errors == 1


@case
def test_trigger_plug_notes_are_recorded_too():
    r, marks, outs, t = ring_rig()
    r.note(3, True, 5000)
    r.note(3, False)
    got = [A_(o) for o in marks.since(0, 3, 5000)[0]]
    assert [g["on"] for g in got] == [1, 0] and got[1]["lag"] == 0


# ---- the scope frame ----------------------------------------------------------

class FakeRing:
    def __init__(self):
        self.marks = M.MidiMarks(32)


def scoped(frame_ok=None):
    h, al, sent, clock = make()
    h.ring = FakeRing()
    if frame_ok is not None:
        def send_to(cid, obj):
            sent.append((cid, json.loads(json.dumps(obj))))
            return frame_ok[0]
        al.send_to = send_to
    say(al, ch=1, scope=True)
    return h, al, sent, clock


def frames(sent):
    return of(sent, "align")


@case
def test_frame_carries_the_scoped_heads_marks_as_ages_and_only_once():
    h, al, sent, clock = scoped()
    mk = h.ring.marks
    clock.t = 1100
    mk.record(0, True, 65, 100, 1040, 3, True)             # head 1
    mk.record(1, True, 64, 100, 1050, 3, True)             # head 2: not the scoped one
    mk.record(0, False, 65, 0, 1090, 1, True)
    clock.t = 1300
    al.tick()
    b = frames(sent)[-1]["body"]
    assert [A_(m)["age"] for m in b["mk"]] == [260, 210], b["mk"]
    assert [A_(m)["on"] for m in b["mk"]] == [1, 0]
    clock.t = 1500
    al.tick()
    assert frames(sent)[-1]["body"]["mk"] == [], "already sent"


@case
def test_a_frame_that_was_not_sent_is_tried_again_with_fresh_ages():
    ok = [False]
    h, al, sent, clock = scoped(ok)
    clock.t = 1100
    h.ring.marks.record(0, True, 65, 100, 1090, 3, True)
    clock.t = 1300
    al.tick()
    first = frames(sent)[-1]["body"]["mk"]
    ok[0] = True
    clock.t = 1500
    al.tick()
    second = frames(sent)[-1]["body"]["mk"]
    assert A_(first[0])["age"] == 210 and A_(second[0])["age"] == 410, (first, second)
    clock.t = 1700
    al.tick()
    assert frames(sent)[-1]["body"]["mk"] == []


@case
def test_at_most_a_few_marks_a_frame_and_the_rest_follow():
    h, al, sent, clock = scoped()
    clock.t = 1100
    for i in range(M.MARKS_PER_FRAME + 3):
        h.ring.marks.record(0, i % 2 == 0, 60 + i, 100, 1090, 0, True)
    clock.t = 1300
    al.tick()
    a = frames(sent)[-1]["body"]["mk"]
    clock.t = 1500
    al.tick()
    b = frames(sent)[-1]["body"]["mk"]
    assert len(a) == M.MARKS_PER_FRAME and len(b) == 3
    assert [m[M.MK_NOTE] for m in a + b] == [60 + i for i in range(M.MARKS_PER_FRAME + 3)]


@case
def test_a_new_watch_starts_after_the_notes_already_there():
    h, al, sent, clock = scoped()
    h.ring.marks.record(1, True, 64, 100, 1000, 0, True)
    h.ring.marks.record(1, True, 64, 100, 1010, 0, True)
    say(al, ch=1, scope=False)
    say(al, ch=2, scope=True)                              # head 2 watched from now on
    clock.t = 1400
    al.tick()
    assert frames(sent)[-1]["body"]["ch"] == 2 and frames(sent)[-1]["body"]["mk"] == []


@case
def test_no_ring_marks_no_mk_key():
    h, al, sent, clock = make()
    say(al, ch=1, scope=True)
    clock.t += 1000
    al.tick()
    assert "mk" not in frames(sent)[-1]["body"]


@case
def test_the_frame_stays_small_with_a_full_set_of_marks():
    h, al, sent, clock = scoped()
    clock.t = 1100
    for i in range(M.MARKS_PER_FRAME):
        h.ring.marks.record(0, True, 127, 127, 1090, 65535, True)
    clock.t = 1300
    al.tick()
    extra = len(json.dumps(frames(sent)[-1]["body"]["mk"]))
    assert extra <= 40 * M.MARKS_PER_FRAME, extra


@case
def test_midi_marks_is_a_leaf_with_no_board_imports():
    src = open(M.__file__).read()
    for bad in ("import board", "import usb_midi", "import time", "import supervisor"):
        assert bad not in src


finish()
