#!/usr/bin/env python3
"""Usage: python patch_scanner.py signal_scanner.py
Creates signal_scanner.py.bak and applies the fixes in place.
Every edit must match exactly once, otherwise nothing is written."""
import re
import shutil
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "signal_scanner.py"
src = open(path, encoding="utf-8").read()

EDITS = [
    # 1) Fib OTE: correct retracement direction + only use the leg matching the side
    (
        '''        span = hi - lo
        if span <= 0:
            continue

        for r_lbl, r_val in ratios:
            lvl = lo + r_val * span
''',
        '''        span = hi - lo
        if span <= 0:
            continue
        # LONG retraces an UP leg, SHORT retraces a DOWN leg
        if (side == "LONG") != (lg["dir"] == "UP"):
            continue

        for r_lbl, r_val in ratios:
            lvl = hi - r_val * span if side == "LONG" else lo + r_val * span
''',
    ),
    # 2) MSS must be evaluated on the same timeframe as the sweep
    (
        '''    mss_obj = detect_displacement_mss(d15, side, sweep_obj) or detect_displacement_mss(d5, side, sweep_obj)
''',
        '''    if sweep_obj:
        mss_obj = detect_displacement_mss(D[sweep_obj["tf"]], side, sweep_obj)
    else:
        mss_obj = detect_displacement_mss(d15, side, None) or detect_displacement_mss(d5, side, None)
''',
    ),
    # 3) MIN_STOP_PCT was overridden by a hard-coded 0.85
    (
        "min_dist = max(entry * max(MIN_STOP_PCT, 0.85) / 100.0, 0.90 * atr15, buf_atr * atr15)",
        "min_dist = max(entry * MIN_STOP_PCT / 100.0, 0.90 * atr15, buf_atr * atr15)",
    ),
    # 4) RR was double counted (opportunity + risk pillars)
    (
        '''    if rr1 >= 2.0:
        opp += 3.0
    opp = _clamp(opp)
''',
        '''    opp = _clamp(opp)
''',
    ),
    # 5) Stricter trigger: require a liquidity event (Sweep or LIT) by default
    (
        'MIN_MOMENTUM_ABS = _env_float("MIN_MOMENTUM_ABS", 0.85)',
        'MIN_MOMENTUM_ABS = _env_float("MIN_MOMENTUM_ABS", 0.85)\n'
        'REQUIRE_LIQ_EVENT = os.getenv("REQUIRE_LIQ_EVENT", "1").strip().lower() in ("1", "true", "yes")',
    ),
    (
        '''    trigger_ok = confluence or bool(zone and fib_conf) or (
        bool(sweep_obj or mss_obj or lit_obj) and bool(zone or fib_pick)
    )
''',
        '''    if REQUIRE_LIQ_EVENT:
        trigger_ok = confluence or (bool(sweep_obj or lit_obj) and bool(zone or fib_pick))
    else:
        trigger_ok = confluence or bool(zone and fib_conf) or (
            bool(sweep_obj or mss_obj or lit_obj) and bool(zone or fib_pick)
        )
''',
    ),
    # 6) split_message: never emit an empty chunk
    (
        '''        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
''',
        '''        if len(cur) + len(line) + 1 > limit:
            if cur:
                chunks.append(cur)
            cur = line
''',
    ),
    # 7) Do not swallow formatting errors silently
    (
        '''        except Exception:
            lines.append("%s: خطا''',
        '''        except Exception:
            log.exception("analysis format failed for %s", r.get("symbol"))
            lines.append("%s: خطا''',
    ),
]

for old, new in EDITS:
    n = src.count(old)
    if n != 1:
        sys.exit("FAILED: expected 1 match, found %d for:\n%s" % (n, old[:120]))
    src = src.replace(old, new)

# 8) Invalidation text must match how sizing works (price touches SL)
pat = re.compile(r'"ابطال: [^"\n]*" % \("زیر" if long else "بالای", fmt_price\(sl\)\)')
if len(pat.findall(src)) != 1:
    sys.exit("FAILED: invalidation line not found exactly once")
src = pat.sub(
    '"ابطال و حد ضرر: لمس قیمت %s (%s ورود)" % (fmt_price(sl), "زیر" if long else "بالای")',
    src,
)

shutil.copyfile(path, path + ".bak")
open(path, "w", encoding="utf-8").write(src)
print("OK: patched %s (backup: %s.bak)" % (path, path))
