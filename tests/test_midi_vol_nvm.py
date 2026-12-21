# test_midi_vol_nvm.py -- Zynthian volume / mute kept in Pico NVM (bell_map v2),
# slider-only CC 7 / mute-only CC 102, startup send and the resync schedule.
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import *  # noqa: E402

import bell_map as BM
import midi_ports as MP
import ring as R
import tune

NVM_LEN = 4096


class CPNvm:
    def __init__(self, size=NVM_LEN, fill=0xFF):
        self.b = bytearray([fill] * size)
        self.writes = 0

    def __len__(self):
        return len(self.b)

    def __getitem__(self, key):
        return self.b[key]

    def __setitem__(self, key, val):
        self.b[key] = val
        self.writes += 1


class FakeInput:
    value = True


class FakeLaser:
    def __init__(self):
        self.duty_cycle = 0


class Sink:
    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)


def make_ring():
    din, usb = Sink(), Sink()
    outs = [MP.MidiOut("five_pin", din, list(MP.DEFAULT_NOTES)),
            MP.MidiOut("usb", usb, list(MP.DEFAULT_NOTES))]
    rg = R.Ring([FakeInput() for _ in range(8)], [FakeLaser() for _ in range(8)],
                outputs=outs, clock_ms=lambda: 1000)
    return din, usb, rg


class FakeHost:
    def __init__(self, ring, store, tower="inactive"):
        self.n = 8
        self.tower = type("T", (), {"tower": tower})()
        self.ring = ring
        self.bell_map = store
        self.gate = type("G", (), {"kind": ["head_new"] * 8})()
        self.survey_state = type("S", (), {"phase": "idle", "last_result": None})()
        self.refresher = type("R", (), {
            "target": {}, "readback": {}, "default_duty": 32768,
            "min_duty": 0, "max_duty": 65535, "set_target": lambda self, c, v: None,
        })()
        self.bells = []
        self.mux = None


def v1_image(bell_map, delay_ms):
    b = bytearray(BM.V1_USED_B)
    b[0] = BM.MAGIC[0]
    b[1] = BM.MAGIC[1]
    b[2] = BM.NVM_VERSION_V1
    b[3] = BM.SLOTS
    for i in range(BM.SLOTS):
        b[BM.MAP_AT + i] = bell_map[i]
        BM._put16(b, BM.DELAY_AT + i * BM.U16_B, delay_ms[i])
    BM._put16(b, BM.V1_CRC_AT, BM.crc16(b, BM.V1_CRC_AT))
    return b


def boot(nvm):
    """What concentrator.py does at startup: load bell_map, apply the sound,
    send both CCs once, start the resync schedule.  -> (din, usb, ring, store, resync)"""
    din, usb, rg = make_ring()
    store = BM.BellMapStore(nvm)
    rg.set_bell_map(store.bell_map, store.delay_ms)
    rg.midi_volume = store.midi_vol
    rg.midi_muted = store.midi_mute
    rg.set_midi_vol(force=True)
    rs = R.MidiVolResync(rg, rg.clock_ms())
    return din, usb, rg, store, rs


S = R.MS_PER_S


# ---- which CCs go out ---------------------------------------------------------

@case
def test_slider_only_sends_cc7_mute_only_cc102_both_and_force():
    din, usb, rg = make_ring()
    rg.set_midi_vol(volume=50)
    assert din.sent == [("cc", 7, 50)] and usb.sent == [("cc", 7, 50)]
    din.sent.clear()
    rg.set_midi_vol(volume=50, mute=False)        # both given, nothing changed
    assert din.sent == []
    rg.set_midi_vol(volume=50, mute=True)         # mute changed only
    assert din.sent == [("cc", 102, 127)]
    din.sent.clear()
    rg.set_midi_vol(volume=80, mute=False)        # both changed
    assert din.sent == [("cc", 102, 0), ("cc", 7, 80)]
    din.sent.clear()
    rg.set_midi_vol(force=True)
    assert din.sent == [("cc", 102, 0), ("cc", 7, 80)]
    assert usb.sent[-2:] == [("cc", 102, 0), ("cc", 7, 80)]


# ---- serial midi_vol keeps the values in NVM ----------------------------------

@case
def test_serial_midi_vol_saved_to_nvm_and_unchanged_writes_nothing():
    din, usb, rg = make_ring()
    nvm = CPNvm()
    store = BM.BellMapStore(nvm)
    host = FakeHost(rg, store)
    tuner = tune.Tuner(host, clock_ms=lambda: 1000)
    a = tuner.handle("midi_vol", None, None, (45, None))
    assert a["ok"] is True and a["why"] is None and a["volume"] == 45, a
    assert nvm.writes == 1
    back = BM.BellMapStore(nvm)
    assert back.midi_vol == 45 and back.midi_mute is False
    a = tuner.handle("midi_vol", None, None, (45, False))
    assert a["ok"] is True and nvm.writes == 1
    a = tuner.handle("midi_vol", None, None, (None, True))
    assert a["ok"] is True and nvm.writes == 2
    back = BM.BellMapStore(nvm)
    assert back.midi_vol == 45 and back.midi_mute is True
    # a later bellmap save keeps the sound
    assert store.set([8, 7, 6, 5, 4, 3, 2, 1]) is None
    back = BM.BellMapStore(nvm)
    assert back.midi_vol == 45 and back.midi_mute is True


