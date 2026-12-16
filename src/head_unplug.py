# head_unplug.py -- a head pulled out of its socket while the concentrator
# runs.  Without this a channel the survey called a head stayed a head until
# a reboot: its plug coming out only looked like edges (strokes, DOUBLEs,
# MIDI notes).  The tell is the laser current, never the sense line: a
# stroke (beam broken, a bell stood) leaves the laser lit and its current
# where it was; a head out of its socket draws none.
#
# The current is only read when tune.Tuner.may_adjust says a head may be
# measured (tower quiet, awake only for stuck heads, or a bench lease) and
# the survey is idle -- the same rule as every other laser-current reading.
# While the tower rings nothing is read: an unplug is found once it is quiet.
#
# This module is the state: one reading per head at most every
# UNPLUG_CHECK_S, and a head is "removed" only after UNPLUG_CONFIRM_N low
# readings in a row spanning UNPLUG_CONFIRM_S.  Any good reading, or the
# tower waking (pause), starts the count again.  Leaf: numbers only.
import time

from signal_bands import COUNTS_PER_MA, LASER_EXPECTED_MA, LASER_PRESENT_FRAC

# concentrator HEAD_NAME values whose laser the running ring holds lit
WATCH_NAMES = ("new", "old", "laser")
# Under this on-current the survey would not call it a laser either
# (socket_classify: LASER_EXPECTED_MA * LASER_PRESENT_FRAC): the head is gone.
# Well under concentrator.EMPTY_HEAD_MA (a head back in an empty socket), so
# the two checks cannot flap on one marginal reading.
UNPLUG_MA = LASER_EXPECTED_MA * LASER_PRESENT_FRAC
UNPLUG_CHECK_S = 1.0         # one reading per head at most this often
UNPLUG_CONFIRM_N = 3         # this many low readings in a row ...
UNPLUG_CONFIRM_S = 2.0       # ... spanning at least this long (s)
# A laser driven under this fraction of full: its average current is too
# small to tell from an empty socket, so it is not judged (no reading).
UNPLUG_MIN_DUTY_FRAC = 0.1
FULL = 65535


def on_ma(counts, dark, duty, full=FULL):
    """On-current mA from a GP26 average taken at the running duty (the
    laser chopped by its PWM): above dark, scaled to full drive.  None when
    the duty is too low to judge."""
    if duty is None or duty < full * UNPLUG_MIN_DUTY_FRAC:
        return None
    return max(0, counts - dark) / COUNTS_PER_MA * full / duty


class UnplugWatch:
    """Per channel: when it was last read, and the run of low readings."""

    def __init__(self, n, clock=None):
        self.n = n
        self.clock = clock or time.monotonic   # seconds
        self.last = [None] * n       # clock of the last reading
        self.low_n = [0] * n         # low readings in a row
        self.low_from = [None] * n   # clock of the first of them
        self.reads = 0               # readings taken this boot
        self.dips = 0                # low runs that ended in a good reading
        self.removed = 0             # heads found removed this boot

    def due(self, ch, now):
        t = self.last[ch]
        return t is None or now - t >= UNPLUG_CHECK_S or now < t

    def reading(self, ch, ma, now):
        """One on-current reading.  -> True when this one confirms the head
        is out (the run is then cleared: the caller acts once)."""
        self.last[ch] = now
        self.reads += 1
        if ma >= UNPLUG_MA:
            if self.low_n[ch]:
                self.dips += 1
            self.low_n[ch], self.low_from[ch] = 0, None
            return False
        if not self.low_n[ch]:
            self.low_from[ch] = now
        self.low_n[ch] += 1
        if self.low_n[ch] >= UNPLUG_CONFIRM_N and now - self.low_from[ch] >= UNPLUG_CONFIRM_S:
            self.removed += 1
            self.forget(ch)
            return True
        return False

    def span(self, ch, now):
        """Seconds the current run of low readings has lasted (0: none)."""
        t = self.low_from[ch]
        return 0.0 if t is None else now - t

    def forget(self, ch):
        self.last[ch] = None
        self.low_n[ch], self.low_from[ch] = 0, None

    def pause(self):
        """Readings are not allowed now (the tower woke, a survey): no run
        carries across the gap."""
        for ch in range(self.n):
            if self.low_n[ch]:
                self.low_n[ch], self.low_from[ch] = 0, None

    def status(self):
        return {"reads": self.reads, "dips": self.dips, "removed": self.removed,
                "low": list(self.low_n)}
