# test_lasers_off.py -- the sandheads page's laser controls: every laser
# off / on, one head's laser off / on, and the big (10 %) drive steps.
# Unit tests on Ring / Tuner / Aligner, then one end-to-end run on the fake
# CircuitPython (hw.spawn): a switched-off head gives no strokes, stays off
# through a re-survey and the empty-socket check, and gives no stroke when
# it comes back on.
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

if len(sys.argv) > 1 and sys.argv[1] == "--child":
    CHILD = True
else:
    CHILD = False
    from support import *  # noqa: E402,F401
    import channel_gate
    import heads_cc
    import ring
    import threshold_refresh
    import tower_build
    import tune
    import align_scope as A
    from hw import spawn, check

FULL = 65535


# ---- unit: the big step -------------------------------------------------------
def unit_tests():
    @case
    def test_big_step_lands_on_whole_tens_of_percent():
        m = tune.big_mark
        assert tune.LASER_BIG_STEP_PCT == 10 and tune.LASER_BIG_MARKS == 10
        assert m(10) == FULL and m(0) == 0
        s = tune.laser_settings(None)
        def nxt(cur, sign):
            return threshold_refresh.clamp_duty(tune.drive_big_step(cur, sign),
                                                s["min_duty"], s["max_duty"])
        # down from full: 90, 80 .. 10 %, then the 2 % floor, then the floor again
        cur, seen = FULL, []
        for _ in range(12):
            cur = nxt(cur, -1)
            seen.append(round(cur * 100 / FULL))
        assert seen == [90, 80, 70, 60, 50, 40, 30, 20, 10, 2, 2, 2], seen
        # up from the floor: 10 .. 100 %, then full stays
        cur, seen = s["min_duty"], []
        for _ in range(11):
            cur = nxt(cur, 1)
            seen.append(round(cur * 100 / FULL))
        assert seen == [10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 100], seen
        # off the grid (a fine nudge or a sweep left it at 52 %): to 60 % / 50 %
        d52 = FULL * 52 // 100
        assert nxt(d52, 1) == m(6) and nxt(d52, -1) == m(5)
        # within the snap of a mark counts as on it
        assert nxt(m(9) + tune.LASER_BIG_SNAP, -1) == m(8)
        assert nxt(m(9) - tune.LASER_BIG_SNAP, 1) == m(10)

    # ---- unit: Ring ---------------------------------------------------------------
    class Pin:
        def __init__(self, v=True):
            self.value = v

    class Laser:
        duty_cycle = 0

    class Clock:
        def __init__(self):
            self.t = 1000

        def __call__(self):
            return self.t

    def a_ring():
        sent = []
        pins = [Pin() for _ in range(4)]
        lasers = [Laser() for _ in range(4)]
        clk = Clock()
        rg = ring.Ring(pins, lasers, send_fn=lambda ch, note, on: sent.append((ch, on)),
                       clock_ms=clk)
        rg.start({0: "head_new", 1: "head_laser", 2: "empty", 3: "trigger"}, duty={0: 40000})
        return rg, pins, lasers, sent, clk

    @case
    def test_ring_off_head_gives_no_stroke_and_ends_a_sounding_note():
        rg, pins, lasers, sent, clk = a_ring()
        rg.edge(0, True, clk.t)                 # a stroke, sounding
        assert sent == [(0, True)]
        rg.laser_off(0)
        assert sent == [(0, True), (0, False)] and lasers[0].duty_cycle == 0
        assert rg.quiet_head(0) and rg.lasers_off() == [1]
        for held in (False, True, False, True):
            clk.t += 1000
            rg.edge(0, held, clk.t)
        assert len(sent) == 2 and rg.strokes[0] == 1, sent

    @case
    def test_ring_off_survives_stop_start_and_on_restores_with_a_settle():
        rg, pins, lasers, sent, clk = a_ring()
        rg.laser_off(0)
        rg.laser_off(1)
        rg.stop()
        rg.start({0: "head_new", 1: "head_laser", 2: "empty"}, duty={0: 40000})
        assert lasers[0].duty_cycle == 0 and lasers[1].duty_cycle == 0, "a restart relit them"
        assert rg.status()["lasers_off"] == [1, 2]
        # back on: lit at once, not a bell until the settle is over
        pins[0].value = False                   # the comparator now sees light: held
        assert rg.laser_on(0, 40000, tune.LASER_ON_SETTLE_MS) is True
        assert lasers[0].duty_cycle == 40000 and rg.quiet_head(0)
        rg.edge(0, True, clk.t)
        assert sent == [] and rg.strokes[0] == 0
        clk.t += tune.LASER_ON_SETTLE_MS - 1
        rg.settle()
        assert rg.quiet_head(0)
        clk.t += 1
        rg.settle()
        assert not rg.quiet_head(0) and rg.rest_held[0] is True and rg.prev_held[0] is True
        # a real stroke now (beam broken: level leaves the new rest)
        clk.t += 1000
        rg.edge(0, False, clk.t)
        assert sent == [(0, True)] and rg.strokes[0] == 1, sent
        # the laser test head: lit, no settle (it gives no strokes anyway)
        assert rg.laser_on(1, FULL, tune.LASER_ON_SETTLE_MS) is True
        assert lasers[1].duty_cycle == FULL and 1 not in rg.settling
        # already on: nothing happens
        assert rg.laser_on(1, 1234, tune.LASER_ON_SETTLE_MS) is False
        assert lasers[1].duty_cycle == FULL

    @case
    def test_ring_on_never_lights_an_empty_or_trigger_socket_and_waits_for_a_survey():
        rg, pins, lasers, sent, clk = a_ring()
        for ch in range(4):
            rg.laser_off(ch)
        assert [l.duty_cycle for l in lasers] == [0, 0, 0, 0]
        assert rg.laser_on(2, FULL, 0) is False and rg.laser_on(3, FULL, 0) is False
        assert lasers[2].duty_cycle == 0 and lasers[3].duty_cycle == 0
        rg.stop()                                # a survey owns the lasers
        rg.laser_off(0)
        assert rg.laser_on(0, FULL, 0) is False and lasers[0].duty_cycle == 0
        assert 0 not in rg.dark                  # lit when the ring starts
        rg.start({0: "head_new"}, duty={})
        assert lasers[0].duty_cycle == FULL

    # ---- unit: Tuner + Aligner (the page's commands) -------------------------------
    def make():
        mux_select.reset_registry()
        bank = FakePinBank()
        tower, bells = tower_build.build_from_pins(PINS, bank)
        lasers = []
        for i, b in enumerate(bells):
            b.laser = bank.pwm_out(8 + i, frequency=1000, duty_cycle=0)
            lasers.append(b.laser)
        kinds = {0: "head_laser", 1: "head_new", 2: "empty", 3: "empty"}
        gate = channel_gate.ChannelGate(4)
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
        h.pt_level = None
        h.ring = ring.Ring([Pin() for _ in range(4)], lasers, send_fn=lambda *a: None,
                           clock_ms=clock)
        h.tune = tune.Tuner(h, None, clock_ms=clock)
        h.tune._measure = lambda ch: 10.0          # no ADC here: a safe current
        h.tune.overrides[1] = 30000                # a live drive kept from a nudge
        h.ring.start(kinds, duty=h.tune.drive_map())
        sent = []

        def send_to(cid, obj):
            sent.append((cid, json.loads(json.dumps(obj))))
            return True
        logs = []
        al = A.Aligner(h, send_to, clock, ("sandswing", "pico", "b00t"),
                       mem_free=lambda: 100000, log=logs.append)
        return h, al, sent, clock, logs

    def say(al, clock, **kw):
        d = {"cmd": "align"}
        d.update(kw)
        clock.t += 1000                        # past tune.min_gap_ms
        al.on_message(7, json.dumps(d))
        al.tick()

    def last_ack(sent):
        return [o for c, o in sent if o["type"] == "align_ack"][-1]["body"]

    def duties(h):
        return [int(b.laser.duty_cycle) for b in h.bells]

    @case
    def test_parse_the_new_commands():
        P = A.parse_command
        assert P('{"cmd":"align","lasers":false}', 8) == ("lasers", None, False)
        assert P('{"cmd":"align","lasers":true}', 8) == ("lasers", None, True)
        assert P('{"cmd":"align","ch":3,"laser":false}', 8) == ("laser", 2, False)
        assert P('{"cmd":"align","ch":3,"drive10":-1}', 8) == ("drive10", 2, -1)
        assert P('{"cmd":"align","ch":3,"drive10":5}', 8) == ("drive10", 2, 1)
        for bad in ('{"cmd":"align","lasers":1}', '{"cmd":"align","lasers":true,"ch":1}',
                    '{"cmd":"align","ch":1,"laser":"off"}', '{"cmd":"align","laser":true}',
                    '{"cmd":"align","ch":1,"drive10":0}', '{"cmd":"align","ch":9,"laser":true}'):
            try:
                P(bad, 8)
            except ValueError:
                continue
            raise AssertionError("accepted: " + bad)

    @case
    def test_page_all_off_then_all_on_restores_each_heads_drive():
        h, al, sent, clock, logs = make()
        assert duties(h) == [FULL, 30000, 0, 0]
        say(al, clock, lasers=False)
        a = last_ack(sent)
        assert a["what"] == "lasers_off" and a["ok"] is True and a["ch"] is None, a
        assert duties(h) == [0, 0, 0, 0]
        assert h.tune.lasers_off_list() == [1, 2, 3, 4]
        assert any("all lasers off" in s for s in logs), logs
        # a drive press on an off head is refused, as before
        say(al, clock, ch=2, drive=1)
        assert last_ack(sent)["why"] == "laser is off"
        say(al, clock, ch=1, drive10=1)
        assert last_ack(sent)["why"] == "laser is off"
        say(al, clock, lasers=True)
        a = last_ack(sent)
        assert a["what"] == "lasers_on" and a["ok"] is True, a
        assert duties(h) == [FULL, 30000, 0, 0], duties(h)       # empties stay dark
        assert h.tune.lasers_off_list() == []
        assert 1 in h.ring.settling and 0 not in h.ring.settling   # the new head settles

    @case
    def test_page_one_head_off_and_on_includes_the_laser_test_head():
        h, al, sent, clock, logs = make()
        say(al, clock, ch=1, laser=False)
        a = last_ack(sent)
        assert a["what"] == "laser_off" and a["ok"] and a["ch"] == 1 and a["drv"] == 0, a
        assert duties(h) == [0, 30000, 0, 0]
        say(al, clock, ch=1, laser=True)
        a = last_ack(sent)
        assert a["what"] == "laser_on" and a["ok"] and a["drv"] == FULL, a
        # a nudged drive comes back as it was
        say(al, clock, ch=2, drive=-1)
        d = duties(h)[1]
        assert d < 30000 and h.tune.overrides[1] == d
        say(al, clock, ch=2, laser=False)
        say(al, clock, ch=2, laser=True)
        assert duties(h)[1] == d and last_ack(sent)["drv"] == d

    @case
    def test_off_always_goes_through_on_waits_for_a_quiet_tower():
        h, al, sent, clock, logs = make()
        h.tower.tower = "active"
        say(al, clock, lasers=False)
        assert last_ack(sent)["ok"] is True and duties(h) == [0, 0, 0, 0]
        say(al, clock, lasers=True)
        a = last_ack(sent)
        assert a["ok"] is False and a["why"].startswith("tower not quiet"), a
        say(al, clock, ch=2, laser=True)
        assert last_ack(sent)["why"].startswith("tower not quiet")
        assert duties(h) == [0, 0, 0, 0]
        h.tower.tower = "inactive"
        say(al, clock, ch=2, laser=True)
        assert last_ack(sent)["ok"] and duties(h) == [0, 30000, 0, 0]
        # during a survey: marked, lit by the ring when it starts
        h.survey_state.phase = "surveying"
        h.ring.stop()
        say(al, clock, lasers=True)
        assert last_ack(sent)["ok"] and h.tune.lasers_off_list() == []
        h.survey_state.phase = "idle"
        h.ring.start({0: "head_laser", 1: "head_new"}, duty=h.tune.drive_map())
        assert duties(h)[:2] == [FULL, 30000]

    @case
    def test_drive10_steps_in_tens_on_both_kinds_with_the_usual_refusals():
        h, al, sent, clock, logs = make()
        say(al, clock, ch=1, drive10=-1)          # the laser test head: 100 -> 90 %
        a = last_ack(sent)
        assert a["what"] == "drive10" and a["ok"], a
        assert duties(h)[0] == tune.big_mark(9)
        say(al, clock, ch=2, drive10=1)           # 30000 (45.8 %) -> 50 %
        assert duties(h)[1] == tune.big_mark(5), duties(h)
        say(al, clock, ch=1, drive10=1)
        say(al, clock, ch=1, drive10=1)
        assert last_ack(sent)["why"] == "at limit" and duties(h)[0] == FULL
        h.tower.tower = "active"
        say(al, clock, ch=2, drive10=1)
        assert last_ack(sent)["why"].startswith("tower not quiet")

    @case
    def test_cc_ack_codes_for_the_new_acks():
        for what, code in (("drive10", 14), ("laser_on", 15), ("laser_off", 16),
                           ("lasers_on", 17), ("lasers_off", 18)):
            assert heads_cc.WHAT[what] == code
        assert len(set(heads_cc.WHAT.values())) == len(heads_cc.WHAT)
        import serial_status
        assert "lasers_off" in serial_status.SERIAL_BODY_EXTRA


