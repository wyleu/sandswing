"""
ring.py
=======
The basic 'I'm ringing' behaviour, run by concentrator.py after its
startup tests and settle.  It owns no pins: concentrator hands it the
sense inputs (read once, for each head's rest level), the laser PWMs and
the heads found by the survey, and feeds it every sense edge (edge()).

For each head: hold its laser on (at its laser_duty), learn its resting
level, and send USB MIDI on the change off rest.  Idle is not a note.

Zynthian is the USB host and the power source. It transposes down one
octave, so these note numbers are sent as they stand.

    bell 1..8: 65, 64, 62, 60, 58, 57, 55, 53
    channel 1 (adafruit out_channel 0)

Each stroke's NoteOn (a head trip here, a trigger press through note()) is
followed at once by one SysEx with the stroke's own keypad stamp
(midi_stamp.py; settings.json midi.stamp_sysex, default on).  A synth
ignores it; Sandbells ingest_midi times the stroke by it.

Does not sweep the orange threshold wire. Does not paint pixels: tripped()
feeds panel.panel_frame via concentrator.
"""

import time

NOTES = (65, 64, 62, 60, 58, 57, 55, 53)
VEL_ON = 100
VEL_OFF = 0
FULL = 65535
HEADS = ("head_new", "head_old")
# Laser on, but never a stroke or a note: a head with only its laser side
# built (socket_classify.HEAD_LASER), run so its laser can be tested.
LASER_ONLY = ("head_laser",)
# A re-trip on one head sooner than this is a double (bounce), not a stroke
# (54-125 ms doubles seen on the bench; a hand-swung beam gives >= 320 ms,
# a ringing bell >~1.5 s).  Integer ms: CircuitPython floats are 32-bit.
MIN_STROKE_GAP_MS = 250
# Lasers the user switched off (the sandheads page: one head, or all):
# Ring.dark.  RAM only; kept across stop() / start() (a re-survey, the ring
# restarting) until switched on; a reboot (RUN) forgets them.  A dark head
# gives no strokes and no notes.  A head switched back on is not a bell
# until its comparator has settled (Ring.settling, tune.LASER_ON_SETTLE_MS);
# then its rest level is learnt again.
NS_PER_MS = 1000000
SEND_ERR_LOG_EVERY = 100   # legacy single-port sends that raised: logged on the 1st and every this many
DELAY_QUEUE_MAX = 32       # bounded non-blocking scheduled MIDI delay queue


def _ticks_ms():
    return time.monotonic_ns() // NS_PER_MS


def midi_port():
    """The usb_midi out port open_midi sends on (the stamps' port), or None."""
    try:
        import usb_midi
    except ImportError:
        return None
    ports = usb_midi.ports
    return ports[1] if len(ports) > 1 else (ports[0] if ports else None)


def open_midi():
    """USB MIDI out, or None (no port / library missing)."""
    try:
        import usb_midi
        import adafruit_midi
    except ImportError:
        print("USB MIDI: not available")
        return None
    out = midi_port()
    if out is None:
        print("USB MIDI: no port")
        return None
    print("USB MIDI ch 1")
    return adafruit_midi.MIDI(midi_out=out, out_channel=0)


def _note_msg(note, on):
    from adafruit_midi.note_on import NoteOn
    from adafruit_midi.note_off import NoteOff
    return NoteOn(note, VEL_ON) if on else NoteOff(note, VEL_OFF)


