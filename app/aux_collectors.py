# -*- coding: utf-8 -*-
"""零高德配额辅助采集器：整点小时级气象（Open-Meteo）与 USGS ShakeMap 烈度场自动同步。"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from app.timeutil import format_dt, haversine_km, now_beijing, parse_beijing_time, utc_ms_to_beijing

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
USGS_QUERY_URL = "https://earthquake.usgs.gov/fdsnws/event/1/query"
USER_AGENT = "china-quake-traffic-monitor/0.2"

WEATHER_COLUMNS = [
    "query_time",
    "meteo_time",
    "lat",
    "lon",
    "temperature_2m",
    "relative_humidity_2m",
    "precipitation_mm",
    "rain_mm",
    "snowfall_cm",
    "weather_code",
    "weather_desc",
    "cloud_cover_pct",
    "wind_speed_10m_kmh",
    "wind_gusts_10m_kmh",
    "visibility_m",
    "source",
]

WMO_WEATHER_ZH: dict[int, str] = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "毛毛雨(弱)",
    53: "毛毛雨(中)",
    55: "毛毛雨(强)",
    56: "冻毛毛雨(弱)",
    57: "冻毛毛雨(强)",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨(弱)",
    67: "冻雨(强)",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨(弱)",
    81: "阵雨(中)",
    82: "强阵雨",
    85: "阵雪(弱)",
    86: "强阵雪",
    95: "雷暴",
    96: "雷暴伴小冰雹",
    99: "雷暴伴强冰雹",
}

SHAKEMAP_TARGET_FILES = {
    "download/info.json": "info.json",
    "download/cont_mmi.json": "cont_mmi.json",
    "download/cont_pga.json": "cont_pga.json",
    "download/stationlist.json": "stationlist.json",
    "download/intensity.jpg": "intensity.jpg",
    "download/grid.xml": "grid.xml",
}
MAX_SHAKEMAP_FILE_BYTES = 15 * 1024 * 1024


def weather_code_to_zh(code: Any) -> str:
    try:
        return WMO_WEATHER_ZH.get(int(code), f"WMO-{code}")
    except (TypeError, ValueError):
        return ""


def _extract_current_visibility(payload: dict[str, Any], current_time_str: str) -> Any:
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    vis = hourly.get("visibility") or []
    if not times or not vis or len(times) != len(vis):
        return ""
    hour_prefix = str(current_time_str or "")[:13]  # "YYYY-MM-DDTHH"
    for idx, t in enumerate(times):
        if str(t).startswith(hour_prefix):
            return vis[idx] if vis[idx] is not None else ""
    return vis[0] if vis[0] is not None else ""


def collect_weather_snapshot(
    event_dir: Path,
    lat: float,
    lon: float,
    now: datetime | None = None,
    open_meteo_url: str = OPEN_METEO_URL,
    timeout: int = 15,
) -> tuple[bool, str]:
    """拉取震中当前小时级气象并追加写入 event_dir/data/weather.csv。"""
    current_dt = now or now_beijing()
    params = {
        "latitude": f"{float(lat):.4f}",
        "longitude": f"{float(lon):.4f}",
        "current": (
            "temperature_2m,relative_humidity_2m,precipitation,rain,snowfall,"
            "weather_code,cloud_cover,wind_speed_10m,wind_gusts_10m"
        ),
        "hourly": "visibility",
        "forecast_days": 1,
        "timezone": "Asia/Shanghai",
    }
    try:
        resp = requests.get(
            open_meteo_url,
            params=params,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        return False, f"Open-Meteo 请求失败: {exc.__class__.__name__}"

    cur = data.get("current") or {}
    if not cur:
        return False, "Open-Meteo 返回缺少 current 字段"

    meteo_time = str(cur.get("time") or "")
    wcode = cur.get("weather_code")
    wdesc = weather_code_to_zh(wcode)
    visibility = _extract_current_visibility(data, meteo_time)

    row = {
        "query_time": format_dt(current_dt),
        "meteo_time": meteo_time,
        "lat": round(float(lat), 4),
        "lon": round(float(lon), 4),
        "temperature_2m": cur.get("temperature_2m", ""),
        "relative_humidity_2m": cur.get("relative_humidity_2m", ""),
        "precipitation_mm": cur.get("precipitation", ""),
        "rain_mm": cur.get("rain", ""),
        "snowfall_cm": cur.get("snowfall", ""),
        "weather_code": "" if wcode is None else wcode,
        "weather_desc": wdesc,
        "cloud_cover_pct": cur.get("cloud_cover", ""),
        "wind_speed_10m_kmh": cur.get("wind_speed_10m", ""),
        "wind_gusts_10m_kmh": cur.get("wind_gusts_10m", ""),
        "visibility_m": visibility,
        "source": "open-meteo",
    }

    out_path = event_dir / "data" / "weather.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not out_path.is_file() or out_path.stat().st_size == 0
    with out_path.open("a", encoding="utf_8_sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=WEATHER_COLUMNS)
        if write_header:
            writer.writeheader()
        writer.writerow(row)

    summary = (
        f"{wdesc} {row['temperature_2m']}°C "
        f"降水={row['precipitation_mm']}mm 降雪={row['snowfall_cm']}cm "
        f"风速={row['wind_speed_10m_kmh']}km/h"
    )
    return True, summary


def _find_matching_usgs_feature(
    origin_beijing: datetime,
    lat: float,
    lon: float,
    mag: float,
    usgs_query_url: str,
    timeout: int,
) -> dict[str, Any] | None:
    origin_utc = origin_beijing - timedelta(hours=8)
    start_utc = (origin_utc - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S")
    end_utc = (origin_utc + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S")
    params = {
        "format": "geojson",
        "starttime": start_utc,
        "endtime": end_utc,
        "minmagnitude": f"{max(3.5, float(mag) - 1.5):.1f}",
        "minlatitude": f"{max(-90.0, float(lat) - 2.5):.2f}",
        "maxlatitude": f"{min(90.0, float(lat) + 2.5):.2f}",
        "minlongitude": f"{max(-180.0, float(lon) - 2.5):.2f}",
        "maxlongitude": f"{min(180.0, float(lon) + 2.5):.2f}",
    }
    resp = requests.get(
        usgs_query_url,
        params=params,
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    resp.raise_for_status()
    features = resp.json().get("features") or []
    best: tuple[float, dict[str, Any]] | None = None
    for feat in features:
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        props = feat.get("properties") or {}
        t_ms = props.get("time")
        if len(coords) < 2 or t_ms is None:
            continue
        dist_km = haversine_km(lat, lon, float(coords[1]), float(coords[0]))
        dt_min = abs((utc_ms_to_beijing(t_ms) - origin_beijing).total_seconds()) / 60.0
        if dist_km <= 150.0 and dt_min <= 15.0:
            score = dist_km + dt_min * 5.0
            if best is None or score < best[0]:
                best = (score, feat)
    return best[1] if best else None


def sync_usgs_shakemap(
    event_dir: Path,
    origin_time_str: str,
    lat: float,
    lon: float,
    mag: float,
    usgs_query_url: str = USGS_QUERY_URL,
    now: datetime | None = None,
    timeout: int = 20,
) -> tuple[bool, str]:
    """查询 USGS 对应地震的 ShakeMap 产品，若有新版则下载至 event_dir/data/shakemap/。

    返回 (has_update, message)。
    """
    current_dt = now or now_beijing()
    try:
        origin_bj = parse_beijing_time(origin_time_str)
    except ValueError:
        return False, f"无法解析发震时间: {origin_time_str}"

    try:
        feat = _find_matching_usgs_feature(origin_bj, lat, lon, mag, usgs_query_url, timeout)
    except Exception as exc:
        return False, f"USGS 查询失败: {exc.__class__.__name__}"

    if feat is None:
        return False, "USGS 暂未收录该地震（小震或尚未发布）"

    usgs_id = str(feat.get("id") or "")
    detail_url = str((feat.get("properties") or {}).get("detail") or "")
    if not detail_url:
        return False, f"USGS {usgs_id} 缺少 detail 链接"

    try:
        detail = requests.get(detail_url, headers={"User-Agent": USER_AGENT}, timeout=timeout).json()
    except Exception as exc:
        return False, f"USGS 详情拉取失败: {exc.__class__.__name__}"

    products = ((detail.get("properties") or {}).get("products") or {}).get("shakemap") or []
    if not products:
        return False, f"USGS {usgs_id} 暂未发布 ShakeMap 产品"

    sm = products[0]
    update_ms = int(sm.get("updateTime") or 0)
    sm_dir = event_dir / "data" / "shakemap"
    meta_path = sm_dir / "shakemap_meta.json"
    if meta_path.is_file():
        try:
            old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if int(old_meta.get("product_update_ms") or 0) >= update_ms and old_meta.get("downloaded_files"):
                return False, f"USGS {usgs_id} ShakeMap 已是最新版本（v{old_meta.get('shakemap_version', '?')}）"
        except ValueError:
            pass

    contents = sm.get("contents") or {}
    sm_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[str] = []
    for remote_key, local_name in SHAKEMAP_TARGET_FILES.items():
        item = contents.get(remote_key)
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        length = int(item.get("length") or 0)
        if not url or (length and length > MAX_SHAKEMAP_FILE_BYTES):
            continue
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
            resp.raise_for_status()
            (sm_dir / local_name).write_bytes(resp.content)
            downloaded.append(local_name)
        except Exception:
            continue

    if not downloaded:
        return False, f"USGS {usgs_id} ShakeMap 文件下载失败"

    max_mmi: Any = None
    sm_version: Any = (sm.get("properties") or {}).get("version") or ""
    info_file = sm_dir / "info.json"
    if info_file.is_file():
        try:
            info_data = json.loads(info_file.read_text(encoding="utf-8"))
            all_params = info_data.get("allgroundmotions") or info_data.get("output", {}).get("ground_motions") or {}
            mmi_block = all_params.get("MMI") or {}
            max_mmi = mmi_block.get("max")
            if not sm_version:
                sm_version = (info_data.get("processing") or {}).get("shakemap_versions", {}).get("map_version", "")
        except Exception:
            pass

    meta_payload = {
        "usgs_id": usgs_id,
        "product_update_ms": update_ms,
        "product_update_beijing": format_dt(utc_ms_to_beijing(update_ms)) if update_ms else "",
        "shakemap_version": sm_version,
        "max_mmi": max_mmi,
        "synced_at": format_dt(current_dt),
        "downloaded_files": downloaded,
    }
    meta_path.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return True, f"USGS {usgs_id} ShakeMap 已同步（{len(downloaded)} 文件，maxMMI={max_mmi}）"
