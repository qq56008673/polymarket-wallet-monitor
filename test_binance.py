from datetime import datetime, timezone
from decimal import Decimal
import json
import unittest
from zoneinfo import ZoneInfo

from binance_predict import (
    BinanceError, BinanceMirror, OrderGate, build_place_query, match_market, parse_signal,
    sign_query, simulate_quote,
)
from monitor import Store, load_config


def topic(end, start=None, symbol="BTC", chain="56", collateral="USDT", trading="OPEN",
          outcomes=None, market_id=10):
    start = end - 300 if start is None else start
    outcomes = outcomes or [
        {"name": "Up", "token_id": "up-token", "index": 0},
        {"name": "Down", "token_id": "down-token", "index": 1},
    ]
    return {
        "market_topic_id": 7, "market_id": market_id, "vendor": "predict_fun",
        "chain_id": chain, "collateral": collateral, "symbol": symbol,
        "title": "BTC Up or Down 5m", "start": start, "end": end, "interval": end - start,
        "trading_status": trading, "fee_rate_bps": 0, "outcomes": outcomes,
    }


class ParseMatchTests(unittest.TestCase):
    def test_parses_polymarket_et_window_and_matches_usdt_bsc_market(self):
        zone = ZoneInfo("America/New_York")
        start = datetime(2026, 11, 7, 2, 0, tzinfo=zone)
        end = datetime(2026, 11, 7, 2, 5, tzinfo=zone)
        signal = {
            "title": "Bitcoin Up or Down - November 7, 2:00AM-2:05AM ET",
            "outcome": "Up", "side": "BUY", "price": "0.55", "usdc_size": "20",
            "timestamp": int(start.timestamp()) + 10,
        }
        parsed = parse_signal(signal)
        self.assertEqual(parsed["asset"], "BTC")
        self.assertEqual(parsed["direction"], "up")
        self.assertEqual(parsed["interval"], 300)
        self.assertEqual(parsed["end"], int(end.timestamp()))
        matched = match_market(signal, [
            topic(int(end.timestamp()), market_id=11),
            topic(int(end.timestamp()) + 3600, symbol="ETH", market_id=12),
            topic(int(end.timestamp()), collateral="USDC", market_id=13),
            topic(int(end.timestamp()), chain="1", market_id=14),
        ])
        self.assertEqual(matched["market_id"], 11)
        self.assertEqual(matched["outcome"]["token_id"], "up-token")
        self.assertEqual(matched["collateral"], "USDT")
        self.assertEqual(matched["chain_id"], "56")

    def test_short_title_matches_the_open_round(self):
        signal = {"title": "BTC Up or Down 5m", "outcome": "Down", "side": "SELL",
                  "price": "0.4", "size": "8", "timestamp": 1_000}
        matched = match_market(signal, [topic(1_200, start=900)])
        self.assertEqual(matched["outcome"]["name"], "Down")

    def test_ambiguous_and_unrelated_titles(self):
        signal = {"title": "Bitcoin Up or Down 5m", "outcome": "Up", "side": "BUY",
                  "price": "0.5", "timestamp": 1_000}
        with self.assertRaises(BinanceError) as ambiguous:
            match_market(signal, [topic(1_200, start=900, market_id=1), topic(1_200, start=900, market_id=2)])
        self.assertEqual(str(ambiguous.exception), "ambiguous_market")
        self.assertIsNone(parse_signal({"title": "Will ETH merge?", "outcome": "Yes", "side": "BUY"}))


class QuoteAndGateTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.config = load_config(None)
        self.config.update(binance_enabled=True, binance_live_orders=False,
                           binance_per_trade_cap="25", binance_daily_loss_cap="40")
        self.now = 1_700_000_000
        self.env = {
            "BINANCE_API_KEY": "test-key",
            "BINANCE_API_SECRET": "test-secret",
            "BINANCE_WALLET_ADDRESS": "0x" + "1" * 40,
            "BINANCE_WALLET_ID": "wallet-test",
        }
        self.calls = []

        def transport(order, creds):
            self.calls.append(str(order["notional"]))
            return {"submitted": True}

        self.gate = OrderGate(self.store, self.config, clock=lambda: self.now,
                              transport=transport, environ=self.env)
        self.mirror = BinanceMirror(self.store, self.config, clock=lambda: self.now, gate=self.gate)

    def tearDown(self):
        self.store.close()

    def book(self, asks=None, bids=None):
        return {"timestamp": self.now * 1000, "asks": asks or [{"price": "0.50", "size": "100"}],
                "bids": bids or [{"price": "0.48", "size": "100"}]}

    def test_quote_walks_asks_and_does_not_place(self):
        signal = {"title": "Bitcoin Up or Down 5m", "outcome": "Up", "side": "BUY",
                  "price": "0.50", "usdc_size": "10", "timestamp": self.now}
        quote = self.mirror.quote_signal(signal, [topic(self.now + 100, start=self.now - 200)], self.book())
        self.assertEqual(quote["status"], "QUOTED")
        self.assertEqual(quote["quantity"], Decimal("20"))
        self.assertEqual(quote["gross"], Decimal("10"))
        self.assertEqual(quote["collateral"], "USDT")
        self.assertEqual(quote["live"], "disabled")
        self.assertEqual(self.calls, [])

    def test_fee_and_price_limit(self):
        quoted = simulate_quote(
            self.book(), "BUY", budget="10", fee_bps=100, now=self.now, min_shares="1",
        )
        self.assertEqual(quoted["fee"], Decimal("0.2"))
        self.assertEqual(quoted["quantity"], Decimal("19.8"))
        with self.assertRaises(BinanceError):
            simulate_quote(self.book(asks=[{"price": "0.90", "size": "10"}]), "BUY", budget="10",
                           limit="0.52", now=self.now)

    def test_live_flag_caps_and_signature_do_not_store_secrets(self):
        with self.assertRaises(BinanceError) as disabled:
            self.gate.place({"notional": "10", "quote_id": "q1"})
        self.assertEqual(str(disabled.exception), "live_orders_disabled")
        self.assertEqual(self.calls, [])
        self.config["binance_live_orders"] = True
        with self.assertRaises(BinanceError) as capped:
            self.gate.place({"notional": "30", "quote_id": "q2"})
        self.assertEqual(str(capped.exception), "per_trade_cap")
        self.gate.place({"notional": "20", "quote_id": "q3"})
        with self.assertRaises(BinanceError) as daily:
            self.gate.place({"notional": "25", "quote_id": "q4"})
        self.assertEqual(str(daily.exception), "daily_loss_cap")
        self.assertEqual(self.calls, ["20"])
        path, query, signature = build_place_query(
            {"quote_id": "q3"}, 
            {"wallet": self.env["BINANCE_WALLET_ADDRESS"], "wallet_id": "wallet-test", "secret": "test-secret"},
            1_700_000_000,
        )
        self.assertIn("place-order-bundle", path)
        self.assertEqual(signature, sign_query("test-secret", query))
        stored = self.store.db.execute("SELECT reserved FROM binance_guard").fetchone()[0]
        self.assertEqual(stored, "20")
        self.assertNotIn("test-secret", stored)

    def test_handle_fills_quotes_without_live_submission(self):
        end = self.now + 120
        fill = {
            "title": "Bitcoin Up or Down - November 7, 2:00AM-2:05AM ET",
            "outcome": "Up", "side": "BUY", "price": Decimal("0.50"), "usdc_size": Decimal("10"),
            "size": Decimal("20"), "timestamp": end - 200, "transaction_hash": "0xabc", "log_index": 1,
        }
        # Timestamp above is not inside a 2:00 window; use the short title form.
        fill["title"] = "BTC Up or Down 5m"
        fill["timestamp"] = self.now
        results = self.mirror.handle_fills(
            [fill], topics=[topic(self.now + 200, start=self.now - 100)],
            book_for=lambda fill: self.book(),
        )
        self.assertEqual(results[0]["status"], "QUOTED")
        self.assertEqual(self.calls, [])
        row = self.store.db.execute("SELECT payload FROM binance_quotes").fetchone()[0]
        self.assertNotIn("test-secret", row)
        self.assertNotIn("BINANCE_API", row)


if __name__ == "__main__":
    unittest.main()