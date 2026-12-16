# test_resurvey_live.py -- a re-survey with heads already running (a head
# put back, a plug change).  Seen on hardware 16 Dec 2026: the survey failed
# every head that was live going in ("GP28 moves with the laser: Orange
# crossed with a laser conductor (x 0.496 > 0.02)") and passed the others.
# Cause: the threshold refresher (its own task) kept re-writing the live
# heads' targets on the one GP21 PWM while socket_survey.measure() awaited
# its laser-on settle with the same channel selected (the select lets the
# same channel re-enter), so GP28 jumped from duty 0 to the target between
# the two readings.  At boot no head has a target yet, so it never showed.
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

if len(sys.argv) > 1 and sys.argv[1] == "--child":
    CHILD = True
else:
    CHILD = False
    from support import *  # noqa: E402,F401
    import threshold_refresh
    from hw import spawn, check

FULL = 65535
DARK = 700                   # fake GP26 counts, laser off / no head
HEAD_COUNTS = 8000           # fake GP26 rise with a head's laser lit (~27 mA)


# ---- unit -----------------------------------------------------------------------
def unit_tests():
    @case
    def test_refresher_writes_nothing_while_held():
        import tower_build
        bank = FakePinBank()
        tower, bells = tower_build.build_from_pins(PINS, bank)
        drive = bells[0].drive
        rf = threshold_refresh.ThresholdRefresher(tower, drive, bells, clock=bank.clock)
        rf.set_target(bells[0], 20000)
        held = [True]
        rf.hold_fn = lambda: held[0]
        sel0 = tower.selects
        assert rf.step() is None and rf.held == 1
        assert rf.apply_once() == [] and rf.held == 2
        assert drive.duty != 20000 and tower.selects == sel0 and tower.holder is None
        held[0] = False
        assert rf.step() == 0 and drive.duty == 20000 and rf.held == 2

    @case
    def test_refresher_hold_fn_error_refreshes_as_before():
        import tower_build
        bank = FakePinBank()
        tower, bells = tower_build.build_from_pins(PINS, bank)
        rf = threshold_refresh.ThresholdRefresher(tower, bells[0].drive, bells, clock=bank.clock)
        rf.set_target(bells[0], 20000)

        def bad():
            raise RuntimeError("boom")
        rf.hold_fn = bad
        assert rf.step() == 0 and rf.hook_errors == 1 and rf.held == 0


# ---- end to end on the fake CircuitPython ------------------------------------------
def child(src, extra):
    from hw import child_setup, child_finish, run_survey, _panel_pass
    fh = child_setup(src, extra)
    out = {"ok": False}
    try:
        import asyncio
        import mux_select
        import survey_state as SS

        def cur():
            t = list(mux_select._TOWERS.values())[0]
            on = 8 in fh.pwm and fh.pwm[8].duty_cycle == FULL
            return DARK + (HEAD_COUNTS if (on and t.current == 0) else 0)

        def lit():
            return 8 in fh.pwm and fh.pwm[8].duty_cycle > 0

        def bw():
            # ch1 a new head (beam-break comparator), as test_head_unplug
            thr = fh.pwm[21].duty_cycle if 21 in fh.pwm else 0
            return not (thr > (49152 if lit() else 16384))
        fh.adc_fn[26] = cur
        fh.din_fn[0] = bw
        import concentrator
        lines = []
        real_emit = concentrator.emit

        def emit(msg):
            lines.append(msg)
            real_emit(msg)
        concentrator.emit = emit
        app = concentrator.Concentrator(concentrator.cfg)
        run_survey(app, "boot")
        out["boot"] = [app.head[0], sorted(app.refresher.target), fh.pwm[8].duty_cycle]

        # writes the refresher makes, by survey phase (the main loop runs it
        # as its own task, all the time)
        writes = {}
        real_step = app.refresher.step

        def step():
            i = real_step()
            if i is not None:
                ph = app.survey_state.phase
                writes[ph] = writes.get(ph, 0) + 1
            return i
        app.refresher.step = step

        async def resurvey(reason, channel):
            rf = asyncio.ensure_future(app.refresher.run())
            await asyncio.sleep(0)           # the refresher is going
            app.survey_state.trigger(reason, channel=channel)
            seen = []
            for _ in range(200):
                await app._sense_step()
                seen.append(app.survey_state.phase)
                await asyncio.sleep(0)       # the other tasks get their turn
                if SS.SETTLED in seen and seen[-1] == SS.IDLE:
                    break
            rf.cancel()
            await _panel_pass(app)
            return seen

        # 1. a plug change on another socket, ch1's head live and refreshed
        app.tower.tower = "inactive"
        seen = asyncio.run(resurvey("plug", 4))
        r0 = app.survey_state.last_result.get(0) or {}
        out["live"] = {"settled": SS.SETTLED in seen, "kind": r0.get("kind"),
                       "why": (r0.get("why") or [""])[0], "x": (r0.get("m") or {}).get("x"),
                       "head": app.head[0], "writes": dict(writes),
                       "target": sorted(app.refresher.target),
                       "laser8": fh.pwm[8].duty_cycle, "ring": sorted(app.ring.heads)}

        out["ok"] = True
    except Exception as e:
        import traceback
        out["exc"] = "%s: %s %s" % (type(e).__name__, e, traceback.format_exc()[-1500:])
    child_finish(out, fh)


def end_to_end():
    r = spawn(os.path.abspath(__file__), "resurvey")
    check("e2e: runs; boot: ch1 a new head, threshold target, laser lit",
          r["ok"] and r.get("boot") == ["new", [0], FULL], r.get("exc") or r.get("boot"))
    lv = r.get("live") or {}
    check("e2e: re-survey with the refresher running: ch1 stays a new head (not 'crossed')",
          lv.get("settled") and lv.get("kind") == "head_new" and lv.get("head") == "new", lv)
    check("e2e: re-survey: GP28 does not move with the laser (x under the 0.02 fault line)",
          lv.get("x") is not None and lv.get("x") <= 0.02, lv.get("x"))
    w = lv.get("writes") or {}
    check("e2e: the refresher writes no threshold while the survey measures",
          w.get("surveying", 0) == 0 and w.get("settled", 0) >= 1, w)
    check("e2e: after the re-survey: target kept, laser lit, ringing again",
          lv.get("target") == [0] and lv.get("laser8") == FULL and lv.get("ring") == [0], lv)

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
