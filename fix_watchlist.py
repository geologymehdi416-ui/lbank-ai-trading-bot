#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Step 3: rewrites watchlist_memory_scanner.py in place (backup: .bak)."""
import shutil
import sys

PATH = sys.argv[1] if len(sys.argv) > 1 else "watchlist_memory_scanner.py"

LOAD_MEMORY = '''def load_memory(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"updated_at": None, "symbols": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("symbols"), dict):
            return data
        raise ValueError("unexpected structure")
    except (OSError, ValueError, TypeError) as exc:
        # Stop instead of overwriting the journal with an empty one
        raise SystemExit(f"cannot read memory file {path}: {exc}")


'''

ADVANCE = '''def _pick_series(D: Dict[str, Any], start_ts: float) -> Optional[Candles]:
    for tf in ("5m", "15m", "1h", "4h"):
        d = D.get(tf)
        if d and len(d["cs"]) and d["cs"].t[0] <= start_ts + 1:
            return d["cs"]
    return None


def _confirm_entry(e: Dict[str, Any], price: float) -> bool:
    """Fill at the confirmation close and recompute RR from that price."""
    cost = 2.0 * FEE_PCT
    risk = abs(price - float(e["sl"])) / price * 100.0
    long = e["side"] == "LONG"

    def rr(tp: Any) -> float:
        move = (float(tp) - price) if long else (price - float(tp))
        return (move / price * 100.0 - cost) / (risk + cost)

    if rr(e["tp1"]) < MIN_NET_RR:
        return False
    e["entry"] = price
    for i in (1, 2, 3):
        if e.get(f"tp{i}") is not None:
            e[f"rr{i}"] = rr(e[f"tp{i}"])
    e["be_r"] = -cost / (risk + cost)
    e["status"] = "open"
    return True


def _advance_entry(e: Dict[str, Any], cs: Candles) -> Optional[Dict[str, Any]]:
    long = e["side"] == "LONG"
    w = _weights(e)
    created = float(e["created_ts"])
    for i in range(len(cs)):
        t = float(cs.t[i])
        if t <= float(e.get("last_eval_ts", created - 1)):
            continue
        o, hi, lo, c = float(cs.o[i]), float(cs.h[i]), float(cs.l[i]), float(cs.c[i])
        e["last_eval_ts"] = t
        entry, sl = float(e["entry"]), float(e["sl"])
        sl_hit = (lo <= sl) if long else (hi >= sl)

        if e["status"] == "pending":
            if t - created > JOURNAL_EXPIRE_HOURS * 3600.0:
                return _close(e, "EXPIRED", 0.0)
            if sl_hit:
                return _close(e, "INVALID", 0.0)
            if not e.get("touched"):
                if (lo <= entry) if long else (hi >= entry):
                    e["touched"] = True
                else:
                    tp1 = float(e["tp1"])
                    if (hi >= tp1) if long else (lo <= tp1):
                        return _close(e, "MISSED", 0.0)
                    continue
            # Same rule the report gives: wait for a candle in our direction
            if (c > o) if long else (c < o):
                if not _confirm_entry(e, c):
                    return _close(e, "MISSED", 0.0)
                e["entered_ts"] = t
            continue

        stage = int(e.get("stage", 0))
        stop = entry if stage >= 1 else sl
        if (lo <= stop) if long else (hi >= stop):
            if stage == 0:
                return _close(e, "SL", -1.0)
            rem = 1.0 - sum(w[:stage])
            return _close(e, f"TP{stage}+BE", float(e["realized"]) + rem * float(e["be_r"]))

        while stage < len(w):
            tp = float(e[f"tp{stage + 1}"])
            if not ((hi >= tp) if long else (lo <= tp)):
                break
            e["realized"] = float(e["realized"]) + w[stage] * float(e[f"rr{stage + 1}"])
            stage += 1
            e["stage"] = stage
        if stage >= len(w):
            return _close(e, f"TP{len(w)}", float(e["realized"]))

        if t - float(e.get("entered_ts", t)) > JOURNAL_MAX_OPEN_HOURS * 3600.0:
            # close at market, including the part still open
            risk = abs(entry - sl) / entry * 100.0
            move = ((c - entry) if long else (entry - c)) / entry * 100.0
            rest = (move - 2.0 * FEE_PCT) / (risk + 2.0 * FEE_PCT)
            rem = 1.0 - sum(w[:stage])
            return _close(e, "TIMEOUT", float(e["realized"]) + rem * rest)
    return None


'''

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


replace_between("def load_memory(", "def save_memory(", LOAD_MEMORY)
replace_between("def _pick_series(", "def _journal_update_symbol(", ADVANCE)

# trades with no candle coverage are closed instead of staying open forever
replace_once(
    """        if cs is None:
            still.append(e)
            continue
""",
    """        if cs is None:
            journal["closed"].append(_close(e, "NO_DATA", float(e.get("realized", 0.0))))
            continue
""",
)

# a pending order is cancelled when a different setup replaces it
replace_once(
    """    if any(e.get("symbol") == sym for e in journal["open"]):
        return
""",
    """    old = next((e for e in journal["open"] if e.get("symbol") == sym), None)
    if old is not None:
        replaced = old.get("status") == "pending" and (
            old.get("side") != curr["side"]
            or _moved(old.get("entry"), curr["entry"])
            or _moved(old.get("sl"), curr["sl"])
        )
        if not replaced:
            return
        journal["open"].remove(old)
        journal["closed"].append(_close(old, "CANCELLED", 0.0))
""",
)

replace_once(
    """("EXPIRED", "MISSED")""",
    """("EXPIRED", "MISSED", "INVALID", "CANCELLED", "NO_DATA")""",
)

replace_once(
    """    save_memory(args.memory_file, memory)
""",
    """    if not args.dry_run:
        save_memory(args.memory_file, memory)
""",
)

compile(src, PATH, "exec")  # syntax check before writing
shutil.copy2(PATH, PATH + ".bak")
with open(PATH, "w", encoding="utf-8") as f:
    f.write(src)
print("OK: %s updated, backup in %s.bak" % (PATH, PATH))
