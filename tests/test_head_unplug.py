# test_head_unplug.py -- a head pulled out while the concentrator runs
# (head_unplug.py).  Unit tests on UnplugWatch / Ring.drop / SurveyState.mark
# / the refresher's on_held hook, then one end-to-end run on the fake
# CircuitPython (hw.spawn): a brief dip in the laser current is not an
# unplug, a stroke (beam broken, laser lit) is not an unplug, an unplugged
# head goes empty (amber, laser and threshold off, no strokes, no MIDI),
# and a head put back is surveyed again.
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

if len(sys.argv) > 1 and sys.argv[1] == "--child":
    CHILD = True
else:
    CHILD = False
    from support import *  # noqa: E402,F401
    import head_unplug as HU
    import ring
    import survey_state
    import threshold_refresh
    from hw import spawn, check

FULL = 65535
DARK = 700                   # fake GP26 counts, laser off / no head
HEAD_COUNTS = 8000           # fake GP26 rise with a head's laser lit (~27 mA, like the bench heads)


# ---- unit -----------------------------------------------------------------------
def unit_tests():
    good, low = 27.0, 0.0

    @case
    def test_constants_named_and_below_the_empty_check():
        import signal_bands as SB
        assert HU.UNPLUG_MA == SB.LASER_EXPECTED_MA * SB.LASER_PRESENT_FRAC
        assert HU.UNPLUG_CONFIRM_N >= 2 and HU.UNPLUG_CONFIRM_S > HU.UNPLUG_CHECK_S
        assert HU.WATCH_NAMES == ("new", "old", "laser")

    @case
    def test_confirmed_only_after_n_low_readings_over_the_span():
        w = HU.UnplugWatch(8)
        t = 100.0
        got = []
        for k in range(HU.UNPLUG_CONFIRM_N + 2):
            got.append(w.reading(2, low, t))
            t += HU.UNPLUG_CHECK_S
        # N readings one check apart span (N-1) checks: confirmed once both hold
        first = next(k for k, g in enumerate(got) if g)
        assert first + 1 >= HU.UNPLUG_CONFIRM_N
        assert first * HU.UNPLUG_CHECK_S >= HU.UNPLUG_CONFIRM_S
        assert got.count(True) == 1 and w.removed == 1, got

    @case
    def test_many_quick_low_readings_are_not_enough():
        w = HU.UnplugWatch(8)
        quick = HU.UNPLUG_CONFIRM_S / (4 * HU.UNPLUG_CONFIRM_N)
        assert not any(w.reading(0, low, 10.0 + k * quick) for k in range(3 * HU.UNPLUG_CONFIRM_N))

    @case
    def test_brief_dip_does_not_count_and_restarts_the_run():
        w = HU.UnplugWatch(8)
        t = 0.0
        seq = [low] * (HU.UNPLUG_CONFIRM_N - 1) + [good] + [low] * (HU.UNPLUG_CONFIRM_N - 1)
        for ma in seq:
            assert not w.reading(1, ma, t)
            t += HU.UNPLUG_CHECK_S
        assert w.dips == 1 and w.removed == 0

    @case
    def test_marginal_reading_at_the_line_is_present():
        w = HU.UnplugWatch(8)
        for k in range(3 * HU.UNPLUG_CONFIRM_N):
            assert not w.reading(0, HU.UNPLUG_MA, k * HU.UNPLUG_CHECK_S)

    @case
    def test_pause_clears_the_run():
        w = HU.UnplugWatch(8)
        t = 0.0
        for _ in range(HU.UNPLUG_CONFIRM_N - 1):
            w.reading(0, low, t)
            t += HU.UNPLUG_CHECK_S
        w.pause()                            # the tower woke
        assert w.low_n[0] == 0
        assert not w.reading(0, low, t + HU.UNPLUG_CONFIRM_S)

    @case
    def test_due_paces_readings():
        w = HU.UnplugWatch(8)
        assert w.due(0, 5.0)
        w.reading(0, good, 5.0)
        assert not w.due(0, 5.0 + HU.UNPLUG_CHECK_S / 2)
        assert w.due(0, 5.0 + HU.UNPLUG_CHECK_S)

    @case
    def test_on_ma_scales_by_duty_and_refuses_a_dim_laser():
        import signal_bands as SB
        rise = int(10 * SB.COUNTS_PER_MA)        # 10 mA average
        assert abs(HU.on_ma(DARK + rise, DARK, FULL) - 10) < 0.01
        assert abs(HU.on_ma(DARK + rise, DARK, FULL // 2) - 20) < 0.05
        assert HU.on_ma(DARK - 50, DARK, FULL) == 0          # never below zero
        assert HU.on_ma(DARK + rise, DARK, int(FULL * HU.UNPLUG_MIN_DUTY_FRAC) - 1) is None

    @case
    def test_ring_drop_ends_the_note_and_the_head():
        class P:
            def __init__(self):
                self.value = True
                self.duty_cycle = 0
        ins, las = [P() for _ in range(8)], [P() for _ in range(8)]
        sent = []
        r = ring.Ring(ins, las, send_fn=lambda ch, note, on: sent.append((ch, on)),
                      clock_ms=lambda: 10000)
        r.start({0: "head_new", 1: "head_new"})
        r.edge(0, True, 10000)                   # a stroke: note on, sounding
        assert sent == [(0, True)]
        r.drop(0)
        assert sent == [(0, True), (0, False)] and las[0].duty_cycle == 0
        assert 0 not in r.heads and 0 not in r.tripped() and 1 in r.heads
        r.edge(0, False, 11000)
        r.edge(0, True, 12000)                   # the loose plug: no more notes
        assert sent == [(0, True), (0, False)]
        r.edge(1, True, 12000)                   # the other head still rings
        assert sent[-1] == (1, True)

    @case
    def test_survey_state_mark_keeps_dark():
        s = survey_state.SurveyState(8, None, None)
        s.kinds = {0: "head_new"}
        s.last_result = {0: {"kind": "head_new", "why": ["x"], "m": {"dark": 650}}}
        s.mark(0, "empty", ["head removed"])
        assert s.kinds[0] == "empty"
        assert s.last_result[0] == {"kind": "empty", "why": ["head removed"], "m": {"dark": 650}}

    @case
    def test_refresher_hook_runs_selected_at_its_own_target():
        import tower_build
        bank = FakePinBank()
        tower, bells = tower_build.build_from_pins(PINS, bank)
        drive = bells[0].drive
        rf = threshold_refresh.ThresholdRefresher(tower, drive, bells, clock=bank.clock)
        rf.set_target(bells[0], 20000)
        rf.set_target(bells[3], 40000)
        seen = []

        def hook(b):
            seen.append((b.index, tower.holder, tower.current, drive.duty))
        rf.on_held = hook
        rf.step()
        rf.step()
        assert seen == [(0, bells[0].y, bells[0].y, 20000),
                        (3, bells[3].y, bells[3].y, 40000)], seen

        def bad(b):
            raise RuntimeError("boom")
        rf.on_held = bad
        assert rf.step() == 0 and rf.hook_errors == 1 and tower.holder is None


# ---- end to end on the fake CircuitPython ------------------------------------------
def child(src, extra):
    from hw import child_setup, child_finish, run_survey, paint_once
    fh = child_setup(src, extra)
    out = {"ok": False}
    state = {"trip": False, "plugged": True, "loose": False}
    try:
        import asyncio
        import mux_select
        import supervisor

        def lit():
            return state["plugged"] and 8 in fh.pwm and fh.pwm[8].duty_cycle > 0

        def cur():
            t = list(mux_select._TOWERS.values())[0]
            on = state["plugged"] and 8 in fh.pwm and fh.pwm[8].duty_cycle == FULL
            return DARK + (HEAD_COUNTS if (on and t.current == 0) else 0)

        def bw():
            # ch1 a new head (beam-break), as test_lasers_off; out of its
            # socket the board pull-up holds Blue/White high
            if not state["plugged"]:
                return not state["loose"]
            if state["trip"]:
                return False
            thr = fh.pwm[21].duty_cycle if 21 in fh.pwm else 0
            return not (thr > (49152 if lit() else 16384))
        fh.adc_fn[26] = cur
        fh.din_fn[0] = bw
        import concentrator
        import head_unplug as HU
        from sntp_pico import TickClock
        lines = []
        real_emit = concentrator.emit

        def emit(msg):
            lines.append(msg)
            real_emit(msg)
        concentrator.emit = emit
        app = concentrator.Concentrator(concentrator.cfg)
        run_survey(app, "boot")
        out["boot_heads"] = list(app.head)
        t = [3000000]
        app.ticks = TickClock(lambda: t[0])
        supervisor.ticks_ms = lambda: t[0] & ((1 << 29) - 1)
        app.ring.clock_ms = app.ticks.now
        app.tune.clock = app.ticks.now
        clock = [500.0]
        app.unplug.clock = lambda: clock[0]
        sent = []
        concentrator.send = lambda obj, keep=True: sent.append(obj)
        notes = []
        real_send = app.ring._send
        app.ring._send = lambda ch, on, t_ms=None: (notes.append([ch, on]), real_send(ch, on, t_ms))

        def strokes():
            return len([e for e in sent if e.get("type") == "stroke"])

        def step(n=1, dt=20):
            for _ in range(n):
                t[0] += dt
                app.poll_sense()
                app.tower.poll()
                app._tower_step()

        def check_s(quiet=True):
            """One check interval on: the refresher's turn (its hook reads a
            new head), then the loop's _watch_heads acts."""
            clock[0] += HU.UNPLUG_CHECK_S
            if quiet:
                app.tower.tower = "inactive"
            app.refresher.step()
            app._watch_heads()
        step()
        out["laser8_boot"] = fh.pwm[8].duty_cycle
        out["tower_boot"] = app.tower.tower
        # 1. readings while all is well
        for _ in range(HU.UNPLUG_CONFIRM_N + 1):
            check_s()
        out["reads_ok"] = app.unplug.reads
        out["heads_ok"] = list(app.head)
        # 2. a brief dip (contact flicker): fewer low readings than the rule
        state["plugged"] = False
        for _ in range(HU.UNPLUG_CONFIRM_N - 1):
            check_s()
        state["plugged"] = True
        check_s()
        out["dip"] = {"head": app.head[0], "dips": app.unplug.dips,
                      "laser8": fh.pwm[8].duty_cycle, "removed": app.unplug.removed}
        # 3. a stroke held (a bell stood): beam broken, laser lit -> a stroke,
        # never an unplug (readings go on: the tower is held quiet here)
        t[0] += 1000
        state["trip"] = True
        step()
        n0 = app.unplug.reads
        for _ in range(HU.UNPLUG_CONFIRM_N + 2):
            check_s()
        state["trip"] = False
        step()
        out["stroke"] = {"head": app.head[0], "strokes": strokes(), "notes": list(notes),
                         "reads": app.unplug.reads - n0, "removed": app.unplug.removed}
        # 4. readings are not taken while the tower rings
        app.tower.tower = "active"
        n0 = app.unplug.reads
        for _ in range(HU.UNPLUG_CONFIRM_N + 2):
            check_s(quiet=False)
        out["ringing_reads"] = app.unplug.reads - n0
        # 5. unplugged: quiet tower, low readings over the span -> empty
        del sent[:]
        del notes[:]
        del lines[:]
        state["plugged"] = False
        step()
        seen = []
        for _ in range(HU.UNPLUG_CONFIRM_N + 1):
            check_s()
            seen.append(app.head[0])
        paint_once(app)
        out["unplug"] = {"seen": seen, "heads": list(app.head),
                         "laser8": fh.pwm[8].duty_cycle,
                         "thr_target": sorted(app.refresher.target),
                         "gate": app.gate.kind[0], "ring_heads": sorted(app.ring.heads),
                         "led": [list(app.frame[1]["rgb"]), app.frame[1]["state"]],
                         "lines": [l for l in lines if "ch 1 " in l],
                         "events": [[e["body"].get("kind"), e["body"].get("prev_kind")]
                                    for e in sent if e.get("type") == "channel"],
                         "chan": app.chan[0]["kind"], "removed": app.unplug.removed}
        # 6. silent: the loose plug flickers -> no stroke, no note (a plug change)
        del sent[:]
        del notes[:]
        app.tower.tower = "inactive"
        t[0] += 1000
        state["loose"] = True
        step()
        state["loose"] = False
        step()
        out["silent"] = {"strokes": strokes(), "notes": list(notes),
                         "doubt": app.survey_state.status()["doubt"],
                         "laser8": fh.pwm[8].duty_cycle}
        run_survey(app, "plug", channel=0)       # nothing there yet
        out["still_empty"] = list(app.head)
        # 7. put back (no edge): the empty check finds it, a survey makes it a head
        state["plugged"] = True
        app.tower.tower = "inactive"
        asyncio.run(app._watch_empty(app._empty_check + concentrator.EMPTY_CHECK_S))
        out["replug_doubt"] = [app.survey_state.status()["doubt"],
                               getattr(app.survey_state, "_pending_ch", None)]
        run_survey(app, "empty-head", channel=0)
        out["replug"] = {"heads": list(app.head), "laser8": fh.pwm[8].duty_cycle,
                         "thr_target": sorted(app.refresher.target),
                         "ring_heads": sorted(app.ring.heads)}
        # and it is watched again
        n0 = app.unplug.reads
        check_s()
        out["rewatched"] = app.unplug.reads - n0
        out["ok"] = True
    except Exception as e:
        import traceback
        out["exc"] = "%s: %s %s" % (type(e).__name__, e, traceback.format_exc()[-1500:])
    child_finish(out, fh)


def end_to_end():
    r = spawn(os.path.abspath(__file__), "unplug")
    check("e2e: runs, ch1 a new head lit at full, tower quiet",
          r["ok"] and (r.get("boot_heads") or [None])[0] == "new"
          and r.get("laser8_boot") == FULL and r.get("tower_boot") == "inactive",
          r.get("exc") or (r.get("boot_heads"), r.get("laser8_boot"), r.get("tower_boot")))
    check("e2e: a head in place is read (refresher hook) and stays a head",
          (r.get("reads_ok") or 0) >= 3 and (r.get("heads_ok") or [None])[0] == "new",
          (r.get("reads_ok"), r.get("heads_ok")))
    d = r.get("dip") or {}
    check("e2e: a brief dip does not count: still a head, laser lit",
          d.get("head") == "new" and d.get("dips") == 1 and d.get("laser8") == FULL
          and d.get("removed") == 0, d)
    s = r.get("stroke") or {}
    check("e2e: a stroke held through several readings is a stroke, never an unplug",
          s.get("head") == "new" and s.get("strokes") == 1
          and s.get("notes") == [[0, True], [0, False]]
          and (s.get("reads") or 0) >= 3 and s.get("removed") == 0, s)
    check("e2e: no laser-current readings while the tower rings",
          r.get("ringing_reads") == 0, r.get("ringing_reads"))
    u = r.get("unplug") or {}
    import head_unplug as HU
    check("e2e: unplugged -> empty only on the confirming reading, not before",
          u.get("seen") == ["new"] * (HU.UNPLUG_CONFIRM_N - 1) + ["empty", "empty"], u.get("seen"))
    check("e2e: unplugged -> laser off, threshold target dropped, gate empty, out of the ring",
          u.get("heads") == ["empty"] * 8 and u.get("laser8") == 0 and u.get("thr_target") == []
          and u.get("gate") == "empty" and u.get("ring_heads") == [] and u.get("removed") == 1, u)
    check("e2e: unplugged -> panel LED amber (the empty colour)",
          u.get("led") == [[24, 12, 0], "empty"], u.get("led"))
    ln = u.get("lines") or []
    check("e2e: console 'ch 1 head removed (was head_new)' and the empty why line",
          any(l.endswith("ch 1 head removed (was head_new)") for l in ln)
          and any(l.startswith("ch 1 empty: head removed: laser 0.0 mA") and l.endswith("(was head_new)")
                  for l in ln), ln)
    check("e2e: a stored channel event empty <- head_new",
          u.get("events") == [["empty", "head_new"]] and u.get("chan") == "empty", u.get("events"))
    sl = r.get("silent") or {}
    check("e2e: the loose plug afterwards: no stroke, no MIDI, laser stays off (a plug change)",
          sl.get("strokes") == 0 and sl.get("notes") == [] and sl.get("doubt") is True
          and sl.get("laser8") == 0, sl)
    check("e2e: a survey with nothing there keeps it empty",
          r.get("still_empty") == ["empty"] * 8, r.get("still_empty"))
    check("e2e: put back -> the empty check asks for a survey of ch1",
          r.get("replug_doubt") == [True, 0], r.get("replug_doubt"))
    rp = r.get("replug") or {}
    check("e2e: put back -> surveyed a new head again: laser lit, threshold target, ringing",
          (rp.get("heads") or [None])[0] == "new" and rp.get("laser8") == FULL
          and rp.get("thr_target") == [0] and rp.get("ring_heads") == [0], rp)
    check("e2e: put back -> watched again", r.get("rewatched") == 1, r.get("rewatched"))


if __name__ == "__main__":
    if CHILD:
        child(*sys.argv[3:5])
    else:
        import support
        import hw
        unit_tests()
        end_to_end()
        support.results.extend(("e2e", ok, "") for ok in hw.results)
        support.finish()
