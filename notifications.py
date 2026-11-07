"""Persistent per-channel delivery; credentials are read only from environment."""
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import time
from urllib.parse import urlsplit

LOG = logging.getLogger("monitor.notifications")


class DeliveryError(Exception):
    def __init__(self, message, retry_after=0):
        # Only application-owned, sanitized messages may be passed here.
        super().__init__(message)
        self.retry_after = retry_after


def public_addresses(host, port, resolver=socket.getaddrinfo):
    try:
        addresses = resolver(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise DeliveryError("DNS lookup failed") from None
    if not addresses:
        raise DeliveryError("DNS lookup returned no addresses")
    # Box egress tunnels remap public hosts to 198.18.0.0/15. Allow that only for
    # the hardcoded Telegram API host; webhooks still require globally routable IPs.
    allow_egress_map = host.lower() == "api.telegram.org"
    for family, _, _, _, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        in_egress = isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("198.18.0.0/15")
        if family not in (socket.AF_INET, socket.AF_INET6) or ip.is_multicast:
            raise DeliveryError("Non-public notification destination blocked")
        if not ip.is_global and not (allow_egress_map and in_egress):
            raise DeliveryError("Non-public notification destination blocked")
        if isinstance(ip, ipaddress.IPv6Address) and (ip.ipv4_mapped or ip.sixtofour or ip.teredo):
            raise DeliveryError("IPv6 transition destination blocked")
    return addresses


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, addresses, timeout):
        super().__init__(host, port=443, timeout=timeout, context=ssl.create_default_context())
        self.addresses = addresses

    def connect(self):
        # Connect only to the already-validated IP, preserving TLS hostname checks.
        last = None
        for family, socktype, proto, _, sockaddr in self.addresses:
            raw = socket.socket(family, socktype, proto)
            raw.settimeout(self.timeout)
            try:
                raw.connect(sockaddr)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError as exc:
                last = exc
                raw.close()
        raise last or OSError("Connection failed")


