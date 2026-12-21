"""
concentrator.py
===============
Boot program for the concentrator Pico.
code.py stays the launcher and should name this file in
settings.json -> startup.program. This file does not replace the launcher.

It owns the tower and is the root: it builds every object and hands each
one what it needs. Leaf modules never import each other's internals.

Flow
----
1. Startup: PWM slice check (tower_build), sense/laser/mux setup,
   early panel indication, loopback self-test, time sync (sntp_pico,
   if Wi-Fi and time.ntp_ips).
2. Survey lifecycle is owned by SurveyState (idle / examining /
   surveying / settled). concentrator only triggers it (boot, plug-change
   edge, or explicit) and awaits step() from the sense task.
   survey_all / measure / classify yield so the panel can update during
   assessment.
3. Panel LEDs are owned by panel_task. It reads the current phase and
   kinds and flashes from panel.LED_KIND rates. LED6 shows the colour
   tower_watch decides (via StatusSlot). The same frame goes to the strip
   and to the ws payload.
4. Ring: each time the survey settles, _sense_step (re)starts ring.Ring
   with the surveyed kinds; it holds the heads' lasers and sends MIDI.
   The watchdog (watchdog_guard, OFF by default) is armed only after
   startup, just before the steady loop, and fed only from _sense_step().
5. Steady loop (sense_task): drain the sense edges, tower, gate, await
   survey step, feed watchdog. panel_task and the ws poll task run alongside.
   Edges are stamped by keypad in the background (sense_keys.py), not by
   this loop: a late loop delays an edge's handling, never its time.

The old test-program exec (settings test.program) is gone; see RETIRE.md.
On tower-inactive the absolute head state can be re-assessed by triggering
SurveyState; ringing mode does not survey.

settings.json
-------------
  "startup": { "program": "concentrator.py" }

Pins
----
The pin list comes from pins_from_settings.load_pinmap. A/B/C, GP26,
GP21 and GP28 are claimed once by tower_build/mux_select; lasers once here,
for the whole run.  The sense inputs belong to one SenseKeys (sense_keys.py):
keypad.Keys scans them, except while a survey runs, when they are handed
over as plain inputs (the survey switches pulls and samples them).

settings.json "inputs": scan_interval_ms (1), event_queue_len (64).
"""

import time

import asyncio
import board
import neopixel
import os

try:
    import farm_log
except ImportError:
    farm_log = None


from config_loader import load_config
from ring_mode import net_off as ring_send_off

# link.ring_send picks the network modules, so settings.json is read first.
# "off" (no Wi-Fi this boot): net_none stands in for farm_ws, and farm_ws,
# its web server library, link_health, ws_bounds, status_doc and wifi are
# never imported (about 90 kB of the Pico's RAM).  "live" / "udp": as before.
cfg = load_config()
NET_OFF = ring_send_off(cfg)
if NET_OFF:
    import net_none as farm_ws
else:
    import farm_ws
from tower_watch import (
    TowerWatch,
    RINGING,
    STOOD,
    IDLE,
)
from pins_from_settings import load_pinmap
connect_wifi, start_server, send = farm_ws.connect_wifi, farm_ws.start_server, farm_ws.send
from lastline import print        # print as before, and remember the line
import lastline
from tower_build import build_from_pins
from connector_boards import DEFAULT_BOARDS
from socket_survey import SocketSurvey, survey_all
from channel_gate import ChannelGate
from threshold_refresh import refresher_from_cfg, threshold_settings
from ring import Ring, FULL, MIN_STROKE_GAP_MS, MidiVolResync
from midi_marks import MidiMarks
from midi_ports import open_outputs
from serial_status import open_serial_status
from tune import Tuner, open_serial_tune, laser_pwm_hz, TUNE_ADC_N
from pt_level import open_pt_level, brief as pt_brief
from align_scope import Aligner, SERIAL_CID
from heads_cc import open_cc
from head_store import open_store
from bell_map import open_bell_map, DEFAULT_MAP, DEFAULT_DELAYS
import panel

from board_pins import release
import watchdog_guard
from watchdog_guard import WatchdogGuard
from sand_event import Emitter, make_event
from sntp_pico import TickClock
from survey_state import SurveyState, SURVEYING, SETTLED, IDLE as SURVEY_IDLE
from mux_errors import ChannelBusy
from laser_measure import counts_to_ma
from adc_avg import avg as _avg, paced_avg
from signal_bands import FLOOR_COUNTS
from head_unplug import UnplugWatch, WATCH_NAMES, on_ma, UNPLUG_MA, UNPLUG_CONFIRM_N, UNPLUG_CONFIRM_S
from hb_slim import HB_UDP_NET
if NET_OFF:
    # no link to supervise: no LinkHealth, heartbeat datagram, radio or Pico
    # reset for the link (link_step returns at once on "off")
    LinkHealth = HeartbeatDiag = reset_decision = udp_heartbeat = None
    PICO_RESET_S = STALL_WINDOW_S = RESET_HOLD_S = None
else:
    from link_health import LinkHealth, PICO_RESET_S, STALL_WINDOW_S, RESET_HOLD_S, reset_decision
    from link_health import HeartbeatDiag, udp_heartbeat
    import report                 # /status (sand_status); "off" has no server
from sense_keys import SenseKeys, settings as sense_settings, late_drain_ms
import heap_watch                 # VM heap size: it grows into the RAM lwIP needs

# head names (HEAD_NAME values) whose sense edges are a plug change, not a stroke
PLUG_CHANGE_NAMES = ("lb", "empty", "fault", "laser")
RING_WINDOW_S = 0.4
SETTLE_S = 0.3
# survey kind -> the head names this file and sand_status already use
HEAD_NAME = {"head_new": "new", "head_old": "old", "head_laser": "laser", "loopback": "lb",
             "trigger": "trigger",
             "empty": "empty", "no_board": "empty", "fault": "fault",
             "unknown": "unknown"}

HEARTBEAT_LENGTH = 1.25

# Link health (docs/link-health.md).  Code constants, not settings.
PANEL_SCHEMA = "sand.panel/v1"   # heartbeat frames: Sandbells shows, never stores
PICO_HEARTBEAT_S = 5.0           # heartbeat (LED mimic + link + sync) to /ws
LOOP_LATE_S = 1.5               # heartbeat later than this = the loop was held (logged)
MEM_CHECK_S = 3.0                # heap tidy pass (only while the bells are quiet)
MEM_QUIET_MS = 3000              # ...no stroke for this long
MEM_LOG_EVERY = 20               # log free memory every 60 s
RESET_HOLD_LOG_S = 60.0          # a held Pico reset says so this often
LINK_CHECK_S = 2.0               # Wi-Fi supervision pass
WIFI_REJOIN_S = 30.0             # rejoin attempts while the tower is quiet
WIFI_REJOIN_RINGING_S = 120.0    # ...and while ringing (a join blocks sensing)
WIFI_JOIN_TIMEOUT_S = 10         # per network in the list
SERVER_RETRY_S = 10.0           # Wi-Fi is up but the server is not: try to start it this often
LINK_DEAD_S = 45.0               # Wi-Fi "up" but no client heard: radio reset
GATEWAY_CHECK_S = 30.0           # ping the Wi-Fi gateway (tower quiet only)
GATEWAY_FAIL_N = 4               # this many misses in a row (after one hit): radio reset

# Trigger plug (test switch, docs/trigger-plug.md).  Code constants.
# Stroke on the first low sample after the switch has been seen open for
# TRIGGER_REARM_MS (release bounce cannot re-fire; press bounce is ignored
# because the channel is disarmed until a clean release).
TRIGGER_REARM_MS = 50            # open this long before the next press counts
TRIGGER_MIN_GAP_MS = 150         # and never two test strokes closer than this
TRIGGER_STUCK_MS = 10000         # held this long (tower quiet): resurvey once
TRIGGER_BODY = {"test": True, "src": "trigger"}

# poll_sense: drain rounds per pass.  Handling an edge can send (and pump
# more edges in); a second round takes those now.  The bound keeps a stuck
# input from holding the loop.
DRAIN_ROUNDS = 2

# Survey "why" (docs/survey-why.md).  Code constants.
WHY_HB_CHARS = 80            # heartbeat: first why line, cut to this length
WHY_HB_KINDS = ("fault", "trigger", "unknown", "head_laser")   # ...and only for these
                             # kinds (a laser test's why carries its survey mA)
WHY_LINES_MAX = 3            # /status + events: at most this many why lines

# empty-socket check (_watch_empty): tower inactive + survey idle only
EMPTY_CHECK_S = 1.0          # gap between checks
EMPTY_SETTLE_S = 0.02        # laser on -> read the sense ADC
# after a laser PWM change (set_laser_hz): the comparators settle in this
# (the same laser-on settle as above); edges stamped before are skipped
LASER_REPWM_SETTLE_MS = int(EMPTY_SETTLE_S * 1000)
EMPTY_HEAD_MA = 5.0          # laser current that means a head is now fitted
# a head unplugged while running: head_unplug.py (UNPLUG_MA, the confirm rule)

cfg.banner()                     # cfg: read at the top (link.ring_send picks the imports)

def short_why(w, n=WHY_HB_CHARS):
    """Cut a why line to n chars, keeping its trailing "(measurements)"."""
    if len(w) <= n:
        return w
    k = w.rfind(" (")
    tail = w[k:] if k > 0 and w.endswith(")") and len(w) - k < n // 2 else ""
    return w[:n - len(tail) - 3].rstrip() + "..." + tail


WIFI_ROUNDS = 6          # passes over wifi.networks at boot before giving up
WIFI_RETRY_S = 10        # pause between passes (hotspot may still be starting)


