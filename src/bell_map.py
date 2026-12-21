"""
bell_map.py -- channel-to-bell mapping and per-channel MIDI delay in the
Pico's NVM (microcontroller.nvm).

Each concentrator channel (1..8, 0-based index 0..7) maps to a bell
number (1..8, default identity [1,2,3,4,5,6,7,8]) and a non-blocking
MIDI stroke delay in milliseconds (0..2000, default [0]*8).

Stored right after head_store's NVM region (NVM_OFFSET = 128, NVM_SIZE = 64;
head_store occupies 0..127, watchdog_guard occupies the last 4 bytes):
  0  MAGIC (2: b"BM")   2  NVM_VERSION (2)   3  SLOTS (1: 8)
  4  SLOTS bytes: channel -> bell (1..8)
 12  SLOTS * 2 bytes: per-channel delay_ms, u16 LE (0..2000)
 28  midi_vol (1: Zynthian volume 0..127)
 29  midi_mute (1: 0 not muted, 1 muted)
 30  CRC-16/CCITT (head_store.crc16) of bytes 0..29, u16 LE
Total NVM_USED_B = 32 bytes (<= NVM_SIZE = 64).

Version 1 (sw-bellmap-v1) had no midi_vol / midi_mute: its CRC-16 is at
bytes 28..29 and it is V1_USED_B = 30 bytes long.  A valid version 1 image
loads with its saved map and delays, and midi_vol / midi_mute at their
defaults (DEFAULT_MIDI_VOL, DEFAULT_MIDI_MUTE); the next write (a change)
stores version 2.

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
NVM_VERSION = 2
NVM_VERSION_V1 = 1                              # bellmap + delay_ms only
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
MIDI_VOL_B = 1
MIDI_MUTE_B = 1
MIDI_VOL_AT = HDR_B + MAP_B + DELAY_B          # 28
MIDI_MUTE_AT = MIDI_VOL_AT + MIDI_VOL_B        # 29
NVM_USED_B = MIDI_MUTE_AT + MIDI_MUTE_B + CRC_B   # 32 bytes
V1_USED_B = HDR_B + MAP_B + DELAY_B + CRC_B       # 30 bytes
V1_CRC_AT = V1_USED_B - CRC_B                     # 28

# Zynthian sound defaults (the same as midi_ports.MIDI_VOLUME_DEFAULT / not muted)
DEFAULT_MIDI_VOL = 100
DEFAULT_MIDI_MUTE = False
MIDI_VOL_MIN = 0
MIDI_VOL_MAX = 127
MIDI_MUTE_OFF_B = 0
MIDI_MUTE_ON_B = 1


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


def validate_sound(midi_vol, midi_mute):
    """Validate midi_vol (int 0..127, no bool) and midi_mute (bool or 0 / 1).
    None -> the default.  -> (vol, mute bool).  Raises ValueError."""
    if midi_vol is None:
        midi_vol = DEFAULT_MIDI_VOL
    if isinstance(midi_vol, bool) or not isinstance(midi_vol, int) \
            or not MIDI_VOL_MIN <= midi_vol <= MIDI_VOL_MAX:
        raise ValueError("bad midi_vol")
    if midi_mute is None:
        midi_mute = DEFAULT_MIDI_MUTE
    if midi_mute not in (False, True, MIDI_MUTE_OFF_B, MIDI_MUTE_ON_B):
        raise ValueError("bad midi_mute")
    return midi_vol, bool(midi_mute)


class BellMapStore:
    """Channel->bell map, per-channel delay_ms and the Zynthian sound
    (midi_vol, midi_mute), backed by NVM."""

    def __init__(self, nvm):
        self.nvm = nvm
        self.bell_map = list(DEFAULT_MAP)
        self.delay_ms = list(DEFAULT_DELAYS)
        self.midi_vol = DEFAULT_MIDI_VOL
        self.midi_mute = DEFAULT_MIDI_MUTE
        self.version = None         # NVM version loaded (1 or 2), None if none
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
        self.midi_vol = DEFAULT_MIDI_VOL
        self.midi_mute = DEFAULT_MIDI_MUTE
        self.version = None

    def load(self):
        self._reset_defaults()
        if self.nvm is None:
            return
        try:
            b = bytes(self.nvm[NVM_OFFSET:NVM_OFFSET + NVM_USED_B])
        except Exception:
            self.state = "unreadable"
            return
        if b[0:len(MAGIC)] != MAGIC:
            self.state = "empty"
            return
        ver = b[len(MAGIC)]
        if ver not in (NVM_VERSION_V1, NVM_VERSION) or b[len(MAGIC) + 1] != SLOTS:
            self.state = "bad version"
            return
        crc_at = V1_CRC_AT if ver == NVM_VERSION_V1 else NVM_USED_B - CRC_B
        if crc16(b, crc_at) != _u16(b, crc_at):
            self.state = "bad checksum"
            return
        bmap = [b[MAP_AT + i] for i in range(SLOTS)]
        delays = [_u16(b, DELAY_AT + i * U16_B) for i in range(SLOTS)]
        if ver == NVM_VERSION_V1:
            vol, mute = DEFAULT_MIDI_VOL, DEFAULT_MIDI_MUTE
        else:
            vol, mute = b[MIDI_VOL_AT], b[MIDI_MUTE_AT]
        try:
            bmap = validate_map(bmap)
            delays = validate_delays(delays)
            vol, mute = validate_sound(vol, mute)
        except ValueError:
            self.state = "bad values"
            return
        self.bell_map = bmap
        self.delay_ms = delays
        self.midi_vol = vol
        self.midi_mute = mute
        self.version = ver
        self.state = "ok"

    def image(self, bell_map, delay_ms, midi_vol=DEFAULT_MIDI_VOL,
              midi_mute=DEFAULT_MIDI_MUTE):
        """A version 2 image of all four values."""
        b = bytearray(NVM_USED_B)
        b[0] = MAGIC[0]
        b[1] = MAGIC[1]
        b[len(MAGIC)] = NVM_VERSION
        b[len(MAGIC) + 1] = SLOTS
        for i in range(SLOTS):
            b[MAP_AT + i] = bell_map[i] & BYTE
            _put16(b, DELAY_AT + i * U16_B, delay_ms[i])
        b[MIDI_VOL_AT] = midi_vol & BYTE
        b[MIDI_MUTE_AT] = MIDI_MUTE_ON_B if midi_mute else MIDI_MUTE_OFF_B
        end = NVM_USED_B - CRC_B
        _put16(b, end, crc16(b, end))
        return b

    def _current_image(self):
        return self.image(self.bell_map, self.delay_ms, self.midi_vol, self.midi_mute)

    def _stored_same(self, img):
        """True if NVM already holds exactly this version 2 image."""
        if self.state == "empty":
            # nothing stored: the defaults are what an empty NVM means
            return bytes(img) == bytes(self.image(DEFAULT_MAP, DEFAULT_DELAYS))
        if self.state != "ok" or self.version != NVM_VERSION:
            return False
        try:
            return bytes(self.nvm[NVM_OFFSET:NVM_OFFSET + NVM_USED_B]) == bytes(img)
        except Exception:
            return False

    def _write(self):
        """One slice write of the RAM values, then read back.  Skipped (no
        flash write) when NVM already holds exactly these values as version 2.
        -> None or why."""
        if self.nvm is None:
            return "not saved: no NVM"
        img = self._current_image()
        if self._stored_same(img):
            self.dirty = False
            return None
        self.nvm[NVM_OFFSET:NVM_OFFSET + NVM_USED_B] = img
        self.writes += 1
        want = (list(self.bell_map), list(self.delay_ms), self.midi_vol, self.midi_mute)
        self.load()
        got = (self.bell_map, self.delay_ms, self.midi_vol, self.midi_mute)
        if self.state != "ok" or got != want:
            self.bell_map, self.delay_ms, self.midi_vol, self.midi_mute = want
            return "not saved: read back differs"
        self.dirty = False
        return None

    def _persist(self, quiet):
        if self.nvm is None:
            self.dirty = False
            return None
        if self._stored_same(self._current_image()):
            self.dirty = False       # nothing new to store
            return None
        if not quiet:
            self.dirty = True
            return None
        return self._write()

    def set(self, bell_map, delay_ms=None, quiet=True):
        """Validate, apply in RAM immediately, and persist to NVM if quiet.
        When quiet is False, marks dirty=True so flush_if_quiet() writes later.
        midi_vol / midi_mute are kept (and stored with them).
        -> None on success (saved or deferred), or error string."""
        bmap = validate_map(bell_map)
        delays = validate_delays(delay_ms)
        self.bell_map = bmap
        self.delay_ms = delays
        return self._persist(quiet)

    def set_sound(self, midi_vol=None, midi_mute=None, quiet=True):
        """Zynthian volume / mute (None leaves that one as it is): apply in
        RAM, persist to NVM if quiet, defer (dirty) while ringing.  Unchanged
        values never write flash.  -> None, or error string.  Raises
        ValueError on bad input (nothing changed)."""
        vol = self.midi_vol if midi_vol is None else midi_vol
        mute = self.midi_mute if midi_mute is None else midi_mute
        vol, mute = validate_sound(vol, mute)
        self.midi_vol = vol
        self.midi_mute = mute
        return self._persist(quiet)

    def flush_if_quiet(self, quiet):
        """If a write was deferred while ringing and the tower is now quiet,
        persist it once.  -> None or error string."""
        if not self.dirty or not quiet:
            return None
        return self._write()

    def brief(self):
        return {"state": self.state, "bm": list(self.bell_map),
                "bd": list(self.delay_ms), "mv": self.midi_vol,
                "mm": self.midi_mute, "dirty": self.dirty}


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
    log("bell map (NVM): %s, map %s, delay_ms %s, midi_vol %d, midi_mute %s"
        % (st.state, st.bell_map, st.delay_ms, st.midi_vol, st.midi_mute))
    return st
