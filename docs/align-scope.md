# sandheads scope (`src/align_scope.py`, `src/pt_level.py`)

A live view of ONE laser head's comparator output, its readings and live
nudges, for Sandbells' **sandheads** page (`/farm/heads/`, `align.js`).  The
page talks to the Pico directly over the `/ws` it already uses.

**Live only.**  Nudges go through `tune.Tuner`, the same RAM-only store, rules
and settings limits as the USB tune commands (`docs/serial-status.md`).
Nothing writes `settings.json`; a reboot returns to the saved values.  A drive
set here is kept across a re-survey until reboot (`Tuner.drive_map`).

**Over /ws, or over USB serial.**  With `link.ring_send` `"udp"` or `"off"`
there is no TCP server.  Then the same protocol runs over the USB data port
(`usb_cdc.data`, host `/dev/ttyACM1`): Sandbells' `ingest_serial` (the one
owner of that port) writes the page's commands as one JSON line each, and
the Pico's replies come back as lines among the heartbeat / LED lines.
`tune.SerialTune` hands any line containing `"align"` to
`Aligner.on_message("usb", text)` (`align_scope.SERIAL_CID`); `send_to("usb",
…)` goes to `SerialTune.send` only when there is no USB MIDI out; normally the
readings and acks for the USB host go out as **MIDI Control Change** (see
"MIDI CC map" below) and nothing comes back on the data port.  Reports to the USB host are slower:
`SERIAL_FRAME_MS` 500 ms (1000 ms while the tower is not quiet).  If the host
closes the port (DTR down) the scope stops at the next frame; if the host just
goes quiet, the `KEEPALIVE_MS` timeout (10 s) stops it.  Only one line is in
flight on the port at a time: SerialStatus starts no heartbeat / LED line
while a frame is part-written and the other way round, and a part-written
line is always finished before a newer one starts.

## Active head

Survey kind `head_new`, `head_old` or `head_laser` (`tune.ACTIVE_KINDS`).
`head_old` has no threshold wire: threshold nudges are refused.

### Laser test head (`head_laser`)