# ---- end to end on the fake CircuitPython --------------------------------------
def child(src, extra):
    from hw import child_setup, child_finish, run_survey
    fh = child_setup(src, extra)
    out = {"ok": False}
    state = {"trip": False}
    try:
        import asyncio
        import mux_select
        import supervisor

        def lit():
            return 8 in fh.pwm and fh.pwm[8].duty_cycle > 0

        def cur():
            t = list(mux_select._TOWERS.values())[0]
            on = 8 in fh.pwm and fh.pwm[8].duty_cycle == 65535
            return 700 + (1490 if (on and t.current == 0) else 0)

        def bw():
            # ch1 a new head (beam-break): clear (high) while its beam is lit
            # and whole.  With the laser dark the comparator trips at a
            # lower threshold, so at the default (mid) threshold a dark
            # head reads held: switching a laser off looks like a beam break.
            if state["trip"]:
                return False
            thr = fh.pwm[21].duty_cycle if 21 in fh.pwm else 0
            return not (thr > (49152 if lit() else 16384))
        fh.adc_fn[26] = cur
        fh.din_fn[0] = bw
        import concentrator
        import tune
        from sntp_pico import TickClock
        app = concentrator.Concentrator(concentrator.cfg)
        run_survey(app, "boot")
        out["boot_heads"] = list(app.head)
        t = [3000000]
        app.ticks = TickClock(lambda: t[0])
        supervisor.ticks_ms = lambda: t[0] & ((1 << 29) - 1)
        app.ring.clock_ms = app.ticks.now
        app.tune.clock = app.ticks.now
        sent = []
        concentrator.send = lambda obj, keep=True: sent.append(obj)
        notes = []
        real_send = app.ring._send
        app.ring._send = lambda ch, on, t_ms=None: (notes.append((ch, on)), real_send(ch, on, t_ms))

        def step(n=3, dt=20):
            for _ in range(n):
                t[0] += dt
                app.poll_sense()
                app.tower.poll()
                app._tower_step()

        def strokes():
            return len([e for e in sent if e.get("type") == "stroke"])
        step()
        out["laser8_boot"] = fh.pwm[8].duty_cycle
        out["strokes_rest"] = strokes()
        # every laser off: ch1 now reads held (dark), yet no stroke / note
        out["off_ack"] = app.tune.lasers_off()
        out["laser8_off"] = fh.pwm[8].duty_cycle
        step()
        out["held_dark"] = app.sense.held[0]
        out["strokes_off"] = strokes()
        out["notes_off"] = list(notes)
        out["tower_off"] = app.tower.tower
        # the empty-socket check pulses no laser that was switched off
        lasers = set(concentrator.load_pinmap(concentrator.cfg)["laser_gp"])
        del fh.duty_log[:]
        asyncio.run(app._watch_empty(app._empty_check + concentrator.EMPTY_CHECK_S))
        out["empty_pulses"] = len([1 for gp, d in fh.duty_log if gp in lasers and d])
        out["hb_off"] = app.heartbeat_doc(count=False)["body"].get("lasers_off")
        # a re-survey (its own short probes) leaves them off afterwards
        run_survey(app, "test")
        out["heads_resurvey"] = list(app.head)
        out["laser8_resurvey"] = fh.pwm[8].duty_cycle
        out["dark_resurvey"] = sorted(app.ring.dark)
        sent[:] = []
        notes[:] = []
        step()
        # back on: lit at the drive it had, settles, no stroke from the relight
        out["on_ack"] = app.tune.lasers_on()
        out["laser8_on"] = fh.pwm[8].duty_cycle
        step(1)
        out["settling"] = sorted(app.ring.settling)
        step(int(tune.LASER_ON_SETTLE_MS / 20) + 2)
        out["settled"] = sorted(app.ring.settling)
        out["strokes_relight"] = strokes()
        out["notes_relight"] = list(notes)
        # a real stroke after the settle counts
        t[0] += 1000
        state["trip"] = True
        step(1)
        state["trip"] = False
        step(1)
        out["strokes_real"] = strokes()
        out["notes_real"] = list(notes)
        out["ok"] = True
    except Exception as e:
        import traceback
        out["exc"] = "%s: %s %s" % (type(e).__name__, e, traceback.format_exc()[-1200:])
    child_finish(out, fh)


