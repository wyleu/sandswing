# test_bell_map.py -- NVM bellmap + per-channel delay_ms store, serial command,
# mapped MIDI notes, non-blocking delay queue, and heartbeat read-back.
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import *  # noqa: E402

import bell_map as BM
import head_store as HS
import midi_ports
import midi_stamp
import ring as R
import serial_status as SS
import tune

NVM_LEN = 4096


class CPNvm:
    """Fake microcontroller.nvm (slice-readable/writable bytearray, counts writes)."""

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
    def __init__(self, val=True):
        self.value = val


class FakeLaser:
    def __init__(self):
        self.duty_cycle = 0


class FakeMidi:
    def __init__(self):
        self.msgs = []

    def send(self, msg):
        self.msgs.append(msg)


class FakeStampPort:
    def __init__(self):
        self.frames = []

    def write(self, data):
        self.frames.append(bytes(data))
        return len(data)


class FakeSerialPort:
    def __init__(self):
        self.rx = bytearray()
        self.tx = bytearray()
        self.connected = True
        self.timeout = 0

    @property
    def in_waiting(self):
        return len(self.rx)

    def read(self, n):
        out = bytes(self.rx[:n])
        self.rx = self.rx[n:]
        return out

    def write(self, data):
        self.tx += bytes(data)
        return len(data)

    def feed(self, obj):
        self.rx += (json.dumps(obj) + "\n").encode("utf-8")

    def acks(self):
        lines = [l for l in self.tx.decode("utf-8").splitlines() if l.strip()]
        return [json.loads(l) for l in lines]


class FakeHost:
    def __init__(self, nvm=None, tower="inactive"):
        self.n = 8
        self.tower = type("T", (), {"tower": tower})()
        self.bell_map = BM.BellMapStore(nvm if nvm is not None else CPNvm())
        self.ring = R.Ring(
            [FakeInput() for _ in range(8)],
            [FakeLaser() for _ in range(8)],
            send_fn=lambda ch, note, on: None,
            clock_ms=lambda: 1000,
        )
        self.gate = type("G", (), {"kind": ["head_new"] * 8})()
        self.survey_state = type("S", (), {"phase": "idle", "last_result": None})()
        self.refresher = type("R", (), {
            "target": {}, "readback": {}, "default_duty": 32768,
            "min_duty": 0, "max_duty": 65535, "set_target": lambda self, c, v: None,
        })()
        self.bells = []
        self.mux = None


# ---- NVM layout and round-trip -----------------------------------------------

@case
def test_nvm_layout_no_overlap_with_head_store_or_watchdog():
    assert BM.NVM_OFFSET >= HS.NVM_OFFSET + HS.NVM_SIZE
    assert BM.NVM_USED_B <= BM.NVM_SIZE
    assert BM.NVM_OFFSET + BM.NVM_SIZE <= NVM_LEN - HS.WATCHDOG_MARK_B
    # Both stores share the same NVM without clobbering each other
    nvm = CPNvm()
    hs = HS.HeadStore(nvm)
    bm = BM.BellMapStore(nvm)
    assert hs.save(0, 12000, 20000, "H1") is None
    assert bm.set([8, 7, 6, 5, 4, 3, 2, 1], [10, 20, 30, 40, 50, 60, 70, 80], quiet=True) is None
    assert HS.HeadStore(nvm).slots[0] == (12000, 20000, "H1")
    reloaded = BM.BellMapStore(nvm)
    assert reloaded.state == "ok"
    assert reloaded.bell_map == [8, 7, 6, 5, 4, 3, 2, 1]
    assert reloaded.delay_ms == [10, 20, 30, 40, 50, 60, 70, 80]


