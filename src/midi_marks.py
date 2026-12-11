"""
midi_marks.py -- the last few MIDI notes the Ring sent, for the sandheads graph.

The graph shows where each note ON and note OFF went out, against the
comparator, threshold and PT level, so the edges can be judged by eye.  The Ring
records each note here AFTER it has handed the note to every MIDI port, so
this can never delay a note; one record is a few array writes, no allocation.

Each record: which head, ON or OFF, the note and velocity, the extended tick ms
(TickClock.now, the clock the Ring and the scope frames share) when the note had
been handed to MIDI, how many ms that was after the sense edge that caused it
(the edge's own keypad stamp; 0 when there was none), and whether any port took
it.  The ring keeps the newest MARKS_N; older ones are overwritten (counted in
.lost when the scope had not yet sent them).

The scope (align_scope.Aligner) sends the records of its head, each as an
AGE (ms before the frame was made) because the page places everything by when
the frame arrived: ages need no shared wall clock and survive the tick wrap.
Pico RAM: about 12 bytes a record, MARKS_N records.
"""
from array import array

MARKS_N = 32                   # records kept (power of two): > 2 s of 8 bells at the 250 ms stroke gap
MARKS_PER_FRAME = 8            # at most this many in one scope frame, oldest first
MARK_MAX_AGE_MS = 5000         # an unsent record older than this is dropped (the page holds a value this long)
LAG_MAX_MS = 65535             # array "H": a longer lag is shown as this
MASK29 = (1 << 29) - 1          # ticks wrap here (as align_scope.MASK29): small ints on the Pico; ages are taken modulo it too
# the order of one record in a frame's "mk" list (the page's MK_* indexes)
MK_AGE, MK_ON, MK_NOTE, MK_VEL, MK_LAG, MK_WENT = range(6)


class MidiMarks:
    def __init__(self, n=MARKS_N):
        if n & (n - 1):
            raise ValueError("marks size must be a power of two")
        self.n = n
        self.count = 0                          # records ever made; record k is number k (1-based)
        self.lost = 0                           # records overwritten before the scope sent them
        self.t = array("I", [0] * n)
        self.lag = array("H", [0] * n)
        self.ch = bytearray(n)
        self.on = bytearray(n)
        self.note = bytearray(n)
        self.vel = bytearray(n)
        self.went = bytearray(n)

    def record(self, ch, on, note, vel, t_sent, lag_ms, went):
        """Never raises for ints; the Ring wraps it anyway.  O(1), no allocation."""
        self.count += 1
        i = (self.count - 1) & (self.n - 1)
        self.t[i] = t_sent & MASK29
        lag = lag_ms if lag_ms > 0 else 0
        self.lag[i] = lag if lag < LAG_MAX_MS else LAG_MAX_MS
        self.ch[i] = ch
        self.on[i] = 1 if on else 0
        self.note[i] = note & 0x7F
        self.vel[i] = vel & 0x7F
        self.went[i] = 1 if went else 0

    def since(self, after, ch, now, limit=MARKS_PER_FRAME, max_age=MARK_MAX_AGE_MS):
        """The records of head ch (0-based) numbered above `after`, oldest
        first, at most `limit`, none older than max_age at `now`.
        -> (list of [age, on, note, vel, lag, went], upto): upto is the number
        to ask `after` next time once these have gone (the last one taken if
        `limit` cut the list short, else everything scanned)."""
        out = []
        oldest = self.count - self.n            # records numbered <= this are overwritten
        if after < oldest:
            self.lost += oldest - after
            after = oldest
        upto = self.count
        mask = self.n - 1
        k = after + 1
        while k <= self.count:
            i = (k - 1) & mask
            k += 1
            if self.ch[i] != ch:
                continue
            age = (now - self.t[i]) & MASK29
            if age > max_age:
                continue
            if len(out) >= limit:
                upto = k - 2                    # this one is for the next frame
                break
            out.append([age, self.on[i], self.note[i], self.vel[i], self.lag[i], self.went[i]])
        return out, upto
