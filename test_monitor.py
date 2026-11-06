import copy
import csv
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError

from monitor import API, DataError, Monitor, Store, DEFAULT_WALLET, export_csv, load_config


def activity(**changes):
    row = dict(proxy_wallet=DEFAULT_WALLET, timestamp=101, condition_id="condition",
               type="TRADE", size=10, usdc_size=5, price=.5, transaction_hash="same-tx",
               token_id="token", side="BUY", outcome_index=0, title="BTC", outcome="Up",
               event_slug="btc-example")
    return {**row, **changes}


def position(size=10, token="token"):
    return dict(proxy_wallet=DEFAULT_WALLET, token_id=token, current_size=size,
                title="BTC", outcome="Up", event_slug="btc-example")


class FakeAPI:
    def __init__(self):
        self.activities = []
        self.positions = []
        self.fail = False
        self.calls = []

    def pages(self, route, params):
        self.calls.append((route, params))
        pages = self.activities if route.endswith("activity") else self.positions
        for page in pages:
            yield copy.deepcopy(page)
        if self.fail:
            raise DataError("incomplete walk")


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(None)
        self.store = Store(":memory:")
        self.api = FakeAPI()
        self.now = 100
        self.monitor = Monitor(self.config, self.store, self.api, clock=lambda: self.now)
        self.now = 102

    def tearDown(self):
        self.store.close()

    def count(self, table):
        return self.store.db.execute("SELECT count(*) FROM " + table).fetchone()[0]

    def test_multipage_same_transaction_and_identical_fills_are_retained(self):
        self.api.activities = [[activity()], [activity(), activity(token_id="other")]]
        self.monitor.sync_activity()
        self.monitor.sync_activity()
        self.assertEqual(self.count("activities"), 3)
        self.assertEqual(self.count("outbox"), 3)
        self.assertEqual(self.api.calls[0][1]["start"], 100)

    def test_metadata_enrichment_does_not_duplicate_trade(self):
        self.api.activities = [[activity(title="")]]
        self.monitor.sync_activity()
        self.api.activities = [[activity(title="BTC enriched")]]
        self.monitor.sync_activity()
        self.assertEqual(self.count("activities"), 1)

    def test_failed_pagination_rolls_back_records_and_checkpoint(self):
        self.api.activities = [[activity()]]
        self.api.fail = True
        with self.assertRaises(DataError):
            self.monitor.sync_activity()
        self.assertEqual(self.count("activities"), 0)
        self.assertIsNone(self.store.get(DEFAULT_WALLET + ":checkpoint"))
        self.api.fail = False
        self.monitor.sync_activity()
        self.assertEqual(self.count("activities"), 1)

    def test_late_arrival_and_restart_use_saved_checkpoint(self):
        self.monitor.sync_activity()
        restarted = Monitor(self.config, self.store, self.api, clock=lambda: 200)
        self.api.activities = [[activity()]]
        restarted.sync_activity()
        self.assertEqual(self.count("activities"), 1)
        self.assertEqual(self.api.calls[-1][1]["start"], 100)

    def test_startup_does_not_request_old_history(self):
        self.monitor.sync_activity()
        self.assertEqual(self.api.calls[0][1]["start"], 100)

    def test_filters_keep_raw_records(self):
        self.config["min_trade_amount"] = 100
        self.api.activities = [[activity(), activity(type="MERGE", side="")]]
        self.monitor.sync_activity()
        self.assertEqual(self.count("activities"), 2)
        self.assertEqual(self.count("outbox"), 0)

    def test_invalid_rows_do_not_advance(self):
        for row in (activity(price=None), activity(side="IN"), activity(timestamp=99),
                    activity(proxy_wallet="0x" + "0" * 40)):
            self.api.activities = [[row]]
            with self.assertRaises(DataError):
                self.monitor.sync_activity()
            self.assertEqual(self.count("activities"), 0)

    def test_position_baseline_and_disappearance_are_not_a_sell(self):
        self.api.positions = [[position()]]
        self.monitor.sync_positions()
        self.assertEqual(self.count("outbox"), 0)
        self.api.positions = [[]]
        self.monitor.sync_positions()
        text = self.store.db.execute("SELECT message FROM outbox").fetchone()[0]
        self.assertIn("原因待确认", text)
        self.assertIn("未返回", text)
        self.assertNotIn("卖出\n", text)

    def test_partial_position_walk_does_not_create_false_disappearance(self):
        self.api.positions = [[position()]]
        self.monitor.sync_positions()
        self.api.positions = [[]]
        self.api.fail = True
        with self.assertRaises(DataError):
            self.monitor.sync_positions()
        self.assertEqual(self.count("snapshots"), 1)
        self.assertEqual(self.count("outbox"), 0)

    def test_stdout_failure_keeps_outbox_pending(self):
        self.api.activities = [[activity()]]
        self.monitor.sync_activity()
        def fail(*args, **kwargs):
            raise OSError("broken pipe")
        with self.assertRaises(OSError):
            self.store.flush(fail)
        self.assertIsNone(self.store.db.execute("SELECT sent FROM outbox").fetchone()[0])
        self.store.flush(lambda *args, **kwargs: None)
        self.assertIsNotNone(self.store.db.execute("SELECT sent FROM outbox").fetchone()[0])

    def test_csv_formula_protection(self):
        self.api.activities = [[activity(title="=HYPERLINK(1)")]]
        self.monitor.sync_activity()
        with tempfile.TemporaryDirectory() as tmp:
            filename = Path(tmp) / "trades.csv"
            export_csv(self.store, filename)
            with filename.open(encoding="utf-8-sig", newline="") as f:
                row = next(csv.DictReader(f))
            self.assertEqual(row["title"], "'=HYPERLINK(1)")


class TransportTests(unittest.TestCase):
    def test_cursor_preserves_filters_and_repeated_cursor_fails(self):
        api = API(load_config(None))
        calls = []
        def get(route, params):
            calls.append(dict(params))
            return {"data": [activity()], "pagination": {"has_more": True, "next_cursor": "same"}}
        api.get = get
        with self.assertRaises(DataError):
            list(api.pages("/v2/activity", {"user": DEFAULT_WALLET, "start": 100, "end": 200}))
        self.assertEqual(calls[1]["start"], 100)
        self.assertEqual(calls[1]["cursor"], "same")

    def test_retry_after_is_honored(self):
        sleeps = []
        requests = []
        class Response(BytesIO):
            def geturl(self):
                return "https://data-api.polymarket.com/v2/status"
        def opener(req, **kwargs):
            requests.append(req)
            if len(requests) == 1:
                raise HTTPError(req.full_url, 429, "busy", {"Retry-After": "12"}, None)
            return Response(b'{"data": {}}')
        result = API(load_config(None), opener=opener, sleep=sleeps.append).get("/v2/status", {})
        self.assertEqual(result, {"data": {}})
        self.assertEqual(sleeps, [12])

    def test_profile_mismatch_fails(self):
        api = API(load_config(None))
        api.get = lambda *args, **kwargs: {"proxyWallet": DEFAULT_WALLET, "name": "other"}
        with self.assertRaises(DataError):
            api.verify()


if __name__ == "__main__":
    unittest.main()
