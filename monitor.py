"""Read-only Polymarket Data API v2 wallet monitor (Python 3.11+)."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from notifications import Channels, Dispatcher
from reports import resolve_zone, schedule_report, time_text
from paper import PaperEngine, PaperError, validate_config as validate_paper_config
from chain import (
    ChainWatcher, trade_dedupe_key, validate_chain_config,
)
from binance_predict import BinanceMirror, validate_config as validate_binance_config

LOG = logging.getLogger("monitor")
DEFAULT_WALLET = "0x32ed2e546b187ca15e2841edc82b22c713cf8ec3"


class DataError(Exception):
    """Incomplete or incompatible response: never advance the checkpoint."""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise DataError("Invalid or missing numeric field") from exc
    if not number.is_finite():
        raise DataError("Non-finite numeric field")
    return number


def clean(value):
    # Prevent terminal escape sequences and untrusted multi-line alert injection.
    return "".join(c if c.isprintable() else " " for c in str(value))[:600]


def market_url(row):
    slug = row.get("event_slug")
    if isinstance(slug, str) and re.fullmatch(r"[A-Za-z0-9_-]+", slug):
        return "https://polymarket.com/event/" + quote(slug, safe="")
    return ""


def validate_wallet(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise ValueError("wallet must be an EVM address")
    return value.lower()


def load_config(path):
    config = {
        "wallet": DEFAULT_WALLET, "expected_name": "mo-money",
        "poll_seconds": 10, "positions_seconds": 60, "overlap_seconds": 86400,
        "page_size": 1000, "max_pages": 1000, "timeout_seconds": 20,
        "min_trade_amount": 0, "keyword": "", "side": "ALL",
        "database": "data/monitor.sqlite3",
        "notify_channels": ["console"], "timezone": "Asia/Shanghai",
        "daily_report_time": "09:00",
    }
    validate_paper_config(config)
    validate_chain_config(config)
    validate_binance_config(config)
    if path:
        supplied = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if not isinstance(supplied, dict) or set(supplied) - set(config):
            raise ValueError("Unknown configuration keys")
        config.update(supplied)
    config["wallet"] = validate_wallet(config["wallet"])
    validate_paper_config(config)
    validate_chain_config(config)
    validate_binance_config(config)
    for key in ("poll_seconds", "positions_seconds", "overlap_seconds", "page_size",
                "max_pages", "timeout_seconds"):
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(key + " must be a positive integer")
    if config["page_size"] > 1000:
        raise ValueError("page_size cannot exceed 1000")
    if config["side"] not in ("ALL", "BUY", "SELL"):
        raise ValueError("side must be ALL, BUY or SELL")
    channels = config["notify_channels"]
    if (not isinstance(channels, list) or not channels
            or any(not isinstance(x, str) or x not in ("console", "telegram", "webhook") for x in channels)
            or len(set(channels)) != len(channels)):
        raise ValueError("notify_channels must be a nonempty list of unique console/telegram/webhook names")
    if not isinstance(config["timezone"], str):
        raise ValueError("timezone must be a string")
    resolve_zone(config["timezone"])
    report_time = config["daily_report_time"]
    if not isinstance(report_time, str) or (report_time and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", report_time)):
        raise ValueError("daily_report_time must be HH:MM or empty to disable")
    if decimal(config["min_trade_amount"]) < 0:
        raise ValueError("min_trade_amount cannot be negative")
    for key in ("keyword", "expected_name", "database"):
        if not isinstance(config[key], str) or not config[key]:
            if key != "keyword":
                raise ValueError(key + " must be a nonempty string")
            if not isinstance(config[key], str):
                raise ValueError("keyword must be a string")
    return config


class API:
    def __init__(self, config, opener=urlopen, sleep=time.sleep):
        self.config, self.opener, self.sleep = config, opener, sleep

    def get(self, route, params, gamma=False):
        base = "https://gamma-api.polymarket.com" if gamma else "https://data-api.polymarket.com"
        request = Request(base + route + "?" + urlencode(params), headers={
            "User-Agent": "Mozilla/5.0 (compatible; PolymarketWalletMonitor/0.1)",
            "Accept": "application/json",
        })
        for attempt in range(4):
            try:
                with self.opener(request, timeout=self.config["timeout_seconds"]) as response:
                    if response.geturl().split("/", 3)[2] != base.split("/")[2]:
                        raise DataError("Unexpected redirect host")
                    result = json.load(response)
                if not isinstance(result, dict):
                    raise DataError("Expected JSON object")
                return result
            except HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 3:
                    raise DataError(f"HTTP {exc.code} from official API") from exc
                delay = 2 ** attempt
                retry = exc.headers.get("Retry-After")
                if retry:
                    try:
                        delay = max(delay, float(retry))
                    except ValueError:
                        try:
                            delay = max(delay, parsedate_to_datetime(retry).timestamp() - time.time())
                        except (ValueError, TypeError, OverflowError):
                            pass
                self.sleep(delay)
            except (URLError, TimeoutError, OSError) as exc:
                if attempt == 3:
                    raise DataError("Official API network request failed") from exc
                self.sleep(2 ** attempt)
            except (ValueError, UnicodeError) as exc:
                raise DataError("Invalid JSON from official API") from exc
        raise DataError("Request failed")

    def verify(self):
        profile = self.get("/public-profile", {"address": self.config["wallet"]}, gamma=True)
        if str(profile.get("proxyWallet", "")).lower() != self.config["wallet"]:
            raise DataError("Profile wallet mismatch")
        if profile.get("name") != self.config["expected_name"]:
            raise DataError("Profile name mismatch; review expected_name before monitoring")
        return profile

    def pages(self, route, params):
        params = {**params, "limit": self.config["page_size"]}
        seen = set()
        for _ in range(self.config["max_pages"]):
            page = self.get(route, params)
            rows, paging = page.get("data"), page.get("pagination")
            if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
                raise DataError("Invalid page rows")
            if not isinstance(paging, dict) or type(paging.get("has_more")) is not bool:
                raise DataError("Missing pagination contract")
            cursor = paging.get("next_cursor")
            if paging["has_more"] != bool(cursor):
                raise DataError("Inconsistent pagination")
            yield rows
            if not paging["has_more"]:
                return
            if not isinstance(cursor, str) or cursor in seen or not rows:
                raise DataError("Repeated cursor or empty intermediate page")
            seen.add(cursor)
            params = {**params, "cursor": cursor}
        raise DataError("Page limit reached; no checkpoint advanced")


class Store:
    def __init__(self, path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS activities(
          id TEXT PRIMARY KEY, wallet TEXT NOT NULL, timestamp INTEGER NOT NULL,
          discovered INTEGER NOT NULL, type TEXT NOT NULL, side TEXT NOT NULL,
          token_id TEXT NOT NULL, condition_id TEXT NOT NULL, price TEXT,
          size TEXT NOT NULL, amount TEXT NOT NULL, raw TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS activity_time ON activities(wallet,timestamp);
        CREATE TABLE IF NOT EXISTS snapshots(
          id INTEGER PRIMARY KEY, wallet TEXT NOT NULL, observed INTEGER NOT NULL,
          raw TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS outbox(
          id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL,
          message TEXT NOT NULL, sent INTEGER, created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS trade_keys(
          dedupe_key TEXT PRIMARY KEY,
          source TEXT NOT NULL,
          activity_id TEXT,
          papered INTEGER NOT NULL DEFAULT 0,
          created INTEGER NOT NULL);
        """)

    def get(self, key):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, str(value)))

    def enqueue(self, key, message, now):
        self.db.execute("INSERT OR IGNORE INTO outbox(event_key,message,created) VALUES(?,?,?)",
                        (key, message, now))

    def flush(self, emit=print):
        # At-least-once: a crash between stdout and COMMIT can duplicate a message.
        for row in self.db.execute("SELECT * FROM outbox WHERE sent IS NULL ORDER BY id").fetchall():
            emit(row["message"], flush=True)
            with self.db:
                self.db.execute("UPDATE outbox SET sent=? WHERE id=?", (int(time.time()), row["id"]))

    def close(self):
        self.db.close()


