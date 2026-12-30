"""Pure helpers used to turn gross Salework sales into net sales.

Salework's report/product has no order state: it leaves cancelled orders (HỦY) out
but still counts failed/returned deliveries (THẤT THU). getOrderReport gives the
number of orders per state for any time window, so a lost order is located by
halving the window until it is the only counted order of its channel; the product
report of that window is then exactly that order's products.
"""
import unicodedata
from typing import Callable, Dict, Iterable, List, Optional, Tuple

LOST_STATES = {"THẤT THU", "HOÀN"}
# Never counted by report/product, so they can share a window with a lost order.
UNCOUNTED_STATES = {"HỦY"}
RECEIPT_MATCH_DAYS = 60
DAY_MS = 24 * 60 * 60 * 1000

States = Dict[str, Dict[str, int]]


def _norm(value) -> str:
    return unicodedata.normalize("NFC", str(value or "")).strip()


def parse_order_states(data) -> States:
    """getOrderReport `data` -> {channel: {STATE: total}} without empty states."""
    result: States = {}
    for block in data if isinstance(data, list) else []:
        channel = str((block or {}).get("channel") or "").strip()
        if not channel:
            continue
        bucket = result.setdefault(channel, {})
        for row in block.get("data_report") or []:
            total = int((row or {}).get("total") or 0)
            if total:
                state = _norm(row.get("state")).upper()
                bucket[state] = bucket.get(state, 0) + total
    return result


def lost_count(states: Optional[Dict[str, int]]) -> int:
    return sum(v for k, v in (states or {}).items() if k in LOST_STATES)


def _only_lost(states: Dict[str, int]) -> bool:
    return all(k in LOST_STATES or k in UNCOUNTED_STATES for k, v in states.items() if v)


def _subtract(total: States, part: States) -> Optional[States]:
    """total - part, or None when the counts moved between the two API calls."""
    result: States = {}
    for channel in set(total) | set(part):
        left, right = total.get(channel, {}), part.get(channel, {})
        bucket = {}
        for state in set(left) | set(right):
            value = left.get(state, 0) - right.get(state, 0)
            if value < 0:
                return None
            if value:
                bucket[state] = value
        result[channel] = bucket
    return result


def isolate_lost_orders(
    start_ms: int,
    end_ms: int,
    fetch_states: Callable[[int, int], States],
    fetch_rows: Callable[[int, int], List[Dict]],
    known: Iterable[Dict] = (),
) -> Tuple[List[Dict], int]:
    """Locate every lost order in [start_ms, end_ms] (inclusive).

    `known` holds orders isolated earlier for the same window: branches whose lost
    count still equals the known count are not queried again, so a refresh only
    costs a few calls per order whose state changed.

    Returns (orders, unresolved). Each order is a dict with win_start_ms, win_end_ms,
    channel, order_count and items; kept known orders are returned unchanged.
    """
    known = list(known)
    orders: List[Dict] = []
    unresolved = 0

    def known_in(a: int, z: int, channel: str) -> List[Dict]:
        return [
            k for k in known
            if k["channel"] == channel and a <= k["win_start_ms"] and k["win_end_ms"] <= z
        ]

    root = fetch_states(start_ms, end_ms)
    channels = sorted(set(root) | {k["channel"] for k in known})
    stack = [(start_ms, end_ms, root, channels)]
    while stack:
        a, z, states, todo = stack.pop()
        pure, mixed = [], []
        for channel in todo:
            live = lost_count(states.get(channel))
            kept = known_in(a, z, channel)
            if live == sum(k["order_count"] for k in kept):
                orders.extend(kept)
            elif live == 0:
                continue  # state moved back: nothing to subtract any more
            elif _only_lost(states[channel]):
                pure.append(channel)
            else:
                mixed.append(channel)

        if pure:
            rows = fetch_rows(a, z)
            for channel in pure:
                orders.append(
                    {
                        "win_start_ms": a,
                        "win_end_ms": z,
                        "channel": channel,
                        "order_count": lost_count(states[channel]),
                        "items": [r for r in rows if r["channel"] == channel],
                    }
                )
        if not mixed:
            continue
        if a >= z:
            unresolved += sum(lost_count(states[c]) for c in mixed)
            continue
        middle = (a + z) // 2
        left = fetch_states(a, middle)
        right = _subtract(states, left)
        if right is None:
            right = fetch_states(middle + 1, z)
        stack.append((middle + 1, z, right, mixed))
        stack.append((a, middle, left, mixed))
    return orders, unresolved


def same_totals(left: Dict, right: Dict, revenue_tolerance: float = 50.0) -> bool:
    """Same quantities per key; restored prices may differ by rounding only."""
    return left.keys() == right.keys() and all(
        left[k][0] == right[k][0] and abs(left[k][1] - right[k][1]) <= revenue_tolerance for k in left
    )


def classify_receipt(note) -> str:
    """cancel: goods never counted as sold (cancelled order, livestream loan), must not be subtracted."""
    text = _norm(note).lower()
    if any(mark in text for mark in ("vì hủy", "vì huỷ", "bị hủy", "bị huỷ", "live kol")):
        return "cancel"
    if text.startswith("nhập hàng trả về"):
        return "return"
    return "other"


def _item_map(items: Iterable[Dict]) -> Dict[str, float]:
    result: Dict[str, float] = {}
    for item in items:
        code = str(item.get("code") or "").strip().upper()
        if code:
            result[code] = result.get(code, 0.0) + float(item.get("qty") or 0)
    return result


def match_receipts(receipts: List[Dict], lost_orders: List[Dict]) -> Dict[str, int]:
    """Pair return receipts with lost orders so the same goods are not subtracted twice.

    Receipts carry no order id, so a pair needs the lost order to contain every
    receipt line and to be at most RECEIPT_MATCH_DAYS older. Exact matches win over
    partial ones, oldest order first. Returns {receipt_code: lost_order_id}.
    """
    by_code: Dict[str, List[Dict]] = {}
    remaining: Dict[int, int] = {}
    prepared = []
    for order in sorted(lost_orders, key=lambda o: o["win_start_ms"]):
        entry = {**order, "map": _item_map(order["items"])}
        remaining[order["id"]] = int(order["order_count"])
        for code in entry["map"]:
            by_code.setdefault(code, []).append(entry)
    for receipt in sorted(receipts, key=lambda r: r["receipt_ms"]):
        prepared.append((receipt, _item_map(receipt["items"])))

    matched: Dict[str, int] = {}
    for exact in (True, False):
        for receipt, wanted in prepared:
            if not wanted or receipt["receipt_code"] in matched:
                continue
            oldest = receipt["receipt_ms"] - RECEIPT_MATCH_DAYS * DAY_MS
            for order in by_code.get(next(iter(wanted)), []):
                if remaining[order["id"]] <= 0 or not oldest <= order["win_start_ms"] < receipt["receipt_ms"]:
                    continue
                have = order["map"]
                fits = have == wanted if exact else all(have.get(c, 0) >= q for c, q in wanted.items())
                if fits:
                    matched[receipt["receipt_code"]] = order["id"]
                    remaining[order["id"]] -= 1
                    break
    return matched