@case
def test_nvm_empty_and_corruption_fall_back_to_identity_zero():
    nvm = CPNvm()
    st = BM.BellMapStore(nvm)
    assert st.state == "empty"
    assert st.bell_map == [1, 2, 3, 4, 5, 6, 7, 8]
    assert st.delay_ms == [0] * 8

    # Save valid, then corrupt one byte in payload -> bad checksum -> identity + 0
    assert st.set([8, 1, 2, 3, 4, 5, 6, 7], [0, 50, 100, 0, 0, 0, 0, 2000], quiet=True) is None
    nvm.b[BM.NVM_OFFSET + BM.MAP_AT] ^= 0x01
    bad = BM.BellMapStore(nvm)
    assert bad.state == "bad checksum"
    assert bad.bell_map == [1, 2, 3, 4, 5, 6, 7, 8]
    assert bad.delay_ms == [0] * 8

    # Bad version
    assert st.set([8, 1, 2, 3, 4, 5, 6, 7], [0] * 8, quiet=True) is None
    nvm.b[BM.NVM_OFFSET + 2] = 99
    assert BM.BellMapStore(nvm).state == "bad version"

    # Out-of-range values with valid CRC -> bad values -> identity + 0
    img = st.image([8, 1, 2, 3, 4, 5, 6, 7], [0] * 8)
    img[BM.MAP_AT] = 9  # invalid bell > 8
    end = BM.NVM_USED_B - BM.CRC_B
    BM._put16(img, end, BM.crc16(img, end))
    nvm.b[BM.NVM_OFFSET:BM.NVM_OFFSET + BM.NVM_USED_B] = img
    bad_val = BM.BellMapStore(nvm)
    assert bad_val.state == "bad values"
    assert bad_val.bell_map == [1, 2, 3, 4, 5, 6, 7, 8]
    assert bad_val.delay_ms == [0] * 8

    # Too-small NVM / None NVM
    assert BM.BellMapStore(None).state == "none"
    assert BM.BellMapStore(CPNvm(BM.NVM_OFFSET + BM.NVM_SIZE)).state == "nvm too small"


@case
def test_quiet_write_deferral():
    nvm = CPNvm()
    st = BM.BellMapStore(nvm)
    # While ringing (quiet=False): RAM updates immediately, NVM untouched
    assert st.set([8, 2, 3, 4, 5, 6, 7, 1], [150, 0, 0, 0, 0, 0, 0, 25], quiet=False) is None
    assert st.bell_map == [8, 2, 3, 4, 5, 6, 7, 1]
    assert st.delay_ms == [150, 0, 0, 0, 0, 0, 0, 25]
    assert st.dirty is True
    assert nvm.writes == 0

    # Still ringing: flush does nothing
    assert st.flush_if_quiet(False) is None
    assert st.dirty is True
    assert nvm.writes == 0

    # Now quiet: flush persists once
    assert st.flush_if_quiet(True) is None
    assert st.dirty is False
    assert nvm.writes == 1
    reloaded = BM.BellMapStore(nvm)
    assert reloaded.bell_map == [8, 2, 3, 4, 5, 6, 7, 1]
    assert reloaded.delay_ms == [150, 0, 0, 0, 0, 0, 0, 25]


# ---- Serial command parsing & handling ---------------------------------------

@case
def test_parse_command_bellmap_valid_and_invalid():
    cmd, ch, field, val = tune.parse_command(
        json.dumps({"cmd": "bellmap", "map": [8, 7, 6, 5, 4, 3, 2, 1],
                    "delay_ms": [0, 50, 100, 150, 200, 250, 300, 2000]}), 8)
    assert cmd == "bellmap" and ch is None and field is None
    assert val == ([8, 7, 6, 5, 4, 3, 2, 1], [0, 50, 100, 150, 200, 250, 300, 2000])

    # delay_ms omitted defaults to [0]*8
    cmd, _, _, val = tune.parse_command(
        json.dumps({"cmd": "bellmap", "map": [1, 2, 3, 4, 5, 6, 7, 8]}), 8)
    assert val == ([1, 2, 3, 4, 5, 6, 7, 8], [0] * 8)

    bad_payloads = [
        {"cmd": "bellmap"},                                           # missing map
        {"cmd": "bellmap", "map": [1, 2, 3]},                         # short map
        {"cmd": "bellmap", "map": [0, 2, 3, 4, 5, 6, 7, 8]},          # bell 0
        {"cmd": "bellmap", "map": [1, 2, 3, 4, 5, 6, 7, 9]},          # bell 9
        {"cmd": "bellmap", "map": [True, 2, 3, 4, 5, 6, 7, 8]},       # bool
        {"cmd": "bellmap", "map": [1, 2, 3, 4, 5, 6, 7, 8], "delay_ms": [0] * 7},
        {"cmd": "bellmap", "map": [1, 2, 3, 4, 5, 6, 7, 8], "delay_ms": [-1] + [0] * 7},
        {"cmd": "bellmap", "map": [1, 2, 3, 4, 5, 6, 7, 8], "delay_ms": [2001] + [0] * 7},
        {"cmd": "bellmap", "map": [1, 2, 3, 4, 5, 6, 7, 8], "delay_ms": [False] + [0] * 7},
        {"cmd": "bellmap", "map": [1, 2, 3, 4, 5, 6, 7, 8], "extra": 1},
    ]
    for p in bad_payloads:
        try:
            tune.parse_command(json.dumps(p), 8)
            assert False, "expected ValueError for %r" % (p,)
        except ValueError:
            pass