def event_identity(row):
    # v2 Activity currently exposes no sequence/log id. Count identical economic
    # rows within the complete fixed window, retaining multiplicity across pages.
    fields = ("proxy_wallet", "transaction_hash", "timestamp", "condition_id",
              "type", "token_id", "side", "outcome_index")
    identity = {key: row.get(key) for key in fields}
    identity["proxy_wallet"] = str(identity["proxy_wallet"]).lower()
    for key in ("size", "usdc_size", "price"):
        identity[key] = str(decimal(row.get(key)).normalize())
    return hashlib.sha256(canonical(identity).encode()).hexdigest()


class Monitor:
    def __init__(self, config, store, api, clock=time.time, dispatcher=None, paper=None, chain=None,
                 binance=None):
        self.c, self.store, self.api, self.clock = config, store, api, clock
        self.wallet = config["wallet"]
        self.prefix = self.wallet + ":"
        self.dispatcher = dispatcher or Dispatcher(store, config, clock=clock)
        self.paper = paper
        self.chain = chain
        self.binance = binance
        if store.get(self.prefix + "started") is None:
            with store.db:
                store.set(self.prefix + "started", int(clock()))

    def sync_activity(self):
        end = int(self.clock())
        started = int(self.store.get(self.prefix + "started"))
        checkpoint = int(self.store.get(self.prefix + "checkpoint") or started)
        if end < checkpoint:
            raise DataError("System clock moved backwards")
        start = max(started, checkpoint - self.c["overlap_seconds"])
        params = {"user": self.wallet, "start": start, "end": end,
                  "sort_by": "TIMESTAMP", "sort_direction": "ASC"}
        counts = Counter()
        # Transaction covers the entire cursor walk; failures roll everything back.
        with self.store.db:
            for rows in self.api.pages("/v2/activity", params):
                discovered = int(self.clock())
                for row in rows:
                    if str(row.get("proxy_wallet", "")).lower() != self.wallet:
                        raise DataError("Activity wallet mismatch")
                    timestamp = row.get("timestamp")
                    if type(timestamp) is not int or not start <= timestamp <= end:
                        raise DataError("Activity timestamp outside requested window")
                    if not isinstance(row.get("type"), str) or not row["type"]:
                        raise DataError("Missing activity type")
                    if row["type"] == "TRADE" and row.get("side") not in ("BUY", "SELL"):
                        raise DataError("Invalid trade direction")
                    base = event_identity(row)
                    counts[base] += 1
                    event_id = base + ":" + str(counts[base])
                    size, amount, price = (str(decimal(row.get(k))) for k in ("size", "usdc_size", "price"))
                    inserted = self.store.db.execute(
                        "INSERT OR IGNORE INTO activities VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (event_id, self.wallet, timestamp, discovered, row["type"], row.get("side", ""),
                         row.get("token_id", ""), row.get("condition_id", ""), price, size, amount, canonical(row)),
                    ).rowcount
                    if inserted and row["type"] == "TRADE" and self.matches(row):
                        dedupe = trade_dedupe_key(row.get("transaction_hash", ""), row.get("token_id", ""),
                                                  row["side"], row.get("size"))
                        existing = self.store.db.execute(
                            "SELECT source FROM trade_keys WHERE dedupe_key=?", (dedupe,)
                        ).fetchone()
                        # Skip alert only when chain already announced this economic fill.
                        if not existing or existing["source"] != "chain":
                            if not existing:
                                self.store.db.execute(
                                    "INSERT INTO trade_keys(dedupe_key, source, activity_id, papered, created) "
                                    "VALUES(?,?,?,?,?)",
                                    (dedupe, "api", event_id, 0, discovered),
                                )
                            direction = "买入" if row["side"] == "BUY" else "卖出"
                            message = (f"[新成交 {event_id[:12]}:{counts[base]}] {clean(self.c['expected_name'])} {direction}\n"
                                       f"市场：{clean(row.get('title', ''))}\n结果：{clean(row.get('outcome', ''))}\n"
                                       f"价格：{price} | 份额：{size} | 金额：{amount} USDC（API口径）\n"
                                       f"成交：{time_text(timestamp, self.c['timezone'])}\n"
                                       f"发现：{time_text(discovered, self.c['timezone'])} | 延迟：{discovered-timestamp}秒\n"
                                       f"来源：API\n"
                                       f"{market_url(row)}\n交易：{clean(row.get('transaction_hash', ''))}\n"
                                       "公开成交提醒，不代表仍可按该价格成交。")
                            self.store.enqueue("trade:" + event_id, message, discovered)
            self.store.set(self.prefix + "checkpoint", end)

    def matches(self, row):
        return (decimal(row["usdc_size"]) >= decimal(self.c["min_trade_amount"])
                and self.c["keyword"].casefold() in str(row.get("title", "")).casefold()
                and (self.c["side"] == "ALL" or row["side"] == self.c["side"]))

    def sync_positions(self):
        now = int(self.clock())
        current = {}
        params = {"user": self.wallet, "status": "OPEN", "filter_type": "TOKENS",
                  "filter_amount": 0, "include_archived": "true", "sort_by": "TOKENS"}
        for rows in self.api.pages("/v2/positions", params):
            for row in rows:
                if str(row.get("proxy_wallet", "")).lower() != self.wallet:
                    raise DataError("Position wallet mismatch")
                token = row.get("token_id")
                if not isinstance(token, str) or not token:
                    raise DataError("Missing position token_id")
                size = decimal(row.get("current_size"))
                if size < 0:
                    raise DataError("Negative holding")
                if token in current:
                    raise DataError("Duplicate position across pages; snapshot discarded")
                current[token] = row
        previous = self.store.db.execute(
            "SELECT raw FROM snapshots WHERE wallet=? ORDER BY id DESC LIMIT 1", (self.wallet,)
        ).fetchone()
        with self.store.db:
            snap_id = self.store.db.execute("INSERT INTO snapshots(wallet,observed,raw) VALUES(?,?,?)",
                                           (self.wallet, now, canonical(current))).lastrowid
            if previous:
                old = json.loads(previous[0])
                for token in sorted(old.keys() | current.keys()):
                    before = decimal(old[token]["current_size"]) if token in old else Decimal(0)
                    after = decimal(current[token]["current_size"]) if token in current else Decimal(0)
                    if before == after:
                        continue
                    row = current.get(token) or old[token]
                    change = "新建" if before == 0 else "增加" if after > before else "减少"
                    if token not in current:
                        change = "从接口持仓列表消失（原因待确认，不等同于卖出或余额归零）"
                    after_text = str(after) if token in current else "未返回"
                    message = (f"[持仓变化] {clean(self.c['expected_name'])} {change}\n"
                               f"{clean(row.get('title', ''))} / {clean(row.get('outcome', ''))}\n"
                               f"份额：{before} → {after_text}\n{market_url(row)}\n"
                               "快照差异，可能受接口筛选、结算或同步延迟影响。")
                    self.store.enqueue(f"position:{snap_id}:{token}", message, now)
            self.store.set(self.prefix + "positions_at", now)


    def trade_message(self, event_id, row, source, discovered, stamp=None):
        direction = "买入" if row["side"] == "BUY" else "卖出"
        timestamp = row["timestamp"]
        delay = discovered - timestamp
        stamp = stamp or event_id[:12]
        unit = "链上" if source == "chain" else "API"
        return (f"[新成交 {stamp}] {clean(self.c['expected_name'])} {direction}\n"
                f"市场：{clean(row.get('title', ''))}\n结果：{clean(row.get('outcome', ''))}\n"
                f"价格：{row['price']} | 份额：{row['size']} | 金额：{row['usdc_size']} USDC（{unit}口径）\n"
                f"成交：{time_text(timestamp, self.c['timezone'])}\n"
                f"发现：{time_text(discovered, self.c['timezone'])} | 延迟：{delay}秒\n"
                f"来源：{unit}\n"
                f"{market_url(row)}\n交易：{clean(row.get('transaction_hash', ''))}\n"
                "公开成交提醒，不代表仍可按该价格成交。")

    def sync_chain(self):
        if not self.chain or not self.c.get("chain_enabled", True):
            return
        fills, cursor = self.chain.poll()
        discovered = int(self.clock())
        with self.store.db:
            for fill in fills:
                size = str(fill["size"])
                amount = str(fill["usdc_size"])
                price = str(fill["price"])
                event_id = f"chain:{fill['transaction_hash']}:{fill['log_index']}"
                dedupe = trade_dedupe_key(fill["transaction_hash"], fill["token_id"], fill["side"], fill["size"])
                claimed = self.store.db.execute(
                    "INSERT OR IGNORE INTO trade_keys(dedupe_key, source, activity_id, papered, created) "
                    "VALUES(?,?,?,?,?)",
                    (dedupe, "chain", event_id, 0, discovered),
                ).rowcount == 1
                raw = {
                    "proxy_wallet": self.wallet,
                    "transaction_hash": fill["transaction_hash"],
                    "timestamp": fill["timestamp"],
                    "condition_id": fill["condition_id"],
                    "type": "TRADE",
                    "token_id": fill["token_id"],
                    "side": fill["side"],
                    "outcome_index": fill["outcome_index"],
                    "size": float(fill["size"]),
                    "usdc_size": float(fill["usdc_size"]),
                    "price": float(fill["price"]),
                    "title": fill["title"],
                    "outcome": fill["outcome"],
                    "event_slug": fill["event_slug"],
                    "source": "chain",
                    "block_number": fill["block_number"],
                    "log_index": fill["log_index"],
                    "exchange": fill["address"],
                }
                inserted = self.store.db.execute(
                    "INSERT OR IGNORE INTO activities VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (event_id, self.wallet, fill["timestamp"], discovered, "TRADE", fill["side"],
                     fill["token_id"], fill["condition_id"], price, size, amount, canonical(raw)),
                ).rowcount
                if claimed and inserted and self.matches(raw):
                    self.store.enqueue(
                        "trade:" + event_id,
                        self.trade_message(event_id, raw, "chain", discovered,
                                           stamp=f"chain:{fill['log_index']}"),
                        discovered,
                    )
            if cursor is not None:
                previous = self.store.get(self.wallet + ":chain:block")
                if previous is None or int(cursor) >= int(previous):
                    self.store.set(self.wallet + ":chain:block", cursor)
                try:
                    self.store.set(self.prefix + "chain_time", self.chain.block_timestamp(int(cursor)))
                except Exception as exc:
                    LOG.warning("Chain block time unavailable: %s", exc)
        if self.binance and fills:
            try:
                self.binance.handle_fills(fills)
            except Exception as exc:
                LOG.warning("Binance quote skipped: %s", exc)

    def health(self, stream, error):
        key = self.prefix + stream + ":"
        now = int(self.clock())
        failures = int(self.store.get(key + "failures") or 0)
        outage = int(self.store.get(key + "outage") or 0)
        with self.store.db:
            if error:
                failures += 1
                if failures == 3:
                    outage += 1
                    self.store.set(key + "outage", outage)
                    self.store.enqueue(f"{key}fault:{outage}",
                                       f"[监控异常] {clean(self.c['expected_name'])} {stream} 连续失败 3 次。\n"
                                       "已保留进度，自动重试；不是无交易状态。", now)
            else:
                if failures >= 3:
                    self.store.enqueue(f"{key}recovery:{outage}",
                                       f"[监控恢复] {clean(self.c['expected_name'])} {stream} 已恢复同步。", now)
                failures = 0
            self.store.set(key + "failures", failures)

    def cycle(self, do_api=True):
        errors = []
        try:
            self.sync_chain()
        except Exception as exc:  # keep chain faults from stopping API sync
            errors.append(DataError(f"chain: {exc}"))
            self.health("chain", DataError(str(exc)))
        else:
            if self.chain and self.c.get("chain_enabled", True):
                self.health("chain", None)
        api_on = self.c.get("api_enabled", False)
        if do_api and api_on:
            try:
                self.sync_activity()
            except DataError as exc:
                errors.append(exc)
                self.health("activity", exc)
            else:
                self.health("activity", None)
        if do_api and api_on:
            last = int(self.store.get(self.prefix + "positions_at") or 0)
            if int(self.clock()) - last >= self.c["positions_seconds"]:
                try:
                    self.sync_positions()
                except DataError as exc:
                    errors.append(exc)
                    self.health("positions", exc)
                else:
                    self.health("positions", None)
        if self.paper:
            self.paper.cycle()
        if do_api:
            schedule_report(self.store, self.c, int(self.clock()))
        self.dispatcher.flush()
        if errors:
            raise DataError("; ".join(str(exc) for exc in errors))


