# -*- coding: utf-8 -*-
"""高德驾车 v5 单轮采集引擎（完全兼容原 21 列 CSV，零额外配额扩展备选路线与路径指纹/改道识别）。"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from app.timeutil import now_beijing

AMAP_URL = "https://restapi.amap.com/v5/direction/driving"
DEFAULT_SHOW_FIELDS = "cost,tmcs,polyline"
DEFAULT_ALTERNATIVE_ROUTE = 3
REQUEST_TIMEOUT = 25
MAX_RETRIES = 3
RETRY_BACKOFF_S = 1.5
RETRYABLE_INFOCODES = {"10021"}

# 前 21 列与原会宁/那曲 SOP 100% 一致；后 13 列为零额外配额高精度分析指标
OUTPUT_COLUMNS = [
    "start_region",
    "end_region",
    "get_dis",
    "get_tm",
    "speed_kmh",
    "status",
    "source",
    "query_time",
    "od_id",
    "layer",
    "tolls",
    "toll_distance",
    "traffic_lights",
    "tmc_smooth_m",
    "tmc_slow_m",
    "tmc_jam_m",
    "tmc_severe_jam_m",
    "tmc_unknown_m",
    "tmc_segment_count",
    "tmc_congestion_ratio",
    "polyline_points",
    # --- 零额外配额高精度扩展列 ---
    "restriction",
    "paths_count",
    "alt1_dis",
    "alt1_tm",
    "alt2_dis",
    "alt2_tm",
    "detour_time_ratio",
    "highway_distance_m",
    "highway_ratio",
    "tmc_unknown_ratio",
    "major_roads",
    "route_hash",
    "route_switched",
]

MAJOR_ROAD_PATTERN = re.compile(r"(高速|国道|省道|快速路|环路|环线|大桥|隧道|^[GSX]\d+)")


@dataclass
class RoundResult:
    csv_path: Path
    geojson_paths: list[Path]
    ok_count: int
    fail_count: int
    total_count: int
    api_calls_ok: int
    api_calls_fail: int
    failure_summary: str | None
    switched_count: int = 0


def normalize_show_fields(raw: str) -> tuple[str, set[str]]:
    items: list[str] = []
    seen: set[str] = set()
    for part in str(raw or "").split(","):
        field = part.strip().lower()
        if field and field not in seen:
            items.append(field)
            seen.add(field)
    if "cost" not in seen:
        items.insert(0, "cost")
        seen.add("cost")
    return ",".join(items), seen


def _to_int_or_none(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _parse_polyline_str(raw: Any) -> list[list[float]]:
    if not raw:
        return []
    coords: list[list[float]] = []
    for pair in str(raw).split(";"):
        pair = pair.strip()
        if not pair or "," not in pair:
            continue
        lon_str, lat_str = pair.split(",", 1)
        try:
            pt = [float(lon_str), float(lat_str)]
        except ValueError:
            continue
        if not coords or coords[-1] != pt:
            coords.append(pt)
    return coords


def _append_coords(target: list[list[float]], segment: list[list[float]]) -> None:
    if not segment:
        return
    if target and target[-1] == segment[0]:
        target.extend(segment[1:])
    else:
        target.extend(segment)


def _speed_kmh(distance_m: int | None, duration_s: int | None) -> str:
    if not distance_m or not duration_s:
        return ""
    return f"{distance_m / duration_s * 3.6:.2f}"


def _normalize_road_label(road_name: str) -> str:
    text = str(road_name or "").strip()
    for suffix in ("入口", "出口", "匝道", "辅路", "连接线"):
        if text.endswith(suffix) and len(text) > len(suffix) + 1:
            text = text[: -len(suffix)]
    return text


def _empty_extras() -> dict[str, Any]:
    return {
        "tolls": "",
        "toll_distance": "",
        "traffic_lights": "",
        "tmc_smooth_m": "",
        "tmc_slow_m": "",
        "tmc_jam_m": "",
        "tmc_severe_jam_m": "",
        "tmc_unknown_m": "",
        "tmc_segment_count": "",
        "tmc_congestion_ratio": "",
        "polyline_points": "",
        "restriction": "",
        "paths_count": "",
        "alt1_dis": "",
        "alt1_tm": "",
        "alt2_dis": "",
        "alt2_tm": "",
        "detour_time_ratio": "",
        "highway_distance_m": "",
        "highway_ratio": "",
        "tmc_unknown_ratio": "",
        "major_roads": "",
        "route_hash": "",
        "route_coords": [],
        "tmc_segments": [],
    }


def _extract_route_extras(
    paths: list[dict[str, Any]],
    fields: set[str],
    distance_m: int,
    duration_s: int,
) -> dict[str, Any]:
    extras = _empty_extras()
    path0 = paths[0]
    cost = path0.get("cost") or {}
    tolls = _to_int_or_none(cost.get("tolls"))
    toll_distance = _to_int_or_none(cost.get("toll_distance"))
    traffic_lights = _to_int_or_none(cost.get("traffic_lights"))
    if tolls is not None:
        extras["tolls"] = tolls
    if toll_distance is not None:
        extras["toll_distance"] = toll_distance
    if traffic_lights is not None:
        extras["traffic_lights"] = traffic_lights

    restr = _to_int_or_none(path0.get("restriction"))
    extras["restriction"] = "" if restr is None else restr
    extras["paths_count"] = len(paths)

    # 备选路线（path[1], path[2]）冗余指标
    if len(paths) >= 2:
        alt1_dis = _to_int_or_none(paths[1].get("distance"))
        alt1_tm = _to_int_or_none((paths[1].get("cost") or {}).get("duration"))
        if alt1_dis is not None:
            extras["alt1_dis"] = alt1_dis
        if alt1_tm is not None:
            extras["alt1_tm"] = alt1_tm
            if duration_s > 0:
                extras["detour_time_ratio"] = f"{alt1_tm / duration_s:.4f}"
    if len(paths) >= 3:
        alt2_dis = _to_int_or_none(paths[2].get("distance"))
        alt2_tm = _to_int_or_none((paths[2].get("cost") or {}).get("duration"))
        if alt2_dis is not None:
            extras["alt2_dis"] = alt2_dis
        if alt2_tm is not None:
            extras["alt2_tm"] = alt2_tm

    steps = path0.get("steps") or []
    route_coords: list[list[float]] = []
    tmc_segments: list[dict[str, Any]] = []
    tmc_buckets = {"畅通": 0, "缓行": 0, "拥堵": 0, "严重拥堵": 0, "未知": 0}
    tmc_count = 0

    highway_m = 0
    major_roads_seq: list[str] = []
    all_roads_seq: list[str] = []

    for step_idx, step in enumerate(steps):
        raw_road = str(step.get("road_name") or "").strip()
        step_dist = _to_int_or_none(step.get("step_distance")) or 0
        if raw_road:
            norm_road = _normalize_road_label(raw_road)
            if not all_roads_seq or all_roads_seq[-1] != norm_road:
                all_roads_seq.append(norm_road)
            if "高速" in norm_road:
                highway_m += step_dist
            if MAJOR_ROAD_PATTERN.search(norm_road):
                if norm_road not in major_roads_seq:
                    major_roads_seq.append(norm_road)

        if "polyline" in fields:
            _append_coords(route_coords, _parse_polyline_str(step.get("polyline")))
        if "tmcs" in fields:
            for tmc_idx, tmc in enumerate(step.get("tmcs") or []):
                status_text = str(tmc.get("tmc_status") or "未知").strip() or "未知"
                dist_m = _to_int_or_none(tmc.get("tmc_distance")) or 0
                bucket_key = status_text if status_text in tmc_buckets else "未知"
                tmc_buckets[bucket_key] += dist_m
                tmc_count += 1
                seg_coords = _parse_polyline_str(tmc.get("tmc_polyline"))
                if len(seg_coords) >= 2:
                    tmc_segments.append(
                        {
                            "step_index": step_idx,
                            "tmc_index": tmc_idx,
                            "road_name": raw_road,
                            "tmc_status": status_text,
                            "tmc_distance": dist_m,
                            "coords": seg_coords,
                        }
                    )

    extras["highway_distance_m"] = highway_m
    extras["highway_ratio"] = f"{highway_m / distance_m:.4f}" if distance_m > 0 else ""

    # 优先使用干线序列生成稳定路径指纹（过滤微小的城市支路抖动），若无干线则退回全部道路序列
    fingerprint_source = major_roads_seq if major_roads_seq else all_roads_seq
    extras["major_roads"] = "|".join(major_roads_seq[:12])
    if fingerprint_source:
        extras["route_hash"] = hashlib.sha1("|".join(fingerprint_source).encode("utf-8")).hexdigest()[:12]

    if "polyline" in fields:
        extras["polyline_points"] = len(route_coords)
        extras["route_coords"] = route_coords

    if "tmcs" in fields:
        extras["tmc_smooth_m"] = tmc_buckets["畅通"]
        extras["tmc_slow_m"] = tmc_buckets["缓行"]
        extras["tmc_jam_m"] = tmc_buckets["拥堵"]
        extras["tmc_severe_jam_m"] = tmc_buckets["严重拥堵"]
        extras["tmc_unknown_m"] = tmc_buckets["未知"]
        extras["tmc_segment_count"] = tmc_count
        total_tmc_m = sum(tmc_buckets.values())
        congested_m = tmc_buckets["缓行"] + tmc_buckets["拥堵"] + tmc_buckets["严重拥堵"]
        extras["tmc_congestion_ratio"] = f"{congested_m / total_tmc_m:.4f}" if total_tmc_m > 0 else ""
        extras["tmc_unknown_ratio"] = f"{tmc_buckets['未知'] / total_tmc_m:.4f}" if total_tmc_m > 0 else ""
        extras["tmc_segments"] = tmc_segments

    return extras


def build_amap_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    return session


def fetch_amap_od(
    lat_o: float,
    lon_o: float,
    lat_d: float,
    lon_d: float,
    api_key: str,
    show_fields: str = DEFAULT_SHOW_FIELDS,
    alternative_route: int = DEFAULT_ALTERNATIVE_ROUTE,
    session: requests.Session | None = None,
    max_retries: int = MAX_RETRIES,
    retry_backoff_s: float = RETRY_BACKOFF_S,
) -> tuple[int | None, int | None, str, dict[str, Any], int, int]:
    """返回 (distance_m, duration_s, status, extras, calls_ok, calls_fail)。"""
    show_fields_str, fields = normalize_show_fields(show_fields)
    params = {
        "origin": f"{lon_o},{lat_o}",
        "destination": f"{lon_d},{lat_d}",
        "strategy": "32",
        "show_fields": show_fields_str,
        "key": api_key,
    }
    if alternative_route and int(alternative_route) in (1, 2, 3):
        params["alternative_route"] = str(int(alternative_route))

    attempts = max(1, int(max_retries))
    own_session = session is None
    active_session = build_amap_session() if own_session else session
    data: dict[str, Any] | None = None
    calls_ok = 0
    calls_fail = 0
    try:
        for attempt in range(1, attempts + 1):
            try:
                response = active_session.get(AMAP_URL, params=params, timeout=REQUEST_TIMEOUT)
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as exc:
                calls_fail += 1
                if attempt < attempts:
                    time.sleep(retry_backoff_s * attempt)
                    continue
                return None, None, f"HTTP_ERROR:{exc.__class__.__name__}", _empty_extras(), calls_ok, calls_fail
            except ValueError:
                calls_fail += 1
                if attempt < attempts:
                    time.sleep(retry_backoff_s * attempt)
                    continue
                return None, None, "INVALID_JSON", _empty_extras(), calls_ok, calls_fail

            info = str(data.get("info", ""))
            infocode = str(data.get("infocode", ""))
            if str(data.get("status")) != "1":
                calls_fail += 1
                if infocode in RETRYABLE_INFOCODES and attempt < attempts:
                    time.sleep(retry_backoff_s * attempt)
                    continue
                return None, None, infocode or info or "AMAP_FAIL", _empty_extras(), calls_ok, calls_fail
            calls_ok += 1
            break
    finally:
        if own_session:
            active_session.close()

    assert data is not None
    paths = (data.get("route") or {}).get("paths") or []
    if not paths:
        return None, None, "NO_ROUTE", _empty_extras(), calls_ok, calls_fail

    path0 = paths[0]
    try:
        distance_m = int(float(path0["distance"]))
        duration_s = int(float((path0.get("cost") or {})["duration"]))
    except (KeyError, TypeError, ValueError):
        return None, None, "PARSE_ERROR", _empty_extras(), calls_ok, calls_fail

    extras = _extract_route_extras(paths, fields, distance_m, duration_s)
    return distance_m, duration_s, "OK", extras, calls_ok, calls_fail


def _load_previous_route_hashes(event_dir: Path) -> dict[str, str]:
    """读取上一轮 CSV 快照中每条 OD 的 route_hash，用于自动判定本轮是否发生改道。"""
    amap_dir = event_dir / "data" / "amap"
    if not amap_dir.is_dir():
        return {}
    csvs = sorted(amap_dir.glob("*.csv"))
    if not csvs:
        return {}
    try:
        prev = pd.read_csv(csvs[-1], dtype=str)
    except Exception:
        return {}
    if "od_id" not in prev.columns or "route_hash" not in prev.columns:
        return {}
    mapping: dict[str, str] = {}
    for _, row in prev.iterrows():
        od_id = str(row.get("od_id") or "").strip()
        rhash = str(row.get("route_hash") or "").strip()
        if od_id and rhash and rhash.lower() != "nan":
            mapping[od_id] = rhash
    return mapping


def snapshot_stem(now: datetime, tag: str) -> str:
    stamp = str(now).replace(" ", "-").replace(":", "-")
    return f"1-1{stamp}-{tag}"


def _write_geojson_snapshots(
    event_dir: Path,
    bundle: dict[str, list[dict[str, Any]]],
    now: datetime,
    tag: str,
    geojson_mode: str,
) -> list[Path]:
    if geojson_mode == "none":
        return []
    written: list[Path] = []
    out_dir = event_dir / "data" / "amap_geojson"
    stem = snapshot_stem(now, tag)
    generated_at = now.isoformat(timespec="seconds")

    for kind in ("polyline", "tmcs"):
        features = bundle.get(kind) or []
        if not features:
            continue
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "type": "FeatureCollection",
            "name": f"{tag}-{kind}",
            "coord_sys": "GCJ-02",
            "generated_at": generated_at,
            "features": features,
        }
        raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if geojson_mode == "gzip":
            out_path = out_dir / f"{stem}-{kind}.geojson.gz"
            with gzip.open(out_path, "wb", compresslevel=6) as gz:
                gz.write(raw_bytes)
        else:
            out_path = out_dir / f"{stem}-{kind}.geojson"
            out_path.write_bytes(raw_bytes)
        written.append(out_path)
    return written


def summarize_failures(df: pd.DataFrame, tag: str) -> tuple[int, str | None]:
    bad = df[df["status"].astype(str) != "OK"]
    if bad.empty:
        return 0, None
    counts = bad["status"].astype(str).value_counts().to_dict()
    code_summary = "，".join(f"{k}×{v}" for k, v in counts.items())
    lines = [f"{tag} {len(bad)}/{len(df)} 条失败（{code_summary}）："]
    for _, row in bad.head(8).iterrows():
        lines.append(
            f"  {row['od_id']} {row['start_region']} -> {row['end_region']}: {row['status']}"
        )
    if len(bad) > 8:
        lines.append(f"  … 另有 {len(bad) - 8} 条")
    return int(len(bad)), "\n".join(lines)


def collect_event_round(
    event_dir: Path,
    tag: str,
    api_key: str,
    delay_s: float = 0.4,
    show_fields: str = DEFAULT_SHOW_FIELDS,
    geojson_mode: str = "gzip",
    alternative_route: int = DEFAULT_ALTERNATIVE_ROUTE,
    limit: int = 0,
    verbose: bool = False,
) -> RoundResult:
    """对单个事件目录执行一轮完整高德采集并写入 CSV + GeoJSON。"""
    od_path = event_dir / "od" / "od.csv"
    od_df = pd.read_csv(od_path)
    if limit > 0:
        od_df = od_df.head(limit)

    prev_hashes = _load_previous_route_hashes(event_dir)
    now = now_beijing()
    show_fields_str, _ = normalize_show_fields(show_fields)
    rows: list[dict[str, Any]] = []
    polyline_features: list[dict[str, Any]] = []
    tmc_features: list[dict[str, Any]] = []
    total_calls_ok = 0
    total_calls_fail = 0
    switched_count = 0

    with build_amap_session() as session:
        for _, od in od_df.iterrows():
            query_time = now_beijing().isoformat(timespec="seconds")
            distance_m, duration_s, status, extras, c_ok, c_fail = fetch_amap_od(
                float(od["lat_start"]),
                float(od["long_start"]),
                float(od["lat_end"]),
                float(od["long_end"]),
                api_key,
                show_fields=show_fields_str,
                alternative_route=alternative_route,
                session=session,
            )
            total_calls_ok += c_ok
            total_calls_fail += c_fail

            od_id = str(od["od_id"])
            cur_hash = str(extras["route_hash"] or "")
            route_switched: Any = ""
            if status == "OK" and cur_hash and od_id in prev_hashes:
                is_switched = 1 if prev_hashes[od_id] != cur_hash else 0
                route_switched = is_switched
                switched_count += is_switched

            row = {
                "start_region": od["region_start"],
                "end_region": od["region_end"],
                "get_dis": "" if distance_m is None else int(distance_m),
                "get_tm": "" if duration_s is None else int(duration_s),
                "speed_kmh": _speed_kmh(distance_m, duration_s),
                "status": status,
                "source": "amap",
                "query_time": query_time,
                "od_id": od_id,
                "layer": od["layer"],
                "tolls": extras["tolls"],
                "toll_distance": extras["toll_distance"],
                "traffic_lights": extras["traffic_lights"],
                "tmc_smooth_m": extras["tmc_smooth_m"],
                "tmc_slow_m": extras["tmc_slow_m"],
                "tmc_jam_m": extras["tmc_jam_m"],
                "tmc_severe_jam_m": extras["tmc_severe_jam_m"],
                "tmc_unknown_m": extras["tmc_unknown_m"],
                "tmc_segment_count": extras["tmc_segment_count"],
                "tmc_congestion_ratio": extras["tmc_congestion_ratio"],
                "polyline_points": extras["polyline_points"],
                "restriction": extras["restriction"],
                "paths_count": extras["paths_count"],
                "alt1_dis": extras["alt1_dis"],
                "alt1_tm": extras["alt1_tm"],
                "alt2_dis": extras["alt2_dis"],
                "alt2_tm": extras["alt2_tm"],
                "detour_time_ratio": extras["detour_time_ratio"],
                "highway_distance_m": extras["highway_distance_m"],
                "highway_ratio": extras["highway_ratio"],
                "tmc_unknown_ratio": extras["tmc_unknown_ratio"],
                "major_roads": extras["major_roads"],
                "route_hash": cur_hash,
                "route_switched": route_switched,
            }
            rows.append(row)

            route_coords = extras["route_coords"]
            if status == "OK" and len(route_coords) >= 2:
                polyline_features.append(
                    {
                        "type": "Feature",
                        "geometry": {"type": "LineString", "coordinates": route_coords},
                        "properties": {
                            "od_id": od_id,
                            "layer": str(od["layer"]),
                            "start_region": str(od["region_start"]),
                            "end_region": str(od["region_end"]),
                            "query_time": query_time,
                            "get_dis": distance_m,
                            "get_tm": duration_s,
                            "speed_kmh": row["speed_kmh"],
                            "tolls": row["tolls"],
                            "toll_distance": row["toll_distance"],
                            "traffic_lights": row["traffic_lights"],
                            "tmc_smooth_m": row["tmc_smooth_m"],
                            "tmc_slow_m": row["tmc_slow_m"],
                            "tmc_jam_m": row["tmc_jam_m"],
                            "tmc_severe_jam_m": row["tmc_severe_jam_m"],
                            "tmc_unknown_m": row["tmc_unknown_m"],
                            "tmc_congestion_ratio": row["tmc_congestion_ratio"],
                            "tmc_unknown_ratio": row["tmc_unknown_ratio"],
                            "restriction": row["restriction"],
                            "paths_count": row["paths_count"],
                            "detour_time_ratio": row["detour_time_ratio"],
                            "highway_ratio": row["highway_ratio"],
                            "major_roads": row["major_roads"],
                            "route_hash": cur_hash,
                            "route_switched": route_switched,
                            "point_count": len(route_coords),
                            "coord_sys": "GCJ-02",
                        },
                    }
                )

            if status == "OK":
                for seg in extras["tmc_segments"]:
                    tmc_features.append(
                        {
                            "type": "Feature",
                            "geometry": {"type": "LineString", "coordinates": seg["coords"]},
                            "properties": {
                                "od_id": od_id,
                                "layer": str(od["layer"]),
                                "start_region": str(od["region_start"]),
                                "end_region": str(od["region_end"]),
                                "query_time": query_time,
                                "step_index": seg["step_index"],
                                "tmc_index": seg["tmc_index"],
                                "road_name": seg["road_name"],
                                "tmc_status": seg["tmc_status"],
                                "tmc_distance": seg["tmc_distance"],
                                "coord_sys": "GCJ-02",
                            },
                        }
                    )

            if verbose:
                print(
                    f"[amap:{tag}] {od_id} {od['region_start']} -> {od['region_end']}: "
                    f"{status} dis={distance_m} tm={duration_s} "
                    f"alts={row['paths_count']} hwy={row['highway_ratio']} "
                    f"hash={cur_hash} sw={route_switched}",
                    flush=True,
                )

            if delay_s > 0:
                time.sleep(delay_s)

    df = pd.DataFrame(rows, columns=OUTPUT_COLUMNS)
    out_dir = event_dir / "data" / "amap"
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"{snapshot_stem(now, tag)}.csv"
    df.to_csv(csv_path, index=False, encoding="utf_8_sig")

    geojson_paths = _write_geojson_snapshots(
        event_dir,
        {"polyline": polyline_features, "tmcs": tmc_features},
        now,
        tag,
        geojson_mode=geojson_mode,
    )
    ok_count = int((df["status"].astype(str) == "OK").sum())
    fail_count, failure_summary = summarize_failures(df, tag)
    return RoundResult(
        csv_path=csv_path,
        geojson_paths=geojson_paths,
        ok_count=ok_count,
        fail_count=fail_count,
        total_count=int(len(df)),
        api_calls_ok=total_calls_ok,
        api_calls_fail=total_calls_fail,
        failure_summary=failure_summary,
        switched_count=switched_count,
    )
