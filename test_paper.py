import copy
from datetime import datetime, timezone
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from monitor import DEFAULT_WALLET, Monitor, Store, load_config
from paper import PaperEngine, PaperError, book_levels, fee, fee_rate, number
from test_monitor import FakeAPI, activity

CONDITION = "0x" + "1" * 64


class MarketAPI:
    def __init__(self, clock):
        self.clock = clock
        self.meta = {"conditionId": CONDITION, "clobTokenIds": '["1","2"]', "version": "v1",
                     "active": True, "closed": False, "acceptingOrders": True,
                     "endDate": "2030-01-01T00:00:00Z", "secondsDelay": 0,
                     "feesEnabled": True, "feeSchedule": {"rate": .07, "exponent": 1}}
        self.custom_book = None
        self.resolved = []
        self.calls = []

    def market(self, condition):
        self.calls.append(("market", condition))
        return copy.deepcopy(self.meta)

    def book(self, token):
        self.calls.append(("book", token))
        if self.custom_book is not None:
            return copy.deepcopy(self.custom_book)
        return {"asset_id": token, "market": CONDITION, "timestamp": str(self.clock() * 1000),
                "hash": "hash" + str(self.clock()), "bids": [{"price": ".49", "size": "1000"}],
                "asks": [{"price": ".50", "size": "1000"}], "min_order_size": "5"}

    def resolutions(self, conditions):
        return copy.deepcopy(self.resolved)


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.c = load_config(None)
        self.now = 100
        self.api = MarketAPI(lambda: self.now)
        self.data = FakeAPI()
        self.engine = PaperEngine(self.store, self.c, self.api, clock=lambda: self.now)
        self.engine.initialize(self.data)
        self.monitor = Monitor(self.c, self.store, self.data, clock=lambda: self.now)
        self.sequence = 0

    def tearDown(self):
        self.store.close()

    def add(self, **changes):
        self.now += 1
        self.sequence += 1
        row = activity(**{**dict(timestamp=self.now, condition_id=CONDITION, token_id="1", size=100,
                       usdc_size=50, transaction_hash="tx" + str(self.sequence)), **changes})
        self.data.activities = [[row]]
        self.monitor.sync_activity()
        self.engine.process()
        return row

    def last(self):
        return self.store.db.execute("SELECT * FROM paper_events WHERE account=? ORDER BY source_row DESC LIMIT 1",
                                     (self.engine.name,)).fetchone()

    def book(self, **changes):
        self.api.custom_book = {**self.api.book("1"), **changes}
        return self.api.custom_book

    def test_buy_includes_fees_and_never_spends_more_than_budget(self):
        self.add()
        account = self.engine.account()
        position = self.engine.position("1")
        self.assertEqual(self.last()["status"], "FILLED")
        self.assertGreater(number(account["fees"]), 0)
        self.assertLessEqual(1000 - number(account["cash"]), 10)
        self.assertEqual(number(position["cost"]), 1000 - number(account["cash"]))
        self.assertGreater(number(position["quantity"]), 19)
        self.assertLess(number(position["quantity"]), 20)

    def test_sorted_depth_and_partial_fill(self):
        self.book(asks=[{"price": ".9", "size": "1000"}, {"price": ".51", "size": "3"}, {"price": ".5", "size": "4"}])
        self.add()
        self.assertEqual(self.last()["status"], "PARTIAL")
        self.assertEqual(number(self.engine.position("1")["quantity"]), 7)
        details = json.loads(self.last()["details"])
        self.assertEqual(details["fills"][0]["price"], "0.5")
        self.assertEqual(details["fills"][1]["price"], "0.51")

    def test_same_book_liquidity_not_reused(self):
        self.book(asks=[{"price": ".5", "size": "10"}])
        self.add()
        self.add()
        self.assertEqual(self.last()["reason"], "no_depth_within_price_limit")
        self.assertEqual(number(self.engine.position("1")["quantity"]), 10)

    def test_market_cap_shared_by_both_outcomes(self):
        self.c["paper_market_cap"] = 15
        self.add()
        self.add(token_id="2", outcome_index=1)
        costs = sum((number(r[0]) for r in self.store.db.execute("SELECT cost FROM paper_positions")), Decimal(0))
        self.assertLessEqual(costs, 15)
        self.assertEqual(self.last()["status"], "PARTIAL")

    def test_proportional_sell_and_realized_cost_basis(self):
        self.add()
        before = self.engine.position("1")
        self.add(side="SELL", size=50, usdc_size=25, price=.5)
        after = self.engine.position("1")
        self.assertLessEqual(number(before["quantity"]) - number(after["quantity"]), number(before["quantity"]) / 2)
        self.assertGreater(number(after["quantity"]), 0)
        self.assertLess(number(after["cost"]), number(before["cost"]))
        self.assertLess(number(self.engine.account()["realized"]), 0)
        self.assertEqual(json.loads(self.last()["details"])["target_sell_ratio"], "0.5")

    def test_sell_without_own_holding_is_skipped(self):
        self.add(side="SELL", size=50)
        self.assertEqual(self.last()["reason"], "no_virtual_holding")
        self.assertEqual(number(self.engine.account()["cash"]), 1000)

    def test_oversized_target_sell_is_not_guessed(self):
        self.add()
        self.add(side="SELL", size=200)
        self.assertEqual(self.last()["reason"], "target_inventory_unreliable")

    def test_stale_book_price_gap_and_minimum_reject_without_spending(self):
        self.book(timestamp="1000")
        self.add()
        self.assertEqual(self.last()["reason"], "stale_or_future_book")
        self.api.custom_book = None
        self.book(asks=[{"price": ".6", "size": "1000"}])
        self.add()
        self.assertEqual(self.last()["reason"], "no_depth_within_price_limit")
        self.api.custom_book = None
        self.book(asks=[{"price": ".5", "size": "1"}])
        self.add()
        self.assertEqual(self.last()["reason"], "below_min_order_size")
        self.assertEqual(number(self.engine.account()["cash"]), 1000)

    def test_closed_and_near_end_market_skipped(self):
        self.api.meta["closed"] = True
        self.add()
        self.assertEqual(self.last()["reason"], "market_not_open")
        self.api.meta["closed"] = False
        self.api.meta["endDate"] = datetime.fromtimestamp(self.now+20, timezone.utc).isoformat()
        self.add()
        self.assertEqual(self.last()["reason"], "market_near_end")

    def test_unknown_fees_and_wrong_mapping_skipped(self):
        del self.api.meta["feeSchedule"]
        self.add()
        self.assertEqual(self.last()["reason"], "fee_schedule_unknown")
        self.api.meta["feeSchedule"] = {"rate": .07, "exponent": 1}
        self.add(outcome_index=1)
        self.assertEqual(self.last()["reason"], "outcome_mapping_mismatch")

    def test_quote_fetch_can_expire_signal(self):
        original = self.api.book
        def delayed(token):
            self.now += 70
            return original(token)
        self.api.book = delayed
        self.add()
        self.assertEqual(self.last()["reason"], "signal_expired_during_quote")

    def test_expired_signal_does_not_fetch_book(self):
        self.now = 200
        self.data.activities = [[activity(timestamp=101, condition_id=CONDITION, token_id="1")]]
        self.monitor.sync_activity()
        self.engine.process()
        self.assertEqual(self.last()["reason"], "signal_expired_or_future")
        self.assertEqual(self.api.calls, [])

    def test_restarts_deduplicate_and_preserve_cash(self):
        self.add()
        cash = self.engine.account()["cash"]
        restarted = PaperEngine(self.store, self.c, self.api, clock=lambda: self.now)
        restarted.initialize(self.data)
        restarted.process()
        self.assertEqual(restarted.account()["cash"], cash)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM paper_fills").fetchone()[0], 1)

    def test_old_history_is_ignored_and_not_notified(self):
        with self.store.db:
            self.store.db.execute("UPDATE paper_accounts SET started=200")
        self.add()
        self.assertEqual(self.last()["status"], "IGNORED")
        self.assertEqual(number(self.engine.account()["cash"]), 1000)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox WHERE event_key LIKE 'paper:%' ").fetchone()[0], 1)

    def test_config_change_requires_another_account(self):
        changed = {**self.c, "paper_buy_amount": 20}
        with self.assertRaises(PaperError):
            PaperEngine(self.store, changed, self.api)
        changed["paper_account"] = "another"
        second = PaperEngine(self.store, changed, self.api, clock=lambda: self.now)
        second.initialize(self.data)
        self.assertEqual(second.account()["cash"], "1000")

    def test_buy_transaction_rolls_back_if_audit_write_fails(self):
        self.now += 1
        self.data.activities = [[activity(timestamp=self.now, condition_id=CONDITION, token_id="1")]]
        self.monitor.sync_activity()
        with patch.object(self.engine, "record", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.engine.process()
        self.assertEqual(number(self.engine.account()["cash"]), 1000)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM paper_fills").fetchone()[0], 0)
        self.assertIsNone(self.engine.position("1"))
        self.engine.process()
        self.assertIsNotNone(self.engine.position("1"))

    def test_final_settlement_once_with_winner_and_loser(self):
        self.add()
        self.add(token_id="2", outcome_index=1)
        first_quantity = number(self.engine.position("1")["quantity"])
        cash = number(self.engine.account()["cash"])
        self.api.resolved = [{"condition_id": CONDITION, "status": "resolved", "payouts": [1000000, 0],
                              "resolved_at": "2026-11-07T00:00:00Z"}]
        self.engine.settle()
        self.engine.settle()
        self.assertEqual(self.engine.open_positions(), [])
        self.assertEqual(number(self.engine.account()["cash"]), cash + first_quantity)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM paper_fills WHERE side='SETTLE'").fetchone()[0], 2)
        self.engine.mark()
        equity = number(self.store.db.execute("SELECT equity FROM paper_marks").fetchone()[0])
        self.assertEqual(equity - 1000, number(self.engine.account()["realized"]))

    def test_proposed_or_invalid_resolution_does_not_settle(self):
        self.add()
        for resolution in ({"condition_id": CONDITION, "status": "proposed", "payouts": [1000000,0]},
                           {"condition_id": CONDITION, "status": "resolved", "payouts": [1,0], "resolved_at": "x"}):
            self.api.resolved = [resolution]
            self.engine.settle()
            self.assertEqual(len(self.engine.open_positions()), 1)

    def test_missing_depth_means_unknown_equity_not_zero_price(self):
        self.add()
        self.book(bids=[])
        self.engine.mark()
        mark = self.store.db.execute("SELECT * FROM paper_marks").fetchone()
        self.assertIsNone(mark["equity"])
        self.assertEqual(number(mark["lower_bound"]), number(self.engine.account()["cash"]))
        self.assertIn("未知", self.engine.summary())
        self.assertEqual(number(self.engine.account()["max_dd"]), 0)

    def test_mark_uses_bid_depth_and_estimated_exit_fee(self):
        self.add()
        self.engine.mark()
        value = number(self.store.db.execute("SELECT equity FROM paper_marks").fetchone()[0])
        own = self.engine.position("1")
        expected = number(self.engine.account()["cash"]) + number(own["quantity"]) * Decimal('.49') - fee(number(own["quantity"]), Decimal('.49'), Decimal('.07'))
        self.assertEqual(value, expected)
        self.assertGreater(number(self.engine.account()["max_dd"]), 0)

    def test_new_fill_invalidates_old_valuation_and_cycle_refreshes_it(self):
        self.engine.mark()
        self.add()
        self.assertIn("最新成交尚未估值", self.engine.summary())
        self.engine.cycle()
        self.assertNotIn("最新成交尚未估值", self.engine.summary())
        latest = self.store.db.execute("SELECT equity FROM paper_marks ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertLess(number(latest), 1000)

    def test_book_from_another_token_is_never_executed(self):
        self.book(asset_id="999")
        self.add()
        self.assertEqual(self.last()["reason"], "book_identity_mismatch")
        self.assertEqual(number(self.engine.account()["cash"]), 1000)

    def test_mirror_size_spends_the_target_usdc_amount(self):
        self.c["paper_mirror_size"] = True
        self.book(asks=[{"price": ".5", "size": "1000"}])
        self.add(size=50, usdc_size=25, price=.5)
        spent = 1000 - number(self.engine.account()["cash"])
        self.assertGreater(spent, 20)
        self.assertLessEqual(spent, 25)

    def test_gamma_settlement_when_resolution_api_is_down(self):
        self.add()
        cash = number(self.engine.account()["cash"])
        quantity = number(self.engine.position("1")["quantity"])
        self.api.meta.update({
            "closed": True,
            "umaResolutionStatus": "resolved",
            "outcomePrices": '["1", "0"]',
            "closedTime": "2026-11-07T00:00:00Z",
        })

        def down(conditions):
            raise PaperError("public_api_unavailable")

        self.api.resolutions = down
        self.engine.settle()
        self.assertEqual(self.engine.open_positions(), [])
        self.assertEqual(number(self.engine.account()["cash"]), cash + quantity)
        reason = self.store.db.execute(
            "SELECT reason FROM paper_events WHERE reason='gamma_final_payout'"
        ).fetchone()
        self.assertIsNotNone(reason)

    def test_unresolved_gamma_does_not_invent_payout_when_resolution_api_is_down(self):
        self.add()

        def down(conditions):
            raise PaperError("public_api_unavailable")

        self.api.resolutions = down
        self.engine.settle()
        self.assertEqual(len(self.engine.open_positions()), 1)

    def test_split_merge_update_target_both_sides(self):
        self.add()
        self.add(token_id="2", outcome_index=1)
        self.add(type="MERGE", side="", size=20)
        self.assertEqual(number(self.engine.target("1")["quantity"]), 80)
        self.assertEqual(number(self.engine.target("2")["quantity"]), 80)
        self.add(type="SPLIT", side="", size=10)
        self.assertEqual(number(self.engine.target("1")["quantity"]), 90)


if __name__ == "__main__":
    unittest.main()
