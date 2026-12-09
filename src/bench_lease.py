"""
bench_lease.py -- "Ignore tower (bench)": a lease that lifts the tower-quiet
refusals while a person is at the sandheads page with a rotating reflector
(sandtest) on the bench, where the tower always reads live.

One small object, owned by the scope (align_scope.Aligner), read by the
tower-side predicate (tune.Tuner.adjust_via, the ONE answer to "may a head
be changed or measured now?").  It rides on the scope's keep-alive: every
scope request from the page renews it, and it lapses by itself when the
keep-alive does (the page left, the tab closed, the link died), when the
scope stops, or on a reboot.  RAM only: never in settings.json or NVM.

It lifts ONLY the adjustment and measurement refusals.  Stroke detection,
MIDI and the survey checks are not touched by it.  While it is held a
laser-current measurement (the mux, a ~4 ms GP26 burst) can run during
strokes: for the bench, not for a tower in use.
"""

# why the tower side lets a head be changed / measured (tune.Tuner.adjust_via)
ADJ_QUIET = "quiet"      # the tower is inactive
ADJ_STUCK = "stuck"      # awake only because of stuck heads (stuck.py)
ADJ_BENCH = "bench"      # a lease is held


class BenchLease:
    def __init__(self, keepalive_ms, log=print):
        self.keepalive_ms = keepalive_ms     # the scope keep-alive (align_scope.KEEPALIVE_MS)
        self.log = log
        self.held = False
        self.renewed = 0                     # clock ms of the last scope request
        self.taken = 0                       # leases taken this boot
        self.lapsed = 0                      # ... and ended

    def _say(self, text):
        try:
            self.log(text)
        except Exception:
            pass

    def take(self, now):
        """True if newly taken (False: already held, only renewed)."""
        self.renewed = now
        if self.held:
            return False
        self.held = True
        self.taken += 1
        self._say("bench: tower ignored (adjusting and measuring allowed while strokes "
                  "are in progress; lapses with the page's keep-alive)")
        return True

    def renew(self, now):
        if self.held:
            self.renewed = now

    def drop(self, why):
        """End it (page asked, scope stopped, keep-alive lapsed).  True if it was held."""
        if not self.held:
            return False
        self.held = False
        self.lapsed += 1
        self._say("bench: tower listened to again (%s)" % why)
        return True

    def expire(self, now):
        """Called every align tick: lapse when the keep-alive has."""
        if self.held and now - self.renewed > self.keepalive_ms:
            self.drop("keep-alive lapsed")
