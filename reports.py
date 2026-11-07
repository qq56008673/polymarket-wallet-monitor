"""Local-day reports over saved observations; never claims cash flow is profit."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def resolve_zone(name):
    if name == "UTC":
        return timezone.utc
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", name)
    if match:
        hours, minutes = int(match[2]), int(match[3])
        if hours > 14 or minutes > 59 or (hours == 14 and minutes):
            raise ValueError("Invalid timezone offset")
        return timezone(timedelta(minutes=(hours * 60 + minutes) * (1 if match[1] == "+" else -1)))
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        # Current Asia/Shanghai has no daylight saving; keep the default usable
        # on Windows without adding a timezone database dependency.
        if name == "Asia/Shanghai":
            return timezone(timedelta(hours=8), "Asia/Shanghai")
        raise ValueError("Timezone database missing; use UTC or a fixed offset such as +08:00") from None


def time_text(timestamp, zone_name):
    return datetime.fromtimestamp(timestamp, resolve_zone(zone_name)).isoformat(timespec="seconds")


def safe_text(value):
    return "".join(c if c.isprintable() else " " for c in str(value))[:120]


def daily_report(store, config, day, now):
    zone = resolve_zone(config["timezone"])
    begin = int(datetime.combine(day, datetime.min.time(), zone).timestamp())
    end = int(datetime.combine(day + timedelta(days=1), datetime.min.time(), zone).timestamp())
    rows = store.db.execute("SELECT * FROM activities WHERE wallet=? AND timestamp>=? AND timestamp<? "
                            "ORDER BY timestamp,id", (config["wallet"], begin, end)).fetchall()
    trades = [row for row in rows if row["type"] == "TRADE"]
    buy = sum((Decimal(row["amount"]) for row in trades if row["side"] == "BUY"), Decimal(0))
    sell = sum((Decimal(row["amount"]) for row in trades if row["side"] == "SELL"), Decimal(0))
    markets = Counter(row["condition_id"] for row in trades)
    titles = {row["condition_id"]: json.loads(row["raw"]).get("title", row["condition_id"]) for row in trades}
    delays = [max(0, row["discovered"] - row["timestamp"]) for row in trades]
    prefix = config["wallet"] + ":"
    started = int(store.get(prefix + "started") or now)
    checkpoint = int(store.get(prefix + "checkpoint") or started)
    coverage = "启动日仅覆盖部分时段" if started > begin else "已同步至日末；仍受数据源延迟和回查窗口限制"
    if checkpoint < end - 1:
        coverage = "同步尚未覆盖日末，数据不完整"
    lines = [f"[每日汇总] {safe_text(config['expected_name'])} {day.isoformat()}",
             f"统计时区：{config['timezone']}", f"数据覆盖：{coverage}",
             f"成交 {len(trades)} 笔 | 活跃市场 {len(markets)} 个 | 全部活动 {len(rows)} 条",
             f"买入 {buy:.2f} / 卖出 {sell:.2f} USDC（已采集口径，均非盈利）"]
    if delays:
        lines.append(f"发现延迟：平均 {sum(delays)/len(delays):.1f} 秒，最大 {max(delays)} 秒")
    for market, count in markets.most_common(5):
        lines.append(f"活跃市场：{safe_text(titles[market])}（{count} 笔）")
    snapshot = store.db.execute("SELECT raw,observed FROM snapshots WHERE wallet=? ORDER BY id DESC LIMIT 1",
                                (config["wallet"],)).fetchone()
    if snapshot:
        positions = json.loads(snapshot["raw"])
        lines.append("最新持仓快照时间：" + time_text(snapshot["observed"], config["timezone"]) + "（非日末快照）")
        def holding_value(row):
            value = row.get("current_value")
            return Decimal(str(value)) if value is not None else Decimal(0)
        for row in sorted(positions.values(), key=holding_value, reverse=True)[:5]:
            lines.append(f"持仓：{safe_text(row.get('title', ''))} / {safe_text(row.get('outcome', ''))} "
                         f"{row['current_size']} 份")
    for stream in ("activity", "positions", "chain"):
        failed = int(store.get(prefix + stream + ":failures") or 0)
        if failed:
            lines.append(f"服务状态：{stream} 连续失败 {failed} 次，等待恢复")
    pending = store.db.execute("SELECT count(*) FROM outbox WHERE sent IS NULL").fetchone()[0]
    lines.append(f"生成时待发送通知：{pending} 条")
    lines.extend(["生成时间：" + time_text(now, config["timezone"]),
                  "仅汇总已采集记录；未计算盈利。迟到数据不会自动改写已发送日报。"])
    return "\n".join(lines)


def schedule_report(store, config, now):
    if not config["daily_report_time"]:
        return
    zone = resolve_zone(config["timezone"])
    local_now = datetime.fromtimestamp(now, zone)
    hour, minute = map(int, config["daily_report_time"].split(":"))
    latest = local_now.date() - timedelta(days=1 if (local_now.hour, local_now.minute) >= (hour, minute) else 2)
    prefix = config["wallet"] + ":"
    started = int(store.get(prefix + "started") or now)
    # Store the report date cursor independently for each timezone schedule.
    key = prefix + "daily_cursor:" + config["timezone"]
    previous = store.get(key)
    day = (datetime.fromisoformat(previous).date() + timedelta(days=1) if previous
           else datetime.fromtimestamp(started, zone).date())
    if day > latest:
        return
    end = int(datetime.combine(day + timedelta(days=1), datetime.min.time(), zone).timestamp())
    activity_at = int(store.get(prefix + "checkpoint") or 0)
    chain_at = int(store.get(prefix + "chain_time") or 0)
    # Activity polling uses its own cursor. Chain-only mode has no activity cursor,
    # so the scanned block timestamp is enough to know the day was observed.
    coverage_at = activity_at if config.get("api_enabled", False) else max(activity_at, chain_at)
    if coverage_at < end - 1:
        return  # Do not label an unscanned day as complete.
    with store.db:
        store.enqueue(prefix + "daily:" + config["timezone"] + ":" + day.isoformat(),
                      daily_report(store, config, day, now), int(now))
        store.set(key, day.isoformat())
