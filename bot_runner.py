#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bot_runner.py - Independent supervisor for analysis-only bots
Runs VWAP bot & watchlist memory scanner on schedule, tracks closures,
enforces daily R drawdown guard, and writes health snapshots.
NO order execution.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.request
from typing import Any, Dict, List, Tuple

log = logging.getLogger("bot_runner")

STOP_REQUESTED = False


def _handle_sig(signum: int, _frame: Any) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True
    log.info("received signal %s; finishing current step cleanly", signum)


def load_json(path: str, default: Dict[str, Any]) -> Dict[str, Any]:
    if not os.path.exists(path):
        return dict(default)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else dict(default)
    except (OSError, ValueError, TypeError):
        return dict(default)


def save_json_atomic(path: str, data: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def send_telegram_alert(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat or not text.strip():
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat,
        "text": text[:3900],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10.0):
        pass


def run_step(cmd: List[str], env_extra: Dict[str, str], timeout: int = 240) -> int:
    env = os.environ.copy()
    env.update(env_extra)
    log.info("running: %s", " ".join(cmd))
    try:
        proc = subprocess.run(cmd, env=env, timeout=timeout, check=False)
        return proc.returncode
    except subprocess.TimeoutExpired:
        log.error("command timed out: %s", " ".join(cmd))
        return 124


def extract_new_closures(journal: Dict[str, Any], last_seen_ts: int) -> Tuple[List[Dict[str, Any]], int]:
    fresh: List[Dict[str, Any]] = []
    max_ts = last_seen_ts
    for item in journal.get("closed", []):
        cts = int(item.get("closed_ts", 0) or 0)
        if cts > last_seen_ts:
            fresh.append(item)
            if cts > max_ts:
                max_ts = cts
    return fresh, max_ts


def daily_r_sum(journal: Dict[str, Any]) -> float:
    cutoff = int(time.time()) - 86400
    return sum(
        float(c.get("r", 0.0))
        for c in journal.get("closed", [])
        if int(c.get("closed_ts", 0) or 0) >= cutoff and c.get("outcome") not in ("EXPIRED", "MISSED")
    )


def cycle(args: argparse.Namespace) -> None:
    vwap_state_path = args.vwap_state
    mem_path = args.memory_file
    runner_state_path = args.runner_state

    r_state = load_json(runner_state_path, {"last_alert_ts": 0, "runs": 0, "last_rc": {}})
    vwap_before = load_json(vwap_state_path, {"journal": {"open": [], "closed": []}})
    dd_r = daily_r_sum(vwap_before.get("journal", {}))
    paused = dd_r <= args.max_daily_loss_r

    if paused:
        log.warning("daily drawdown guard active (%.2fR <= %.2fR); skipping VWAP scan", dd_r, args.max_daily_loss_r)
        rc_vwap = 0
    else:
        rc_vwap = run_step(
            [sys.executable, "-u", "vwap_momentum_bot.py", "--state-file", vwap_state_path],
            {"VWAP_SEND_EVERY_HOURS": str(args.every_hours)},
        )

    rc_mem = 0
    if args.with_memory:
        rc_mem = run_step(
            [sys.executable, "-u", "watchlist_memory_scanner.py", "--memory-file", mem_path, "--only-changed"],
            {"TELEGRAM_SEND_FROM_SCANNER": "1"},
        )

    vwap_after = load_json(vwap_state_path, {"journal": {"open": [], "closed": []}})
    last_alert_ts = int(r_state.get("last_alert_ts", 0) or 0)
    fresh, new_max_ts = extract_new_closures(vwap_after.get("journal", {}), last_alert_ts)

    if fresh and not args.dry_run:
        lines = ["🔔 <b>بسته‌شدن جدید در ژورنال VWAP</b>"]
        for it in fresh[-10:]:
            lines.append(
                f"• {it.get('symbol')} ({it.get('side')}): <b>{it.get('outcome')}</b> | R={float(it.get('r', 0.0)):+.2f}"
            )
        try:
            send_telegram_alert("\n".join(lines))
            last_alert_ts = new_max_ts
        except Exception as exc:
            log.warning("closure alert failed: %s", exc)

    r_state["runs"] = int(r_state.get("runs", 0) or 0) + 1
    r_state["last_run_ts"] = int(time.time())
    r_state["last_alert_ts"] = last_alert_ts
    r_state["daily_r"] = round(dd_r, 3)
    r_state["paused_by_dd"] = paused
    r_state["last_rc"] = {"vwap": rc_vwap, "memory": rc_mem}
    save_json_atomic(runner_state_path, r_state)

    save_json_atomic(
        args.health_file,
        {
            "ok": rc_vwap == 0 and rc_mem == 0,
            "updated_ts": int(time.time()),
            "runs": r_state["runs"],
            "daily_r": r_state["daily_r"],
            "paused_by_dd": paused,
            "open_journal_count": len(vwap_after.get("journal", {}).get("open", [])),
            "closed_journal_count": len(vwap_after.get("journal", {}).get("closed", [])),
        },
    )


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    ap = argparse.ArgumentParser(description="Independent runner for VWAP + Memory scanners")
    ap.add_argument("--every-hours", type=float, default=2.0)
    ap.add_argument("--max-daily-loss-r", type=float, default=-3.0)
    ap.add_argument("--vwap-state", default=".vwap_bot_state.json")
    ap.add_argument("--memory-file", default="watchlist_memory.json")
    ap.add_argument("--runner-state", default=".runner_state.json")
    ap.add_argument("--health-file", default="health.json")
    ap.add_argument("--with-memory", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if not args.loop:
        cycle(args)
        return 0

    period = max(60.0, args.every_hours * 3600.0)
    while not STOP_REQUESTED:
        cycle(args)
        deadline = time.time() + period
        while not STOP_REQUESTED and time.time() < deadline:
            time.sleep(2.0)
    log.info("bot_runner stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
