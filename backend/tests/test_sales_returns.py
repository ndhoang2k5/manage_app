import io
import unittest
from unittest.mock import patch
from urllib import error

from services.salesReturnsUtils import (
    DAY_MS,
    classify_receipt,
    isolate_lost_orders,
    match_receipts,
    parse_order_states,
)


class ReportWindowTests(unittest.TestCase):
    def test_orders_on_the_edge_of_two_windows_are_counted_once(self):
        from unittest.mock import patch
        from services.salesManagementService import SalesManagementService as Service

        orders = [999, 1000, 1999, 2000]
        svc = Service.__new__(Service)

        def salework(url, method, payload):  # both bounds are exclusive on the real API
            return [o for o in orders if payload["time_start"] < o < payload["time_end"]]

        with patch.object(svc, "_request_salework", side_effect=salework):
            seen = svc._post_salework_report(0, 1000) + svc._post_salework_report(1000, 2000)
        self.assertEqual(seen, [999, 1000, 1999])


class FakeSalework:
    """Orders: (ms, channel, state, code, qty). Mirrors the behaviour measured on the real API."""

    def __init__(self, orders):
        self.orders = orders
        self.state_calls = 0

    def states(self, a, z):
        self.state_calls += 1
        result = {}
        for ms, channel, state, _code, _qty in self.orders:
            if a <= ms <= z:
                bucket = result.setdefault(channel, {})
                bucket[state] = bucket.get(state, 0) + 1
        return result

    def rows(self, a, z):
        return [
            {"code": code, "channel": channel, "shop_id": "s1", "name": "", "sold_qty": qty, "sold_revenue": qty * 10}
            for ms, channel, state, code, qty in self.orders
            if a <= ms <= z and state != "HỦY"
        ]

    def isolate(self, known=()):
        return isolate_lost_orders(0, DAY_MS - 1, self.states, self.rows, known)


class IsolateLostOrdersTests(unittest.TestCase):
    ORDERS = [
        (1000, "Shopee", "THÀNH CÔNG", "A", 1),
        (1001, "Shopee", "THẤT THU", "B", 2),
        (1002, "Shopee", "HỦY", "C", 9),
        (1001, "Tiktok", "THÀNH CÔNG", "D", 4),
        (50_000_000, "Tiktok", "THẤT THU", "E", 3),
        (DAY_MS - 1, "Shopee", "THẤT THU", "F", 1),
    ]

    def test_isolates_exactly_the_lost_orders(self):
        orders, unresolved = FakeSalework(self.ORDERS).isolate()
        found = sorted((o["channel"], i["code"], i["sold_qty"]) for o in orders for i in o["items"])
        self.assertEqual(found, [("Shopee", "B", 2), ("Shopee", "F", 1), ("Tiktok", "E", 3)])
        self.assertEqual(unresolved, 0)

    def test_unchanged_day_costs_one_call(self):
        first, _ = FakeSalework(self.ORDERS).isolate()
        api = FakeSalework(self.ORDERS)
        again, _ = api.isolate(first)
        self.assertEqual(api.state_calls, 1)
        self.assertCountEqual([id(o) for o in again], [id(o) for o in first])

    def test_refresh_adds_new_and_drops_reverted_orders(self):
        first, _ = FakeSalework(self.ORDERS).isolate()
        changed = list(self.ORDERS)
        changed[0] = (1000, "Shopee", "THẤT THU", "A", 1)       # delivery failed later
        changed[4] = (50_000_000, "Tiktok", "THÀNH CÔNG", "E", 3)  # delivered after all
        orders, unresolved = FakeSalework(changed).isolate(first)
        self.assertEqual(sum(o["order_count"] for o in orders), 3)
        self.assertNotIn("Tiktok", {o["channel"] for o in orders})
        self.assertEqual(unresolved, 0)

    def test_same_millisecond_orders_are_reported_not_guessed(self):
        orders, unresolved = FakeSalework(
            [(5, "Shopee", "THẤT THU", "A", 1), (5, "Shopee", "THÀNH CÔNG", "B", 1)]
        ).isolate()
        self.assertEqual((orders, unresolved), ([], 1))

    def test_parse_order_states(self):
        data = [{"channel": "Shopee", "data_report": [{"state": "HỦY", "total": 1}, {"state": "MỚI", "total": 0}]}]
        self.assertEqual(parse_order_states(data), {"Shopee": {"HỦY": 1}})
        self.assertEqual(parse_order_states([]), {})


