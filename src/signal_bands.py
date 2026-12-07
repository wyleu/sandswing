# signal_bands.py -- measurement scale and pass bands (first guesses, to be
# tuned on the bench).  Leaf: numbers only.
SENSE_OHMS = 15.0
VREF = 3.3
COUNTS_PER_MA = 65535.0 * SENSE_OHMS * 1e-3 / VREF   # ~297.9 counts/mA
FLOOR_COUNTS = 900        # README: empty port / resting head read 500-900
# Survey laser step (DC, full drive): the module's expected current, and the
# fraction of it that counts as "a laser is there".  The modules are not yet
# metered (~5 mA stated, ~25 mA estimated): with 5.0, 2 mA or more is a laser.
LASER_EXPECTED_MA = 5.0
LASER_PRESENT_FRAC = 0.4
# A survey laser step above this is a short, not a laser (= tune.LASER_MAX_MA)
LASER_FAULT_MA = 60.0

# Loopback plug, path B (Orange -> Green/White), model H, Ron ~0.5-1 k:
#   loaded : GP28 ~0.835*duty, GP26/GP28 ~0.98-0.99; no plug: GP28 ~1.0*duty
LB_RATIO_MIN = 0.5           # GP26/GP28 when looped (Ron up to ~3 k passes)
LB_LOAD_MIN, LB_LOAD_MAX = 0.75, 0.92   # GP28 / unloaded-expected, looped
UNLOADED_MIN = 0.95           # GP28 / expected with no plug
DAC_MAX_RESID = 1311          # 2 % FS: RP2xxx ADC ENOB ~9 bit [inferred]
SWEEP_TOL = 0.12              # fraction-high vs duty, path A sweep
# Trigger plug (Orange <-> Green/White strap + push switch Green -> Blue/White):
# GP28 load must look like a loopback's (>= the "10 k on Orange" band top)
TRIGGER_LOAD_MIN = 0.70
