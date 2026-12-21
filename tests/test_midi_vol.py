# test_midi_vol.py -- Zynthian mute / volume from the serial line:
# {"cmd":"midi_vol","volume":0..127,"mute":true|false} -> CC 102 (mute) and
# CC 7 (volume) on every MIDI output; heartbeat "mv" / "mm" read-back.
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import *  # noqa: E402

import heads_cc
import midi_ports as MP
import ring as R
import serial_status as SS
import tune


class FakeInput:
    def __init__(self):
        self.value = True


class FakeLaser:
    def __init__(self):
        self.duty_cycle = 0


class Sink:
    """Stands in for an adafruit_midi.MIDI: records what was sent."""

    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)


class Boom:
    def send(self, msg):
        raise OSError("port gone")


def make_ring(outputs=None, midi=None):
    return R.Ring([FakeInput() for _ in range(8)], [FakeLaser() for _ in range(8)],
                  midi=midi, outputs=outputs, clock_ms=lambda: 1000)


class FakeHost:
    def __init__(self, ring, tower="inactive"):
        self.n = 8
        self.tower = type("T", (), {"tower": tower})()
        self.ring = ring
        self.gate = type("G", (), {"kind": ["head_new"] * 8})()
        self.survey_state = type("S", (), {"phase": "idle", "last_result": None})()
        self.refresher = type("R", (), {
            "target": {}, "readback": {}, "default_duty": 32768,
            "min_duty": 0, "max_duty": 65535, "set_target": lambda self, c, v: None,
        })()
        self.bells = []
        self.mux = None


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


def two_ports():
    din, usb = Sink(), Sink()
    outs = [MP.MidiOut("five_pin", din, list(MP.DEFAULT_NOTES)),
            MP.MidiOut("usb", usb, list(MP.DEFAULT_NOTES))]
    return din, usb, outs


# ---- constants and CC encoding ----------------------------------------------

@case
def test_cc_constants():
    assert MP.MIDI_CC_VOLUME == 7
    assert MP.MIDI_CC_MUTE == 102
    assert MP.MIDI_CC_MAX == 127
    assert MP.MIDI_VOLUME_DEFAULT == 100
    assert (MP.MIDI_MUTE_ON, MP.MIDI_MUTE_OFF) == (127, 0)
    # heads reports use CC 102 too, but only on USB MIDI channel 16
    assert heads_cc.CC_HEAD == MP.MIDI_CC_MUTE
    assert heads_cc.CC_CHANNEL == 16
    assert MP.DEFAULT_CHANNEL != heads_cc.CC_CHANNEL


@case
def test_cc_msg_uses_adafruit_control_change_on_the_port_channel():
    # a stand-in adafruit_midi whose MIDI puts the channel in the status byte,
    # as the real one does with out_channel
    pkg = types.ModuleType("adafruit_midi")
    pkg.__path__ = []
    mod = types.ModuleType("adafruit_midi.control_change")

    class ControlChange:
        def __init__(self, control, value, **kw):
            self.control = control
            self.value = value

    mod.ControlChange = ControlChange
    saved = {k: sys.modules.get(k) for k in ("adafruit_midi", "adafruit_midi.control_change")}
    sys.modules["adafruit_midi"] = pkg
    sys.modules["adafruit_midi.control_change"] = mod
    try:
        m = MP.cc_msg(MP.MIDI_CC_VOLUME, 64)
        assert isinstance(m, ControlChange) and (m.control, m.value) == (7, 64)
        m = MP.cc_msg(MP.MIDI_CC_MUTE, 255)          # masked to 7 bits
        assert (m.control, m.value) == (102, 127)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    # host without adafruit_midi: the tuple form
    assert MP.cc_msg(7, 5) == ("cc", 7, 5)
    # the wire bytes the task names: status 0xB0 | channel
    status = 0xB0 | ((MP.DEFAULT_CHANNEL - 1) & 0x0F)
    assert bytes((status, MP.MIDI_CC_MUTE & 0x7F, 127 & 0x7F)) == b"\xb0\x66\x7f"