A production test point: a head with only its laser side built (no LM393,
no PT, no yellow LED needed), so the laser can be checked before the PT is
soldered.  Survey signature (`socket_classify.py`): laser current (at least
`LASER_PRESENT_FRAC` x `LASER_EXPECTED_MA`, 0.4 x 5.0 = 2 mA, and at most
`LASER_FAULT_MA`, 60 mA, above which it is a short: fault), Blue/White
high with either internal pull (held only by the board's 4.7 k pull-up),
Orange unloaded (`l50` >= `UNLOADED_MIN`), no switching as Orange is swept.

* The laser runs at its saved drive (NVM) or full, at the laser PWM speed;
  the page's drive - / + work as on any head; `ma` / `ma_on` as usual.
* Never a stroke or a MIDI note (`ring.LASER_ONLY`: lit, not in
  `Ring.heads`); not a stuck head.  An edge on its Blue/White is a plug
  change (`concentrator.PLUG_CHANGE_NAMES`): the head changed, re-survey.
* Refused with `laser test head: no PT side` (CC why 24): threshold, Mid,
  sweep, "Use this", "Save", chatter.  No PT reading even on the GP27
  channel.  Panel LED: green, slow blink.  The heartbeat's `chan` carries
  the survey's why with its mA.
* From laser test to a full head: fit the PT side, plug it back in.  The
  LM393 then drives Blue/White; its first edge re-surveys and the Orange
  sweep makes it `head_new`.  A full head whose comparator never switches
  across the threshold range, or whose Blue/White conductor is open, looks
  the same as laser-only and shows as a laser test: a reason to look.
* Removing `head_old` later: drop it from `socket_classify` (the
  "sense driven, Orange not used" branch: such a socket would be a fault),
  `ring.HEADS`, `channel_gate.DRIVE_OK`, `tune.ACTIVE_KINDS` /
  `NO_THRESHOLD_KINDS`, `align_scope.ACTIVE_KINDS`, `pt_level.PT_ACTIVE_KINDS`,
  `panel.LED_KIND`, `concentrator.HEAD_NAME`, `sand_status`'s head list, the
  "old head has no threshold" refusal (CC why 4), Sandbells' `align.js`
  `ACTIVE` / `NO_THRESHOLD`, and the tests that use it.

## Client -> Pico (text frames on /ws)

| frame | meaning |
|---|---|
| `{"cmd":"align","info":true}` | kinds, active heads, steps, limits, PT wire |
| `{"cmd":"align","ch":N,"scope":true}` | start the scope on head N, or keep it alive (page: every 2 s) |
| `{"cmd":"align","ch":N,"scope":false}` | stop |
| `{"cmd":"align","ch":N,"thr":1}` / `-1` | threshold target one settings step (`threshold.step`) |
| `{"cmd":"align","ch":N,"drive":1}` / `-1` | laser duty one settings step (`laser.step`) |
| `{"cmd":"align","ch":N,"drive10":1}` / `-1` | laser duty to the next whole 10 % of full drive (`tune.LASER_BIG_STEP_PCT`; 10, 20 .. 100 %, never below `laser.min_duty`); same refusals as `drive` |
| `{"cmd":"align","ch":N,"thr10":1}` / `-1` | threshold target to the next whole 10 % of full duty (`tune.THR_BIG_STEP_PCT`; 10, 20 .. 90 %), within `threshold.min_duty`..`max_duty`; same refusals as `thr` |
| `{"cmd":"align","ch":N,"laser":false}` / `true` | head N's laser off / back on (below, "Lasers off / on") |
| `{"cmd":"align","lasers":false}` / `true` | every laser off / back on (no `ch`, nothing else in the frame) |
| `{"cmd":"align","ch":N,"thr_mid":true}` | threshold target to the middle of `threshold.min_duty`..`max_duty` (32768 with the defaults; a new head is also seeded at `threshold.default_duty`, 32768) |
| `{"cmd":"align","ch":N,"sweep":true}` / `false` | start / stop the drive sweep (line-up, below); only the channel with the PT wire |
| `{"cmd":"align","ch":N,"use":[drive,thr]}` | "Use this": absolute drive and threshold duty (thr `null`: drive only), RAM only, one refusal check |
| `{"cmd":"align","ch":N,"save":M,"label":"12"}` | save head N's live drive and threshold for channel M (1-8) in NVM with the head's label |
| `{"cmd":"align","forget":M}` | forget channel M's saved values |
| `{"cmd":"align","saved":true}` | report every channel's saved values (one report a tick) |
| `{"cmd":"align","ch":N,"pwm_hz":H}` | every laser's PWM frequency to H Hz, live, RAM only (`laser.pwm_hz`; below) |
| `{"cmd":"align","ch":N,"chatter":"start"}` (`"gap_ms":G` optional) | zero and start the chatter counter on every channel (below) |
| `{"cmd":"align","ch":N,"chatter":"stop"}` / `"report"` | stop counting / not; either way head N's counts come back (ack, then a chatter report) |

Channels are 1-based.  `farm_ws._receive` hands every text frame containing
`"align"` to `Aligner.on_message(client_id, text)`, which only queues it
(`MAX_PENDING`); `Concentrator.align_task` does the work.  The page's
`sand.hello/v1` heartbeat keeps the client live as for any client.

## Lasers off / on (`tune.Tuner.laser_off` .. `lasers_on`, `ring.Ring.dark`)

The sandheads page's "All lasers OFF / ON" and each head's "Laser OFF / ON".
RAM only, like every nudge: a reboot (RUN) lights every head again.

* **Off** is never refused (but a bad channel), whatever the tower is
  doing: taking light away cannot hurt.  The laser goes to duty 0 and the
  channel is in `Ring.dark`.  A dark head gives no strokes, no MIDI and no
  tower activity (its level is not a bell: `Ring.quiet_head`,
  `Concentrator._channel`); a note sounding on it ends.  A sweep on it
  stops first (its end would put the drive back).  "All off" darkens
  every channel, empty sockets too, so the empty-socket check
  (`_watch_empty`) pulses none of them.
* **Kept off** across a re-survey and the ring restarting: `Ring.start`
  lights no dark channel.  The survey's own short classification probes
  still pulse the lasers while it runs (they are how it finds the heads).
* **On** puts back the drive the head had (`Tuner.overrides`: a live nudge
  or the NVM line-up value; else full).  Refused, as a drive change, while
  strokes are in progress (unless the tower is awake only because of stuck
  heads); "all on" is refused as a whole then.  During a survey it is only
  unmarked: the ring lights it when it starts.  Only heads and laser test
  heads are lit (never an empty, fault or trigger socket).  A head is not a
  bell for `tune.LASER_ON_SETTLE_MS` (300 ms, not measured on a head) while
  its comparator settles, then `Ring.settle` learns its rest level again.
* Drive - / + / -10 % / +10 %, "Use this" and "Save" on a dark head are
  refused with `laser is off` (CC why 7).
* Laser test heads (`head_laser`) are included in all of it.
* The heartbeat's `lasers_off` (also on the serial line) and
  `align_info.lasers_off` list the 1-based channels switched off.

## Pico -> the asking client only

Replies are queued for that one client (`farm_ws.send_to`) and written by the
poll task inside its budget; never broadcast, never kept for replay, never
written from the sense path.  If that client is lagging or replaying, a frame
is dropped (`farm_ws.align_stats`).  No `seq` field (so farm_ws never takes a
frame for a stroke).

`type:"align"`, every `FRAME_MS` (200 ms; 400 ms while the tower is not quiet):

```json
{"schema":"sand.panel/v1","type":"align","src":"sandswing","id":"sandswing-pico",
 "boot_id":"1a2b3c4d","tick_ms":35150231,
 "body":{"ch":1,"n":101,"dt":20.0,"gap":20,"bits":"f81f…","ma":4.9,"rb":23500,
         "thr":23500,"drv":65535,"pt":1.562,"pt_span":0.004,"tower":"inactive","busy":false}}
```

| field | meaning |
|---|---|
| `n`, `bits` | the sense level, one sample per sense pass, oldest first, 1 = high, MSB-first hex; an edge to held since the last pass makes that sample 0, so a break shorter than a pass still shows |
| `dt`, `gap` | mean / longest ms between samples (a held loop shows in `gap`) |
| `ma` | laser current (Tuner._measure: GP26 through the mux, minus the survey's dark level), at most every `MEASURE_MS` |
| `rb` | GP28 threshold readback held by the refresher |
| `thr`, `drv` | threshold target duty, laser duty now |
| `pt`, `pt_span` | raw PT level on the Orange/White wire, volts (mean, max-min over `PT_N` reads); `null` on every channel but the wired one |
| `mk` | the MIDI notes this head's Ring sent since the last frame that went (`midi_marks.py`), oldest first, at most `MARKS_PER_FRAME`: `[age_ms, on 1/0, note, velocity, lag_ms, went 1/0]`.  `age_ms`: how long before this frame was made the note had been handed to MIDI (the page places it by when the frame arrived, as it does the `bits`).  `lag_ms`: that moment minus the sense edge's own keypad stamp (the edge-to-MIDI delay).  `went` 0: no MIDI port took it.  Present (maybe `[]`) from firmware with marks; over /ws only (the USB CC report has none) |
| `busy` | true: `ma` is an older reading (tower not quiet, survey running, mux held).  `pt` is read every frame even then: GP27 alone, no mux, `PT_N` conversions, well under 1 ms |

MIDI marks are recorded by the Ring only after every port has been handed the
note, so recording can never delay one.  The ring holds `MARKS_N` (32) records
(about 12 bytes each, preallocated); a frame that was not sent is retried with
fresh ages, and a record the scope had not sent before it was overwritten is
counted (`MidiMarks.lost`).

`type:"align_ack"` after each command (not a keep-alive):
`{"what":"thr"|"drive"|"scope"|"bad","ch":N,"ok":bool,"why":…,"thr":…,"drv":…,"tower":…}`.
`why` is the Tuner's refusal (`not an active head (empty)`, `tower not quiet
(active): strokes in progress`, `survey running`, `old head has no
threshold`, `too fast`, `at limit`, `laser is off`, `laser current over 60 mA`,
`busy`) or the parser's.  Unsolicited `{"what":"scope","ok":false,"why":
"timeout"|"head gone"|"low memory"}` says the scope stopped itself.

`type:"align_info"`: `kinds`, `active`, `scope`, `tower`, `bench`, `step`, `limits`,
`frame_ms`, `keepalive_ms`, `pt` (`{"ch":1,"gp":27,…}` or null).

## PT level (GP27)

`pins.pt_level` = `{"gp": 27, "ch": 1}` by default (no settings change
needed); `false` turns it off.  Channel 1's Orange/White goes straight to
GP27 on the concentrator (no mux, no filter).  Heads without that wire
(heads 3 and 4 for now) leave GP27 floating; the firmware cannot tell (a pull
test is unsafe on the RP2350, erratum E9), so the page labels the reading as
real only on a head with the wire, and `pt_span` shows how noisy it is.
`tune_get` acks carry `pt` / `pt_span` too.

## Reliability rules

* Idle: one `if` per sense pass, an `align_task` wake every `IDLE_S`.
* Per sample nothing is allocated (128-slot `bytearray` + `array('I')`).
  Per frame: one short hex string and the JSON text.
* The mux is only taken while the tower is quiet (or a bench lease is held) and no survey runs, at most
  every `MEASURE_MS` (one select, then a ~4 ms GP26 burst, as tune_get).

## Bench override: "Ignore tower" (`bench_lease.py`)

Under a rotating reflector (sandtest) the tower always reads live, so every
adjustment is refused.  `{"cmd":"align","bench":true}` takes a **lease**
(`false` gives it back); the ack says `"what":"bench"` and `"bench"` is in
every frame, ack and info body (`CC_BENCH` over USB), so the page shows the
Pico's truth, not the click.

* ONE predicate decides, `Tuner.adjust_via(now, stuck_ok)`: `"quiet"` (tower
  inactive), `"stuck"` (awake only because of stuck heads; `stuck_ok=False`
  for a sweep, Save / Forget and `tune_get`, which never took it), `"bench"`
  (lease held) or `None`.  The refusals (`_refuse`, `_on_why`, `_get`,
  `sweep._abort_why`) and the scope's measurement and line-up gates all ask
  it; the lease is read nowhere else.  A survey is still refused, a sweep
  still stops when the lease lapses.
* The lease lifts only the **adjustment and measurement refusals**: threshold,
  drive, PWM, laser on / all on, "Use this", sweeps and the mA measurement.
  Stroke detection and MIDI are not touched, and the frame rate stays the
  tower's (`FRAME_BUSY_MS` / `SERIAL_FRAME_BUSY_MS`).  `Concentrator._watch_empty`
  is unchanged.
* The line-up's **Save / Forget** write NVM (a flash erase) and are let through the same way, so under the lease they can also run during strokes: a bench
  convenience, not for a tower in use.
* **Bench only.** The mA measurement takes the mux (a ~4 ms GP26 burst, then
  the hold caps need refreshing) and so now runs *during strokes*.  Do not
  leave the lease on a tower in use.
* RAM only: never in settings.json or NVM.  It rides on the scope keep-alive:
  every scope request renews it (a head switch keeps it), and it lapses by
  itself after `KEEPALIVE_MS` without one (page left, tab closed, link lost),
  when the scope stops (`_stop`: head gone, low memory, client gone) and on
  a reboot.  Taking it and its lapse are logged (`bench: tower ignored`,
  `bench: tower listened to again (why)`).  Asking for it with no scope
  running is refused (`scope not running`, CC why 25).

## Laser current

The laser current is chopped by its 1 kHz PWM, so a quick burst of reads
lands on a random part of on / off (at 25 % duty: mostly 0.2-1 mA, now and
then 17-22 mA).  `tune.Tuner._measure` discards the first read after the
select, then reads GP26 `TUNE_ADC_N` (131, prime) times spread evenly over
`TUNE_ADC_PERIODS` (4) whole PWM periods (period from the laser PWM's
frequency; at most `TUNE_BURST_MAX_MS`), paced by `time.monotonic_ns`
(1/32768 s steps on the RP2350).  The reported `ma` is the mean of the last
`TUNE_MA_BURSTS` bursts at that duty, above the survey's dark level: the
**average** current.  `ma_on` = `ma` / duty is the current while the laser
is on, comparable with the survey's full-duty reading.  The MIDI CC report
carries only `ma` (`CC_MA`); the host works out `ma_on` from `CC_MA` and
`CC_DRV` (a full report is 15 of `MAX_MSGS` 16 CCs).  The serial
heartbeat's `tune.burst_us` is the last burst's length.
* Every entry point catches everything; `MAX_ERRORS` in a boot switch the
  scope off for that boot.  Stops by itself: `KEEPALIVE_MS` without a
  request, head no longer active, the client gone, free heap under `MEM_MIN`.

## Not tested on hardware

Tested on the fakes only (`tests/test_align_scope.py`, `test_align_hw.py`,
`test_pt_level.py`, `test_farm_ws.py`).  Open: TCP load of 5 frames a second
on the real lwIP (ERR_MEM stalls are C code); real GP26 / GP27 values; what a
floating GP27 reads.

## PT level on the heartbeat (day / night drift)

The heartbeat body has `"pt": [ch, volts, spread]` read when the heartbeat is
built (`pt_level.brief`; `null` when not fitted or the wired channel is not an
active head).  It travels on the serial status line (`SERIAL_BODY_EXTRA`);
Sandbells' `ingest_serial` stores one reading every few minutes
(`HeadLevel`, see Sandbells `docs/sandheads-serial.md`).

## MIDI CC map (readings and acks to the USB host, `src/heads_cc.py`)

Commands go host -> Pico on the USB data port; readings and acks go Pico ->
host as Control Change on the USB MIDI out (one-way, as before), decoded by
Sandbells' `ingest_midi`.  All on **MIDI channel 16** (`CC_CHANNEL`; the
bells' NoteOns are on `midi.usb.channel`, 1).

| CC | bits | meaning |
|---|---|---|
| 102 `CC_HEAD` | 7 | head (channel) 1-16; **starts** a report |
| 103 `CC_FLAGS` | 7 | 1 comparator high now, 2 a low sample since the last report, 4 mA is an older reading, 8 tower quiet, 16 scope running on this head, 32 not quiet only because of stuck heads (stuck.py: thr / drive allowed), 64 comparator low = light on the PT (settings heads.pt_light "lowers", the default) |
| 118 `CC_BENCH` | 7 | frame and ack reports: 1 the bench lease ("Ignore tower", below) is held, 0 not; absent: firmware without it |
| 104 `CC_ACK_WHAT` | 7 | ack reports only: 1 thr, 2 drive, 3 scope, 4 bad, 5 thr_mid, 6 sweep, 7 sweep_end, 8 use, 9 save, 10 forget, 11 saved, 12 pwm, 13 chatter, 14 drive10, 15 laser_on, 16 laser_off, 17 lasers_on, 18 lasers_off (17 / 18 with head 0), 19 bench (head 0), 20 thr10 |
| 105 `CC_ACK_WHY` | 7 | ack reports only: 0 ok; 1 not an active head, 2 tower not quiet, 3 survey running, 4 old head has no threshold, 5 too fast, 6 at limit, 7 laser is off, 8 laser current over max_ma, 9 busy, 10 timeout, 11 head gone, 12 low memory, 13 bad command, 14 no light on the PT, 15 stopped, 16 no PT wire, 17 sweep running, 18 not saved, 19 bad label, 20 near threshold, 21 pwm out of range, 22 pwm not changed, 23 no chatter test, 24 laser test head: no PT side, 25 scope not running, 127 other |
| 107 `CC_SWEEP` | 7 | sweep point reports only: the point's index (0 = max drive) |
| 108 `CC_SLOT` | 7 | saved-values reports only: 1 saved, 0 empty (CC_HEAD is the channel) |
| 109-116 `CC_LABEL` | 7 each | saved-values reports only: the head's label, one ASCII character per CC, 0 = none |
| 117 `CC_CHATTER` | 7 | chatter reports only: 1 still counting, 0 stopped |
| 14 / 46 `CC_PWM` | 14 | every ack: the lasers' PWM frequency, 10 Hz units (`PWM_HZ_UNITS`) |
| 26 / 58 `CC_CH_TRANS` | 14 | chatter: transitions (bursts that changed the level) |
| 27 / 59 `CC_CH_CLEAN` | 14 | chatter: transitions with exactly one edge |
| 28 / 60 `CC_CH_MAX` | 14 | chatter: most edges in one transition |
| 29 / 61 `CC_CH_MEAN10` | 14 | chatter: mean edges per transition x10 (16383: no transition) |
| 30 / 62 `CC_CH_BURST` | 14 | chatter: longest transition burst, ms (first to last edge) |
| 31 / 63 `CC_CH_SPUR` | 14 | chatter: spurious edges (bursts that left the level as it was) |
| 20 / 52 `CC_THR` | 14 | threshold target duty, scaled 0..16382 (`duty = v * 65535 / 16382`) |
| 21 / 53 `CC_RB` | 14 | GP28 threshold readback, same scale |
| 22 / 54 `CC_DRV` | 14 | laser drive duty, same scale |
| 23 / 55 `CC_MA` | 14 | average laser current above dark, 0.01 mA (on-current = this / drive duty) |
| 24 / 56 `CC_PT` | 14 | PT level, mV |
| 25 / 57 `CC_PT_SPAN` | 14 | PT spread over the burst, mV |
| 106 `CC_SEQ` | 7 | report count mod 128; **ends** a report |

14-bit values are the standard MIDI pair: MSB on CC n (0-31), LSB on CC
n + 32; 16383 means "no value" (not measured, not wired).  Why 14 bits:
7-bit is 1/128 of full scale, i.e. 26 mV of PT level or about 1.3
threshold steps, too coarse to see day / night drift or one nudge; the
RP2350 ADC is 12-bit, so 14 bits lose nothing.

Frame reports: at most every 500 ms (`SERIAL_FRAME_MS`) while the tower is
quiet, every 1000 ms (`SERIAL_FRAME_BUSY_MS`) while strokes are in progress.
Always the whole report (16 messages: head, flags, bench, 6 pairs, seq; 48 USB
bytes), so the page can graph threshold, readback, drive and PT level over
time under a rotating reflector (sandtest).  While strokes are in progress
the mux is still not taken: the mA pair is the last reading and flag 4
(`FLAG_BUSY`) says so (with a bench lease, below, the mux is taken and it is a fresh reading); the PT level (GP27) and the threshold readback (GP28,
read by the refresher) are live.  The comparator trace is still only the two
flags per report over USB (the page keeps one sample per report).  Ack reports: one per command (not per keep-alive), 12
messages.  Chatter reports: 15 messages (head, CC_CHATTER, 6 pairs, seq).
All the new numbers are in MIDI's undefined ranges (14, 20-31, 102-119).

**Never in the way of a stroke:** reports are only sent while a host keeps
the scope alive (`KEEPALIVE_MS` 10 s; the page sends one every 2 s) and
stop at once when the host closes the data port; each report is built in a
preallocated buffer and written with ONE port write from `align_task`,
never from the sense path, so it cannot split or reorder a stroke's NoteOn
and stamp SysEx (asyncio is cooperative: a stroke found while a report is
being written goes out right after that one write, ~60 bytes on USB).
A report is skipped (counted) while `supervisor.runtime.usb_connected` is
False, and one the TX FIFO only partly takes is counted `short` (whole
messages only; the host drops a report without its SEQ).
Without a USB MIDI out the reports fall back to JSON lines on the data port.

## Line-up: the drive sweep and saved values (`src/sweep.py`, `src/head_store.py`)

A new head goes in channel 1 (the Orange/White PT wire on GP27).  The page's
"Find best brightness" sends `sweep:true`: the drive steps from
`laser.max_duty` down to `laser.min_duty` (2 % by default) in `sweep.points`
geometric steps (finer near the floor); at each it waits `sweep.settle_ms`,
then takes `TUNE_MA_BURSTS` GP26 bursts, one per `align_task` tick
(`SWEEP_TICK_S`, 50 ms; each burst ~4 ms), and reports one point: index,
drive, average mA, PT level and spread (CC: 12 messages; /ws:
`type:"align_sweep"`).  The drive at the start is put back at the end, on
`sweep:false`, and on any abort: tower not quiet (a stroke), survey, the beam
broken on this head (the sense pass, `Aligner.edge`), head gone, a step
raising, or `sweep.timeout_s`.  It finishes early ("near threshold", a
normal end) when the PT comes within `sweep.guard_frac` of the threshold,
so the descent does not break the beam (only when the first point shows the
PT above the threshold).  Nudges on that head are refused while it runs.
`sweep.py` is imported on the first sweep only.

"Use this" (`use`) sets the drive and threshold the page suggests, RAM only.
"Save for channel M" (`save`) writes head N's live drive and threshold with
the label into NVM for channel M; `forget` clears one.  Both are refused
unless the tower is quiet and no sweep runs: an NVM write is a flash erase +
program and the chip stalls while it runs.  Nothing else writes the NVM
store; it is never written from the stroke path.

At boot a channel's saved drive replaces FULL (`Tuner.use_saved` ->
`Ring.start`) and its saved threshold replaces `threshold.default_duty` in
the survey's seed (`seed_kinds(saved=...)`); the survey still runs and still
decides which channels are heads.

NVM layout (`head_store.py`): offset `NVM_OFFSET` 0, `NVM_SIZE` 128 reserved,
`NVM_USED_B` 110: magic `SH`, version 1, slot count 8; 8 records of flags
(saved, has threshold), drive u16, threshold u16, label 8 ASCII bytes; then
CRC-16/CCITT.  A wrong magic, version, count or CRC: every slot empty
(ignored).  `watchdog_guard` keeps its reset note in the NVM's last 4 bytes;
nothing else uses the NVM (`tests/test_lineup.py`).

## Stuck heads and PT polarity

- **Stuck head** (`stuck.py`): a channel with no clear gap of `tune.stuck_clear_ms`
  (default `ring.MIN_STROKE_GAP_MS`, 250) for `tune.stuck_after_s` (default
  `tower_watch.RINGDOWN_S`, 10) is held or flickering, not a bell.  When every
  channel keeping the tower awake is stuck, `tune` / `drive` (and "Use this")
  go through; sweep and NVM save still need a quiet tower.  Strokes are not
  suppressed; the heartbeat's `tune.stuck` lists the channels, and their
  DOUBLE console lines are hushed (`hushed` count).
- **PT polarity** (`heads.pt_light`, `pt_level.py`): `"lowers"` (default,
  head 5: reflector 0.16 V, blocked ~2 V) = more light pulls the PT down and
  the LM393 output low (held).  `"raises"` the other way.  The sweep's
  light check, its near-threshold guard, and the page's colours and
  suggestion follow it; the stroke path does not (a stroke is a held edge).

## Laser PWM speed and the chatter test (`tune.py`, `src/chatter.py`)

The open question: does a laser drive below 100 % (the laser chopped by its
PWM, full current on each pulse) give comparator chatter at the edges or in
the steady states?  The 100 nF caps on the inputs may already filter it.
Proven only by counting, on the bench, with sandtest turning a vane through
the beam (Sandbells sandheads page, "Chatter test").

- **`laser.pwm_hz`** (default: `pins.laser_pwm_hz`, else `tune.LASER_HZ` =
  50000; a settings value of 1000, the old default, also gives 50000, so
  settings.json need not be edited. Live `pwm_hz` 1000 still works).
  Live over `{"cmd":"align","ch":N,"pwm_hz":H}`, RAM only, for ALL lasers:
  the lasers sit in pairs on RP2350 PWM slices (GP8/9 .. GP14/15) and a
  slice has one frequency.  CircuitPython 10.0.3 refuses
  `variable_frequency` on a slice already in use, and `.frequency` is
  read-only without it, so `Concentrator.set_laser_hz` re-creates every
  laser PWMOut at the new frequency with its duty (the lasers are dark for
  about a millisecond).  Keypad edges stamped in the next
  `LASER_REPWM_SETTLE_MS` (20) are skipped (`blanked`), then a net change of
  level in that window goes through as an edge; nothing waits, MIDI is never
  held.  Same refusals as a drive change (tower quiet, or awake only
  because of stuck heads; no survey; `too fast`), and never during a sweep.
- **Limits** (`tune.py`): `LASER_PWM_HZ_MIN` 200 Hz (one whole period inside
  the 5 ms laser-mA burst cap), `LASER_PWM_HZ_MAX` 150 kHz (CircuitPython rp2
  above clk/65536 ~ 2.3 kHz sets TOP = clk/f - 1, so the duty has clk/f
  levels; 150 MHz / 150 kHz = 1000 levels, 0.1 %, finer than the 0.5 % fine
  nudge).  Below ~2.3 kHz the divider keeps 16-bit duty; the divider has
  1/16 steps, so 1000 Hz asked is about 990 Hz actual (CircuitPython's
  `frequency` reports the actual figure; the page shows it).  20 kHz: 7500
  levels.  The laser-mA burst covers whole PWM periods over 4 ms at any
  speed (`TUNE_ADC_SPAN_NS`).
- **Chatter counter** (`chatter.py`, loaded on the first start): fed the
  same keypad edges as the stroke path (both directions, their own stamps).
  Edges on a channel closer than `tune.chatter_gap_ms` (default 20, 1..250)
  are one burst.  Odd edges = a transition (1 = clean); even = spurious
  edges in a steady state (the level ended as it began).  Per channel:
  transitions, clean, max edges, mean x10, longest transition burst (ms),
  spurious edges.  Counters in preallocated lists; no allocation per edge.
  `start` zeroes every channel; `stop` closes any open burst; `report`
  counts finished bursts only.  RAM only.
- **What it cannot see:** keypad scans every `inputs.scan_interval_ms`
  (1 ms), so a glitch shorter than a scan is missed and a chop faster than
  the scan is aliased into fewer, slower edges.  The counts are what the
  stroke path sees, which is what matters for strokes, not what a scope on
  the LM393 output would show.  Stamps are 1 ms.