def setup_net(rounds=WIFI_ROUNDS):
    for rnd in range(rounds):
        if connect_wifi(cfg):
            break
        if rnd < rounds - 1:
            emit("WiFi pass %d/%d failed – retry in %d s" % (rnd + 1, rounds, WIFI_RETRY_S))
            time.sleep(WIFI_RETRY_S)
    else:
        emit("No WiFi – lineup still runs")
        return None
    import wifi
    for _ in range(20):
        ip = wifi.radio.ipv4_address
        if ip is not None:
            break
        time.sleep(0.25)
    print("IP", ip)
    if ip is None:
        emit("No IP – server not started")
        return None
    return ip


def setup_sntp(ip):
    """SntpClock on the GPS servers by IP (spec T4), or None."""
    t = cfg.get("time", {}) or {}
    import wifi                          # here, not at the top: never on "off"
    from time_servers import candidates
    ips = candidates(t.get("ntp_ips"), ip, wifi.radio.ipv4_subnet, log=emit)
    if ip is None or not ips:
        emit("No time sync (no IP or no time.ntp_ips)")
        return None
    import socketpool
    from sntp_pico import SntpClock
    opts = dict((k, t[k]) for k in ("interval_s", "burst", "max_slew_ppm",
                                    "step_ms", "ring_sample", "timeout_s",
                                    "stale_after") if k in t)
    return SntpClock(socketpool.SocketPool(wifi.radio), ips, **opts)



if farm_log:
    farm_log.start(cfg)

def _net_ringing():
    f = getattr(farm_ws, "net_ringing", None)
    return bool(f()) if f is not None else False


def _net_off():
    f = getattr(farm_ws, "net_off", None)
    return bool(f()) if f is not None else False


def _net_udp():
    f = getattr(farm_ws, "net_udp", None)
    return bool(f()) if f is not None else False