@case
def test_midiout_send_cc_respects_ready_and_errors():
    s = Sink()
    out = MP.MidiOut("usb", s, list(MP.DEFAULT_NOTES), ready=lambda: False)
    assert out.send_cc(7, 10) is False and out.skipped == 1 and s.sent == []
    out.ready = lambda: True
    assert out.send_cc(7, 10) is True and s.sent == [("cc", 7, 10)]
    bad = MP.MidiOut("usb", Boom(), list(MP.DEFAULT_NOTES), log=lambda *a: None)
    assert bad.send_cc(7, 10) is False and bad.errors == 1
    assert MP.MidiOut("usb", None, list(MP.DEFAULT_NOTES)).send_cc(7, 1) is False


# ---- Ring ----------------------------------------------------------------------

@case
def test_ring_defaults_and_mute_unmute_emit_cc102_and_cc7_on_every_port():
    din, usb, outs = two_ports()
    rg = make_ring(outputs=outs)
    assert rg.midi_volume == MP.MIDI_VOLUME_DEFAULT and rg.midi_muted is False

    # mute only: CC 102 only
    assert rg.set_midi_vol(mute=True) == (100, True)
    for s in (din, usb):
        assert s.sent == [("cc", 102, 127)], s.sent
        s.sent.clear()

    assert rg.set_midi_vol(mute=False) == (100, False)
    for s in (din, usb):
        assert s.sent == [("cc", 102, 0)], s.sent
        s.sent.clear()

    # volume only, while unmuted: CC 7 only (no CC 102 before it)
    assert rg.set_midi_vol(volume=40) == (40, False)
    assert din.sent == [("cc", 7, 40)]
    din.sent.clear()

    # volume only, while muted: kept, and CC 7 stays 0
    rg.set_midi_vol(mute=True)
    din.sent.clear()
    assert rg.set_midi_vol(volume=90) == (90, True)
    assert din.sent == [("cc", 7, 0)]
    din.sent.clear()
    # unmute: CC 102 only (CC 7 was not changed by the mute)
    assert rg.set_midi_vol(mute=False) == (90, False)
    assert din.sent == [("cc", 102, 0)]

    # bounds 0 and 127
    din.sent.clear()
    rg.set_midi_vol(volume=0)
    assert din.sent[-1] == ("cc", 7, 0)
    rg.set_midi_vol(volume=127)
    assert din.sent[-1] == ("cc", 7, 127)


@case
def test_ring_legacy_single_midi_path():
    m = Sink()
    rg = make_ring(midi=m)
    rg.set_midi_vol(volume=12, mute=False)      # volume changed, mute not
    assert m.sent == [("cc", 7, 12)]


@case
def test_one_failing_port_does_not_stop_the_other():
    usb = Sink()
    outs = [MP.MidiOut("five_pin", Boom(), list(MP.DEFAULT_NOTES), log=lambda *a: None),
            MP.MidiOut("usb", usb, list(MP.DEFAULT_NOTES))]
    rg = make_ring(outputs=outs)
    rg.set_midi_vol(mute=True)
    assert usb.sent == [("cc", 102, 127)]
    rg.set_midi_vol(force=True)
    assert usb.sent == [("cc", 102, 127), ("cc", 102, 127), ("cc", 7, 0)]


# ---- serial command parsing ---------------------------------------------------

@case
def test_parse_midi_vol_valid():
    assert "midi_vol" in tune.KNOWN_CMDS
    p = tune.parse_command
    assert p(json.dumps({"cmd": "midi_vol", "volume": 0}), 8) == ("midi_vol", None, None, (0, None))
    assert p(json.dumps({"cmd": "midi_vol", "volume": 127}), 8)[3] == (127, None)
    assert p(json.dumps({"cmd": "midi_vol", "mute": True}), 8)[3] == (None, True)
    assert p(json.dumps({"cmd": "midi_vol", "mute": False}), 8)[3] == (None, False)
    assert p(json.dumps({"cmd": "midi_vol", "volume": 55, "mute": True}), 8)[3] == (55, True)


