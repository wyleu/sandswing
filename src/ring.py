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
                 outputs=None, marks=None):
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
            self._send(ch, False)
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
            self._send(ch, False)
        self.heads.pop(ch, None)
        self.laser_only.pop(ch, None)
        self.settling.pop(ch, None)
        self.rest_held.pop(ch, None)
        self.prev_held.pop(ch, None)
        self.lasers[ch].duty_cycle = 0

    def settle(self):
        """Sense loop, after the edges: a relit head whose settle is over
        learns its rest level now.  Cheap when none is settling."""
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
        """Note on/off.  An on is a stroke: its stamp SysEx goes right after
        the NoteOn (t_ms: the sense edge's stamp; None = now).  The note is
        recorded in self.marks only after every port has had it."""
        now = self.clock_ms() if t_ms is None else t_ms
        went = False                     # did any port take it (marks)
        if self.outputs:
            # midi_ports.open_outputs order: 5-pin first.  MidiOut.send never
            # raises, so one port's failure cannot skip another.
            for out in self.outputs:
                if out.send(ch, on, now):
                    went = True
            note = self.notes[ch] if ch < len(self.notes) else (
                self.outputs[0].notes[ch] if ch < len(self.outputs[0].notes) else 0)
        else:
            note = self.notes[ch]
            try:
                if self._send_fn is not None:
                    self._send_fn(ch, note, on)
                elif self.midi is not None:
                    self.midi.send(_note_msg(note, on))
                went = self._send_fn is not None or self.midi is not None
                if on and self.stamp is not None:
                    self.stamp.stroke(ch + 1, now)
            except Exception as e:          # never out of the sense loop
                self.send_errors += 1
                if self.send_errors % SEND_ERR_LOG_EVERY == 1:
                    print("midi: send failed (%d so far): %r" % (self.send_errors, e))
        if self.marks is not None:
            self._mark(ch, on, note, now, went)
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

    def clock(self):
        """Sense loop, after the edges: a stamp clock message when none has
        gone for a while (midi_stamp.MidiStamp.clock).  Cheap when not due."""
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
                self._send(ch, False)
            self.lasers[ch].duty_cycle = 0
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


if __name__ == "__main__" or __name__ == "<module>":
    # Standalone: concentrator.py does the setup, then rings.
    import concentrator
    concentrator.run()
