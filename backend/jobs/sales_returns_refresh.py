"""Nightly job: bring stored sales to net figures.

Order states keep changing for weeks (late cancellation, failed delivery), so every
night the last SALEWORK_RETURNS_LOOKBACK_DAYS complete days are read again.

Manual run (inside the backend container):
    python -m jobs.sales_returns_refresh --brand unbee --from 2026-08-01 [--to 2026-08-31] [--lost-only]
"""
import argparse
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import text

from drivers.db_client import SessionLocal, engine
from jobs.sales_catalog_daily_refresh import seconds_until_next_run
from services.salesReturnsService import VN_TZ, SalesReturnsService, vn_day_start_ms
from services.salesReturnsUtils import DAY_MS

BRANDS = ("himomi", "ranbee", "unbee")
_worker_started = False


def refresh_brand(
    brand_key: str,
    first_day: int,
    last_day: int,
    refresh_sales: bool = True,
    workers: int = 2,
    receipts: bool = True,
    orders: bool = True,
) -> Dict:
    """Reconcile complete days first_day..last_day (VN midnights, inclusive), then receipts."""
    last_day = min(last_day, vn_day_start_ms() - DAY_MS)
    days = list(range(first_day, last_day + 1, DAY_MS)) if orders else []
    # The lock lives on its own connection: session commits may change connection.
    with engine.connect() as lock_conn:
        lock_name = f"sales_returns_{engine.url.database}_{brand_key}"
        if not lock_conn.execute(text("SELECT GET_LOCK(:n, 0)"), {"n": lock_name}).scalar():
            return {"skipped": "already running"}
        db = SessionLocal()
        try:
            service = SalesReturnsService(db, brand_key)
            result: Dict = {"days": 0, "refreshed": 0, "failed": [], "lost_orders": 0, "unresolved": 0}
            batch_size = 10
            for start in range(0, len(days), batch_size):
                part = service.reconcile_days(days[start:start + batch_size], refresh_sales, workers)
                for key in result:
                    result[key] += part[key]
                done = datetime.fromtimestamp(days[min(start + batch_size, len(days)) - 1] / 1000, VN_TZ)
                print(f"[sales-returns] brand={brand_key} up to {done:%Y-%m-%d}: {part}", flush=True)
            if receipts:
                result["receipts_synced"] = service.sync_receipts(first_day, int(time.time() * 1000))
                result.update(service.rebuild_receipt_items())
            print(f"[sales-returns] brand={brand_key} done: {result}", flush=True)
            return result
        finally:
            db.close()
            lock_conn.execute(text("SELECT RELEASE_LOCK(:n)"), {"n": lock_name})


def refresh_all(lookback_days: int) -> None:
    last_day = vn_day_start_ms() - DAY_MS
    for brand_key in BRANDS:
        try:
            refresh_brand(brand_key, last_day - (lookback_days - 1) * DAY_MS, last_day)
        except Exception as exc:
            print(f"[sales-returns] failed brand={brand_key}: {exc}", flush=True)


def _worker_loop(hour: int, lookback_days: int) -> None:
    while True:
        time.sleep(seconds_until_next_run(datetime.now(VN_TZ), hour))
        refresh_all(lookback_days)


def start_sales_returns_worker() -> None:
    global _worker_started
    if _worker_started or os.getenv("SALEWORK_RETURNS_REFRESH_ENABLED", "true").lower() != "true":
        return
    hour = max(0, min(23, int(os.getenv("SALEWORK_RETURNS_REFRESH_HOUR", "2"))))
    lookback = max(1, int(os.getenv("SALEWORK_RETURNS_LOOKBACK_DAYS", "45")))
    threading.Thread(
        target=_worker_loop, args=(hour, lookback), daemon=True, name="sales-returns-worker"
    ).start()
    _worker_started = True
    print(f"[sales-returns] worker started, daily at {hour:02d}:00, lookback={lookback} days")


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brand", choices=BRANDS, required=True)
    parser.add_argument("--from", dest="first", required=True, help="YYYY-MM-DD")
    parser.add_argument("--to", dest="last", help="YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--lost-only", action="store_true", help="keep stored sales, skip receipts")
    parser.add_argument("--receipts-only", action="store_true", help="only sync and match warehouse receipts")
    args = parser.parse_args(argv)

    def parse(value: str) -> int:
        return vn_day_start_ms(datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=VN_TZ))

    last = parse(args.last) if args.last else vn_day_start_ms() - timedelta(days=1) // timedelta(milliseconds=1)
    refresh_brand(
        args.brand, parse(args.first), last,
        refresh_sales=not args.lost_only, workers=args.workers, receipts=not args.lost_only,
        orders=not args.receipts_only,
    )


if __name__ == "__main__":
    main()