@case
def test_serial_tune_handles_bellmap_quiet_and_ringing():
    nvm = CPNvm()
    host = FakeHost(nvm=nvm, tower="inactive")
    tuner = tune.Tuner(host, clock_ms=lambda: 1000)
    port = FakeSerialPort()
    st = tune.SerialTune(port, tuner)

    port.feed({"cmd": "bellmap", "map": [8, 2, 3, 4, 5, 6, 7, 1],
               "delay_ms": [120, 0, 0, 0, 0, 0, 0, 45]})
    st.poll(1.0)
    acks = port.acks()
    assert len(acks) == 1
    assert acks[0]["ok"] is True and acks[0]["why"] is None
    assert acks[0]["bm"] == [8, 2, 3, 4, 5, 6, 7, 1]
    assert acks[0]["bd"] == [120, 0, 0, 0, 0, 0, 0, 45]
    assert host.ring.bell_map == [8, 2, 3, 4, 5, 6, 7, 1]
    assert host.ring.delay_ms == [120, 0, 0, 0, 0, 0, 0, 45]
    assert nvm.writes == 1

    # While ringing: updates RAM + ring immediately, defers NVM write
    host.tower.tower = "active"
    port.tx = bytearray()
    port.feed({"cmd": "bellmap", "map": [1, 2, 3, 4, 5, 6, 7, 8], "delay_ms": [0] * 8})
    st.poll(2.0)
    acks = port.acks()
    assert acks[0]["ok"] is True and acks[0]["why"] == "deferred"
    assert host.bell_map.dirty is True
    assert nvm.writes == 1
    assert host.ring.bell_map == [1, 2, 3, 4, 5, 6, 7, 8]


# ---- Mapped MIDI output and non-blocking delay queue -------------------------

@case
def test_mapped_midi_note_and_sysex_stamp():
    now = [1000]
    midi = FakeMidi()
    stamp_port = FakeStampPort()
    stamp = midi_stamp.MidiStamp(stamp_port, lambda: now[0], clock_period_ms=0)
    out = midi_ports.MidiOut("usb", midi, midi_ports.DEFAULT_NOTES, stamp=stamp)

    orig_note_msg = midi_ports._note_msg
    midi_ports._note_msg = lambda note, on: ("ON" if on else "OFF", note)
    try:
        inputs = [FakeInput(True) for _ in range(8)]
        lasers = [FakeLaser() for _ in range(8)]
        ring = R.Ring(inputs, lasers, outputs=[out], clock_ms=lambda: now[0],
                      bell_map=[8, 2, 3, 4, 5, 6, 7, 1], delay_ms=[0] * 8)
        ring.start({0: "head_new", 7: "head_new"})

        # ch 0 mapped to bell 8 -> note 53 (NOTES[7]), SysEx cc = 8
        ring.edge(0, True, 1000)
        assert midi.msgs == [("ON", R.NOTES[7])], midi.msgs
        assert len(stamp_port.frames) == 1
        assert stamp_port.frames[0][6] == 8  # cc byte = bell 8

        # ch 7 mapped to bell 1 -> note 65 (NOTES[0]), SysEx cc = 1
        ring.edge(7, True, 1010)
        assert midi.msgs == [("ON", R.NOTES[7]), ("ON", R.NOTES[0])], midi.msgs
        assert stamp_port.frames[1][6] == 1

        # Delayed stroke: SysEx stamp carries due_ms = t_edge + delay_ms
        ring.set_bell_map([8, 2, 3, 4, 5, 6, 7, 1], [0, 200, 0, 0, 0, 0, 0, 0])
        ring.heads[1] = "head_new"
        ring.rest_held[1] = False
        ring.prev_held[1] = False
        now[0] = 2000
        ring.edge(1, True, 2000)
        assert len(midi.msgs) == 2  # delayed, not emitted yet
        now[0] = 2200
        ring.clock()
        assert len(midi.msgs) == 3 and midi.msgs[2] == ("ON", R.NOTES[1])
        f = stamp_port.frames[2]
        assert f[6] == 2  # cc = bell 2
        t_decoded = (f[7] << 28) | (f[8] << 21) | (f[9] << 14) | (f[10] << 7) | f[11]
        assert t_decoded == 2200, t_decoded
    finally:
        midi_ports._note_msg = orig_note_msg