@case
def test_serial_midi_vol_while_ringing_defers_nvm_write():
    din, usb, rg = make_ring()
    nvm = CPNvm()
    store = BM.BellMapStore(nvm)
    host = FakeHost(rg, store, tower="active")
    tuner = tune.Tuner(host, clock_ms=lambda: 1000)
    a = tuner.handle("midi_vol", None, None, (30, None))
    assert a["ok"] is True and a["why"] == "deferred", a
    assert din.sent == [("cc", 7, 30)]            # sent at once, saved later
    assert nvm.writes == 0 and store.dirty is True
    assert store.flush_if_quiet(True) is None
    assert BM.BellMapStore(nvm).midi_vol == 30


# ---- startup and resync -------------------------------------------------------

@case
def test_startup_loads_nvm_sound_and_sends_both_ccs():
    nvm = CPNvm()
    st = BM.BellMapStore(nvm)
    st.set_sound(64, True)
    din, usb, rg, store, rs = boot(nvm)
    assert rg.midi_volume == 64 and rg.midi_muted is True
    for s in (din, usb):
        assert s.sent == [("cc", 102, 127), ("cc", 7, 0)], s.sent
    # the heartbeat reads mv / mm from the ring: the NVM values from the start
    assert (rg.midi_volume, rg.midi_muted) == (store.midi_vol, store.midi_mute)


@case
def test_startup_from_v1_image_keeps_map_and_uses_default_sound():
    nvm = CPNvm()
    nvm.b[BM.NVM_OFFSET:BM.NVM_OFFSET + BM.V1_USED_B] = v1_image([1, 4, 6, 8, 5, 3, 7, 2], [0] * 8)
    din, usb, rg, store, rs = boot(nvm)
    assert rg.bell_map == [1, 4, 6, 8, 5, 3, 7, 2]
    assert rg.midi_volume == BM.DEFAULT_MIDI_VOL and rg.midi_muted is False
    assert din.sent == [("cc", 102, 0), ("cc", 7, BM.DEFAULT_MIDI_VOL)]
    assert nvm.writes == 0


@case
def test_resync_schedule_and_not_while_ringing():
    assert R.MIDI_VOL_RESYNC_AT_S == (15, 30, 60)
    assert R.MIDI_VOL_RESYNC_EVERY_S == 60
    nvm = CPNvm()
    BM.BellMapStore(nvm).set_sound(64, False)
    din, usb, rg, store, rs = boot(nvm)
    t0 = rs.start_ms
    din.sent.clear()

    def at(sec):
        return rs.step(t0 + int(sec * S))

    assert at(14.9) is False and din.sent == []
    assert at(15) is True
    assert din.sent == [("cc", 102, 0), ("cc", 7, 64)] and usb.sent[-2:] == din.sent
    din.sent.clear()
    assert at(20) is False and at(29.9) is False
    assert at(30) is True and len(din.sent) == 2
    din.sent.clear()
    # a bell sounding at +60 s: nothing sent until it stops
    rg.sounding[0] = True
    assert at(60) is False and at(61) is False and din.sent == []
    rg.sounding[0] = False
    assert at(61.5) is True and din.sent == [("cc", 102, 0), ("cc", 7, 64)]
    din.sent.clear()
    # then every 60 s after the last send, and a waiting delayed note counts as busy
    assert at(121) is False
    rg._delay_q.append((0, 0, 0, True, 0, 0))
    assert at(121.5) is False and din.sent == []
    rg._delay_q = []
    assert at(121.6) is True and len(din.sent) == 2
    din.sent.clear()
    assert at(150) is False
    # a slider move in between is what gets re-sent
    rg.set_midi_vol(volume=20)
    din.sent.clear()
    assert at(181.6) is True
    assert din.sent == [("cc", 102, 0), ("cc", 7, 20)]
    assert rs.sent == 5


@case
def test_concentrator_wires_startup_and_resync_outside_the_sense_loop():
    src_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
    src = open(os.path.join(src_dir, "concentrator.py")).read()
    assert "self.ring.set_midi_vol(force=True)" in src
    assert "self.ring.midi_volume = self.bell_map.midi_vol" in src
    assert "self.ring.midi_muted = self.bell_map.midi_mute" in src
    task = src[src.index("async def serial_status_task"):]
    task = task[:task.index("\n    def ", 10)] if "\n    def " in task[10:] else task
    assert "rs.step(self.ring.clock_ms())" in task
    # the resync is never stepped from the per-edge sense path
    assert src.count("rs.step(") == 1


finish()