def _collect_brief():
    """gc.collect() now (quiet: the rejoin only runs when not ringing), so
    garbage is gone before the rejoin's DHCP / ARP need lwIP RAM; the VM
    heap's size after, for the log line."""
    try:
        import gc
        gc.collect()
        total, free = heap_watch.sample()
        return "%d kB VM free, VM heap %d kB" % (free // 1024, total // 1024)
    except (ImportError, AttributeError):
        return "no gc"


def _ack_call(name, *a):
    """farm_ws back-chat call; None if this farm_ws has none (stubs)."""
    f = getattr(farm_ws, name, None)
    return f(*a) if f is not None else None


def _udp_last_b(doc):
    """Diag: the size of the datagram udp_send last made (the heartbeat's)."""
    return farm_ws.stats.get("udp_last_b", -1)


def _net_rejoins():
    f = getattr(farm_ws, "net_rejoins", None)
    return bool(f()) if f is not None else True


def emit(msg):
    print(msg)
    if farm_log:   
        farm_log.write(msg)
        
async def ws_poll_task(guard=None, app=None):
    while True:
        if app is not None:
            app.pump_edges()                 # farm_ws.poll() can block for a while
        try:
            farm_ws.poll()
        except MemoryError as e:             # an event in the model, not the end of the task
            farm_ws.memory_low("poll", e)
        if app is not None:
            app.pump_edges()
        if app is not None:
            app.flush_link_notes()
        if guard is not None:
            guard.checkin("ws_poll")       # a hung ws task stops the feeding
        await asyncio.sleep(0.05)

def _build_id():
    """Git hash this code was deployed from (tools/deploy.sh writes build_info.py)."""
    try:
        import build_info
        return build_info.GIT
    except (ImportError, AttributeError):
        return None


class Concentrator:
    def __init__(self, cfg):
        self.cfg = cfg
        # first: record why we booted (reset_reason/run_reason); never armed here
        self.guard = WatchdogGuard(cfg.get("watchdog", {}) or {})
        emit("boot reset=%s run=%s" % (self.guard.last_reset, self.guard.run_reason))
        self.pinmap = load_pinmap(cfg)
        self.sense_gps = self.pinmap["sense_gp"]
        
        self.link_health = None if NET_OFF else LinkHealth()   # "off": no link to supervise
        self._reset_wanted_at = None     # LinkHealth asked for a Pico reset (held: strokes)
        self._reset_said = None
        if NET_OFF:
            self.reset_hold_s = None     # "off": never a Pico reset for the link
        else:
            self.reset_hold_s = max(0.0, cfg.get_float("link.reset_hold_s", RESET_HOLD_S)) \
                if hasattr(cfg, "get_float") else RESET_HOLD_S
        
        self.n = len(self.sense_gps)          # set n first
        self.link = "no_wifi"
        self.wifi_up = False             # set by start_app; link_task follows it
        self.wifi_lost = 0               # times the Wi-Fi link was lost
        self.rejoins = 0                 # successful rejoins after a loss
        self.radio_resets = 0
        self._dead_handled = False       # one radio reset per silent spell
        self._gw_at = 0.0                # gateway ping state (link_step)
        self._gw_fail = 0
        self._gw_ms = None
        self._gw_since = None
        self._gw_seen = False            # a ping has worked since boot: rule applies
        self.boot_at = time.monotonic()
        self.hb_seq = 0                  # heartbeat counter (not the event seq)
        self._frame_args = None
        self.sntp = None
        
        self._empty_check = 0        # last _watch_empty run (monotonic s)
            
        self.ticks = TickClock()
        self.events = Emitter(src="sandswing",
                              device_id=cfg.get("device", {}).get("name", "concentrator"),
                              boot_id=os.urandom(4).hex(),
                              ticks=self.ticks)

                                        # set by main() if time sync is up
        self._setup_sense()          # now claim the sense pins for the rest of the run
        self._setup_strip()
        
        self._setup_tower()
        self._setup_mux()            # one A/B/C owner; PWM slice check first
        self._setup_lasers()
        self.gate = ChannelGate(self.n)
        self.survey = SocketSurvey(self.mux)

        self.survey_state = SurveyState(
            n_channels=self.n,
            survey_fn=self._survey,
            paint_fn=lambda kinds, beat: self._paint_kinds(kinds, beat),
        )
        self.survey_state.trigger("boot")
        
        self.thr_settings = threshold_settings(cfg)
        self.refresher = refresher_from_cfg(self.mux, self.bells,
                                            self.pinmap["raw"].get("threshold_mux") or {},
                                            gate=self.gate, cfg=cfg)
        # a head pulled out while running (head_unplug.py): new heads are read
        # inside the refresher's own select of them (their hold cap at its own
        # target); old / laser test heads in _watch_heads
        self.unplug = UnplugWatch(self.n)
        self._unplugged = []         # (ch, mA) confirmed in the refresher, acted on in the loop
        self.refresher.on_held = self._unplug_held
        # a re-survey (head put back, plug change) measures with the running
        # heads' targets still set: the refresher keeps off GP21 meanwhile
        self.refresher.hold_fn = self._survey_owns_threshold
        # USB and (optional) 5-pin MIDI: each port has its own notes/channel/SysEx
        outs = open_outputs(cfg, self.ticks.now, neopixel_gp=self.pinmap.get("neopixel_gp"))
        self.ring = Ring(self.inputs, self.lasers, outputs=outs,
                         clock_ms=self.ticks.now, marks=MidiMarks())
        # the heartbeat as JSON lines on the USB data port (no Wi-Fi needed);
        # None: off, or no data port.  Not counted as a heartbeat (hb_seq).
        # LED echo (serial_status.leds): _paint hands it every frame's key
        self.serial_status = open_serial_status(
            cfg, lambda: self.heartbeat_doc(count=False), render=self._led_render,
            log=emit)
        # live threshold / laser-duty commands on the same data port (RAM only)
        self.tune = Tuner(self, cfg, clock_ms=self.ticks.now)
        # line-up values saved per channel in NVM (head_store.py): read once
        # here, written only by the sandheads page's explicit save / forget
        self.head_store = open_store(log=emit)
        self.tune.use_saved(self.head_store)
        # channel->bell map and per-channel MIDI delay_ms in NVM (bell_map.py)
        self.bell_map = open_bell_map(log=emit)
        if self.bell_map is not None:
            self.ring.set_bell_map(self.bell_map.bell_map, self.bell_map.delay_ms)
        # Zynthian sound kept in NVM (bell_map.py v2): apply the saved volume /
        # mute, then send both CCs once now and again on the resync schedule
        # (ring.MidiVolResync, stepped by serial_status_task) for a Zynthian
        # that boots later than the Pico
        if self.bell_map is not None:
            self.ring.midi_volume = self.bell_map.midi_vol
            self.ring.midi_muted = self.bell_map.midi_mute
        self.ring.set_midi_vol(force=True)
        self.midi_vol_resync = MidiVolResync(self.ring, self.ring.clock_ms())
        port = self.serial_status.port if self.serial_status is not None else None
        if port is None:
            try:
                import usb_cdc
                port = usb_cdc.data
            except (ImportError, AttributeError):
                port = None
        self.serial_tune = open_serial_tune(port, self.tune)
        # channel 1's Orange/White PT level on GP27 (pins.pt_level; no mux)
        self.pt_level = open_pt_level(cfg, self.mux.pins, self.n, log=emit)
        self._setup_align()
        
        # early boot indication — before the long self-test
        self.kinds = {i: "examining" for i in range(min(4, self.n))}
        self._paint_kinds(self.kinds, True)

        self.selftest = self.survey.run(self._populated())   # startup only
        
        print("selftest ok=%s" % self.selftest["ok"])
        
        st = self.selftest
        for ch, tests in st["channels"].items():
            for name, t in tests.items():
                if not t.get("ok"):
                    print("   ch %d %s" % (ch + 1, name), t)
        if not st["dac"].get("ok"):
            print("   dac", st["dac"])
        
        self.sense.to_keys()         # self-test done: keypad stamps the edges from here
        self.sense.drain()           # levels now are the starting state, not edges
        self._init_edge_state()
        
        self.head = ["unknown"] * self.n
        self.kinds = {}
        self.fitted = set()
        # the ring starts when the boot survey settles (_sense_step)

    def _setup_align(self):
        """The sandheads page's scope (docs/align-scope.md): idle until a
        page asks, over /ws or (ring_send "off": no Wi-Fi) as lines on the
        USB data port relayed by Sandbells' ingest_serial.  Whatever goes
        wrong here, the tower runs on."""
        self.align = None
        try:
            mem_free = None
            try:
                import gc
                mem_free = gc.mem_free
            except (ImportError, AttributeError):
                pass
            ws_send = getattr(farm_ws, "send_to", None)
            hook = getattr(farm_ws, "set_rx_hook", None)
            st = getattr(self, "serial_tune", None)
            if (ws_send is None or hook is None) and st is None:
                return

            def send_to(cid, obj):
                if cid == SERIAL_CID:
                    return st.send(obj) if st is not None else None
                return ws_send(cid, obj) if ws_send is not None else None
            # the USB host's readings / acks: MIDI CC on the USB MIDI out
            # (heads_cc.py); commands still come in on the data port
            cc = open_cc(self.ring.outputs, log=emit) if st is not None else None
            self.align = Aligner(
                self, send_to, self.ticks.now,
                (self.events.src, self.events.device_id, self.events.boot_id),
                mem_free=mem_free, log=emit, survey_idle=SURVEY_IDLE,
                cc=cc, cc_alive=st._connected if st is not None else None)
            if hook is not None and ws_send is not None:
                hook(self.align.on_message)
            if st is not None:
                al = self.align
                st.align_rx = lambda text: al.on_message(SERIAL_CID, text)
                ss = getattr(self, "serial_status", None)
                st.other_busy = ss.busy if ss is not None else None
        except Exception as e:
            self.align = None
            emit("align scope off: %r" % e)

    def _setup_sense(self):
        self.sense_gps = self.pinmap["sense_gp"]
        scan_ms, queue_len = sense_settings(self.cfg)
        # plain inputs (pull-up) until the boot self-test is done, then keypad
        self.sense = SenseKeys(self.sense_gps, scan_ms, queue_len, log=emit,
                               late_ms=late_drain_ms(self.cfg))
        self.inputs = self.sense.pins        # stable stand-ins (bells, Ring)
        self.n = len(self.sense_gps)

    async def _survey(self):
        """survey_fn: the survey switches pulls and samples the sense pins
        itself, so it holds them as plain inputs while it runs.  Edges seen
        before the hand-over stay queued; a level that changed meanwhile is
        reported as an (unstamped) edge when keypad takes them back."""
        self.sense.to_pins()
        try:
            return await survey_all(self.survey, self.bells, self.gate, self._boards())
        finally:
            self.sense.to_keys()

    def pump_edges(self):
        """Empty keypad's queue into SenseKeys (before and after a blocking
        call) so it cannot overflow while the loop is held."""
        sense = getattr(self, "sense", None)
        if sense is not None:
            sense.pump()

    def _setup_strip(self):
        # TODO(hardware): pixel_order. The old colour comments ((4,0,0)
        # "green") suggest the strip is RGB while neopixel assumes GRB.
        self.strip = neopixel.NeoPixel(
            getattr(board, "GP%d" % self.pinmap["neopixel_gp"]),
            panel.PANEL_N,
            brightness=0.3,
            auto_write=False,
            pixel_order=neopixel.RGB,
        )
        self.strip.fill((0, 0, 0))
        self.strip.show()

    def _setup_tower(self):
        self.status_slot = panel.StatusSlot()     # LED6 colour, via panel
        self.tower = TowerWatch(self.n, status_pixel=self.status_slot)

    def _setup_mux(self):
        # self.mux is the 4051 select Tower (self.tower stays tower_watch).
        self.mux, self.bells = build_from_pins(self.pinmap["raw"])
        for w in self.mux.warnings:
            emit("pins: " + w)
        drive = self.bells[0].drive if self.bells else None
        self.thr_pwm = drive.pwm if drive else None      # GP21, threshold_mux.pwm_hz

    def _setup_lasers(self):
        pins = self.mux.pins
        # laser.pwm_hz (else pins.laser_pwm_hz, else tune.LASER_HZ); a settings
        # 1000 is the old default and gives tune.LASER_HZ too; live: set_laser_hz
        self.laser_hz = laser_pwm_hz(self.cfg)
        self.lasers = [pins.pwm_out(gp, frequency=self.laser_hz, duty_cycle=0)
                       for gp in self.pinmap["laser_gp"]]
        emit("laser PWM %s Hz (asked %d), threshold PWM %s Hz" % (
            self.lasers[0].frequency if self.lasers else "-", self.laser_hz,
            getattr(self.thr_pwm, "frequency", "-")))
        for b in self.bells:
            b.laser = self.lasers[b.index]
            b.sense_pin = self.inputs[b.index]

    def set_laser_hz(self, hz):
        """Every laser's PWM frequency, live (tune.Tuner.set_pwm, RAM only).
        The lasers share RP2350 PWM slices in pairs and a slice has one
        frequency (CircuitPython refuses variable_frequency on a shared
        slice), so each PWMOut is re-created at hz with its duty: the lasers
        are dark for about a millisecond.  Edges stamped in the next
        LASER_REPWM_SETTLE_MS are not edges (poll_sense skips them, then
        passes on any net change of level).  Tuner._refuse lets this
        through only while the tower is quiet or awake only because of stuck
        heads.  Nothing waits here.  -> None, or why not."""
        from pwm_slices import check_pwm_slices, pwm_pins_from_cfg
        from mux_errors import PwmSliceError
        old = self.laser_hz
        raw = dict(self.pinmap["raw"])
        raw["laser_pwm"] = self.pinmap["laser_gp"]
        raw["laser_pwm_hz"] = hz
        try:
            check_pwm_slices(pwm_pins_from_cfg(raw))
        except PwmSliceError:
            return "pwm slice clash"
        self.poll_sense()                    # real edges first, as normal
        pins = self.mux.pins
        duties = [int(l.duty_cycle) for l in self.lasers]

        def rebuild(f):
            release(self.lasers)
            self.lasers[:] = [pins.pwm_out(gp, frequency=f, duty_cycle=d)
                              for gp, d in zip(self.pinmap["laser_gp"], duties)]
        why = None
        try:
            rebuild(hz)
            self.laser_hz = hz
        except Exception as e:
            why = repr(e)[:WHY_HB_CHARS]
            rebuild(old)                     # never leave the heads dark
        for b in self.bells:
            b.laser = self.lasers[b.index]   # Ring holds the same list (changed in place)
        self._blank_end = self.ticks.now() + LASER_REPWM_SETTLE_MS
        emit("laser PWM %s Hz (asked %d)%s" % (
            self.lasers[0].frequency if self.lasers else "-", hz,
            "" if why is None else ": " + why))
        return why

    def _unblank(self):
        """The settle after set_laser_hz is over: a level that differs from
        the one last handled changed for real (a net change); pass it on."""
        self._blank_end = None
        now = time.monotonic()
        for i in range(self.n):
            held = self.sense.held[i]
            if held != self._prev_held[i]:
                self.ring.edge(i, held, self.ticks.now())
                self._channel(i, held, now)

    def _boards(self):
        return self.pinmap["raw"].get("connector_boards") or DEFAULT_BOARDS

    def _populated(self):
        boards = self._boards()
        on = [c for bd in boards if bd.get("present") is not False for c in bd["channels"]]
        return [b for b in self.bells if b.index in on]

    async def _start_ring(self, kinds):
        """Settle, then ring the surveyed heads.
        TODO(spec C4): settle from measured delays."""
        await asyncio.sleep(SETTLE_S)
        # live laser-duty overrides (tune.py) kept across a re-survey this boot
        self.ring.start(kinds, duty=self.tune.drive_map())

    def _init_edge_state(self):
        self.last_false = [None] * self.n
        self.edge_at = [None] * self.n
        self.stroke_ms = [None] * self.n     # tick ms of the last accepted stroke
        self.stroke_n = [0] * self.n         # accepted strokes this boot (status page)
        self._prev_held = list(self.sense.held)   # level as of the edges handled
        self._blank_end = None           # set_laser_hz: skip edges stamped before this
        self.blanked = 0                 # edges skipped so (the lasers' dark spell)
        self.trig_armed = [False] * self.n   # trigger plug: next press counts
        self.trig_open_ms = [None] * self.n  # tick ms the switch was seen open
        self.trig_low_ms = [None] * self.n   # tick ms the press began
        self.trig_stuck = [False] * self.n
        self.trig_sounding = [False] * self.n   # trigger plug: its MIDI note is on
        self.trig_presses = [0] * self.n
        # survey result per channel: kind, why, and for a fault what latched it
        self.chan = [{"kind": "unknown", "why": [], "latched": None}
                     for _ in range(self.n)]
        self.frame = panel.panel_frame({}, self.link)
        
    def status_payload(self, parts=True):
        """parts=False (farm_ws: deltas and Sandbells' first full document,
        which never show them): only the watchdog part, for last_reset."""
        import report                      # loaded at the top unless "off" (no /status)
        import wifi
        if parts:
            parts = {"mux": report.part(self.mux), "gate": report.part(self.gate),
                     "refresh": report.part(self.refresher),
                     "ring": report.part(self.ring),
                     "sync": report.part(self.sntp, "boot_record"),
                     "watchdog": report.part(self.guard),
                     "link": self.link_status(),
                     "survey": self.survey_status()}
        else:
            parts = {"watchdog": report.part(self.guard)}
        return report.build({
            "id": self.cfg.get("device", {}).get("name"),
            "name": self.cfg.get("device", {}).get("name"),
            "family": self.cfg.get("device", {}).get("family"),
            "role": self.cfg.get("device", {}).get("role"),
            "location": self.cfg.get("device", {}).get("location"),
            "ip": str(wifi.radio.ipv4_address),
            "ssid": farm_ws.wifi_ssid() or self.cfg.get("wifi", {}).get("ssid"),
            "heads": list(self.head),
            "tower": self.tower.tower,          # "active" | "ringing_down" | "inactive"
            "ts": time.time(),                 # TODO(spec T13): utc_ms from sntp
            "more": self._safe_more(),
        }, parts, panel.payload(self.frame))

    def _safe_more(self):
        """The extras are only for looking at: never let them break /status."""
        try:
            return self.status_more()
        except Exception as e:
            emit("status_more: %r" % e)
            return {}

    def status_more(self):
        """Extra facts for the farm page's left-hand panels (sand_status
        .from_concentrator): signal, link drops, time, per-channel strokes,
        uptime, memory.  Same sources as the heartbeat; all plain values."""
        sn = self.sntp
        now_ms = self.ticks.now()
        link = self.link_status()
        t = {"state": "unsynced"}
        if sn is not None:
            t = {"state": sn.state(), "srv": getattr(sn, "server", None),
                 "stratum": getattr(sn, "stratum", None),
                 "peer": getattr(sn, "peer", None),
                 "last": getattr(sn, "last", None)}
            lg = getattr(sn, "last_good", None)
            if lg is not None:
                t["age_s"] = int((now_ms - lg) / 1000)
        chans = []
        for i, c in enumerate(self.chan):
            last = self.stroke_ms[i] if i < len(self.stroke_ms) else None
            chans.append({"kind": c["kind"],
                          "why": c["why"][0] if c["why"] else None,
                          "n": self.stroke_n[i],
                          "ago_s": None if last is None else int((now_ms - last) / 1000)})
        more = {"rssi": farm_ws.wifi_rssi(), "link": link, "time": t,
                "sense": self.sense.status(),
                "chans": chans, "uptime_s": int(time.monotonic() - self.boot_at),
                "last_reset": self.guard.last_reset, "watchdog": self.guard.armed,
                "boot_id": self.events.boot_id, "seq": self.events.seq,
                "build": _build_id(), "last_line": lastline.get()}
        try:
            import gc
            # free memory straight after the last quiet collection, as the log
            # prints it; a live reading counts garbage not yet collected and
            # looks like a leak (73 kB on the page against 126 kB in the log)
            more["mem_free"] = getattr(self, "mem_free_gc", None) or gc.mem_free()
            more["heap"] = heap_watch.status()
        except (ImportError, AttributeError):
            pass
        return more


    def gps_day(self):
        """Call when the GPS clock head announces the day boundary."""
        self.tower.gps_tick()

    def poll_sense(self):
        """Active-low sense, pull-up. A falling edge opens a ring window.
        A return held with no edge is STOOD, not an edge.
        Every keypad edge goes through _channel and the Ring in the order it
        happened, carrying its own stamp; then one pass per channel at its
        current level (ring window, STOOD, trigger timers, tower report).
        """
        now = time.monotonic()
        al = getattr(self, "align", None)        # the sandheads scope, when one runs
        if al is not None and al.ch is None and al.sweep is None:
            al = None
        be = getattr(self, "_blank_end", None)  # None but just after a laser PWM change
        for _ in range(DRAIN_ROUNDS):
            edges = self.sense.drain()
            if not edges:
                break
            for i, held, raw in edges:
                if be is not None and (raw is None or self._edge_ms(raw) < be):
                    self.blanked += 1           # the lasers' dark spell (set_laser_hz)
                    continue
                # MIDI first: the note must never wait behind the stroke's
                # network send in _channel (a live send can sit 10 s in
                # lwIP's ERR_MEM loop: docs/link-health.md "Ringing mode")
                self.ring.edge(i, held, self._edge_ms(raw))
                self._channel(i, held, now, raw)
                if al is not None:
                    al.edge(i, held)      # one compare; after MIDI and the stroke
        if be is not None and self.ticks.now() >= be:
            self._unblank()
        self.ring.settle()                # a relit head's rest level, once it has settled
        for i in range(self.n):
            self._channel(i, self._prev_held[i], now)
        if al is not None:
            al.sample()                   # scoped head's level (never raises)
        self.ring.clock()             # MIDI stamp clock when quiet (cheap when not due)

    def _edge_ms(self, raw):
        """Extended tick ms of an edge: its keypad stamp (supervisor.ticks_ms,
        wraps at 2**29) through TickClock.extend, or now if it has none."""
        return self.ticks.now() if raw is None else self.ticks.extend(raw)

    def _paint_kinds(self, kinds, beat_on):
        self.kinds = kinds
        self.head = [HEAD_NAME.get(kinds.get(i, "unknown"), "unknown")
                     for i in range(self.n)]
        self._paint(beat_on)


    def _paint(self, beat_on):
        tripped = self.ring.tripped()
        kinds = dict((c, "response" if (c in tripped or self._trigger_down(c))
                      else self.kinds.get(c, "unknown"))
                     for c in range(4))
        
        
        activity = {"active": "ringing", "ringing_down": "ringing_down"}.get(
            self.tower.tower, "heartbeat")
        
        if activity == "heartbeat":
            st = self.sntp.state() if self.sntp is not None else "unsynced"
            if st == "stale":
                activity = "heartbeat_holdover"   # amber: still stamping utc
            elif st != "synced":
                activity = "heartbeat_nosync"     # red: no utc at all
        
        right = None if self.tower.tower == "inactive" else self.status_slot.colour
        
        if activity == "heartbeat" and self.guard.panel_state():
            # last boot was a watchdog reset: LED6 blinks magenta with the
            # heartbeat until acknowledged or a clean day (watchdog.ack_after_s)
            activity, right = "watchdog_reset", (None if beat_on else (0, 0, 0))
        self.frame = panel.panel_frame(kinds, self.link, activity, beat_on,
                                       right=right)
        self._frame_args = (kinds, self.link, activity, right)
        panel.paint(self.strip, self.frame)
        ss = getattr(self, "serial_status", None)
        if ss is not None and ss.leds is not None:
            ss.leds.painted(self._frame_args)     # a compare; the line is built in its task
        
    def _channel(self, i, held, now, raw=None):
        """held: the level after this edge (or the current level, no edge).
        raw: the edge's keypad stamp; None = no stamp (use now)."""
        prev = self._prev_held[i]
        became = held and not prev
        released = (not held) and prev
        self._prev_held[i] = held

        # plug-change → ask SurveyState (only on a real edge, only for non-head
        # channels).  A laser test head (laser side only) has nothing driving
        # Blue/White, so an edge there means the head changed (its PT side is
        # now fitted): re-survey; it is never a stroke or a stuck head.
        if (became or released) and self.head[i] in PLUG_CHANGE_NAMES:
            self.survey_state.trigger("plug", channel=i)
            print("%.3f ch %d plug change" % (time.monotonic(), i + 1))
            self.tower.report(i, IDLE, False)
            return IDLE, held
    
        # a head whose laser the user switched off, or switched back on and
        # still settling (ring.Ring.dark / settling): its level is not a bell
        if self.ring.quiet_head(i):
            self.tower.report(i, IDLE, False)
            return IDLE, held

        # stuck heads (stuck.py): every edge, stamped, so the tune gate can tell
        # a head sitting on its threshold from a ringing bell
        tn = getattr(self, "tune", None)
        sw = getattr(tn, "stuck", None)
        if sw is not None and (became or released):
            t_e = self._edge_ms(raw)
            sw.edge(i, held, t_e)
            cw = getattr(tn, "chatter", None)   # the chatter test (chatter.py): counters only
            if cw is not None and cw.on:
                cw.edge(i, t_e)
        stroke = False
        if self.head[i] == "trigger":
            stroke = self._trigger_edge(i, held, now, self._edge_ms(raw))
            self._trigger_note(i, held, stroke)
        elif became and self.last_false[i] is not None:
            self.edge_at[i] = now
            t_ms, last = self._edge_ms(raw), self.stroke_ms[i]
            if last is not None and t_ms - last < MIN_STROKE_GAP_MS:
                if sw is not None and sw.flagged[i]:
                    sw.hushed += 1               # a stuck head: no console flood
                else:
                    print("%.3f ch %d DOUBLE %dms (ignored)" % (now, i + 1, t_ms - last))
            else:
                self.stroke_ms[i] = t_ms
                self.stroke_n[i] += 1
                stroke = True
                print("%.3f ch %d EDGE" % (now, i + 1))

        if not held:
            self.last_false[i] = now
            if self.tower.test_mark[i]:
                self.tower.clear_test(i)
        if self.edge_at[i] is not None and (now - self.edge_at[i]) < RING_WINDOW_S:
            kind = RINGING
        elif held:
            kind = STOOD
        else:
            kind = IDLE
        if became:
            print("%.3f ch %d HELD kind=%s" % (now, i + 1, kind))
        elif released:
            print("%.3f ch %d CLEAR" % (now, i + 1))
        if held and i not in self.fitted:
            self.fitted.add(i)
            self.tower.set_fitted(i, True)
            print("%.3f ch %d fitted" % (now, i + 1))
        self.tower.report(i, kind, held)
        if stroke:
            # the tower (and so the time session) wakes on this stroke:
            # switch to ringing first so the stroke carries the new session
            self._sync_ringing()
            body = {"ch": i + 1}
            if self.head[i] == "trigger":
                body.update(TRIGGER_BODY)        # labelled, never hidden
            self.sense.pump()                    # the send can block: keep edges flowing
            send(self.events.make(self.sntp, "stroke", body, raw_tick=raw))
            self.sense.pump()
        return kind, held

    # ---- survey why ---------------------------------------------------------
    def _survey_settled(self, results, kinds):
        """One console line per channel, and a stored "channel" event for
        each channel whose kind changed (prev_kind, why)."""
        results = results or {}
        for i in range(self.n):
            r = results.get(i) or {}
            kind = kinds.get(i, r.get("kind", "unknown"))
            why = [str(w) for w in (r.get("why") or [])][:WHY_LINES_MAX]
            self._chan_result(i, kind, why)

    def _chan_result(self, i, kind, why):
        """One channel's kind and why: its console line, and a stored
        "channel" event when the kind changed (a survey, or a head unplugged)."""
        c = self.chan[i]
        prev = c["kind"]
        changed = kind != prev
        emit("ch %d %s: %s%s" % (i + 1, kind, "; ".join(why) or "-",
                                 (" (was %s)" % prev) if changed else ""))
        c["kind"], c["why"] = kind, why
        if not changed:
            return
        ev = {}
        try:                                 # never let a report stop the ring
            ev = self.events.make(self.sntp, "channel",
                                  {"ch": i + 1, "kind": kind,
                                   "prev_kind": prev, "why": why})
            send(ev)
        except Exception as e:
            emit("channel event ch %d: %r" % (i + 1, e))
        if kind == "fault":
            c["latched"] = {"why": why, "seq": ev.get("seq"),
                            "uptime_s": int(time.monotonic() - self.boot_at),
                            "utc_ms": ev.get("utc_ms")}
        else:
            c["latched"] = None

    def survey_status(self):
        """/status parts.survey: kind + why per channel, and for a fault the
        why, event seq and time that latched it."""
        return {"phase": self.survey_state.phase,
                "channels": [dict(ch=i + 1, **c) for i, c in enumerate(self.chan)]}

    def chan_brief(self):
        """Heartbeat: [kind, short why or None] per channel (why only for
        fault / trigger / unknown, first line, WHY_HB_CHARS max)."""
        out = []
        for c in self.chan:
            w = None
            if c["kind"] in WHY_HB_KINDS and c["why"]:
                w = short_why(c["why"][0])
            out.append([c["kind"], w])
        return out

    def _trigger_down(self, i):
        prev = getattr(self, "_prev_held", None)     # not yet at early boot
        return (prev is not None and i < self.n
                and self.head[i] == "trigger" and prev[i])

    def _trigger_note(self, i, held, stroke):
        """Trigger plug MIDI: NoteOn with a counted press, NoteOff on the
        release after it.  Sent before the stroke goes to the network, so a
        slow send never delays the note."""
        if stroke and not self.trig_sounding[i]:
            self.trig_sounding[i] = True
            self.ring.note(i, True, self.stroke_ms[i])   # the press's own stamp
        elif (not held) and self.trig_sounding[i]:
            self.trig_sounding[i] = False
            self.ring.note(i, False)

    def _trigger_edge(self, i, held, now, t):
        """Trigger plug: True when this sample is a counted press.
        t: extended tick ms of the edge (its keypad stamp) or of now."""
        opened = self.trig_open_ms[i]
        if opened is not None and t < opened:
            opened = self.trig_open_ms[i] = t        # clock replaced: start again
        if not held:
            self.trig_low_ms[i] = None
            self.trig_stuck[i] = False
            if opened is None:
                self.trig_open_ms[i] = t
            elif t - opened >= TRIGGER_REARM_MS:
                self.trig_armed[i] = True
            return False
        if opened is not None and t - opened >= TRIGGER_REARM_MS:
            self.trig_armed[i] = True                # open long enough before this press
        self.trig_open_ms[i] = None
        if self.trig_low_ms[i] is None:
            self.trig_low_ms[i] = t
        elif (not self.trig_stuck[i] and self.tower.tower == "inactive"
              and t - self.trig_low_ms[i] >= TRIGGER_STUCK_MS):
            # a hand does not hold a push switch this long: a head swapped
            # in, or a stuck switch.  Look again (once per hold).
            self.trig_stuck[i] = True
            print("%.3f ch %d trigger held %d ms: resurvey" % (now, i + 1, t - self.trig_low_ms[i]))
            self.survey_state.trigger("trigger-held", channel=i)
        if not self.trig_armed[i]:
            return False
        self.trig_armed[i] = False
        last = self.stroke_ms[i]
        if last is not None and t - last < TRIGGER_MIN_GAP_MS:
            print("%.3f ch %d TRIGGER %dms after the last (ignored)" % (now, i + 1, t - last))
            return False
        self.stroke_ms[i] = t
        self.stroke_n[i] += 1
        self.edge_at[i] = now
        self.trig_presses[i] += 1
        print("%.3f ch %d TRIGGER press %d" % (now, i + 1, self.trig_presses[i]))
        return True


    def _sync_ringing(self):
        """Time session follows the tower: active / ringing_down = ringing."""
        ringing = self.tower.tower in ("active", "ringing_down")
        if self.sntp is not None:
            self.sntp.set_ringing(ringing)
        if hasattr(farm_ws, "set_tower"):    # /status held while ringing (link_health StatusGate)
            farm_ws.set_tower(self.tower.tower)

    def _tower_step(self):
        self._sync_ringing()
        self.gate.enforce(self.bells)
        
    async def _watch_empty(self, now):
        """Look for a head plugged into an 'empty' socket: pulse its laser
        and read its current.  Only while the tower is inactive and the
        survey idle (the pulse can trip a neighbour's near-threshold head).
        Awaited from _sense_step, so gate.enforce cannot cut the pulse."""
        if self.tower.tower != "inactive" or self.survey_state.phase != SURVEY_IDLE:
            return
        if now - self._empty_check < EMPTY_CHECK_S:
            return
        self._empty_check = now
        checked = False
        for i, kind in enumerate(self.head):
            if kind != "empty" or i in self.ring.dark:
                continue                         # (switched off on the page: no pulse)
            ma = await self._laser_current_ma(self.bells[i])
            if ma is None:
                continue                         # mux busy: next time
            checked = True
            if ma > EMPTY_HEAD_MA:
                self.survey_state.trigger("empty-head", channel=i)
                break
        if checked:
            # the select moved the output 4051: refresh the hold caps now
            for _ in self.bells:
                self.refresher.step()

    async def _laser_current_ma(self, bell):
        """Laser current in mA, as di_ma in socket_survey.measure; None if
        the mux is held (same ChannelBusy rule the refresher uses)."""
        adc = bell.sense.adc
        try:
            with self.mux.select(bell):
                bell.laser.duty_cycle = 0
                dark = _avg(adc, self.survey.n_avg)
                bell.laser.duty_cycle = FULL
                await asyncio.sleep(EMPTY_SETTLE_S)
                on = _avg(adc, self.survey.n_avg)
        except ChannelBusy:
            return None
        finally:
            bell.laser.duty_cycle = 0
        return counts_to_ma(on - dark)

    # ---- a survey with heads already running -----------------------------------
    def _survey_owns_threshold(self):
        """ThresholdRefresher.hold_fn: the survey is measuring.  It expects
        GP21 and every laser where it puts them (as at boot); a live head's
        target written between its readings read as a crossed conductor."""
        return self.survey_state.phase == SURVEYING

    # ---- a head unplugged while running (head_unplug.py) ----------------------
    def _unplug_watching(self, i):
        """ch i is a lit head of the running ring whose laser current may be
        read now: survey idle, and the ONE measurement gate (tune.may_adjust:
        tower quiet, awake only for stuck heads, or a bench lease)."""
        r = self.ring
        if self.head[i] not in WATCH_NAMES or not r.running:
            return False
        if i not in r.heads and i not in r.laser_only:
            return False
        if i in r.dark or i in r.settling:   # switched off / relit: not judged
            return False
        if self.survey_state.phase != SURVEY_IDLE:
            return False
        tn = getattr(self, "tune", None)
        return tn is not None and tn.may_adjust()

    def _head_ma(self, bell):
        """On-current mA of a running head's laser, read at its running duty
        (never switched off, so its level, a stroke or not, is untouched):
        one paced GP26 burst (tune's), above the survey's dark level.
        None: the mux is held by another channel, or the duty is too low."""
        try:
            duty = int(bell.laser.duty_cycle)
        except Exception:
            return None
        try:
            with self.mux.select(bell):          # re-entrant inside the refresher's
                counts, _, _ = paced_avg(bell.sense.adc, TUNE_ADC_N,
                                         self.tune.burst_ns(bell.laser), self.tune.now_ns)
        except ChannelBusy:
            return None
        r = (self.survey_state.last_result or {}).get(bell.index) or {}
        dark = (r.get("m") or {}).get("dark", FLOOR_COUNTS)
        return on_ma(counts, dark, duty)

    def _unplug_read(self, bell):
        """One reading if due; a confirmed removal is queued for the loop."""
        i = bell.index
        now = self.unplug.clock()
        if not self.unplug.due(i, now) or not self._unplug_watching(i):
            return
        ma = self._head_ma(bell)
        if ma is not None and self.unplug.reading(i, ma, now):
            self._unplugged.append((i, ma))

    def _unplug_held(self, bell):
        """ThresholdRefresher.on_held: a new head selected at its own target."""
        if self.head[bell.index] == "new":
            self._unplug_read(bell)

    def _watch_heads(self):
        """Sense loop: old / laser test heads (no threshold target, so the
        refresher never selects them) get their own reading, one per pass;
        then act on any removal confirmed.  Not allowed now: no run of low
        readings carries across."""
        tn = getattr(self, "tune", None)
        if tn is None or not tn.may_adjust() or self.survey_state.phase != SURVEY_IDLE:
            self.unplug.pause()
            del self._unplugged[:]               # a survey decides what is there
            return
        now = self.unplug.clock()
        for i in range(self.n):
            if self.head[i] in ("old", "laser") and self.unplug.due(i, now):
                if self._unplug_watching(i):
                    self._unplug_read(self.bells[i])
                    break
        while self._unplugged:
            i, ma = self._unplugged.pop(0)
            if self.head[i] in WATCH_NAMES:
                self._head_removed(i, ma)

    def _head_removed(self, i, ma):
        """ch i's head is out: empty now, without a survey (that would stop
        every other bell).  Its note ends, laser and threshold drive stop,
        no strokes or MIDI; LED amber.  A head put back is found by
        _watch_empty (or its first edge, a plug change) and surveyed."""
        prev = self.survey_state.kinds.get(i, "unknown")
        why = ["head removed: laser %.1f mA, under %.1f mA on %d readings over %.0f s"
               % (ma, UNPLUG_MA, UNPLUG_CONFIRM_N, UNPLUG_CONFIRM_S)]
        emit("%.3f ch %d head removed (was %s)" % (time.monotonic(), i + 1, prev))
        self.ring.drop(i)
        self.refresher.drop_target(i)
        self.gate.clear(i)
        self.gate.set_kind(i, "empty")
        self.survey_state.mark(i, "empty", why)
        self.edge_at[i] = None
        self.fitted.discard(i)
        self.tower.set_fitted(i, False)
        self.tower.report(i, IDLE, False)
        self._paint_kinds(self.survey_state.kinds, True)
        self._chan_result(i, "empty", why)
        self.unplug.forget(i)

    def close(self):
        """Release everything this file and tower_build claimed."""
        import mux_select
        self.ring.stop()
        release(self.lasers)
        self.sense.deinit()
        if getattr(self, "pt_level", None) is not None:
            self.pt_level.close()
        if getattr(self, "align", None) is not None and hasattr(farm_ws, "set_rx_hook"):
            farm_ws.set_rx_hook(None)
        if self.thr_pwm is not None:
            release([self.thr_pwm])
        mux_select.reset_registry()
        self.strip.fill((0, 0, 0))
        self.strip.show()
        release([self.strip])
     

    async def _sense_step(self):       
        self.poll_sense()
        self.tower.poll()
        self._tower_step()
        prev = self.survey_state.phase
        phase = await self.survey_state.step(True)
        if phase != prev and phase == SURVEYING:
            self.ring.stop()          # lasers are the survey's until it settles
        elif phase != prev and phase == SETTLED:
            # update the gate here (not at SURVEYING): clearing early left
            # parts.gate.kind as 'unknown' for the whole survey, and a
            # corrected plug needs clear() before set_kind can leave a fault
            for i in range(self.n):
                self.gate.clear(i)
            for i, kind in self.survey_state.kinds.items():
                self.gate.set_kind(i, kind)   # else gate.enforce zeroes the heads
            # new (LM393) heads get a threshold target; old / empty / fault do not
            # (a threshold saved in NVM for that channel replaces the default)
            self.refresher.seed_kinds(self.survey_state.kinds,
                                      self.thr_settings["default_duty"],
                                      saved=self.tune.saved_thr)
            # write the new targets now, before Ring learns rest
            self.refresher.apply_once()
            # head[] now, not at the next panel pass: _watch_empty reads it
            self._paint_kinds(self.survey_state.kinds, True)
            self._survey_settled(self.survey_state.last_result,
                                 self.survey_state.kinds)
            await self._start_ring(self.survey_state.kinds)
        await self._watch_empty(time.monotonic())
        self._watch_heads()
        self.guard.loop_tick()

    async def sense_task(self):  # or loop()
        while True:
            await self._sense_step()
            await asyncio.sleep(0.02)

    async def panel_task(self):
        import panel as P
        from survey_state import PHASE_KIND
        while True:
            phase = self.survey_state.phase
            override = PHASE_KIND.get(phase)
            ch = getattr(self.survey_state, "_pending_ch", None)
            if override:
                if ch is not None:
                    kinds = dict(self.kinds)
                    kinds[ch] = override
                else:
                    kinds = {i: override for i in range(4)}
            else:
                kinds = self.survey_state.kinds or self.kinds

            # channel flash from LED_KIND rate
            rate = 0
            if override and override in P.LED_KIND:
                rate = P.LED_KIND[override][1]
            channel_on = True if rate <= 0 else ((time.monotonic() * (rate + 1)) % 1.0) < 0.5

            # LED1: green while Sandbells is connected and heard (a client
            # that sends heartbeats); link_task sets "no_wifi" on a loss
            if self.link != "no_wifi":
                self.link = ("ws_client" if farm_ws.sandbells_connected()
                             else "wifi_only")

            # heartbeat beat (always toggles)
            heartbeat_on = (time.monotonic() % HEARTBEAT_LENGTH) < (HEARTBEAT_LENGTH /2) 

            # paint channels with channel_on; heartbeat uses heartbeat_on
            # simplest: call _paint with heartbeat_on so LED6 flashes,
            # and let panel_frame blank channels only when their own rate says so
            self._paint_kinds(kinds, heartbeat_on if rate == 0 else channel_on)
            await asyncio.sleep(0.05)
        
    async def link_task(self):
        """Periodic link supervision."""
        state = {"lost_at": None, "tried_at": 0}
        while True:
            self.pump_edges()                    # a rejoin / ping blocks
            try:
                self.link_step(time.monotonic(), state)
            except Exception as e:               # never let it kill main()
                emit("link_task: %r" % e)
            self.pump_edges()
            await asyncio.sleep(LINK_CHECK_S)
        
        # ---- link health ------------------------------------------------------
    def link_event(self, what, **info):
        """A "link" sand.event/v1 (stored by Sandbells, kept for replay)."""
        body = {"what": what}
        body.update(info)
        emit("%.3f link %s %s" % (time.monotonic(), what, info))
        self.pump_edges()
        send(self.events.make(self.sntp, "link", body))
        self.pump_edges()

    def flush_link_notes(self):
        take = getattr(farm_ws, "take_link_notes", None)
        if take is None:
            return
        for what, info in take():
            self.link_event(what, **info)

    def link_status(self):
        st = getattr(farm_ws, "link_status", None)
        d = st() if st is not None else {}
        d.update({"wifi_up": self.wifi_up, "wifi_lost": self.wifi_lost,
                  "rejoins": self.rejoins, "radio_resets": self.radio_resets,
                  "gw_fail": self._gw_fail, "gw_ms": self._gw_ms})
        return d

    def _hb_net(self):
        """The heartbeat's "net": the slim UDP heartbeat keeps only
        HB_UDP_NET, so in udp build just that (link_status copies about 60
        counters every 5 s, heap churn the port heap pays for)."""
        brief = getattr(farm_ws, "link_brief", None)
        # "off": nobody gets the whole doc either (only the serial line, which
        # keeps HB_UDP_NET too), so no 60-key copy every heartbeat
        if brief is not None and (_net_udp() or _net_off()):
            return brief(HB_UDP_NET)
        return self.link_status()

    def _mimic(self):
        """The panel as it looks in its ON phase (a heartbeat sampled in
        the dark half of a blink would read as black)."""
        if self._frame_args is None:
            return panel.payload(self.frame)
        return self._mimic_of(self._frame_args)

    @staticmethod
    def _mimic_of(args):
        kinds, link, activity, right = args
        return panel.payload(panel.panel_frame(kinds, link, activity, True,
                                               right=right))

    def _led_render(self, args):
        """serial_status.LedEcho: a frame key -> (panel rgb, panel_state)."""
        p = self._mimic_of(args)
        return p["panel"], p["panel_state"]

    def heartbeat_doc(self, count=True):
        """sand.panel/v1 heartbeat: same envelope as events (type, src, id,
        boot_id, seq = heartbeat count, stamp fields, body).  count False
        (the serial status line): the same doc, hb_seq not moved on."""
        if count:
            self.hb_seq += 1
        sn = self.sntp
        body = self._mimic()
        body.update({
            "link": self.link,
            "tower": self.tower.tower,
            "net": self._hb_net(),
            "wifi": {"ip": farm_ws.wifi_ip() if hasattr(farm_ws, "wifi_ip") else None,
                     "rssi": farm_ws.wifi_rssi() if hasattr(farm_ws, "wifi_rssi") else None},
            "sync": sn.state() if sn is not None else "unsynced",
            "time": None if sn is None else {
                "srv": sn.server, "stratum": sn.stratum, "last": sn.last,
                "peer": getattr(sn, "peer", None)},
            "last_seq": self.events.seq,          # newest event seq this boot
            "uid": farm_ws._device_uid() if hasattr(farm_ws, "_device_uid") else None,
            "chan": self.chan_brief(),
            "uptime_s": int(time.monotonic() - self.boot_at),
            "last_reset": self.guard.last_reset,
            "watchdog": self.guard.armed,
            "edges_lost": self.sense.overflows,   # keypad queue overflows this boot
            "late_drains": self.sense.late_drains,  # loop held > inputs.late_drain_ms
            "strokes_undelivered": len(farm_ws.undelivered_strokes()),
            "thr": self.refresher.serial_thr(self.n),
            # 1-based channels whose laser was switched off on the sandheads page
            "lasers_off": self.ring.lasers_off(),
            # channel->bell map (1..8) and per-channel MIDI delay_ms (0..2000)
            "bm": list(self.bell_map.bell_map) if getattr(self, "bell_map", None) is not None else list(DEFAULT_MAP),
            "bd": list(self.bell_map.delay_ms) if getattr(self, "bell_map", None) is not None else list(DEFAULT_DELAYS),
            # Zynthian sound (tune.py midi_vol): volume 0..127 and mute, kept in NVM
            "mv": self.ring.midi_volume,
            "mm": self.ring.midi_muted,
        })
        st = getattr(self, "serial_tune", None)
        # the USB data port's command reader (tune.SerialTune.brief): lines
        # handled, bad, errors, last error; None: no data port
        body["tune"] = st.brief() if st is not None else None
        try:
            # [ch, volts, spread] of the PT wire now (GP27, no mux), for the
            # serial line: Sandbells logs it for day / night drift
            body["pt"] = pt_brief(getattr(self, "pt_level", None),
                                  lambda c: self.gate.kind[c])
        except Exception:
            body["pt"] = None
        try:
            import gc
            body["mem_free"] = gc.mem_free()
            body.update(heap_watch.status())       # gc_heap_kb, gc_heap_grew, ...
        except (ImportError, AttributeError):
            pass
        doc = make_event("heartbeat", sn, body, src=self.events.src,
                         device_id=self.events.device_id,
                         boot_id=self.events.boot_id, seq=self.hb_seq,
                         ticks=self.ticks)
        doc["schema"] = PANEL_SCHEMA
        return doc

    async def heartbeat_task(self):
        last = time.monotonic()
        # "off": no client and no datagram, so nothing is built or sent (the
        # serial line has its own task); only the late-loop check runs
        diag = None if NET_OFF else HeartbeatDiag(last)   # log only: first heartbeats, udp stats
        while True:
            await asyncio.sleep(PICO_HEARTBEAT_S)
            now = time.monotonic()
            late = now - last - PICO_HEARTBEAT_S
            last = now
            if late > LOOP_LATE_S:
                # the whole loop was held this long: say what else was going on
                emit("loop late %.1f s (survey %s, clients %d)" % (
                    late, self.survey_state.phase, farm_ws.ws_clients()))
            if diag is None:
                continue
            if diag.gate(now, farm_ws.ws_clients(), _net_udp(), print):   # "udp": one datagram, no wait
                self.pump_edges()
                # never raises (never kills main()): console lines by print,
                # any exception by emit (as before, also to farm_log)
                # "udp": the slim heartbeat, one datagram (udp_heartbeat);
                # /ws gets heartbeat_doc as before
                diag.heartbeat(now, self.heartbeat_doc,
                               lambda doc: send(doc, keep=False, udp_fit=udp_heartbeat),
                               print, emit, size=_udp_last_b if _net_udp() else None)
                self.pump_edges()
            diag.stats(now, farm_ws.stats, print)

    async def align_task(self):
        """The sandheads scope: commands, frames, auto-stop.  IDLE_S wakeups
        and nothing else until a page asks; tick() catches everything."""
        while True:
            period = 1.0
            try:
                if self.align is not None:
                    self.align.tick()
                    period = self.align.period_s()
                else:
                    return                       # no /ws hook: nothing will ever ask
            except Exception as e:
                try:
                    emit("align_task: %r" % e)
                except Exception:
                    pass
            await asyncio.sleep(period)

    async def serial_status_task(self):
        """The heartbeat as a JSON line on usb_cdc.data (serial_status.py).
        SerialStatus.step never raises or waits; nothing to do without it."""
        ss, st = self.serial_status, getattr(self, "serial_tune", None)
        if ss is None and st is None and getattr(self, "midi_vol_resync", None) is None:
            return
        while True:
            now = time.monotonic()
            wait = 0.05
            if ss is not None:
                # never start a heartbeat / LED line across a part-written
                # tune ack or sandheads frame (one line at a time on the port)
                wait = ss.step(now, hold=st is not None and st.busy())
            if st is not None:
                w = st.poll(now, busy=ss is not None and ss.busy())
                wait = min(wait, w)
            rs = getattr(self, "midi_vol_resync", None)
            if rs is not None:
                rs.step(self.ring.clock_ms())
            bm = getattr(self, "bell_map", None)
            if bm is not None and bm.dirty and self.tower.tower == "inactive":
                err = bm.flush_if_quiet(True)
                if err:
                    emit("bell_map flush: %s" % err)
            await asyncio.sleep(wait)

    def _udp_link_step(self, now, state):
        """link.ring_send "udp": no ping, no radio or Pico reset (each holds
        the loop).  A lost Wi-Fi is noted and rejoined only while no stroke
        was made within link.ring_quiet_s (a join holds the loop)."""
        if farm_ws.wifi_ok():
            if not self.wifi_up:
                self.wifi_up = True
                self.link = "wifi_only"
                farm_ws.configure_udp(self.cfg)          # a fresh socket on the new link
                _ack_call("ack_restart")                 # silence counts again from the next send
                self.link_event("wifi_back", down_s=None if state.get("lost_at") is None
                                else round(now - state["lost_at"], 1))
                return
            self._udp_dead_step(now, state)
            return
        if self.wifi_up:
            self.wifi_up = False
            self.wifi_lost += 1
            self.link = "no_wifi"
            state["lost_at"] = state["tried_at"] = now
            self.link_event("wifi_lost", count=self.wifi_lost)
        if not _net_rejoins():
            return
        if now - state.get("tried_at", 0) >= WIFI_REJOIN_S:
            state["tried_at"] = now
            if self._rejoin():
                self.rejoins += 1

    def _udp_dead_step(self, now, state):
        """Wi-Fi says up, but Sandbells has not acked a heartbeat for
        link.ack_dead_s (then ACK_REJOIN_BACKOFF_S): the link is dead (the
        extender can keep a stale entry for us).  Radio off/on and rejoin,
        only while quiet (no stroke within link.ring_quiet_s: a join holds
        the loop), never while ringing; then a fresh UDP socket."""
        if not _ack_call("ack_dead_due", now):
            state["dead_held"] = False
            return
        silent = _ack_call("ack_silent_s", now) or 0.0
        if not _net_rejoins():                   # ringing: MIDI first, the rejoin waits
            if not state.get("dead_held"):
                state["dead_held"] = True
                emit("%.3f link dead: no ack for %d s, rejoin held until quiet" % (now, silent))
            return
        state["dead_held"] = False
        attempt = _ack_call("ack_tried", now)
        emit("%.3f link dead: no ack for %d s (wifi_ok says up), radio reset and rejoin %d"
             % (now, silent, attempt))
        self.link_event("link_dead", no_ack_s=int(silent), attempt=attempt)   # best effort
        emit("%.3f rejoin: heap collected first, %s" % (now, _collect_brief()))
        with self.guard.paused_for():
            farm_ws.reset_radio()
            farm_ws.connect_wifi(self.cfg, timeout=WIFI_JOIN_TIMEOUT_S)
        if farm_ws.wifi_ok():
            self.rejoins += 1
            self.wifi_up = True
            self.link = "wifi_only"
            farm_ws.configure_udp(self.cfg)          # a fresh socket on the new link
            self.link_event("wifi_back", after="link_dead", attempt=attempt,
                            ip=farm_ws.wifi_ip(), next_s=_ack_call("ack_next_s"))
        else:                                    # the ordinary lost-Wi-Fi path takes over
            self.wifi_up = False
            self.wifi_lost += 1
            self.link = "no_wifi"
            state["lost_at"] = state["tried_at"] = now
            self.link_event("wifi_lost", count=self.wifi_lost, after="link_dead")

    def _rejoin(self):
        """Blocking join (paused watchdog).  True if we have an address."""
        with self.guard.paused_for():
            farm_ws.connect_wifi(self.cfg, timeout=WIFI_JOIN_TIMEOUT_S)
        return farm_ws.wifi_ok()

    def _wifi_regained(self, down_s, now=None):
        ip = farm_ws.wifi_ip()
        self.wifi_up = True
        self.link = "wifi_only"
        # A new join starts with a clean gateway record.  Otherwise the misses
        # counted before the reset are still >= GATEWAY_FAIL_N, and the link
        # health machine asks for another radio reset on the very next pass.
        self._gw_fail = 0
        self._gw_ms = None
        self._gw_since = None
        self._gw_at = time.monotonic() if now is None else now   # first ping after a quiet GATEWAY_CHECK_S
        if farm_ws.server_running() and farm_ws.server_host() != ip:
            farm_ws.stop_server()                # new address: rebind
        if not farm_ws.server_running():
            start_server(self.cfg, self.status_payload)
        if self.sntp is None and ip is not None:
            self.sntp = setup_sntp(ip)           # boot had no Wi-Fi
            if self.sntp is not None:
                asyncio.create_task(self.sntp.run())
        self.link_event("wifi_back", ip=ip, down_s=down_s, rejoins=self.rejoins)

    def _ensure_server(self, now, state):
        """Wi-Fi is up but nothing is listening: the link dropped between the
        join and the server start (boot log: 'Cannot start server on None:80'),
        and came back before link_step noticed, so _wifi_regained never ran.
        Start the server, at most every SERVER_RETRY_S."""
        if farm_ws.server_running():
            return
        if now - state.get("server_at", -SERVER_RETRY_S) < SERVER_RETRY_S:
            return
        state["server_at"] = now
        start_server(self.cfg, self.status_payload)
        self.link_event("server_retry", running=bool(farm_ws.server_running()))

    def _gateway_check(self, now):
        ping = getattr(farm_ws, "gateway_ping", None)
        if ping is None or now - self._gw_at < GATEWAY_CHECK_S:
            return
        self._gw_at = now
        ok = ping()
        if ok is None:
            return
        self._gw_ms = getattr(farm_ws, "last_ping_ms", None) if ok else None
        if ok:
            self._gw_seen = True
            self._gw_fail = 0
            self._gw_since = None
            return
        if not self._gw_seen:
            return                               # router may just ignore pings
        self._gw_fail += 1
        if self._gw_since is None:
            self._gw_since = now
        # What to do about a silent gateway (radio reset, then a Pico reset when
        # nothing helps) is LinkHealth's decision; doing it here as well reset
        # the radio twice.


    async def mem_task(self):
        """Keep the heap from fragmenting. Collect while the bells are quiet,
        never in the middle of a stroke, and log free memory once a minute."""
        import gc
        n = 0
        while True:
            await asyncio.sleep(MEM_CHECK_S)
            try:
                now_ms = self.ticks.now()
                recent = [m for m in self.stroke_ms if m is not None]
                quiet = not recent or (now_ms - max(recent)) >= MEM_QUIET_MS
                if quiet:
                    gc.collect()
                    self.mem_free_gc = gc.mem_free()     # the page shows this one
                n += 1
                total, free = heap_watch.check(emit, "mem check")
                if n % MEM_LOG_EVERY == 0:
                    kept = getattr(farm_ws, "strokes_kept", None)
                    emit("mem free %d kB%s, VM heap %d kB, strokes kept %s" % (
                        free // heap_watch.KB, "" if quiet else " (busy)",
                        total // heap_watch.KB,
                        "?" if kept is None else kept()))
            except Exception as e:
                emit("mem_task: %r" % e)


    def link_step(self, now, state):
        """One supervision pass driven by LinkHealth.
        state: {"lost_at", "tried_at"}"""
        if _net_off():
            if getattr(farm_ws, "radio_off_due", None) and farm_ws.radio_off_due():
                farm_ws.radio_off()              # by command, tower quiet: power the radio down
            return                               # MIDI only: no join, ping or reset
        if _net_udp():
            self._udp_link_step(now, state)      # best effort: rejoin when quiet, nothing else
            return
        now_ms = self.ticks.now()
        recent = [m for m in self.stroke_ms if m is not None]
        quiet_ms = 999999 if not recent else int(now_ms - max(recent))

        # gateway check first, so this pass's decision sees its latest answer
        # quiet = the tower AND the network's ringing mode (a stroke within
        # link.ring_quiet_s): no ping, radio reset or Pico reset between two
        # tolls of a slow toll, where TowerWatch is already inactive
        quiet = self.tower.tower == "inactive" and not _net_ringing()
        if quiet and quiet_ms >= MEM_QUIET_MS:
            self._gateway_check(now)

        obs = {
            "wifi_up": farm_ws.wifi_ok(),
            "n_clients": farm_ws.ws_clients(),
            "hb_seen": farm_ws.stats.get("hb_seen", False),
            "last_rx_age_s": farm_ws.last_rx_age_s(now),
            "last_gw_ok": self._gw_ms is not None,
            "gw_fail_count": self._gw_fail,
            "gw_failing": self._gw_since is not None,
            "stalls": farm_ws.stalls_since(now, STALL_WINDOW_S),
            "tower_inactive": quiet,
            "quiet_ms": quiet_ms,
        }
        _, events = self.link_health.update(now, obs)

        # A wedged Wi-Fi stack never heals itself (it took an mpremote Ctrl-D or
        # a power cycle): after PICO_RESET_S unhealthy with the tower quiet, reset
        # the Pico.  Independent of the hardware watchdog, and handled before the
        # Wi-Fi-down branch below, which returns early.
        # A reset also loses every stroke still in RAM: while some are not yet
        # delivered it waits up to link.reset_hold_s for the link to heal (a
        # live client again cancels it), then resets anyway.
        if "pico_reset" in events and self._reset_wanted_at is None:
            self._reset_wanted_at = now
        pending = len(farm_ws.undelivered_strokes())
        what = reset_decision(self._reset_wanted_at, now, pending,
                              farm_ws.live_clients() > 0, self.reset_hold_s)
        if what == "cancel":
            emit("Pico reset called off: a client is live again")
            self._reset_wanted_at = None
            self.link_health.reset_called_off()
        elif what == "hold":
            held = now - self._reset_wanted_at
            if self._reset_said is None or now - self._reset_said >= RESET_HOLD_LOG_S:
                self._reset_said = now
                emit("Pico reset HELD %d s: %d stroke(s) not yet delivered would be"
                     " lost (link.reset_hold_s %d)" % (held, pending, self.reset_hold_s))
        elif what == "reset":
            self.link_event("reset", reason="link unhealthy %d s: resetting the Pico%s"
                            % (PICO_RESET_S, (" (%d undelivered stroke(s) lost)" % pending)
                               if pending else ""))
            farm_ws.poll()
            import microcontroller
            watchdog_guard.mark_reset(b"SRST")
            microcontroller.reset()

        # Wi-Fi down: signal the loss, then try to rejoin on the usual cadence
        if not farm_ws.wifi_ok():
            if self.wifi_up:                     # the Concentrator's own record decides, so a
                self.wifi_up = False             # state machine that has not caught up cannot miss it
                self.wifi_lost += 1
                self.link = "no_wifi"
                state["lost_at"] = now
                state["tried_at"] = now
                farm_ws.drop_all("wifi lost")
                self.link_event("wifi_lost", count=self.wifi_lost)
            gap = (WIFI_REJOIN_S if self.tower.tower == "inactive"
                   else WIFI_REJOIN_RINGING_S)
            if not _net_rejoins():
                return                           # ringing, network shed: MIDI only, no join
            if now - state.get("tried_at", 0) >= gap:
                state["tried_at"] = now
                if self._rejoin():
                    self.rejoins += 1
            return

        # Wi-Fi is up
        if not self.wifi_up:
            lost = state.get("lost_at")
            self._wifi_regained(None if lost is None else round(now - lost, 1), now)
        else:
            self._ensure_server(now, state)

        for ev in events:
            if ev == "radio_reset":
                self.radio_resets += 1
                self._dead_handled = True
                self._gw_fail = 0                # this reset answers the misses so far
                self.link_event("link_dead", reason="link health radio_reset",
                                sync=self.sntp.state() if self.sntp else None)
                farm_ws.reset_radio()

def start_app():
    """Everything up to the steady loop: net, Concentrator (survey,
    classify, self-test, ring), first time sync, server.  The watchdog is
    armed last."""
    from ring_mode import ring_settings, RING_SEND_OFF, RING_SEND_UDP
    mode = ring_settings(cfg)[0]
    net_off = mode == RING_SEND_OFF
    no_tcp = mode in (RING_SEND_OFF, RING_SEND_UDP)
    if hasattr(farm_ws, "configure_ring"):
        farm_ws.configure_ring(cfg)
    if net_off:
        emit("link.ring_send off: MIDI only, no Wi-Fi, no server this boot")
    # "udp": one pass over the networks at boot, not WIFI_ROUNDS: MIDI starts
    # after the join, and best-effort comms are not worth a minute of silence
    if net_off:
        ip = None
    elif no_tcp:
        ip = setup_net(1)
    else:
        ip = setup_net()                          # as before: WIFI_ROUNDS passes
    if mode == RING_SEND_UDP and hasattr(farm_ws, "configure_udp"):
        dest = farm_ws.configure_udp(cfg)
        emit("link.ring_send udp: strokes as datagrams to %s, no TCP server"
             % ("%s:%d" % dest if dest else "nowhere (link.udp_host not set)"))
    app = Concentrator(cfg)
    app.link = "wifi_only" if ip else "no_wifi"   # panel_task: ws_client when /ws connected
    app.wifi_up = bool(ip)                        # link_task rejoins if not

    if net_off:
        app.sntp = None                           # no IP: as setup_sntp(None), without wifi
        emit("No time sync (no IP or no time.ntp_ips)")
    else:
        app.sntp = setup_sntp(ip)
    
    if app.sntp is not None:
        try:
            app.sntp.burst_once()                 # first sync before arming
        except Exception as e:
            emit("first sync failed: %s" % e)
    if not no_tcp:
        start_server(cfg, app.status_payload)
    total, free = heap_watch.check(emit, "boot")
    start = heap_watch.start_setting()
    emit("VM heap %d kB (%d kB free); settings.toml CIRCUITPY_HEAP_START_SIZE %s"
         % (total // heap_watch.KB, free // heap_watch.KB,
            "not set (8 kB, grows on demand)" if start is None else "%d" % start))
    app.guard.arm()
    return app


async def main():
    app = start_app()
    tasks = [
        app.sense_task(),
        app.panel_task(),
        ws_poll_task(app.guard, app),
        app.refresher.run(),
        app.heartbeat_task(),
        app.link_task(),
        app.mem_task(),
        app.serial_status_task(),
        app.align_task(),
        ]
    
    if app.sntp is not None:
        tasks.append(app.sntp.run())
    try:
        await asyncio.gather(*tasks)
    finally:
        app.guard.disarm("exit")                  # Ctrl-C: REPL is not reset under you
        app.close()
        if farm_log:
            try:
                farm_log.close()
            except Exception:
                pass
        print("Cleanup complete")

def run():
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        raise                                    # someone at the console: stay in the REPL
    except Exception as e:
        # A task died.  The serial log drops most of a traceback, so say what
        # it was in one line, then restart: a stopped program means a dead tower.
        emit("main exit: %s: %s" % (type(e).__name__, e))
        try:
            import sys
            sys.print_exception(e)
        except Exception:
            pass
        time.sleep(3)
        try:
            import microcontroller
            watchdog_guard.mark_reset(b"CRSH")
            microcontroller.reset()
        except ImportError:
            raise e


if __name__ == "__main__" or __name__ == "<module>":
    run()
