import py_compile, shutil, sys

PATCHES = [
    ("SHORT: reject instead of clamping SL",
     "        max_sl = entry * (1.0 + MAX_STOP_PCT / 100.0)\n"
     "        if sl > max_sl:\n"
     "            sl = max_sl\n",
     "        max_sl = entry * (1.0 + MAX_STOP_PCT / 100.0)\n"
     "        if sl > max_sl:\n"
     "            return None\n"),
    ("LONG: reject instead of clamping SL",
     "        min_sl = entry * (1.0 - MAX_STOP_PCT / 100.0)\n"
     "        if sl < min_sl:\n"
     "            sl = min_sl\n",
     "        min_sl = entry * (1.0 - MAX_STOP_PCT / 100.0)\n"
     "        if sl < min_sl:\n"
     "            return None\n"),
    ("Final risk_pct: no silent shrink",
     "    risk_pct = max(MIN_STOP_PCT, min(MAX_STOP_PCT, abs(sl - entry) / entry * 100.0))\n",
     "    raw_risk_pct = abs(sl - entry) / entry * 100.0\n"
     "    if raw_risk_pct > MAX_STOP_PCT:\n"
     "        return None\n"
     "    risk_pct = max(MIN_STOP_PCT, raw_risk_pct)\n"),
    ("OB LONG: skip mitigated",
     "            if move >= 0.70 * atr_v:\n"
     "                out.append({\"bottom\": cs.l[i], \"top\": max(cs.o[i], cs.c[i])})\n",
     "            if move >= 0.70 * atr_v and min(cs.c[i + 1:]) >= cs.l[i]:\n"
     "                out.append({\"bottom\": cs.l[i], \"top\": max(cs.o[i], cs.c[i])})\n"),
    ("OB SHORT: skip mitigated",
     "            if move >= 0.70 * atr_v:\n"
     "                out.append({\"bottom\": min(cs.o[i], cs.c[i]), \"top\": cs.h[i]})\n",
     "            if move >= 0.70 * atr_v and max(cs.c[i + 1:]) <= cs.h[i]:\n"
     "                out.append({\"bottom\": min(cs.o[i], cs.c[i]), \"top\": cs.h[i]})\n"),
    ("Exit code on failed Telegram send",
     "    rep = format_report(results, errors)\n"
     "    send(rep)\n"
     "    write_report_file(outbox)\n"
     "    return 0\n",
     "    rep = format_report(results, errors)\n"
     "    ok = send(rep)\n"
     "    write_report_file(outbox)\n"
     "    if ALLOW_DIRECT_TELEGRAM and not args.dry_run and can_send and not ok:\n"
     "        log.error(\"telegram send failed\")\n"
     "        return 3\n"
     "    return 0\n"),
]

path = sys.argv[1] if len(sys.argv) > 1 else "signal_scanner.py"
src = open(path, encoding="utf-8").read()
out = src
for name, old, new in PATCHES:
    n = out.count(old)
    if n != 1:
        print("FAIL %s (matched %d). Nothing written." % (name, n))
        sys.exit(1)
    out = out.replace(old, new)
    print("OK", name)

shutil.copyfile(path, path + ".bak")
open(path, "w", encoding="utf-8").write(out)
py_compile.compile(path, doraise=True)
print("Done. Backup:", path + ".bak")