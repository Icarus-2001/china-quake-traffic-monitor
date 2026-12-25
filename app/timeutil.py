# -*- coding: utf-8 -*-
"""统一北京时间工具（避免容器或跨平台时区偏差）。"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[misc,assignment]

BEIJING_FALLBACK_TZ = timezone(timedelta(hours=8))


def now_beijing() -> datetime:
    """返回北京时间 naive datetime（不含 tzinfo，与历史数据格式完全一致）。"""
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        except ZoneInfoNotFoundError:
            pass
    return datetime.now(BEIJING_FALLBACK_TZ).replace(tzinfo=None)


def format_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_beijing_time(text: str) -> datetime:
    raw = str(text or "").strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
    ):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    # 兜底支持带偏移的 ISO 时间
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        return dt.astimezone(BEIJING_FALLBACK_TZ).replace(tzinfo=None)
    return dt


def utc_ms_to_beijing(ms: int | float) -> datetime:
    dt_utc = datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc)
    return dt_utc.astimezone(BEIJING_FALLBACK_TZ).replace(tzinfo=None)


def next_aligned_slot(now: datetime, interval_hours: float, start_hour: int = 0) -> datetime:
    """返回 >= now 的下一个按小时整点对齐的北京时间槽位。"""
    interval_hours = max(0.25, float(interval_hours))
    interval = timedelta(hours=interval_hours)
    first = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=start_hour)
    slot = first
    while slot < now:
        slot += interval
    return slot


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2) ** 2
    return 2.0 * radius * math.asin(math.sqrt(min(1.0, a)))
