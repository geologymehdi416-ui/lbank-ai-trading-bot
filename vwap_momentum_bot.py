#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vwap_momentum_bot.py (v2.1 - Standalone scheduled VWAP + HTF Trend bot + auto journal)
Analysis-only scanner with scheduled Telegram delivery, atomic state, and candle journal.
NO order execution.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("vwap_momentum_bot")

LBANK_BASE = os.getenv("LBANK_BASE_URL", "https://api.lbkex.com").rstrip("/")
DEFAULT_SYMBOLS = "BTC_USDT,ETH_USDT,SOL_USDT,AVAX_USDT,LTC_USDT,LINK_USDT,DOGE_USDT"

TF_MAP = {
    "5m": ("minute5", 300),
    "15m": ("minute15", 900),
    "1h": ("hour1", 3600),
    "4h": ("hour4", 14400),
}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


FEE_PCT = _env_float("FEE_PCT", 0.06)
MIN_RR_NET = _env_float("MIN_RR_NET", 1.80)
MIN_SCORE = _env_float("MIN_SCORE", 72.0)
RISK_PCT = _env_float("RISK_PCT", 0.5)
EQUITY_USDT = _env_float("ACCOUNT_EQUITY_USDT", 1000.0)
LEVERAGE = _env_float("TARGET_LEVERAGE", 5.0)
REQUEST_INTERVAL = _env_float("REQUEST_INTERVAL", 0.20)

SEND_EVERY_HOURS = _env_float("VWAP_SEND_EVERY_HOURS", 2.0)
SEND_TOLERANCE_SEC = _env_float("VWAP_SEND_TOLERANCE_SEC", 30.0)
STATE_FILE = os.getenv("VWAP_STATE_FILE", ".vwap_bot_state.json")
REPORT_FILE = os.getenv("VWAP_REPORT_FILE", "vwap_report.txt")
TZ_OFFSET_HOURS = _env_float("TZ_OFFSET_HOURS", 3.5)

JOURNAL_EXPIRE_HOURS = _env_float("VWAP_JOURNAL_EXPIRE_HOURS", 12.0)
JOURNAL_MAX_OPEN_HOURS = _env_float("VWAP_JOURNAL_MAX_OPEN_HOURS", 72.0)
JOURNAL_KEEP = int(_env_float("VWAP_JOURNAL_KEEP", 250.0))

_last_req = 0.0


@dataclass
class Candle:
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float


def _throttle() -> None:
    global _last_req
    wait = REQUEST_INTERVAL - (time.monotonic() - _last_req)
    if wait > 0:
        time.sleep(wait)
    _last_req = time.monotonic()


def http_get_json(url: str, params: Optional[Dict[str, Any]] = None, retries: int = 3) -> Any:
    full = url + ("?" + urllib.parse.urlencode(params) if params else "")
    last_err = "unknown"
    for i in range(1, retries + 1):
        _throttle()
        try:
            req = urllib.request.Request(full, headers={"User-Agent": "vwap-momentum-bot/2.1"})
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_err = str(exc)
            time.sleep(min(1.5 * i, 4.0))
    raise RuntimeError(f"HTTP error: {last_err}")


def http_post_json(url: str, payload: Dict[str, Any], retries: int = 3) -> Any:
    data = json.dumps(payload).encode("utf-8")
    last_err = "unknown"
    for i in range(1, retries + 1):
        _throttle()
        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/json", "User-Agent": "vwap-momentum-bot/2.1"},
            )
            with urllib.request.urlopen(req, timeout=12.0) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_err = str(exc)
            time.sleep(min(1.5 * i, 4.0))
    raise RuntimeError(f"POST error: {last_err}")


def local_now() -> str:
    t = datetime.now(timezone.utc) + timedelta(hours=TZ_OFFSET_HOURS)
    sign = "+" if TZ_OFFSET_HOURS >= 0 else "-"
    hh = int(abs(TZ_OFFSET_HOURS))
    mm = int(round((abs(TZ_OFFSET_HOURS) - hh) * 60))
    return t.strftime("%Y-%m-%d %H:%M") + f" (UTC{sign}{hh:02d}:{mm:02d})"


