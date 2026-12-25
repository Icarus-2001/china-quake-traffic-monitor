# -*- coding: utf-8 -*-
"""实时地震事件监测源（主源：中国地震台网 CEIC，备源：Wolfx CENC / USGS）与触发评估。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
import requests

from app.config import Settings
from app.timeutil import haversine_km, now_beijing, parse_beijing_time, utc_ms_to_beijing

CEIC_DATA_URL = "https://www.ceic.ac.cn/data/data.json"
WOLFX_CENC_URL = "https://api.wolfx.jp/cenc_eqlist.json"
USGS_QUERY_URL = "https://earthquake.usgs.gov/fdsnws/event/1/query"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

MAINLAND_PREFIXES = (
    "北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江",
    "上海", "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南",
    "湖北", "湖南", "广东", "广西", "海南", "重庆", "四川", "贵州",
    "云南", "西藏", "陕西", "甘肃", "青海", "宁夏", "新疆",
)
HMT_PREFIXES = ("台湾", "香港", "澳门")
OFFSHORE_KEYWORDS = ("海域", "海峡", "黄海", "东海", "南海", "渤海", "以东海", "以南海", "以西海", "以北海")


@dataclass(frozen=True)
class QuakeEvent:
    quake_id: str
    source: str
    origin_time: datetime  # 北京时间 naive
    magnitude: float
    lat: float
    lon: float
    depth_km: float | None
    location: str
    is_reviewed: bool = True

    @property
    def origin_time_str(self) -> str:
        return self.origin_time.strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class EvaluationResult:
    action: str  # "trigger" | "merge_aftershock" | "ignore"
    reason: str
    linked_event_key: str = ""
    nearest_county: str = ""
    nearest_dist_km: float | None = None
    aftershock_dist_km: float | None = None


def _to_float(val: Any) -> float | None:
    if val in (None, ""):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _build_direct_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": USER_AGENT})
    return s


def parse_ceic_records(records: list[dict[str, Any]]) -> list[QuakeEvent]:
    events: list[QuakeEvent] = []
    for item in records:
        qid = str(item.get("id") or "").strip()
        loc = str(item.get("location") or "").strip()
        mag = _to_float(item.get("magnitude"))
        lat = _to_float(item.get("latitude"))
        lon = _to_float(item.get("longitude"))
        depth = _to_float(item.get("depth"))
        raw_time = str(item.get("time") or "").strip()
        if not qid or mag is None or lat is None or lon is None or not raw_time:
            continue
        try:
            origin_dt = parse_beijing_time(raw_time)
        except ValueError:
            continue
        events.append(
            QuakeEvent(
                quake_id=qid,
                source="ceic",
                origin_time=origin_dt,
                magnitude=mag,
                lat=lat,
                lon=lon,
                depth_km=depth,
                location=loc or "未知地点",
                is_reviewed=True,
            )
        )
    events.sort(key=lambda e: e.origin_time, reverse=True)
    return events


def parse_wolfx_records(payload: dict[str, Any], reviewed_only: bool = True) -> list[QuakeEvent]:
    events: list[QuakeEvent] = []
    for _key, item in payload.items():
        if not isinstance(item, dict):
            continue
        ev_type = str(item.get("type") or "").strip().lower()
        is_reviewed = ev_type != "automatic"
        if reviewed_only and not is_reviewed:
            continue
        qid = str(item.get("EventID") or "").strip()
        loc = str(item.get("location") or item.get("placeName") or "").strip()
        mag = _to_float(item.get("magnitude"))
        lat = _to_float(item.get("latitude"))
        lon = _to_float(item.get("longitude"))
        depth = _to_float(item.get("depth"))
        raw_time = str(item.get("time") or "").strip()
        if not qid or mag is None or lat is None or lon is None or not raw_time:
            continue
        try:
            origin_dt = parse_beijing_time(raw_time)
        except ValueError:
            continue
        events.append(
            QuakeEvent(
                quake_id=qid,
                source="wolfx_cenc",
                origin_time=origin_dt,
                magnitude=mag,
                lat=lat,
                lon=lon,
                depth_km=depth,
                location=loc or "未知地点",
                is_reviewed=is_reviewed,
            )
        )
    events.sort(key=lambda e: e.origin_time, reverse=True)
    return events


def parse_usgs_geojson(payload: dict[str, Any]) -> list[QuakeEvent]:
    events: list[QuakeEvent] = []
    for feat in payload.get("features") or []:
        props = feat.get("properties") or {}
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        lon = _to_float(coords[0])
        lat = _to_float(coords[1])
        depth = _to_float(coords[2]) if len(coords) >= 3 else None
        mag = _to_float(props.get("mag"))
        t_ms = props.get("time")
        qid = str(feat.get("id") or "").strip()
        if not qid or mag is None or lat is None or lon is None or t_ms is None:
            continue
        events.append(
            QuakeEvent(
                quake_id=f"USGS.{qid}",
                source="usgs",
                origin_time=utc_ms_to_beijing(t_ms),
                magnitude=mag,
                lat=lat,
                lon=lon,
                depth_km=depth,
                location=str(props.get("place") or "USGS"),
                is_reviewed=str(props.get("status") or "").lower() == "reviewed",
            )
        )
    events.sort(key=lambda e: e.origin_time, reverse=True)
    return events


class CeicOfficialSource:
    """中国地震台网中心官方 JSON 目录（支持 If-Modified-Since 增量轮询）。"""

    name = "ceic"

    def __init__(self, url: str = CEIC_DATA_URL, timeout: int = 15) -> None:
        self.url = url
        self.timeout = timeout
        self.last_modified: str | None = None

    def fetch(self, force_full: bool = False) -> tuple[list[QuakeEvent], bool]:
        """返回 (事件列表, 是否发生更新)。若 304 Not Modified 返回 ([], False)。"""
        headers: dict[str, str] = {"User-Agent": USER_AGENT}
        if self.last_modified and not force_full:
            headers["If-Modified-Since"] = self.last_modified
        with _build_direct_session() as session:
            resp = session.get(self.url, headers=headers, timeout=self.timeout)
            if resp.status_code == 304:
                return [], False
            resp.raise_for_status()
            lm = resp.headers.get("Last-Modified")
            if lm:
                self.last_modified = lm
            data = resp.json()
        if not isinstance(data, list):
            raise ValueError("CEIC 返回格式非列表")
        return parse_ceic_records(data), True


class WolfxCencSource:
    """Wolfx CENC 镜像备源。"""

    name = "wolfx_cenc"

    def __init__(self, url: str = WOLFX_CENC_URL, timeout: int = 15) -> None:
        self.url = url
        self.timeout = timeout

    def fetch(self) -> list[QuakeEvent]:
        resp = requests.get(self.url, headers={"User-Agent": USER_AGENT}, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Wolfx CENC 返回格式非字典")
        return parse_wolfx_records(data, reviewed_only=True)


class UsgsFallbackSource:
    """USGS FDSNWS 全球兜底备源（限定中国及周边外包框）。"""

    name = "usgs"

    def __init__(self, url: str = USGS_QUERY_URL, timeout: int = 20) -> None:
        self.url = url
        self.timeout = timeout

    def fetch(self, min_magnitude: float, lookback_hours: float = 24.0) -> list[QuakeEvent]:
        start_utc = (datetime.utcnow() - timedelta(hours=max(24.0, lookback_hours))).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        params = {
            "format": "geojson",
            "starttime": start_utc,
            "minmagnitude": f"{max(4.0, min_magnitude - 0.3):.1f}",
            "minlatitude": "17.0",
            "maxlatitude": "54.5",
            "minlongitude": "72.0",
            "maxlongitude": "136.0",
            "orderby": "time",
        }
        resp = requests.get(
            self.url,
            params=params,
            headers={"User-Agent": USER_AGENT},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return parse_usgs_geojson(resp.json())


class QuakeFeedManager:
    """多源容错管理器：优先官方 CEIC，连续失败时按需降级到备源。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.ceic = CeicOfficialSource(url=settings.ceic_data_url)
        self.wolfx = WolfxCencSource(url=settings.wolfx_cenc_url)
        self.usgs = UsgsFallbackSource(url=settings.usgs_query_url)
        self.ceic_consecutive_failures = 0

    def poll(self, force_full: bool = False) -> tuple[list[QuakeEvent], str, bool, str]:
        """返回 (events, source_name, changed, error_note)。"""
        ceic_err = ""
        try:
            events, changed = self.ceic.fetch(force_full=force_full)
            self.ceic_consecutive_failures = 0
            return events, self.ceic.name, changed, ""
        except Exception as exc:
            self.ceic_consecutive_failures += 1
            ceic_err = f"CEIC 失败({self.ceic_consecutive_failures}): {exc.__class__.__name__}: {exc}"

        if not self.settings.enable_backup_sources:
            return [], "none", False, ceic_err

        # 备源 1：Wolfx CENC
        wolfx_err = ""
        try:
            events = self.wolfx.fetch()
            return events, self.wolfx.name, True, f"{ceic_err} -> 已降级 Wolfx CENC"
        except Exception as exc:
            wolfx_err = f"Wolfx 失败: {exc.__class__.__name__}"

        # 备源 2：USGS
        try:
            events = self.usgs.fetch(
                min_magnitude=self.settings.min_magnitude,
                lookback_hours=max(24.0, self.settings.max_event_age_hours + 6.0),
            )
            return events, self.usgs.name, True, f"{ceic_err}; {wolfx_err} -> 已降级 USGS"
        except Exception as exc:
            return [], "none", False, f"{ceic_err}; {wolfx_err}; USGS 失败: {exc.__class__.__name__}"


