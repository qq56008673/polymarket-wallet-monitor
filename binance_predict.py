"""Binance Wallet PREDICT_FUN quotes on BSC (chain id 56).

Paper and quote simulation use the public order book shape returned by
``GET /sapi/v1/w3w/wallet/prediction/order-book``. Live placement is a separate
call and stays off unless ``binance_live_orders`` is explicitly true. API keys
are read from the process environment at call time and are never written to
config, logs, or the database.

QR login is not implemented. See BINANCE.md.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
import hashlib
import hmac
import json
import os
import re
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

VENDOR = "predict_fun"
CHAIN_ID = "56"
COLLATERAL = "USDT"
HOST = "https://api.binance.com"
QUOTE_PATH = "/sapi/v1/w3w/wallet/prediction/order-book"
LIST_PATH = "/sapi/v1/w3w/wallet/prediction/market/list"
DETAIL_PATH = "/sapi/v1/w3w/wallet/prediction/market/detail"
PLACE_PATH = "/sapi/v1/w3w/wallet/prediction/trade/place-order-bundle"

ZERO = Decimal(0)
ONE = Decimal(1)
SHARE_UNIT = Decimal("0.000001")
_MONTHS = {name: index for index, name in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}
_MONTHS.update({name[:3]: index for name, index in list(_MONTHS.items())})
_RANGE = re.compile(
    r"(?P<month>[A-Za-z]+)\s+(?P<day>\d{1,2}),?\s+"
    r"(?P<h1>\d{1,2}):(?P<m1>\d{2})\s*(?P<p1>am|pm)\s*[-–]\s*"
    r"(?P<h2>\d{1,2}):(?P<m2>\d{2})\s*(?P<p2>am|pm)\s*(?P<tz>et|utc)?",
    re.I,
)
_INTERVAL = re.compile(r"\b(?P<n>\d{1,3})\s*(?:-\s*)?(?P<unit>m|min|minute|minutes|h|hr|hour|hours)\b", re.I)
_ASSETS = (("bitcoin", "BTC"), ("btc", "BTC"), ("ethereum", "ETH"), ("eth", "ETH"))


class BinanceError(Exception):
    pass


def _number(value):
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise BinanceError("invalid_number") from exc
    if not result.is_finite():
        raise BinanceError("invalid_number")
    return result


def validate_config(config):
    defaults = {
        "binance_enabled": False,
        "binance_live_orders": False,
        "binance_vendor": VENDOR,
        "binance_chain_id": CHAIN_ID,
        "binance_collateral": COLLATERAL,
        "binance_per_trade_cap": "25",
        "binance_daily_loss_cap": "100",
        "binance_paper_cash": "1000",
        "binance_max_price_gap": "0.02",
        "binance_quote_max_age": 15,
        "binance_match_tolerance": 90,
        "binance_min_shares": "1",
    }
    for key, value in defaults.items():
        config.setdefault(key, value)
    for key in ("binance_enabled", "binance_live_orders"):
        if type(config[key]) is not bool:
            raise ValueError(key + " must be boolean")
    if config["binance_live_orders"] and not config["binance_enabled"]:
        raise ValueError("binance_live_orders requires binance_enabled")
    if config["binance_vendor"] != VENDOR:
        raise ValueError("binance_vendor must be predict_fun")
    if str(config["binance_chain_id"]) != CHAIN_ID:
        raise ValueError("binance_chain_id must be 56")
    if str(config["binance_collateral"]).upper() != COLLATERAL:
        raise ValueError("binance_collateral must be USDT")
    for key in ("binance_per_trade_cap", "binance_daily_loss_cap", "binance_paper_cash"):
        if _number(config[key]) <= 0:
            raise ValueError(key + " must be positive")
    if not ZERO <= _number(config["binance_max_price_gap"]) <= ONE:
        raise ValueError("binance_max_price_gap must be between 0 and 1")
    for key in ("binance_quote_max_age", "binance_match_tolerance"):
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(key + " must be a positive integer")
    if _number(config["binance_min_shares"]) <= 0:
        raise ValueError("binance_min_shares must be positive")


def _seconds(value):
    if value is None or value == "":
        return None
    number = int(value)
    if number > 10 ** 12:
        return number // 1000
    return number


def _clock(hour, minute, marker):
    hour = int(hour) % 12
    if marker.lower() == "pm":
        hour += 12
    return hour, int(minute)


def parse_signal(signal):
    """Map a Polymarket BTC/ETH up-down title onto asset, side, and window."""
    title = str(signal.get("title") or "")
    folded = title.casefold()
    asset = next((code for word, code in _ASSETS if re.search(r"\b" + word + r"\b", folded)), None)
    direction = str(signal.get("outcome") or "").strip().casefold()
    if direction not in ("up", "down"):
        return None
    if not asset:
        return None
    interval = None
    end = None
    start = None
    matched = _RANGE.search(title)
    if matched:
        month = _MONTHS.get(matched.group("month").casefold())
        if month:
            hour, minute = _clock(matched.group("h1"), matched.group("m1"), matched.group("p1"))
            hour2, minute2 = _clock(matched.group("h2"), matched.group("m2"), matched.group("p2"))
            year = datetime.fromtimestamp(int(signal.get("timestamp") or time.time()), timezone.utc).year
            zone = ZoneInfo("America/New_York") if (matched.group("tz") or "et").lower() == "et" else timezone.utc
            start_dt = datetime(year, month, int(matched.group("day")), hour, minute, tzinfo=zone)
            end_dt = datetime(year, month, int(matched.group("day")), hour2, minute2, tzinfo=zone)
            if end_dt <= start_dt:
                end_dt = end_dt + timedelta(days=1)
            start, end = int(start_dt.timestamp()), int(end_dt.timestamp())
            interval = end - start
    if interval is None:
        found = _INTERVAL.search(title)
        if found:
            count = int(found.group("n"))
            unit = found.group("unit").lower()
            interval = count * 60 if unit.startswith("m") else count * 3600
    if interval is None or interval <= 0:
        return None
    side = str(signal.get("side") or "BUY").upper()
    if side not in ("BUY", "SELL"):
        return None
    return {
        "asset": asset,
        "direction": direction,
        "side": side,
        "interval": interval,
        "start": start,
        "end": end,
        "timestamp": int(signal["timestamp"]) if signal.get("timestamp") is not None else None,
        "price": _number(signal["price"]) if signal.get("price") is not None else None,
        "usdc_size": _number(signal["usdc_size"]) if signal.get("usdc_size") is not None else None,
        "size": _number(signal["size"]) if signal.get("size") is not None else None,
        "title": title,
    }


def _field(row, *names):
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return None


def normalize_topic(raw):
    if not isinstance(raw, dict):
        raise BinanceError("market_schema")
    markets = _field(raw, "markets") or []
    market = markets[0] if isinstance(markets, list) and markets and isinstance(markets[0], dict) else raw
    outcomes = _field(market, "outcomes") or _field(raw, "outcomes") or []
    cleaned = []
    if isinstance(outcomes, list):
        for outcome in outcomes:
            if not isinstance(outcome, dict):
                continue
            name = str(_field(outcome, "name", "outcome") or "")
            token = _field(outcome, "tokenId", "token_id", "onChainId")
            if name and token is not None:
                cleaned.append({"name": name, "token_id": str(token), "index": _field(outcome, "index")})
    start = _seconds(_field(raw, "startDate", "start_date", "startsAt"))
    end = _seconds(_field(raw, "endDate", "end_date", "endsAt"))
    interval = end - start if start is not None and end is not None and end > start else None
    trading = _field(market, "tradingStatus", "trading_status")
    return {
        "market_topic_id": _field(raw, "marketTopicId", "market_topic_id"),
        "market_id": _field(market, "marketId", "market_id", "id"),
        "vendor": str(_field(raw, "vendor") or VENDOR).lower(),
        "chain_id": str(_field(raw, "chainId", "chain_id") or CHAIN_ID),
        "collateral": str(_field(raw, "collateral") or COLLATERAL).upper(),
        "symbol": str(_field(raw, "symbol") or "").upper(),
        "title": str(_field(raw, "title", "question") or ""),
        "start": start,
        "end": end,
        "interval": interval,
        "status": _field(raw, "status"),
        "trading_status": None if trading is None else str(trading).upper(),
        "fee_rate_bps": _field(raw, "feeRateBps", "fee_rate_bps") or _field(market, "feeRateBps", "fee_rate_bps") or 0,
        "outcomes": cleaned,
    }


def match_market(signal, topics, tolerance=90):
    parsed = signal if "direction" in signal and "asset" in signal else parse_signal(signal)
    if not parsed:
        raise BinanceError("not_updown_signal")
    found = []
    for raw in topics:
        topic = raw if "outcomes" in raw and "symbol" in raw and "chain_id" in raw else normalize_topic(raw)
        if topic["vendor"] not in (VENDOR, ""):
            continue
        if topic["chain_id"] != CHAIN_ID or topic["collateral"] != COLLATERAL:
            continue
        if topic["symbol"] != parsed["asset"]:
            continue
        if topic["interval"] and abs(int(topic["interval"]) - int(parsed["interval"])) > 5:
            continue
        if parsed.get("end") and topic.get("end") is not None:
            if abs(int(topic["end"]) - int(parsed["end"])) > tolerance:
                continue
        elif parsed.get("timestamp") is not None and topic.get("start") is not None and topic.get("end") is not None:
            if not (int(topic["start"]) <= int(parsed["timestamp"]) < int(topic["end"])):
                continue
        else:
            continue
        if topic["trading_status"] not in (None, "OPEN"):
            continue
        outcome = next((item for item in topic["outcomes"] if item["name"].casefold() == parsed["direction"]), None)
        if not outcome:
            continue
        found.append({**topic, "outcome": outcome, "parsed": parsed})
    if not found:
        raise BinanceError("no_matching_market")
    if len(found) > 1:
        raise BinanceError("ambiguous_market")
    return found[0]


def book_levels(book, side):
    if not isinstance(book, dict):
        raise BinanceError("book_schema")
    payload = book.get("data") if isinstance(book.get("data"), dict) and "bids" not in book else book
    rows = payload.get("asks" if side == "BUY" else "bids")
    if not isinstance(rows, list):
        raise BinanceError("invalid_book_levels")
    levels = []
    for row in rows:
        if isinstance(row, dict):
            price, size = row.get("price"), row.get("size")
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            price, size = row[0], row[1]
        else:
            raise BinanceError("invalid_book_level")
        price, size = _number(price), _number(size)
        if not ZERO < price < ONE or size < 0:
            raise BinanceError("invalid_book_level")
        levels.append((price, size))
    levels.sort(key=lambda item: item[0], reverse=side == "SELL")
    return payload, levels


def simulate_quote(book, side, budget=None, shares=None, limit=None, fee_bps=0, now=None, max_age=15, min_shares=1):
    """Walk the Binance outcome book. Buys spend USDT; sells spend shares.

    BUY fees follow the prediction quote model and are taken in shares.
    SELL fees are taken in USDT. No network call.
    """
    payload, levels = book_levels(book, side)
    observed = int(now if now is not None else time.time())
    stamp = payload.get("timestamp")
    if stamp is not None:
        stamp_s = _seconds(stamp)
        if stamp_s > observed + 2 or observed - stamp_s > max_age:
            raise BinanceError("stale_or_future_book")
    fee_rate = _number(fee_bps) / Decimal(10000)
    if fee_rate < 0:
        raise BinanceError("invalid_fee")
    side = side.upper()
    if side == "BUY":
        remaining = _number(budget)
        if remaining <= 0:
            raise BinanceError("invalid_budget")
    else:
        remaining = _number(shares)
        if remaining <= 0:
            raise BinanceError("invalid_shares")
    filled = ZERO
    gross = ZERO
    limited = _number(limit) if limit is not None else None
    for price, size in levels:
        if limited is not None and ((side == "BUY" and price > limited) or (side == "SELL" and price < limited)):
            continue
        if side == "BUY":
            take = min(size, remaining / price)
        else:
            take = min(size, remaining)
        take = take.quantize(SHARE_UNIT, rounding=ROUND_DOWN)
        if take <= 0:
            continue
        cost = take * price
        if side == "BUY" and cost > remaining:
            continue
        filled += take
        gross += cost
        remaining -= cost if side == "BUY" else take
        if remaining <= SHARE_UNIT:
            break
    if filled <= 0:
        raise BinanceError("no_depth_within_price_limit")
    if filled < _number(min_shares):
        raise BinanceError("below_min_shares")
    if side == "BUY":
        fee = (filled * fee_rate).quantize(SHARE_UNIT, rounding=ROUND_DOWN)
        net_shares = filled - fee
        if net_shares <= 0:
            raise BinanceError("fee_exceeds_fill")
        return {
            "status": "QUOTED",
            "side": side,
            "collateral": COLLATERAL,
            "chain_id": CHAIN_ID,
            "vendor": VENDOR,
            "quantity": net_shares,
            "gross": gross,
            "fee": fee,
            "fee_unit": "shares",
            "average_price": gross / filled,
            "notional": gross,
        }
    fee = (gross * fee_rate).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    return {
        "status": "QUOTED",
        "side": side,
        "collateral": COLLATERAL,
        "chain_id": CHAIN_ID,
        "vendor": VENDOR,
        "quantity": filled,
        "gross": gross,
        "fee": fee,
        "fee_unit": COLLATERAL,
        "average_price": gross / filled,
        "notional": gross,
        "proceeds": gross - fee,
    }


def sign_query(secret, query):
    return hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()


def credentials_from_env(environ=None):
    environ = os.environ if environ is None else environ
    key = environ.get("BINANCE_API_KEY", "")
    secret = environ.get("BINANCE_API_SECRET", "")
    wallet = environ.get("BINANCE_WALLET_ADDRESS", "")
    wallet_id = environ.get("BINANCE_WALLET_ID", "")
    if not key or not secret or not wallet or not wallet_id:
        raise BinanceError("live_credentials_missing")
    return {"key": key, "secret": secret, "wallet": wallet, "wallet_id": wallet_id}


class OrderGate:
    """Worst-case loss reservation. A buy can go to zero, so its full notional counts."""

    def __init__(self, store, config, clock=time.time, transport=None, environ=None):
        self.store, self.config, self.clock = store, config, clock
        self.transport = transport
        self.environ = environ
        store.db.execute("""
        CREATE TABLE IF NOT EXISTS binance_guard(
          day TEXT PRIMARY KEY, reserved TEXT NOT NULL)""")

    def _day(self):
        return datetime.fromtimestamp(int(self.clock()), timezone.utc).date().isoformat()

    def reserved(self, day=None):
        day = day or self._day()
        row = self.store.db.execute("SELECT reserved FROM binance_guard WHERE day=?", (day,)).fetchone()
        return _number(row[0]) if row else ZERO

    def place(self, order):
        if not self.config.get("binance_live_orders"):
            raise BinanceError("live_orders_disabled")
        notional = _number(order.get("notional"))
        if notional <= 0:
            raise BinanceError("invalid_notional")
        if notional > _number(self.config["binance_per_trade_cap"]):
            raise BinanceError("per_trade_cap")
        day = self._day()
        if self.reserved(day) + notional > _number(self.config["binance_daily_loss_cap"]):
            raise BinanceError("daily_loss_cap")
        creds = credentials_from_env(self.environ)
        if self.transport is None:
            raise BinanceError("live_transport_missing")
        result = self.transport(order, creds)
        with self.store.db:
            updated = self.reserved(day) + notional
            self.store.db.execute(
                "INSERT INTO binance_guard(day, reserved) VALUES(?,?) "
                "ON CONFLICT(day) DO UPDATE SET reserved=excluded.reserved",
                (day, str(updated)),
            )
        return result


class BinanceMirror:
    def __init__(self, store, config, clock=time.time, client=None, gate=None):
        validate_config(config)
        self.store, self.config, self.clock = store, config, clock
        self.client = client
        self.gate = gate or OrderGate(store, config, clock=clock)
        store.db.execute("""
        CREATE TABLE IF NOT EXISTS binance_quotes(
          id INTEGER PRIMARY KEY, dedupe_key TEXT UNIQUE, status TEXT NOT NULL,
          reason TEXT NOT NULL, created INTEGER NOT NULL, payload TEXT NOT NULL)""")

    def quote_signal(self, signal, topics, book):
        matched = match_market(signal, topics, tolerance=self.config["binance_match_tolerance"])
        parsed = matched["parsed"]
        limit = None
        if parsed.get("price") is not None:
            gap = _number(self.config["binance_max_price_gap"])
            limit = parsed["price"] + gap if parsed["side"] == "BUY" else parsed["price"] - gap
        budget = parsed.get("usdc_size") or _number(self.config["binance_paper_cash"])
        quote = simulate_quote(
            book, parsed["side"], budget=budget if parsed["side"] == "BUY" else None,
            shares=parsed.get("size") if parsed["side"] == "SELL" else None,
            limit=limit, fee_bps=matched.get("fee_rate_bps") or 0, now=self.clock(),
            max_age=self.config["binance_quote_max_age"], min_shares=self.config["binance_min_shares"],
        )
        quote.update(market_id=matched.get("market_id"), token_id=matched["outcome"]["token_id"],
                     outcome=matched["outcome"]["name"], symbol=matched["symbol"],
                     title=matched.get("title") or parsed["title"], live="disabled")
        return quote

    def remember(self, dedupe_key, status, reason, payload):
        with self.store.db:
            self.store.db.execute(
                "INSERT OR IGNORE INTO binance_quotes(dedupe_key, status, reason, created, payload) VALUES(?,?,?,?,?)",
                (dedupe_key, status, reason, int(self.clock()), json.dumps(payload, default=str, sort_keys=True)),
            )

    def handle_fills(self, fills, topics=None, book_for=None):
        results = []
        for fill in fills:
            signal = {
                "title": fill.get("title"),
                "outcome": fill.get("outcome"),
                "side": fill.get("side"),
                "price": fill.get("price"),
                "usdc_size": fill.get("usdc_size"),
                "size": fill.get("size"),
                "timestamp": fill.get("timestamp"),
            }
            dedupe = str(fill.get("transaction_hash", "")) + ":" + str(fill.get("log_index", ""))
            try:
                if topics is None:
                    if self.client is None:
                        raise BinanceError("market_list_unavailable")
                    topics = self.client.list_topics()
                book = book_for(fill) if book_for else None
                if book is None and self.client is not None:
                    matched = match_market(signal, topics, tolerance=self.config["binance_match_tolerance"])
                    book = self.client.order_book(matched["market_id"], matched["outcome"]["token_id"])
                quote = self.quote_signal(signal, topics, book)
                if self.config.get("binance_live_orders"):
                    self.gate.place(quote)
                    quote["live"] = "submitted"
                self.remember(dedupe, quote["status"], "quoted", quote)
                results.append(quote)
            except BinanceError as exc:
                self.remember(dedupe, "SKIPPED", str(exc), {"title": signal.get("title")})
                results.append({"status": "SKIPPED", "reason": str(exc)})
        return results


class BinanceClient:
    """Signed SAPI reads. The API key stays in the request header and out of logs."""

    def __init__(self, opener=urlopen, timeout=10, clock=time.time, environ=None):
        self.opener, self.timeout, self.clock, self.environ = opener, timeout, clock, environ

    def _signed_get(self, path, params):
        creds = credentials_from_env(self.environ)
        query_params = {key: value for key, value in params.items() if value is not None}
        query_params["timestamp"] = int(self.clock() * 1000)
        query = urlencode(query_params)
        signature = sign_query(creds["secret"], query)
        request = Request(
            HOST + path + "?" + query + "&signature=" + signature,
            headers={"X-MBX-APIKEY": creds["key"], "Accept": "application/json"},
            method="GET",
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                payload = json.load(response)
        except Exception as exc:
            raise BinanceError("binance_http_failed") from exc
        if isinstance(payload, dict) and payload.get("code") not in (None, 0, "0") and "bids" not in payload:
            raise BinanceError("binance_api_rejected")
        return payload

    def list_topics(self):
        payload = self._signed_get(LIST_PATH, {
            "l1Category": "crypto", "l2Category": "up-down", "sortBy": "END_DATE",
            "orderBy": "ASC", "offset": 0, "limit": 100,
        })
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            rows = payload.get("marketTopics") or payload.get("data") or payload.get("list") or []
            if isinstance(rows, dict):
                rows = rows.get("marketTopics") or []
        else:
            rows = []
        if not isinstance(rows, list):
            raise BinanceError("market_list_schema")
        return rows

    def order_book(self, market_id, token_id):
        return self._signed_get(QUOTE_PATH, {
            "vendor": VENDOR, "marketId": market_id, "tokenId": token_id,
        })


def build_place_query(order, creds, timestamp):
    """Canonical query for a live place call. Does not send it."""
    params = {
        "walletAddress": creds["wallet"],
        "walletId": creds["wallet_id"],
        "quoteId": order["quote_id"],
        "timestamp": int(timestamp),
    }
    query = urlencode(params)
    return PLACE_PATH, query, sign_query(creds["secret"], query)
