# -*- coding: utf-8 -*-
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple


def sanitize_fib_ote(
    side: str,
    price: float,
    swing_low: Optional[float],
    swing_high: Optional[float],
) -> Optional[Tuple[float, float]]:
    """فقط ناحیه طلایی OTE (0.618 تا 0.786) هم‌جهت با side را برمی‌گرداند."""
    if price <= 0 or swing_low is None or swing_high is None or swing_high <= swing_low:
        return None
    span = swing_high - swing_low
    s = str(side).upper()
    if s == "LONG":
        lo = swing_high - 0.786 * span
        hi = swing_high - 0.618 * span
        return (lo, hi) if hi < price else None
    if s == "SHORT":
        lo = swing_low + 0.618 * span
        hi = swing_low + 0.786 * span
        return (lo, hi) if lo > price else None
    return None


def valid_tp1(
    side: str,
    price: float,
    tp1: Optional[float],
    fee_rt_pct: float = 0.12,
    min_dist_pct: float = 0.50,
) -> Optional[float]:
    """تارگت‌های خیلی نزدیک (زیر کارمزد/نویز) یا سمت اشتباه را حذف می‌کند."""
    if tp1 is None or price <= 0:
        return None
    dist_pct = abs(tp1 - price) / price * 100.0
    if dist_pct < max(min_dist_pct, fee_rt_pct * 2.5):
        return None
    s = str(side).upper()
    if s == "LONG" and tp1 <= price:
        return None
    if s == "SHORT" and tp1 >= price:
        return None
    return tp1


def dedup_support_ssl(
    price: float, support: Optional[float], ssl: Optional[float]
) -> Tuple[Optional[float], Optional[float]]:
    """اگر SSL عملاً با حمایت یکی باشد، تکراری را حذف می‌کند."""
    if support is not None and ssl is not None and price > 0:
        if abs(support - ssl) / price < 0.0015:
            return support, None
    return support, ssl


def normalize_bias_label(side: str, status_reason: str) -> str:
    """یک منبع واحد برای برچسب جهت."""
    if any(k in status_reason for k in ("خلاف روند", "ستاپ ندارد", "باطل", "ممنوع")):
        return "NO_BIAS"
    s = str(side).upper()
    return s if s in ("LONG", "SHORT") else "NO_BIAS"


def sanitize_coin_payload(item: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(item)
    price = float(out.get("price") or 0.0)
    reason = str(out.get("reason") or "")
    side = normalize_bias_label(str(out.get("side") or "NO_BIAS"), reason)
    out["side"] = side

    support, ssl = dedup_support_ssl(price, out.get("support"), out.get("ssl"))
    out["support"] = support
    out["ssl"] = ssl

    sweep_age = out.get("sweep_age")
    if sweep_age is None or not (0 <= int(sweep_age) <= 8):
        out["sweep_age"] = None

    out["fib_ote"] = sanitize_fib_ote(
        side=side,
        price=price,
        swing_low=out.get("swing_low"),
        swing_high=out.get("swing_high"),
    )
    out["tp1"] = valid_tp1(
        side=side,
        price=price,
        tp1=out.get("tp1"),
        fee_rt_pct=float(out.get("fee_rt_pct") or 0.12),
        min_dist_pct=float(out.get("min_dist_pct") or 0.50),
    )
    return out


def format_coin_block(item: Dict[str, Any], compact_when_no_setup: bool = True) -> str:
    c = sanitize_coin_payload(item)
    sym = str(c.get("symbol") or "UNKNOWN")
    px = float(c.get("price") or 0.0)
    tf = str(c.get("tf_summary") or "")
    side = c["side"]
    reason = str(c.get("reason") or "بدون ستاپ")

    parts: List[str] = [f"• {sym} ({px:g})"]
    if tf:
        parts.append(tf)
    parts.append(f"{side}: {reason}")

    if c.get("sweep_age") is not None:
        parts.append(f"Sweep:{int(c['sweep_age'])}b")

    if compact_when_no_setup and side == "NO_BIAS":
        return " | ".join(parts)

    if c.get("support") is not None:
        parts.append(f"S:{float(c['support']):g}")
    if c.get("ssl") is not None:
        parts.append(f"SSL:{float(c['ssl']):g}")
    if c.get("fib_ote") is not None:
        lo, hi = c["fib_ote"]
        parts.append(f"OTE(0.618-0.786):{lo:g}-{hi:g}")
    if c.get("tp1") is not None:
        parts.append(f"TP1:{float(c['tp1']):g}")

    return " | ".join(parts)


def split_telegram_blocks(blocks: Iterable[str], limit: int = 3800) -> List[str]:
    """تقسیم پیام تلگرام فقط روی مرز بلوک هر ارز."""
    out: List[str] = []
    cur: List[str] = []
    cur_len = 0
    for blk in blocks:
        b = blk.strip()
        if not b:
            continue
        add = len(b) + (2 if cur else 0)
        if cur and cur_len + add > limit:
            out.append("\n\n".join(cur))
            cur = [b]
            cur_len = len(b)
        else:
            cur.append(b)
            cur_len += add
    if cur:
        out.append("\n\n".join(cur))
    return out