class Ring:
    def __init__(self, inputs, lasers, midi=None, notes=NOTES, send_fn=None,
                 clock_ms=None, min_gap_ms=MIN_STROKE_GAP_MS, stamp=None,
                 outputs=None, marks=None, bell_map=None, delay_ms=None):
        self.inputs = inputs
        self.lasers = lasers
        self.midi = midi
        self.notes = notes
        self._send_fn = send_fn          # tests / alternative transports
        self.outputs = list(outputs) if outputs else []
        self.n = min(len(inputs), len(lasers), len(notes))
        self.heads = {}                  # ch -> "head_new" / "head_old"
        self.laser_only = {}             # ch -> "head_laser": laser on, no strokes
        self.rest_held = {}
        self.prev_held = {}
        self.sounding = [False] * self.n
        self.strokes = [0] * self.n
        self.clock_ms = clock_ms or _ticks_ms   # int ms
        self.min_gap_ms = min_gap_ms
        self.on_at = [None] * self.n            # ms of the last counted stroke
        self.running = False
        # midi_stamp.MidiStamp (or None): its SysEx follows each stroke's NoteOn
        self.stamp = stamp
        # midi_marks.MidiMarks (or None): each note is recorded there AFTER every
        # port has been given it, for the sandheads graph (never delays a note)
        self.marks = marks
        self.mark_errors = 0
        self.send_errors = 0             # legacy path (no outputs): sends that raised
        self.dark = set()                # ch: laser switched off by the user (kept across start)
        self.settling = {}               # ch -> clock_ms: switched back on, level not a bell yet
        # channel -> bell (1..len(notes)) and per-channel MIDI delay_ms (0..2000)
        self.bell_map = list(range(1, len(notes) + 1))
        self.delay_ms = [0] * len(notes)
        if bell_map is not None or delay_ms is not None:
            self.set_bell_map(bell_map, delay_ms)
        # bounded non-blocking delay queue: [due_ms, seq, ch, on, t_edge, note_idx]
        self._delay_q = []
        self._delay_seq = 0
        self.delay_drops = 0
        # which channels have an actual NoteOn emitted on MIDI (for clean NoteOff on stop/drop)
        self._midi_on = [False] * self.n
        self._midi_on_idx = [None] * self.n
        # Zynthian sound (tune.py midi_vol): loaded from NVM at boot (bell_map.py)
        from midi_ports import MIDI_VOLUME_DEFAULT
        self.midi_volume = MIDI_VOLUME_DEFAULT   # 0..MIDI_CC_MAX, kept while muted
        self.midi_muted = False

    def start(self, kinds, duty=None):
        """kinds: {ch: kind} from the survey.  Lasers on for heads only,
        rest level learnt now (call after the settle)."""
        self.stop()
        duty = duty or {}
        self.heads = dict((c, k) for c, k in kinds.items()
                          if k in HEADS and c < self.n)
        self.laser_only = dict((c, k) for c, k in kinds.items()
                               if k in LASER_ONLY and c < self.n)
        self.settling = {}               # every rest level is learnt now
        for ch in range(self.n):
            lit = (ch in self.heads or ch in self.laser_only) and ch not in self.dark
            self.lasers[ch].duty_cycle = int(duty.get(ch, FULL)) if lit else 0
        for ch in self.heads:
            held = not self.inputs[ch].value
            self.rest_held[ch] = held
            self.prev_held[ch] = held
        self.running = True
        print("%.3f RINGING" % time.monotonic(), [(c + 1, k, self.notes[c]) for c, k in sorted(self.heads.items())])
        if self.laser_only:
            print("%.3f LASER TEST (no strokes)" % time.monotonic(), sorted(c + 1 for c in self.laser_only))
        if self.dark:
            print("%.3f LASERS OFF (switched off on the page)" % time.monotonic(),
                  sorted(c + 1 for c in self.dark))

    def set_bell_map(self, bell_map=None, delay_ms=None):
        """Update channel->bell map (1-based bell per 0-based ch) and per-channel
        delay_ms.  Safe to call live; takes effect from the next stroke."""
        if bell_map is not None:
            n_notes = len(self.notes)
            out = list(self.bell_map)
            for i in range(min(len(bell_map), n_notes)):
                b = int(bell_map[i])
                if 1 <= b <= n_notes:
                    out[i] = b
            self.bell_map = out
        if delay_ms is not None:
            n_notes = len(self.notes)
            out = list(self.delay_ms)
            for i in range(min(len(delay_ms), n_notes)):
                d = int(delay_ms[i])
                if d >= 0:
                    out[i] = d
            self.delay_ms = out

    def _note_idx(self, ch):
        """0-based note table index for 0-based channel ch."""
        if 0 <= ch < len(self.bell_map):
            idx = self.bell_map[ch] - 1
            if 0 <= idx < len(self.notes):
                return idx
        return ch

    def _cancel_channel_delayed(self, ch):
        """Drop any queued delayed notes for ch, and send NoteOff immediately
        if a NoteOn was already emitted on MIDI for ch."""
        if self._delay_q:
            self._delay_q = [item for item in self._delay_q if item[2] != ch]
        if 0 <= ch < self.n and self._midi_on[ch]:
            idx = self._midi_on_idx[ch]
            now = self.clock_ms()
            self._emit(ch, False, now, now, self._note_idx(ch) if idx is None else idx)

    def laser_off(self, ch):
        """The user switched ch's laser off: dark until laser_on (kept across
        start).  A sounding note ends.  While the ring is stopped (a survey
        owns the lasers) only marked: start() keeps it dark."""
        if not 0 <= ch < self.n:
            return
        self.dark.add(ch)
        self.settling.pop(ch, None)
        if self.sounding[ch]:
            self.sounding[ch] = False
        self._cancel_channel_delayed(ch)
        if self.running:
            self.lasers[ch].duty_cycle = 0

    def laser_on(self, ch, duty, settle_ms):
        """The user switched ch's laser back on at duty.  A head is not a
        bell for settle_ms (its comparator settles), then settle() learns
        its rest level again.  Lights only a head or a laser test head of
        the running ring; stopped (a survey): start() lights it.
        -> True if a laser was lit now."""
        if not 0 <= ch < self.n:
            return False
        was = ch in self.dark
        self.dark.discard(ch)
        if not was or not self.running:
            return False
        if ch not in self.heads and ch not in self.laser_only:
            return False
        if ch in self.heads:
            self.settling[ch] = self.clock_ms() + settle_ms
        self.lasers[ch].duty_cycle = int(duty)
        return True

    def drop(self, ch):
        """ch's head was unplugged (head_unplug.py): a sounding note ends,
        its laser goes off, and it is no longer a head -- no strokes, no
        notes -- until the next start() (a re-survey finds what is there)."""
        if not 0 <= ch < self.n:
            return
        if self.sounding[ch]:
            self.sounding[ch] = False
        self._cancel_channel_delayed(ch)
        self.heads.pop(ch, None)
        self.laser_only.pop(ch, None)
        self.settling.pop(ch, None)
        self.rest_held.pop(ch, None)
        self.prev_held.pop(ch, None)
        self.lasers[ch].duty_cycle = 0

    def settle(self):
        """Sense loop, after the edges: drain any due delayed MIDI notes and
        learn rest levels of relit heads whose settle is over."""
        if self._delay_q:
            self.flush_delayed()
        if not self.settling:
            return
        now = self.clock_ms()
        for ch in list(self.settling):
            if now - self.settling[ch] >= 0:
                del self.settling[ch]
                held = not self.inputs[ch].value
                self.rest_held[ch] = held
                self.prev_held[ch] = held

    def quiet_head(self, ch):
        """True while ch is a head whose level is not a bell: laser switched
        off, or switched back on and still settling."""
        return ch in self.heads and (ch in self.dark or ch in self.settling)

    def _send(self, ch, on, t_ms=None):
        """Note on/off.  When delay_ms[ch] == 0 (and nothing is pending for ch),
        emits immediately with zero latency overhead.  When delay_ms[ch] > 0,
        queues (due_ms, seq, ch, on, t_edge, note_idx) for flush_delayed()."""
        t_edge = self.clock_ms() if t_ms is None else t_ms
        d_ms = self.delay_ms[ch] if 0 <= ch < len(self.delay_ms) else 0
        # keep NoteOff matched to the NoteOn's mapped bell if map changed mid-note
        if on:
            idx = self._note_idx(ch)
        else:
            idx = self._midi_on_idx[ch] if (0 <= ch < self.n and self._midi_on_idx[ch] is not None) else self._note_idx(ch)
            # if a delayed NoteOn for ch is still queued, match its note_idx
            for item in self._delay_q:
                if item[2] == ch and item[3]:
                    idx = item[5]
        if d_ms <= 0 and not any(item[2] == ch for item in self._delay_q):
            self._emit(ch, on, t_edge, t_edge, idx)
            return
        due_ms = t_edge + (d_ms if d_ms > 0 else 0)
        if len(self._delay_q) >= DELAY_QUEUE_MAX:
            self._delay_q.pop(0)
            self.delay_drops += 1
        self._delay_seq += 1
        self._delay_q.append((due_ms, self._delay_seq, ch, on, t_edge, idx))

    def flush_delayed(self, now=None):
        """Emit all queued delayed MIDI events with due_ms <= now, in
        (due_ms, seq) order.  Non-blocking; cheap when queue is empty.
        -> number of events emitted."""
        if not self._delay_q:
            return 0
        now_ms = self.clock_ms() if now is None else now
        due = []
        keep = []
        for item in self._delay_q:
            if now_ms - item[0] >= 0:
                due.append(item)
            else:
                keep.append(item)
        if not due:
            return 0
        self._delay_q = keep
        due.sort()
        for due_ms, _seq, ch, on, t_edge, idx in due:
            self._emit(ch, on, t_edge, due_ms, idx)
        return len(due)

    def _emit(self, ch, on, t_edge, t_stamp, note_idx):
        """Emit one note immediately to every MIDI port and record its mark.
        t_stamp: timestamp sent in the stroke SysEx (t_edge + delay_ms, i.e.
        scheduled strike time so StampClock offset stays accurate)."""
        went = False                     # did any port take it (marks)
        if self.outputs:
            # midi_ports.open_outputs order: 5-pin first.  MidiOut.send never
            # raises, so one port's failure cannot skip another.
            for out in self.outputs:
                if out.send(note_idx, on, t_stamp):
                    went = True
            note = self.notes[note_idx] if note_idx < len(self.notes) else (
                self.outputs[0].notes[note_idx] if note_idx < len(self.outputs[0].notes) else 0)
        else:
            note = self.notes[note_idx]
            try:
                if self._send_fn is not None:
                    self._send_fn(ch, note, on)
                elif self.midi is not None:
                    self.midi.send(_note_msg(note, on))
                went = self._send_fn is not None or self.midi is not None
                if on and self.stamp is not None:
                    self.stamp.stroke(note_idx + 1, t_stamp)
            except Exception as e:          # never out of the sense loop
                self.send_errors += 1
                if self.send_errors % SEND_ERR_LOG_EVERY == 1:
                    print("midi: send failed (%d so far): %r" % (self.send_errors, e))
        if 0 <= ch < self.n:
            self._midi_on[ch] = bool(on)
            self._midi_on_idx[ch] = note_idx if on else None
        if self.marks is not None:
            self._mark(ch, on, note, t_edge, went)
        has_out = self.outputs or self.midi or self._send_fn
        print("%.3f ch %d %s %d%s" % (time.monotonic(), ch + 1, "ON" if on else "OFF", note,
                                       "" if has_out else " (no midi)"))

    def _mark(self, ch, on, note, t_edge, went):
        """Record a note that has been sent: when it was handed to MIDI, and
        how long after the sense edge (t_edge) that was.  Never raises."""
        try:
            t_sent = self.clock_ms()
            self.marks.record(ch, on, note, VEL_ON if on else VEL_OFF,
                              t_sent, t_sent - t_edge, went)
        except Exception:
            self.mark_errors += 1

    def edge(self, ch, held, t_ms=None):
        """One sense edge on channel ch (held = beam state after it), at
        t_ms (int ms on clock_ms's scale: the edge's own keypad stamp,
        extended).  t_ms None = now."""
        if not self.running or ch not in self.heads or held == self.prev_held[ch]:
            return
        if ch in self.dark or ch in self.settling:
            return                         # laser off / settling: not a bell
        trip = held != self.rest_held[ch]
        if trip and not self.sounding[ch]:
            now = self.clock_ms() if t_ms is None else t_ms
            last = self.on_at[ch]
            if last is not None and now - last < self.min_gap_ms:
                self.prev_held[ch] = held      # double: no note, no stroke
                return
            self.on_at[ch] = now
            self.sounding[ch] = True
            self.strokes[ch] += 1
            self._send(ch, True, now)
        elif (not trip) and self.sounding[ch]:
            self.sounding[ch] = False
            self._send(ch, False, t_ms)
        self.prev_held[ch] = held

    def lasers_off(self):
        """1-based channels whose laser the user switched off."""
        return sorted(c + 1 for c in self.dark)

    def tripped(self):
        return set(ch for ch in self.heads if self.sounding[ch])

    def note(self, ch, on, t_ms=None):
        """Send ch's bell note on or off outside the laser-head logic: a
        trigger plug press plays the same note its channel's bell would.
        t_ms: the press's edge stamp, for the NoteOn's stamp SysEx."""
        if 0 <= ch < self.n:
            self._send(ch, on, t_ms)

    def send_cc(self, cc, value):
        """One Control Change to every MIDI output (5-pin first, then USB),
        each on its own channel.  -> True if any port took it."""
        went = False
        if self.outputs:
            for out in self.outputs:
                if out.send_cc(cc, value):
                    went = True
            return went
        try:
            if self.midi is not None:
                from midi_ports import cc_msg
                self.midi.send(cc_msg(cc, value))
                went = True
        except Exception as e:          # never out of the command path
            self.send_errors += 1
            if self.send_errors % SEND_ERR_LOG_EVERY == 1:
                print("midi: cc send failed (%d so far): %r" % (self.send_errors, e))
        return went

    def set_midi_vol(self, volume=None, mute=None, force=False):
        """Set the Zynthian volume (0..MIDI_CC_MAX) and / or mute (bool); None
        leaves that one as it is.  Sends only what changed, so moving the
        volume slider never sends MIDI_CC_MUTE (which Zynthian MIDI-learn
        could take for something else):
          only the volume changed -> MIDI_CC_VOLUME only
          only the mute changed   -> MIDI_CC_MUTE, then MIDI_CC_VOLUME (reconfirm)
          both changed            -> MIDI_CC_MUTE, then MIDI_CC_VOLUME
          nothing changed         -> nothing
        force=True (startup / resync) sends both.
        CC 7 is always the real pointer volume (never forced to 0 by mute).
        Allowed while ringing."""
        from midi_ports import (MIDI_CC_MAX, MIDI_CC_MUTE, MIDI_CC_VOLUME,
                                MIDI_MUTE_OFF, MIDI_MUTE_ON, MIDI_VOLUME_MIN)
        was_vol, was_muted = self.midi_volume, self.midi_muted
        if volume is not None:
            self.midi_volume = max(MIDI_VOLUME_MIN, min(MIDI_CC_MAX, int(volume)))
        if mute is not None:
            self.midi_muted = bool(mute)
        vol_changed = self.midi_volume != was_vol
        mute_changed = self.midi_muted != was_muted
        if force or mute_changed:
            self.send_cc(MIDI_CC_MUTE, MIDI_MUTE_ON if self.midi_muted else MIDI_MUTE_OFF)
            # reconfirm the current pointer volume after any mute change
            self.send_cc(MIDI_CC_VOLUME, self.midi_volume)
        elif force or vol_changed:
            self.send_cc(MIDI_CC_VOLUME, self.midi_volume)
        return self.midi_volume, self.midi_muted

    def midi_busy(self):
        """True while a bell sounds or a delayed MIDI note is still waiting."""
        return any(self.sounding) or bool(self._delay_q)

    def clock(self):
        """Sense loop, after the edges: drain any due delayed notes, and send
        a stamp clock message when none has gone for a while.  Cheap when idle."""
        if self._delay_q:
            self.flush_delayed()
        if self.outputs:
            for out in self.outputs:
                out.clock()
        elif self.stamp is not None:
            self.stamp.clock()

    def stop(self):
        """Notes off, lasers off (before a rescan or at exit)."""
        for ch in range(self.n):
            if self.sounding[ch]:
                self.sounding[ch] = False
            self._cancel_channel_delayed(ch)
            self.lasers[ch].duty_cycle = 0
        self._delay_q = []
        self.running = False

    def status(self):
        st = {"running": self.running,
              "heads": dict((c + 1, k) for c, k in self.heads.items()),
              "strokes": list(self.strokes), "sounding": sorted(self.tripped())}
        if self.dark:
            st["lasers_off"] = self.lasers_off()
        if self.laser_only:
            st["laser_only"] = sorted(c + 1 for c in self.laser_only)
        if self.outputs:
            st["midi"] = dict((out.name, out.status()) for out in self.outputs)
        elif self.stamp is not None:
            st["stamp"] = self.stamp.status()
        return st



