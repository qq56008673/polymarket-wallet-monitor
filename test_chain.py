import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from chain import (
    ChainWatcher, MarketCache, RpcPool, decode_v1_fill, decode_v2_fill,
    keccak256, trade_dedupe_key, V1_TOPIC, V2_TOPIC, V2_CTF,
)
from monitor import Monitor, Store, load_config
from paper import PaperEngine
from test_monitor import FakeAPI, activity


WALLET = "0x32ed2e546b187ca15e2841edc82b22c713cf8ec3"


def pad(addr):
    return "0x" + ("0" * 24) + addr.lower()[2:]


def v2_log(side=0, token=123, maker_amt=20_000000, taker_amt=500_000000,
           maker=WALLET, taker="0x" + "2" * 40, tx="0xabc", log_index=7, block=100):
    data = b"".join(int(x).to_bytes(32, "big") for x in (
        side, token, maker_amt, taker_amt, 0, 0, 0,
    ))
    return {
        "address": V2_CTF,
        "topics": [V2_TOPIC, "0x" + "11" * 32, pad(maker), pad(taker)],
        "data": "0x" + data.hex(),
        "blockNumber": hex(block),
        "transactionHash": tx,
        "logIndex": hex(log_index),
    }


class DecodeTests(unittest.TestCase):
    def test_keccak_empty(self):
        self.assertEqual(keccak256(b"").hex(), "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470")

    def test_v2_buy_decode(self):
        parsed = decode_v2_fill(v2_log(), WALLET)
        self.assertEqual(parsed["side"], "BUY")
        self.assertEqual(parsed["size"], Decimal(500))
        self.assertEqual(parsed["usdc_size"], Decimal(20))
        self.assertEqual(parsed["price"], Decimal("0.04"))
        self.assertEqual(parsed["token_id"], "123")

    def test_v2_sell_decode(self):
        parsed = decode_v2_fill(v2_log(side=1, maker_amt=100_000000, taker_amt=55_000000), WALLET)
        self.assertEqual(parsed["side"], "SELL")
        self.assertEqual(parsed["size"], Decimal(100))
        self.assertEqual(parsed["usdc_size"], Decimal(55))
        self.assertEqual(parsed["price"], Decimal("0.55"))

    def test_v2_counterparty_leg_skipped(self):
        # When wallet is only the taker of someone else's order, skip (maker event covers us).
        parsed = decode_v2_fill(v2_log(maker="0x" + "9" * 40, taker=WALLET), WALLET)
        self.assertIsNone(parsed)

    def test_v1_buy_and_sell(self):
        # makerAsset=0 (USDC), takerAsset=token → maker BUY
        data = b"".join(int(x).to_bytes(32, "big") for x in (0, 99, 10_000000, 25_000000, 0))
        log = {
            "topics": [V1_TOPIC, "0x" + "aa" * 32, pad(WALLET), pad("0x" + "3" * 40)],
            "data": "0x" + data.hex(),
        }
        buy = decode_v1_fill(log, WALLET)
        self.assertEqual(buy["side"], "BUY")
        self.assertEqual(buy["token_id"], "99")
        self.assertEqual(buy["size"], Decimal(25))
        self.assertEqual(buy["usdc_size"], Decimal(10))
        # makerAsset=token, takerAsset=0 → maker SELL
        data = b"".join(int(x).to_bytes(32, "big") for x in (99, 0, 25_000000, 10_000000, 0))
        log["data"] = "0x" + data.hex()
        sell = decode_v1_fill(log, WALLET)
        self.assertEqual(sell["side"], "SELL")
        self.assertEqual(sell["size"], Decimal(25))

    def test_dedupe_key_normalizes_size(self):
        a = trade_dedupe_key("0xAbC", "1", "BUY", "500.0")
        b = trade_dedupe_key("0xabc", "1", "BUY", 500)
        self.assertEqual(a, b)


class FakeRpc:
    def __init__(self, tip=200, logs=None, times=None):
        self.tip = tip
        self.logs = logs or []
        self.times = times or {}
        self.calls = []

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "eth_blockNumber":
            return hex(self.tip)
        if method == "eth_getBlockByNumber":
            num = int(params[0], 16)
            return {"timestamp": hex(self.times.get(num, 1_000_000 + num))}
        if method == "eth_getLogs":
            return list(self.logs)
        raise RuntimeError(method)


class FakeMarkets:
    def lookup(self, token_id):
        return {
            "title": "Test Market",
            "outcome": "Up",
            "outcome_index": 0,
            "condition_id": "0x" + "1" * 64,
            "event_slug": "test-market",
            "raw": {},
        }


class ChainWatcherTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(None)
        self.store = Store(":memory:")
        self.rpc = FakeRpc(tip=150, logs=[v2_log(block=140, tx="0xdead", log_index=3)])
        self.watcher = ChainWatcher(self.config, self.store, clock=lambda: 1_000_200,
                                    rpc=self.rpc, markets=FakeMarkets())

    def tearDown(self):
        self.store.close()

    def test_first_poll_sets_checkpoint_without_backfill(self):
        fills, tip = self.watcher.poll()
        self.assertEqual(fills, [])
        self.assertEqual(tip, 150)
        self.assertEqual(int(self.store.get(WALLET + ":chain:block")), 150)

    def test_second_poll_returns_new_fill(self):
        self.watcher.poll()
        self.rpc.tip = 160
        self.rpc.logs = [v2_log(block=155, tx="0xbeef", log_index=9)]
        fills, tip = self.watcher.poll()
        self.assertEqual(tip, 160)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["transaction_hash"], "0xbeef")
        self.assertEqual(fills[0]["title"], "Test Market")
        self.assertEqual(fills[0]["side"], "BUY")


class IntegrationDedupeTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(None)
        self.store = Store(":memory:")
        self.api = FakeAPI()
        self.now = 1_000_000
        self.rpc = FakeRpc(tip=10, logs=[])
        self.chain = ChainWatcher(self.config, self.store, clock=lambda: self.now,
                                  rpc=self.rpc, markets=FakeMarkets())
        self.monitor = Monitor(self.config, self.store, self.api, clock=lambda: self.now, chain=self.chain)

    def tearDown(self):
        self.store.close()

    def test_chain_first_then_api_no_double_alert(self):
        # Advance chain checkpoint past genesis
        self.chain.poll()
        self.rpc.tip = 20
        self.rpc.logs = [v2_log(block=15, tx="0xdup", log_index=1, token=42)]
        self.now = 1_000_100
        self.monitor.sync_chain()
        outboxes = self.store.db.execute("SELECT message FROM outbox").fetchall()
        self.assertEqual(len(outboxes), 1)
        self.assertIn("来源：链上", outboxes[0][0])
        # API later delivers same economic trade
        self.now = 1_000_200
        self.api.activities = [[activity(
            timestamp=self.now - 10, token_id="42", size=500, usdc_size=20, price=0.04,
            transaction_hash="0xdup", side="BUY",
            condition_id="0x" + "1" * 64, title="Test Market", outcome="Up",
        )]]
        self.monitor.sync_activity()
        messages = [r[0] for r in self.store.db.execute("SELECT message FROM outbox")]
        self.assertEqual(len(messages), 1)  # no second alert
        acts = self.store.db.execute("SELECT count(*) FROM activities").fetchone()[0]
        self.assertEqual(acts, 2)  # chain + api rows retained for audit

    def test_paper_ignores_duplicate_source(self):
        paper = PaperEngine(self.store, self.config, clock=lambda: self.now)
        # Pretend chain already papered this key
        key = trade_dedupe_key("0xdup", "token", "BUY", 100)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO trade_keys VALUES(?,?,?,1,?)",
                (key, "chain", "chain:0xdup:1", self.now),
            )
            self.store.db.execute(
                "INSERT INTO paper_accounts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("default", WALLET, self.now, "1000", "1000", "0", "0",
                 json.dumps({k: self.config[k] for k in sorted(self.config) if k.startswith("paper_")}),
                 0, 0, "1000", "0"),
            )
        self.api.activities = [[activity(
            timestamp=self.now, token_id="token", size=100, usdc_size=50, price=0.5,
            transaction_hash="0xdup", side="BUY",
        )]]
        self.monitor.sync_activity()
        paper.process()
        row = self.store.db.execute(
            "SELECT status, reason FROM paper_events ORDER BY source_row DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row[0], "IGNORED")
        self.assertEqual(row[1], "duplicate_source")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM paper_fills").fetchone()[0], 0)


def rpc_body(payload):
    import io
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "result": payload}).encode()

    class Body(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    return Body(raw)


class FailoverTests(unittest.TestCase):
    def test_timeout_rotates_and_lagging_tip_is_not_used(self):
        from chain import RpcPool
        seen = []

        def opener(request, timeout):
            url = request.full_url
            body = json.loads(request.data.decode())
            seen.append((url, body["method"]))
            if body["method"] == "eth_blockNumber":
                tip = 100 if url.endswith("/a") else 130
                return rpc_body(hex(tip))
            if url.endswith("/a"):
                raise TimeoutError("slow node")
            return rpc_body([])

        pool = RpcPool(["https://rpc.example/a", "https://rpc.example/b"], opener=opener,
                       clock=lambda: 1_000, max_lag=4)
        self.assertEqual(pool.healthy_tip(), 130)
        self.assertEqual(pool.active_url(), "https://rpc.example/b")
        self.assertEqual(pool.health["https://rpc.example/a"]["status"], "lagging")
        self.assertEqual(pool.call("eth_getLogs", [{}]), [])
        self.assertTrue(all(url.endswith("/b") for url, method in seen if method == "eth_getLogs"))

    def test_health_failure_is_recorded(self):
        from chain import RpcPool
        store = Store(":memory:")

        def opener(request, timeout):
            raise TimeoutError("down")

        pool = RpcPool(["https://rpc.example/a", "https://rpc.example/b"], opener=opener,
                       clock=lambda: 50, store=store, max_lag=4)
        with self.assertRaises(RuntimeError):
            pool.call("eth_blockNumber", [])
        saved = json.loads(store.get("chain:rpc_health"))
        self.assertGreaterEqual(saved["nodes"]["https://rpc.example/a"]["consecutive_failures"], 1)
        self.assertEqual(saved["nodes"]["https://rpc.example/a"]["status"], "error")
        store.close()


class CursorSafetyTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(None)
        self.config["chain_max_span"] = 64
        self.store = Store(":memory:")
        self.now = 1_000_000

    def tearDown(self):
        self.store.close()

    def test_span_walks_forward_without_skipping_or_duplicating(self):
        rpc = FakeRpc(tip=10, logs=[])
        watcher = ChainWatcher(self.config, self.store, clock=lambda: self.now, rpc=rpc, markets=FakeMarkets())
        watcher.poll()
        rpc.tip = 200
        rpc.logs = [
            v2_log(block=20, tx="0xnear", log_index=1),
            v2_log(block=180, tx="0xfar", log_index=2),
        ]
        fills, cursor = watcher.poll()
        self.assertEqual([fill["transaction_hash"] for fill in fills], ["0xnear"])
        self.assertEqual(cursor, 10 + 64)
        monitor = Monitor(self.config, self.store, FakeAPI(), clock=lambda: self.now, chain=watcher)
        monitor.sync_chain()
        self.assertEqual(int(self.store.get(WALLET + ":chain:block")), 74)
        found = []
        for _ in range(6):
            fills, cursor = watcher.poll()
            found.extend(fill["transaction_hash"] for fill in fills)
            monitor.sync_chain()
            if cursor >= 180 and found:
                break
        self.assertEqual(found, ["0xfar"])
        self.assertGreaterEqual(int(self.store.get(WALLET + ":chain:block")), 180)
        monitor.sync_chain()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)

    def test_failed_lookup_does_not_pass_the_block_and_retry_dedupes(self):
        class FlakyMarkets(FakeMarkets):
            def lookup(self, token_id):
                if token_id == "999":
                    raise RuntimeError("gamma down")
                return super().lookup(token_id)

        rpc = FakeRpc(tip=10, logs=[])
        watcher = ChainWatcher(self.config, self.store, clock=lambda: self.now, rpc=rpc, markets=FlakyMarkets())
        watcher.poll()
        rpc.tip = 20
        rpc.logs = [
            v2_log(block=12, tx="0xok", log_index=1, token=7),
            v2_log(block=13, tx="0xwait", log_index=2, token=999),
        ]
        fills, cursor = watcher.poll()
        self.assertEqual(cursor, 12)
        self.assertEqual([fill["transaction_hash"] for fill in fills], ["0xok"])
        monitor = Monitor(self.config, self.store, FakeAPI(), clock=lambda: self.now, chain=watcher)
        monitor.sync_chain()
        rpc.logs = [v2_log(block=13, tx="0xwait", log_index=2, token=7)]
        fills, cursor = watcher.poll()
        self.assertEqual(cursor, 20)
        self.assertEqual(fills[0]["transaction_hash"], "0xwait")
        monitor.sync_chain()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)

    def test_rpc_error_keeps_cursor_then_one_fill_survives_replay(self):
        class FlakyRpc(FakeRpc):
            def __init__(self):
                super().__init__(tip=10, logs=[])
                self.fail = False

            def call(self, method, params):
                if method == "eth_getLogs" and self.fail:
                    self.fail = False
                    raise TimeoutError("timeout")
                return super().call(method, params)

        rpc = FlakyRpc()
        watcher = ChainWatcher(self.config, self.store, clock=lambda: self.now, rpc=rpc, markets=FakeMarkets())
        monitor = Monitor(self.config, self.store, FakeAPI(), clock=lambda: self.now, chain=watcher)
        monitor.sync_chain()
        self.assertEqual(int(self.store.get(WALLET + ":chain:block")), 10)
        rpc.tip = 16
        rpc.logs = [v2_log(block=14, tx="0xonce", log_index=4)]
        rpc.fail = True
        with self.assertRaises(TimeoutError):
            monitor.sync_chain()
        self.assertEqual(int(self.store.get(WALLET + ":chain:block")), 10)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        monitor.sync_chain()
        monitor.sync_chain()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
        self.assertEqual(int(self.store.get(WALLET + ":chain:block")), 16)

    def test_default_path_is_chain_only(self):
        config = load_config(None)
        self.assertFalse(config["api_enabled"])
        self.assertTrue(config["chain_enabled"])
        self.assertGreaterEqual(len(config["chain_rpc_urls"]), 4)
        self.assertIn("https://polygon-bor-rpc.publicnode.com", config["chain_rpc_urls"])
        self.assertIn("https://polygon.drpc.org", config["chain_rpc_urls"])
        rpc = FakeRpc(tip=5, logs=[])
        watcher = ChainWatcher(config, self.store, clock=lambda: self.now, rpc=rpc, markets=FakeMarkets())
        api = FakeAPI()
        monitor = Monitor(config, self.store, api, clock=lambda: self.now, chain=watcher)
        monitor.sync_chain()
        rpc.tip = 8
        rpc.logs = [v2_log(block=7, tx="0xapi", log_index=1)]
        monitor.cycle()
        self.assertEqual(api.calls, [])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