class ReceiptTests(unittest.TestCase):
    def test_cancelled_goods_are_not_returns(self):
        self.assertEqual(classify_receipt("Nhập kho vì hủy 1 đơn hàng 261020ABC"), "cancel")
        self.assertEqual(classify_receipt("Nhập hàng trả về cho 1 đơn hàng"), "return")
        self.assertEqual(classify_receipt("npp Hùng huyền trả về"), "other")
        self.assertEqual(classify_receipt("Đơn hàng HCD1PL1 bị hủy bởi sw1"), "cancel")
        self.assertEqual(classify_receipt("Hàng đi live KOL trả về kho"), "cancel")
        self.assertEqual(classify_receipt("Nhập hoàn kho từ đơn đổi trả HCD1PL1"), "other")

    @staticmethod
    def _order(oid, ms, items, count=1):
        return {"id": oid, "win_start_ms": ms, "order_count": count,
                "items": [{"code": c, "qty": q} for c, q in items]}

    @staticmethod
    def _receipt(code, ms, items):
        return {"receipt_code": code, "receipt_ms": ms, "items": [{"code": c, "qty": q} for c, q in items]}

    def test_a_lost_order_absorbs_only_one_receipt(self):
        orders = [self._order(1, 10, [("A", 1)])]
        receipts = [self._receipt("R1", 100, [("A", 1)]), self._receipt("R2", 200, [("A", 1)])]
        self.assertEqual(match_receipts(receipts, orders), {"R1": 1})

    def test_exact_match_wins_and_partial_return_is_accepted(self):
        orders = [self._order(1, 10, [("A", 1), ("B", 1)]), self._order(2, 20, [("A", 1)])]
        receipts = [self._receipt("R1", 100, [("A", 1)]), self._receipt("R2", 200, [("B", 1)])]
        self.assertEqual(match_receipts(receipts, orders), {"R1": 2, "R2": 1})

    def test_order_must_precede_receipt_within_the_limit(self):
        orders = [self._order(1, 500, [("A", 1)]), self._order(2, 0, [("A", 1)])]
        receipts = [self._receipt("early", 400 + 61 * DAY_MS, [("B", 1)]), self._receipt("late", 61 * DAY_MS, [("A", 1)])]
        self.assertEqual(match_receipts(receipts, orders), {})


class RestoreMissingPricesTests(unittest.TestCase):
    def _report(self):
        return {"Tiktok": [{"shopId": 7, "products": [
            {"code": "a1", "amount": 2, "revenue": 0, "name": ""},
            {"code": "B1", "amount": 3, "revenue": 0, "name": ""},
            {"code": "GIFT", "amount": 1, "revenue": 0, "name": "Qua tang"},
            {"code": "C1", "amount": 1, "revenue": 5, "name": "C"},
            {"code": "NEW", "amount": 1, "revenue": 0, "name": ""},
        ]}]}

    def test_only_blanked_lines_are_filled_and_quantities_never_change(self):
        from services.salesManagementUtils import restore_missing_prices

        report = self._report()
        filled = restore_missing_prices(
            report, {("A1", "Tiktok", "7"): (99.0, "A")}, {"A1": (1.0, "x"), "B1": (10.0, "B"), "GIFT": (8.0, "g")}
        )
        lines = report["Tiktok"][0]["products"]
        self.assertEqual(filled, 2)
        self.assertEqual([p["revenue"] for p in lines], [198.0, 30.0, 0, 5, 0])
        self.assertEqual([p["amount"] for p in lines], [2, 3, 1, 1, 1])

    def test_same_totals_ignores_rounding_but_not_quantity(self):
        from services.salesReturnsUtils import same_totals

        self.assertTrue(same_totals({"k": (1.0, 100.0)}, {"k": (1.0, 100.01)}))
        self.assertFalse(same_totals({"k": (1.0, 100.0)}, {"k": (2.0, 100.0)}))
        self.assertFalse(same_totals({"k": (1.0, 0.0)}, {"k": (1.0, 99000.0)}))