@case
def test_delay_queue_ordering_and_overlapping_strokes():
    now = [1000]
    sent = []

    def send_fn(ch, note, on):
        sent.append((now[0], ch, note, on))

    inputs = [FakeInput(True) for _ in range(8)]
    lasers = [FakeLaser() for _ in range(8)]
    ring = R.Ring(inputs, lasers, send_fn=send_fn, clock_ms=lambda: now[0],
                  bell_map=[8, 4, 1, 2, 3, 5, 6, 7],
                  delay_ms=[300, 100, 0, 0, 0, 0, 0, 0])
    ring.start({0: "head_new", 1: "head_new", 2: "head_new"})

    # t=1000: ch 0 (bell 8, delay 300 -> due 1300) trips
    ring.edge(0, True, 1000)
    # t=1030: ch 0 releases (NoteOff also delayed 300 -> due 1330, after NoteOn!)
    now[0] = 1030
    ring.edge(0, False, 1030)
    # t=1050: ch 1 (bell 4, delay 100 -> due 1150) trips
    now[0] = 1050
    ring.edge(1, True, 1050)
    # t=1060: ch 2 (bell 1, delay 0 -> immediate!) trips
    now[0] = 1060
    ring.edge(2, True, 1060)

    # Only ch 2 should have fired immediately
    assert sent == [(1060, 2, R.NOTES[0], True)], sent

    # t=1149: nothing else due yet
    now[0] = 1149
    ring.clock()
    assert len(sent) == 1

    # t=1150: ch 1 fires (bell 4 -> NOTES[3])
    now[0] = 1150
    ring.clock()
    assert sent[-1] == (1150, 1, R.NOTES[3], True), sent

    # t=1300: ch 0 NoteOn fires (bell 8 -> NOTES[7])
    now[0] = 1300
    ring.settle()
    assert sent[-1] == (1300, 0, R.NOTES[7], True), sent

    # t=1330: ch 0 NoteOff fires AFTER its NoteOn
    now[0] = 1330
    ring.clock()
    assert sent[-1] == (1330, 0, R.NOTES[7], False), sent


@case
def test_delay_queue_cancelled_on_stop_and_drop():
    now = [1000]
    sent = []
    inputs = [FakeInput(True) for _ in range(8)]
    lasers = [FakeLaser() for _ in range(8)]
    ring = R.Ring(inputs, lasers, send_fn=lambda ch, note, on: sent.append((ch, note, on)),
                  clock_ms=lambda: now[0], delay_ms=[500, 0, 0, 0, 0, 0, 0, 0])
    ring.start({0: "head_new"})
    ring.edge(0, True, 1000)
    assert sent == []
    ring.drop(0)
    now[0] = 2000
    ring.clock()
    assert sent == [], "dropped head must not emit phantom delayed note"


@case
def test_serial_status_heartbeat_carries_bm_and_bd():
    assert "bm" in SS.SERIAL_BODY_EXTRA
    assert "bd" in SS.SERIAL_BODY_EXTRA
    doc = {
        "schema": "sand.panel/v1", "type": "heartbeat", "src": "sandswing",
        "id": "p1", "boot_id": "b1", "seq": 1,
        "body": {
            "panel": [], "panel_state": [], "sync": "synced", "uid": "u",
            "chan": [], "link": "off", "tower": "inactive", "last_seq": 0,
            "uptime_s": 10, "last_reset": None,
            "bm": [8, 2, 3, 4, 5, 6, 7, 1],
            "bd": [100, 0, 0, 0, 0, 0, 0, 25],
        },
    }
    port = FakeSerialPort()
    ss = SS.SerialStatus(port, lambda: doc, period_s=10.0, now=0.0)
    ss.step(10.0)
    lines = [l for l in port.tx.decode("utf-8").splitlines() if l.strip()]
    assert len(lines) == 1, lines
    out = json.loads(lines[0])
    assert out["body"]["bm"] == [8, 2, 3, 4, 5, 6, 7, 1]
    assert out["body"]["bd"] == [100, 0, 0, 0, 0, 0, 0, 25]