def end_to_end():
    r = spawn(os.path.abspath(__file__), "lasers")
    check("e2e: runs, ch1 a new head lit at full", r["ok"] and r.get("boot_heads", [None])[0] == "new"
          and r.get("laser8_boot") == FULL, r.get("exc") or (r.get("boot_heads"), r.get("laser8_boot")))
    check("e2e: all off: lasers dark, the dark level is no stroke, no note, tower quiet",
          (r.get("off_ack") or {}).get("ok") and r.get("laser8_off") == 0 and r.get("held_dark") is True
          and r.get("strokes_off") == 0 and r.get("notes_off") == [] and r.get("tower_off") == "inactive",
          (r.get("laser8_off"), r.get("held_dark"), r.get("strokes_off"), r.get("notes_off"),
           r.get("tower_off")))
    check("e2e: empty-socket check pulses no switched-off laser; heartbeat lists them",
          r.get("empty_pulses") == 0 and r.get("hb_off") == list(range(1, 9)),
          (r.get("empty_pulses"), r.get("hb_off")))
    check("e2e: a re-survey keeps them off", r.get("heads_resurvey", [None])[0] == "new"
          and r.get("laser8_resurvey") == 0 and r.get("dark_resurvey") == list(range(8)),
          (r.get("heads_resurvey"), r.get("laser8_resurvey"), r.get("dark_resurvey")))
    check("e2e: all on: lit at full again, settles, no stroke from the relight",
          (r.get("on_ack") or {}).get("ok") and r.get("laser8_on") == FULL
          and r.get("settling") == [0] and r.get("settled") == []
          and r.get("strokes_relight") == 0 and r.get("notes_relight") == [],
          (r.get("on_ack"), r.get("laser8_on"), r.get("settling"), r.get("settled"),
           r.get("strokes_relight"), r.get("notes_relight")))
    check("e2e: a real beam break after the settle is a stroke and a note",
          r.get("strokes_real") == 1 and r.get("notes_real") == [[0, True], [0, False]],
          (r.get("strokes_real"), r.get("notes_real")))


if __name__ == "__main__":
    if CHILD:
        child(*sys.argv[3:5])
    else:
        import support
        import hw
        unit_tests()
        end_to_end()
        # one summary for both halves: hw.check's results into support's
        support.results.extend(("e2e", ok, "") for ok in hw.results)
        support.finish()