class PersistRetryTests(unittest.TestCase):
    def test_deadlock_is_retried_and_other_errors_are_not(self):
        from unittest.mock import MagicMock
        from sqlalchemy.exc import DBAPIError
        from services.salesReturnsService import SalesReturnsService

        def failure(errno):
            orig = Exception("db")
            orig.errno = errno
            return DBAPIError("sql", {}, orig)

        svc = SalesReturnsService(MagicMock(), "ranbee")
        result = {"windows": None, "orders": [], "unresolved": 0}
        with patch("services.salesReturnsService.time.sleep"), \
                patch.object(svc, "_store_day", side_effect=[failure(1213), None]) as store:
            svc._persist_day(0, [], result)
            self.assertEqual(store.call_count, 2)
        with patch.object(svc, "_store_day", side_effect=failure(1064)) as store:
            with self.assertRaises(DBAPIError):
                svc._persist_day(0, [], result)
            self.assertEqual(store.call_count, 1)


class SyncCatchUpTests(unittest.TestCase):
    def _service(self):
        from services.salesManagementService import SalesManagementService
        return SalesManagementService(db=None, brand_key="himomi")

    def test_long_outage_is_caught_up_in_windows(self):
        svc = self._service()
        now = 100 * DAY_MS
        calls = []
        with patch.object(svc, "_get_latest_synced_end", return_value=now - int(27.5 * DAY_MS)), \
                patch("services.salesManagementService.time.time", return_value=now / 1000), \
                patch.object(svc, "fetch_and_store", side_effect=lambda **k: calls.append((k["time_start"], k["time_end"])) or {}), \
                patch.object(svc, "sync_product_stock", return_value={"synced_count": 1}):
            result = svc.sync_now(user={"id": 0})
        self.assertEqual(len(calls), 28)
        self.assertEqual(calls[-1][1], now)
        self.assertTrue(all(z - a <= svc.max_report_window_ms for a, z in calls))
        self.assertTrue(all(calls[i][1] == calls[i + 1][0] for i in range(27)))
        self.assertTrue(result["sales"]["synced"])

    def test_stock_is_synced_even_when_sales_fail(self):
        svc = self._service()
        with patch.object(svc, "_get_latest_synced_end", return_value=0), \
                patch("services.salesManagementService.time.time", return_value=3600), \
                patch.object(svc, "fetch_and_store", side_effect=ValueError("400")), \
                patch.object(svc, "sync_product_stock", return_value={"synced_count": 1}) as stock:
            with self.assertRaisesRegex(ValueError, "400"):
                svc.sync_now(user={"id": 0})
        stock.assert_called_once()

    def test_http_error_body_is_reported(self):
        svc = self._service()
        failure = lambda *a, **k: (_ for _ in ()).throw(
            error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(b'{"message":"token expired"}')))
        with patch.object(svc, "_get_salework_credentials", return_value={"client_id": "1", "token": "x"}), \
                patch("services.salesManagementService.request.urlopen", side_effect=failure), \
                patch("services.salesManagementService.time.sleep"):
            with self.assertRaisesRegex(ValueError, "token expired"):
                svc._post_salework_report(0, 1)


if __name__ == "__main__":
    unittest.main()
