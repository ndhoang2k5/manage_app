"""Keeps the tables that turn gross Salework sales into net sales up to date."""
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from services.salesManagementService import SalesManagementService
from services.salesManagementUtils import aggregate_sales_report_by_shop, restore_missing_prices
from services.salesReturnsUtils import (
    DAY_MS,
    classify_receipt,
    isolate_lost_orders,
    match_receipts,
    parse_order_states,
    same_totals,
)

VN_TZ = timezone(timedelta(hours=7))
HOUR_MS = 60 * 60 * 1000
RECEIPT_DONE_STATE = "HOÀN THÀNH"


def vn_day_start_ms(value: Optional[datetime] = None) -> int:
    """00:00 Asia/Ho_Chi_Minh of the given moment (default: now), in ms."""
    moment = (value or datetime.now(VN_TZ)).astimezone(VN_TZ)
    return int(moment.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def _iso_ms(value: str) -> int:
    return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)


class SalesReturnsService:
    def __init__(self, db: Session, brand_key: str):
        self.db = db
        self.sales = SalesManagementService(db, brand_key=brand_key)
        self.brand_key = self.sales.brand_key

    # --- Salework calls (no DB access, safe to run in worker threads) ---

    def _fetch_states(self, start_ms: int, end_ms: int):
        data = self.sales.call_salework_v2("getOrderReport", {"time_start": start_ms, "time_end": end_ms})
        return parse_order_states(data)

    def _fetch_report(self, start_ms: int, end_ms: int, shop_prices: Dict, code_prices: Dict) -> Dict:
        # Bounds are inclusive here, like those of getOrderReport.
        raw = self.sales._post_salework_report(start_ms, end_ms + 1)
        # Without this a refresh would wipe the revenue of products deleted on Salework.
        restore_missing_prices((raw.get("data") or {}).get("product_report") or {}, shop_prices, code_prices)
        return raw

    def _collect_day(
        self, day_start: int, known: List[Dict], stored: Dict, code_prices: Dict, refresh_sales: bool
    ) -> Dict:
        shop_prices = self.sales.unit_prices(stored)

        def fetch_rows(start_ms: int, end_ms: int) -> List[Dict]:
            raw = self._fetch_report(start_ms, end_ms, shop_prices, code_prices)
            return aggregate_sales_report_by_shop((raw.get("data") or {}).get("product_report") or {})

        windows = None
        if refresh_sales:
            live = {
                (r["code"], r["channel"], r["shop_id"]): (r["sold_qty"], r["sold_revenue"])
                for r in fetch_rows(day_start, day_start + DAY_MS - 1)
            }
            if stored["edge_runs"] or stored["longest_run_ms"] > HOUR_MS or not same_totals(live, stored["totals"]):
                # Hourly runs keep the time picker usable; [h, h+1h) avoids counting an edge twice.
                windows = [
                    (h, h + HOUR_MS, self._fetch_report(h, h + HOUR_MS - 1, shop_prices, code_prices))
                    for h in range(day_start, day_start + DAY_MS, HOUR_MS)
                ]
        orders, unresolved = isolate_lost_orders(
            day_start, day_start + DAY_MS - 1, self._fetch_states, fetch_rows, known
        )
        return {"windows": windows, "orders": orders, "unresolved": unresolved}

    # --- Lost orders ---

    def _load_known(self, days: List[int]) -> Dict[int, List[Dict]]:
        rows = self.db.execute(
            text(
                """
                SELECT id, day_start_ms, win_start_ms, win_end_ms, channel, order_count
                FROM sales_lost_orders
                WHERE brand_key = :b AND day_start_ms BETWEEN :lo AND :hi
                """
            ),
            {"b": self.brand_key, "lo": min(days), "hi": max(days)},
        ).fetchall()
        known: Dict[int, List[Dict]] = {}
        for r in rows:
            known.setdefault(int(r[1]), []).append(
                {
                    "id": int(r[0]),
                    "win_start_ms": int(r[2]),
                    "win_end_ms": int(r[3]),
                    "channel": r[4],
                    "order_count": int(r[5]),
                }
            )
        return known

    def _store_day(self, day_start: int, known: List[Dict], result: Dict) -> None:
        """Write one day's lost orders; does not commit."""
        kept = {o["id"] for o in result["orders"] if o.get("id")}
        for old in known:
            if old["id"] not in kept:
                self.db.execute(text("DELETE FROM sales_lost_orders WHERE id = :id"), {"id": old["id"]})
        for order in result["orders"]:
            if order.get("id"):
                continue
            order_id = self.db.execute(
                text(
                    """
                    INSERT INTO sales_lost_orders
                    (brand_key, day_start_ms, win_start_ms, win_end_ms, channel, order_count)
                    VALUES (:b, :day, :a, :z, :channel, :n)
                    """
                ),
                {
                    "b": self.brand_key, "day": day_start, "a": order["win_start_ms"],
                    "z": order["win_end_ms"], "channel": order["channel"], "n": order["order_count"],
                },
            ).lastrowid
            if order["items"]:
                self.db.execute(
                    text(
                        """
                        INSERT INTO sales_return_items
                        (brand_key, source, lost_order_id, event_ms, channel, shop_id, code, name,
                         return_qty, return_revenue)
                        VALUES (:b, 'lost_order', :oid, :ms, :channel, :shop, :code, :name, :q, :v)
                        """
                    ),
                    [
                        {
                            "b": self.brand_key, "oid": order_id, "ms": order["win_start_ms"],
                            "channel": i["channel"], "shop": i["shop_id"], "code": i["code"],
                            "name": (i.get("name") or "")[:255], "q": i["sold_qty"], "v": i["sold_revenue"],
                        }
                        for i in order["items"]
                    ],
                )
        self.db.execute(
            text(
                """
                INSERT INTO sales_return_days (brand_key, day_start_ms, lost_orders, unresolved_orders)
                VALUES (:b, :day, :n, :u)
                ON DUPLICATE KEY UPDATE lost_orders = VALUES(lost_orders),
                    unresolved_orders = VALUES(unresolved_orders), reconciled_at = CURRENT_TIMESTAMP
                """
            ),
            {
                "b": self.brand_key, "day": day_start,
                "n": sum(o["order_count"] for o in result["orders"]), "u": result["unresolved"],
            },
        )

    def _persist_day(self, day: int, known: List[Dict], result: Dict, attempts: int = 4) -> None:
        for attempt in range(1, attempts + 1):
            try:
                if result["windows"]:
                    self.sales.replace_windows(result["windows"])
                self._store_day(day, known, result)
                self.db.commit()
                return
            except DBAPIError as exc:
                self.db.rollback()
                # 1213 deadlock / 1205 lock wait: the realtime sync writes the same tables.
                if attempt == attempts or getattr(exc.orig, "errno", None) not in (1205, 1213):
                    raise
                time.sleep(attempt)

    def reconcile_days(self, days: List[int], refresh_sales: bool = True, workers: int = 2) -> Dict:
        """Refresh stored sales and lost orders for complete days. One failing day does not stop the rest."""
        days = sorted(set(int(d) for d in days))
        summary = {"days": 0, "refreshed": 0, "failed": [], "lost_orders": 0, "unresolved": 0}
        if not days:
            return summary
        known = self._load_known(days)
        stored = {
            day: self.sales.get_stored_totals(day, day + DAY_MS) for day in days
        }
        code_prices = self.sales.load_code_prices()
        self.db.rollback()  # release the read snapshot before the long API phase
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {
                pool.submit(
                    self._collect_day, day, known.get(day, []), stored[day], code_prices, refresh_sales
                ): day
                for day in days
            }
            for future in as_completed(futures):
                day = futures.pop(future)
                try:
                    result = future.result()
                    self._persist_day(day, known.get(day, []), result)
                    summary["refreshed"] += 1 if result["windows"] else 0
                    summary["days"] += 1
                    summary["lost_orders"] += sum(o["order_count"] for o in result["orders"])
                    summary["unresolved"] += result["unresolved"]
                except Exception as exc:
                    self.db.rollback()
                    summary["failed"].append(day)
                    label = datetime.fromtimestamp(day / 1000, VN_TZ).strftime("%Y-%m-%d")
                    print(f"[sales-returns] brand={self.brand_key} day={label} failed: {exc}")
        return summary

    # --- Warehouse return receipts ---

    def sync_receipts(self, start_ms: int, end_ms: int) -> int:
        stored = 0
        cursor_start = int(start_ms)
        while cursor_start < end_ms:
            cursor_end = min(cursor_start + 7 * DAY_MS, int(end_ms))
            cursor = 0
            while True:
                data = self.sales.call_salework_v2(
                    "getInventoryTransaction",
                    {
                        "time_start": cursor_start, "time_end": cursor_end,
                        "type_transaction": "returnImport", "next_cursor": cursor,
                    },
                ) or {}
                batch = data.get("transactions") or []
                if batch:
                    self._store_receipts(batch)
                    stored += len(batch)
                following = data.get("next_cursor")
                if not batch or not following or following == cursor:
                    break
                cursor = following
            cursor_start = cursor_end
        return stored

    def _store_receipts(self, batch: List[Dict]) -> None:
        self.db.execute(
            text(
                """
                INSERT INTO sales_return_receipts
                (brand_key, receipt_code, receipt_ms, kind, state, note, items_json)
                VALUES (:b, :code, :ms, :kind, :state, :note, :items)
                ON DUPLICATE KEY UPDATE receipt_ms = VALUES(receipt_ms), kind = VALUES(kind),
                    state = VALUES(state), note = VALUES(note), items_json = VALUES(items_json)
                """
            ),
            [
                {
                    "b": self.brand_key,
                    "code": str(tx["code"]),
                    "ms": _iso_ms(tx.get("createdAt") or tx["updatedAt"]),
                    "kind": classify_receipt(tx.get("note")),
                    "state": str(tx.get("state") or ""),
                    "note": str(tx.get("note") or "")[:255],
                    "items": json.dumps(
                        [
                            {"code": str(i.get("productCode") or "").strip().upper(), "qty": float(i.get("amount") or 0)}
                            for i in tx.get("items") or []
                        ]
                    ),
                }
                for tx in batch
            ],
        )
        self.db.commit()

    def rebuild_receipt_items(self) -> Dict:
        """Subtract the receipts that do not belong to an already subtracted lost order."""
        receipts = [
            {"receipt_code": r[0], "receipt_ms": int(r[1]), "items": json.loads(r[2])}
            for r in self.db.execute(
                text(
                    """
                    SELECT receipt_code, receipt_ms, items_json FROM sales_return_receipts
                    WHERE brand_key = :b AND kind <> 'cancel' AND state = :done
                    """
                ),
                {"b": self.brand_key, "done": RECEIPT_DONE_STATE},
            ).fetchall()
        ]
        orders: Dict[int, Dict] = {}
        for r in self.db.execute(
            text(
                """
                SELECT o.id, o.win_start_ms, o.order_count, i.code, i.return_qty
                FROM sales_lost_orders o JOIN sales_return_items i ON i.lost_order_id = o.id
                WHERE o.brand_key = :b
                """
            ),
            {"b": self.brand_key},
        ).fetchall():
            order = orders.setdefault(
                int(r[0]),
                {"id": int(r[0]), "win_start_ms": int(r[1]), "order_count": int(r[2]), "items": []},
            )
            order["items"].append({"code": r[3], "qty": float(r[4])})

        matched = match_receipts(receipts, list(orders.values()))
        prices = {
            str(r[0]).upper(): float(r[1] or 0)
            for r in self.db.execute(
                text(
                    """
                    SELECT i.code, SUM(i.sold_revenue) / SUM(i.sold_qty)
                    FROM sales_report_items i JOIN sales_report_runs r ON r.id = i.run_id
                    WHERE r.brand_key = :b AND r.time_start >= :since
                      AND i.sold_revenue > 0 AND i.sold_qty > 0
                    GROUP BY i.code
                    """
                ),
                {
                    "b": self.brand_key,
                    "since": min((x["receipt_ms"] for x in receipts), default=0) - 60 * DAY_MS,
                },
            ).fetchall()
        }
        lines = [
            {
                "b": self.brand_key, "rc": receipt["receipt_code"], "ms": receipt["receipt_ms"],
                "code": item["code"], "q": item["qty"],
                "v": round(item["qty"] * prices.get(item["code"], 0.0), 2),
            }
            for receipt in receipts if receipt["receipt_code"] not in matched
            for item in receipt["items"] if item["code"] and item["qty"] > 0
        ]
        try:
            self.db.execute(
                text("DELETE FROM sales_return_items WHERE brand_key = :b AND source = 'receipt'"),
                {"b": self.brand_key},
            )
            if lines:
                self.db.execute(
                    text(
                        """
                        INSERT INTO sales_return_items
                        (brand_key, source, receipt_code, event_ms, code, return_qty, return_revenue)
                        VALUES (:b, 'receipt', :rc, :ms, :code, :q, :v)
                        """
                    ),
                    lines,
                )
            self.db.execute(
                text("UPDATE sales_return_receipts SET matched_lost_order_id = NULL WHERE brand_key = :b"),
                {"b": self.brand_key},
            )
            if matched:
                self.db.execute(
                    text(
                        """
                        UPDATE sales_return_receipts SET matched_lost_order_id = :oid
                        WHERE brand_key = :b AND receipt_code = :rc
                        """
                    ),
                    [{"b": self.brand_key, "rc": code, "oid": oid} for code, oid in matched.items()],
                )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return {
            "receipts": len(receipts), "matched": len(matched),
            "subtracted_qty": sum(line["q"] for line in lines),
        }
