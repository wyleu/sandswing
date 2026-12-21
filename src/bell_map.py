"""
bell_map.py -- channel-to-bell mapping and per-channel MIDI delay in the
Pico's NVM (microcontroller.nvm).

Each concentrator channel (1..8, 0-based index 0..7) maps to a bell
number (1..8, default identity [1,2,3,4,5,6,7,8]) and a non-blocking
MIDI stroke delay in milliseconds (0..2000, default [0]*8).

Stored right after head_store's NVM region (NVM_OFFSET = 128, NVM_SIZE = 64;
head_store occupies 0..127, watchdog_guard occupies the last 4 bytes):
  0  MAGIC (2: b"BM")   2  NVM_VERSION (1)   3  SLOTS (1: 8)
  4  SLOTS bytes: channel -> bell (1..8)
 12  SLOTS * 2 bytes: per-channel delay_ms, u16 LE (0..2000)
 28  CRC-16/CCITT (head_store.crc16) of bytes 0..27, u16 LE
Total NVM_USED_B = 30 bytes (<= NVM_SIZE = 64).

Quiet-write rule: RAM updates take effect immediately, but NVM writes
(flash erase + program) only happen while the tower is quiet
(tower == "inactive").  If updated while ringing, dirty stays True and
flush_if_quiet(True) persists it as soon as the tower goes quiet.
"""

from head_store import (
    NVM_OFFSET as HEAD_NVM_OFFSET,
    NVM_SIZE as HEAD_NVM_SIZE,
    WATCHDOG_MARK_B,
    CRC_B,
    U16_B,
    BYTE,
    BITS,
    crc16,
    _u16,
    _put16,
)

NVM_OFFSET = HEAD_NVM_OFFSET + HEAD_NVM_SIZE   # 128: immediately after head_store
NVM_SIZE = 64                                   # reserved bytes from NVM_OFFSET
MAGIC = b"BM"
NVM_VERSION = 1
SLOTS = 8
BELL_MIN = 1
BELL_MAX = 8
DELAY_MIN_MS = 0
DELAY_MAX_MS = 2000
DEFAULT_MAP = (1, 2, 3, 4, 5, 6, 7, 8)
DEFAULT_DELAYS = (0, 0, 0, 0, 0, 0, 0, 0)

HDR_B = 4
MAP_B = SLOTS
DELAY_B = SLOTS * U16_B
MAP_AT = HDR_B
DELAY_AT = HDR_B + MAP_B
NVM_USED_B = HDR_B + MAP_B + DELAY_B + CRC_B   # 30 bytes


def validate_map(bell_map):
    """Validate an 8-element channel->bell list (ints 1..8, no bools).
    -> list of 8 ints.  Raises ValueError on bad input."""
    if not isinstance(bell_map, (list, tuple)) or len(bell_map) != SLOTS:
        raise ValueError("bad map length")
    out = []
    for b in bell_map:
        if isinstance(b, bool) or not isinstance(b, int) or not BELL_MIN <= b <= BELL_MAX:
            raise ValueError("bad bell")
        out.append(b)
    return out


def validate_delays(delay_ms):
    """Validate an 8-element delay_ms list (ints 0..2000, no bools);
    None -> [0]*8.  -> list of 8 ints.  Raises ValueError on bad input."""
    if delay_ms is None:
        return list(DEFAULT_DELAYS)
    if not isinstance(delay_ms, (list, tuple)) or len(delay_ms) != SLOTS:
        raise ValueError("bad delay_ms length")
    out = []
    for d in delay_ms:
        if isinstance(d, bool) or not isinstance(d, int) or not DELAY_MIN_MS <= d <= DELAY_MAX_MS:
            raise ValueError("bad delay_ms")
        out.append(d)
    return out


