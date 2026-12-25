# -*- coding: utf-8 -*-
"""以会宁 M5.8（35.79, 105.38）为例，生成 v2 黄金四层（150 对）OD 对比预览图 od_map_v2.html。

四层结构（总计 <= 150 对有向 OD）：
- layer0 (震中乡镇圈, 20对): 调高德行政区接口获取震中周边 3 县下辖乡镇，取距震中最近 10 乡镇 <-> 所属/最近核心县城
- layer1 (核心震区全连通, 20对): 距震中最近 5 个核心县两两双向
- layer2 (Gabriel 平面邻接网, <=96对): 30 县无交叉蜂窝平面路网（天然适合图论效率与莫兰I分析）
- layer_ctrl (远场无震对照组, 14对): 距震中 240~360 km 同气候带 7 条常规县际双向走廊（DID 剥离降雪/周期干扰）
"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import load_settings
from app.od_builder import load_gazetteer, select_counties
from app.timeutil import haversine_km

DISTRICT_URL = "https://restapi.amap.com/v3/config/district"
EPIC_LAT = 35.79
EPIC_LON = 105.38
MAX_DIRECTED = 150


def fetch_townships(county_adcode: str, county_name: str, api_key: str) -> list[dict[str, Any]]:
    sess = requests.Session()
    sess.trust_env = False
    try:
        resp = sess.get(
            DISTRICT_URL,
            params={
                "keywords": county_adcode,
                "subdistrict": 1,
                "extensions": "base",
                "key": api_key,
            },
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
    finally:
        sess.close()
    if str(data.get("status")) != "1":
        return []
    rows: list[dict[str, Any]] = []
    for dist in data.get("districts") or []:
        for sub in dist.get("districts") or []:
            center = str(sub.get("center") or "")
            if "," not in center:
                continue
            lon_s, lat_s = center.split(",", 1)
            lat, lon = float(lat_s), float(lon_s)
            rows.append(
                {
                    "id": f"TOWN_{sub.get('adcode', '')}_{sub.get('name', '')}",
                    "name": str(sub.get("name") or ""),
                    "lat": lat,
                    "lon": lon,
                    "parent_county": county_name,
                    "dist_km": haversine_km(EPIC_LAT, EPIC_LON, lat, lon),
                }
            )
    return rows


def to_local_xy_km(lat: float, lon: float, ref_lat: float, ref_lon: float) -> tuple[float, float]:
    cos_lat = math.cos(math.radians(ref_lat))
    x = (lon - ref_lon) * 111.32 * cos_lat
    y = (lat - ref_lat) * 110.574
    return x, y


def gabriel_edges(points: list[dict[str, Any]], ref_lat: float, ref_lon: float) -> list[tuple[float, str, str]]:
    """计算标准 Gabriel 图：两点连线为直径的闭圆内不含任何其他点（严格平面、无交叉、含最小生成树）。"""
    xy = {p["id"]: to_local_xy_km(p["lat"], p["lon"], ref_lat, ref_lon) for p in points}
    ids = [p["id"] for p in points]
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
                du2 = (ux - wx) ** 2 + (uy - wy) ** 2
                dv2 = (vx - wx) ** 2 + (vy - wy) ** 2
                if du2 + dv2 < d2 - 1e-9:
                    blocked = True
                    break
            if not blocked:
                edges.append((math.sqrt(d2), u, v))
    edges.sort(key=lambda item: item[0])
    return edges


def build_v2_network(gazetteer: pd.DataFrame, api_key: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # 1. 选最近 30 县（震区主网）
    counties = select_counties(gazetteer, EPIC_LAT, EPIC_LON, 30)
    nodes_by_id: dict[str, dict[str, Any]] = {}
    for r in counties.itertuples(index=False):
        nid = str(r.adcode)
        nodes_by_id[nid] = {
            "id": nid,
            "name": str(r.label),
            "full_name": str(r.name),
            "lat": float(r.lat),
            "lon": float(r.lon),
            "province": str(r.province),
            "prefecture": str(r.prefecture),
            "dist_km": round(float(r.dist_km), 1),
            "kind": "hub" if str(r.label) == "会宁" else "county",
        }

    # 2. layer0：震中最近 3 县（会宁/西吉/静宁）下辖乡镇，取距震中最近 10 个乡镇（剔除与县城中心 <3km 的城关镇）
    core3 = counties.head(3)
    raw_towns: list[dict[str, Any]] = []
    for idx, r in enumerate(core3.itertuples(index=False)):
        if idx:
            time.sleep(0.35)
        raw_towns.extend(fetch_townships(str(r.adcode), str(r.label), api_key))

    filtered_towns: list[dict[str, Any]] = []
    seen_town_names: set[str] = set()
    for t in sorted(raw_towns, key=lambda x: x["dist_km"]):
        if t["name"] in seen_town_names:
            continue
        # 跳过与任意核心县城中心过近（<4km）的城区街道/城关镇，避免产生 1km 无效短边
        too_close = any(
            haversine_km(t["lat"], t["lon"], float(r.lat), float(r.lon)) < 4.0
            for r in core3.itertuples(index=False)
        )
        if too_close:
            continue
        seen_town_names.add(t["name"])
        filtered_towns.append(t)
        if len(filtered_towns) >= 10:
            break

    county_id_by_label = {str(r.label): str(r.adcode) for r in counties.itertuples(index=False)}
    lines: list[dict[str, Any]] = []
    used_pairs: set[tuple[str, str]] = set()

    def add_undirected(u: str, v: str, layer: str, corridor: str) -> bool:
        a, b = sorted((u, v))
        if a == b or (a, b) in used_pairs:
            return False
        used_pairs.add((a, b))
        nu, nv = nodes_by_id[u], nodes_by_id[v]
        lines.append(
            {
                "u": u,
                "v": v,
                "start": nu["name"],
                "end": nv["name"],
                "lat1": nu["lat"],
                "lon1": nu["lon"],
                "lat2": nv["lat"],
                "lon2": nv["lon"],
                "dist_km": round(haversine_km(nu["lat"], nu["lon"], nv["lat"], nv["lon"]), 1),
                "layer": layer,
                "corridor": corridor,
            }
        )
        return True

    for t in filtered_towns:
        tid = t["id"]
        nodes_by_id[tid] = {
            "id": tid,
            "name": t["name"],
            "full_name": f"{t['parent_county']}{t['name']}",
            "lat": t["lat"],
            "lon": t["lon"],
            "province": "震中核心乡镇",
            "prefecture": t["parent_county"],
            "dist_km": round(t["dist_km"], 1),
            "kind": "town",
        }
        # 连向所属核心县城
        target_cid = county_id_by_label.get(t["parent_county"]) or str(counties.iloc[0]["adcode"])
        add_undirected(tid, target_cid, "layer0", "epicenter_town")

    # 3. layer1：距震中最近 5 个核心县全连通（5*4/2 = 10 条无向边 = 20 对有向 OD）
    core5_ids = [str(r.adcode) for r in counties.head(5).itertuples(index=False)]
    for cid in core5_ids:
        if nodes_by_id[cid]["kind"] != "hub":
            nodes_by_id[cid]["kind"] = "core_county"
    for i, u in enumerate(core5_ids):
        for v in core5_ids[i + 1 :]:
            add_undirected(u, v, "layer1", "core_mesh")

    # 4. layer_ctrl：远场对照组（距震中 240~360 km、同省/邻省甘宁陕无震区，选 7 条常规相邻县走廊 = 14 对）
    far = gazetteer.copy()
    far["dist_km"] = [haversine_km(EPIC_LAT, EPIC_LON, float(r.lat), float(r.lon)) for r in far.itertuples(index=False)]
    far = far[
        (far["dist_km"] >= 240.0)
        & (far["dist_km"] <= 360.0)
        & (far["province"].isin(["甘肃省", "宁夏回族自治区", "陕西省"]))
    ].reset_index(drop=True)
    far_pts = [
        {"id": str(r.adcode), "lat": float(r.lat), "lon": float(r.lon), "row": r}
        for r in far.itertuples(index=False)
    ]
    far_map = {p["id"]: p["row"] for p in far_pts}
    far_gab = [e for e in gabriel_edges(far_pts, EPIC_LAT, EPIC_LON) if 35.0 <= e[0] <= 95.0]
    # 按方位角均匀抽取 7 条无震对照组走廊（避免挤在同一角落）
    ctrl_chosen: list[tuple[float, str, str]] = []
    used_ctrl_nodes: set[str] = set()
    # 按中点方位角排序后均匀取样
    def edge_bearing(e: tuple[float, str, str]) -> float:
        r1, r2 = far_map[e[1]], far_map[e[2]]
        mlat = (float(r1.lat) + float(r2.lat)) / 2.0
        mlon = (float(r1.lon) + float(r2.lon)) / 2.0
        return math.atan2(mlon - EPIC_LON, mlat - EPIC_LAT)

    far_gab_sorted = sorted(far_gab, key=edge_bearing)
    step = max(1, len(far_gab_sorted) // 7)
    for e in far_gab_sorted[::step]:
        if e[1] in used_ctrl_nodes or e[2] in used_ctrl_nodes:
            continue
        ctrl_chosen.append(e)
        used_ctrl_nodes.add(e[1])
        used_ctrl_nodes.add(e[2])
        if len(ctrl_chosen) >= 7:
            break

    for _d, u, v in ctrl_chosen:
        for cid in (u, v):
            if cid not in nodes_by_id:
                r = far_map[cid]
                short = str(r.name)
                for suf in ("自治县", "县", "区", "市"):
                    if short.endswith(suf) and len(short) - len(suf) >= 2:
                        short = short[: -len(suf)]
                        break
                nodes_by_id[cid] = {
                    "id": cid,
                    "name": short,
                    "full_name": str(r.name),
                    "lat": float(r.lat),
                    "lon": float(r.lon),
                    "province": str(r.province),
                    "prefecture": str(r.prefecture),
                    "dist_km": round(float(r.dist_km), 1),
                    "kind": "ctrl",
                }
        add_undirected(u, v, "layer_ctrl", "far_field_control")

    # 5. layer2：30 县 Gabriel 平面蜂窝邻接网（填满剩余至 75 条无向边 = 150 对有向 OD）
    county_pts = [
        {"id": str(r.adcode), "lat": float(r.lat), "lon": float(r.lon)}
        for r in counties.itertuples(index=False)
    ]
    gab = gabriel_edges(county_pts, EPIC_LAT, EPIC_LON)
    max_undirected = MAX_DIRECTED // 2
    for _dist, u, v in gab:
        if len(lines) >= max_undirected:
            break
        add_undirected(u, v, "layer2", "gabriel_mesh")

    return list(nodes_by_id.values()), lines


def render_v2_html(nodes: list[dict[str, Any]], lines: list[dict[str, Any]]) -> str:
    layer_counts: dict[str, int] = {}
    for ln in lines:
        layer_counts[ln["layer"]] = layer_counts.get(ln["layer"], 0) + 2

    payload = {
        "title": "会宁 M5.8 地震周边采集 OD（v2 黄金四层对比版）",
        "epicenter": [EPIC_LAT, EPIC_LON],
        "nodes": nodes,
        "lines": lines,
        "odCount": len(lines) * 2,
        "lineCount": len(lines),
        "layerCounts": layer_counts,
    }
    data_json = json.dumps(payload, ensure_ascii=False)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{payload["title"]}</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <style>
    html, body {{ margin: 0; height: 100%; font-family: "Segoe UI", "Microsoft YaHei", sans-serif; }}
    #map {{ height: 100%; }}
    .panel {{
      position: absolute; z-index: 1000; top: 10px; left: 10px;
      background: rgba(255,255,255,0.96); border: 1px solid #cbd5e1; border-radius: 8px;
      padding: 10px 12px; max-width: 320px; font-size: 12px; line-height: 1.4; color: #0f172a;
      box-shadow: 0 2px 10px rgba(15,23,42,0.14);
    }}
    .panel h1 {{ margin: 0 0 4px; font-size: 14px; font-weight: 700; }}
    .panel p {{ margin: 0 0 6px; color: #475467; }}
    .legend-row {{ display: flex; align-items: center; gap: 8px; margin: 4px 0; }}
    .sw {{ width: 20px; height: 4px; flex: 0 0 auto; border-radius: 2px; }}
    .sw.dash {{ background: none; border-top: 3px dashed #0d9488; height: 0; }}
    .sw.box {{ height: 11px; opacity: 0.45; }}
    .btns {{ margin-top: 8px; display: flex; gap: 5px; flex-wrap: wrap; }}
    .btns button {{
      border: 1px solid #cbd5e1; background: #fff; padding: 4px 8px; border-radius: 5px;
      font-size: 11.5px; cursor: pointer;
    }}
    .btns button:hover {{ background: #f1f5f9; }}
    .od-label {{
      background: rgba(255,255,255,0.92); border: 1px solid #334155; color: #0f172a;
      padding: 1px 5px; font-size: 11px; font-weight: 600; white-space: nowrap; box-shadow: none;
    }}
    .town-label {{
      background: #faf5ff; border: 1px solid #9333ea; color: #6b21a8;
      padding: 0 4px; font-size: 10.5px; font-weight: 600; white-space: nowrap; box-shadow: none;
    }}
    .leaflet-tooltip.od-label, .leaflet-tooltip.town-label {{ box-shadow: none; }}
  </style>
</head>
<body>
  <div id="map"></div>
  <div class="panel">
    <h1>{payload["title"]}</h1>
    <p>节点 <b>{len(nodes)}</b> 个，OD <b>{payload["odCount"]}</b> 对（无向连线 <b>{payload["lineCount"]}</b> 条，与旧版同配额）。</p>
    <div class="legend-row"><span class="sw box" style="background:#b42318"></span>震中附近（半径 20 km 示意圆）</div>
    <div class="legend-row"><span class="sw" style="background:#9333ea"></span>layer0 震中乡镇急救圈（<b>{layer_counts.get('layer0', 0)}</b> 对）</div>
    <div class="legend-row"><span class="sw" style="background:#b42318"></span>layer1 核心 5 县全连通（<b>{layer_counts.get('layer1', 0)}</b> 对）</div>
    <div class="legend-row"><span class="sw" style="background:#175cd3"></span>layer2 Gabriel 平面蜂窝网（<b>{layer_counts.get('layer2', 0)}</b> 对）</div>
    <div class="legend-row"><span class="sw dash"></span>layer_ctrl 远场无震对照组（<b>{layer_counts.get('layer_ctrl', 0)}</b> 对）</div>
    <div class="btns">
      <button type="button" id="btn-epi">聚焦震中乡镇</button>
      <button type="button" id="btn-mesh">震区蜂窝网</button>
      <button type="button" id="btn-all">全图（含对照组）</button>
    </div>
  </div>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const DATA = {data_json};
    const map = L.map("map", {{ zoomControl: true }});
    L.control.scale({{ metric: true, imperial: false, position: "bottomleft", maxWidth: 220 }}).addTo(map);

    const sat = L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}",
      {{ maxZoom: 18, attribution: "Tiles &copy; Esri" }}
    );
    const road = L.tileLayer(
      "https://webrd0{{s}}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={{x}}&y={{y}}/&z={{z}}".replace("/&z=", "&z="),
      {{ subdomains: "1234", maxZoom: 18, attribution: "&copy; 高德地图" }}
    );
    // 默认用卫星图方便直接和您刚截的旧版卫星图肉眼对比，右上角可随时切街道图
    sat.addTo(map);

    const hazard = L.layerGroup().addTo(map);
    const l0Group = L.layerGroup().addTo(map);
    const l1Group = L.layerGroup().addTo(map);
    const l2Group = L.layerGroup().addTo(map);
    const ctrlGroup = L.layerGroup().addTo(map);
    const nodeGroup = L.layerGroup().addTo(map);

    L.circle(DATA.epicenter, {{ radius: 20000, color: "#b42318", weight: 1.8, fillColor: "#b42318", fillOpacity: 0.18 }})
      .bindPopup("<b>震中 20 km 核心圈</b><br>北纬 35.79，东经 105.38（会宁 M5.8）").addTo(hazard);
    L.circle(DATA.epicenter, {{ radius: 240000, color: "#0d9488", weight: 1.2, dashArray: "6 6", fillOpacity: 0, interactive: false }})
      .addTo(hazard);
    L.circleMarker(DATA.epicenter, {{ radius: 7, color: "#7f1d1d", weight: 2, fillColor: "#ef4444", fillOpacity: 1 }})
      .bindTooltip("震中", {{ permanent: true, direction: "left", className: "od-label" }}).addTo(hazard);

    const STYLE = {{
      layer0: {{ color: "#9333ea", weight: 3.0, dashArray: null, group: l0Group, name: "layer0 震中乡镇圈" }},
      layer1: {{ color: "#b42318", weight: 3.2, dashArray: null, group: l1Group, name: "layer1 核心5县全连通" }},
      layer2: {{ color: "#175cd3", weight: 2.3, dashArray: null, group: l2Group, name: "layer2 Gabriel 平面网" }},
      layer_ctrl: {{ color: "#0d9488", weight: 2.6, dashArray: "7 5", group: ctrlGroup, name: "layer_ctrl 远场对照组" }}
    }};

    DATA.lines.forEach(function (ln) {{
      const st = STYLE[ln.layer];
      L.polyline([[ln.lat1, ln.lon1], [ln.lat2, ln.lon2]], {{
        color: st.color, weight: st.weight, opacity: 0.9, dashArray: st.dashArray
      }}).bindPopup(
        "<b>" + ln.start + " — " + ln.end + "</b><br>" + st.name + "<br>直线距离: " + ln.dist_km + " km（双向 2 对 OD）"
      ).addTo(st.group);
    }});

    DATA.nodes.forEach(function (n) {{
      const isTown = n.kind === "town";
      const isHub = n.kind === "hub";
      const isCtrl = n.kind === "ctrl";
      const m = L.circleMarker([n.lat, n.lon], {{
        radius: isHub ? 8 : (isTown ? 4.5 : 5.5),
        color: isHub ? "#b42318" : (isTown ? "#7e22ce" : (isCtrl ? "#0f766e" : "#1e293b")),
        weight: 2,
        fillColor: isHub ? "#fecaca" : (isTown ? "#f3e8ff" : (isCtrl ? "#ccfbf1" : "#fff")),
        fillOpacity: 1
      }}).bindPopup("<b>" + n.name + "</b>（" + n.full_name + " / " + n.prefecture + "）<br>距震中约 " + n.dist_km + " km");
      m.bindTooltip(n.name, {{
        permanent: !isTown,
        direction: "right",
        offset: [6, 0],
        className: isTown ? "town-label" : "od-label"
      }});
      m.addTo(nodeGroup);
    }});

    L.control.layers(
      {{ "卫星图": sat, "高德街道图": road }},
      {{
        "震中与范围圈": hazard,
        "layer0 震中乡镇圈": l0Group,
        "layer1 核心5县": l1Group,
        "layer2 Gabriel平面网": l2Group,
        "layer_ctrl 远场对照组": ctrlGroup,
        "节点": nodeGroup
      }}
    ).addTo(map);

    function fitKinds(kinds) {{
      const pts = DATA.nodes.filter(n => kinds.includes(n.kind)).map(n => [n.lat, n.lon]);
      if (pts.length) map.fitBounds(pts, {{ padding: [35, 35] }});
    }}
    document.getElementById("btn-epi").onclick = () => fitKinds(["town", "hub", "core_county"]);
    document.getElementById("btn-mesh").onclick = () => fitKinds(["town", "hub", "core_county", "county"]);
    document.getElementById("btn-all").onclick = () => fitKinds(["town", "hub", "core_county", "county", "ctrl"]);

    fitKinds(["town", "hub", "core_county", "county"]);
  </script>
</body>
</html>
"""


