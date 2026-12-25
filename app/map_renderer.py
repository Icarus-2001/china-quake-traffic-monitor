# -*- coding: utf-8 -*-
"""根据 event.json 与 od/ 表生成与吉隆/会宁同风格的交互式 Leaflet OD 地图。"""

from __future__ import annotations

import gzip
import json
import math
from pathlib import Path
from typing import Any

import pandas as pd

NEAR_RADIUS_M = 20000

# WGS-84 -> GCJ-02 标准火星坐标转换（使 USGS ShakeMap 与高德街道底图精准对齐）
_PI = math.pi
_AXIS = 6378245.0
_EE = 0.00669342162296594323


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    if not (72.0 <= lon <= 138.0 and 0.8 <= lat <= 55.8):
        return lon, lat
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1.0 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_AXIS * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlon = (dlon * 180.0) / (_AXIS / sqrtmagic * math.cos(radlat) * _PI)
    return round(lon + dlon, 6), round(lat + dlat, 6)


def _undirected_key(start: str, end: str) -> tuple[str, str]:
    a, b = sorted((start, end))
    return (a, b)


def _unique_od_lines(od_df: pd.DataFrame) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for _, row in od_df.iterrows():
        key = _undirected_key(str(row["region_start"]), str(row["region_end"]))
        item = grouped.get(key)
        if item is None:
            grouped[key] = {
                "start": str(row["region_start"]),
                "end": str(row["region_end"]),
                "lat1": float(row["lat_start"]),
                "lon1": float(row["long_start"]),
                "lat2": float(row["lat_end"]),
                "lon2": float(row["long_end"]),
                "layer": str(row["layer"]),
                "corridor": str(row["corridor"]),
                "od_ids": [str(row["od_id"])],
            }
        else:
            item["od_ids"].append(str(row["od_id"]))
    return list(grouped.values())


def build_map_payload(event: dict[str, Any], nodes: pd.DataFrame, od_df: pd.DataFrame) -> dict[str, Any]:
    hub = str(event["hub"])
    strategy = str(event.get("od_strategy") or "legacy")
    layer_style = {
        "layer0": {"color": "#9333ea", "label": "layer0 震中乡镇圈"},
        "layer1": {"color": "#b42318", "label": "layer1 核心县"},
        "layer2": {
            "color": "#175cd3",
            "label": "layer2 Gabriel 平面蜂窝网" if strategy == "v2_hybrid" else "layer2 邻居连线",
        },
        "layer3": {"color": "#067647", "label": f"layer3 进出{hub}"},
        "layer4": {"color": "#6927da", "label": "layer4 通道"},
    }
    core_names = set(od_df.loc[od_df["layer"] == "layer1", "region_start"]).union(
        od_df.loc[od_df["layer"] == "layer1", "region_end"]
    )
    hub_rows = nodes.loc[nodes["name"] == hub]
    hub_prefecture = str(hub_rows.iloc[0]["prefecture"]) if not hub_rows.empty else ""
    node_list = []
    for _, row in nodes.iterrows():
        role_str = str(row["role"])
        node_list.append(
            {
                "id": str(row["node_id"]),
                "name": str(row["name"]),
                "lat": float(row["lat"]),
                "lon": float(row["lon"]),
                "prefecture": str(row["prefecture"]),
                "role": role_str,
                "coord_status": str(row["coord_status"]),
                "note": str(row["note"]),
                "in_core": str(row["name"]) in core_names,
                "in_hub_prefecture": str(row["prefecture"]) == hub_prefecture,
                "is_hub": str(row["name"]) == hub,
                "is_town": role_str == "震中乡镇",
            }
        )
    depth = event.get("depth_km")
    depth_text = f"，震源深度 {depth} km" if depth not in (None, "") else ""
    layers_present = [layer for layer in layer_style if layer in set(od_df["layer"])]
    lines = _unique_od_lines(od_df)
    return {
        "title": f"{event['name']} M{event['mag']} 地震周边采集 OD",
        "hub": hub,
        "hubPrefecture": hub_prefecture,
        "nodes": node_list,
        "lines": lines,
        "layerStyle": {key: layer_style[key] for key in layers_present},
        "epicenter": {
            "center": [float(event["lat"]), float(event["lon"])],
            "radiusM": NEAR_RADIUS_M,
            "label": "震中",
            "detail": (
                f"{event['when']} {event.get('location') or event['name']} {event['mag']} 级，"
                f"北纬 {event['lat']}、东经 {event['lon']}{depth_text}。"
                "圆为震中附近 20 km 示意，不是官方烈度区划。"
            ),
        },
        "odCount": int(len(od_df)),
        "lineCount": len(lines),
    }