def _nearest_county(
    lat: float,
    lon: float,
    gazetteer: pd.DataFrame,
    include_taiwan: bool,
) -> tuple[str, float]:
    frame = gazetteer
    if not include_taiwan:
        frame = frame[~frame["province"].isin(["台湾省", "香港特别行政区", "澳门特别行政区"])]
    best_dist = float("inf")
    best_name = ""
    for row in frame.itertuples(index=False):
        d = haversine_km(lat, lon, float(row.lat), float(row.lon))
        if d < best_dist:
            best_dist = d
            best_name = f"{row.province}{row.name}"
    return best_name, best_dist


def is_china_target_quake(
    quake: QuakeEvent,
    gazetteer: pd.DataFrame,
    settings: Settings,
) -> tuple[bool, str, str, float]:
    """判断地震是否属于目标中国陆地/可追踪范围。"""
    loc = quake.location.strip()
    nearest_name, nearest_km = _nearest_county(
        quake.lat, quake.lon, gazetteer, include_taiwan=settings.include_taiwan
    )

    if not settings.include_offshore and any(k in loc for k in OFFSHORE_KEYWORDS):
        return False, f"海域地震已按配置忽略({loc})", nearest_name, nearest_km

    if not settings.include_taiwan and loc.startswith(HMT_PREFIXES):
        return False, f"港澳台地区已按配置忽略({loc})", nearest_name, nearest_km

    # 规则 1：CENC 地名明确属于目标中国省份（覆盖青海海西/藏北无人区等距县城 >150km 的陆地强震）
    if loc.startswith(MAINLAND_PREFIXES):
        return True, f"中国大陆地名命中({loc}，最近县 {nearest_name} {nearest_km:.1f}km)", nearest_name, nearest_km
    if settings.include_taiwan and loc.startswith(HMT_PREFIXES):
        return True, f"中国港澳台命中({loc})", nearest_name, nearest_km

    # 规则 2：USGS 英文地名或跨境近边强震 -> 按距大陆最近县城距离判定
    if settings.border_trigger_km > 0 and nearest_km <= settings.border_trigger_km:
        return (
            True,
            f"近边/空间距离命中({loc}，距 {nearest_name} {nearest_km:.1f}km <= {settings.border_trigger_km:.0f}km)",
            nearest_name,
            nearest_km,
        )

    return False, f"非中国目标范围({loc}，最近大陆县 {nearest_name} {nearest_km:.1f}km)", nearest_name, nearest_km