@case
def test_parse_midi_vol_invalid():
    bad = [
        {"cmd": "midi_vol"},
        {"cmd": "midi_vol", "volume": -1},
        {"cmd": "midi_vol", "volume": 128},
        {"cmd": "midi_vol", "volume": True},
        {"cmd": "midi_vol", "volume": 50.5},
        {"cmd": "midi_vol", "volume": 50.0},
        {"cmd": "midi_vol", "volume": "50"},
        {"cmd": "midi_vol", "volume": None},
        {"cmd": "midi_vol", "mute": 1},
        {"cmd": "midi_vol", "mute": "true"},
        {"cmd": "midi_vol", "mute": None},
        {"cmd": "midi_vol", "volume": 10, "ch": 1},
        {"cmd": "midi_vol", "volume": 10, "extra": 1},
    ]
    for b in bad:
        try:
            tune.parse_command(json.dumps(b), 8)
            assert False, "expected ValueError for %r" % (b,)
        except ValueError:
            pass


# ---- serial line end to end ---------------------------------------------------

@case
def test_serial_midi_vol_ack_and_allowed_while_ringing():
    din, usb, outs = two_ports()
    host = FakeHost(make_ring(outputs=outs), tower="active")   # ringing
    tuner = tune.Tuner(host, clock_ms=lambda: 1000)
    port = FakeSerialPort()
    st = tune.SerialTune(port, tuner)

    port.feed({"cmd": "midi_vol", "volume": 64})
    st.poll(1.0)
    a = port.acks()[-1]
    assert a["cmd"] == "midi_vol" and a["ok"] is True and a["why"] is None, a
    assert a["volume"] == 64 and a["mute"] is False
    assert din.sent == [("cc", 7, 64)]

    port.feed({"cmd": "midi_vol", "mute": True})
    st.poll(2.0)
    a = port.acks()[-1]
    assert a["ok"] is True and a["volume"] == 64 and a["mute"] is True
    assert din.sent[-1:] == [("cc", 102, 127)] and ("cc", 7, 0) not in din.sent
    assert usb.sent[-1:] == [("cc", 102, 127)]

    port.feed({"cmd": "midi_vol", "mute": False, "volume": 20})
    st.poll(3.0)
    a = port.acks()[-1]
    assert a["ok"] is True and a["volume"] == 20 and a["mute"] is False
    assert din.sent[-2:] == [("cc", 102, 0), ("cc", 7, 20)]

    # a bad one is refused and sends nothing
    n = len(din.sent)
    port.feed({"cmd": "midi_vol", "volume": 200})
    st.poll(4.0)
    a = port.acks()[-1]
    assert a["ok"] is False and a["why"] == "bad volume", a
    assert len(din.sent) == n
    assert host.ring.midi_volume == 20


@case
def test_serial_midi_vol_without_ring():
    host = FakeHost(None)
    tuner = tune.Tuner(host, clock_ms=lambda: 1000)
    a = tuner.handle("midi_vol", None, None, (10, None))
    assert a["ok"] is False and a["cmd"] == "midi_vol"


# ---- heartbeat ----------------------------------------------------------------

@case
def test_serial_heartbeat_carries_mv_and_mm():
    assert "mv" in SS.SERIAL_BODY_EXTRA and "mm" in SS.SERIAL_BODY_EXTRA
    doc = {
        "schema": "sand.panel/v1", "type": "heartbeat", "src": "sandswing",
        "id": "p1", "boot_id": "b1", "seq": 1,
        "body": {
            "panel": [], "panel_state": [], "sync": "synced", "uid": "u",
            "chan": [], "link": "off", "tower": "inactive", "last_seq": 0,
            "uptime_s": 10, "last_reset": None,
            "mv": 64, "mm": True,
        },
    }
    port = FakeSerialPort()
    ss = SS.SerialStatus(port, lambda: doc, period_s=10.0, now=0.0)
    ss.step(10.0)
    lines = [l for l in port.tx.decode("utf-8").splitlines() if l.strip()]
    out = json.loads(lines[0])
    assert out["body"]["mv"] == 64 and out["body"]["mm"] is True


@case
def test_concentrator_heartbeat_sets_mv_mm_from_ring():
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src",
                            "concentrator.py")).read()
    assert '"mv": self.ring.midi_volume' in src
    assert '"mm": self.ring.midi_muted' in src


finish()