def _legend_rows(payload: dict[str, Any]) -> str:
    rows = [
        '<div class="legend-row"><span class="swatch box" style="background:#b42318"></span>震中附近（半径 20 km）</div>'
    ]
    for style in payload["layerStyle"].values():
        rows.append(
            f'<div class="legend-row"><span class="swatch" style="background:{style["color"]}"></span>{style["label"]}</div>'
        )
    rows.append(
        f'<div class="legend-row"><span class="swatch" style="background:#b42318;height:8px;width:8px;border-radius:50%"></span>{payload["hub"]}（枢纽县）</div>'
    )
    return "\n    ".join(rows)


def render_od_map_html(payload: dict[str, Any]) -> str:
    data_json = json.dumps(payload, ensure_ascii=False)
    pref = payload["hubPrefecture"] or "同市"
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
      background: #fff; border: 1px solid #d0d5dd; padding: 8px 10px;
      max-width: 290px; font-size: 12px; line-height: 1.35; color: #1d2939;
    }}
    .panel h1 {{ margin: 0 0 4px; font-size: 14px; font-weight: 650; }}
    .panel p {{ margin: 0 0 6px; color: #475467; }}
    .legend-row {{ display: flex; align-items: center; gap: 8px; margin: 4px 0; }}
    .swatch {{ width: 18px; height: 4px; flex: 0 0 auto; }}
    .swatch.box {{ height: 12px; opacity: 0.55; }}
    .btns {{ margin-top: 8px; display: flex; gap: 6px; flex-wrap: wrap; }}
    .btns button {{
      border: 1px solid #d0d5dd; background: #fff; padding: 4px 8px;
      font-size: 12px; cursor: pointer;
    }}
    .btns button:hover {{ background: #f9fafb; }}
    .od-label {{
      background: #fff; border: 1px solid #344054; color: #1d2939;
      padding: 1px 6px; font-size: 12px; font-weight: 600;
      white-space: nowrap; box-shadow: none;
    }}
    .leaflet-tooltip.od-label {{ box-shadow: none; }}
  </style>
</head>
<body>
  <div id="map"></div>
  <div class="panel">
    <h1>{payload["title"]}</h1>
    <p>节点 <b id="n-nodes"></b> 个，OD <b id="n-od"></b> 对（图上无向连线 <b id="n-line"></b> 条）。20 km 圆是震中附近示意，不是官方烈度区划。</p>
    {_legend_rows(payload)}
    <div class="btns">
      <button type="button" id="btn-epi">聚焦震中</button>
      <button type="button" id="btn-core">核心县</button>
      <button type="button" id="btn-pref">{pref}</button>
      <button type="button" id="btn-all">全部点</button>
    </div>
  </div>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const DATA = {data_json};

    document.getElementById("n-nodes").textContent = DATA.nodes.length;
    document.getElementById("n-od").textContent = DATA.odCount;
    document.getElementById("n-line").textContent = DATA.lineCount;

    const map = L.map("map", {{ zoomControl: true }});
    L.control.scale({{
      metric: true,
      imperial: false,
      position: "bottomleft",
      maxWidth: 200
    }}).addTo(map);
    const road = L.tileLayer(
      "https://webrd0{{s}}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={{x}}&y={{y}}&z={{z}}",
      {{
        subdomains: "1234",
        maxZoom: 18,
        attribution: "&copy; 高德地图"
      }}
    );
    const sat = L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}",
      {{ maxZoom: 18, attribution: "Tiles &copy; Esri" }}
    );
    road.addTo(map);

    const hazard = L.layerGroup().addTo(map);
    const lines = L.layerGroup().addTo(map);
    const markers = L.layerGroup().addTo(map);

    L.circle(DATA.epicenter.center, {{
      radius: DATA.epicenter.radiusM,
      color: "#b42318",
      weight: 1.5,
      fillColor: "#b42318",
      fillOpacity: 0.18
    }}).bindPopup("<b>" + DATA.epicenter.label + "</b><br>" + DATA.epicenter.detail)
      .addTo(hazard);

    L.circleMarker(DATA.epicenter.center, {{
      radius: 7,
      color: "#b42318",
      weight: 2,
      fillColor: "#b42318",
      fillOpacity: 1
    }}).bindPopup("<b>震中</b><br>" + DATA.epicenter.detail)
      .bindTooltip("震中", {{ permanent: true, direction: "left", className: "od-label" }})
      .addTo(hazard);

    DATA.lines.forEach(function (line) {{
      const style = DATA.layerStyle[line.layer] || {{ color: "#667085", label: line.layer }};
      L.polyline([[line.lat1, line.lon1], [line.lat2, line.lon2]], {{
        color: style.color,
        weight: (line.layer === "layer1" || line.layer === "layer3") ? 3 : 2,
        opacity: 0.85
      }}).bindPopup(
        "<b>" + line.start + " — " + line.end + "</b><br>" +
        style.label + "<br>走廊: " + line.corridor + "<br>od_id: " + line.od_ids.join(", ")
      ).addTo(lines);
    }});

    DATA.nodes.forEach(function (node) {{
      const isTown = !!node.is_town;
      const marker = L.circleMarker([node.lat, node.lon], {{
        radius: node.is_hub ? 8 : (isTown ? 4.5 : 6),
        color: node.is_hub ? "#b42318" : (isTown ? "#7e22ce" : "#1d2939"),
        weight: 2,
        fillColor: node.is_hub ? "#fecdca" : (isTown ? "#f3e8ff" : "#fff"),
        fillOpacity: 1
      }}).bindPopup(
        "<b>" + node.name + "</b> (" + node.id + " / " + node.prefecture + ")<br>" +
        node.role + "<br>" + node.lat.toFixed(5) + ", " + node.lon.toFixed(5) +
        "<br>" + node.note
      );
      marker.bindTooltip(node.name, {{
        permanent: !isTown,
        direction: "right",
        offset: [8, 0],
        className: "od-label"
      }});
      marker.addTo(markers);
    }});

    L.control.layers(
      {{ "街道图": road, "卫星图": sat }},
      {{
        "震中范围": hazard,
        "OD 连线": lines,
        "采集节点": markers
      }}
    ).addTo(map);

    function fitNodes(filterFn) {{
      const pts = DATA.nodes.filter(filterFn).map(function (n) {{ return [n.lat, n.lon]; }});
      if (!pts.length) return;
      map.fitBounds(pts, {{ padding: [40, 40] }});
    }}

    document.getElementById("btn-epi").onclick = function () {{
      map.setView(DATA.epicenter.center, 10);
    }};
    document.getElementById("btn-core").onclick = function () {{
      fitNodes(function (n) {{ return n.in_core; }});
    }};
    document.getElementById("btn-pref").onclick = function () {{
      fitNodes(function (n) {{ return n.in_hub_prefecture; }});
    }};
    document.getElementById("btn-all").onclick = function () {{
      fitNodes(function () {{ return true; }});
    }};

    fitNodes(function () {{ return true; }});
  </script>
</body>
</html>
"""


def write_od_map(event_dir: Path) -> Path:
    event = json.loads((event_dir / "event.json").read_text(encoding="utf-8"))
    nodes = pd.read_csv(event_dir / "od" / "nodes.csv")
    od_df = pd.read_csv(event_dir / "od" / "od.csv")
    out_path = event_dir / "data" / "od_map.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    html = render_od_map_html(build_map_payload(event, nodes, od_df))
    out_path.write_text(html, encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# 真实采集路网 + USGS ShakeMap 地震烈度交互叠加地图（零额外依赖）
# ---------------------------------------------------------------------------
def _load_geojson_any(path: Path) -> dict[str, Any]:
    if path.name.endswith(".gz"):
        return json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
    return json.loads(path.read_text(encoding="utf-8"))


def _decimate_coords_latlon(coords_lonlat: list[list[float]], max_pts: int = 240) -> list[list[float]]:
    n = len(coords_lonlat)
    if n <= 2:
        return [[round(float(p[1]), 5), round(float(p[0]), 5)] for p in coords_lonlat]
    step = max(1, (n - 1) // max_pts)
    out = [[round(float(coords_lonlat[i][1]), 5), round(float(coords_lonlat[i][0]), 5)] for i in range(0, n, step)]
    last = [round(float(coords_lonlat[-1][1]), 5), round(float(coords_lonlat[-1][0]), 5)]
    if out[-1] != last:
        out.append(last)
    return out


def _mmi_style(val: float) -> tuple[str, str]:
    if val >= 8.5:
        return "#7f1d1d", "IX+"
    if val >= 7.5:
        return "#b91c1c", "VIII"
    if val >= 6.5:
        return "#dc2626", "VII"
    if val >= 5.5:
        return "#ea580c", "VI"
    if val >= 4.5:
        return "#f59e0b", "V"
    if val >= 3.5:
        return "#84cc16", "IV"
    return "#0284c7", "III"


def _parse_shakemap_contours_gcj02(event_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    sm_dir = event_dir / "data" / "shakemap"
    cont_path = sm_dir / "cont_mmi.json"
    meta_path = sm_dir / "shakemap_meta.json"
    sm_meta = None
    if meta_path.is_file():
        try:
            sm_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            sm_meta = None
    if not cont_path.is_file():
        return [], sm_meta

    try:
        fc = json.loads(cont_path.read_text(encoding="utf-8"))
    except Exception:
        return [], sm_meta

    contours: list[dict[str, Any]] = []
    for feat in fc.get("features") or []:
        props = feat.get("properties") or {}
        try:
            val = float(props.get("value"))
        except (TypeError, ValueError):
            continue
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        raw_lines: list[list[list[float]]] = []
        if gtype == "LineString":
            raw_lines = [geom.get("coordinates") or []]
        elif gtype == "MultiLineString":
            raw_lines = geom.get("coordinates") or []
        elif gtype == "Polygon":
            raw_lines = geom.get("coordinates") or []
        elif gtype == "MultiPolygon":
            for poly in geom.get("coordinates") or []:
                raw_lines.extend(poly)

        color, roman = _mmi_style(val)
        gcj_lines = []
        closed_rings = []
        for line in raw_lines:
            if len(line) < 2:
                continue
            step = max(1, len(line) // 260)
            pts: list[list[float]] = []
            for i in range(0, len(line), step):
                glon, glat = wgs84_to_gcj02(float(line[i][0]), float(line[i][1]))
                pts.append([round(glat, 5), round(glon, 5)])
            glon_e, glat_e = wgs84_to_gcj02(float(line[-1][0]), float(line[-1][1]))
            end_pt = [round(glat_e, 5), round(glon_e, 5)]
            if pts[-1] != end_pt:
                pts.append(end_pt)
            gcj_lines.append(pts)
            # 判断闭合环（用于半透明烈度面填充）
            if len(pts) >= 4 and abs(pts[0][0] - pts[-1][0]) < 0.02 and abs(pts[0][1] - pts[-1][1]) < 0.02:
                closed_rings.append(pts)

        if gcj_lines:
            contours.append(
                {
                    "value": val,
                    "roman": roman,
                    "color": color,
                    "lines": gcj_lines,
                    "rings": closed_rings,
                }
            )
    contours.sort(key=lambda item: item["value"])
    return contours, sm_meta


def build_road_intensity_payload(event_dir: Path) -> dict[str, Any]:
    event = json.loads((event_dir / "event.json").read_text(encoding="utf-8"))
    nodes_df = pd.read_csv(event_dir / "od" / "nodes.csv")
    geo_dir = event_dir / "data" / "amap_geojson"

    poly_files = sorted(list(geo_dir.glob("*-polyline.geojson.gz")) + list(geo_dir.glob("*-polyline.geojson"))) if geo_dir.is_dir() else []
    roads: list[dict[str, Any]] = []
    tmc_alerts: list[dict[str, Any]] = []
    snapshot_time = ""

    if poly_files:
        latest_poly = poly_files[-1]
        fc = _load_geojson_any(latest_poly)
        snapshot_time = str(fc.get("generated_at") or latest_poly.stem)
        for feat in fc.get("features") or []:
            coords = (feat.get("geometry") or {}).get("coordinates") or []
            if len(coords) < 2:
                continue
            p = feat.get("properties") or {}
            cong_raw = p.get("tmc_congestion_ratio")
            try:
                cong_val = float(cong_raw) if cong_raw not in (None, "") else 0.0
            except (TypeError, ValueError):
                cong_val = 0.0
            roads.append(
                {
                    "od_id": str(p.get("od_id") or ""),
                    "layer": str(p.get("layer") or "layer1"),
                    "start": str(p.get("start_region") or ""),
                    "end": str(p.get("end_region") or ""),
                    "dis_km": round(float(p.get("get_dis") or 0) / 1000.0, 1),
                    "tm_min": round(float(p.get("get_tm") or 0) / 60.0, 1),
                    "speed": str(p.get("speed_kmh") or ""),
                    "cong_pct": round(cong_val * 100.0, 1),
                    "roads": str(p.get("major_roads") or ""),
                    "switched": p.get("route_switched", ""),
                    "coords": _decimate_coords_latlon(coords, max_pts=200),
                }
            )

        # 读取对应的 tmcs 文件，提取非畅通异常路段（缓行 / 拥堵 / 严重拥堵）
        stem = latest_poly.name.replace("-polyline.geojson.gz", "").replace("-polyline.geojson", "")
        tmc_candidates = [
            geo_dir / f"{stem}-tmcs.geojson.gz",
            geo_dir / f"{stem}-tmcs.geojson",
        ]
        tmc_file = next((c for c in tmc_candidates if c.is_file()), None)
        if tmc_file is not None:
            try:
                tfc = _load_geojson_any(tmc_file)
                for feat in tfc.get("features") or []:
                    p = feat.get("properties") or {}
                    st = str(p.get("tmc_status") or "")
                    if st not in ("缓行", "拥堵", "严重拥堵"):
                        continue
                    coords = (feat.get("geometry") or {}).get("coordinates") or []
                    if len(coords) < 2:
                        continue
                    tmc_alerts.append(
                        {
                            "status": st,
                            "road": str(p.get("road_name") or ""),
                            "dist": int(p.get("tmc_distance") or 0),
                            "od": f"{p.get('start_region', '')}->{p.get('end_region', '')}",
                            "coords": _decimate_coords_latlon(coords, max_pts=25),
                        }
                    )
                    if len(tmc_alerts) >= 2500:
                        break
            except Exception:
                pass

    contours, sm_meta = _parse_shakemap_contours_gcj02(event_dir)
    epi_lon_gcj, epi_lat_gcj = wgs84_to_gcj02(float(event["lon"]), float(event["lat"]))

    hub = str(event.get("hub") or "")
    node_list = []
    for _, row in nodes_df.iterrows():
        node_list.append(
            {
                "name": str(row["name"]),
                "lat": float(row["lat"]),
                "lon": float(row["lon"]),
                "prefecture": str(row["prefecture"]),
                "role": str(row["role"]),
                "is_hub": str(row["name"]) == hub,
            }
        )

    depth = event.get("depth_km")
    depth_text = f"，震源深度 {depth} km" if depth not in (None, "") else ""
    max_mmi = (sm_meta or {}).get("max_mmi")
    if max_mmi in (None, "") and contours:
        max_mmi = contours[-1]["value"]

    return {
        "title": f"{event['name']} M{event['mag']} 真实采集路网与地震烈度叠加图",
        "event": event,
        "snapshotTime": snapshot_time or "暂无路网快照",
        "epicenterGcj": [epi_lat_gcj, epi_lon_gcj],
        "epicenterDetail": (
            f"{event.get('origin_time') or event.get('when')} {event.get('location') or event['name']} "
            f"M{event['mag']}（WGS-84: {event['lat']}, {event['lon']}{depth_text}）"
        ),
        "nodes": node_list,
        "roads": roads,
        "tmcAlerts": tmc_alerts,
        "contours": contours,
        "maxMmi": max_mmi,
        "shakemapMeta": sm_meta,
    }


def render_road_intensity_map_html(event_dir: Path) -> str:
    payload = build_road_intensity_payload(event_dir)
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    has_sm = bool(payload["contours"])
    sm_note = (
        f"USGS ShakeMap 已叠加（最高 MMI <b>{payload['maxMmi']}</b>，已由 WGS-84 转 GCJ-02 精准对齐）"
        if has_sm
        else "暂未获取到 USGS ShakeMap（已叠加震中 20/50/100 km 距离参考圈）"
    )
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
      box-shadow: 0 2px 10px rgba(15,23,42,0.12);
    }}
    .panel h1 {{ margin: 0 0 4px; font-size: 14px; font-weight: 700; }}
    .panel p {{ margin: 0 0 6px; color: #475467; }}
    .sec {{ font-weight: 600; margin: 7px 0 3px; font-size: 11.5px; color: #334155; }}
    .legend-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 3px 8px; }}
    .legend-row {{ display: flex; align-items: center; gap: 6px; margin: 2px 0; }}
    .sw {{ width: 16px; height: 4px; flex: 0 0 auto; border-radius: 2px; }}
    .sw.box {{ height: 10px; opacity: 0.45; border: 1.5px solid currentColor; }}
    .btns {{ margin-top: 8px; display: flex; gap: 5px; flex-wrap: wrap; }}
    .btns button {{
      border: 1px solid #cbd5e1; background: #fff; padding: 4px 8px; border-radius: 5px;
      font-size: 11.5px; cursor: pointer; color: #1e293b;
    }}
    .btns button:hover {{ background: #f1f5f9; }}
    .btns button.active {{ background: #1d4ed8; color: #fff; border-color: #1d4ed8; }}
    .od-label {{
      background: rgba(255,255,255,0.9); border: 1px solid #475569; color: #0f172a;
      padding: 1px 5px; font-size: 11px; font-weight: 600; white-space: nowrap; box-shadow: none;
    }}
    .mmi-label {{
      background: rgba(15,23,42,0.78); border: none; color: #fff;
      padding: 1px 5px; font-size: 10.5px; font-weight: 700; border-radius: 3px; box-shadow: none;
    }}
    .leaflet-tooltip.od-label, .leaflet-tooltip.mmi-label {{ box-shadow: none; }}
  </style>
</head>
<body>
  <div id="map"></div>
  <div class="panel">
    <h1>{payload["title"]}</h1>
    <p>路网快照：<b id="snap-time"></b><br/>真实路径 <b id="n-roads"></b> 条 · 异常拥堵段 <b id="n-tmc"></b> 段<br/>{sm_note}</p>

    <div class="sec">路网着色模式</div>
    <div class="btns" style="margin-top:2px;">
      <button type="button" id="mode-cong" class="active">按拥堵占比着色</button>
      <button type="button" id="mode-layer">按 OD 层级着色</button>
    </div>

    <div class="sec">图例说明</div>
    <div class="legend-grid">
      <div class="legend-row"><span class="sw" style="background:#16a34a"></span>畅通 (&lt;5%)</div>
      <div class="legend-row"><span class="sw" style="background:#eab308"></span>轻度 (5-15%)</div>
      <div class="legend-row"><span class="sw" style="background:#f97316"></span>中度 (15-30%)</div>
      <div class="legend-row"><span class="sw" style="background:#dc2626"></span>高拥堵 (&ge;30%)</div>
      <div class="legend-row"><span class="sw box" style="background:#0284c7;color:#0284c7"></span>MMI III-IV</div>
      <div class="legend-row"><span class="sw box" style="background:#f59e0b;color:#f59e0b"></span>MMI V</div>
      <div class="legend-row"><span class="sw box" style="background:#ea580c;color:#ea580c"></span>MMI VI</div>
      <div class="legend-row"><span class="sw box" style="background:#b91c1c;color:#b91c1c"></span>MMI VII-VIII+</div>
    </div>

    <div class="btns">
      <button type="button" id="btn-epi">聚焦震中</button>
      <button type="button" id="btn-sm">聚焦烈度区</button>
      <button type="button" id="btn-all">全部路网</button>
    </div>
  </div>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const DATA = {data_json};
    document.getElementById("snap-time").textContent = DATA.snapshotTime;
    document.getElementById("n-roads").textContent = DATA.roads.length;
    document.getElementById("n-tmc").textContent = DATA.tmcAlerts.length;

    const map = L.map("map", {{ zoomControl: true, preferCanvas: true }});
    L.control.scale({{ metric: true, imperial: false, position: "bottomleft", maxWidth: 220 }}).addTo(map);

    const amapRoad = L.tileLayer(
      "https://webrd0{{s}}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={{x}}&y={{y}}&z={{z}}",
      {{ subdomains: "1234", maxZoom: 18, attribution: "&copy; 高德地图" }}
    );
    const sat = L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}",
      {{ maxZoom: 18, attribution: "Tiles &copy; Esri" }}
    );
    amapRoad.addTo(map);

    const intensityGroup = L.layerGroup().addTo(map);
    const roadGroup = L.layerGroup().addTo(map);
    const tmcGroup = L.layerGroup().addTo(map);
    const nodeGroup = L.layerGroup().addTo(map);

    const smBounds = [];
    if (DATA.contours.length > 0) {{
      DATA.contours.forEach(function (c) {{
        (c.rings || []).forEach(function (ring) {{
          L.polygon(ring, {{
            color: c.color,
            weight: 0,
            fillColor: c.color,
            fillOpacity: 0.14,
            interactive: false
          }}).addTo(intensityGroup);
        }});
        (c.lines || []).forEach(function (line) {{
          line.forEach(pt => smBounds.push(pt));
          const pl = L.polyline(line, {{
            color: c.color,
            weight: c.value >= 6.0 ? 2.6 : 1.8,
            opacity: 0.9,
            dashArray: (c.value % 1 !== 0) ? "4 4" : null
          }}).bindPopup("<b>USGS ShakeMap 烈度等值线</b><br>MMI " + c.value.toFixed(1) + "（" + c.roman + " 度）");
          pl.addTo(intensityGroup);
          if (c.value % 1 === 0 && line.length > 4) {{
            const mid = line[Math.floor(line.length / 2)];
            L.circleMarker(mid, {{ radius: 0, opacity: 0, fillOpacity: 0 }})
              .bindTooltip("MMI " + c.value.toFixed(0) + " (" + c.roman + ")", {{
                permanent: true, direction: "center", className: "mmi-label"
              }}).addTo(intensityGroup);
          }}
        }});
      }});
    }} else {{
      [20000, 50000, 100000].forEach(function (r, idx) {{
        L.circle(DATA.epicenterGcj, {{
          radius: r,
          color: ["#b91c1c", "#ea580c", "#f59e0b"][idx],
          weight: 1.5,
          dashArray: idx === 0 ? null : "6 4",
          fillColor: "#dc2626",
          fillOpacity: idx === 0 ? 0.12 : 0.04
        }}).bindPopup("震中距 " + (r / 1000) + " km 参考圈").addTo(intensityGroup);
      }});
    }}

    function congColor(pct) {{
      if (pct >= 30) return "#dc2626";
      if (pct >= 15) return "#f97316";
      if (pct >= 5) return "#eab308";
      return "#16a34a";
    }}
    function layerColor(layer) {{
      if (layer === "layer1") return "#b42318";
      if (layer === "layer2") return "#175cd3";
      return "#067647";
    }}

    const roadLayers = [];
    const allPts = [DATA.epicenterGcj];
    DATA.roads.forEach(function (r) {{
      r.coords.forEach(pt => allPts.push(pt));
      const swTxt = r.switched === 1 ? "<br><b style='color:#b45309'>本轮发生改道</b>" : "";
      const pl = L.polyline(r.coords, {{
        color: congColor(r.cong_pct),
        weight: r.layer === "layer1" ? 3.5 : 2.5,
        opacity: 0.82
      }}).bindPopup(
        "<b>" + r.od_id + " " + r.start + " &rarr; " + r.end + "</b> (" + r.layer + ")<br>" +
        "距离: " + r.dis_km + " km · 耗时: " + r.tm_min + " 分钟 · 时速: " + r.speed + " km/h<br>" +
        "非畅通占比: <b>" + r.cong_pct + "%</b>" +
        (r.roads ? "<br>主干道: " + r.roads : "") + swTxt
      );
      pl._meta = r;
      pl.addTo(roadGroup);
      roadLayers.push(pl);
    }});

    DATA.tmcAlerts.forEach(function (seg) {{
      const col = seg.status === "严重拥堵" ? "#991b1b" : (seg.status === "拥堵" ? "#dc2626" : "#f59e0b");
      L.polyline(seg.coords, {{
        color: col,
        weight: seg.status === "缓行" ? 4.5 : 6,
        opacity: 0.95
      }}).bindPopup(
        "<b>实时路况：" + seg.status + "</b><br>道路: " + (seg.road || "未命名路段") +
        "<br>长度: " + seg.dist + " m<br>所属 OD: " + seg.od
      ).addTo(tmcGroup);
    }});

    L.circleMarker(DATA.epicenterGcj, {{
      radius: 8, color: "#7f1d1d", weight: 2.5, fillColor: "#ef4444", fillOpacity: 1
    }}).bindPopup("<b>震中（GCJ-02对齐）</b><br>" + DATA.epicenterDetail)
      .bindTooltip("震中 M" + DATA.event.mag, {{ permanent: true, direction: "left", className: "od-label" }})
      .addTo(nodeGroup);

    DATA.nodes.forEach(function (n) {{
      allPts.push([n.lat, n.lon]);
      L.circleMarker([n.lat, n.lon], {{
        radius: n.is_hub ? 7 : 5,
        color: n.is_hub ? "#b42318" : "#1e293b",
        weight: 2,
        fillColor: n.is_hub ? "#fecaca" : "#fff",
        fillOpacity: 1
      }}).bindPopup("<b>" + n.name + "</b> (" + n.prefecture + ")<br>" + n.role)
        .bindTooltip(n.name, {{ permanent: n.is_hub, direction: "right", offset: [6, 0], className: "od-label" }})
        .addTo(nodeGroup);
    }});

    L.control.layers(
      {{ "高德街道图": amapRoad, "Esri 卫星图": sat }},
      {{
        "地震烈度 (USGS MMI)": intensityGroup,
        "真实采集路网": roadGroup,
        "异常拥堵路段 (缓行/拥堵)": tmcGroup,
        "县级节点与震中": nodeGroup
      }}
    ).addTo(map);

    document.getElementById("mode-cong").onclick = function () {{
      this.classList.add("active");
      document.getElementById("mode-layer").classList.remove("active");
      roadLayers.forEach(pl => pl.setStyle({{ color: congColor(pl._meta.cong_pct) }}));
    }};
    document.getElementById("mode-layer").onclick = function () {{
      this.classList.add("active");
      document.getElementById("mode-cong").classList.remove("active");
      roadLayers.forEach(pl => pl.setStyle({{ color: layerColor(pl._meta.layer) }}));
    }};

    document.getElementById("btn-epi").onclick = function () {{ map.setView(DATA.epicenterGcj, 9); }};
    document.getElementById("btn-sm").onclick = function () {{
      if (smBounds.length) map.fitBounds(smBounds, {{ padding: [30, 30] }});
      else map.setView(DATA.epicenterGcj, 8);
    }};
    document.getElementById("btn-all").onclick = function () {{
      if (allPts.length) map.fitBounds(allPts, {{ padding: [30, 30] }});
    }};

    if (allPts.length > 1) map.fitBounds(allPts, {{ padding: [30, 30] }});
    else map.setView(DATA.epicenterGcj, 8);
  </script>
</body>
</html>
"""


def write_road_intensity_map(event_dir: Path) -> Path:
    out_path = event_dir / "data" / "road_intensity_map.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_road_intensity_map_html(event_dir), encoding="utf-8")
    return out_path
