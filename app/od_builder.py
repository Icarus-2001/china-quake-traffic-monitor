# -*- coding: utf-8 -*-
"""震中周边县域自动选点、三层 OD 网络构建与事件目录生成（完全兼容会宁/那曲 SOP）。"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from app.config import Settings
from app.map_renderer import write_od_map
from app.quake_sources import QuakeEvent
from app.timeutil import haversine_km

DISTRICT_URL = "https://restapi.amap.com/v3/config/district"
CORE_RADIUS_KM = 150.0
SECOND_NEIGHBOR_KM = 150.0
CORE_MAX = 6
CORE_MIN = 3
EXCLUDED_HMT_PROVINCES = {"台湾省", "香港特别行政区", "澳门特别行政区"}


def _is_county_name(name: str) -> bool:
    if name in {"市辖区", "县"}:
        return False
    if name.endswith(("街道", "镇", "乡", "苏木", "农场")):
        return False
    return name.endswith(("县", "区", "旗", "市", "林区"))


def _district_query(keywords: str, subdistrict: int, api_key: str) -> dict[str, Any]:
    session = requests.Session()
    session.trust_env = False
    try:
        resp = session.get(
            DISTRICT_URL,
            params={
                "keywords": keywords,
                "subdistrict": subdistrict,
                "extensions": "base",
                "key": api_key,
            },
            timeout=40,
        )
        resp.raise_for_status()
        data = resp.json()
    finally:
        session.close()
    if str(data.get("status")) != "1":
        raise RuntimeError(f"高德行政区查询失败 {keywords}: {data.get('infocode')} {data.get('info')}")
    return data


def _parse_center(center: str) -> tuple[float, float]:
    lon_text, lat_text = str(center).split(",")
    return float(lat_text), float(lon_text)


def _rows_from_province(province: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    province_name = str(province["name"])
    for city in province.get("districts") or []:
        children = [item for item in (city.get("districts") or []) if _is_county_name(str(item.get("name", "")))]
        if children:
            for item in children:
                lat, lon = _parse_center(item["center"])
                rows.append(
                    {
                        "adcode": str(item["adcode"]),
                        "name": str(item["name"]),
                        "lat": lat,
                        "lon": lon,
                        "province": province_name,
                        "prefecture": str(city["name"]),
                    }
                )
            continue
        if _is_county_name(str(city.get("name", ""))):
            lat, lon = _parse_center(city["center"])
            rows.append(
                {
                    "adcode": str(city["adcode"]),
                    "name": str(city["name"]),
                    "lat": lat,
                    "lon": lon,
                    "province": province_name,
                    "prefecture": province_name,
                }
            )
    return rows


def refresh_gazetteer(gazetteer_path: Path, api_key: str) -> pd.DataFrame:
    country = _district_query("中国", 1, api_key)
    provinces = country["districts"][0]["districts"]
    rows: list[dict[str, Any]] = []
    for idx, province in enumerate(provinces):
        if idx:
            time.sleep(0.4)
        detail = _district_query(province["name"], 2, api_key)
        rows.extend(_rows_from_province(detail["districts"][0]))
    frame = pd.DataFrame(rows).drop_duplicates(subset=["adcode"])
    gazetteer_path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(gazetteer_path, index=False, encoding="utf_8_sig")
    return frame


def load_gazetteer(gazetteer_path: Path, include_taiwan: bool = False) -> pd.DataFrame:
    if not gazetteer_path.is_file():
        raise FileNotFoundError(f"缺少全国县级底表: {gazetteer_path}")
    df = pd.read_csv(gazetteer_path, dtype={"adcode": str})
    if not include_taiwan:
        df = df[~df["province"].isin(EXCLUDED_HMT_PROVINCES)].reset_index(drop=True)
    return df


def short_name(name: str) -> str:
    for suffix in ("自治县", "自治旗", "林区", "县", "区", "旗", "市"):
        if name.endswith(suffix) and len(name) - len(suffix) >= 2:
            return name[: -len(suffix)]
    return name


def extract_place_name(location: str, fallback: str = "地震") -> str:
    """从 CEIC 参考地名（如 '甘肃白银市会宁县'、'青海海西州直辖区'）提取简洁地名标签。"""
    text = str(location or "").strip()
    if not text:
        return fallback
    # 若为英文地名（例如 USGS 兜底），优先用最近县城简称
    if all(ord(ch) < 128 for ch in text):
        return fallback

    # 匹配最末端的县/市/区/旗名称
    m = re.search(r"([\u4e00-\u9fff]{2,8}?)(?:自治县|自治旗|林区|县|区|旗|市)$", text)
    if m:
        candidate = m.group(1)
        # 若前面连着市/州/地区/省，截取最后一级地名
        for sep in ("市", "州", "地区", "盟", "省", "自治区"):
            if sep in candidate:
                tail = candidate.rsplit(sep, 1)[-1]
                if len(tail) >= 2:
                    candidate = tail
        if candidate and candidate not in {"直辖", "市辖"}:
            return candidate
        # 处理如“青海海西州直辖区” -> 取州名“海西”
        m_pref = re.search(r"([\u4e00-\u9fff]{2,5}?)(?:州|市|地区|盟)(?:直辖|市辖)?区?$", text)
        if m_pref:
            cand2 = m_pref.group(1)
            for prov in (
                "新疆", "西藏", "青海", "甘肃", "四川", "云南", "内蒙古", "宁夏", "广西",
                "河北", "山西", "辽宁", "吉林", "黑龙江", "江苏", "浙江", "安徽", "福建",
                "江西", "山东", "河南", "湖北", "湖南", "广东", "海南", "贵州", "陕西",
            ):
                if cand2.startswith(prov) and len(cand2) - len(prov) >= 2:
                    cand2 = cand2[len(prov):]
            return cand2

    cleaned = "".join(ch for ch in text if ch not in '<>:"/\\|?* ').strip()
    return cleaned[-6:] if len(cleaned) > 6 else (cleaned or fallback)


def safe_folder_name(name: str) -> str:
    stripped = "".join(ch for ch in name.strip() if ch not in '<>:"/\\|?*').strip()
    return stripped or "地震"


def select_counties(gazetteer: pd.DataFrame, lat: float, lon: float, count: int) -> pd.DataFrame:
    frame = gazetteer.copy()
    frame["dist_km"] = [
        haversine_km(lat, lon, float(row.lat), float(row.lon)) for row in frame.itertuples(index=False)
    ]
    chosen = frame.nsmallest(count, "dist_km").reset_index(drop=True)
    shorts = [short_name(str(name)) for name in chosen["name"]]
    seen: dict[str, int] = {}
    for label in shorts:
        seen[label] = seen.get(label, 0) + 1
    labels = [
        label if seen[label] == 1 else f"{prefecture}{label}"
        for label, prefecture in zip(shorts, chosen["prefecture"])
    ]
    if len(labels) != len(set(labels)):
        labels = [
            f"{label}{adcode}" if labels.count(label) > 1 else label
            for label, adcode in zip(labels, chosen["adcode"])
        ]
    chosen["label"] = labels
    return chosen


def choose_hub(counties: pd.DataFrame, place_name: str, full_location: str = "") -> str:
    """枢纽优先匹配震中地名对应的县级单位；匹配不到时取距震中最近的县。"""
    named = []
    for row in counties.itertuples(index=False):
        if place_name and (
            place_name == row.label
            or place_name == row.name
            or place_name in str(row.name)
            or (full_location and str(row.name) in full_location)
        ):
            named.append(row)
    if named:
        named.sort(
            key=lambda row: (
                0 if (row.label == place_name or row.name == place_name) else 1,
                float(row.dist_km),
                len(str(row.name)),
            )
        )
        return str(named[0].adcode)
    return str(counties.nsmallest(1, "dist_km").iloc[0]["adcode"])


def build_od(counties: pd.DataFrame, hub_adcode: str, max_directed: int = 150) -> pd.DataFrame:
    records = counties.to_dict(orient="records")
    by_id = {str(row["adcode"]): row for row in records}
    hub = by_id[str(hub_adcode)]

    within = [row for row in records if float(row["dist_km"]) <= CORE_RADIUS_KM]
    within.sort(key=lambda row: float(row["dist_km"]))
    if len(within) < CORE_MIN:
        core_rows = sorted(records, key=lambda row: float(row["dist_km"]))[:CORE_MIN]
    else:
        core_rows = within[:CORE_MAX]
    core_ids = {str(row["adcode"]) for row in core_rows}
    core_ids.add(str(hub["adcode"]))

    directed: dict[tuple[str, str], tuple[str, str]] = {}

    def add_pair(origin: str, dest: str, layer: str, corridor: str) -> None:
        directed[(origin, dest)] = (layer, corridor)

    core_list = [str(row["adcode"]) for row in records if str(row["adcode"]) in core_ids]
    for origin in core_list:
        for dest in core_list:
            if origin != dest:
                add_pair(origin, dest, "layer1", "core")

    layer2: list[tuple[float, str, str]] = []
    ids = [str(row["adcode"]) for row in records]
    for origin in ids:
        others = sorted(
            (
                (
                    haversine_km(
                        float(by_id[origin]["lat"]),
                        float(by_id[origin]["lon"]),
                        float(by_id[dest]["lat"]),
                        float(by_id[dest]["lon"]),
                    ),
                    dest,
                )
                for dest in ids
                if dest != origin
            ),
            key=lambda item: item[0],
        )
        chosen_neighbors = [others[0]]
        if len(others) > 1 and others[1][0] < SECOND_NEIGHBOR_KM:
            chosen_neighbors.append(others[1])
        for distance_km, dest in chosen_neighbors:
            left, right = sorted((origin, dest))
            if left in core_ids and right in core_ids:
                continue
            layer2.append((distance_km, left, right))

    unique_layer2: dict[tuple[str, str], float] = {}
    for distance_km, left, right in layer2:
        unique_layer2[(left, right)] = min(distance_km, unique_layer2.get((left, right), distance_km))

    def directed_count(layer2_edges: dict[tuple[str, str], float]) -> int:
        count = sum(1 for layer, _corridor in directed.values() if layer == "layer1")
        linked = {key for key, (layer, _corridor) in directed.items() if layer == "layer1"}
        for left, right in layer2_edges:
            linked.add((left, right))
            linked.add((right, left))
        count += 2 * len(layer2_edges)
        hub_id = str(hub["adcode"])
        for row in records:
            rid = str(row["adcode"])
            if rid == hub_id:
                continue
            if (rid, hub_id) not in linked:
                count += 2
        return count

    ordered = sorted(unique_layer2.items(), key=lambda item: item[1], reverse=True)
    kept = dict(unique_layer2)
    for (left, right), _distance in ordered:
        if directed_count(kept) <= max_directed:
            break
        del kept[(left, right)]

    for left, right in kept:
        add_pair(left, right, "layer2", "neighbor")
        add_pair(right, left, "layer2", "neighbor")

    hub_id = str(hub["adcode"])
    for row in records:
        node_id = str(row["adcode"])
        if node_id == hub_id:
            continue
        if (node_id, hub_id) not in directed:
            add_pair(node_id, hub_id, "layer3", "inbound")
        if (hub_id, node_id) not in directed:
            add_pair(hub_id, node_id, "layer3", "outbound")

    rows = []
    counters = {"layer1": 0, "layer2": 0, "layer3": 0}
    for (origin, dest), (layer, corridor) in directed.items():
        counters[layer] += 1
        start = by_id[origin]
        end = by_id[dest]
        rows.append(
            {
                "layer": layer,
                "corridor": corridor,
                "region_start": start["label"],
                "lat_start": float(start["lat"]),
                "long_start": float(start["lon"]),
                "region_end": end["label"],
                "lat_end": float(end["lat"]),
                "long_end": float(end["lon"]),
                "_seq": counters[layer],
            }
        )
    frame = pd.DataFrame(rows)
    layer_rank = {"layer1": 1, "layer2": 2, "layer3": 3}
    frame["_rank"] = frame["layer"].map(layer_rank)
    frame = frame.sort_values(["_rank", "_seq"]).reset_index(drop=True)
    frame["od_id"] = [
        f"L{layer_rank[layer]}-{seq:02d}" for layer, seq in zip(frame["layer"], frame["_seq"])
    ]
    return frame[
        [
            "od_id",
            "layer",
            "corridor",
            "region_start",
            "lat_start",
            "long_start",
            "region_end",
            "lat_end",
            "long_end",
        ]
    ]


def validate_od(counties: pd.DataFrame, od: pd.DataFrame, max_directed: int = 150) -> None:
    pairs = list(zip(od["region_start"], od["region_end"]))
    if len(pairs) != len(set(pairs)):
        raise RuntimeError("OD 存在重复有向对")
    if len(od) > max_directed:
        raise RuntimeError(f"OD 数量 {len(od)} 超过上限 {max_directed}")
    if od.empty:
        raise RuntimeError("OD 为空")
    labels = set(counties["label"])
    unknown = (set(od["region_start"]) | set(od["region_end"])) - labels
    if unknown:
        raise RuntimeError(f"OD 点不在县表中: {unknown}")


# ---------------------------------------------------------------------------
# v2_hybrid 方案：layer0 震中乡镇圈 + layer1 核心5县全连通 + layer2 Gabriel 平面蜂窝网
# ---------------------------------------------------------------------------
def _to_local_xy_km(lat: float, lon: float, ref_lat: float, ref_lon: float) -> tuple[float, float]:
    cos_lat = math.cos(math.radians(ref_lat))
    return (lon - ref_lon) * 111.32 * cos_lat, (lat - ref_lat) * 110.574


def _segments_intersect(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> bool:
    def ccw(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float]) -> float:
        return (p3[1] - p1[1]) * (p2[0] - p1[0]) - (p2[1] - p1[1]) * (p3[0] - p1[0])

    d1 = ccw(a1, a2, b1)
    d2 = ccw(a1, a2, b2)
    d3 = ccw(b1, b2, a1)
    d4 = ccw(b1, b2, a2)
    return ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and ((d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0))


def compute_gabriel_edges(
    records: list[dict[str, Any]],
    ref_lat: float,
    ref_lon: float,
) -> tuple[list[tuple[float, str, str]], dict[str, tuple[float, float]]]:
    """计算标准 Gabriel 平面图（严格无交叉、包含最小生成树、消除星形重叠）。"""
    xy = {str(r["adcode"]): _to_local_xy_km(float(r["lat"]), float(r["lon"]), ref_lat, ref_lon) for r in records}
    ids = [str(r["adcode"]) for r in records]
    edges: list[tuple[float, str, str]] = []
    n = len(ids)
    for i in range(n):
        u = ids[i]
        ux, uy = xy[u]
        for j in range(i + 1, n):
            v = ids[j]
            vx, vy = xy[v]
            d2 = (ux - vx) ** 2 + (uy - vy) ** 2
            blocked = False
            for k in range(n):
                if k == i or k == j:
                    continue
                wx, wy = xy[ids[k]]
                if (ux - wx) ** 2 + (uy - wy) ** 2 + (vx - wx) ** 2 + (vy - wy) ** 2 < d2 - 1e-9:
                    blocked = True
                    break
            if not blocked:
                edges.append((math.sqrt(d2), u, v))
    edges.sort(key=lambda item: item[0])
    return edges, xy


def fetch_townships_for_counties(
    core_counties: pd.DataFrame,
    epic_lat: float,
    epic_lon: float,
    api_key: str,
    max_towns: int = 10,
) -> list[dict[str, Any]]:
    """调用高德行政区接口（仅 3 次查询）获取震中核心 3 县下辖乡镇中心坐标。失败时安全返回空列表。"""
    if not api_key:
        return []
    raw_towns: list[dict[str, Any]] = []
    core_coords = [(float(r.lat), float(r.lon)) for r in core_counties.itertuples(index=False)]
    for idx, row in enumerate(core_counties.itertuples(index=False)):
        if idx:
            time.sleep(0.35)
        try:
            data = _district_query(str(row.adcode), 1, api_key)
        except Exception:
            continue
        for dist in data.get("districts") or []:
            for sub in dist.get("districts") or []:
                center = str(sub.get("center") or "")
                if "," not in center:
                    continue
                try:
                    lat, lon = _parse_center(center)
                except ValueError:
                    continue
                tname = str(sub.get("name") or "").strip()
                if not tname:
                    continue
                raw_towns.append(
                    {
                        "adcode": f"T{row.adcode}_{idx}_{len(raw_towns)}",
                        "name": tname,
                        "label": tname,
                        "lat": lat,
                        "lon": lon,
                        "province": str(row.province),
                        "prefecture": str(row.prefecture),
                        "parent_adcode": str(row.adcode),
                        "parent_label": str(row.label),
                        "dist_km": haversine_km(epic_lat, epic_lon, lat, lon),
                        "node_role": "震中乡镇",
                    }
                )

    chosen: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for t in sorted(raw_towns, key=lambda item: float(item["dist_km"])):
        if t["label"] in seen_names:
            continue
        # 过滤掉与任意核心县城中心过近（<4km）的城关镇/街道
        if any(haversine_km(t["lat"], t["lon"], clat, clon) < 4.0 for clat, clon in core_coords):
            continue
        seen_names.add(t["label"])
        chosen.append(t)
        if len(chosen) >= max_towns:
            break
    return chosen


def build_od_v2_hybrid(
    counties: pd.DataFrame,
    hub_adcode: str,
    epic_lat: float,
    epic_lon: float,
    max_directed: int = 150,
    api_key: str = "",
    fetch_towns: bool = True,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """构建 v2_hybrid 方案（无远场对照组，全部配额投入震中乡镇 + 核心5县 + Gabriel 平面蜂窝网）。"""
    county_df = counties.copy()
    county_df["node_role"] = [
        "震区县" if str(ad) == str(hub_adcode) else "周边县城" for ad in county_df["adcode"]
    ]

    # 1. layer0：震中核心 3 县下辖最近 10 乡镇（最多 20 对）
    towns: list[dict[str, Any]] = []
    if fetch_towns and api_key and max_directed >= 60:
        towns = fetch_townships_for_counties(county_df.head(3), epic_lat, epic_lon, api_key, max_towns=10)
        # 避免乡镇名与县名冲突
        county_labels = set(county_df["label"].astype(str))
        for t in towns:
            if t["label"] in county_labels:
                t["label"] = f"{t['parent_label']}{t['label']}"

    all_nodes_df = (
        pd.concat([county_df, pd.DataFrame(towns)], ignore_index=True) if towns else county_df
    )
    records = all_nodes_df.to_dict(orient="records")
    by_id = {str(r["adcode"]): r for r in records}

    directed: dict[tuple[str, str], tuple[str, str]] = {}
    undirected_used: set[tuple[str, str]] = set()
    max_undirected = max_directed // 2

    def add_undirected(u: str, v: str, layer: str, corridor: str) -> bool:
        a, b = sorted((str(u), str(v)))
        if a == b or (a, b) in undirected_used or len(undirected_used) >= max_undirected:
            return False
        undirected_used.add((a, b))
        directed[(a, b)] = (layer, corridor)
        directed[(b, a)] = (layer, corridor)
        return True

    # 加入 layer0 乡镇 <-> 所属核心县城
    for t in towns:
        add_undirected(str(t["adcode"]), str(t["parent_adcode"]), "layer0", "epicenter_town")

    # 2. layer1：核心 5 县（必含枢纽县）两两双向全连通（5县=20对）
    county_records = county_df.to_dict(orient="records")
    core5 = [str(r["adcode"]) for r in sorted(county_records, key=lambda x: float(x["dist_km"]))[:5]]
    if str(hub_adcode) not in core5:
        core5 = [str(hub_adcode)] + core5[:4]
    for i, u in enumerate(core5):
        for v in core5[i + 1 :]:
            add_undirected(u, v, "layer1", "core_mesh")

    # 3. layer2：30 县 Gabriel 平面蜂窝邻接网（全部剩余额度优先给蜂窝网）
    gab_edges, xy = compute_gabriel_edges(county_records, epic_lat, epic_lon)
    mesh_segments: list[tuple[str, str]] = []
    for _d, u, v in gab_edges:
        if add_undirected(u, v, "layer2", "gabriel_mesh"):
            mesh_segments.append((u, v))
        elif tuple(sorted((u, v))) in undirected_used:
            mesh_segments.append((u, v))

    # 若 Gabriel 全部加完后仍有剩余配额，按直线距离从短到长补加「严格无交叉」的平面三角剖分补充边
    if len(undirected_used) < max_undirected:
        c_ids = [str(r["adcode"]) for r in county_records]
        candidates: list[tuple[float, str, str]] = []
        for i in range(len(c_ids)):
            u = c_ids[i]
            ux, uy = xy[u]
            for j in range(i + 1, len(c_ids)):
                v = c_ids[j]
                if tuple(sorted((u, v))) in undirected_used:
                    continue
                vx, vy = xy[v]
                dist = math.hypot(ux - vx, uy - vy)
                if dist <= 180.0:
                    candidates.append((dist, u, v))
        candidates.sort(key=lambda x: x[0])
        for _d, u, v in candidates:
            if len(undirected_used) >= max_undirected:
                break
            crosses = False
            for su, sv in mesh_segments:
                if u in (su, sv) or v in (su, sv):
                    continue
                if _segments_intersect(xy[u], xy[v], xy[su], xy[sv]):
                    crosses = True
                    break
            if not crosses and add_undirected(u, v, "layer2", "planar_mesh"):
                mesh_segments.append((u, v))

    rows = []
    counters = {"layer0": 0, "layer1": 0, "layer2": 0}
    for (origin, dest), (layer, corridor) in directed.items():
        counters[layer] += 1
        start = by_id[origin]
        end = by_id[dest]
        rows.append(
            {
                "layer": layer,
                "corridor": corridor,
                "region_start": start["label"],
                "lat_start": float(start["lat"]),
                "long_start": float(start["lon"]),
                "region_end": end["label"],
                "lat_end": float(end["lat"]),
                "long_end": float(end["lon"]),
                "_seq": counters[layer],
            }
        )
    frame = pd.DataFrame(rows)
    layer_rank = {"layer0": 0, "layer1": 1, "layer2": 2}
    frame["_rank"] = frame["layer"].map(layer_rank)
    frame = frame.sort_values(["_rank", "_seq"]).reset_index(drop=True)
    frame["od_id"] = [
        f"L{layer_rank[layer]}-{seq:02d}" for layer, seq in zip(frame["layer"], frame["_seq"])
    ]
    od_df = frame[
        [
            "od_id",
            "layer",
            "corridor",
            "region_start",
            "lat_start",
            "long_start",
            "region_end",
            "lat_end",
            "long_end",
        ]
    ]
    return all_nodes_df, od_df


def build_event_plan(
    quake: QuakeEvent,
    gazetteer: pd.DataFrame,
    settings: Settings,
    od_strategy: str | None = None,
    fetch_towns: bool = True,
) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
    """纯计算构建事件元数据、节点表与 OD 表（支持 legacy 与 v2_hybrid 双方案）。"""
    strategy = (od_strategy or settings.od_strategy or "legacy").strip().lower()
    if strategy not in {"legacy", "v2_hybrid"}:
        strategy = "legacy"

    counties = select_counties(gazetteer, quake.lat, quake.lon, settings.counties_per_event)
    nearest_label = str(counties.iloc[0]["label"])
    place_name = extract_place_name(quake.location, fallback=nearest_label)
    hub_adcode = choose_hub(counties, place_name, full_location=quake.location)
    hub = str(counties.loc[counties["adcode"] == hub_adcode, "label"].iloc[0])

    if strategy == "v2_hybrid":
        nodes_df, od = build_od_v2_hybrid(
            counties,
            hub_adcode,
            epic_lat=quake.lat,
            epic_lon=quake.lon,
            max_directed=settings.max_od_per_event,
            api_key=settings.amap_key,
            fetch_towns=fetch_towns,
        )
    else:
        nodes_df = counties
        od = build_od(counties, hub_adcode, max_directed=settings.max_od_per_event)

    validate_od(nodes_df, od, max_directed=settings.max_od_per_event)

    tag = safe_folder_name(place_name)
    day_str = quake.origin_time.strftime("%Y%m%d")
    id_suffix = re.sub(r"[^A-Za-z0-9]", "", quake.quake_id)[-6:] or "manual"
    event_key = f"{day_str}_{tag}_M{quake.magnitude:.1f}_{id_suffix}"
    folder_name = f"{tag}交通采集{day_str}_M{quake.magnitude:.1f}_{id_suffix}"

    event_meta = {
        "event_key": event_key,
        "quake_id": quake.quake_id,
        "source": quake.source,
        "od_strategy": strategy,
        "name": place_name,
        "tag": tag,
        "location": quake.location,
        "mag": round(float(quake.magnitude), 1),
        "when": quake.origin_time.strftime("%Y-%m-%d %H:%M"),
        "origin_time": quake.origin_time_str,
        "lat": round(float(quake.lat), 4),
        "lon": round(float(quake.lon), 4),
        "depth_km": quake.depth_km,
        "hub": hub,
        "county_count": int(len(nodes_df)),
        "od_count": int(len(od)),
        "folder_name": folder_name,
    }
    return event_meta, nodes_df, od


def materialize_event_dir(
    events_root: Path,
    event_meta: dict[str, Any],
    counties: pd.DataFrame,
    od: pd.DataFrame,
    started_at: datetime,
) -> Path:
    """将事件元数据、县节点表、OD 表、OD 地图与说明文件写入独立目录。"""
    event_dir = events_root / str(event_meta["folder_name"])
    (event_dir / "od").mkdir(parents=True, exist_ok=True)
    (event_dir / "data" / "amap").mkdir(parents=True, exist_ok=True)
    (event_dir / "data" / "amap_geojson").mkdir(parents=True, exist_ok=True)

    (event_dir / "event.json").write_text(
        json.dumps(event_meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    hub_label = str(event_meta["hub"])
    node_rows = []
    for row in counties.itertuples(index=False):
        preset_role = getattr(row, "node_role", None)
        if preset_role:
            role = str(preset_role)
        else:
            role = "震区县" if str(row.label) == hub_label else "周边县城"
        node_rows.append(
            {
                "node_id": str(row.adcode),
                "name": str(row.label),
                "lat": float(row.lat),
                "lon": float(row.lon),
                "prefecture": str(row.prefecture),
                "role": role,
                "coord_status": "public",
                "coord_source": "高德行政区中心",
                "note": f"{row.province}{row.prefecture}{row.name}，距震中约{float(row.dist_km):.0f}km",
            }
        )
    pd.DataFrame(node_rows).to_csv(event_dir / "od" / "nodes.csv", index=False, encoding="utf_8_sig")
    od.to_csv(event_dir / "od" / "od.csv", index=False, encoding="utf_8_sig")

    counts = od["layer"].value_counts().to_dict()
    depth = event_meta.get("depth_km")
    depth_text = f"，震源深度 {depth} km" if depth not in (None, "") else ""
    readme = f"""# {event_meta['name']} M{event_meta['mag']} 地震周边交通通行时间自动采集

