from datetime import date, datetime, timezone
from io import BytesIO
import json
import socket
import unittest
from unittest.mock import patch

from monitor import DEFAULT_WALLET, DataError, Monitor, Store, load_config
from notifications import Channels, DeliveryError, Dispatcher, destination, post_json, public_addresses, telegram_text
from reports import daily_report, resolve_zone, schedule_report, time_text
from test_monitor import activity, FakeAPI


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.config = load_config(None)
        self.now = 100

    def tearDown(self):
        self.store.close()

    def queue(self, key="event"):
        with self.store.db:
            self.store.enqueue(key, "test", self.now)

    def test_partial_failure_retries_only_failed_channel_after_restart(self):
        self.config["notify_channels"] = ["console", "webhook"]
        output, posts = [], []
        def failing_post(*args):
            posts.append(args)
            raise DeliveryError("Notification HTTP 429", 120)
        channel = Channels(self.config, {"MONITOR_WEBHOOK_URL": "https://example.com/hook"},
                           post=failing_post, emit=lambda *args, **kwargs: output.append(args[0]))
        self.queue()
        dispatcher = Dispatcher(self.store, self.config, channel, clock=lambda: self.now)
        dispatcher.flush()
        self.assertEqual(len(output), 1)
        self.assertEqual(dispatcher.pending(), 1)
        dispatcher.flush()
        self.assertEqual(len(posts), 1)
        channel.post = lambda *args: posts.append(args)
        self.now = 221
        restarted = Dispatcher(self.store, self.config, channel, clock=lambda: self.now)
        restarted.flush()
        self.assertEqual(len(output), 1)
        self.assertEqual(len(posts), 2)
        self.assertEqual(restarted.pending(), 0)

    def test_changed_destination_does_not_receive_old_pending_messages(self):
        self.config["notify_channels"] = ["webhook"]
        first = Channels(self.config, {"MONITOR_WEBHOOK_URL": "https://example.com/old"},
                         post=lambda *args: (_ for _ in ()).throw(DeliveryError("failed")))
        self.queue()
        Dispatcher(self.store, self.config, first, clock=lambda: self.now).flush()
        posts = []
        second = Channels(self.config, {"MONITOR_WEBHOOK_URL": "https://example.com/new"}, post=lambda *args: posts.append(args))
        dispatcher = Dispatcher(self.store, self.config, second, clock=lambda: self.now)
        dispatcher.flush()
        self.assertEqual(posts, [])
        self.assertEqual(dispatcher.pending(), 0)
        self.assertIsNotNone(self.store.db.execute("SELECT skipped FROM deliveries").fetchone()[0])

    def test_failed_channel_does_not_starve_new_console_messages(self):
        self.config["notify_channels"] = ["console", "webhook"]
        output = []
        channel = Channels(self.config, {"MONITOR_WEBHOOK_URL": "https://example.com/hook"},
                           post=lambda *args: (_ for _ in ()).throw(DeliveryError("failed")),
                           emit=lambda *args, **kwargs: output.append(args[0]))
        for i in range(101):
            self.queue(str(i))
        dispatcher = Dispatcher(self.store, self.config, channel, clock=lambda: self.now)
        dispatcher.flush()
        dispatcher.flush()
        self.assertEqual(len(output), 101)

    def test_only_selected_test_event_is_sent(self):
        output = []
        self.queue("old")
        self.queue("test")
        channel = Channels(self.config, {}, emit=lambda *args, **kwargs: output.append(args[0]))
        dispatcher = Dispatcher(self.store, self.config, channel)
        dispatcher.flush(event_key="test")
        self.assertEqual(len(output), 1)
        self.assertEqual(dispatcher.pending("test"), 0)
        self.assertEqual(dispatcher.pending("old"), 1)

    def test_telegram_plain_text_no_parse_mode_no_previews_and_limit(self):
        self.config["notify_channels"] = ["telegram"]
        calls = []
        def post(*args):
            calls.append(args)
            return {"ok": True}
        channel = Channels(self.config, {"TELEGRAM_BOT_TOKEN": "123:fake", "TELEGRAM_CHAT_ID": "-123"}, post=post)
        channel.send(next(iter(channel.targets)), "event", "<b>\U0001f600</b>" * 2000)
        payload = calls[0][1]
        self.assertNotIn("parse_mode", payload)
        self.assertLessEqual(len(payload["text"].encode("utf-16-le")) // 2, 4096)
        self.assertTrue(payload["link_preview_options"]["is_disabled"])
        self.assertIn("<b>", payload["text"])

    def test_telegram_application_error_does_not_mark_sent(self):
        self.config["notify_channels"] = ["telegram"]
        channel = Channels(self.config, {"TELEGRAM_BOT_TOKEN": "123:fake", "TELEGRAM_CHAT_ID": "123"},
                           post=lambda *args: {"ok": False, "parameters": {"retry_after": 100}})
        self.queue()
        dispatcher = Dispatcher(self.store, self.config, channel, clock=lambda: self.now)
        dispatcher.flush()
        self.assertEqual(dispatcher.pending(), 1)
        self.assertEqual(self.store.db.execute("SELECT next_attempt FROM deliveries").fetchone()[0], 200)
        self.assertNotIn("fake", self.store.db.execute("SELECT last_error FROM deliveries").fetchone()[0])

    def test_invalid_credentials_fail_locally(self):
        self.config["notify_channels"] = ["telegram"]
        with self.assertRaises(ValueError):
            Channels(self.config, {})

    def test_rate_limit_applies_to_new_events_and_survives_restart(self):
        self.config["notify_channels"] = ["webhook"]
        calls = []
        def post(*args):
            calls.append(args)
            raise DeliveryError("Notification HTTP 429", 120)
        channel = Channels(self.config, {"MONITOR_WEBHOOK_URL": "https://example.com/hook"}, post=post)
        self.queue("old")
        Dispatcher(self.store, self.config, channel, clock=lambda: self.now).flush()
        self.queue("new")
        self.now = 110
        Dispatcher(self.store, self.config, channel, clock=lambda: self.now).flush()
        self.assertEqual(len(calls), 1)

    def test_webhook_disallows_insecure_or_ambiguous_urls(self):
        for url in ("http://example.com", "https://u:p@example.com", "https://example.com:444/", "https://example.com/#x",
                    "https://example.com/\r\nsecret", "https://example.com./"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                destination(url)

    def test_dns_rejects_private_mixed_and_metadata_addresses(self):
        for addresses in (["127.0.0.1"], ["169.254.169.254"], ["10.0.0.1"], ["8.8.8.8", "192.168.1.1"], ["::1"]):
            resolver = lambda *args, **kwargs: [(socket.AF_INET6 if ":" in ip else socket.AF_INET,
                                               socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in addresses]
            with self.assertRaises(DeliveryError):
                public_addresses("example.com", 443, resolver)

    def test_redirect_not_followed_or_included_in_error(self):
        class Response:
            status, headers = 302, {"Location": "http://127.0.0.1/secret"}
            def read(self, count):
                return b"secret-body"
        class Connection:
            def __init__(self, *args):
                pass
            def request(self, *args, **kwargs):
                pass
            def getresponse(self):
                return Response()
            def close(self):
                pass
        with patch("notifications.public_addresses", return_value=[]), patch("notifications.PinnedHTTPS", Connection):
            with self.assertRaises(DeliveryError) as result:
                post_json("https://example.com/secret-token", {}, 1, "event")
            self.assertEqual(str(result.exception), "Notification HTTP 302")


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.config = load_config(None)
        self.api = FakeAPI()
        self.begin = int(datetime(2026, 11, 5, tzinfo=timezone.utc).timestamp())
        self.now = self.begin
        self.monitor = Monitor(self.config, self.store, self.api, clock=lambda: self.now)

    def tearDown(self):
        self.store.close()

    def test_timezone_conversion(self):
        self.assertEqual(time_text(self.begin, "Asia/Shanghai"), "2026-11-05T08:00:00+08:00")
        self.assertEqual(time_text(self.begin, "-05:00"), "2026-11-04T19:00:00-05:00")
        with self.assertRaises(ValueError):
            resolve_zone("+15:00")

    def test_schedule_waits_for_local_time_and_deduplicates(self):
        prefix = DEFAULT_WALLET + ":"
        with self.store.db:
            self.store.set(prefix + "checkpoint", self.begin + 86400)
        # Nov 6, 08:59 and 09:00 Asia/Shanghai
        schedule_report(self.store, self.config, self.begin + 86400 + 59 * 60)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        schedule_report(self.store, self.config, self.begin + 86400 + 3600)
        schedule_report(self.store, self.config, self.begin + 86400 + 3600)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
        text = self.store.db.execute("SELECT message FROM outbox").fetchone()[0]
        self.assertIn("2026-11-05", text)
        self.assertIn("启动日仅覆盖部分时段", text)

    def test_unsynced_day_not_reported_as_complete(self):
        schedule_report(self.store, self.config, self.begin + 3 * 86400)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_report_uses_decimal_and_excludes_next_local_day(self):
        day_end = self.begin + 16 * 3600
        self.now = day_end + 1
        self.api.activities = [[activity(timestamp=day_end-1, usdc_size=.1),
                                activity(timestamp=day_end-1, usdc_size=.2, token_id="two"),
                                activity(timestamp=day_end, usdc_size=99, token_id="three")]]
        self.monitor.sync_activity()
        text = daily_report(self.store, self.config, date(2026, 11, 5), self.now)
        self.assertIn("成交 2 笔", text)
        self.assertIn("买入 0.30", text)
        self.assertIn("非盈利", text)

    def test_fault_once_and_recovery_once(self):
        for _ in range(5):
            self.monitor.health("activity", DataError("offline"))
        self.monitor.health("activity", None)
        self.monitor.health("activity", None)
        messages = [r[0] for r in self.store.db.execute("SELECT message FROM outbox")]
        self.assertEqual(len(messages), 2)
        self.assertIn("监控异常", messages[0])
        self.assertIn("监控恢复", messages[1])

    def test_activity_failure_does_not_block_position_sync_or_delivery(self):
        # Activity polling is off unless the operator turns it back on.
        self.monitor.c["api_enabled"] = True
        def fail():
            raise DataError("offline")
        self.monitor.sync_activity = fail
        with self.assertRaises(DataError):
            self.monitor.cycle()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM snapshots").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