def export_csv(store, filename):
    def cell(value):
        text = str(value)
        if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
            return "'" + text
        return text
    with open(filename, "w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        columns = ["id", "wallet", "timestamp", "discovered", "type", "side", "token_id",
                   "condition_id", "price", "size", "amount", "title", "outcome", "transaction_hash"]
        writer.writerow(columns)
        for row in store.db.execute("SELECT * FROM activities ORDER BY timestamp,id"):
            raw = json.loads(row["raw"])
            writer.writerow([cell(row[key] if key in row.keys() else raw.get(key, "")) for key in columns])


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="JSON configuration file")
    parser.add_argument("--paper", action="store_true", help="enable forward-only virtual copy trading; never submits orders")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="one read-only sync, then exit")
    mode.add_argument("--verify", action="store_true", help="verify profile, then exit")
    mode.add_argument("--export", metavar="CSV", help="export saved activities without network access")
    mode.add_argument("--notify-test", action="store_true", help="send one test message to configured channels")
    mode.add_argument("--paper-status", action="store_true", help="show saved virtual account without network requests")
    mode.add_argument("--paper-report", metavar="JSON", help="export virtual account audit data without network requests")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = None
    try:
        config = load_config(args.config)
        if args.paper_status or args.paper_report:
            store = Store(config["database"])
            paper = PaperEngine(store, config)
            print(paper.summary())
            if args.paper_report:
                account = paper.account()
                data = {"account": dict(account) if account else None,
                        "events": [dict(r) for r in store.db.execute("SELECT * FROM paper_events WHERE account=? ORDER BY created,source_row", (paper.name,))],
                        "fills": [dict(r) for r in store.db.execute("SELECT * FROM paper_fills WHERE account=?", (paper.name,))],
                        "positions": [dict(r) for r in store.db.execute("SELECT * FROM paper_positions WHERE account=?", (paper.name,))],
                        "marks": [dict(r) for r in store.db.execute("SELECT * FROM paper_marks WHERE account=? ORDER BY id", (paper.name,))]}
                Path(args.paper_report).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            return 0
        if args.export:
            store = Store(config["database"])
            export_csv(store, args.export)
            return 0
        if args.notify_test:
            channels = Channels(config)
            store = Store(config["database"])
            test_key = "notification-test:" + str(time.time_ns())
            with store.db:
                store.enqueue(test_key, "[通知测试] 钱包监控通知配置可用。", int(time.time()))
            dispatcher = Dispatcher(store, config, channels=channels)
            dispatcher.flush(event_key=test_key)
            return 1 if dispatcher.pending(test_key) else 0
        api = API(config)
        profile = api.verify()
        LOG.info("Profile verified: %s (%s)", clean(profile["name"]), config["wallet"])
        if args.verify:
            return 0
        channels = Channels(config)
        store = Store(config["database"])
        dispatcher = Dispatcher(store, config, channels=channels)
        paper = PaperEngine(store, config) if args.paper else None
        if paper:
            paper.initialize(api)
            print(paper.summary())
        chain = ChainWatcher(config, store) if config.get("chain_enabled", True) else None
        binance = BinanceMirror(store, config) if config.get("binance_enabled") else None
        monitor = Monitor(config, store, api, dispatcher=dispatcher, paper=paper, chain=chain, binance=binance)
        if args.once:
            monitor.cycle(do_api=True)
            if dispatcher.pending():
                LOG.warning("Notifications remain pending; run continuously to retry")
            LOG.info("Read-only sync complete; historical trades are not replayed")
            if paper:
                print(paper.summary())
            return 1 if dispatcher.pending() else 0
        failures = 0
        next_api = 0.0
        chain_sleep = int(config.get("chain_poll_seconds", 2))
        while True:
            try:
                now = time.time()
                do_api = now >= next_api
                monitor.cycle(do_api=do_api)
                if do_api:
                    next_api = now + config["poll_seconds"]
                if failures:
                    LOG.info("Monitoring recovered after %d failed cycles", failures)
                failures = 0
                time.sleep(chain_sleep)
            except DataError as exc:
                failures += 1
                if failures == 1 or failures % 10 == 0:
                    LOG.error("Sync failed (%d): %s; failed stream checkpoint retained", failures, exc)
                time.sleep(min(300, chain_sleep * 2 ** min(failures, 5)))
    except KeyboardInterrupt:
        LOG.info("Stopped; progress saved")
        return 0
    except (DataError, PaperError, ValueError, OSError, sqlite3.Error) as exc:
        LOG.error("Cannot continue: %s", exc)
        return 1
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    sys.exit(main())