- **发震时刻**：{event_meta['origin_time']}（北京时间）
- **参考位置**：{event_meta['location']}（北纬 {event_meta['lat']}，东经 {event_meta['lon']}{depth_text}）
- **地震编号**：`{event_meta['quake_id']}`（来源：`{event_meta['source']}`）
- **自动建网时间**：{started_at.strftime('%Y-%m-%d %H:%M:%S')}
- **采集枢纽**：{event_meta['hub']}（共 {event_meta['county_count']} 个县级单位，{event_meta['od_count']} 对有向 OD）

## 分层 OD 统计

- **layer1（核心县全双向）**：{counts.get('layer1', 0)} 对
- **layer2（邻近县双向）**：{counts.get('layer2', 0)} 对
- **layer3（其余县 ↔ {event_meta['hub']}）**：{counts.get('layer3', 0)} 对

## 文件说明

- `od/nodes.csv`、`od/od.csv`：选点与有向 OD 定义（与会宁/那曲 SOP 完全一致）
- `data/od_map.html`：交互式 Leaflet OD 地图
- `data/amap/1-1{{时间}}-{event_meta['tag']}.csv`：高德 v5 每轮 34 列通行与高精度路况快照（兼容原 21 列 + 备选路线、绕行时间比、高速占比、未知路况占比、路径指纹与跨轮改道标记）
- `data/amap_geojson/`：高德路径 `polyline` 与分段路况 `tmcs` 轨迹文件（`.geojson` 或 `.geojson.gz`）
- `data/weather.csv`：整点同期小时级气象（Open-Meteo，含温度、降水、降雪、风速、能见度）
- `data/shakemap/`：USGS ShakeMap 烈度场产品（`cont_mmi.json`、`cont_pga.json`、`info.json`、`intensity.jpg` 等）
"""
    (event_dir / "README.md").write_text(readme, encoding="utf-8")
    write_od_map(event_dir)
    return event_dir


def append_aftershock_json(event_dir: Path, record: dict[str, Any]) -> Path:
    path = event_dir / "aftershocks.json"
    items: list[dict[str, Any]] = []
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                items = loaded
        except ValueError:
            items = []
    if not any(x.get("quake_id") == record.get("quake_id") for x in items):
        items.append(record)
    path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