def load_state(path: str) -> Dict[str, Any]:
    default = {"last_send_ts": 0.0, "journal": {"open": [], "closed": []}}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            j = data.get("journal")
            if not isinstance(j, dict):
                j = {"open": [], "closed": []}
            j.setdefault("open", [])
            j.setdefault("closed", [])
            data["journal"] = j
            return data
    except (OSError, ValueError, TypeError):
        pass
    return default


def save_state(path: str, state: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def can_send_now(state: Dict[str, Any], force: bool = False) -> Tuple[bool, float]:
    if force:
        return True, 0.0
    interval = max(0.0, SEND_EVERY_HOURS * 3600.0 - SEND_TOLERANCE_SEC)
    if interval <= 0:
        return True, 0.0
    last_ts = float(state.get("last_send_ts") or 0.0)
    if last_ts <= 0:
        return True, 0.0
    elapsed = time.time() - last_ts
    if elapsed >= interval:
        return True, 0.0
    return False, interval - elapsed


def seconds_until_next_slot(every_hours: float) -> float:
    period = max(60.0, every_hours * 3600.0)
    now = time.time()
    rem = period - (now % period)
    return rem if rem > 5.0 else period


def fetch_candles(symbol: str, tf: str, size: int = 160) -> List[Candle]:
    typ, sec = TF_MAP[tf]
    now = int(time.time())
    data = http_get_json(
        LBANK_BASE + "/v2/kline.do",
        {"symbol": symbol.lower(), "size": size, "type": typ, "time": now - size * sec},
    )
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out: List[Candle] = []
    for r in rows:
        try:
            ts = int(float(r[0]))
            if ts > 10**11:
                ts //= 1000
            o, h, l, c, v = (float(x) for x in r[1:6])
            if min(o, h, l, c) <= 0 or h < l or v < 0:
                continue
            out.append(Candle(ts, o, h, l, c, v))
        except (ValueError, TypeError, IndexError):
            continue
    if out and out[-1].t + sec > time.time():
        out.pop()
    return out


def calc_ema(vals: List[float], period: int) -> float:
    if not vals:
        return 0.0
    k = 2.0 / (period + 1.0)
    cur = vals[0]
    for x in vals[1:]:
        cur = x * k + cur * (1.0 - k)
    return cur


def calc_atr(candles: List[Candle], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    trs: List[float] = [candles[0].h - candles[0].l]
    for i in range(1, len(candles)):
        c = candles[i]
        prev_c = candles[i - 1].c
        trs.append(max(c.h - c.l, abs(c.h - prev_c), abs(c.l - prev_c)))
    window = trs[-period:]
    return sum(window) / len(window)


def calc_vwap(candles: List[Candle], lookback: int = 96) -> float:
    sub = candles[-lookback:]
    pv = 0.0
    vol = 0.0
    for c in sub:
        typical = (c.h + c.l + c.c) / 3.0
        pv += typical * c.v
        vol += c.v
    return (pv / vol) if vol > 0 else (sub[-1].c if sub else 0.0)


def trend_state(candles: List[Candle]) -> str:
    if len(candles) < 55:
        return "RANGE"
    closes = [c.c for c in candles]
    fast = calc_ema(closes[-80:], 20)
    slow = calc_ema(closes[-120:], 50)
    slope = (closes[-1] - closes[-6]) / max(closes[-6], 1e-12) * 100.0
    if fast > slow * 1.0015 and slope >= -0.35:
        return "UP"
    if fast < slow * 0.9985 and slope <= 0.35:
        return "DOWN"
    return "RANGE"


def fmt_px(p: float) -> str:
    if not math.isfinite(p) or p <= 0:
        return "0"
    if p >= 1000:
        return f"{p:.2f}"
    if p >= 1:
        return f"{p:.4f}"
    if p >= 0.01:
        return f"{p:.5f}"
    return f"{p:.8f}"


def evaluate_symbol(symbol: str) -> Dict[str, Any]:
    try:
        c4h = fetch_candles(symbol, "4h", 140)
        c1h = fetch_candles(symbol, "1h", 140)
        c15 = fetch_candles(symbol, "15m", 160)
        c5 = fetch_candles(symbol, "5m", 160)
    except Exception as exc:
        log.warning("fetch failed for %s: %s", symbol, exc)
        return {"symbol": symbol, "ok": False, "has_setup": False, "reason": f"خطای دریافت داده: {exc}"}

    if min(len(c4h), len(c1h), len(c15), len(c5)) < 60:
        return {"symbol": symbol, "ok": False, "has_setup": False, "reason": "داده کافی نیست"}

    t4, t1 = trend_state(c4h), trend_state(c1h)
    price = c5[-1].c
    atr15 = calc_atr(c15, 14)
    vwap15 = calc_vwap(c15, 96)
    vols = [c.v for c in c15[-25:-1] if c.v > 0]
    avg_vol = (sum(vols) / len(vols)) if vols else 0.0
    vol_ratio = (c15[-1].v / avg_vol) if avg_vol > 0 else 1.0

    vwap_dist_atr = (price - vwap15) / max(atr15, 1e-12)
    last15 = c15[-1]
    last5 = c5[-1]

    side: Optional[str] = None
    if t4 == "UP" and t1 == "UP":
        if -1.6 <= vwap_dist_atr <= 0.35 and last15.c > last15.o and last5.c >= last5.o:
            side = "LONG"
    elif t4 == "DOWN" and t1 == "DOWN":
        if -0.35 <= vwap_dist_atr <= 1.6 and last15.c < last15.o and last5.c <= last5.o:
            side = "SHORT"

    if not side:
        return {
            "symbol": symbol, "ok": True, "has_setup": False,
            "price": price, "t4": t4, "t1": t1, "vol_ratio": vol_ratio,
            "candles_5m": c5, "candles_15m": c15,
            "reason": "هم‌راستایی روند + پولبک به VWAP کامل نیست",
        }

    swing_low = min(c.l for c in c15[-10:])
    swing_high = max(c.h for c in c15[-10:])
    buf = 0.35 * atr15

    if side == "LONG":
        entry = price
        sl = min(swing_low - buf, entry - 0.85 * atr15)
        risk_pct = (entry - sl) / entry * 100.0
        tp1 = max(vwap15, entry + 1.85 * (entry - sl))
        tp2 = entry + 2.85 * (entry - sl)
    else:
        entry = price
        sl = max(swing_high + buf, entry + 0.85 * atr15)
        risk_pct = (sl - entry) / entry * 100.0
        tp1 = min(vwap15, entry - 1.85 * (sl - entry))
        tp2 = entry - 2.85 * (sl - entry)

    if risk_pct < 0.35 or risk_pct > 2.4:
        return {
            "symbol": symbol, "ok": True, "has_setup": False,
            "price": price, "t4": t4, "t1": t1, "vol_ratio": vol_ratio,
            "candles_5m": c5, "candles_15m": c15,
            "reason": f"ریسک ساختاری ({risk_pct:.2f}%) خارج از بازه مجاز است",
        }

    cost = 2.0 * FEE_PCT
    tp1_pct = abs(tp1 - entry) / entry * 100.0
    rr1_net = (tp1_pct - cost) / max(risk_pct + cost, 1e-9)
    tp2_pct = abs(tp2 - entry) / entry * 100.0
    rr2_net = (tp2_pct - cost) / max(risk_pct + cost, 1e-9)
    if rr1_net < MIN_RR_NET:
        return {
            "symbol": symbol, "ok": True, "has_setup": False,
            "price": price, "t4": t4, "t1": t1, "vol_ratio": vol_ratio,
            "candles_5m": c5, "candles_15m": c15,
            "reason": f"RR خالص TP1 ({rr1_net:.2f}) کمتر از {MIN_RR_NET:.2f} است",
        }

    score = 52.0
    score += 14.0 if vol_ratio >= 1.3 else (6.0 if vol_ratio >= 1.0 else -6.0)
    score += 10.0 if abs(vwap_dist_atr) <= 0.9 else 4.0
    score += 10.0 if rr1_net >= 2.2 else 5.0
    score = max(0.0, min(100.0, score))

    risk_usdt = EQUITY_USDT * (RISK_PCT / 100.0)
    notional = min(risk_usdt / max((risk_pct + cost) / 100.0, 1e-4), EQUITY_USDT * LEVERAGE)

    return {
        "symbol": symbol, "ok": True, "has_setup": score >= MIN_SCORE,
        "side": side, "price": price, "entry": entry, "sl": sl,
        "tp1": tp1, "tp2": tp2, "rr1_net": rr1_net, "rr2_net": rr2_net,
        "risk_pct": risk_pct, "vol_ratio": vol_ratio, "score": score, "notional": notional,
        "t4": t4, "t1": t1,
        "candles_5m": c5, "candles_15m": c15,
        "reason": "تایید شد" if score >= MIN_SCORE else f"امتیاز {score:.0f} زیر آستانه {MIN_SCORE:.0f}",
    }


# ============================================================
# SIMPLE AUTO JOURNAL
# ============================================================

def _close_entry(entry_rec: Dict[str, Any], outcome: str, r_val: float) -> Dict[str, Any]:
    return {
        "id": entry_rec["id"],
        "symbol": entry_rec["symbol"],
        "side": entry_rec["side"],
        "entry": entry_rec["entry"],
        "sl": entry_rec["sl"],
        "outcome": outcome,
        "r": round(float(r_val), 3),
        "created_ts": entry_rec["created_ts"],
        "closed_ts": int(time.time()),
    }


def _advance_journal_entry(entry_rec: Dict[str, Any], series: List[Candle]) -> Optional[Dict[str, Any]]:
    long = entry_rec["side"] == "LONG"
    entry_px = float(entry_rec["entry"])
    sl_px = float(entry_rec["sl"])
    tp1_px = float(entry_rec["tp1"])
    tp2_px = float(entry_rec["tp2"])
    rr1 = float(entry_rec["rr1_net"])
    rr2 = float(entry_rec["rr2_net"])
    be_r = float(entry_rec.get("be_r", -0.15))
    created_ts = float(entry_rec["created_ts"])

    for c in series:
        if c.t <= float(entry_rec.get("last_eval_ts", created_ts - 1)):
            continue
        entry_rec["last_eval_ts"] = c.t

        if entry_rec["status"] == "pending":
            touched = c.l <= entry_px <= c.h
            if not touched:
                missed = (c.h >= tp1_px) if long else (c.l <= tp1_px)
                if missed:
                    return _close_entry(entry_rec, "MISSED", 0.0)
                if c.t - created_ts > JOURNAL_EXPIRE_HOURS * 3600.0:
                    return _close_entry(entry_rec, "EXPIRED", 0.0)
                continue
            entry_rec["status"] = "open"
            entry_rec["entered_ts"] = c.t
            if (long and c.l <= sl_px) or ((not long) and c.h >= sl_px):
                return _close_entry(entry_rec, "SL", -1.0)
            continue

        stage = int(entry_rec.get("stage", 0))
        stop_px = entry_px if stage >= 1 else sl_px
        stop_hit = (c.l <= stop_px) if long else (c.h >= stop_px)
        if stop_hit:
            if stage == 0:
                return _close_entry(entry_rec, "SL", -1.0)
            return _close_entry(entry_rec, "TP1+BE", float(entry_rec.get("realized", 0.0)) + 0.5 * be_r)

        if stage == 0 and ((long and c.h >= tp1_px) or ((not long) and c.l <= tp1_px)):
            entry_rec["realized"] = 0.5 * rr1
            entry_rec["stage"] = 1
            stage = 1

        if stage == 1 and ((long and c.h >= tp2_px) or ((not long) and c.l <= tp2_px)):
            total_r = float(entry_rec.get("realized", 0.0)) + 0.5 * rr2
            return _close_entry(entry_rec, "TP2", total_r)

        if c.t - float(entry_rec.get("entered_ts", c.t)) > JOURNAL_MAX_OPEN_HOURS * 3600.0:
            return _close_entry(entry_rec, "TIMEOUT", float(entry_rec.get("realized", 0.0)))

    return None


def update_and_register_journal(journal: Dict[str, Any], results: List[Dict[str, Any]]) -> None:
    by_sym = {r["symbol"]: r for r in results}
    still_open: List[Dict[str, Any]] = []

    for rec in journal.get("open", []):
        sym = rec.get("symbol")
        r = by_sym.get(sym) or {}
        series: List[Candle] = r.get("candles_5m") or r.get("candles_15m") or []
        if not series:
            still_open.append(rec)
            continue
        closed_rec = _advance_journal_entry(rec, series)
        if closed_rec:
            journal["closed"].append(closed_rec)
        else:
            still_open.append(rec)

    open_syms = {x.get("symbol") for x in still_open}
    now_ts = int(time.time())
    cost = 2.0 * FEE_PCT

    for r in results:
        if not r.get("has_setup"):
            continue
        sym = r["symbol"]
        if sym in open_syms:
            continue
        risk_pct = float(r.get("risk_pct") or 0.5)
        still_open.append(
            {
                "id": f"{sym}-{now_ts}",
                "symbol": sym,
                "side": r["side"],
                "entry": r["entry"],
                "sl": r["sl"],
                "tp1": r["tp1"],
                "tp2": r["tp2"],
                "rr1_net": r["rr1_net"],
                "rr2_net": r["rr2_net"],
                "be_r": -cost / max(0.1, risk_pct + cost),
                "created_ts": now_ts,
                "last_eval_ts": now_ts - 1,
                "status": "pending",
                "stage": 0,
                "realized": 0.0,
            }
        )
        open_syms.add(sym)

    journal["open"] = still_open
    journal["closed"] = journal["closed"][-JOURNAL_KEEP:]


def journal_stats(journal: Dict[str, Any]) -> Dict[str, Any]:
    closed = journal.get("closed", [])
    traded = [c for c in closed if c.get("outcome") not in ("EXPIRED", "MISSED")]
    n = len(traded)
    wins = sum(1 for c in traded if float(c.get("r", 0.0)) > 0)
    total_r = sum(float(c.get("r", 0.0)) for c in traded)
    return {
        "n": n,
        "wins": wins,
        "winrate": (wins / n * 100.0) if n else 0.0,
        "avg_r": (total_r / n) if n else 0.0,
        "total_r": total_r,
        "open": len(journal.get("open", [])),
    }


def split_chunks(text: str, limit: int = 3800) -> List[str]:
    chunks: List[str] = []
    cur = ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            if cur:
                chunks.append(cur)
            cur = line[:limit]
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def send_telegram(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        log.warning("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing; skipping send")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    ok = True
    for idx, chunk in enumerate(split_chunks(text), start=1):
        try:
            resp = http_post_json(
                url,
                {
                    "chat_id": chat,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if not isinstance(resp, dict) or not resp.get("ok"):
                log.error("telegram chunk %d failed: %s", idx, resp)
                ok = False
        except Exception as exc:
            log.error("telegram chunk %d error: %s", idx, exc)
            ok = False
    return ok


def build_report(results: List[Dict[str, Any]], stats: Dict[str, Any]) -> str:
    setups = [r for r in results if r.get("has_setup")]
    setups.sort(key=lambda x: float(x.get("score", 0.0)), reverse=True)
    lines = [
        f"📈 <b>ربات مستقل VWAP + HTF Trend</b> — {local_now()}",
        f"تاییدشده: <b>{len(setups)}</b>/{len(results)} | بازه ارسال: هر {SEND_EVERY_HOURS:.0f} ساعت",
    ]
    if stats["n"] > 0:
        lines.append(
            f"📓 ژورنال: {stats['n']} بسته | برد {stats['winrate']:.0f}% | "
            f"میانگین {stats['avg_r']:+.2f}R | مجموع {stats['total_r']:+.2f}R | باز/انتظار: {stats['open']}"
        )
    else:
        lines.append(f"📓 ژورنال: هنوز سیگنالی بسته نشده | باز/انتظار: {stats['open']}")

    for s in setups:
        arrow = "🟩 LONG" if s["side"] == "LONG" else "🟥 SHORT"
        lines.append(
            f"\n<b>{html.escape(s['symbol'])}</b> {arrow} | امتیاز {s['score']:.0f}/100"
            f"\n• ورود: <code>{fmt_px(s['entry'])}</code> | SL: <code>{fmt_px(s['sl'])}</code> ({s['risk_pct']:.2f}%)"
            f"\n• TP1: <code>{fmt_px(s['tp1'])}</code> (RR خالص {s['rr1_net']:.2f}) | TP2: <code>{fmt_px(s['tp2'])}</code>"
            f"\n• حجم: {s['notional']:.1f} USDT | حجم 15m: {s['vol_ratio']:.1f}x"
        )
    lines.append("\n🧭 <b>وضعیت واچ‌لیست</b>")
    for r in results:
        if not r.get("has_setup"):
            lines.append(f"• {html.escape(r['symbol'])}: {html.escape(str(r.get('reason', '-')))}")
    lines.append("\n⚠️ تحلیل آموزشی است؛ نتایج ژورنال شبیه‌سازی است و ثبت سفارش انجام نمی‌شود.")
    return "\n".join(lines)


def run_once(args: argparse.Namespace) -> int:
    syms = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    syms = list(dict.fromkeys(syms))
    if not syms:
        return 2

    state = load_state(args.state_file)
    journal = state["journal"]

    results = [evaluate_symbol(s) for s in syms]
    update_and_register_journal(journal, results)
    stats = journal_stats(journal)
    report = build_report(results, stats)

    parent = os.path.dirname(args.report_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(args.report_file, "w", encoding="utf-8") as f:
        f.write(report + "\n")

    if args.dry_run:
        save_state(args.state_file, state)
        print(report)
        return 0

    allowed, rem = can_send_now(state, force=args.force_send)
    if not allowed:
        save_state(args.state_file, state)
        log.info("skipping telegram send; %.0fs remaining until next slot", rem)
        return 0

    if send_telegram(report):
        state["last_send_ts"] = time.time()
        state["last_sent_at"] = local_now()
        save_state(args.state_file, state)
        log.info("telegram report sent successfully")
        return 0

    save_state(args.state_file, state)
    log.error("telegram delivery failed")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Standalone scheduled VWAP + HTF Trend Telegram bot with auto journal")
    ap.add_argument("--symbols", default=os.getenv("VWAP_SYMBOLS", DEFAULT_SYMBOLS))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-send", action="store_true")
    ap.add_argument("--loop", action="store_true", help="Run continuously on SEND_EVERY_HOURS clock slots")
    ap.add_argument("--state-file", default=STATE_FILE)
    ap.add_argument("--report-file", default=REPORT_FILE)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if not args.loop:
        return run_once(args)

    first = True
    while True:
        if not first:
            sleep_s = seconds_until_next_slot(SEND_EVERY_HOURS)
            log.info("sleeping %.0fs until next scheduled slot", sleep_s)
            time.sleep(sleep_s)
        first = False
        try:
            run_once(args)
        except Exception:
            log.exception("scheduled run failed")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
