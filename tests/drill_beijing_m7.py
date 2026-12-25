# -*- coding: utf-8 -*-
"""实战演练脚本：模拟 5 分钟后北京发生 7.0 级地震，走完真实全链路（含真实高德 v5 首轮全量采集）。

运行方式：
    python -u tests/drill_beijing_m7.py
"""

from __future__ import annotations

import gzip
import json
import shutil
import sys
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import load_settings
from app.od_builder import load_gazetteer
from app.quake_sources import CeicOfficialSource, QuakeEvent
from app.scheduler import MonitorEngine
from app.state_store import StateStore
from app.status_server import start_status_server_background
from app.timeutil import format_dt, now_beijing


class InjectableCeicFeed:
    """包装真实 CEIC 官方目录，允许在指定时间点注入模拟地震事件。"""

    def __init__(self, real_events: list[QuakeEvent]) -> None:
        self.events = list(real_events)

    def inject(self, quake: QuakeEvent) -> None:
        self.events.insert(0, quake)

    def poll(self, force_full: bool = False):
        return list(self.events), "ceic_drill", True, ""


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
    base_settings = load_settings(project_root=PROJECT_ROOT)
    if not base_settings.amap_key:
        print("缺少 AMAP_KEY，无法执行真实高德采集演练。", file=sys.stderr)
        return 1

    drill_root = PROJECT_ROOT / "drill_test_beijing_m7"
    if drill_root.exists():
        shutil.rmtree(drill_root)

    settings = replace(
        base_settings,
        events_dir=drill_root / "events",
        state_dir=drill_root / "state",
        db_path=drill_root / "state" / "monitor.db",
        log_path=drill_root / "state" / "monitor.log",
        lock_path=drill_root / "state" / "monitor.lock",
        pushplus_token="",
        serverchan_key="",
        webhook_url="",
        status_http_port=0,
    )

    gazetteer = load_gazetteer(settings.gazetteer_path, include_taiwan=settings.include_taiwan)
    print("步骤 1/5：拉取中国地震台网真实全年目录（预热防回溯基线）...", flush=True)
    real_events, _changed = CeicOfficialSource().fetch(force_full=True)
    feed = InjectableCeicFeed(real_events)
    store = StateStore(settings.db_path)
    engine = MonitorEngine(
        settings=settings,
        store=store,
        feed_manager=feed,  # type: ignore[arg-type]
        gazetteer=gazetteer,
    )

    t_boot = now_beijing()
    r_boot = engine.poll_once(now=t_boot)
    print(
        f"  -> 震前基线轮询完成：读入真实目录 {r_boot['fetched']} 条，触发 {len(r_boot['triggered'])} 条（防历史回溯正常）",
        flush=True,
    )

    # 模拟 5 分钟后北京发生 7.0 级地震，10 分钟后（CEIC 正式测定中位延迟）入库并在 60s 内被捕获
    t_quake = t_boot + timedelta(minutes=5)
    t_publish_detect = t_quake + timedelta(minutes=10, seconds=30)
    beijing_m7 = QuakeEvent(
        quake_id=f"CC.{t_publish_detect.strftime('%Y%m%d%H%M%S')}.0",
        source="ceic_drill",
        origin_time=t_quake,
        magnitude=7.0,
        lat=39.9042,
        lon=116.4074,
        depth_km=10.0,
        location="北京市东城区",
        is_reviewed=True,
    )

    print(
        f"\n步骤 2/5：注入模拟主震 [{beijing_m7.location} M7.0]，发震时间 {format_dt(t_quake)}，"
        f"模拟台网发布并被 60s 轮询捕获时间 {format_dt(t_publish_detect)}...",
        flush=True,
    )
    feed.inject(beijing_m7)

    t_start_wall = time.perf_counter()
    r_main = engine.poll_once(now=t_publish_detect, run_initial_round=True)
    round0_elapsed = time.perf_counter() - t_start_wall
    assert len(r_main["triggered"]) == 1, f"预期触发 1 次主震，实际: {r_main}"
    event_key = r_main["triggered"][0]
    ev = store.get_event(event_key)
    assert ev is not None
    event_dir = settings.events_dir / str(ev["folder_name"])
    print(f"  -> 自动建网 + 真实高德首轮全量采集完成，总耗时 {round0_elapsed:.1f} 秒", flush=True)

    # 步骤 3：60s 后重复轮询（验证幂等）+ 40 分钟后通州 5.8 级余震（验证自动归并延期）
    print("\n步骤 3/5：验证 60s 重复轮询幂等性与通州 M5.8 余震自动归并...", flush=True)
    r_dup = engine.poll_once(now=t_publish_detect + timedelta(seconds=60))
    assert r_dup["triggered"] == [] and r_dup["merged"] == [], f"重复轮询不应再触发: {r_dup}"

    t_after = t_quake + timedelta(minutes=40)
    t_after_detect = t_after + timedelta(minutes=10)
    aftershock = QuakeEvent(
        quake_id=f"CC.{t_after_detect.strftime('%Y%m%d%H%M%S')}.1",
        source="ceic_drill",
        origin_time=t_after,
        magnitude=5.8,
        lat=39.9099,
        lon=116.6564,
        depth_km=10.0,
        location="北京市通州区",
        is_reviewed=True,
    )
    feed.inject(aftershock)
    r_after = engine.poll_once(now=t_after_detect)
    assert r_after["triggered"] == [] and len(r_after["merged"]) == 1, f"余震应归并: {r_after}"
    print(f"  -> 余震归并验证通过：通州 M5.8 已写入 {event_dir / 'aftershocks.json'}，未重复建网", flush=True)

    # 步骤 4：启动状态页服务做 HTTP 200 实测
    print("\n步骤 4/5：验证本地状态页 HTTP 接口与地图直览...", flush=True)
    http_settings = replace(settings, status_http_port=18787)
    srv = start_status_server_background(http_settings, store)
    try:
        s_direct = requests.Session()
        s_direct.trust_env = False
        resp_html = s_direct.get("http://127.0.0.1:18787/", timeout=5)
        resp_api = s_direct.get("http://127.0.0.1:18787/api/status", timeout=5)
        resp_map = s_direct.get(f"http://127.0.0.1:18787/map/{ev['folder_name']}", timeout=5)
        assert resp_html.status_code == 200 and "东城" in resp_html.text
        assert resp_api.status_code == 200 and resp_api.json()["quota"]["day_total"] > 0
        assert resp_map.status_code == 200 and "L.control.scale" in resp_map.text
        print("  -> 状态页 /、/api/status、/map/<事件> 全部返回 HTTP 200", flush=True)
    finally:
        srv.shutdown()
        srv.server_close()

    # 步骤 5：输出详细采集结果统计
    print("\n步骤 5/5：北京 7.0 级模拟地震真实采集结果汇总", flush=True)
    print("=" * 72, flush=True)
    csv_files = sorted((event_dir / "data" / "amap").glob("*.csv"))
    gz_files = sorted((event_dir / "data" / "amap_geojson").glob("*.geojson.gz"))
    df = pd.read_csv(csv_files[0])
    ok_df = df[df["status"].astype(str) == "OK"].copy()
    ok_df["get_dis"] = pd.to_numeric(ok_df["get_dis"], errors="coerce")
    ok_df["get_tm"] = pd.to_numeric(ok_df["get_tm"], errors="coerce")
    ok_df["speed_kmh"] = pd.to_numeric(ok_df["speed_kmh"], errors="coerce")
    ok_df["tmc_congestion_ratio"] = pd.to_numeric(ok_df["tmc_congestion_ratio"], errors="coerce")

    layer_counts = df["layer"].value_counts().to_dict()
    quota = store.get_quota_summary(t_publish_detect)
    print(f"事件目录：{event_dir}", flush=True)
    print(f"OD 地图 ：{event_dir / 'data' / 'od_map.html'}", flush=True)
    print(f"CSV 快照：{csv_files[0]}（{len(df.columns)} 列）", flush=True)
    print(
        f"建网规模：{ev['county_count']} 个区县 | 枢纽：{ev['hub']} | {len(df)} 对有向 OD "
        f"(L1={layer_counts.get('layer1', 0)}, L2={layer_counts.get('layer2', 0)}, L3={layer_counts.get('layer3', 0)})",
        flush=True,
    )
    print(
        f"实采结果：{len(ok_df)}/{len(df)} OK（成功率 {len(ok_df) / max(1, len(df)) * 100:.1f}%）| "
        f"首轮耗时 {round0_elapsed:.1f}s | 消耗高德配额 {quota['day_total']} 次",
        flush=True,
    )
    print(
        f"路网通行概览：平均驾车距离 {ok_df['get_dis'].mean() / 1000:.1f} km | "
        f"平均耗时 {ok_df['get_tm'].mean() / 60:.1f} 分钟 | "
        f"平均时速 {ok_df['speed_kmh'].mean():.1f} km/h | "
        f"平均非畅通占比 {ok_df['tmc_congestion_ratio'].mean() * 100:.1f}%",
        flush=True,
    )
    for gf in gz_files:
        payload = json.loads(gzip.decompress(gf.read_bytes()).decode("utf-8"))
        print(
            f"GeoJSON ：{gf.name} | 要素数 {len(payload['features'])} | 压缩体积 {gf.stat().st_size / 1024:.1f} KB",
            flush=True,
        )

    print("\n前 10 条真实高德采集样例：", flush=True)
    cols = ["od_id", "layer", "start_region", "end_region", "get_dis", "get_tm", "speed_kmh", "tmc_congestion_ratio", "status"]
    print(df[cols].head(10).to_string(index=False), flush=True)

    print("\n最拥堵 Top 5 OD（按非畅通里程占比）：", flush=True)
    top_cong = ok_df.sort_values("tmc_congestion_ratio", ascending=False)[cols].head(5)
    print(top_cong.to_string(index=False), flush=True)
    print("=" * 72, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