# Startup / slow-Zynthian resync of the Zynthian sound (CC 102 + CC 7).
# The Pico boots in about 2 s, Zynthian in about 30-60 s, so the boot send
# can be missed: send again at these seconds after the boot send ...
MIDI_VOL_RESYNC_AT_S = (15, 30, 60)
# ... then every this many seconds, for as long as the Pico runs.
MIDI_VOL_RESYNC_EVERY_S = 60
MS_PER_S = 1000


class MidiVolResync:
    """Re-sends the current Zynthian volume and mute (both CCs, force) on a
    gentle schedule.  step() is called from a background task, never the
    sense loop, and sends nothing while a bell sounds or a delayed note
    waits (midi_busy): a due resync then waits for the next idle step."""

    def __init__(self, ring, start_ms):
        self.ring = ring
        self.start_ms = start_ms
        self.next_boot = 0          # index into MIDI_VOL_RESYNC_AT_S
        self.last_ms = start_ms     # last send (the boot send at start)
        self.sent = 0

    def due(self, now_ms):
        since_start = now_ms - self.start_ms
        if self.next_boot < len(MIDI_VOL_RESYNC_AT_S):
            return since_start >= MIDI_VOL_RESYNC_AT_S[self.next_boot] * MS_PER_S
        return now_ms - self.last_ms >= MIDI_VOL_RESYNC_EVERY_S * MS_PER_S

    def step(self, now_ms):
        """-> True if it re-sent now."""
        if not self.due(now_ms) or self.ring.midi_busy():
            return False
        self.ring.set_midi_vol(force=True)
        self.sent += 1
        self.last_ms = now_ms
        while self.next_boot < len(MIDI_VOL_RESYNC_AT_S) and \
                now_ms - self.start_ms >= MIDI_VOL_RESYNC_AT_S[self.next_boot] * MS_PER_S:
            self.next_boot += 1
        return True

if __name__ == "__main__" or __name__ == "<module>":
    # Standalone: concentrator.py does the setup, then rings.
    import concentrator
    concentrator.run()
