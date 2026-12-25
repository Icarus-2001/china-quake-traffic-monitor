# -*- coding: utf-8 -*-
"""命令行入口：守护运行、历史震例演练、手动触发、状态查询与底表刷新。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta
from pathlib import Path

import pandas as pd

from app.aux_collectors import collect_weather_snapshot, sync_usgs_shakemap
from app.config import load_settings
from app.map_renderer import write_od_map
from app.notifier import Notifier
from app.od_builder import build_event_plan, load_gazetteer, refresh_gazetteer
from app.quake_sources import QuakeEvent, QuakeFeedManager, is_china_target_quake
from app.scheduler import MonitorEngine
from app.state_store import StateStore
from app.timeutil import format_dt, next_aligned_slot, now_beijing, parse_beijing_time


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


def cmd_daemon(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    engine = MonitorEngine(settings)
    return engine.run_forever(start_http=not args.no_http)


def cmd_poll_once(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    engine = MonitorEngine(settings)
    summary = engine.poll_once(force_full=True, run_initial_round=not args.no_collect)
    print(f"轮询完成：{summary}")
    return 0


def cmd_list_ceic(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    gazetteer = load_gazetteer(settings.gazetteer_path, include_taiwan=settings.include_taiwan)
    mgr = QuakeFeedManager(settings)
    events, source, _changed, note = mgr.poll(force_full=True)
    if note:
        print(f"[提示] {note}")
    matched = []
    for q in events:
        if q.magnitude < args.min_mag:
            continue
        ok, reason, _nearest, _dist = is_china_target_quake(q, gazetteer, settings)
        if ok or args.all_global:
            matched.append((q, ok, reason))
    print(f"地震源={source}，共 {len(events)} 条目录；满足 M>={args.min_mag:.1f} 的目标地震 {len(matched)} 条：")
    for q, ok, reason in matched[: args.limit]:
        flag = "中国目标" if ok else "境外/忽略"
        print(
            f"  {q.quake_id:<22} | {q.origin_time_str} | M{q.magnitude:<4.1f} | "
            f"({q.lat:6.2f}, {q.lon:7.2f}) | {q.location} [{flag}]"
        )
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    gazetteer = load_gazetteer(settings.gazetteer_path, include_taiwan=settings.include_taiwan)
    mgr = QuakeFeedManager(settings)
    events, source, _changed, note = mgr.poll(force_full=True)
    if note:
        print(f"[提示] {note}")
    if not events:
        print("未能从地震源获取任何目录数据。", file=sys.stderr)
        return 1

    target: QuakeEvent | None = None
    if args.quake_id:
        for q in events:
            if q.quake_id == args.quake_id:
                target = q
                break
        if target is None:
            print(f"未在当前目录中找到 quake_id={args.quake_id}", file=sys.stderr)
            return 1
    else:
        for q in events:
            if q.magnitude >= settings.min_magnitude:
                ok, _r, _n, _d = is_china_target_quake(q, gazetteer, settings)
                if ok:
                    target = q
                    break
        if target is None:
            print(f"目录中暂无满足 M>={settings.min_magnitude:.1f} 的中国大陆目标地震。", file=sys.stderr)
            return 1

    store_tmp = StateStore(settings.db_path)
    active_strategy = (
        args.strategy
        if getattr(args, "strategy", "auto") in {"legacy", "v2_hybrid"}
        else (store_tmp.get_meta("od_strategy", "").strip() or settings.od_strategy)
    )
    meta, counties, od = build_event_plan(target, gazetteer, settings, od_strategy=active_strategy)
    counts = od["layer"].value_counts().to_dict()
    print("=" * 64)
    print(f"演练地震（来源 {source}，建网方案 {meta['od_strategy']}）：{target.quake_id}")
    print(
        f"  时间：{target.origin_time_str} | 震级：M{target.magnitude:.1f} | "
        f"位置：{target.location}（{target.lat}, {target.lon}，深 {target.depth_km} km）"
    )
    print(
        f"  自动枢纽：{meta['hub']} | 目录名：{meta['folder_name']} | "
        f"节点数：{len(counties)} | OD：{len(od)} 对 "
        f"(L0={counts.get('layer0', 0)}, L1={counts.get('layer1', 0)}, L2={counts.get('layer2', 0)}, L3={counts.get('layer3', 0)})"
    )
    print("  最近的 10 个县：")
    for row in counties.head(10).itertuples(index=False):
        print(f"    {float(row.dist_km):6.1f} km  {row.label:<8}  {row.prefecture} ({row.province})")
    print("=" * 64)

    if args.dry_run:
        print("[dry-run] 未写入目录，未消耗高德配额。去掉 --dry-run 可真实建网与生成 od_map.html。")
        return 0

    engine = MonitorEngine(settings, gazetteer=gazetteer)
    do_collect = args.collect_limit != 0
    ev = engine.activate_quake(
        target,
        run_initial_round=do_collect,
        collect_limit=max(0, args.collect_limit),
        verbose=True,
        od_strategy=active_strategy,
    )
    event_dir = settings.events_dir / str(ev["folder_name"])
    print(f"演练已写入目录：{event_dir}")
    print(f"OD 交互地图：{event_dir / 'data' / 'od_map.html'}")
    if not do_collect:
        print("（--collect-limit 0：仅建网与出图，未请求高德 API。）")
    return 0


def cmd_trigger(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    origin_dt = parse_beijing_time(args.when) if args.when else now_beijing()
    quake = QuakeEvent(
        quake_id=f"MANUAL.{origin_dt.strftime('%Y%m%d%H%M%S')}",
        source="manual",
        origin_time=origin_dt,
        magnitude=args.mag,
        lat=args.lat,
        lon=args.lon,
        depth_km=args.depth_km,
        location=args.name,
        is_reviewed=True,
    )
    engine = MonitorEngine(settings)
    do_collect = args.collect_limit != 0
    ev = engine.activate_quake(
        quake,
        run_initial_round=do_collect,
        collect_limit=max(0, args.collect_limit),
        verbose=True,
    )
    print(f"已手动纳入托管：{ev['event_key']} -> {settings.events_dir / ev['folder_name']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    store = StateStore(settings.db_path)
    usage = store.get_quota_summary()
    events = store.list_events()
    print(f"北京时间：{format_dt(now_beijing())}")
    print(f"触发阈值：M >= {settings.min_magnitude:.1f} | 高德 Key：{'已加载(' + settings.amap_key_source + ')' if settings.amap_key else '缺失'}")
    print(f"最近轮询：{store.get_meta('last_poll_at', '未运行')}（源={store.get_meta('last_poll_source', '-')}, {store.get_meta('last_poll_note', '-')}）")
    print(
        f"高德调用：今日 {usage['day_total']}/{settings.daily_quota_budget} | "
        f"本月 {usage['month_total']}/{settings.monthly_quota_budget}"
    )
    print(f"托管事件（{len(events)}）：")
    for ev in events:
        print(
            f"  [{ev['status']:<8}] {ev['event_key']} | {ev['location']} M{ev['magnitude']} | "
            f"枢纽={ev['hub']} {ev['od_count']}对 | OK={ev['rounds_ok']} FAIL={ev['rounds_fail']} | "
            f"下次={ev['next_run_at']} | 到期={ev['expires_at']}"
        )
    return 0


def cmd_set_status(args: argparse.Namespace, new_status: str) -> int:
    settings = load_settings(env_file=args.env_file)
    store = StateStore(settings.db_path)
    ev = store.get_event(args.event_key)
    if ev is None:
        print(f"未找到事件：{args.event_key}", file=sys.stderr)
        return 1
    store.update_event_fields(args.event_key, status=new_status)
    print(f"已将 {args.event_key} 状态更新为 {new_status}")
    return 0


def cmd_test_notify(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    notifier = Notifier(settings)
    if not notifier.enabled_channels:
        print("未配置任何告警渠道（请在 .env 设置 PUSHPLUS_TOKEN / SERVERCHAN_KEY / WEBHOOK_URL）。", file=sys.stderr)
        return 1
    res = notifier.send(
        "【测试】中国地震交通自动追踪告警通道正常",
        f"时间：{format_dt(now_beijing())}（北京时间）\n触发阈值：M >= {settings.min_magnitude:.1f}\n"
        f"已启用渠道：{', '.join(notifier.enabled_channels)}",
    )
    print("推送结果：", ", ".join(res))
    return 0 if any(":OK" in r for r in res) else 1


def cmd_refresh_gazetteer(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    if not settings.amap_key:
        print("缺少 AMAP_KEY，无法刷新全国县级底表。", file=sys.stderr)
        return 1
    df = refresh_gazetteer(settings.gazetteer_path, settings.amap_key)
    print(f"已刷新全国县级单位 {len(df)} 个 -> {settings.gazetteer_path}")
    return 0


def cmd_set_interval(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    store = StateStore(settings.db_path)
    ev = store.get_event(args.event_key)
    if ev is None:
        print(f"未找到事件：{args.event_key}", file=sys.stderr)
        return 1
    raw = str(args.hours).strip().lower()
    if raw in {"auto", "default", "none", "0"}:
        store.update_event_fields(args.event_key, interval_override_hours=None)
        ev_json = settings.events_dir / str(ev["folder_name"]) / "event.json"
        if ev_json.is_file():
            data = json.loads(ev_json.read_text(encoding="utf-8"))
            data.pop("interval_hours", None)
            ev_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已将 {args.event_key} 恢复为自动分阶段采集频率。")
        return 0
    try:
        hours = float(raw)
    except ValueError:
        print("频率参数请填写小时数（如 0.5、1、2）或 auto。", file=sys.stderr)
        return 1
    if not (0.25 <= hours <= 24.0):
        print("频率范围须在 0.25 到 24 小时之间。", file=sys.stderr)
        return 1
    next_run = next_aligned_slot(now_beijing() + timedelta(seconds=1), interval_hours=hours)
    store.update_event_fields(
        args.event_key,
        interval_override_hours=hours,
        next_run_at=format_dt(next_run),
    )
    print(f"已将 {args.event_key} 采集间隔设为每 {hours:g} 小时一轮，下次采集：{format_dt(next_run)}")
    return 0


def cmd_extend(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    store = StateStore(settings.db_path)
    ev = store.get_event(args.event_key)
    if ev is None:
        print(f"未找到事件：{args.event_key}", file=sys.stderr)
        return 1
    base = max(now_beijing(), parse_beijing_time(str(ev["expires_at"])))
    new_exp = base + timedelta(days=args.days)
    store.update_event_fields(args.event_key, expires_at=format_dt(new_exp), status="active")
    print(f"已将 {args.event_key} 追踪截止延长至 {format_dt(new_exp)}（状态：active）")
    return 0


def cmd_rebuild_map(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    store = StateStore(settings.db_path)
    ev = store.get_event(args.event_key)
    if ev is None:
        print(f"未找到事件：{args.event_key}", file=sys.stderr)
        return 1
    event_dir = settings.events_dir / str(ev["folder_name"])
    od_path = event_dir / "od" / "od.csv"
    if not od_path.is_file():
        print(f"找不到 OD 文件：{od_path}", file=sys.stderr)
        return 1
    od_count = int(len(pd.read_csv(od_path)))
    ev_json = event_dir / "event.json"
    if ev_json.is_file():
        data = json.loads(ev_json.read_text(encoding="utf-8"))
        data["od_count"] = od_count
        ev_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    store.update_event_fields(args.event_key, od_count=od_count)
    out_map = write_od_map(event_dir)
    print(f"已按最新 od.csv（{od_count} 对 OD）重绘地图 -> {out_map}")
    return 0


def cmd_probe_key(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    engine = MonitorEngine(settings)
    ok, msg = engine.probe_amap_key_once()
    print(f"高德 Key 探活：{msg}")
    return 0 if ok else 1


def cmd_collect_now(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    engine = MonitorEngine(settings)
    ev = engine.store.get_event(args.event_key)
    if ev is None:
        print(f"未找到事件：{args.event_key}", file=sys.stderr)
        return 1
    res = engine.execute_event_round(
        args.event_key,
        collect_limit=max(0, args.limit),
        verbose=True,
        advance_schedule=False,
    )
    if res is None:
        return 1
    print(f"完成：{res.ok_count}/{res.total_count} OK -> {res.csv_path}")
    return 0 if res.ok_count > 0 else 2


def cmd_import_event(args: argparse.Namespace) -> int:
    """将已有独立事件目录（如旧版会宁 nas_docker）无损导入统一监控托管。"""
    settings = load_settings(env_file=args.env_file)
    event_dir = settings.events_dir / args.folder_name
    ev_json_path = event_dir / "event.json"
    od_path = event_dir / "od" / "od.csv"
    nodes_path = event_dir / "od" / "nodes.csv"
    if not ev_json_path.is_file() or not od_path.is_file() or not nodes_path.is_file():
        print(
            f"目录不完整，需要同时包含 event.json、od/od.csv、od/nodes.csv：{event_dir}",
            file=sys.stderr,
        )
        return 1

    ev_data = json.loads(ev_json_path.read_text(encoding="utf-8"))
    now = now_beijing()
    name = str(ev_data.get("name") or args.folder_name)
    tag = str(ev_data.get("tag") or name)
    mag = float(ev_data.get("mag") or 0.0)
    lat = float(ev_data["lat"])
    lon = float(ev_data["lon"])
    depth_km = ev_data.get("depth_km")
    hub = str(ev_data.get("hub") or name)
    raw_when = str(ev_data.get("origin_time") or ev_data.get("when") or format_dt(now))
    origin_dt = parse_beijing_time(raw_when)
    origin_time_str = format_dt(origin_dt)
    day_str = origin_dt.strftime("%Y%m%d")

    quake_id = str(args.quake_id or ev_data.get("quake_id") or f"IMPORT.{day_str}_{tag}")
    location = str(args.location or ev_data.get("location") or name)
    event_key = str(ev_data.get("event_key") or f"{day_str}_{tag}_M{mag:.1f}_import")

    od_count = int(len(pd.read_csv(od_path)))
    county_count = int(len(pd.read_csv(nodes_path)))

    # 统计已有历史 CSV 快照
    amap_dir = event_dir / "data" / "amap"
    csvs = sorted(amap_dir.glob("*.csv")) if amap_dir.is_dir() else []
    rounds_ok = len(csvs)

    # 补全 event.json 字段（不破坏原有字段）
    ev_data.update(
        {
            "event_key": event_key,
            "quake_id": quake_id,
            "source": str(ev_data.get("source") or "imported"),
            "location": location,
            "origin_time": origin_time_str,
            "folder_name": args.folder_name,
            "county_count": county_count,
            "od_count": od_count,
        }
    )
    ev_json_path.write_text(json.dumps(ev_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 自动补建交互式 OD 地图
    if not (event_dir / "data" / "od_map.html").is_file() or args.rebuild_map:
        write_od_map(event_dir)

    store = StateStore(settings.db_path)
    interval_h = float(args.interval_hours) if args.interval_hours else settings.phase1_interval_hours
    next_run = next_aligned_slot(now + timedelta(seconds=1), interval_hours=interval_h)
    expires_at = now + timedelta(days=int(args.days))

    existing = store.get_event(event_key)
    if existing is None:
        store.insert_tracked_event(
            {
                "event_key": event_key,
                "quake_id": quake_id,
                "name": name,
                "tag": tag,
                "magnitude": mag,
                "origin_time": origin_time_str,
                "lat": lat,
                "lon": lon,
                "depth_km": depth_km,
                "location": location,
                "hub": hub,
                "folder_name": args.folder_name,
                "county_count": county_count,
                "od_count": od_count,
                "status": "active",
                "started_at": origin_time_str,
                "expires_at": format_dt(expires_at),
                "next_run_at": format_dt(next_run),
                "rounds_ok": rounds_ok,
                "rounds_fail": 0,
                "in_alert": 0,
                "last_run_at": format_dt(now) if csvs else "",
                "last_summary": f"已导入历史 {rounds_ok} 轮快照" if csvs else "已导入，等待首轮",
                "last_error": "",
            }
        )
    else:
        store.update_event_fields(
            event_key,
            folder_name=args.folder_name,
            county_count=county_count,
            od_count=od_count,
            status="active",
            expires_at=format_dt(expires_at),
            next_run_at=format_dt(next_run),
            rounds_ok=max(int(existing["rounds_ok"]), rounds_ok),
        )

    if args.interval_hours:
        store.update_event_fields(event_key, interval_override_hours=float(args.interval_hours))

    store.record_seen_quake(
        quake_id=quake_id,
        source="imported",
        origin_time=origin_time_str,
        magnitude=mag,
        lat=lat,
        lon=lon,
        depth_km=depth_km,
        location=location,
        action="trigger",
        reason="手动导入已有事件目录",
        linked_event_key=event_key,
        now=now,
    )

    print(
        f"导入成功：{event_key} | {location} M{mag:.1f} | {county_count}县 {od_count}对 OD | "
        f"已继承历史 {rounds_ok} 轮 CSV | 下次整点 {format_dt(next_run)} | 追踪至 {format_dt(expires_at)}"
    )

    if not args.skip_aux:
        ok_w, msg_w = collect_weather_snapshot(
            event_dir=event_dir, lat=lat, lon=lon, now=now, open_meteo_url=settings.open_meteo_url
        )
        print(f"同期气象：{'OK' if ok_w else 'SKIP'} | {msg_w}")
        upd_sm, msg_sm = sync_usgs_shakemap(
            event_dir=event_dir,
            origin_time_str=origin_time_str,
            lat=lat,
            lon=lon,
            mag=mag,
            usgs_query_url=settings.usgs_query_url,
            now=now,
        )
        print(f"ShakeMap：{'UPDATED' if upd_sm else 'INFO'} | {msg_sm}")
    return 0


def cmd_fetch_weather(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    store = StateStore(settings.db_path)
    ev = store.get_event(args.event_key)
    if ev is None:
        print(f"未找到事件：{args.event_key}", file=sys.stderr)
        return 1
    event_dir = settings.events_dir / str(ev["folder_name"])
    ok, msg = collect_weather_snapshot(
        event_dir=event_dir,
        lat=float(ev["lat"]),
        lon=float(ev["lon"]),
        open_meteo_url=settings.open_meteo_url,
    )
    print(f"小时级气象采集：{'OK' if ok else 'FAIL'} | {msg}")
    return 0 if ok else 1


def cmd_fetch_shakemap(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    store = StateStore(settings.db_path)
    ev = store.get_event(args.event_key)
    if ev is None:
        print(f"未找到事件：{args.event_key}", file=sys.stderr)
        return 1
    event_dir = settings.events_dir / str(ev["folder_name"])
    updated, msg = sync_usgs_shakemap(
        event_dir=event_dir,
        origin_time_str=str(ev["origin_time"]),
        lat=float(ev["lat"]),
        lon=float(ev["lon"]),
        mag=float(ev["magnitude"]),
        usgs_query_url=settings.usgs_query_url,
    )
    print(f"USGS ShakeMap 同步：{'UPDATED' if updated else 'INFO'} | {msg}")
    return 0


def cmd_healthcheck(args: argparse.Namespace) -> int:
    settings = load_settings(env_file=args.env_file)
    store = StateStore(settings.db_path)
    hb = store.get_meta("heartbeat_at", "")
    if not hb:
        print("UNHEALTHY: no heartbeat yet", file=sys.stderr)
        return 1
    age_s = (now_beijing() - parse_beijing_time(hb)).total_seconds()
    if age_s > args.max_age_seconds:
        print(f"UNHEALTHY: heartbeat stale ({age_s:.0f}s > {args.max_age_seconds}s)", file=sys.stderr)
        return 1
    print(f"OK: heartbeat {hb} ({age_s:.0f}s ago)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.main",
        description="中国地震道路通行自动追踪系统（单高德 Key 自动化监控采集）",
    )
    parser.add_argument("--env-file", type=Path, default=None, help="指定 .env 文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser("daemon", help="启动持续监控与自动采集守护进程")
    p_daemon.add_argument("--no-http", action="store_true", help="不启动本地只读状态页")

    p_poll = sub.add_parser("poll-once", help="立即轮询一次中国地震台网并评估新地震")
    p_poll.add_argument("--no-collect", action="store_true", help="若触发新震仅建网，不立即请求高德")

    p_list = sub.add_parser("list-ceic", help="查看中国地震台网当前目录中满足阈值的目标地震")
    p_list.add_argument("--min-mag", type=float, default=5.5, help="筛选震级下限（默认 5.5）")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--all-global", action="store_true", help="同时列出全球地震")

    p_sim = sub.add_parser("simulate", help="用台网真实历史地震端到端演练自动建网、出图与小样本采集")
    p_sim.add_argument("--quake-id", default="", help="指定 CEIC 事件 ID（如 CC.20261214052716.9）")
    p_sim.add_argument("--dry-run", action="store_true", help="只打印建网方案，不写文件、不调高德")
    p_sim.add_argument(
        "--collect-limit",
        type=int,
        default=0,
        help="建网后首轮采集条数：0=不调高德（默认），3=只采前3条验通Key，-1=采集全部OD",
    )
    p_sim.add_argument(
        "--strategy",
        choices=("auto", "legacy", "v2_hybrid"),
        default="auto",
        help="演练建网方案：auto（跟看板/.env走）| legacy（星形三层）| v2_hybrid（蜂窝+乡镇）",
    )

    p_trig = sub.add_parser("trigger", help="手动录入一次地震事件并纳入统一托管")
    p_trig.add_argument("--lat", type=float, required=True)
    p_trig.add_argument("--lon", type=float, required=True)
    p_trig.add_argument("--name", required=True)
    p_trig.add_argument("--mag", type=float, required=True)
    p_trig.add_argument("--when", default="", help="发震时刻 YYYY-MM-DD HH:MM:SS（默认当前北京时间）")
    p_trig.add_argument("--depth-km", type=float, default=10.0)
    p_trig.add_argument("--collect-limit", type=int, default=-1, help="首轮采集条数：-1=全部，0=暂不采")

    sub.add_parser("status", help="查看当前追踪状态与高德调用额度")

    for name, help_text in (
        ("pause", "暂停某个事件的定时采集"),
        ("resume", "恢复某个已暂停事件"),
        ("archive", "手动归档停止某个事件"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("event_key")

    p_int = sub.add_parser("set-interval", help="单独调整某个事件的采集间隔（小时，如 0.5 / 1 / 2 或 auto）")
    p_int.add_argument("event_key")
    p_int.add_argument("hours", help="小时数（0.25~24）或 auto")

    p_ext = sub.add_parser("extend", help="延长某个事件的自动追踪天数")
    p_ext.add_argument("event_key")
    p_ext.add_argument("days", type=int, help="顺延天数（如 14）")

    p_map = sub.add_parser("rebuild-map", help="手动修改 od/od.csv 后重新同步条数并重绘 data/od_map.html")
    p_map.add_argument("event_key")

    p_w = sub.add_parser("fetch-weather", help="立即为指定事件拉取一条 Open-Meteo 实时气象写入 data/weather.csv")
    p_w.add_argument("event_key")

    p_sm = sub.add_parser("fetch-shakemap", help="立即为指定事件查询并下载 USGS ShakeMap 至 data/shakemap/")
    p_sm.add_argument("event_key")

    p_cn = sub.add_parser("collect-now", help="立即对指定事件执行完整一轮高德采集（全部 OD + 气象 + ShakeMap）")
    p_cn.add_argument("event_key")
    p_cn.add_argument("--limit", type=int, default=0, help="仅采前 N 条（默认 0 为全部 OD）")

    p_imp = sub.add_parser("import-event", help="无损导入已有事件目录（如旧版会宁采集目录）纳入统一托管")
    p_imp.add_argument("folder_name", help="放在 events/ 下的文件夹名称，如 会宁交通采集20261214")
    p_imp.add_argument("--days", type=int, default=30, help="从今天起继续追踪的天数（默认 30 天）")
    p_imp.add_argument("--interval-hours", type=float, default=1.0, help="固定采集间隔小时数（默认 1.0 小时）")
    p_imp.add_argument("--quake-id", default="", help="可选：绑定台网编号如 CC.20261214052716.9")
    p_imp.add_argument("--location", default="", help="可选：参考地名如 甘肃白银市会宁县")
    p_imp.add_argument("--rebuild-map", action="store_true", help="强制重新生成 od_map.html")
    p_imp.add_argument("--skip-aux", action="store_true", help="导入时暂不拉取气象与 ShakeMap")

    sub.add_parser("probe-key", help="发 1 次轻量请求探活高德 AMAP_KEY 是否正常")

    p_hc = sub.add_parser("healthcheck", help="Docker 容器健康检查（心跳未超时返回 0）")
    p_hc.add_argument("--max-age-seconds", type=int, default=600)

    sub.add_parser("test-notify", help="发送一条测试告警消息")
    sub.add_parser("refresh-gazetteer", help="复用 AMAP_KEY 刷新内置全国县级底表 counties.csv")
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "daemon":
        return cmd_daemon(args)
    if args.command == "poll-once":
        return cmd_poll_once(args)
    if args.command == "list-ceic":
        return cmd_list_ceic(args)
    if args.command == "simulate":
        return cmd_simulate(args)
    if args.command == "trigger":
        return cmd_trigger(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "pause":
        return cmd_set_status(args, "paused")
    if args.command == "resume":
        return cmd_set_status(args, "active")
    if args.command == "archive":
        return cmd_set_status(args, "archived")
    if args.command == "set-interval":
        return cmd_set_interval(args)
    if args.command == "extend":
        return cmd_extend(args)
    if args.command == "rebuild-map":
        return cmd_rebuild_map(args)
    if args.command == "fetch-weather":
        return cmd_fetch_weather(args)
    if args.command == "fetch-shakemap":
        return cmd_fetch_shakemap(args)
    if args.command == "collect-now":
        return cmd_collect_now(args)
    if args.command == "import-event":
        return cmd_import_event(args)
    if args.command == "probe-key":
        return cmd_probe_key(args)
    if args.command == "healthcheck":
        return cmd_healthcheck(args)
    if args.command == "test-notify":
        return cmd_test_notify(args)
    if args.command == "refresh-gazetteer":
        return cmd_refresh_gazetteer(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
