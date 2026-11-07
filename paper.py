"""Forward-only paper trading. Network methods here are public GETs only."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from chain import trade_dedupe_key

ZERO = Decimal(0)
ONE = Decimal(1)
SHARE_UNIT = Decimal("0.000001")
FEE_UNIT = Decimal("0.00001")


class PaperError(Exception):
    pass


def number(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError()
        return result
    except (InvalidOperation, ValueError, TypeError):
        raise PaperError("invalid_number") from None


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def text(value):
    return "".join(c if c.isprintable() else " " for c in str(value))[:180]


def validate_config(config):
    defaults = {"paper_account": "default", "paper_initial_cash": 1000,
                "paper_buy_amount": 10, "paper_market_cap": 50,
                "paper_total_cap": 1000, "paper_max_price_gap": .02,
                "paper_signal_ttl": 60, "paper_quote_max_age": 15,
                "paper_min_seconds_to_end": 30, "paper_mark_seconds": 60, "paper_mirror_size": False}
    config.update({key: value for key, value in defaults.items() if key not in config})
    if type(config["paper_mirror_size"]) is not bool:
        raise ValueError("paper_mirror_size must be boolean")
    if not isinstance(config["paper_account"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", config["paper_account"]):
        raise ValueError("paper_account must contain 1-64 letters, numbers, underscores or hyphens")
    for key in ("paper_initial_cash", "paper_buy_amount", "paper_market_cap", "paper_total_cap"):
        if number(config[key]) <= 0:
            raise ValueError(key + " must be positive")
    if not ZERO <= number(config["paper_max_price_gap"]) <= ONE:
        raise ValueError("paper_max_price_gap must be between 0 and 1")
    for key in ("paper_signal_ttl", "paper_quote_max_age", "paper_min_seconds_to_end", "paper_mark_seconds"):
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(key + " must be a positive integer")


class PaperAPI:
    def __init__(self, timeout=10, opener=urlopen):
        self.timeout, self.opener = min(timeout, 10), opener

    def get(self, base, path, params):
        request = Request(base + path + "?" + urlencode(params), headers={
            "User-Agent": "Mozilla/5.0 (compatible; PolymarketWalletMonitor/0.3)",
            "Accept": "application/json",
        }, method="GET")
        try:
            with self.opener(request, timeout=self.timeout) as response:
                if response.geturl().split("/", 3)[2] != base.split("/")[2]:
                    raise PaperError("unexpected_redirect")
                return json.load(response)
        except HTTPError as exc:
            raise PaperError(f"public_api_http_{exc.code}") from None
        except (URLError, OSError, ValueError):
            raise PaperError("public_api_unavailable") from None

    def market(self, condition):
        if not re.fullmatch(r"0x[0-9a-fA-F]{64}", condition):
            raise PaperError("invalid_condition")
        rows = self.get("https://gamma-api.polymarket.com", "/markets", {"condition_ids": condition})
        if not isinstance(rows, list):
            raise PaperError("market_schema")
        rows = [r for r in rows if isinstance(r, dict) and r.get("conditionId", "").lower() == condition.lower()]
        if len(rows) != 1:
            raise PaperError("market_not_unique")
        return rows[0]

    def book(self, token):
        if not str(token).isdigit():
            raise PaperError("invalid_token")
        result = self.get("https://clob.polymarket.com", "/book", {"token_id": token})
        if not isinstance(result, dict):
            raise PaperError("book_schema")
        return result

    def resolutions(self, conditions):
        result = self.get("https://data-api.polymarket.com", "/v2/resolutions", {"condition": ",".join(conditions)})
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise PaperError("resolution_schema")
        return result["data"]


def tokens(market):
    value = market.get("positionIds") if market.get("version") == "v2" else market.get("clobTokenIds")
    try:
        values = json.loads(value) if isinstance(value, str) else value
        if not isinstance(values, list) or len(values) != 2 or len(set(values)) != 2:
            raise ValueError()
        if not all(isinstance(x, str) and x.isdigit() for x in values):
            raise ValueError()
        return values
    except (ValueError, TypeError):
        raise PaperError("unsupported_outcome_mapping") from None


def fee_rate(market):
    if market.get("feesEnabled") is False:
        return ZERO
    schedule = market.get("feeSchedule")
    if market.get("feesEnabled") is not True or not isinstance(schedule, dict):
        raise PaperError("fee_schedule_unknown")
    if number(schedule.get("exponent")) != ONE:
        raise PaperError("unsupported_fee_exponent")
    rate = number(schedule.get("rate"))
    if not ZERO <= rate <= ONE:
        raise PaperError("invalid_fee_rate")
    return rate


def fee(quantity, price, rate):
    return (quantity * rate * price * (ONE - price)).quantize(FEE_UNIT, rounding=ROUND_HALF_UP)


def resolution_from_gamma(market, condition):
    """Binary payout from Gamma market metadata, without the data-api activity feed.

    Only an explicit resolved status, a closed market, and outcome prices that are
    exactly 0 and 1 are accepted. Anything softer returns None.
    """
    if not isinstance(market, dict) or market.get("umaResolutionStatus") != "resolved" or market.get("closed") is not True:
        return None
    if str(market.get("conditionId", "")).lower() != str(condition).lower():
        return None
    raw = market.get("outcomePrices")
    try:
        prices = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(prices, list) or len(prices) != 2:
            return None
        nums = [number(price) for price in prices]
    except (PaperError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if any(price not in (ZERO, ONE) for price in nums) or sum(nums, ZERO) != ONE:
        return None
    resolved_at = market.get("closedTime") or market.get("umaEndDate")
    if not isinstance(resolved_at, str) or not resolved_at:
        return None
    return {
        "condition_id": condition,
        "status": "resolved",
        "payouts": [int(price * 1000000) for price in nums],
        "resolved_at": resolved_at,
        "source": "gamma",
    }


def normalize_resolution(resolution, allowed):
    if not isinstance(resolution, dict) or resolution.get("status") != "resolved":
        return None
    condition, payouts = resolution.get("condition_id"), resolution.get("payouts")
    allowed_map = {item.lower(): item for item in allowed}
    if not isinstance(condition, str) or condition.lower() not in allowed_map:
        return None
    if (not isinstance(payouts, list) or len(payouts) != 2
            or not all(type(payout) is int and 0 <= payout <= 1000000 for payout in payouts)
            or sum(payouts) != 1000000 or not resolution.get("resolved_at")):
        return None
    return {**resolution, "condition_id": allowed_map[condition.lower()]}


def book_levels(book, side, token, condition, now, max_age):
    if str(book.get("asset_id")) != token or str(book.get("market", "")).lower() != condition.lower():
        raise PaperError("book_identity_mismatch")
    stamp = number(book.get("timestamp")) / 1000
    if stamp > number(now) + 2 or number(now) - stamp > max_age:
        raise PaperError("stale_or_future_book")
    if not isinstance(book.get("hash"), str) or not book["hash"]:
        raise PaperError("missing_book_hash")
    rows = book.get("asks" if side == "BUY" else "bids")
    if not isinstance(rows, list):
        raise PaperError("invalid_book_levels")
    combined = {}
    for row in rows:
        if not isinstance(row, dict):
            raise PaperError("invalid_book_level")
        price, size = number(row.get("price")), number(row.get("size"))
        if not ZERO < price < ONE or size < 0:
            raise PaperError("invalid_book_level")
        combined[price] = combined.get(price, ZERO) + size
    return sorted(combined.items(), reverse=side == "SELL")


class PaperEngine:
    def __init__(self, store, config, market_api=None, clock=time.time):
        self.store, self.db, self.c, self.clock = store, store.db, config, clock
        self.api = market_api or PaperAPI(config["timeout_seconds"])
        self.name = config["paper_account"]
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS paper_accounts(
          name TEXT PRIMARY KEY, wallet TEXT NOT NULL, started INTEGER NOT NULL,
          initial TEXT NOT NULL, cash TEXT NOT NULL, realized TEXT NOT NULL,
          fees TEXT NOT NULL, config TEXT NOT NULL, last_row INTEGER NOT NULL,
          last_mark INTEGER NOT NULL DEFAULT 0, peak TEXT NOT NULL, max_dd TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS paper_target(
          account TEXT NOT NULL, token TEXT NOT NULL, condition_id TEXT NOT NULL,
          quantity TEXT NOT NULL, trusted INTEGER NOT NULL, PRIMARY KEY(account,token));
        CREATE TABLE IF NOT EXISTS paper_positions(
          account TEXT NOT NULL, token TEXT NOT NULL, condition_id TEXT NOT NULL,
          outcome_index INTEGER NOT NULL, quantity TEXT NOT NULL, cost TEXT NOT NULL,
          title TEXT NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY(account,token));
        CREATE TABLE IF NOT EXISTS paper_events(
          account TEXT NOT NULL, event_id TEXT NOT NULL, source_row INTEGER,
          status TEXT NOT NULL, reason TEXT NOT NULL, created INTEGER NOT NULL,
          details TEXT NOT NULL, PRIMARY KEY(account,event_id));
        CREATE TABLE IF NOT EXISTS paper_fills(
          account TEXT NOT NULL,event_id TEXT NOT NULL,token TEXT NOT NULL,
          side TEXT NOT NULL,quantity TEXT NOT NULL,gross TEXT NOT NULL,
          fee TEXT NOT NULL,price TEXT NOT NULL,realized TEXT NOT NULL,
          PRIMARY KEY(account,event_id));
        CREATE TABLE IF NOT EXISTS paper_liquidity(
          account TEXT NOT NULL,token TEXT NOT NULL,book_hash TEXT NOT NULL,
          side TEXT NOT NULL,price TEXT NOT NULL,used TEXT NOT NULL,
          PRIMARY KEY(account,token,book_hash,side,price));
        CREATE TABLE IF NOT EXISTS paper_marks(
          id INTEGER PRIMARY KEY,account TEXT NOT NULL,observed INTEGER NOT NULL,
          equity TEXT,lower_bound TEXT NOT NULL,details TEXT NOT NULL);
        """)
        existing = self.account()
        if existing and (existing["wallet"] != config["wallet"] or existing["config"] != self.frozen_config()):
            raise PaperError("paper_account_config_changed: use a new paper_account name for another scenario")

    def frozen_config(self):
        return dump({k: self.c[k] for k in sorted(self.c) if k.startswith("paper_")})

    def account(self):
        return self.db.execute("SELECT * FROM paper_accounts WHERE name=?", (self.name,)).fetchone()

    def initialize(self, data_api):
        if self.account():
            return
        baseline = {}
        # Chain-only mode does not poll the data API. Target inventory then starts
        # empty and is updated from later fills; settlement uses Gamma metadata.
        if self.c.get("api_enabled", False) and data_api is not None:
            for page in data_api.pages("/v2/positions", {"user": self.c["wallet"], "status": "OPEN",
                                   "filter_type": "TOKENS", "filter_amount": 0, "include_archived": "true"}):
                for row in page:
                    token = row.get("token_id")
                    if str(row.get("proxy_wallet", "")).lower() != self.c["wallet"] or not token or token in baseline:
                        raise PaperError("target_baseline_invalid")
                    quantity = number(row.get("current_size"))
                    if quantity < 0:
                        raise PaperError("target_baseline_invalid")
                    baseline[token] = (row["condition_id"], str(quantity))
        now = int(self.clock())
        last = self.db.execute("SELECT COALESCE(max(rowid),0) FROM activities").fetchone()[0]
        initial = str(number(self.c["paper_initial_cash"]))
        with self.db:
            self.db.execute("INSERT INTO paper_accounts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (self.name, self.c["wallet"], now, initial, initial, "0", "0",
                             self.frozen_config(), last, 0, initial, "0"))
            self.db.executemany("INSERT INTO paper_target VALUES(?,?,?,?,1)",
                                [(self.name, token, condition, quantity) for token, (condition, quantity) in baseline.items()])
            self.store.enqueue(f"paper:{self.name}:start", f"[模拟启动] {self.name} 虚拟本金 {initial} USDC。\n"
                               "仅跟踪此刻之后的新信号，不下真实订单。", now)

    def target(self, token):
        return self.db.execute("SELECT * FROM paper_target WHERE account=? AND token=?", (self.name, token)).fetchone()

    def position(self, token):
        return self.db.execute("SELECT * FROM paper_positions WHERE account=? AND token=?", (self.name, token)).fetchone()

    def record(self, event_id, source_row, status, reason, details):
        now = int(self.clock())
        self.db.execute("INSERT INTO paper_events VALUES(?,?,?,?,?,?,?)",
                        (self.name, event_id, source_row, status, reason, now, dump(details)))
        self.store.enqueue(f"paper:{self.name}:{event_id}",
                           f"[模拟 {status}] {self.name} {text(details.get('title', ''))}\n"
                           f"原因：{reason}\n数量：{details.get('filled_quantity', '0')} | "
                           f"均价：{details.get('average_price', '无')} | 手续费：{details.get('fee', '0')} USDC\n"
                           "虚拟记录，不是真实交易。", now)

    def adjust_target(self, row):
        token, condition = row.get("token_id", ""), row.get("condition_id", "")
        kind = row.get("type")
        if kind == "TRADE":
            previous = self.target(token)
            before = number(previous["quantity"]) if previous else ZERO
            amount = number(row["size"])
            if amount <= 0:
                if previous:
                    self.db.execute("UPDATE paper_target SET trusted=0 WHERE account=? AND token=?", (self.name, token))
                return
            after = before + amount if row["side"] == "BUY" else before - amount
            trusted = int((previous is None or previous["trusted"]) and after >= 0)
            self.db.execute("INSERT OR REPLACE INTO paper_target VALUES(?,?,?,?,?)",
                            (self.name, token, condition, str(max(ZERO, after)), trusted))
            return
        if kind in ("MERGE", "SPLIT"):
            # Binary split/merge changes both outcomes by the activity share size.
            try:
                meta = self.api.market(condition)
                mapped = tokens(meta)
            except PaperError:
                mapped = []
            if mapped:
                for target in mapped:
                    previous = self.target(target)
                    before = number(previous["quantity"]) if previous else ZERO
                    after = before + number(row["size"]) * (1 if kind == "SPLIT" else -1)
                    trusted = int((previous is None or previous["trusted"]) and after >= 0)
                    self.db.execute("INSERT OR REPLACE INTO paper_target VALUES(?,?,?,?,?)",
                                    (self.name, target, condition, str(max(ZERO, after)), trusted))
                return
        if kind not in ("REWARD", "YIELD", "MAKER_REBATE", "TAKER_REBATE", "REFERRAL_REWARD", "DEPOSIT", "WITHDRAWAL"):
            if condition:
                self.db.execute("UPDATE paper_target SET trusted=0 WHERE account=? AND condition_id=?", (self.name, condition))
            else:
                self.db.execute("UPDATE paper_target SET trusted=0 WHERE account=?", (self.name,))

    def process(self, max_events=100):
        account = self.account()
        if not account:
            raise PaperError("paper_account_not_initialized")
        rows = self.db.execute("SELECT rowid AS source_row,* FROM activities WHERE rowid>? AND wallet=? "
                               "ORDER BY rowid LIMIT ?", (account["last_row"], self.c["wallet"], max_events)).fetchall()
        for stored in rows:
            row, event_id = json.loads(stored["raw"]), stored["id"]
            details = {"title": row.get("title", ""), "source": row, "discovered": stored["discovered"],
                       "processing_started": self.clock()}
            status, reason = "OBSERVED", "non_trade_activity"
            plan = None
            if stored["timestamp"] < account["started"]:
                status, reason = "IGNORED", "before_paper_start"
            elif row["type"] == "TRADE":
                dedupe = trade_dedupe_key(row.get("transaction_hash", ""), row.get("token_id", ""),
                                          row.get("side", ""), row.get("size"))
                details["dedupe_key"] = dedupe
                already = self.db.execute(
                    "SELECT papered FROM trade_keys WHERE dedupe_key=?", (dedupe,)
                ).fetchone()
                if already and already["papered"]:
                    status, reason = "IGNORED", "duplicate_source"
                else:
                    try:
                        plan = self.plan(row, details)
                        status, reason = plan["status"], plan["reason"]
                    except PaperError as exc:
                        status, reason = "SKIPPED", str(exc)
            # One atomic ledger update per signal: funds, positions, audit and cursor.
            with self.db:
                if self.db.execute("SELECT 1 FROM paper_events WHERE account=? AND event_id=?", (self.name, event_id)).fetchone():
                    self.db.execute("UPDATE paper_accounts SET last_row=? WHERE name=?", (stored["source_row"], self.name))
                    continue
                if stored["timestamp"] >= account["started"]:
                    self.adjust_target(row)
                if plan:
                    self.apply_fill(event_id, row, plan, details)
                if row["type"] == "TRADE" and reason != "before_paper_start":
                    dedupe = details.get("dedupe_key") or trade_dedupe_key(
                        row.get("transaction_hash", ""), row.get("token_id", ""),
                        row.get("side", ""), row.get("size"))
                    self.db.execute(
                        "INSERT INTO trade_keys(dedupe_key, source, activity_id, papered, created) "
                        "VALUES(?,?,?,1,?) ON CONFLICT(dedupe_key) DO UPDATE SET papered=1",
                        (dedupe, row.get("source") or "api", event_id, int(self.clock())),
                    )
                if row["type"] == "TRADE" and status != "IGNORED":
                    self.record(event_id, stored["source_row"], status, reason, details)
                else:
                    self.db.execute("INSERT INTO paper_events VALUES(?,?,?,?,?,?,?)", (self.name, event_id,
                                    stored["source_row"], status, reason, int(self.clock()), dump(details)))
                self.db.execute("UPDATE paper_accounts SET last_row=? WHERE name=?", (stored["source_row"], self.name))

    def plan(self, row, details):
        now = self.clock()
        if number(row.get("size")) <= 0 or number(row.get("usdc_size")) <= 0:
            raise PaperError("invalid_signal_size")
        if now - row["timestamp"] > self.c["paper_signal_ttl"] or row["timestamp"] > now + 2:
            raise PaperError("signal_expired_or_future")
        if row.get("is_combo"):
            raise PaperError("combo_not_supported")
        token, condition, side = row["token_id"], row["condition_id"], row["side"]
        own = self.position(token)
        target_before = self.target(token)
        requested_shares = None
        if side == "SELL":
            if not own or number(own["quantity"]) <= 0:
                raise PaperError("no_virtual_holding")
            target_size = number(target_before["quantity"]) if target_before else ZERO
            if not target_before or not target_before["trusted"] or target_size < number(row["size"]) or target_size <= 0:
                raise PaperError("target_inventory_unreliable")
            ratio = min(ONE, number(row["size"]) / target_size)
            requested_shares = (number(own["quantity"]) * ratio).quantize(SHARE_UNIT, rounding=ROUND_DOWN)
            details["target_sell_ratio"] = ratio
        meta = self.api.market(condition)
        details["market_metadata"] = meta
        mapped = tokens(meta)
        if (row.get("outcome_index") not in (0, 1) or mapped[row["outcome_index"]] != token):
            raise PaperError("outcome_mapping_mismatch")
        if meta.get("closed") is not False or meta.get("active") is not True or meta.get("acceptingOrders") is not True:
            raise PaperError("market_not_open")
        try:
            end = datetime.fromisoformat(meta["endDate"].replace("Z", "+00:00"))
            if end.tzinfo is None:
                raise ValueError()
            end = end.timestamp()
        except (KeyError, AttributeError, ValueError):
            raise PaperError("market_end_unknown") from None
        if end - self.clock() < self.c["paper_min_seconds_to_end"]:
            raise PaperError("market_near_end")
        # Markets with execution delays need a delayed matching model, not an
        # instantaneous snapshot. Skip rather than pretend the delay is zero.
        if number(meta.get("secondsDelay", 0)) != 0:
            raise PaperError("execution_delay_not_supported")
        rate = fee_rate(meta)
        details["fee_model"] = "taker: shares * rate * p * (1-p), rounded 5 decimals per level"
        details["fee_rate"] = rate
        book = self.api.book(token)
        observed = self.clock()
        details.update(book=book, quote_observed=observed)
        if observed - row["timestamp"] > self.c["paper_signal_ttl"]:
            raise PaperError("signal_expired_during_quote")
        if end - observed < self.c["paper_min_seconds_to_end"]:
            raise PaperError("market_near_end")
        levels = book_levels(book, side, token, condition, observed, self.c["paper_quote_max_age"])
        price_limit = number(row["price"]) + number(self.c["paper_max_price_gap"]) * (1 if side == "BUY" else -1)
        reference = number(row["price"])
        if not ZERO < reference < ONE:
            raise PaperError("invalid_reference_price")
        account = self.account()
        budget = ZERO
        if side == "BUY":
            market_cost = sum((number(r[0]) for r in self.db.execute("SELECT cost FROM paper_positions WHERE account=? AND condition_id=?",
                                                                 (self.name, condition))), ZERO)
            total_cost = sum((number(r[0]) for r in self.db.execute("SELECT cost FROM paper_positions WHERE account=?", (self.name,))), ZERO)
            want = number(row["usdc_size"]) if self.c.get("paper_mirror_size") else number(self.c["paper_buy_amount"])
            budget = min(want, number(account["cash"]),
                         number(self.c["paper_market_cap"]) - market_cost, number(self.c["paper_total_cap"]) - total_cost)
            if budget <= 0:
                raise PaperError("cash_or_exposure_limit")
            details["requested_budget"] = want
            details["available_budget"] = budget
        else:
            details["requested_quantity"] = requested_shares
        fills, gross, total_fee, quantity = [], ZERO, ZERO, ZERO
        remaining = budget if side == "BUY" else requested_shares
        for price, size in levels:
            if (side == "BUY" and price > price_limit) or (side == "SELL" and price < price_limit):
                continue
            used_row = self.db.execute("SELECT used FROM paper_liquidity WHERE account=? AND token=? AND book_hash=? AND side=? AND price=?",
                                       (self.name, token, book["hash"], side, str(price))).fetchone()
            size = max(ZERO, size - (number(used_row[0]) if used_row else ZERO))
            unit_fee = rate * price * (ONE - price)
            take = min(size, remaining / (price + unit_fee)) if side == "BUY" else min(size, remaining)
            take = take.quantize(SHARE_UNIT, rounding=ROUND_DOWN)
            if take <= 0:
                continue
            charge = fee(take, price, rate)
            # Rounded fees must also fit the all-inclusive budget.
            if side == "BUY" and take * price + charge > remaining:
                take = max(ZERO, take - ((take * price + charge - remaining) / price + SHARE_UNIT)).quantize(SHARE_UNIT, rounding=ROUND_DOWN)
                charge = fee(take, price, rate)
            if take <= 0:
                continue
            cost = take * price
            fills.append({"price": price, "quantity": take, "fee": charge})
            gross += cost
            total_fee += charge
            quantity += take
            remaining -= cost + charge if side == "BUY" else take
            if remaining <= SHARE_UNIT:
                break
        if quantity <= 0:
            raise PaperError("no_depth_within_price_limit")
        minimum = number(book.get("min_order_size"))
        if minimum <= 0 or quantity < minimum:
            raise PaperError("below_min_order_size")
        partial = remaining > Decimal("0.0001") or (side == "BUY" and budget < want)
        details.update(filled_quantity=quantity, average_price=gross / quantity, gross=gross,
                       fee=total_fee, price_gap=gross / quantity - reference, execution_at=self.clock(),
                       fills=fills, orderbook_hash=book["hash"])
        return {"status": "PARTIAL" if partial else "FILLED", "reason": "partial_depth_or_limits" if partial else "executed",
                "quantity": quantity, "gross": gross, "fee": total_fee, "fills": fills, "book": book}

    def apply_fill(self, event_id, row, plan, details):
        account, own = self.account(), self.position(row["token_id"])
        quantity, gross, charge = plan["quantity"], plan["gross"], plan["fee"]
        old_quantity = number(own["quantity"]) if own else ZERO
        old_cost = number(own["cost"]) if own else ZERO
        realized = ZERO
        if row["side"] == "BUY":
            cash = number(account["cash"]) - gross - charge
            new_quantity, new_cost = old_quantity + quantity, old_cost + gross + charge
        else:
            removed_cost = old_cost * quantity / old_quantity
            cash = number(account["cash"]) + gross - charge
            new_quantity, new_cost = old_quantity - quantity, old_cost - removed_cost
            realized = gross - charge - removed_cost
        if cash < 0 or new_quantity < 0 or new_cost < 0:
            raise PaperError("ledger_invariant_failed")
        self.db.execute("UPDATE paper_accounts SET cash=?,realized=?,fees=? WHERE name=?",
                        (str(cash), str(number(account["realized"]) + realized), str(number(account["fees"]) + charge), self.name))
        self.db.execute("INSERT OR REPLACE INTO paper_positions VALUES(?,?,?,?,?,?,?,?)",
                        (self.name, row["token_id"], row["condition_id"], row["outcome_index"], str(new_quantity), str(new_cost),
                         row.get("title", ""), row.get("outcome", "")))
        self.db.execute("INSERT INTO paper_fills VALUES(?,?,?,?,?,?,?,?,?)",
                        (self.name, event_id, row["token_id"], row["side"], str(quantity), str(gross), str(charge),
                         str(gross / quantity), str(realized)))
        for fill in plan["fills"]:
            key = (self.name, row["token_id"], plan["book"]["hash"], row["side"], str(fill["price"]))
            previous = self.db.execute("SELECT used FROM paper_liquidity WHERE account=? AND token=? AND book_hash=? AND side=? AND price=?", key).fetchone()
            self.db.execute("INSERT OR REPLACE INTO paper_liquidity VALUES(?,?,?,?,?,?)", key +
                            (str((number(previous[0]) if previous else ZERO) + fill["quantity"]),))

    def open_positions(self):
        return [r for r in self.db.execute("SELECT * FROM paper_positions WHERE account=?", (self.name,)) if number(r["quantity"]) > 0]

    def _gamma_resolutions(self, conditions):
        found, failed = {}, False
        for condition in conditions:
            try:
                info = resolution_from_gamma(self.api.market(condition), condition)
            except PaperError:
                failed = True
                continue
            if info:
                found[condition] = info
        return found, failed

    def settle(self):
        positions = self.open_positions()
        conditions = sorted({p["condition_id"] for p in positions})
        found, gamma_failed = {}, False
        # With the activity API off, Gamma is the source that does not depend on data-api.
        if not self.c.get("api_enabled", False):
            found, gamma_failed = self._gamma_resolutions(conditions)
        missing = [condition for condition in conditions if condition not in found]
        if missing:
            try:
                for offset in range(0, len(missing), 20):
                    chunk = missing[offset:offset + 20]
                    for resolution in self.api.resolutions(chunk):
                        parsed = normalize_resolution(resolution, chunk)
                        if parsed:
                            found[parsed["condition_id"]] = parsed
            except PaperError as exc:
                if self.c.get("api_enabled", False):
                    fallback, fallback_failed = self._gamma_resolutions(missing)
                    found.update(fallback)
                    if not found or fallback_failed and not fallback:
                        raise
                elif gamma_failed and not found:
                    raise PaperError(str(exc)) from None
        for condition, resolution in found.items():
            payouts = resolution["payouts"]
            for position in positions:
                if position["condition_id"] != condition:
                    continue
                event_id = "settlement:" + position["token"]
                with self.db:
                    if self.db.execute("SELECT 1 FROM paper_events WHERE account=? AND event_id=?", (self.name, event_id)).fetchone():
                        continue
                    current = self.position(position["token"])
                    quantity = number(current["quantity"])
                    payout = number(payouts[current["outcome_index"]]) / 1000000
                    gross = quantity * payout
                    realized = gross - number(current["cost"])
                    account = self.account()
                    self.db.execute("UPDATE paper_accounts SET cash=?,realized=? WHERE name=?",
                                    (str(number(account["cash"]) + gross), str(number(account["realized"]) + realized), self.name))
                    self.db.execute("UPDATE paper_positions SET quantity='0',cost='0' WHERE account=? AND token=?", (self.name, current["token"]))
                    self.db.execute("INSERT INTO paper_fills VALUES(?,?,?,?,?,?,?,?,?)",
                                    (self.name, event_id, current["token"], "SETTLE", str(quantity), str(gross), "0", str(payout), str(realized)))
                    reason = "gamma_final_payout" if resolution.get("source") == "gamma" else "official_final_payout"
                    self.record(event_id, None, "SETTLED", reason, {"title": current["title"],
                                "filled_quantity": quantity, "average_price": payout, "resolution": resolution})

    def mark(self):
        now, account = int(self.clock()), self.account()
        total, unknown, details = number(account["cash"]), 0, []
        for position in self.open_positions():
            entry = {"token": position["token"], "quantity": position["quantity"], "cost": position["cost"]}
            try:
                market = self.api.market(position["condition_id"])
                rate = fee_rate(market)
                book = self.api.book(position["token"])
                observed = self.clock()
                levels = book_levels(book, "SELL", position["token"], position["condition_id"], observed, self.c["paper_quote_max_age"])
                remaining, value = number(position["quantity"]), ZERO
                for price, size in levels:
                    used = self.db.execute("SELECT used FROM paper_liquidity WHERE account=? AND token=? AND book_hash=? AND side='SELL' AND price=?",
                                           (self.name, position["token"], book["hash"], str(price))).fetchone()
                    size = max(ZERO, size - (number(used[0]) if used else ZERO))
                    take = min(size, remaining)
                    value += take * price - fee(take, price, rate)
                    remaining -= take
                    if remaining <= 0:
                        break
                total += value
                entry.update(net_bid_value=str(value), unpriced_quantity=str(remaining), observed=observed, book=book)
                if remaining > 0:
                    unknown += 1
            except PaperError as exc:
                unknown += 1
                entry["error"] = str(exc)
            details.append(entry)
        with self.db:
            self.db.execute("INSERT INTO paper_marks(account,observed,equity,lower_bound,details) VALUES(?,?,?,?,?)",
                            (self.name, now, None if unknown else str(total), str(total), dump({
                                "positions": details, "cash": account["cash"], "realized": account["realized"], "fees": account["fees"]})))
            peak, drawdown = number(account["peak"]), number(account["max_dd"])
            if not unknown:
                peak = max(peak, total)
                drawdown = max(drawdown, (peak - total) / peak if peak > 0 else ZERO)
            self.db.execute("UPDATE paper_accounts SET last_mark=?,peak=?,max_dd=? WHERE name=?",
                            (now, str(peak), str(drawdown), self.name))

    def cycle(self):
        self.process()
        account = self.account()
        latest = self.db.execute("SELECT details FROM paper_marks WHERE account=? ORDER BY id DESC LIMIT 1", (self.name,)).fetchone()
        marked = json.loads(latest["details"]) if latest else {}
        ledger_changed = marked.get("cash") != account["cash"] or marked.get("realized") != account["realized"]
        if ledger_changed or self.clock() - account["last_mark"] >= self.c["paper_mark_seconds"]:
            # A resolution API failure does not fabricate a payout or block marks.
            try:
                self.settle()
            except PaperError as exc:
                with self.db:
                    self.store.set("paper:" + self.name + ":settlement_error", str(exc))
            else:
                with self.db:
                    self.store.set("paper:" + self.name + ":settlement_error", "")
            self.mark()

    def summary(self):
        account = self.account()
        if not account:
            return "模拟账户尚未创建，先运行 --paper。"
        counts = dict(self.db.execute("SELECT status,count(*) FROM paper_events WHERE account=? GROUP BY status", (self.name,)).fetchall())
        latest = self.db.execute("SELECT * FROM paper_marks WHERE account=? ORDER BY id DESC LIMIT 1", (self.name,)).fetchone()
        lines = [f"[模拟账户] {self.name}（虚拟 USDC）", f"初始本金：{account['initial']} | 现金：{number(account['cash']):.4f}",
                 f"已实现盈亏：{number(account['realized']):.4f} | 累计模拟费用：{number(account['fees']):.5f}",
                 f"完整成交：{counts.get('FILLED',0)} | 部分成交：{counts.get('PARTIAL',0)} | 跳过：{counts.get('SKIPPED',0)}",
                 f"持仓数：{len(self.open_positions())}"]
        if latest:
            marked = json.loads(latest["details"])
            stale = marked.get("cash") != account["cash"] or marked.get("realized") != account["realized"]
            if stale:
                lines.append("最新成交尚未估值；旧快照不代表当前净值，请持续运行等待刷新。")
            elif latest["equity"] is not None:
                equity = number(latest["equity"])
                lines.extend([f"最近净值：{equity:.4f} | 总盈亏：{equity-number(account['initial']):.4f}",
                              f"估值时未实现盈亏：{equity-number(account['initial'])-number(json.loads(latest['details'])['realized']):.4f}"])
            else:
                lines.append(f"最近估值不完整，已知可回收金额下界：{number(latest['lower_bound']):.4f}；净值/未实现盈亏未知。")
            lines.append(f"估值时间：{latest['observed']}（Unix 秒），不是实时估值。")
        lines.append(f"完整估值采样点的最大回撤：{number(account['max_dd'])*100:.2f}%（非连续监测）")
        settlement_error = self.store.get("paper:" + self.name + ":settlement_error")
        if settlement_error:
            lines.append("结算查询异常：" + settlement_error + "，未虚构回款。")
        for reason, count in self.db.execute("SELECT reason,count(*) FROM paper_events WHERE account=? AND status='SKIPPED' GROUP BY reason ORDER BY count(*) DESC LIMIT 5", (self.name,)):
            lines.append(f"跳过原因 {reason}：{count}")
        lines.append("仅为盘口快照模拟；无真实资金、挂单或签名。")
        return "\n".join(lines)

