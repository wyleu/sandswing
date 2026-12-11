# End to end: construct Concentrator on the fakes, survey (SurveyState), ring.
import json
import os
import sys
from hw import spawn, child_setup, child_finish, check, finish, run_survey, paint_once, SETTINGS
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import tune   # named laser PWM speeds (LASER_HZ)

ONCE = [8, 9, 10, 11, 12, 13, 14, 15, 16, 18, 19, 20, 21, 26, 28]
# Sense inputs: keypad.Keys holds them, handed to DigitalInOut only while the
# self-test / a survey runs (sense_keys.py), so they are claimed in turn.
SENSE = [0, 1, 2, 3, 4, 5, 6, 7]
TICKS_MASK = (1 << 29) - 1


def keypad_clock(t):
    """Fake keypad stamps edges with supervisor.ticks_ms: follow the test's
    tick list t (raw, wrapped like CircuitPython)."""
    import supervisor
    supervisor.ticks_ms = lambda: t[0] & TICKS_MASK


class FakeSntp:
    def __init__(self):
        self.calls = []

    def set_ringing(self, r):
        if not self.calls or self.calls[-1] != r:
            self.calls.append(r)

    def boot_record(self):
        return {"sync": "fake"}

    sync_state = "synced"
    server, stratum, last, peer = "10.42.0.1", 1, None, None

    def state(self):
        return self.sync_state

    def stamp(self, raw_tick=None):
        return {"tick_ms": 0, "utc_ms": None, "err_ms": None,
                "sync": "unsynced", "acc": None, "epoch": 0,
                "session": 0, "mode": "fake"}

class SessionSntp(FakeSntp):
    """set_ringing(True) on inactive->active starts a new session, like
    SntpClock; stamp() reports session and mode."""
    def __init__(self):
        FakeSntp.__init__(self)
        self.ringing, self.session, self.wakes = False, 0, 0

    def set_ringing(self, r):
        if r != self.ringing:
            self.ringing = r
            if r:
                self.session += 1
                self.wakes += 1

    def stamp(self, raw_tick=None):
        st = FakeSntp.stamp(self, raw_tick)
        st.update(session=self.session, mode="ringing" if self.ringing else "free")
        return st


DOUBLE_MS = 85            # bench: ch2 EDGEs 85 ms apart
AFTER_GAP_MS = 300        # > MIN_STROKE_GAP_MS
OTHER_CH_MS = 50          # ch2 stroke this soon after ch1's


def strokes(app, fh):
    """Waking stroke session/mode and the minimum stroke gap (int ms ticks)."""
    import concentrator
    from sntp_pico import TickClock
    level = {0: True, 1: True}                   # True = beam clear (not held)
    fh.din_fn[0] = lambda: level[0]
    fh.din_fn[1] = lambda: level[1]
    app.head[0] = app.head[1] = "new"            # heads, not plug-change sockets
    t = [1000000]
    app.ticks = TickClock(lambda: t[0])
    keypad_clock(t)
    app.ring.clock_ms = app.ticks.now
    sent = []
    concentrator.send = sent.append
    app.sntp = SessionSntp()
    app.poll_sense()                             # all clear: last_false set
    app.tower.poll()
    app._tower_step()
    tower0 = app.tower.tower

    def stroke(ch, dt_ms):
        t[0] += dt_ms
        level[ch] = False
        app.poll_sense()
        level[ch] = True
        app.poll_sense()
    stroke(0, 0)                                 # waking stroke
    stroke(0, DOUBLE_MS)                         # double: ignored
    stroke(0, AFTER_GAP_MS)                      # next stroke
    stroke(1, OTHER_CH_MS)                       # other channel: independent
    app._tower_step()
    return {"tower0": tower0, "wakes": app.sntp.wakes,
            "events": [[e["body"]["ch"], e["session"], e["mode"]] for e in sent]}


def marks_wired(app, fh):
    """The Concentrator's own Ring has a MidiMarks and records the notes its
    keypad edges make: ON at the edge, OFF at the release, a double ignored."""
    import concentrator
    from sntp_pico import TickClock
    level = {0: True}
    fh.din_fn[0] = lambda: level[0]
    t = [1000000]
    app.ticks = TickClock(lambda: t[0])
    keypad_clock(t)
    app.ring.clock_ms = app.ticks.now
    concentrator.send = lambda obj, keep=True: None
    app.sntp = SessionSntp()
    app.head[0] = "new"
    app.poll_sense()
    app.ring.start({0: "head_new"})

    def stroke(dt_ms):
        t[0] += dt_ms
        level[0] = False
        app.poll_sense()
        t[0] += 40
        level[0] = True
        app.poll_sense()
    stroke(0)
    stroke(85)                                   # a double: no note
    stroke(AFTER_GAP_MS)
    mk = app.ring.marks
    return {"marks": [[mk.ch[i], mk.on[i]] for i in range(min(mk.count, mk.n))],
            "lag": [int(mk.lag[i]) for i in range(min(mk.count, mk.n))],
            "kind": type(mk).__name__}