def destination(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or parsed.port not in (None, 443)
                or any(ord(c) < 33 or ord(c) == 127 for c in url)):
            raise ValueError()
        host = parsed.hostname.encode("idna").decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host) or host.endswith("."):
            raise ValueError()
    except (ValueError, UnicodeError):
        raise ValueError("Notification URL must be HTTPS on port 443, without userinfo or fragment") from None
    return host, (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")


def retry_delay(headers, body=None):
    value = headers.get("Retry-After", "0")
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            delay = 0
    if isinstance(body, dict):
        parameters = body.get("parameters")
        candidate = parameters.get("retry_after", 0) if isinstance(parameters, dict) else 0
        if isinstance(candidate, (int, float)):
            delay = max(delay, candidate)
    if not (0 <= delay < float("inf")):
        delay = 0
    return delay


def post_json(url, payload, timeout, event_key):
    host, path = destination(url)
    addresses = public_addresses(host, 443)
    connection = PinnedHTTPS(host, addresses, timeout)
    try:
        connection.request("POST", path, body=json.dumps(payload, ensure_ascii=False).encode(), headers={
            "Content-Type": "application/json", "User-Agent": "PolymarketWalletMonitor/0.2",
            "Idempotency-Key": hashlib.sha256(event_key.encode()).hexdigest(),
        })
        response = connection.getresponse()
        data = response.read(65537)
        if len(data) > 65536:
            raise DeliveryError("Notification response too large")
        try:
            body = json.loads(data) if data else None
        except (ValueError, UnicodeError):
            body = None
        if not 200 <= response.status < 300:
            # Redirects are never followed, preventing credential exfiltration/SSRF.
            raise DeliveryError(f"Notification HTTP {response.status}", retry_delay(response.headers, body))
        return body
    except (OSError, http.client.HTTPException, ValueError):
        raise DeliveryError("Notification transport failed") from None
    finally:
        connection.close()


def telegram_text(message):
    # Telegram's limit is 4096 UTF-16 units. Reserve room for the suffix.
    if len(message.encode("utf-16-le")) <= 7000:
        return message
    return message.encode("utf-16-le")[:6700].decode("utf-16-le", errors="ignore") + "\n[内容已截断，完整记录保存在本机]"


class Channels:
    def __init__(self, config, environ=None, post=post_json, emit=print):
        env = os.environ if environ is None else environ
        self.config, self.post, self.emit = config, post, emit
        self.targets = {}
        for channel in config["notify_channels"]:
            if channel == "console":
                target = "stdout"
            elif channel == "telegram":
                token, chat = env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", "")
                if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?[0-9]+", chat):
                    raise ValueError("Set valid TELEGRAM_BOT_TOKEN and numeric TELEGRAM_CHAT_ID locally")
                target = (token, chat)
            else:
                url = env.get("MONITOR_WEBHOOK_URL", "")
                destination(url)
                target = url
            fingerprint = hashlib.sha256(json.dumps(target).encode()).hexdigest()[:24]
            self.targets[channel + ":" + fingerprint] = (channel, target)

    def send(self, key, event_key, message):
        channel, target = self.targets[key]
        if channel == "console":
            self.emit(message, flush=True)
        elif channel == "telegram":
            token, chat = target
            result = self.post("https://api.telegram.org/bot" + token + "/sendMessage", {
                "chat_id": chat, "text": telegram_text(message),
                "link_preview_options": {"is_disabled": True},
            }, self.config["timeout_seconds"], event_key)
            if not isinstance(result, dict) or result.get("ok") is not True:
                raise DeliveryError("Telegram rejected message", retry_delay({}, result))
        else:
            self.post(target, {"event_id": event_key, "text": message}, self.config["timeout_seconds"], event_key)


class Dispatcher:
    def __init__(self, store, config, channels=None, clock=time.time):
        self.store, self.config, self.clock = store, config, clock
        self.channels = channels or Channels(config)
        store.db.executescript("""
        CREATE TABLE IF NOT EXISTS deliveries(
          outbox_id INTEGER NOT NULL, channel_key TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
          sent INTEGER, skipped INTEGER, last_error TEXT,
          PRIMARY KEY(outbox_id,channel_key));
        """)

    def flush(self, event_key=None):
        now = self.clock()
        db = self.store.db
        # Limit work per cycle so a backlog cannot indefinitely starve collection.
        rows = db.execute(
            "SELECT * FROM outbox WHERE sent IS NULL AND (? IS NULL OR event_key=?) "
            "ORDER BY COALESCE((SELECT max(next_attempt) FROM deliveries WHERE outbox_id=outbox.id "
            "AND sent IS NULL AND skipped IS NULL),0),id LIMIT 100", (event_key, event_key)).fetchall()
        blocked = set()
        for row in rows:
            existing = db.execute("SELECT * FROM deliveries WHERE outbox_id=?", (row["id"],)).fetchall()
            if not existing:
                with db:
                    db.executemany("INSERT INTO deliveries(outbox_id,channel_key) VALUES(?,?)",
                                   [(row["id"], key) for key in self.channels.targets])
                existing = db.execute("SELECT * FROM deliveries WHERE outbox_id=?", (row["id"],)).fetchall()
            for delivery in existing:
                key = delivery["channel_key"]
                if delivery["sent"] is not None or delivery["skipped"] is not None:
                    continue
                if key not in self.channels.targets:
                    with db:
                        db.execute("UPDATE deliveries SET skipped=? WHERE outbox_id=? AND channel_key=?",
                                   (int(now), row["id"], key))
                    continue
                if key in blocked or delivery["next_attempt"] > now:
                    blocked.add(key)
                    continue
                cooldown = float(self.store.get("delivery_cooldown:" + key) or 0)
                if cooldown > now:
                    blocked.add(key)
                    continue
                try:
                    self.channels.send(key, row["event_key"], row["message"])
                except (DeliveryError, OSError) as exc:
                    attempts = delivery["attempts"] + 1
                    delay = max(min(3600, 10 * 2 ** min(attempts - 1, 9)),
                                exc.retry_after if isinstance(exc, DeliveryError) else 0)
                    error = str(exc) if isinstance(exc, DeliveryError) else "Console output failed"
                    with db:
                        self.store.set("delivery_cooldown:" + key, now + delay)
                        db.execute("UPDATE deliveries SET attempts=?,next_attempt=?,last_error=? "
                                   "WHERE outbox_id=? AND channel_key=?",
                                   (attempts, now + delay, error, row["id"], key))
                    LOG.warning("%s delivery failed: %s; retry queued", key.split(":")[0], error)
                    blocked.add(key)
                else:
                    with db:
                        db.execute("UPDATE deliveries SET sent=?,attempts=attempts+1,last_error=NULL "
                                   "WHERE outbox_id=? AND channel_key=?", (int(now), row["id"], key))
            remaining = db.execute("SELECT 1 FROM deliveries WHERE outbox_id=? AND sent IS NULL "
                                   "AND skipped IS NULL", (row["id"],)).fetchone()
            if not remaining:
                with db:
                    db.execute("UPDATE outbox SET sent=? WHERE id=?", (int(now), row["id"]))

    def pending(self, event_key=None):
        return self.store.db.execute("SELECT count(*) FROM outbox WHERE sent IS NULL "
                                     "AND (? IS NULL OR event_key=?)", (event_key, event_key)).fetchone()[0]

