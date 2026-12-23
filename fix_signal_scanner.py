#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Step 2: rewrites signal_scanner.py in place (backup: signal_scanner.py.bak)."""
import re
import shutil
import sys

PATH = sys.argv[1] if len(sys.argv) > 1 else "signal_scanner.py"

with open(PATH, encoding="utf-8") as f:
    src = f.read()


def fail(what):
    sys.exit("STOP: '%s' not found as expected. Nothing was changed." % what)


def replace_between(start, end, new):
    global src
    i = src.find(start)
    j = src.find(end, i + 1)
    if i < 0 or j < 0:
        fail(start.strip())
    src = src[:i] + new + src[j:]


def replace_once(old, new):
    global src
    if src.count(old) != 1:
        fail(old.strip().splitlines()[0])
    src = src.replace(old, new)


# 1) call the engine correctly (no more silent empty results)
replace_between("def _call_engine(", "def _build_chart_intel(", "")
replace_between(
    "    sr15 = _call_engine(",
    "    supports = sr15.get(",
    """    sr15, sr1h = detect_key_sr_levels(d15), detect_key_sr_levels(d1)
    phase15, phase1h = detect_market_phase(d15), detect_market_phase(d1)
    lit_long = detect_lit_setup(d15, "LONG") or detect_lit_setup(D["5m"], "LONG")
    lit_short = detect_lit_setup(d15, "SHORT") or detect_lit_setup(D["5m"], "SHORT")
    fib1h, fib15 = compute_fib_levels(d1), compute_fib_levels(d15)

""",
)

# 2) no invented targets
src, count = re.subn(r'(?m)^[ \t]*cands\.append\(\("هدف گام.*\n', "", src)
if count != 6:
    fail("artificial targets")
replace_between(
    "    targets = _build_targets(D, side, entry, sl, leg)\n",
    "    tp1_lbl, tp1, rr1 = targets[0]",
    """    targets = _build_targets(D, side, entry, sl, leg)
    if not targets:
        return no("هدف واقعی با RR کافی نیست یا مقاومت/حمایت 1H/4H نزدیک است")

""",
)

# 3) a near 1H/4H obstacle rejects the setup instead of being skipped
replace_once(
    """        if ratio < MIN_RR1_NET or ratio > MAX_TP_RR:
            continue
""",
    """        ahead = lvl > entry if side == "LONG" else lvl < entry
        if ahead and not selected and ratio < MIN_RR1_NET and lbl.endswith(("1H", "4H")):
            return []
        if ratio < MIN_RR1_NET or ratio > MAX_TP_RR:
            continue
""",
)

# 4) reject fast moves instead of using the old close
replace_once(
    """    if abs(price - last_close) / last_close > 0.02:
        price = last_close
""",
    """    if abs(price - last_close) / last_close > 0.02:
        raise ScanError("%s: حرکت تند (بیش از 2%%)، سیگنال رد شد" % symbol)
""",
)

replace_once("import inspect\n", "")

compile(src, PATH, "exec")  # syntax check before writing
shutil.copy2(PATH, PATH + ".bak")
with open(PATH, "w", encoding="utf-8") as f:
    f.write(src)
print("OK: %s updated, backup in %s.bak" % (PATH, PATH))