# ---- NVM version 2: midi_vol / midi_mute, and version 1 images ---------------

def v1_image(bell_map, delay_ms):
    """A version 1 image exactly as sw-bellmap-v1 wrote it (30 bytes, CRC at 28)."""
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


def put(nvm, img):
    nvm.b[BM.NVM_OFFSET:BM.NVM_OFFSET + len(img)] = img


@case
def test_v2_layout_and_round_trip_with_crc():
    assert BM.NVM_VERSION == 2
    assert BM.NVM_USED_B == 32 <= BM.NVM_SIZE
    assert BM.V1_USED_B == 30
    assert BM.DEFAULT_MIDI_VOL == midi_ports.MIDI_VOLUME_DEFAULT
    nvm = CPNvm()
    st = BM.BellMapStore(nvm)
    assert st.set([8, 1, 4, 3, 5, 6, 2, 7], [0, 5, 10, 15, 20, 25, 30, 2000]) is None
    assert st.set_sound(37, True) is None
    img = bytes(nvm.b[BM.NVM_OFFSET:BM.NVM_OFFSET + BM.NVM_USED_B])
    assert img[2] == BM.NVM_VERSION
    assert img[BM.MIDI_VOL_AT] == 37 and img[BM.MIDI_MUTE_AT] == BM.MIDI_MUTE_ON_B
    end = BM.NVM_USED_B - BM.CRC_B
    assert BM.crc16(img, end) == BM._u16(img, end)
    back = BM.BellMapStore(nvm)
    assert back.state == "ok" and back.version == 2
    assert back.bell_map == [8, 1, 4, 3, 5, 6, 2, 7]
    assert back.delay_ms == [0, 5, 10, 15, 20, 25, 30, 2000]
    assert back.midi_vol == 37 and back.midi_mute is True
    # bellmap set keeps the sound
    assert back.set([1, 2, 3, 4, 5, 6, 7, 8]) is None
    again = BM.BellMapStore(nvm)
    assert again.midi_vol == 37 and again.midi_mute is True
    assert again.set_sound(0, False) is None
    assert BM.BellMapStore(nvm).midi_vol == 0
    assert again.set_sound(127, None) is None
    assert BM.BellMapStore(nvm).midi_vol == 127


@case
def test_v2_corruption_and_bad_values_fall_back_to_defaults():
    nvm = CPNvm()
    st = BM.BellMapStore(nvm)
    st.set([8, 1, 4, 3, 5, 6, 2, 7], [1] * 8)
    st.set_sound(37, True)
    for at in (BM.MAP_AT, BM.MIDI_VOL_AT, BM.MIDI_MUTE_AT, BM.NVM_USED_B - 1):
        saved = nvm.b[BM.NVM_OFFSET + at]
        nvm.b[BM.NVM_OFFSET + at] = saved ^ 0x01
        bad = BM.BellMapStore(nvm)
        assert bad.state == "bad checksum", (at, bad.state)
        assert bad.bell_map == list(BM.DEFAULT_MAP)
        assert bad.midi_vol == BM.DEFAULT_MIDI_VOL and bad.midi_mute is BM.DEFAULT_MIDI_MUTE
        nvm.b[BM.NVM_OFFSET + at] = saved
    # valid CRC but out-of-range sound or mute byte -> bad values -> defaults
    for at, val in ((BM.MIDI_VOL_AT, 128), (BM.MIDI_MUTE_AT, 2)):
        img = st.image([8, 1, 4, 3, 5, 6, 2, 7], [1] * 8, 37, True)
        img[at] = val
        end = BM.NVM_USED_B - BM.CRC_B
        BM._put16(img, end, BM.crc16(img, end))
        put(nvm, img)
        bad = BM.BellMapStore(nvm)
        assert bad.state == "bad values", (at, bad.state)
        assert bad.bell_map == list(BM.DEFAULT_MAP)
        assert bad.midi_vol == BM.DEFAULT_MIDI_VOL and bad.midi_mute is False
    # unknown version
    img = st.image([8, 1, 4, 3, 5, 6, 2, 7], [1] * 8, 37, True)
    img[2] = 3
    put(nvm, img)
    assert BM.BellMapStore(nvm).state == "bad version"