def evaluate_quake(
    quake: QuakeEvent,
    gazetteer: pd.DataFrame,
    active_events: list[dict[str, Any]],
    settings: Settings,
    now: datetime | None = None,
    ignore_age_limit: bool = False,
) -> EvaluationResult:
    """对单条地震记录执行震级、时效、地理范围与余震去重评估。"""
    current = now or now_beijing()

    if quake.magnitude < settings.min_magnitude:
        return EvaluationResult(
            action="ignore",
            reason=f"震级 M{quake.magnitude:.1f} < 阈值 M{settings.min_magnitude:.1f}",
        )

    age_hours = (current - quake.origin_time).total_seconds() / 3600.0
    if not ignore_age_limit and age_hours > settings.max_event_age_hours:
        return EvaluationResult(
            action="ignore",
            reason=f"发震已过去 {age_hours:.1f}h > 上限 {settings.max_event_age_hours:.1f}h（防回溯）",
        )

    ok_region, region_reason, nearest_name, nearest_km = is_china_target_quake(
        quake, gazetteer, settings
    )
    if not ok_region:
        return EvaluationResult(
            action="ignore",
            reason=region_reason,
            nearest_county=nearest_name,
            nearest_dist_km=nearest_km,
        )

    # 检查是否落在已有活跃事件的余震半径内（去重合并）
    closest_active: tuple[float, dict[str, Any]] | None = None
    for ev in active_events:
        d = haversine_km(quake.lat, quake.lon, float(ev["lat"]), float(ev["lon"]))
        if d <= settings.aftershock_radius_km:
            if closest_active is None or d < closest_active[0]:
                closest_active = (d, ev)

    if closest_active is not None:
        dist_km, parent = closest_active
        return EvaluationResult(
            action="merge_aftershock",
            reason=(
                f"距活跃事件 {parent['event_key']}({parent['name']}) 仅 {dist_km:.1f}km "
                f"<= {settings.aftershock_radius_km:.0f}km，归入余震不重复建网"
            ),
            linked_event_key=str(parent["event_key"]),
            nearest_county=nearest_name,
            nearest_dist_km=nearest_km,
            aftershock_dist_km=dist_km,
        )

    return EvaluationResult(
        action="trigger",
        reason=region_reason,
        nearest_county=nearest_name,
        nearest_dist_km=nearest_km,
    )
