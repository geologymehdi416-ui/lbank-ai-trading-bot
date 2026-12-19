from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple


@dataclass
class SanitizedCoinRow:
    symbol: str
    price: float
    tf_summary: str          # مثل "4H↑ 1H↓ 15m↔"
    bias_label: str          # مثل "LONG", "SHORT", "WAIT", "NO_BIAS"
    status_line: str         # علت کوتاه رد یا پایش
    support: Optional[float]
    ssl: Optional[float]
    sweep_age: Optional[int]
    fib_ote: Optional[Tuple[float, float]]  # فقط (0.5..0.786) معتبر
    tp1: Optional[float]
    fee_rt_pct: float = 0.12
    min_tp_dist_pct: float = 0.50


def sanitize_fib_ote(
    side: str,
    price: float,
    swing_low: Optional[float],
    swing_high: Optional[float],
) -> Optional[Tuple[float, float]]:
    """فقط ناحیه OTE (0.618-0.786 یا 0.5-0.786) هم‌جهت با side را برمی‌گرداند."""
    if price <= 0 or swing_low is None or swing_high is None or swing_high <= swing_low:
        return None
    span = swing_high - swing_low
    side_u = side.upper()
    if side_u == "LONG":
        lo = swing_high - 0.786 * span
        hi = swing_high - 0.500 * span
        if hi >= price:
            return None
        return (lo, hi)
    if side_u == "SHORT":
        lo = swing_low + 0.500 * span
        hi = swing_low + 0.786 * span
        if lo <= price:
            return None
        return (lo, hi)
    return None


def valid_tp1(side: str, price: float, tp1: Optional[float], fee_rt_pct: float, min_dist_pct: float) -> Optional[float]:
    if tp1 is None or price <= 0:
        return None
    dist_pct = abs(tp1 - price) / price * 100.0
    required = max(min_dist_pct, fee_rt_pct * 2.5)
    if dist_pct < required:
        return None
    if side.upper() == "LONG" and tp1 <= price:
        return None
    if side.upper() == "SHORT" and tp1 >= price:
        return None
    return tp1


def format_coin_row(row: SanitizedCoinRow, compact_when_no_setup: bool = True) -> str:
    # 1) هم‌خوانی جهت با وضعیت رد
    bias = row.bias_label.upper()
    if "خلاف روند" in row.status_line and bias in ("LONG", "SHORT"):
        bias = "NO_BIAS"

    # 4) محدود کردن سن سوئیپ
    sweep_txt = ""
    if row.sweep_age is not None and 0 <= row.sweep_age <= 8:
        sweep_txt = f" | Sweep:{row.sweep_age}b"

    # 5) حذف تکرار حمایت و SSL
    lvl_parts: List[str] = []
    if row.support is not None:
        lvl_parts.append(f"S:{row.support:g}")
    if row.ssl is not None:
        if row.support is None or abs(row.support - row.ssl) / max(row.price, 1e-12) >= 0.0015:
            lvl_parts.append(f"SSL:{row.ssl:g}")

    # 2) فیبوی معتبر فقط در جهت درست
    fib_txt = ""
    if row.fib_ote is not None:
        fib_txt = f" | OTE:{row.fib_ote[0]:g}-{row.fib_ote[1]:g}"

    # 3) هدف اول فقط در صورت فاصله منطقی
    tp_ok = valid_tp1(bias, row.price, row.tp1, row.fee_rt_pct, row.min_tp_dist_pct)
    tp_txt = f" | TP1:{tp_ok:g}" if tp_ok is not None else ""

    if compact_when_no_setup and bias in ("NO_BIAS", "WAIT"):
        return f"• {row.symbol} ({row.price:g}) | {row.tf_summary} | {bias}: {row.status_line}{sweep_txt}"

    base = f"• <b>{row.symbol}</b> ({row.price:g}) | {row.tf_summary} | {bias}"
    details = " | ".join(p for p in [row.status_line, *lvl_parts] if p)
    return f"{base} — {details}{sweep_txt}{fib_txt}{tp_txt}"


def split_telegram_blocks(blocks: Iterable[str], limit: int = 3800) -> List[str]:
    """تقسیم پیام روی مرز بلوک‌ها تا هیچ کارتی وسط خط نصف نشود."""
    messages: List[str] = []
    current: List[str] = []
    current_len = 0

    for block in blocks:
        b = block.strip()
        if not b:
            continue
        add_len = len(b) + (2 if current else 0)
        if current and current_len + add_len > limit:
            messages.append("\n\n".join(current))
            current = [b]
            current_len = len(b)
        else:
            current.append(b)
            current_len += add_len

    if current:
        messages.append("\n\n".join(current))
    return messages