def stuck_head(app, fh):
    """ch1 flickers on its threshold (held 3 ms, clear 2 ms) for ever: after
    tune.stuck_after_s the tune gate lets thr / drive through, its DOUBLE lines
    are hushed; a real stroke on ch2 shuts the gate again."""
    import concentrator
    import stuck
    from sntp_pico import TickClock
    level = {0: True, 1: True}                   # True = beam clear (not held)
    fh.din_fn[0] = lambda: level[0]
    fh.din_fn[1] = lambda: level[1]
    app.head[0] = app.head[1] = "new"
    app.gate.set_kind(0, "head_new")
    app.bells[0].laser.duty_cycle = 65535
    t = [1000000]
    app.ticks = TickClock(lambda: t[0])
    keypad_clock(t)
    app.ring.clock_ms = app.ticks.now
    app.tune.clock = app.ticks.now               # one tick clock, as on the Pico
    logs = []
    app.tune.stuck = stuck.StuckWatch(app.n, None, born_ms=app.ticks.now(), log=logs.append)
    sent = []
    concentrator.send = lambda obj, keep=True: sent.append(obj)
    app.sntp = SessionSntp()
    app.poll_sense()

    def flicker(ms):
        end = t[0] + ms
        while t[0] < end:
            level[0] = False
            app.poll_sense()
            t[0] += 3
            level[0] = True
            app.poll_sense()
            t[0] += 2
        app.tower.poll()
        app._tower_step()

    def thr():
        return app.tune.handle("tune", 0, "thr_step", -1)
    after_ms = stuck.STUCK_AFTER_S * stuck.MS_PER_S
    out = {}
    flicker(after_ms // 2)
    out["tower_mid"], out["thr_mid"] = app.tower.tower, thr()
    flicker(after_ms // 2 + 500)
    out["tower_late"], out["stuck_late"] = app.tower.tower, app.tune.stuck.stuck_list(t[0])
    out["thr_late"] = thr()
    flicker(app.tune.settings["min_gap_ms"])
    out["drv_late"] = app.tune.handle("drive", 0, "drive_step", -1)
    out["hushed"] = app.tune.stuck.hushed
    out["logs"] = logs
    out["brief"] = app.serial_tune.brief().get("stuck") if getattr(app, "serial_tune", None) else None
    level[1] = False                             # a real stroke on ch2
    app.poll_sense()
    t[0] += 60
    level[1] = True
    app.poll_sense()
    flicker(app.tune.settings["min_gap_ms"])
    out["thr_after_ch2"] = thr()
    out["strokes"] = len([e for e in sent if e.get("type") == "stroke"])
    return out


def repwm(app, fh):
    """Laser PWM speed live (tune.Tuner.set_pwm -> Concentrator.set_laser_hz):
    every laser PWMOut re-created at the new frequency with its duty (the
    lasers share RP2350 slices in pairs: no variable_frequency), and the dark
    spell's edges are not strokes; a real net change in the window still
    goes through once the window is over."""
    import concentrator
    import tune
    from sntp_pico import TickClock
    level = {0: True, 1: True}                   # True = beam clear (not held)
    fh.din_fn[0] = lambda: level[0]
    fh.din_fn[1] = lambda: level[1]
    app.head[0] = app.head[1] = "new"
    app.gate.set_kind(0, "head_new")
    app.gate.set_kind(1, "head_new")
    app.bells[0].laser.duty_cycle = 65535
    app.bells[1].laser.duty_cycle = 30000
    t = [2000000]
    app.ticks = TickClock(lambda: t[0])
    keypad_clock(t)
    app.ring.clock_ms = app.ticks.now
    app.tune.clock = app.ticks.now
    sent = []
    concentrator.send = lambda obj, keep=True: sent.append(obj)
    app.sntp = SessionSntp()
    app.poll_sense()
    out = {"hz0": app.laser_hz, "boot_hz": [fh.pwm[g].frequency for g in range(8, 16)]}
    try:
        app.lasers[0].frequency = 20000          # what variable_frequency would need
        out["writable"] = True
    except AttributeError:
        out["writable"] = False
    out["low"] = app.tune.set_pwm(0, tune.LASER_PWM_HZ_MIN - 1)
    out["high"] = app.tune.set_pwm(0, tune.LASER_PWM_HZ_MAX + 1)
    lasers_list = app.lasers
    old0 = app.lasers[0]
    out["ack"] = app.tune.set_pwm(0, 20000)
    out["hz"] = [fh.pwm[g].frequency for g in range(8, 16)]
    out["duty"] = [fh.pwm[8].duty_cycle, fh.pwm[9].duty_cycle]
    out["same_list"] = app.ring.lasers is lasers_list is app.lasers
    out["new_objs"] = app.lasers[0] is not old0 and app.bells[0].laser is app.lasers[0]
    out["tune_hz"] = app.tune.pwm_hz()
    # the dark spell: ch1 breaks and comes back inside the settle window
    level[0] = False
    t[0] += 1
    app.poll_sense()
    level[0] = True
    t[0] += 1
    app.poll_sense()
    # ch2 changes for real inside the window and stays
    level[1] = False
    t[0] += 1
    app.poll_sense()
    out["blank_mid"] = app._blank_end is not None
    t[0] += concentrator.LASER_REPWM_SETTLE_MS
    app.poll_sense()
    out["blanked"] = app.blanked
    out["blank_end"] = app._blank_end
    out["prev_held"] = list(app._prev_held[:2])
    out["strokes"] = [e["body"]["ch"] for e in sent if e.get("type") == "stroke"]
    out["woke"] = app.tower.tower            # ch2's real stroke woke the tower
    app.tower.tower = "inactive"
    out["too_fast"] = app.tune.set_pwm(0, 1000)
    t[0] += app.tune.settings["min_gap_ms"]
    app.tower.tower = "active"
    out["busy"] = app.tune.set_pwm(0, 1000)
    app.tower.tower = "inactive"
    out["back"] = app.tune.set_pwm(0, 1000)
    out["hz_back"] = fh.pwm[8].frequency
    return out


def midi_first(app, fh):
    """A laser-head stroke: its USB MIDI NoteOn is sent before the stroke goes
    to the network (a live send can sit 10 s in lwIP's ERR_MEM loop)."""
    import concentrator
    from sntp_pico import TickClock
    level = {0: True}                            # True = beam clear (not held)
    fh.din_fn[0] = lambda: level[0]
    app.head[0] = "new"
    t = [1000000]
    app.ticks = TickClock(lambda: t[0])
    keypad_clock(t)
    app.ring.clock_ms = app.ticks.now
    order = []
    concentrator.send = lambda obj, keep=True: order.append(["net", obj.get("type")])
    app.ring._send_fn = lambda ch, note, on: order.append(["midi", on])
    app.ring.stamp = StampLog(order, app.ticks.now)
    app.ring.heads = {0: "head_new"}
    app.ring.rest_held[0] = app.ring.prev_held[0] = False
    app.ring.running = True
    app.sntp = SessionSntp()
    app.poll_sense()                             # all clear: last_false set
    for _ in range(2):
        t[0] += 2000
        level[0] = False
        app.poll_sense()
        level[0] = True
        app.poll_sense()
    return {"order": order}


class RawSntp(FakeSntp):
    """Records the raw_tick each stamp() was given."""
    def __init__(self):
        FakeSntp.__init__(self)
        self.raws = []

    def stamp(self, raw_tick=None):
        self.raws.append(raw_tick)
        return FakeSntp.stamp(self, raw_tick)


def stamps(app, fh):
    """keypad edges: a stroke carries its edge's own stamp (not the drain
    time), across the 2**29 ticks_ms wrap; key -> channel; overflow shows in
    the log, /status and the heartbeat."""
    import concentrator
    import keypad
    from sntp_pico import TickClock, TICKS_PERIOD
    keys = keypad.made[-1]
    assert keys is app.sense.keys
    keys.scanning = False                       # edges by inject() only
    app.head[0] = app.head[2] = "new"
    t = [TICKS_PERIOD - 1000]                   # 1 s before ticks_ms wraps
    app.ticks = TickClock(lambda: t[0] & TICKS_MASK)
    app.events.ticks = app.ticks
    keypad_clock(t)
    sent = []
    concentrator.send = lambda obj, keep=True: sent.append(obj)
    app.sntp = None                             # tick_ms from app.ticks.extend(raw)
    app.poll_sense()                            # all clear: last_false set
    res = {}
    late0 = app.sense.late_drains               # the jump onto this test's clock
    # edge at T-900, drained 400 ms later (a busy loop)
    keys.inject(0, True, (TICKS_PERIOD - 900) & TICKS_MASK)
    keys.inject(0, False, (TICKS_PERIOD - 860) & TICKS_MASK)
    t[0] = TICKS_PERIOD - 500
    app.poll_sense()
    res["late_400"] = app.sense.late_drains - late0      # 400 ms: under inputs.late_drain_ms
    # next stroke after the wrap: raw stamp 100, drained at raw 700
    keys.inject(2, True, (TICKS_PERIOD - 50) & TICKS_MASK)   # key 2 = ch3, before the wrap
    keys.inject(0, True, 100)                                # ch1 again, after it
    t[0] = TICKS_PERIOD + 700
    app.poll_sense()
    res["late_1200"] = app.sense.late_drains - late0     # 1200 ms across the wrap: late
    res["strokes"] = [[e["body"]["ch"], e["tick_ms"]] for e in sent if e["type"] == "stroke"]
    res["stroke_ms"] = [app.stroke_ms[0], app.stroke_ms[2]]
    # with a clock: SntpClock.stamp gets the keypad stamp as raw_tick
    app.sntp = RawSntp()
    keys.inject(0, False, 300)
    keys.inject(0, True, 1300)
    t[0] = TICKS_PERIOD + 2000
    app.poll_sense()
    res["raws"] = app.sntp.raws
    # overflow: a full queue while the loop is held
    lines = []
    app.sense.log = lines.append
    for i in range(keys.max_events + 3):
        keys.inject(3, i % 2 == 0, 2000 + i)
    app.sntp = None
    app.poll_sense()
    res["overflow_lines"] = lines
    res["overflowed_after"] = keys.events.overflowed
    res["more_sense"] = app.status_more()["sense"]
    res["hb_edges_lost"] = app.heartbeat_doc()["body"]["edges_lost"]
    res["hb_late_drains"] = app.heartbeat_doc()["body"]["late_drains"]
    res["late_total"] = app.sense.late_drains
    doc = app.status_payload()
    res["panel_edges"] = [[i["value"], i["level"]] for x in doc["sections"]
                          if x["id"] == "concentrator" for i in x["items"] if i["key"] == "edges"]
    return {"stamps": res}


def watch_empty(app, fh, plug_head):
    """_watch_empty with a head now in empty ch1: no pulse / select while
    the tower rings or a survey runs; triggers 'empty-head' when inactive."""
    import asyncio
    import concentrator
    lasers = set(concentrator.load_pinmap(concentrator.cfg)["laser_gp"])
    selects = []
    real_select = app.mux.select

    def counting_select(b):
        selects.append(b)
        return real_select(b)
    app.mux.select = counting_select
    plug_head()
    res = {}

    def check_once(name):
        del selects[:]
        del fh.duty_log[:]
        now = app._empty_check + concentrator.EMPTY_CHECK_S
        asyncio.run(app._watch_empty(now))
        res[name] = {"selects": len(selects),
                     "pulses": len([1 for gp, d in fh.duty_log if gp in lasers and d]),
                     "doubt": app.survey_state.status()["doubt"],
                     "ch": getattr(app.survey_state, "_pending_ch", None)}
    for st in ("active", "ringing_down", "inactive"):
        app.tower.tower = st
        check_once(st)
    asyncio.run(app.survey_state.step(True))       # survey now running
    res["survey_phase"] = app.survey_state.phase
    check_once("surveying")
    return {"watch": res}


def laser_test(app, fh, state):
    """ch1 = a laser-only head (laser side built, no LM393 / PT): survey
    kind head_laser, laser lit, drive adjustable, threshold refused; Blue/
    White sits high (board pull-up) so no stroke, no MIDI, tower quiet.
    Then its PT side is fitted (Blue/White now driven): the first edge is a
    plug change, and the re-survey finds a new head."""
    import concentrator
    import tune
    res = {"boot_heads": list(app.head), "laser8": fh.pwm[8].duty_cycle,
           "ring_laser_only": app.ring.status().get("laser_only"),
           "hb_chan0": app.heartbeat_doc(count=False)["body"]["chan"][0]}
    sent = []
    concentrator.send = lambda obj, keep=True: sent.append(obj)
    notes = []
    real_send = app.ring._send
    app.ring._send = lambda ch, on, t_ms=None: (notes.append((ch, on)), real_send(ch, on, t_ms))
    for _ in range(5):
        app.poll_sense()
        app.tower.poll()
        app._tower_step()
    res["tower_quiet"] = app.tower.tower
    res["doubt_quiet"] = app.survey_state.status()["doubt"]
    res["drive"] = app.tune.handle("drive", 0, "drive_step", -1)
    res["laser8_after"] = fh.pwm[8].duty_cycle
    app.tune.last_adj.clear()
    res["thr"] = app.tune.handle("tune", 0, "thr_step", -1)
    res["get"] = app.tune.handle("tune_get", 0, None, None)
    # the PT side is fitted: the LM393 now drives Blue/White (low = light on the PT)
    state["laser_only"] = False
    state["trip"] = True
    app.poll_sense()
    app.tower.poll()
    app._tower_step()
    res["doubt_edge"] = app.survey_state.status()["doubt"]
    res["tower_edge"] = app.tower.tower
    state["trip"] = False
    run_survey(app, "plug", channel=0)
    res["heads_fitted"] = list(app.head)
    res["laser8_fitted"] = fh.pwm[8].duty_cycle
    res["strokes"] = len([e for e in sent if e.get("type") == "stroke"])
    res["notes"] = notes
    res["ring_strokes0"] = app.ring.strokes[0]
    res["why_text"] = tune.WHY_LASER_TEST
    return {"laser": res}


def link(app):
    """Heartbeat frame, LED holdover/nosync, Wi-Fi loss -> rejoin -> back,
    and the silent-link radio reset (fake farm_ws functions)."""
    import concentrator
    import farm_ws
    sent = []
    concentrator.send = lambda obj, keep=True: sent.append((obj, keep))
    app.sntp = FakeSntp()
    app.tower.tower = "inactive"
    res = {}
    for st in ("synced", "stale", "unsynced"):
        app.sntp.sync_state = st
        app._paint(True)
        res["led6_" + st] = [list(app.frame[5]["rgb"]), app.frame[5]["state"]]
    app._paint(False)                              # dark half of the blink
    hb = app.heartbeat_doc()
    res["hb"] = {"schema": hb["schema"], "type": hb["type"], "seq": hb["seq"],
                 "keys": sorted(k for k in hb if k != "body"),
                 "led6": hb["body"]["panel"][5], "sync": hb["body"]["sync"],
                 "has": sorted(k for k in ("panel", "panel_state", "link", "net",
                                           "time", "tower", "last_seq")
                               if k in hb["body"])}
    # ring_send "udp": the slim heartbeat of this real doc; the doc itself unchanged
    import json
    import link_health
    whole = json.dumps(hb)
    text, dropped = link_health.udp_heartbeat(hb)
    slim = json.loads(text)
    res["hb_udp"] = {"same_doc": json.dumps(hb) == whole, "dropped": dropped,
                     "fits": len(text.encode("utf-8")) <= link_health.UDP_MAX_B,
                     "smaller": len(text) < len(whole),
                     "panel": slim["body"]["panel"] == hb["body"]["panel"]
                     and slim["body"]["panel_state"] == hb["body"]["panel_state"]
                     and slim["body"]["chan"] == hb["body"]["chan"],
                     "ids": all(slim[k] == hb[k] for k in ("schema", "type", "src", "id",
                                                            "boot_id", "seq"))}
    # serial status: the real doc as one JSON line; hb_seq not moved on
    import serial_status

    class _Port:
        connected, out = True, bytearray()

        def write(self, buf):
            self.out += bytes(buf)
            return len(buf)
    seq_before = app.hb_seq
    port = _Port()
    ss = serial_status.SerialStatus(port, lambda: app.heartbeat_doc(count=False), now=0.0)
    ss.step(0.0)
    line = json.loads(bytes(port.out))
    res["hb_serial"] = {"seq_kept": app.hb_seq == seq_before and line["seq"] == seq_before,
                        "whole": ss.lines == 1 and ss.errors == 0 and port.out.endswith(b"\n"),
                        "fits": len(port.out) <= serial_status.SERIAL_LINE_MAX_B,
                        "panel": line["body"]["panel"] == slim["body"]["panel"],
                        "extra": "edges_lost" in line["body"] and "late_drains" in line["body"],  # mem_free: Pico only
                        "host_none": app.serial_status is None}
    # LED echo: _paint hands the frame key over; the line is the panel's ON phase
    port = _Port()
    port.out = bytearray()
    app.serial_status = serial_status.SerialStatus(
        port, lambda: app.heartbeat_doc(count=False), now=0.0,
        leds=serial_status.LedEcho(app._led_render))
    app._paint(False)
    ss = app.serial_status
    key_seen = ss.leds._seen == app._frame_args
    ss.step(0.0)
    led = [json.loads(l) for l in bytes(port.out).split(b"\n") if l.startswith(b'{"t"')]
    res["hb_serial"]["led"] = (key_seen and len(led) == 1 and led[0]["t"] == "led"
                               and led[0]["p"] == app._mimic()["panel"]
                               and led[0]["s"] == app._mimic()["panel_state"]
                               and len(led[0]["p"]) == 6)
    # sandheads over the USB data port: SerialTune lines -> Aligner (SERIAL_CID)
    # -> frames back on the same port; the heartbeat carries the PT level key
    import tune
    import align_scope

    class _DataPort(_Port):
        timeout = write_timeout = None

        def __init__(self):
            self.out, self.inq = bytearray(), bytearray()

        @property
        def in_waiting(self):
            return len(self.inq)

        def read(self, n):
            got = bytes(self.inq[:n])
            del self.inq[:n]
            return got
    dp = _DataPort()
    app.serial_tune = tune.SerialTune(dp, app.tune)
    app._setup_align()
    dp.inq += b'{"cmd":"align","info":true}\n'
    app.serial_tune.poll(0.0)
    app.align.tick()
    got = [json.loads(l) for l in bytes(dp.out).split(b"\n") if l.strip()]
    res["heads_serial"] = {
        "wired": app.serial_tune.align_rx is not None
        and app.serial_tune.other_busy == app.serial_status.busy,
        "info": [o.get("type") for o in got] == [align_scope.T_INFO]
        and got[0]["body"]["frame_ms"] == align_scope.SERIAL_FRAME_MS,
        "pt_key": "pt" in app.heartbeat_doc(count=False)["body"]}
    # the reader's counters ride the heartbeat (the align line above: align 1)
    hb_tune = app.heartbeat_doc(count=False)["body"]["tune"]
    res["heads_serial"]["tune_key"] = (tuple(hb_tune) == tune.BRIEF_KEYS
                                       and hb_tune["align"] == 1 and hb_tune["errors"] == 0)
    # ring_send "off": the heartbeat's net is the brief (HB_UDP_NET), not a
    # copy of every link counter (heap) -- the serial line keeps only those
    import link_health
    farm_ws.net_off = lambda: True
    farm_ws.link_brief = lambda keys: {k: 0 for k in keys}
    res["heads_serial"]["off_net"] = (sorted(app.heartbeat_doc(count=False)["body"]["net"])
                                      == sorted(link_health.HB_UDP_NET))
    del farm_ws.net_off, farm_ws.link_brief
    app.serial_tune = None
    app.serial_status = None
    # Wi-Fi lost -> link event, LED1 no_wifi; rejoin after WIFI_REJOIN_S
    wifi = {"ok": True}
    joins, started, drops, resets = [], [], [], []
    farm_ws.wifi_ok = lambda: wifi["ok"]
    farm_ws.wifi_ip = lambda: "10.42.0.81"
    farm_ws.drop_all = drops.append
    farm_ws.connect_wifi = lambda cfg, timeout=None: joins.append(timeout)
    farm_ws.server_running = lambda: bool(started)
    farm_ws.reset_radio = lambda: resets.append(1)
    concentrator.start_server = lambda cfg, fn: started.append(1)
    app.wifi_up, app.link = True, "ws_client"
    state = {"lost_at": None, "tried_at": 0.0}
    wifi["ok"] = False
    app.link_step(100.0, state)
    res["lost"] = [app.link, app.wifi_lost, list(drops), list(joins)]
    app.link_step(100.0 + concentrator.WIFI_REJOIN_S - 1, state)
    res["early_joins"] = len(joins)
    app.link_step(100.0 + concentrator.WIFI_REJOIN_S, state)
    res["joins"] = list(joins)
    wifi["ok"] = True
    app.link_step(140.0, state)
    res["back"] = [app.link, app.wifi_up, len(started)]
    # Wi-Fi "up" but nothing heard: one radio reset per silent spell
    farm_ws.stats["hb_seen"] = True
    farm_ws.last_rx_age_s = lambda now=None: concentrator.LINK_DEAD_S + 1
    app.link_step(200.0, state)
    app.link_step(202.0, state)
    res["radio_resets"] = len(resets)
    whats = [o["body"]["what"] for o, k in sent if o.get("type") == "link"]
    res["link_whats"] = whats
    res["link_kept"] = all(k for o, k in sent if o.get("type") == "link")
    # Gateway silent while no client is connecting: radio reset after
    # GATEWAY_FAIL_N misses, but never if it has not answered since boot.
    farm_ws.stats["hb_seen"] = False
    gw = {"ok": None}
    farm_ws.gateway_ping = lambda timeout=1.0: gw["ok"]
    app._dead_handled = False
    app.link_health = concentrator.LinkHealth()   # a fresh spell (the Pico would have rebooted)
    app._gw_since = None
    del resets[:]
    t = 1000.0
    def gstep():
        nonlocal t
        t += concentrator.GATEWAY_CHECK_S
        app.link_step(t, state)
    gw["ok"] = False
    for _ in range(concentrator.GATEWAY_FAIL_N + 1):
        gstep()
    res["gw_unseen_resets"] = len(resets)       # never answered: no rule
    gw["ok"] = True
    gstep()
    gw["ok"] = False
    for _ in range(concentrator.GATEWAY_FAIL_N):
        gstep()
    res["gw_resets"] = len(resets)
    gw["ok"] = True
    gstep()
    res["gw_fail_cleared"] = app._gw_fail
    # heartbeat_task logs when the loop ran late (it once crashed main(): len(int))
    import asyncio
    import types
    clock = {"now": 100.0}
    stub = types.SimpleNamespace(monotonic=lambda: clock["now"])
    calls = []

    class _Stop(Exception):
        pass

    async def fake_sleep(s):
        calls.append(s)
        if len(calls) > 1:
            raise _Stop()
        clock["now"] += s + 3.0                    # the loop was held 3 s

    notes, hb_sends = [], []
    saved = (concentrator.time, concentrator.asyncio.sleep, concentrator.emit,
             farm_ws.ws_clients, concentrator.send)
    concentrator.time, concentrator.asyncio.sleep = stub, fake_sleep
    concentrator.emit = notes.append
    concentrator.send = lambda obj, **kw: hb_sends.append((obj.get("type"), sorted(kw),
                                                           kw.get("keep"), kw.get("udp_fit")))
    farm_ws.ws_clients = lambda: 1
    try:
        asyncio.run(app.heartbeat_task())
    except _Stop:
        pass
    finally:
        (concentrator.time, concentrator.asyncio.sleep, concentrator.emit,
         farm_ws.ws_clients, concentrator.send) = saved
    res["loop_late"] = notes
    res["hb_sends"] = [[t, kw, keep, fit is link_health.udp_heartbeat]
                       for t, kw, keep, fit in hb_sends]
    return {"link": res}



def udp_dead(app):
    """ring_send "udp", Wi-Fi says up: acks stop -> a dead-link rejoin only
    when quiet (never while ringing), then a fresh UDP socket; link LED
    green while acked (fake farm_ws functions)."""
    import concentrator
    import farm_ws
    res = {}
    calls, events, lines = [], [], []
    st = {"ok": True, "after_join": True, "dead": False, "quiet": False, "tries": 0,
          "acked": False}

    def tried(now):
        st["tries"] += 1
        return st["tries"]

    def connect(cfg, timeout=None):
        calls.append(("connect", timeout))
        st["ok"] = st["after_join"]

    farm_ws.wifi_ok = lambda: st["ok"]
    farm_ws.wifi_ip = lambda: "192.168.0.81"
    farm_ws.net_udp = lambda: True
    farm_ws.net_rejoins = lambda: st["quiet"]
    farm_ws.ack_dead_due = lambda now: st["dead"]
    farm_ws.ack_silent_s = lambda now: 61.5
    farm_ws.ack_tried = tried
    farm_ws.ack_next_s = lambda: 300.0
    farm_ws.ack_restart = lambda: calls.append(("restart",))
    farm_ws.reset_radio = lambda: calls.append(("reset_radio",))
    farm_ws.connect_wifi = connect
    farm_ws.configure_udp = lambda cfg, pool=None: calls.append(("configure_udp",))
    farm_ws.sandbells_connected = lambda: st["acked"]
    res["collect_real"] = concentrator._collect_brief()
    concentrator._collect_brief = lambda: calls.append(("collect",)) or "0 kB VM free, VM heap 0 kB"
    farm_ws.link_brief = lambda keys: {"brief": list(keys)}
    res["hb_net_udp"] = app.heartbeat_doc()["body"]["net"]
    farm_ws.net_udp = lambda: False
    res["hb_net_tcp"] = sorted(app.heartbeat_doc()["body"]["net"])
    farm_ws.net_udp = lambda: True
    concentrator.send = lambda obj, keep=True, **kw: events.append(
        (obj["body"]["what"], obj["body"].get("after")) if obj.get("type") == "link" else None)
    concentrator.emit = lines.append
    app.wifi_up, app.link = True, "wifi_only"
    state = {"lost_at": None, "tried_at": 0.0}
    rejoins0 = app.rejoins

    app.link_step(100.0, state)                       # acks coming: nothing
    res["alive"] = [list(calls), list(events)]
    st["dead"] = True                                 # no ack for ack_dead_s, but ringing
    for t in (102.0, 104.0, 106.0):
        app.link_step(t, state)
    res["ringing"] = [list(calls), list(events), [l for l in lines if "link dead" in l]]
    st["quiet"] = True                                # quiet: one rejoin
    app.link_step(108.0, state)
    res["rejoin"] = [list(calls), list(events), app.rejoins - rejoins0, app.link, app.wifi_up,
                     [l for l in lines if "link dead" in l][-1],
                     [l for l in lines if "rejoin: heap collected first" in l]]
    del calls[:], events[:]
    st["dead"], st["after_join"] = True, False        # next one fails to join
    app.link_step(500.0, state)
    res["failed"] = [list(calls), list(events), app.link, app.wifi_up, state["lost_at"]]
    st["dead"] = False
    # LED1: green while acked, blue when not (panel_task copies sandbells_connected)
    from hw import paint_once
    st["ok"], app.wifi_up, app.link = True, True, "wifi_only"
    st["acked"] = True
    paint_once(app)
    res["led_acked"] = [app.link, list(app.frame[0]["rgb"])]
    st["acked"] = False
    paint_once(app)
    res["led_not"] = [app.link, list(app.frame[0]["rgb"])]
    return {"udp_dead": res}


def plug_trigger(fh, pressed, to_ground=False):
    """ch1 = trigger plug: Orange <-> Green/White strapped (GP28 loaded,
    GP26 follows it when ch1 is selected); Green -> Blue/White only while
    pressed["on"].  Open: Blue/White idles high (board pull-up)."""
    import mux_select

    def sel0():
        t = list(mux_select._TOWERS.values())[0]
        return t.current == 0

    def gp28():
        d = fh.pwm[21].duty_cycle if 21 in fh.pwm else 0
        return int(d * (0.835 if sel0() else 1.0))

    def gp26():
        return int(gp28() * 0.99) if sel0() else 700

    def bw():
        if pressed["on"]:
            if to_ground:
                return False                                  # 0 V
            return 8 in fh.pwm and fh.pwm[8].duty_cycle > 32767   # = Green
        return True
    fh.adc_fn[28] = gp28
    fh.adc_fn[26] = gp26
    fh.din_fn[0] = bw


def StampLog(log, clock_ms):
    """A midi_stamp.MidiStamp whose port appends ["sysex", [seq, ch, t]] to
    log (the same list the notes go to: the order is checked).  No clocks."""
    import midi_stamp

    class Port:
        def write(self, buf):
            log.append(["sysex", list(midi_stamp.decode(bytes(buf)))])
    return midi_stamp.MidiStamp(Port(), clock_ms, 0)


def trigger(app, fh, pressed):
    """Trigger plug on ch1: classified 'trigger', a press is one labelled
    stroke on the normal path, bounce is ignored, presses never resurvey."""
    import concentrator
    from sntp_pico import TickClock
    res = {"heads": list(app.head), "laser8": fh.pwm[8].duty_cycle}
    t = [5000000]
    app.ticks = TickClock(lambda: t[0])
    keypad_clock(t)
    sent = []
    concentrator.send = lambda obj, keep=True: sent.append(obj)
    notes = []
    app.ring._send_fn = lambda ch, note, on: notes.append((ch, note, on))
    app.ring.stamp = StampLog(notes, app.ticks.now)
    app.sntp = SessionSntp()
    app.tower.tower = "inactive"

    def sample(on, dt_ms):
        t[0] += dt_ms
        pressed["on"] = on
        app.poll_sense()
    sample(False, 20)
    sample(False, 60)                     # open >= TRIGGER_REARM_MS: armed
    paint_once(app)
    res["rest_led"] = [list(app.frame[1]["rgb"]), app.frame[1]["state"]]
    sample(True, 20)                      # press 1
    paint_once(app)
    res["down_led"] = app.frame[1]["state"]
    sample(False, 5)                      # press bounce
    sample(True, 5)
    sample(True, 300)                     # held
    sample(False, 20)                     # release ...
    sample(True, 10)                      # ... release bounce (not re-armed)
    sample(False, 10)
    sample(False, 60)                     # clean release: armed
    sample(True, 20)                      # press 2
    sample(False, 60)
    sample(False, 60)
    for _ in range(5):                    # quick presses, 4 Hz
        sample(True, 125)
        sample(False, 125)
    res["doubt"] = app.survey_state.status()["doubt"]
    res["strokes"] = [e["body"] for e in sent if e.get("type") == "stroke"]
    res["types"] = sorted(set(e.get("type") for e in sent))
    res["notes"] = [n for n in notes if n[0] != "sysex"]
    res["note_stamps"] = list(notes)
    # held for ages with the tower quiet: one resurvey request
    app.tower.tower = "inactive"
    sample(True, 20)
    for _ in range(3):
        app.tower.tower = "inactive"
        sample(True, concentrator.TRIGGER_STUCK_MS // 2)
    res["stuck_doubt"] = app.survey_state.status()["doubt"]
    res["stuck_ch"] = getattr(app.survey_state, "_pending_ch", None)
    pressed["on"] = False
    return {"trigger": res}


def plug_orange_short(fh, ch):
    """Orange on channel ch shorted to 0 V: GP28 reads ~0 when it is selected."""
    import mux_select

    def gp28():
        t = list(mux_select._TOWERS.values())[0]
        if t.current == ch:
            return 0
        return fh.pwm[21].duty_cycle if 21 in fh.pwm else 0
    fh.adc_fn[28] = gp28


def why(app, fh, sent, lines):
    """Survey why: console lines, channel events on change only, /status
    parts.survey (with what latched a fault), heartbeat chan brief."""
    res = {"boot_events": [e["body"] for e in sent if e.get("type") == "channel"],
           "boot_lines": [l for l in lines if l.startswith("ch ")]}
    st = app.status_payload()["parts"]["survey"]
    res["status_ch2"] = st["channels"][1]
    res["fault_seq"] = [e["seq"] for e in sent if e.get("type") == "channel"
                        and e["body"]["ch"] == 2][0]
    res["hb_chan"] = app.heartbeat_doc()["body"]["chan"][:3]
    doc = app.status_payload()
    res["panels"] = [x["id"] for x in doc["sections"]]
    res["panel_ch2"] = [i for x in doc["sections"] if x["id"] == "heads"
                        for i in x["items"] if i["key"] == "ch2_why"]
    del sent[:], lines[:]
    fh.adc_fn.pop(28, None)                  # short removed
    run_survey(app, "plug", channel=1)
    res["fix_events"] = [e["body"] for e in sent if e.get("type") == "channel"]
    res["fix_lines"] = [l for l in lines if l.startswith("ch 2 ")]
    res["fix_latched"] = app.status_payload()["parts"]["survey"]["channels"][1]["latched"]
    return {"why": res}


def child(scenario, src, extra):
    fh = child_setup(src, extra)
    out = {"ok": False}
    state = {"trip": False, "laser_only": scenario == "laser"}

    def plug_head():
        # ch1 = a new head: laser current on GP26 when selected and lit;
        # Blue/White follows the threshold (LM393) and is high at rest.
        import mux_select

        def cur():
            t = list(mux_select._TOWERS.values())[0]
            lit = 8 in fh.pwm and fh.pwm[8].duty_cycle == 65535
            return 700 + (1490 if (lit and t.current == 0) else 0)

        def bw():
            if state["laser_only"]:
                return True          # nothing on the head drives it: the board pull-up holds it high
            if state["trip"]:
                return False
            # trip above 75 % FS so the mid-rail default (32768) stays at rest
            return not (21 in fh.pwm and fh.pwm[21].duty_cycle > 49152)
        fh.adc_fn[26] = cur
        fh.din_fn[0] = bw

    try:
        pressed = {"on": scenario in ("trigger_held", "trigger_held_gnd")}
        if scenario in ("head", "laser"):
            plug_head()
        if scenario in ("trigger", "trigger_held", "trigger_held_gnd"):
            plug_trigger(fh, pressed, to_ground=scenario == "trigger_held_gnd")
        import concentrator
        sent, lines = [], []
        if scenario in ("why", "pwm_boot"):
            if scenario == "why":
                plug_orange_short(fh, 1)
            concentrator.send = lambda obj, keep=True: sent.append(obj)
            real_emit = concentrator.emit

            def emit(msg):
                lines.append(msg)
                real_emit(msg)
            concentrator.emit = emit
        app = concentrator.Concentrator(concentrator.cfg)
        run_survey(app, "boot")              # boot survey (was _probe_heads in __init__)
        if scenario == "strokes":
            out.update(strokes(app, fh))
        if scenario == "stamps":
            out.update(stamps(app, fh))
        if scenario == "marks_wired":
            out.update(marks_wired(app, fh))
        if scenario == "midi_first":
            out.update(midi_first(app, fh))
        if scenario == "stuck":
            out.update(stuck_head(app, fh))
        if scenario == "repwm":
            out.update(repwm(app, fh))
        if scenario == "pwm_boot":
            out["hz0"] = app.laser_hz
            out["boot_hz"] = [fh.pwm[g].frequency for g in range(8, 16)]
            out["thr_hz"] = getattr(app.thr_pwm, "frequency", None)
            out["lines"] = [l for l in lines if l.startswith("laser PWM ")]
        if scenario == "watch":
            out.update(watch_empty(app, fh, plug_head))
        if scenario == "laser":
            out.update(laser_test(app, fh, state))
        if scenario == "udp_dead":
            out.update(udp_dead(app))
        if scenario == "link":
            out.update(link(app))
        if scenario == "trigger":
            out.update(trigger(app, fh, pressed))
        if scenario == "why":
            out.update(why(app, fh, sent, lines))
        if scenario == "trigger_held_gnd":
            import concentrator as C
            out["gnd_heads"] = list(app.head)
            sent = []
            C.send = lambda obj, keep=True: sent.append(obj)
            pressed["on"] = False                    # release: no stroke, no survey
            app.poll_sense()
            out["gnd_release_doubt"] = app.survey_state.status()["doubt"]
            out["gnd_release_strokes"] = len(sent)
        if scenario == "trigger_held":
            out["held_heads"] = list(app.head)
            pressed["on"] = False                    # released after the survey
            app.poll_sense()
            out["held_release_doubt"] = app.survey_state.status()["doubt"]
            run_survey(app, "plug", channel=0)
            out["held_after"] = list(app.head)
        if scenario == "late":
            # empty at boot; a head is plugged into ch1 later
            out["laser8_boot"] = fh.pwm[8].duty_cycle
            plug_head()
            run_survey(app, "empty-head", channel=0)
            out["heads_late"] = list(app.head)
            out["laser8_late"] = fh.pwm[8].duty_cycle
            out["thr_target_late"] = dict(app.refresher.target)
        app.sntp = FakeSntp()                # after: only the tower steps below count
        out["heads"] = list(app.head)
        out["selftest_ok"] = app.selftest["ok"]
        out["thr_pwm_hz"] = getattr(app.thr_pwm, "frequency", None)
        out["slice21"] = list(app.mux.pwm_slices[21][:3])
        out["warn27"] = any("27" in w for w in app.mux.warnings)
        app.poll_sense()
        out["sense_claims"] = dict((str(g), [k for gp, k in fh.history if gp == g])
                                   for g in range(app.n))
        # tower goes active, rings down, goes inactive -> survey (x2)
        for _ in range(2):
            for st in ("active", "ringing_down", "inactive"):
                app.tower.tower = st
                app._tower_step()
        out["sntp_calls"] = app.sntp.calls
        run_survey(app, "inactive")
        out["heads_after"] = list(app.head)
        out["ring"] = app.ring.status()
        if scenario == "head":
            out["laser8"] = fh.pwm[8].duty_cycle
            out["laser9"] = fh.pwm[9].duty_cycle
            out["thr_target"] = dict(app.refresher.target)
            out["thr_default"] = app.thr_settings["default_duty"]
            out["thr_rb"] = dict(app.refresher.readback)
            out["hb_thr"] = app.heartbeat_doc(count=False)["body"]["thr"]
            app.poll_sense()
            paint_once(app)
            out["rest_state"] = app.frame[1]["state"]
            state["trip"] = True
            app.poll_sense()
            paint_once(app)
            out["trip_state"] = app.frame[1]["state"]
            state["trip"] = False
            app.poll_sense()
            out["strokes"] = app.ring.strokes[0]
        doc = app.status_payload()
        out["panel_len"] = len(doc.get("panel", []))
        out["parts"] = sorted(doc.get("parts", {}))
        if scenario == "rebuild":
            app.close()
            app2 = concentrator.Concentrator(concentrator.cfg)
            run_survey(app2, "boot")
            out["heads"] = list(app2.head)
        out["ok"] = True
    except Exception as e:
        import traceback
        out["exc"] = "%s: %s %s" % (type(e).__name__, e, traceback.format_exc()[-800:])
    child_finish(out, fh)


def main():
    me = os.path.abspath(__file__)
    for sv in ("with_common27", "no_common"):
        r = spawn(me, "empty", sv)
        t = "empty/%s" % sv
        check(t + " Concentrator + survey x2 runs", r["ok"], r.get("exc"))
        check(t + " no 'GPxx in use'", not r["errors"], r["errors"])
        once = dict((g, n) for g, n in r["claims"].items() if int(g) in ONCE)
        check(t + " every pin claimed exactly once",
              once == dict((str(g), 1) for g in ONCE), r["claims"])
        seq = r.get("sense_claims") or {}
        check(t + " sense pins: DigitalInOut (self-test, surveys) and keypad in turn, keypad last",
              sorted(seq) == [str(g) for g in SENSE]
              and all(k[0] == "DigitalInOut" and k[-1] == "keypad.Keys"
                      and all(a != b for a, b in zip(k, k[1:])) for k in seq.values()),
              seq)
        # GP27 is the PT level (pt_level.py, Orange/White of ch1): one
        # AnalogIn, never the legacy threshold_mux.common
        check(t + " GP27 claimed once, as the PT-level AnalogIn only",
              r.get("gp27_kinds") == ["AnalogIn"], r.get("gp27_kinds"))
        check(t + " heads all 'empty' (ch5-8 no_board)", r.get("heads") == ["empty"] * 8
              and r.get("heads_after") == ["empty"] * 8, r.get("heads"))
        check(t + " threshold PWM 20 kHz on slice 2B", r.get("thr_pwm_hz") == 20000
              and r.get("slice21") == [2, "B", 20000], (r.get("thr_pwm_hz"), r.get("slice21")))
        check(t + " loopback self-test ok", r.get("selftest_ok"))
        check(t + " set_ringing follows tower", r.get("sntp_calls") == [True, False, True, False],
              r.get("sntp_calls"))
        check(t + " payload: 6 panel LEDs + parts", r.get("panel_len") == 6 and
              r.get("parts") == ["gate", "link", "mux", "refresh", "ring", "survey", "sync", "watchdog"], (r.get("panel_len"), r.get("parts")))
        if sv == "with_common27":
            check(t + " common 27 warned", r.get("warn27"))
    r = spawn(me, "head")
    check("head: ch1 classified new, others empty",
          r.get("heads") == ["new"] + ["empty"] * 7, r.get("heads") or r.get("exc"))
    check("head: ring lit ch1 laser only", r.get("laser8") == 65535 and r.get("laser9") == 0,
          (r.get("laser8"), r.get("laser9")))
    check("head: panel rest -> response -> stroke counted",
          r.get("rest_state") == "head_new" and r.get("trip_state") == "response"
          and r.get("strokes") == 1, (r.get("rest_state"), r.get("trip_state"), r.get("strokes")))
    check("head: no 'GPxx in use'", r["ok"] and not r["errors"], r.get("exc") or r["errors"])
    check("head: new head got the default threshold target, others none",
          r.get("thr_default") == 32768 and r.get("thr_target") == {"0": 32768},
          (r.get("thr_default"), r.get("thr_target"), r.get("exc")))
    check("head: GP28 readback recorded and on the serial heartbeat",
          isinstance((r.get("thr_rb") or {}).get("0"), int)
          and (r.get("hb_thr") or {}).get("target") == [32768] + [None] * 7
          and (r.get("hb_thr") or {}).get("readback", [None])[0] == (r.get("thr_rb") or {}).get("0"),
          (r.get("thr_rb"), r.get("hb_thr"), r.get("exc")))
    r = spawn(me, "laser")
    L = r.get("laser") or {}
    check("laser test head: laser current, Blue/White held high, nothing on Orange -> 'laser', not a fault or old head",
          r["ok"] and L.get("boot_heads") == ["laser"] + ["empty"] * 7, r.get("exc") or L.get("boot_heads"))
    check("laser test head: its laser is lit at full (the default duty), ring lists it as laser only",
          L.get("laser8") == 65535 and L.get("ring_laser_only") == [1], (L.get("laser8"), L.get("ring_laser_only")))
    check("laser test head: heartbeat carries its kind and the survey's mA",
          (L.get("hb_chan0") or [None])[0] == "head_laser" and "mA" in str((L.get("hb_chan0") or [None, ""])[1]),
          L.get("hb_chan0"))
    check("laser test head: tower stays quiet, no re-survey while nothing changes",
          L.get("tower_quiet") == "inactive" and L.get("doubt_quiet") is False,
          (L.get("tower_quiet"), L.get("doubt_quiet")))
    check("laser test head: drive - goes through (live, PWM duty lowered)",
          (L.get("drive") or {}).get("ok") is True and 0 < (L.get("laser8_after") or 0) < 65535,
          (L.get("drive"), L.get("laser8_after")))
    check("laser test head: threshold refused, 'no PT side'",
          (L.get("thr") or {}).get("ok") is False and (L.get("thr") or {}).get("why") == L.get("why_text"),
          L.get("thr"))
    check("laser test head: tune_get measures it (an active head)",
          (L.get("get") or {}).get("ok") is True and (L.get("get") or {}).get("busy") is False, L.get("get"))
    check("laser test head: an edge on Blue/White is a plug change (re-survey), not a stroke; tower quiet",
          L.get("doubt_edge") is True and L.get("tower_edge") == "inactive",
          (L.get("doubt_edge"), L.get("tower_edge")))
    check("laser test head: PT side fitted -> the re-survey finds a new head, laser lit at the live drive (kept until reboot)",
          L.get("heads_fitted") == ["new"] + ["empty"] * 7
          and L.get("laser8_fitted") == L.get("laser8_after") and L.get("laser8_fitted"),
          (L.get("heads_fitted"), L.get("laser8_fitted")))
    check("laser test head: no stroke and no MIDI note the whole time",
          L.get("strokes") == 0 and L.get("notes") == [] and L.get("ring_strokes0") == 0,
          (L.get("strokes"), L.get("notes"), L.get("ring_strokes0")))
    r = spawn(me, "late")
    check("late head: a later survey finds ch1 and re-lights the ring",
          r["ok"] and r.get("laser8_boot") == 0 and r.get("heads_late") == ["new"] + ["empty"] * 7
          and r.get("laser8_late") == 65535,
          r.get("exc") or (r.get("laser8_boot"), r.get("heads_late"), r.get("laser8_late")))
    check("late head: a later new head also gets the default threshold",
          r.get("thr_target_late") == {"0": 32768},
          r.get("thr_target_late") or r.get("exc"))
    r = spawn(me, "strokes")
    ev = r.get("events") or []
    check("strokes: tower inactive before the waking stroke", r.get("tower0") == "inactive",
          r.get("exc") or r.get("tower0"))
    check("strokes: waking stroke carries the new session, mode ringing",
          ev[:1] == [[1, 1, "ringing"]], ev)
    check("strokes: %d ms double ignored, stroke after the gap accepted" % DOUBLE_MS,
          [e[0] for e in ev] == [1, 1, 2], ev)
    check("strokes: other channel independent of ch1's gap", ev[-1:] == [[2, 1, "ringing"]], ev)
    check("strokes: one session for the whole ring (one wake)",
          r.get("wakes") == 1 and all(e[1] == 1 for e in ev), (r.get("wakes"), ev))
    r = spawn(me, "marks_wired")
    check("midi marks: the Concentrator's Ring has a MidiMarks and records each note "
          "(ON, OFF; a double makes none)",
          r["ok"] and r.get("kind") == "MidiMarks" and r.get("marks") == [[0, 1], [0, 0], [0, 1], [0, 0]],
          r.get("exc") or (r.get("kind"), r.get("marks")))
    r = spawn(me, "stuck")
    check("stuck head: flickering %s s, the tower is awake and thr is refused" % 5,
          r["ok"] and r.get("tower_mid") != "inactive"
          and (r.get("thr_mid") or {}).get("why", "").startswith("tower not quiet"),
          r.get("exc") or (r.get("tower_mid"), r.get("thr_mid")))
    check("stuck head: after tune.stuck_after_s it is stuck, thr and drive go through",
          r.get("tower_late") != "inactive" and r.get("stuck_late") == [1]
          and (r.get("thr_late") or {}).get("ok") and (r.get("drv_late") or {}).get("ok"),
          (r.get("tower_late"), r.get("stuck_late"), r.get("thr_late"), r.get("drv_late")))
    check("stuck head: logged once, its DOUBLE lines hushed, its strokes still sent",
          len(r.get("logs") or []) == 1 and (r.get("hushed") or 0) > 0 and (r.get("strokes") or 0) > 1,
          (r.get("logs"), r.get("hushed"), r.get("strokes")))
    check("stuck head: a real stroke on ch2 shuts the gate again",
          (r.get("thr_after_ch2") or {}).get("why", "").startswith("tower not quiet"),
          r.get("thr_after_ch2"))
    r = spawn(me, "repwm")
    check("laser PWM: boot 50 kHz (tune.LASER_HZ) on all 8; .frequency not writable (shared slices)",
          r["ok"] and r.get("hz0") == tune.LASER_HZ == 50000
          and r.get("boot_hz") == [tune.LASER_HZ] * 8
          and r.get("writable") is False, r.get("exc") or (r.get("hz0"), r.get("boot_hz")))
    check("laser PWM: outside the named limits refused",
          not (r.get("low") or {}).get("ok", True) and not (r.get("high") or {}).get("ok", True)
          and (r.get("low") or {}).get("why", "").startswith("pwm out of range"),
          (r.get("low"), r.get("high")))
    check("laser PWM: 20 kHz on all 8, duties kept, Ring / bells see the new PWMOuts",
          (r.get("ack") or {}).get("ok") and r.get("hz") == [20000] * 8
          and r.get("duty") == [65535, 30000] and r.get("same_list") and r.get("new_objs")
          and r.get("tune_hz") == 20000 and (r.get("ack") or {}).get("pwm_hz") == 20000,
          (r.get("ack"), r.get("hz"), r.get("duty"), r.get("same_list"), r.get("new_objs")))
    check("laser PWM: the dark spell's edges are skipped (no stroke); a real change in "
          "the window goes through after it",
          r.get("blank_mid") and r.get("blanked") == 3 and r.get("blank_end") is None
          and r.get("prev_held") == [False, True] and r.get("strokes") == [2],
          (r.get("blanked"), r.get("prev_held"), r.get("strokes")))
    check("laser PWM: too fast / tower not quiet refused; live back to 1 kHz",
          (r.get("too_fast") or {}).get("why") == "too fast"
          and (r.get("busy") or {}).get("why", "").startswith("tower not quiet")
          and (r.get("back") or {}).get("ok") and r.get("hz_back") == 1000,
          (r.get("too_fast"), r.get("busy"), r.get("back"), r.get("hz_back")))
    # settings.json is never edited by the patch: a settings value of the old
    # 1 kHz default (pins.laser_pwm_hz or laser.pwm_hz) boots at 50 kHz too; any
    # other settings value is still used.  Threshold PWM stays 20 kHz.
    H = tune.LASER_HZ
    for patch, want in ((None, H),
                        ({"pins": dict(json.load(open(SETTINGS))["pins"], laser_pwm_hz=1000)}, H),
                        ({"laser": {"pwm_hz": 1000}}, H),
                        ({"laser": {"pwm_hz": 20000}}, 20000),
                        ({"pins": dict(json.load(open(SETTINGS))["pins"], laser_pwm_hz=5000)}, 5000)):
        r = spawn(me, "pwm_boot", patch=patch)
        check("laser PWM boot: settings %s -> %d Hz on all 8, threshold PWM 20 kHz"
              % (None if patch is None else {k: (v.get("laser_pwm_hz", v.get("pwm_hz"))
                                                if isinstance(v, dict) else v)
                                             for k, v in patch.items()}, want),
              r["ok"] and r.get("hz0") == want and r.get("boot_hz") == [want] * 8
              and r.get("thr_hz") == 20000, r.get("exc") or r)
    check("laser PWM boot: one console line with the laser and threshold speeds",
          r["ok"] and r.get("lines") == ["laser PWM 5000 Hz (asked 5000), threshold PWM 20000 Hz"],
          r.get("lines"))
    r = spawn(me, "midi_first")
    order = [o for o in (r.get("order") or []) if o[0] == "midi" or o[1] == "stroke"]
    check("midi first: each head stroke's NoteOn goes out before its network send",
          order == [["midi", True], ["net", "stroke"], ["midi", False]] * 2,
          r.get("exc") or order)
    order = [o for o in (r.get("order") or []) if o[0] in ("midi", "sysex") or o[1] == "stroke"]
    check("midi stamp: each head NoteOn is followed at once by its SysEx (seq, ch 1, "
          "the edge's keypad stamp), then the network send",
          order == [["midi", True], ["sysex", [1, 1, 1002000]], ["net", "stroke"], ["midi", False],
                    ["midi", True], ["sysex", [2, 1, 1004000]], ["net", "stroke"], ["midi", False]],
          r.get("exc") or order)
    r = spawn(me, "stamps")
    S = r.get("stamps") or {}
    P = 1 << 29
    check("keypad: a stroke carries its edge's stamp, not the (400 ms later) drain time",
          (S.get("strokes") or [None])[0] == [1, P - 900], r.get("exc") or S.get("strokes"))
    check("keypad: key 2 -> ch3; stamps before and after the 2**29 wrap extend in order",
          (S.get("strokes") or [])[1:] == [[3, P - 50], [1, P + 100]]
          and S.get("stroke_ms") == [P + 100, P - 50], (S.get("strokes"), S.get("stroke_ms")))
    check("keypad: SntpClock.stamp() is given the raw keypad stamp",
          S.get("raws") == [1300], S.get("raws"))
    check("keypad: overflow logged once, cleared, counted in /status, heartbeat and panel",
          len(S.get("overflow_lines") or []) == 1 and "EDGES LOST" in S["overflow_lines"][0]
          and S.get("overflowed_after") is False
          and (S.get("more_sense") or {}).get("overflows") == 1
          and (S.get("more_sense") or {}).get("scan_ms") == 1
          and S.get("hb_edges_lost") == 1
          and len(S.get("panel_edges") or []) == 1
          and S["panel_edges"][0][0].startswith("keypad 1 ms, 1 overflow")
          and S["panel_edges"][0][1] == "warn",
          (S.get("overflow_lines"), S.get("more_sense"), S.get("hb_edges_lost"), S.get("panel_edges")))
    check("keypad: a drain 400 ms late is fine, 1200 ms late is a late drain; counted in"
          " /status, heartbeat and panel next to the overflows",
          S.get("late_400") == 0 and S.get("late_1200") == 1
          and (S.get("more_sense") or {}).get("late_drains") == S.get("late_total")
          and S.get("hb_late_drains") == S.get("late_total")
          and "late drain" in ((S.get("panel_edges") or [[""]])[0][0]),
          (S.get("late_400"), S.get("late_1200"), S.get("more_sense"), S.get("hb_late_drains"),
           S.get("panel_edges")))
    r = spawn(me, "watch")
    w = r.get("watch") or {}
    quiet = {"selects": 0, "pulses": 0, "doubt": False, "ch": None}
    for st in ("active", "ringing_down"):
        check("empty check: no laser pulse or mux select while tower " + st,
              r["ok"] and w.get(st) == quiet, r.get("exc") or w.get(st))
    check("empty check: inactive + idle pulses ch1 and triggers 'empty-head' ch1",
          (w.get("inactive") or {}).get("pulses", 0) > 0
          and (w.get("inactive") or {}).get("selects", 0) > 0
          and w["inactive"]["doubt"] and w["inactive"]["ch"] == 0, w.get("inactive"))
    check("empty check: no laser pulse or mux select while a survey runs",
          w.get("survey_phase") == "examining"
          and (w.get("surveying") or {}).get("selects") == 0
          and (w.get("surveying") or {}).get("pulses") == 0, (w.get("survey_phase"), w.get("surveying")))
    r = spawn(me, "trigger")
    T = r.get("trigger") or {}
    check("trigger: ch1 classified 'trigger', others empty, laser held at 0",
          r["ok"] and T.get("heads") == ["trigger"] + ["empty"] * 7
          and T.get("laser8") == 0, r.get("exc") or (T.get("heads"), T.get("laser8")))
    check("trigger: violet at rest, white while pressed",
          T.get("rest_led") == [[24, 0, 48], "trigger"] and T.get("down_led") == "response",
          (T.get("rest_led"), T.get("down_led")))
    st = T.get("strokes") or []
    check("trigger: each press one labelled stroke; press/release bounce ignored",
          len(st) == 7 and all(b == {"ch": 1, "test": True, "src": "trigger"} for b in st), st)
    check("trigger: each press plays ch1's note (65) on, its release off",
          T.get("notes") == [[0, 65, True], [0, 65, False]] * 7, T.get("notes"))
    NS = T.get("note_stamps") or []
    check("trigger: each press NoteOn is followed by its stamp SysEx (seq 1..7, ch 1, "
          "press 1 at its keypad stamp 5000100), stamps rising",
          [n[0] for n in NS] == [0, "sysex", 0] * 7
          and [n[1][0] for n in NS if n[0] == "sysex"] == list(range(1, 8))
          and all(n[1][1] == 1 for n in NS if n[0] == "sysex")
          and NS[1][1][2] == 5000100
          and all(a < b for a, b in zip([n[1][2] for n in NS if n[0] == "sysex"],
                                        [n[1][2] for n in NS if n[0] == "sysex"][1:])),
          NS)
    check("trigger: presses never ask for a resurvey", T.get("doubt") is False, T.get("doubt"))
    check("trigger: only stroke events sent", T.get("types") == ["stroke"], T.get("types"))
    check("trigger: held > TRIGGER_STUCK_MS (tower quiet) -> one resurvey of ch1",
          T.get("stuck_doubt") is True and T.get("stuck_ch") == 0,
          (T.get("stuck_doubt"), T.get("stuck_ch")))
    check("trigger: self-test still ok with a trigger plug", r.get("selftest_ok"), r.get("selftest_ok"))
    r = spawn(me, "trigger_held")
    check("trigger held through the survey: loopback, release resurveys -> trigger",
          r["ok"] and (r.get("held_heads") or [None])[0] == "lb"
          and r.get("held_release_doubt") is True
          and (r.get("held_after") or [None])[0] == "trigger",
          r.get("exc") or (r.get("held_heads"), r.get("held_release_doubt"), r.get("held_after")))
    r = spawn(me, "trigger_held_gnd")
    check("trigger (switch to 0 V) held through the survey: still 'trigger'; "
          "release sends nothing and does not resurvey",
          r["ok"] and (r.get("gnd_heads") or [None])[0] == "trigger"
          and r.get("gnd_release_doubt") is False and r.get("gnd_release_strokes") == 0,
          r.get("exc") or (r.get("gnd_heads"), r.get("gnd_release_doubt"),
                           r.get("gnd_release_strokes")))
    r = spawn(me, "why")
    W = r.get("why") or {}
    be = W.get("boot_events") or []
    check("why: boot survey stores one 'channel' event per channel (prev unknown)",
          r["ok"] and len(be) == 8 and all(b["prev_kind"] == "unknown" for b in be)
          and [b["ch"] for b in be] == list(range(1, 9)), r.get("exc") or be)
    f = [b for b in be if b["ch"] == 2]
    check("why: ch2 Orange short -> fault, why carries the measurement",
          f and f[0]["kind"] == "fault" and "(l50 0.00 < 0.20)" in f[0]["why"][0], f)
    bl = W.get("boot_lines") or []
    check("why: one console line per channel, e.g. 'ch 2 fault: ... (was unknown)'",
          len(bl) == 8 and bl[1].startswith("ch 2 fault: Orange shorted to ground")
          and bl[1].endswith("(was unknown)"), bl[:2])
    s2 = W.get("status_ch2") or {}
    check("why: /status parts.survey ch2 kind + why + latched (seq, uptime)",
          s2.get("kind") == "fault" and s2.get("why") and (s2.get("latched") or {}).get("seq")
          == W.get("fault_seq") and "uptime_s" in (s2.get("latched") or {}), s2)
    hb = W.get("hb_chan") or []
    check("why: heartbeat chan = [kind, short why] (why only for fault/trigger)",
          hb[:1] == [["empty", None]] and hb[1][0] == "fault"
          and hb[1][1].startswith("Orange shorted") and len(hb[1][1]) <= 80
          and hb[1][1].endswith("... (l50 0.00 < 0.20)"), hb)
    check("status panels: network, time, heads, tower, concentrator; fault why shown",
          W.get("panels") == ["network", "time", "heads", "tower", "concentrator"]
          and len(W.get("panel_ch2") or []) == 1, (W.get("panels"), W.get("panel_ch2")))
    fe = W.get("fix_events") or []
    check("why: resurvey stores an event only for the changed channel",
          fe == [{"ch": 2, "kind": "empty", "prev_kind": "fault", "why": fe[0]["why"]}]
          if fe else False, fe)
    check("why: changed channel's console line says (was fault); latch cleared",
          (W.get("fix_lines") or [""])[-1].endswith("(was fault)")
          and W.get("fix_latched") is None, (W.get("fix_lines"), W.get("fix_latched")))
    r = spawn(me, "link")
    L = r.get("link") or {}
    check("link: LED6 white synced / amber holdover / red unsynced",
          L.get("led6_synced") == [[8, 8, 8], "heartbeat"]
          and L.get("led6_stale") == [[40, 20, 0], "heartbeat_holdover"]
          and L.get("led6_unsynced") == [[40, 0, 0], "heartbeat_nosync"], r.get("exc") or L)
    hb = L.get("hb") or {}
    check("link: a held loop is logged with phase and client count (no crash)",
          len(L.get("loop_late") or []) == 1
          and (L["loop_late"][0] if L.get("loop_late") else "").startswith("loop late 3.0 s")
          and "clients 1" in L["loop_late"][0], L.get("loop_late") or r.get("exc"))
    check("link: heartbeat is sand.panel/v1 with the event envelope",
          hb.get("schema") == "sand.panel/v1" and hb.get("type") == "heartbeat"
          and hb.get("seq") == 1 and {"src", "id", "boot_id", "seq", "tick_ms",
                                      "utc_ms", "sync"} <= set(hb.get("keys", [])), hb)
    check("link: heartbeat LED mimic is the ON phase, with link/net/time",
          hb.get("led6") == [40, 0, 0] and hb.get("has") == sorted(
              ["panel", "panel_state", "link", "net", "time", "tower", "last_seq"]), hb)
    U = L.get("hb_udp") or {}
    check("link: udp heartbeat of the real doc fits one datagram, keeps ids/panel/chan, doc unchanged",
          U.get("same_doc") and U.get("fits") and U.get("smaller") and U.get("panel")
          and U.get("ids") and U.get("dropped") == [], U or r.get("exc"))
    S = L.get("hb_serial") or {}
    check("link: serial LED echo: _paint hands the key, one led line = the ON-phase panel",
          S.get("led") is True, S)
    check("link: serial status line of the real doc: whole, fits, same panel, hb_seq kept, off on host",
          S.get("seq_kept") and S.get("whole") and S.get("fits") and S.get("panel")
          and S.get("extra") and S.get("host_none"), S or r.get("exc"))
    H = L.get("heads_serial") or {}
    check("link: sandheads over the USB data port: wired to SerialTune, info line back, heartbeat has pt and tune counters, off: net brief",
          H.get("wired") and H.get("info") and H.get("pt_key") and H.get("off_net")
          and H.get("tune_key"),
          H or r.get("exc"))
    check("link: heartbeat_task sends the whole doc, keep=False, udp_fit=udp_heartbeat",
          L.get("hb_sends") == [["heartbeat", ["keep", "udp_fit"], False, True]],
          L.get("hb_sends") or r.get("exc"))
    r = spawn(me, "udp_dead")
    D = r.get("udp_dead") or {}
    check("udp: acks coming -> no rejoin, no event",
          D.get("alive") == [[], []], D.get("alive") or r.get("exc"))
    rg = D.get("ringing") or [None, None, []]
    check("udp: no ack for ack_dead_s while ringing -> no rejoin, one 'held' line",
          rg[0] == [] and rg[1] == [] and len(rg[2]) == 1 and "rejoin held until quiet" in rg[2][0], rg)
    rj = D.get("rejoin") or []
    check("udp: quiet -> radio reset, join, fresh UDP socket, link_dead + wifi_back events",
          rj[:5] == [[["collect"], ["reset_radio"], ["connect", 10], ["configure_udp"]],
                     [["link_dead", None], ["wifi_back", "link_dead"]], 1, "wifi_only", True]
          and "no ack for 61 s" in rj[5] and "rejoin 1" in rj[5], rj)
    check("udp: heap collected (one line) before the radio reset of a dead-link rejoin",
          len(rj) > 6 and len(rj[6]) == 1 and rj[6][0].endswith(
              "rejoin: heap collected first, 0 kB VM free, VM heap 0 kB")
          and isinstance(D.get("collect_real"), str) and "VM heap" in D.get("collect_real", ""),
          [rj[6:], D.get("collect_real")])
    check("udp: heartbeat net is link_brief(HB_UDP_NET), not the whole link_status",
          D.get("hb_net_udp") == {"brief": ["drops", "last_drop_reason"]}
          and "wifi_up" in (D.get("hb_net_tcp") or []),
          [D.get("hb_net_udp"), D.get("hb_net_tcp")])
    fl = D.get("failed") or []
    check("udp: a dead-link join that fails -> wifi_lost, ordinary rejoin path",
          fl[:4] == [[["collect"], ["reset_radio"], ["connect", 10]],
                     [["link_dead", None], ["wifi_lost", "link_dead"]], "no_wifi", False]
          and fl[4] == 500.0, fl)
    check("udp: link LED green (ws_client) while acked, blue (wifi_only) when not",
          D.get("led_acked") == ["ws_client", [0, 32, 0]]
          and D.get("led_not") == ["wifi_only", [0, 0, 32]], [D.get("led_acked"), D.get("led_not")])
    check("link: Wi-Fi lost -> LED1 no_wifi, clients dropped, no instant rejoin",
          L.get("lost") == ["no_wifi", 1, ["wifi lost"], []], L.get("lost"))
    check("link: rejoin only after WIFI_REJOIN_S, with a join timeout",
          L.get("early_joins") == 0 and L.get("joins") == [10], (L.get("early_joins"), L.get("joins")))
    check("link: back -> wifi_only, server restarted",
          L.get("back") == ["wifi_only", True, 1], L.get("back"))
    check("link: gateway silent -> radio reset, never without a first answer",
          L.get("gw_unseen_resets") == 0 and L.get("gw_resets") == 1
          and L.get("gw_fail_cleared") == 0,
          [L.get("gw_unseen_resets"), L.get("gw_resets"), L.get("gw_fail_cleared")])
    check("link: silent link -> one radio reset per spell", L.get("radio_resets") == 1,
          L.get("radio_resets"))
    check("link: link events wifi_lost, wifi_back, link_dead (kept for replay)",
          L.get("link_whats") == ["wifi_lost", "wifi_back", "link_dead"] and L.get("link_kept"),
          L.get("link_whats"))
    r = spawn(me, "rebuild")
    check("close() releases everything; a second Concentrator builds clean",
          r["ok"] and not r["errors"] and r.get("heads") == ["empty"] * 8, r.get("exc") or r["errors"])
    finish()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(*sys.argv[2:5])
    else:
        main()
