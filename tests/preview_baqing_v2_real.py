# -*- coding: utf-8 -*-
"""用巴青 M7.0 实测 v2_hybrid（震中乡镇 + 核心5县 + Gabriel 平面蜂窝网）完整一轮真实高德采集与路网烈度图。"""

from __future__ import annotations

import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.amap_collector import collect_event_round
from app.aux_collectors import collect_weather_snapshot, sync_usgs_shakemap
from app.config import load_settings
from app.map_renderer import write_road_intensity_map
from app.od_builder import build_event_plan, load_gazetteer, materialize_event_dir
from app.quake_sources import QuakeEvent


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):
                pass


def main() -> int:
    configure_stdio()
    settings = load_settings(project_root=PROJECT_ROOT)
    if not settings.amap_key:
        print("缺少 AMAP_KEY", file=sys.stderr)
        return 1

    gazetteer = load_gazetteer(settings.gazetteer_path, include_taiwan=False)
    baqing = QuakeEvent(
        quake_id="CC.20261022224454.0",
        source="ceic",
        origin_time=datetime(2026, 10, 22, 22, 33, 39),
        magnitude=7.0,
        lat=32.40,
        lon=93.79,
        depth_km=10.0,
        location="西藏那曲市巴青县",
        is_reviewed=True,
    )

    out_root = PROJECT_ROOT / "preview_baqing_v2"
    if out_root.exists():
        shutil.rmtree(out_root)

    print("1/4 构建巴青 M7.0 v2_hybrid 网络（震中乡镇 + 核心5县 + Gabriel 平面蜂窝网）...", flush=True)
    meta, nodes, od = build_event_plan(baqing, gazetteer, settings, od_strategy="v2_hybrid", fetch_towns=True)
    ev_dir = materialize_event_dir(out_root, meta, nodes, od, datetime.now())
    counts = od["layer"].value_counts().to_dict()
    towns = nodes[nodes["node_role"] == "震中乡镇"] if "node_role" in nodes.columns else pd.DataFrame()
    print(f"  -> 节点={len(nodes)}（含震中乡镇 {len(towns)} 个），OD={len(od)} 对：{counts}", flush=True)
    if not towns.empty:
        for r in towns.itertuples(index=False):
            print(f"     {float(r.dist_km):5.1f} km  {r.label}（隶属 {r.parent_label}）", flush=True)

    print(f"\n2/4 执行完整一轮真实高德 v5 采集（共 {len(od)} 对 OD，间隔 0.4s）...", flush=True)
    t0 = time.perf_counter()
    res = collect_event_round(
        event_dir=ev_dir,
        tag=str(meta["tag"]),
        api_key=settings.amap_key,
        delay_s=settings.amap_delay_seconds,
        show_fields=settings.show_fields,
        geojson_mode=settings.geojson_mode,
        alternative_route=settings.alternative_route,
        limit=0,
        verbose=False,
    )
    elapsed = time.perf_counter() - t0
    print(f"  -> 高德采集完成：{res.ok_count}/{res.total_count} OK（耗时 {elapsed:.1f}s）", flush=True)
    if res.failure_summary:
        print("  -> 失败明细：\n" + res.failure_summary, flush=True)

    print("\n3/4 同步巴青同期气象与 USGS ShakeMap 烈度场...", flush=True)
    ok_w, msg_w = collect_weather_snapshot(ev_dir, baqing.lat, baqing.lon, open_meteo_url=settings.open_meteo_url)
    print(f"  -> 气象：{'OK' if ok_w else 'SKIP'} | {msg_w}", flush=True)
    upd_sm, msg_sm = sync_usgs_shakemap(
        ev_dir, baqing.origin_time_str, baqing.lat, baqing.lon, baqing.magnitude, usgs_query_url=settings.usgs_query_url
    )
    print(f"  -> ShakeMap：{'OK' if upd_sm else 'INFO'} | {msg_sm}", flush=True)

    print("\n4/4 生成交互式真实路网与地震烈度叠加地图...", flush=True)
    road_map = write_road_intensity_map(ev_dir)
    od_map = ev_dir / "data" / "od_map.html"
    shutil.copyfile(od_map, out_root / "od_map_v2.html")
    shutil.copyfile(road_map, out_root / "road_intensity_map_v2.html")

    df = pd.read_csv(res.csv_path)
    ok_df = df[df["status"].astype(str) == "OK"].copy()
    ok_df["get_dis"] = pd.to_numeric(ok_df["get_dis"], errors="coerce")
    ok_df["get_tm"] = pd.to_numeric(ok_df["get_tm"], errors="coerce")
    ok_df["speed_kmh"] = pd.to_numeric(ok_df["speed_kmh"], errors="coerce")
    print("\n" + "=" * 68, flush=True)
    print(f"OD 地图      ：{out_root / 'od_map_v2.html'}", flush=True)
    print(f"路网烈度图   ：{out_root / 'road_intensity_map_v2.html'} ({road_map.stat().st_size / 1024:.1f} KB)", flush=True)
    print(f"CSV 快照     ：{res.csv_path}（{len(df.columns)} 列，{res.ok_count}/{res.total_count} OK）", flush=True)
    print(
        f"路网通行概览 ：平均里程 {ok_df['get_dis'].mean()/1000:.1f} km | "
        f"平均耗时 {ok_df['get_tm'].mean()/60:.1f} 分钟 | 平均时速 {ok_df['speed_kmh'].mean():.1f} km/h",
        flush=True,
    )
    for layer_name in ("layer0", "layer1", "layer2"):
        sub = ok_df[ok_df["layer"] == layer_name]
        if not sub.empty:
            print(
                f"  - {layer_name}: {len(sub)} 对 OK | 均距 {sub['get_dis'].mean()/1000:.1f} km | "
                f"均时 {sub['get_tm'].mean()/60:.1f} 分 | 均速 {sub['speed_kmh'].mean():.1f} km/h",
                flush=True,
            )
    print("=" * 68, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
