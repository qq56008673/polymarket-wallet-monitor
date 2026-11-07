"""Polygon OrderFilled listener for Polymarket CTF exchanges (stdlib only)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import logging
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LOG = logging.getLogger("monitor.chain")

# Legacy V1 exchanges (quiet since CLOB V2, still scanned).
V1_CTF = "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E"
V1_NEGRISK = "0xC5d563A36AE78145C45a50134d48A1215220f80a"
# Production V2 exchanges (live since 2026-04-28).
V2_CTF = "0xE111180000d2663C0091e4f400237545B87B996B"
V2_NEGRISK = "0xe2222d279d744050d28e00520010520000310F59"

V1_TOPIC = "0xd0a08e8c493f9c94f29311604c9de1b4e8c8d4c06bd0c789af57f2d65bfec0f6"
V2_TOPIC = "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"

# Four public Polygon endpoints. The first two are the production pair; Tenderly and
# thirdweb are independent providers checked to answer eth_blockNumber.
DEFAULT_RPCS = [
    "https://polygon-bor-rpc.publicnode.com",
    "https://polygon.drpc.org",
    "https://polygon.gateway.tenderly.co",
    "https://polygon.rpc.thirdweb.com",
]
HEALTH_KEY = "chain:rpc_health"

DECIMALS = Decimal(10) ** 6


# --- minimal Keccak-256 (Ethereum) -------------------------------------------------
_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
]
_ROT = [
    [0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61],
    [28, 55, 25, 21, 56], [27, 20, 39, 8, 14],
]


def _rotl64(x, n):
    return ((x << n) | (x >> (64 - n))) & 0xFFFFFFFFFFFFFFFF


def _keccak_f(st):
    for rnd in range(24):
        c = [st[x] ^ st[x + 5] ^ st[x + 10] ^ st[x + 15] ^ st[x + 20] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rotl64(c[(x + 1) % 5], 1) for x in range(5)]
        st = [st[i] ^ d[i % 5] for i in range(25)]
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                b[y + ((2 * x + 3 * y) % 5) * 5] = _rotl64(st[x + 5 * y], _ROT[x][y])
        for x in range(5):
            for y in range(5):
                st[x + 5 * y] = b[x + 5 * y] ^ ((~b[((x + 1) % 5) + 5 * y]) & b[((x + 2) % 5) + 5 * y])
        st[0] ^= _RC[rnd]
    return st


def keccak256(data: bytes) -> bytes:
    rate, st = 136, [0] * 25
    data = data + b"\x01"
    while True:
        block, data = data[:rate], data[rate:]
        last = len(block) < rate
        if last:
            block = block + b"\x00" * (rate - len(block) - 1) + b"\x80"
        for i in range(0, rate, 8):
            st[i // 8] ^= int.from_bytes(block[i:i + 8], "little")
        st = _keccak_f(st)
        if last:
            break
    return b"".join(st[i].to_bytes(8, "little") for i in range(4))


def trade_dedupe_key(tx_hash: str, token_id: str, side: str, size) -> str:
    try:
        size_text = str(Decimal(str(size)).normalize())
    except (InvalidOperation, ValueError, TypeError):
        size_text = str(size)
    tx = str(tx_hash).lower()
    if not tx.startswith("0x"):
        tx = "0x" + tx
    return f"{tx}:{token_id}:{side}:{size_text}"


def validate_chain_config(config):
    defaults = {
        "chain_enabled": True,
        "api_enabled": False,
        "chain_poll_seconds": 2,
        "chain_max_span": 64,
        "chain_max_lag": 4,
        "chain_rpc_urls": list(DEFAULT_RPCS),
        "chain_exchanges_v1": [V1_CTF, V1_NEGRISK],
        "chain_exchanges_v2": [V2_CTF, V2_NEGRISK],
    }
    for key, value in defaults.items():
        config.setdefault(key, value)
    for key in ("chain_enabled", "api_enabled"):
        if type(config[key]) is not bool:
            raise ValueError(key + " must be boolean")
    for key in ("chain_poll_seconds", "chain_max_span", "chain_max_lag"):
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(key + " must be a positive integer")
    if len(config["chain_rpc_urls"]) < 2:
        raise ValueError("chain_rpc_urls must list at least two endpoints")
    for key in ("chain_rpc_urls", "chain_exchanges_v1", "chain_exchanges_v2"):
        value = config[key]
        if not isinstance(value, list) or not value or any(not isinstance(x, str) or not x for x in value):
            raise ValueError(key + " must be a nonempty list of strings")
    for addr in config["chain_exchanges_v1"] + config["chain_exchanges_v2"]:
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", addr):
            raise ValueError("Invalid exchange address: " + addr)


def _topic_address(wallet: str) -> str:
    return "0x" + ("0" * 24) + wallet.lower()[2:]


def _word(data: bytes, index: int) -> int:
    return int.from_bytes(data[index * 32:(index + 1) * 32], "big")


def _addr_from_topic(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def decode_v1_fill(log: dict, wallet: str):
    topics = log.get("topics") or []
    if len(topics) < 4:
        return None
    maker, taker = _addr_from_topic(topics[2]), _addr_from_topic(topics[3])
    data = bytes.fromhex(log["data"][2:] if log["data"].startswith("0x") else log["data"])
    if len(data) < 160:
        return None
    maker_asset, taker_asset = _word(data, 0), _word(data, 1)
    maker_amt, taker_amt = _word(data, 2), _word(data, 3)
    role = "maker" if maker == wallet else ("taker" if taker == wallet else None)
    if role is None:
        return None
    # Asset 0 is USDC. Maker side follows asset layout; taker role inverts.
    if maker_asset == 0 and taker_asset != 0:
        maker_side, token, shares, usdc = "BUY", str(taker_asset), taker_amt, maker_amt
    elif taker_asset == 0 and maker_asset != 0:
        maker_side, token, shares, usdc = "SELL", str(maker_asset), maker_amt, taker_amt
    else:
        return None
    side = maker_side if role == "maker" else ("SELL" if maker_side == "BUY" else "BUY")
    if shares <= 0 or usdc <= 0:
        return None
    size = (Decimal(shares) / DECIMALS).normalize()
    amount = (Decimal(usdc) / DECIMALS).normalize()
    price = (amount / size).normalize()
    return {
        "version": "v1",
        "role": role,
        "maker": maker,
        "taker": taker,
        "token_id": token,
        "side": side,
        "size": size,
        "usdc_size": amount,
        "price": price,
        "fee_raw": _word(data, 4),
    }


def decode_v2_fill(log: dict, wallet: str):
    topics = log.get("topics") or []
    if len(topics) < 4:
        return None
    maker, taker = _addr_from_topic(topics[2]), _addr_from_topic(topics[3])
    data = bytes.fromhex(log["data"][2:] if log["data"].startswith("0x") else log["data"])
    if len(data) < 224:
        return None
    side_i, token_i = _word(data, 0), _word(data, 1)
    maker_amt, taker_amt = _word(data, 2), _word(data, 3)
    if side_i not in (0, 1):
        return None
    maker_side = "BUY" if side_i == 0 else "SELL"
    role = "maker" if maker == wallet else ("taker" if taker == wallet else None)
    if role is None:
        return None
    # V2 emits one OrderFilled per order with maker=order.maker. Prefer maker role;
    # taker-role events are the counterparty leg and would double-count if both kept.
    if role == "taker" and maker != wallet:
        side = "SELL" if maker_side == "BUY" else "BUY"
        # Counterparty amounts: our shares/usdc are the mirror of maker amounts.
        if maker_side == "BUY":
            shares, usdc = maker_amt, taker_amt  # unlikely path; keep conservative skip
            return None  # skip counterparty leg; maker==wallet event covers user fills
        return None
    side = maker_side
    if side == "BUY":
        shares, usdc = taker_amt, maker_amt
    else:
        shares, usdc = maker_amt, taker_amt
    if shares <= 0 or usdc <= 0:
        return None
    size = (Decimal(shares) / DECIMALS).normalize()
    amount = (Decimal(usdc) / DECIMALS).normalize()
    price = (amount / size).normalize()
    return {
        "version": "v2",
        "role": role,
        "maker": maker,
        "taker": taker,
        "token_id": str(token_i),
        "side": side,
        "size": size,
        "usdc_size": amount,
        "price": price,
        "fee_raw": _word(data, 4),
    }


class RpcPool:
    """Sticky Polygon RPC pool.

    The active node stays in use until it errors, times out, or its tip lags the
    best peer by more than ``max_lag`` blocks. A switch never rewrites the block
    cursor; callers keep that cursor and dedupe fills themselves.
    """

    def __init__(self, urls, timeout=10, opener=urlopen, clock=time.time, max_lag=4,
                 store=None, cooldown=30):
        self.urls = list(urls)
        self.timeout = timeout
        self.opener = opener
        self.clock = clock
        self.max_lag = max_lag
        self.store = store
        self.cooldown = cooldown
        self.index = 0
        now = int(clock())
        self.health = {
            url: {
                "consecutive_failures": 0,
                "last_error": "",
                "last_success": 0,
                "last_tip": None,
                "lag_blocks": 0,
                "status": "unknown",
                "cooldown_until": 0,
                "updated": now,
            }
            for url in self.urls
        }
        self._load()

    def active_url(self):
        return self.urls[self.index % len(self.urls)]

    def snapshot(self):
        return {"active": self.active_url(), "nodes": {url: dict(row) for url, row in self.health.items()}}

    def _load(self):
        if not self.store:
            return
        raw = self.store.get(HEALTH_KEY)
        if not raw:
            return
        try:
            saved = json.loads(raw)
        except (TypeError, ValueError):
            return
        nodes = saved.get("nodes") if isinstance(saved, dict) else None
        if not isinstance(nodes, dict):
            return
        for url, row in nodes.items():
            if url in self.health and isinstance(row, dict):
                for key in self.health[url]:
                    if key in row:
                        self.health[url][key] = row[key]
                self.health[url]["status"] = "unknown"
                self.health[url]["cooldown_until"] = 0
        active = saved.get("active")
        if active in self.urls:
            self.index = self.urls.index(active)

    def _save(self):
        if not self.store:
            return
        self.store.set(HEALTH_KEY, json.dumps(self.snapshot(), sort_keys=True))

    def _fail(self, url, exc):
        row = self.health[url]
        row["consecutive_failures"] = int(row["consecutive_failures"]) + 1
        row["last_error"] = str(exc)[:180]
        row["status"] = "error"
        row["updated"] = int(self.clock())
        row["cooldown_until"] = row["updated"] + self.cooldown
        self._save()

    def _ok(self, url, tip=None):
        row = self.health[url]
        row["consecutive_failures"] = 0
        row["last_error"] = ""
        row["last_success"] = int(self.clock())
        row["cooldown_until"] = 0
        row["status"] = "healthy"
        row["updated"] = row["last_success"]
        if tip is not None:
            row["last_tip"] = tip
        self._save()

    def _cooling(self, url):
        return int(self.clock()) < int(self.health[url]["cooldown_until"])

    def _post(self, url, method, params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        request = Request(url, data=body, headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; PolymarketWalletMonitor/0.4)",
            "Accept": "application/json",
        })
        with self.opener(request, timeout=self.timeout) as response:
            payload = json.load(response)
        if not isinstance(payload, dict):
            raise ValueError("bad rpc payload")
        if payload.get("error"):
            raise RuntimeError(str(payload["error"])[:180])
        return payload.get("result")

    def _candidates(self):
        count = len(self.urls)
        ordered = [self.urls[(self.index + offset) % count] for offset in range(count)]
        ready = [url for url in ordered if not self._cooling(url)]
        return ready or ordered

    def call(self, method, params):
        errors = []
        for url in self._candidates():
            try:
                result = self._post(url, method, params)
            except (HTTPError, URLError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
                self._fail(url, exc)
                errors.append(url + ": " + str(exc)[:120])
                continue
            self.index = self.urls.index(url)
            self._ok(url)
            return result
        raise RuntimeError("All Polygon RPCs failed: " + " | ".join(errors[:3]))

    def healthy_tip(self):
        """Probe peers and stick to one that is not behind the best tip."""
        readings = []
        errors = []
        for url in self.urls:
            try:
                result = self._post(url, "eth_blockNumber", [])
                tip = int(result, 16)
            except (HTTPError, URLError, TimeoutError, OSError, ValueError, RuntimeError, TypeError) as exc:
                self._fail(url, exc)
                errors.append(url + ": " + str(exc)[:120])
                continue
            readings.append((url, tip))
        if not readings:
            raise RuntimeError("All Polygon RPCs failed: " + " | ".join(errors[:3]))
        best = max(tip for _, tip in readings)
        best_url = next(url for url, tip in readings if tip == best)
        for url, tip in readings:
            lag = best - tip
            row = self.health[url]
            row["last_tip"] = tip
            row["lag_blocks"] = lag
            row["last_success"] = int(self.clock())
            row["consecutive_failures"] = 0
            row["last_error"] = ""
            row["cooldown_until"] = 0
            row["updated"] = row["last_success"]
            row["status"] = "lagging" if lag > self.max_lag else "healthy"
        current = self.active_url()
        current_tip = next((tip for url, tip in readings if url == current), None)
        if current_tip is None or best - current_tip > self.max_lag:
            self.index = self.urls.index(best_url)
            if current in self.health and current != best_url:
                self.health[current]["status"] = "lagging" if current_tip is not None else "error"
        self._save()
        return int(self.health[self.active_url()]["last_tip"])


class MarketCache:
    def __init__(self, timeout=10, opener=urlopen):
        self.timeout = timeout
        self.opener = opener
        self.cache = {}

    def lookup(self, token_id: str):
        if token_id in self.cache:
            return self.cache[token_id]
        request = Request(
            "https://gamma-api.polymarket.com/markets?" + urlencode({"clob_token_ids": token_id}),
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; PolymarketWalletMonitor/0.4)",
                "Accept": "application/json",
            },
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                rows = json.load(response)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            raise RuntimeError(f"gamma lookup failed: {exc}") from None
        if not isinstance(rows, list) or not rows:
            info = {"title": "", "outcome": "", "outcome_index": 0, "condition_id": "",
                    "event_slug": "", "raw": None}
            self.cache[token_id] = info
            return info
        market = rows[0]
        ids = market.get("clobTokenIds")
        outcomes = market.get("outcomes")
        try:
            ids = json.loads(ids) if isinstance(ids, str) else ids
            outcomes = json.loads(outcomes) if isinstance(outcomes, str) else outcomes
        except (TypeError, ValueError, json.JSONDecodeError):
            ids, outcomes = [], []
        index = 0
        outcome = ""
        if isinstance(ids, list) and token_id in ids:
            index = ids.index(token_id)
            if isinstance(outcomes, list) and index < len(outcomes):
                outcome = str(outcomes[index])
        slug = market.get("eventSlug") or ""
        if not slug and isinstance(market.get("events"), list) and market["events"]:
            slug = market["events"][0].get("slug") or ""
        info = {
            "title": str(market.get("question") or market.get("title") or ""),
            "outcome": outcome,
            "outcome_index": index,
            "condition_id": str(market.get("conditionId") or ""),
            "event_slug": str(slug),
            "raw": market,
        }
        self.cache[token_id] = info
        return info


class ChainWatcher:
    def __init__(self, config, store, clock=time.time, rpc=None, markets=None):
        validate_chain_config(config)
        self.c = config
        self.store = store
        self.clock = clock
        self.wallet = config["wallet"].lower()
        self.rpc = rpc or RpcPool(
            config["chain_rpc_urls"], timeout=min(config["timeout_seconds"], 12),
            clock=clock, max_lag=config["chain_max_lag"], store=store,
        )
        self.markets = markets or MarketCache(timeout=min(config["timeout_seconds"], 12))
        self.block_time_cache = {}
        self.prefix = self.wallet + ":chain:"
        self.store.db.executescript("""
        CREATE TABLE IF NOT EXISTS trade_keys(
          dedupe_key TEXT PRIMARY KEY,
          source TEXT NOT NULL,
          activity_id TEXT,
          papered INTEGER NOT NULL DEFAULT 0,
          created INTEGER NOT NULL);
        """)

    def tip(self) -> int:
        if hasattr(self.rpc, "healthy_tip"):
            return int(self.rpc.healthy_tip())
        return int(self.rpc.call("eth_blockNumber", []), 16)

    def block_timestamp(self, block_number: int) -> int:
        if block_number in self.block_time_cache:
            return self.block_time_cache[block_number]
        block = self.rpc.call("eth_getBlockByNumber", [hex(block_number), False])
        if not isinstance(block, dict) or "timestamp" not in block:
            raise RuntimeError("bad block payload")
        ts = int(block["timestamp"], 16)
        self.block_time_cache[block_number] = ts
        if len(self.block_time_cache) > 512:
            self.block_time_cache.clear()
        return ts

    def _ensure_checkpoint(self, tip: int) -> int:
        key = self.prefix + "block"
        saved = self.store.get(key)
        if saved is None:
            with self.store.db:
                self.store.set(key, tip)
            return tip
        return int(saved)

    def _get_logs(self, addresses, topic0, role_topic_index, from_block, to_block):
        pad = _topic_address(self.wallet)
        topics = [topic0, None, None, None]
        topics[role_topic_index] = pad
        # Trim trailing Nones for JSON-RPC some nodes dislike; keep explicit nulls for middle slots.
        while topics and topics[-1] is None:
            topics.pop()
        return self.rpc.call("eth_getLogs", [{
            "address": [a for a in addresses],
            "fromBlock": hex(from_block),
            "toBlock": hex(to_block),
            "topics": topics,
        }]) or []

    def fetch_logs(self, from_block: int, to_block: int):
        if to_block < from_block:
            return []
        logs = []
        v1 = self.c["chain_exchanges_v1"]
        v2 = self.c["chain_exchanges_v2"]
        # topic index: 0=event, 1=orderHash, 2=maker, 3=taker
        for addresses, topic in ((v1, V1_TOPIC), (v2, V2_TOPIC)):
            for role_index in (2, 3):
                try:
                    chunk = self._get_logs(addresses, topic, role_index, from_block, to_block)
                except RuntimeError as exc:
                    LOG.warning("eth_getLogs failed: %s", exc)
                    raise
                logs.extend(chunk)
        # Dedupe identical log objects by tx+index
        seen = set()
        unique = []
        for log in logs:
            key = (log.get("transactionHash"), log.get("logIndex"), log.get("address"))
            if key in seen:
                continue
            seen.add(key)
            unique.append(log)
        unique.sort(key=lambda lg: (int(lg["blockNumber"], 16), int(lg["logIndex"], 16)))
        return [
            log for log in unique
            if from_block <= int(log["blockNumber"], 16) <= to_block
        ]

    def parse_log(self, log: dict):
        topic0 = (log.get("topics") or [None])[0]
        if topic0 == V1_TOPIC:
            decoded = decode_v1_fill(log, self.wallet)
        elif topic0 == V2_TOPIC:
            decoded = decode_v2_fill(log, self.wallet)
        else:
            return None
        if not decoded:
            return None
        block_number = int(log["blockNumber"], 16)
        tx = log["transactionHash"]
        if not str(tx).startswith("0x"):
            tx = "0x" + tx
        meta = self.markets.lookup(decoded["token_id"])
        return {
            **decoded,
            "transaction_hash": tx.lower(),
            "log_index": int(log["logIndex"], 16),
            "block_number": block_number,
            "address": str(log.get("address", "")).lower(),
            "title": meta["title"],
            "outcome": meta["outcome"],
            "outcome_index": meta["outcome_index"],
            "condition_id": meta["condition_id"],
            "event_slug": meta["event_slug"],
            "timestamp": self.block_timestamp(block_number),
        }

    def claim(self, dedupe_key: str, source: str, activity_id: str, now: int) -> bool:
        cur = self.store.db.execute(
            "INSERT OR IGNORE INTO trade_keys(dedupe_key, source, activity_id, papered, created) VALUES(?,?,?,?,?)",
            (dedupe_key, source, activity_id, 0, now),
        )
        return cur.rowcount == 1

    def poll(self):
        """Return ``(fills, cursor)``.

        ``cursor`` is the last block fully scanned. It never moves backward, and a
        wide gap is walked in ``chain_max_span`` steps so a node switch cannot
        skip or double-count fills. A transient market lookup stops the cursor
        before that block so the next poll retries it.
        """
        if not self.c["chain_enabled"]:
            return [], None
        tip = self.tip()
        checkpoint = self._ensure_checkpoint(tip)
        if tip < checkpoint:
            LOG.warning("RPC tip %s is behind saved cursor %s; cursor kept", tip, checkpoint)
            return [], checkpoint
        from_block = checkpoint + 1
        if from_block > tip:
            return [], checkpoint
        to_block = min(tip, from_block + self.c["chain_max_span"] - 1)
        logs = self.fetch_logs(from_block, to_block)
        fills = []
        for log in logs:
            block = int(log["blockNumber"], 16)
            try:
                parsed = self.parse_log(log)
            except RuntimeError as exc:
                LOG.warning("Lookup failed at block %s; cursor stays behind it: %s", block, exc)
                safe = block - 1
                if safe < checkpoint:
                    return [], checkpoint
                return [fill for fill in fills if fill["block_number"] <= safe], safe
            if parsed:
                fills.append(parsed)
        return fills, to_block