@case
def test_v1_image_keeps_map_and_delays_and_defaults_sound():
    nvm = CPNvm()
    put(nvm, v1_image([1, 4, 6, 8, 5, 3, 7, 2], [0, 10, 0, 20, 0, 30, 0, 40]))
    before = bytes(nvm.b)
    st = BM.BellMapStore(nvm)
    assert st.state == "ok" and st.version == 1
    assert st.bell_map == [1, 4, 6, 8, 5, 3, 7, 2]
    assert st.delay_ms == [0, 10, 0, 20, 0, 30, 0, 40]
    assert st.midi_vol == BM.DEFAULT_MIDI_VOL and st.midi_mute is False
    assert bytes(nvm.b) == before and nvm.writes == 0 and st.dirty is False
    # the next change stores version 2 with the kept map / delays
    assert st.set_sound(55, None) is None
    assert nvm.writes == 1
    back = BM.BellMapStore(nvm)
    assert back.version == 2
    assert back.bell_map == [1, 4, 6, 8, 5, 3, 7, 2]
    assert back.delay_ms == [0, 10, 0, 20, 0, 30, 0, 40]
    assert back.midi_vol == 55 and back.midi_mute is False


@case
def test_v1_corrupt_or_bad_values_still_fall_back():
    nvm = CPNvm()
    img = v1_image([1, 4, 6, 8, 5, 3, 7, 2], [0] * 8)
    img[BM.MAP_AT] ^= 0x01
    put(nvm, img)
    bad = BM.BellMapStore(nvm)
    assert bad.state == "bad checksum" and bad.bell_map == list(BM.DEFAULT_MAP)
    img = v1_image([1, 4, 6, 8, 5, 3, 7, 2], [0] * 8)
    img[BM.MAP_AT] = 9
    BM._put16(img, BM.V1_CRC_AT, BM.crc16(img, BM.V1_CRC_AT))
    put(nvm, img)
    assert BM.BellMapStore(nvm).state == "bad values"


@case
def test_sound_unchanged_writes_nothing_and_deferral():
    nvm = CPNvm()
    st = BM.BellMapStore(nvm)
    assert st.set_sound(BM.DEFAULT_MIDI_VOL, False) is None    # empty NVM, defaults
    assert nvm.writes == 0
    assert st.set_sound(60, None) is None
    assert nvm.writes == 1
    assert st.set_sound(60, False) is None                     # same again
    assert st.set_sound(None, False) is None
    assert st.set_sound(60, 0) is None
    assert nvm.writes == 1
    assert st.set(list(st.bell_map), list(st.delay_ms)) is None  # bellmap unchanged
    assert nvm.writes == 1
    # ringing: deferred, nothing written until quiet
    assert st.set_sound(70, True, quiet=False) is None
    assert st.dirty is True and nvm.writes == 1
    assert st.midi_vol == 70 and st.midi_mute is True
    assert st.flush_if_quiet(False) is None and nvm.writes == 1
    assert st.flush_if_quiet(True) is None
    assert st.dirty is False and nvm.writes == 2
    back = BM.BellMapStore(nvm)
    assert back.midi_vol == 70 and back.midi_mute is True
    # deferred, then put back to the stored values: flush writes nothing
    st.set_sound(71, None, quiet=False)
    assert st.dirty is True
    st.set_sound(70, None, quiet=False)
    assert st.flush_if_quiet(True) is None
    assert st.dirty is False and nvm.writes == 2
    # bad values refused, nothing changed
    for args in ((128, None), (-1, None), (True, None), (None, 2), (None, "yes")):
        try:
            st.set_sound(*args)
            assert False, args
        except ValueError:
            pass
    assert st.midi_vol == 70 and nvm.writes == 2


@case
def test_v1_with_default_sound_is_not_rewritten_for_nothing():
    nvm = CPNvm()
    put(nvm, v1_image([1, 4, 6, 8, 5, 3, 7, 2], [0] * 8))
    st = BM.BellMapStore(nvm)
    # same default sound again: no change asked, but v1 -> stays as is (no write)
    assert st.set_sound(BM.DEFAULT_MIDI_VOL, False) is None
    assert nvm.writes == 1          # upgraded to version 2 once
    assert st.set_sound(BM.DEFAULT_MIDI_VOL, False) is None
    assert nvm.writes == 1
    back = BM.BellMapStore(nvm)
    assert back.bell_map == [1, 4, 6, 8, 5, 3, 7, 2]
    assert back.midi_vol == BM.DEFAULT_MIDI_VOL


finish()