class BellMapStore:
    """Channel->bell map and per-channel delay_ms, backed by NVM."""

    def __init__(self, nvm):
        self.nvm = nvm
        self.bell_map = list(DEFAULT_MAP)
        self.delay_ms = list(DEFAULT_DELAYS)
        self.state = "none"         # ok / empty / bad ... / none (no NVM)
        self.writes = 0
        self.dirty = False
        if nvm is None:
            return
        if NVM_OFFSET + NVM_SIZE > len(nvm) - WATCHDOG_MARK_B or NVM_USED_B > NVM_SIZE:
            self.nvm = None
            self.state = "nvm too small"
            return
        self.load()

    def _reset_defaults(self):
        self.bell_map = list(DEFAULT_MAP)
        self.delay_ms = list(DEFAULT_DELAYS)

    def load(self):
        self._reset_defaults()
        if self.nvm is None:
            return
        try:
            b = bytes(self.nvm[NVM_OFFSET:NVM_OFFSET + NVM_USED_B])
        except Exception:
            self.state = "unreadable"
            return
        if b[0:2] != MAGIC:
            self.state = "empty"
            return
        if b[2] != NVM_VERSION or b[3] != SLOTS:
            self.state = "bad version"
            return
        end = NVM_USED_B - CRC_B
        if crc16(b, end) != _u16(b, end):
            self.state = "bad checksum"
            return
        bmap = [b[MAP_AT + i] for i in range(SLOTS)]
        delays = [_u16(b, DELAY_AT + i * U16_B) for i in range(SLOTS)]
        try:
            bmap = validate_map(bmap)
            delays = validate_delays(delays)
        except ValueError:
            self.state = "bad values"
            return
        self.bell_map = bmap
        self.delay_ms = delays
        self.state = "ok"

    def image(self, bell_map, delay_ms):
        b = bytearray(NVM_USED_B)
        b[0] = MAGIC[0]
        b[1] = MAGIC[1]
        b[2] = NVM_VERSION
        b[3] = SLOTS
        for i in range(SLOTS):
            b[MAP_AT + i] = bell_map[i] & BYTE
            _put16(b, DELAY_AT + i * U16_B, delay_ms[i])
        end = NVM_USED_B - CRC_B
        _put16(b, end, crc16(b, end))
        return b

    def _write(self, bell_map, delay_ms):
        """One slice write, then read back.  -> None or why."""
        if self.nvm is None:
            return "not saved: no NVM"
        img = self.image(bell_map, delay_ms)
        self.nvm[NVM_OFFSET:NVM_OFFSET + NVM_USED_B] = img
        self.writes += 1
        self.load()
        if self.state != "ok" or self.bell_map != bell_map or self.delay_ms != delay_ms:
            return "not saved: read back differs"
        self.dirty = False
        return None

    def set(self, bell_map, delay_ms=None, quiet=True):
        """Validate, apply in RAM immediately, and persist to NVM if quiet.
        When quiet is False, marks dirty=True so flush_if_quiet() writes later.
        -> None on success (saved or deferred), or error string."""
        bmap = validate_map(bell_map)
        delays = validate_delays(delay_ms)
        self.bell_map = bmap
        self.delay_ms = delays
        if self.nvm is None:
            self.dirty = False
            return None
        if not quiet:
            self.dirty = True
            return None
        return self._write(bmap, delays)

    def flush_if_quiet(self, quiet):
        """If a write was deferred while ringing and the tower is now quiet,
        persist it once.  -> None or error string."""
        if not self.dirty or not quiet:
            return None
        return self._write(list(self.bell_map), list(self.delay_ms))

    def brief(self):
        return {"state": self.state, "bm": list(self.bell_map),
                "bd": list(self.delay_ms), "dirty": self.dirty}


def open_bell_map(log=print):
    try:
        import microcontroller
        nvm = microcontroller.nvm
    except (ImportError, AttributeError):
        nvm = None
    try:
        st = BellMapStore(nvm)
    except Exception as e:
        log("bell map off: %r" % e)
        return None
    log("bell map (NVM): %s, map %s, delay_ms %s" % (st.state, st.bell_map, st.delay_ms))
    return st