def main() -> int:
    settings = load_settings(project_root=PROJECT_ROOT)
    gazetteer = load_gazetteer(settings.gazetteer_path, include_taiwan=False)
    nodes, lines = build_v2_network(gazetteer, settings.amap_key)
    out_dir = PROJECT_ROOT / "preview_huining_v2"
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / "od_map_v2.html"
    html_path.write_text(render_v2_html(nodes, lines), encoding="utf-8")
    pd.DataFrame(nodes).to_csv(out_dir / "nodes_v2.csv", index=False, encoding="utf_8_sig")
    pd.DataFrame(lines).to_csv(out_dir / "lines_v2.csv", index=False, encoding="utf_8_sig")

    counts: dict[str, int] = {}
    for ln in lines:
        counts[ln["layer"]] = counts.get(ln["layer"], 0) + 2
    towns = [n for n in nodes if n["kind"] == "town"]
    ctrls = [ln for ln in lines if ln["layer"] == "layer_ctrl"]
    print(f"已生成 v2 预览图：{html_path}")
    print(f"总节点={len(nodes)}（含震中乡镇 {len(towns)} 个），总有向 OD={len(lines)*2} 对（无向 {len(lines)} 条）")
    print("各层有向 OD 分布：", counts)
    print("layer0 选中的震中乡镇（距震中距离）：")
    for t in towns:
        print(f"  {t['dist_km']:5.1f} km  {t['name']}（隶属 {t['prefecture']}）")
    print("layer_ctrl 远场无震对照组走廊：")
    for c in ctrls:
        print(f"  {c['start']} <-> {c['end']}（走廊长 {c['dist_km']} km）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
