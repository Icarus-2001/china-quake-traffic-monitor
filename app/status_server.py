# -*- coding: utf-8 -*-
"""零依赖只读实时追踪看板：总览监控、每事件路况/气象/ShakeMap、SVG 趋势图、一键打包下载与实时日志。"""

from __future__ import annotations

import html
import io
import json
import threading
import zipfile
from datetime import timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote

import pandas as pd

from app.config import Settings, apply_runtime_overrides, sanitize_runtime_overrides
from app.map_renderer import render_road_intensity_map_html, write_od_map
from app.state_store import StateStore
from app.timeutil import format_dt, next_aligned_slot, now_beijing, parse_beijing_time

_MANUAL_COLLECT_LOCK = threading.Lock()
_MANUAL_COLLECT_RUNNING: set[str] = set()


def _safe_folder_dir(events_dir: Path, folder: str) -> Path | None:
    if not folder or "/" in folder or "\\" in folder or ".." in folder:
        return None
    root = events_dir.resolve()
    target = (events_dir / folder).resolve()
    if not str(target).startswith(str(root)) or not target.is_dir():
        return None
    return target


def _dir_size_mb(path: Path) -> float:
    if not path.is_dir():
        return 0.0
    total = 0
    for f in path.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return round(total / (1024 * 1024), 2)


def _read_tail_log(log_path: Path, max_lines: int = 40) -> list[str]:
    if not log_path.is_file():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max_lines:]
    except OSError:
        return []


def _summarize_csv_file(csv_path: Path) -> dict[str, Any] | None:
    try:
        df = pd.read_csv(csv_path)
    except Exception:
        return None
    if df.empty or "status" not in df.columns:
        return None
    total = int(len(df))
    ok_df = df[df["status"].astype(str) == "OK"].copy()
    ok = int(len(ok_df))
    mean_tm = (
        float(pd.to_numeric(ok_df["get_tm"], errors="coerce").mean())
        if ok and "get_tm" in ok_df.columns
        else None
    )
    mean_dis = (
        float(pd.to_numeric(ok_df["get_dis"], errors="coerce").mean())
        if ok and "get_dis" in ok_df.columns
        else None
    )
    mean_spd = (
        float(pd.to_numeric(ok_df["speed_kmh"], errors="coerce").mean())
        if ok and "speed_kmh" in ok_df.columns
        else None
    )
    mean_cong = (
        float(pd.to_numeric(ok_df["tmc_congestion_ratio"], errors="coerce").mean())
        if ok and "tmc_congestion_ratio" in ok_df.columns
        else None
    )
    switched = (
        int((pd.to_numeric(ok_df["route_switched"], errors="coerce") == 1).sum())
        if ok and "route_switched" in ok_df.columns
        else 0
    )
    stamp = ""
    if "query_time" in df.columns and not df["query_time"].dropna().empty:
        stamp = str(df["query_time"].dropna().iloc[0])[:16].replace("T", " ")
    else:
        stamp = csv_path.stem[3:19]
    return {
        "file": csv_path.name,
        "time": stamp,
        "ok": ok,
        "total": total,
        "mean_tm_min": round(mean_tm / 60.0, 1) if mean_tm is not None and pd.notna(mean_tm) else None,
        "mean_dis_km": round(mean_dis / 1000.0, 1) if mean_dis is not None and pd.notna(mean_dis) else None,
        "mean_speed_kmh": round(mean_spd, 1) if mean_spd is not None and pd.notna(mean_spd) else None,
        "mean_cong_pct": round(mean_cong * 100.0, 1) if mean_cong is not None and pd.notna(mean_cong) else None,
        "switched": switched,
    }


def _inspect_event_dir(event_dir: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "exists": event_dir.is_dir(),
        "size_mb": _dir_size_mb(event_dir),
        "csv_count": 0,
        "has_map": False,
        "latest_round": None,
        "first_round": None,
        "latest_weather": None,
        "shakemap": None,
        "aftershock_count": 0,
        "max_aftershock_mag": None,
    }
    if not event_dir.is_dir():
        return info

    info["has_map"] = (event_dir / "data" / "od_map.html").is_file()
    geo_dir = event_dir / "data" / "amap_geojson"
    info["has_road_map"] = geo_dir.is_dir() and (
        any(geo_dir.glob("*-polyline.geojson.gz")) or any(geo_dir.glob("*-polyline.geojson"))
    )

    amap_dir = event_dir / "data" / "amap"
    csvs = sorted(amap_dir.glob("*.csv")) if amap_dir.is_dir() else []
    info["csv_count"] = len(csvs)
    if csvs:
        info["latest_round"] = _summarize_csv_file(csvs[-1])
        info["first_round"] = _summarize_csv_file(csvs[0]) if len(csvs) > 1 else info["latest_round"]

    weather_csv = event_dir / "data" / "weather.csv"
    if weather_csv.is_file():
        try:
            wdf = pd.read_csv(weather_csv)
            if not wdf.empty:
                last = wdf.iloc[-1].to_dict()
                info["latest_weather"] = {
                    "time": str(last.get("query_time") or "")[:16],
                    "desc": str(last.get("weather_desc") or ""),
                    "temp": last.get("temperature_2m", ""),
                    "precip": last.get("precipitation_mm", ""),
                    "snow": last.get("snowfall_cm", ""),
                    "wind": last.get("wind_speed_10m_kmh", ""),
                    "vis": last.get("visibility_m", ""),
                    "rows": int(len(wdf)),
                }
        except Exception:
            pass

    sm_meta = event_dir / "data" / "shakemap" / "shakemap_meta.json"
    if sm_meta.is_file():
        try:
            meta = json.loads(sm_meta.read_text(encoding="utf-8"))
            meta["has_intensity_jpg"] = (event_dir / "data" / "shakemap" / "intensity.jpg").is_file()
            info["shakemap"] = meta
        except Exception:
            pass

    af_json = event_dir / "aftershocks.json"
    if af_json.is_file():
        try:
            items = json.loads(af_json.read_text(encoding="utf-8"))
            if isinstance(items, list) and items:
                info["aftershock_count"] = len(items)
                mags = [float(x["magnitude"]) for x in items if x.get("magnitude") not in (None, "")]
                if mags:
                    info["max_aftershock_mag"] = max(mags)
        except Exception:
            pass

    return info


def build_status_snapshot(settings: Settings, store: StateStore) -> dict[str, Any]:
    eff = apply_runtime_overrides(settings, store)
    now = now_beijing()
    meta = store.all_meta()
    hb = str((meta.get("heartbeat_at") or {}).get("value", ""))
    hb_age_s: int | None = None
    if hb:
        try:
            hb_age_s = max(0, int((now - parse_beijing_time(hb)).total_seconds()))
        except ValueError:
            hb_age_s = None

    raw_events = store.list_events()
    enriched_events: list[dict[str, Any]] = []
    total_size_mb = 0.0
    projected_daily_calls = 0
    for ev in raw_events:
        ev_dir = eff.events_dir / str(ev["folder_name"])
        live = _inspect_event_dir(ev_dir)
        total_size_mb += float(live["size_mb"])
        if ev["status"] == "active":
            interval_h = float(ev.get("interval_override_hours") or eff.phase1_interval_hours)
            projected_daily_calls += int(round(int(ev["od_count"]) * (24.0 / max(0.25, interval_h))))
        merged = dict(ev)
        merged["live"] = live
        enriched_events.append(merged)

    notify_channels = []
    if eff.pushplus_token:
        notify_channels.append("PushPlus")
    if eff.serverchan_key:
        notify_channels.append("Server酱")
    if eff.webhook_url:
        notify_channels.append("Webhook")

    has_overrides = bool((meta.get("runtime_overrides") or {}).get("value"))

    return {
        "now_beijing": format_dt(now),
        "heartbeat_age_s": hb_age_s,
        "healthy": hb_age_s is not None and hb_age_s <= 600,
        "config": {
            "min_magnitude": eff.min_magnitude,
            "poll_interval_seconds": eff.poll_interval_seconds,
            "track_days": eff.track_days,
            "phase1_days": eff.phase1_days,
            "phase1_interval_hours": eff.phase1_interval_hours,
            "phase2_interval_hours": eff.phase2_interval_hours,
            "od_strategy": eff.od_strategy,
            "counties_per_event": eff.counties_per_event,
            "max_od_per_event": eff.max_od_per_event,
            "geojson_mode": eff.geojson_mode,
            "alternative_route": eff.alternative_route,
            "enable_weather_collect": eff.enable_weather_collect,
            "enable_shakemap_sync": eff.enable_shakemap_sync,
            "monthly_quota_budget": eff.monthly_quota_budget,
            "daily_quota_budget": eff.daily_quota_budget,
            "daily_report_hour": eff.daily_report_hour,
            "amap_key_loaded": bool(eff.amap_key),
            "notify_channels": notify_channels,
            "pin_required": bool(eff.dashboard_admin_pin),
            "has_overrides": has_overrides,
        },
        "meta": meta,
        "quota": store.get_quota_summary(now),
        "projected_daily_calls": projected_daily_calls,
        "events_disk_mb": round(total_size_mb, 2),
        "events": enriched_events,
        "recent_quakes": store.recent_seen_quakes(limit=40),
        "log_tail": _read_tail_log(eff.log_path, max_lines=40),
    }


def _render_svg_sparkline(
    points: list[tuple[str, float]],
    title: str,
    unit: str,
    color: str,
    width: int = 360,
    height: int = 135,
) -> str:
    if not points:
        return f"<div class='chart-card'><div class='ck'>{html.escape(title)}</div><div class='empty'>暂无趋势数据</div></div>"
    vals = [p[1] for p in points]
    vmin = min(vals)
    vmax = max(vals)
    span = (vmax - vmin) if vmax > vmin else max(1.0, abs(vmax) * 0.1 or 1.0)
    pad_l, pad_r, pad_t, pad_b = 38, 12, 16, 24
    pw = width - pad_l - pad_r
    ph = height - pad_t - pad_b

    coords = []
    for idx, (_lbl, v) in enumerate(points):
        x = pad_l + (pw * idx / max(1, len(points) - 1)) if len(points) > 1 else pad_l + pw / 2.0
        y = pad_t + ph - ((v - vmin) / span * ph)
        coords.append((x, y))

    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    circles = "".join(
        f"<circle cx='{x:.1f}' cy='{y:.1f}' r='2.8' fill='{color}'><title>{html.escape(points[i][0])}: {points[i][1]}{html.escape(unit)}</title></circle>"
        for i, (x, y) in enumerate(coords)
    )
    first_lbl = html.escape(points[0][0][-11:])
    last_lbl = html.escape(points[-1][0][-11:])
    latest_v = points[-1][1]
    return f"""
    <div class="chart-card">
      <div class="ck">{html.escape(title)} <b style="color:{color};float:right">{latest_v}{html.escape(unit)}</b></div>
      <svg viewBox="0 0 {width} {height}" width="100%" height="{height}">
        <line x1="{pad_l}" y1="{pad_t}" x2="{width - pad_r}" y2="{pad_t}" stroke="#e2e8f0" stroke-dasharray="3,3"/>
        <line x1="{pad_l}" y1="{pad_t + ph}" x2="{width - pad_r}" y2="{pad_t + ph}" stroke="#cbd5e1"/>
        <text x="{pad_l - 4}" y="{pad_t + 4}" font-size="10" fill="#64748b" text-anchor="end">{vmax:.1f}</text>
        <text x="{pad_l - 4}" y="{pad_t + ph + 3}" font-size="10" fill="#64748b" text-anchor="end">{vmin:.1f}</text>
        <text x="{pad_l}" y="{height - 6}" font-size="10" fill="#94a3b8">{first_lbl}</text>
        <text x="{width - pad_r}" y="{height - 6}" font-size="10" fill="#94a3b8" text-anchor="end">{last_lbl}</text>
        <polyline fill="none" stroke="{color}" stroke-width="2" points="{poly}"/>
        {circles}
      </svg>
    </div>
    """


def render_dashboard_html(snapshot: dict[str, Any]) -> str:
    cfg = snapshot["config"]
    meta = snapshot["meta"]
    quota = snapshot["quota"]
    events = snapshot["events"]
    quakes = snapshot["recent_quakes"]
    log_tail = snapshot.get("log_tail") or []

    day_pct = min(100.0, quota["day_total"] / max(1, cfg["daily_quota_budget"]) * 100.0)
    month_pct = min(100.0, quota["month_total"] / max(1, cfg["monthly_quota_budget"]) * 100.0)
    active_cnt = sum(1 for e in events if e["status"] == "active")
    hb_age = snapshot.get("heartbeat_age_s")
    health_badge = (
        f"<span class='badge ok'>运行正常（{hb_age}s前心跳）</span>"
        if snapshot.get("healthy")
        else "<span class='badge warn'>等待心跳/离线</span>"
    )
    notify_text = "/".join(cfg["notify_channels"]) if cfg["notify_channels"] else "未配置"

    def mval(k: str, default: str = "-") -> str:
        return html.escape(str((meta.get(k) or {}).get("value", default)))

    event_rows = []
    for ev in events:
        status = str(ev["status"])
        badge = {"active": "ok", "paused": "warn", "archived": "muted"}.get(status, "muted")
        folder = str(ev["folder_name"])
        folder_q = quote(folder, safe="")
        live = ev.get("live") or {}

        # 最新一轮路况与相对首轮变化
        lr = live.get("latest_round")
        fr = live.get("first_round")
        if lr:
            delta_str = ""
            if fr and fr.get("mean_tm_min") and lr.get("mean_tm_min") and live.get("csv_count", 0) > 1:
                pct = (lr["mean_tm_min"] - fr["mean_tm_min"]) / fr["mean_tm_min"] * 100.0
                sign = "+" if pct >= 0 else ""
                delta_str = f" ({sign}{pct:.1f}%)"
            sw_str = f" / 改道{lr['switched']}" if lr.get("switched") else ""
            spd_txt = f"{lr['mean_speed_kmh']} km/h" if lr.get("mean_speed_kmh") is not None else "-"
            tm_txt = f"{lr['mean_tm_min']}分" if lr.get("mean_tm_min") is not None else "-"
            cong_txt = f"{lr['mean_cong_pct']}%" if lr.get("mean_cong_pct") is not None else "-"
            traffic_cell = (
                f"<div><b>{spd_txt}</b> · {tm_txt}{html.escape(delta_str)}</div>"
                f"<div class='muted-sm'>非畅通 {cong_txt} · {lr['ok']}/{lr['total']} OK{html.escape(sw_str)}</div>"
            )
        else:
            traffic_cell = "<span class='muted-sm'>待首轮采集</span>"

        # 最新同期气象
        lw = live.get("latest_weather")
        if lw:
            weather_cell = (
                f"<div><b>{html.escape(lw['desc'])} {lw['temp']}°C</b></div>"
                f"<div class='muted-sm'>降水{lw['precip']}mm · 雪{lw['snow']}cm · 风{lw['wind']}km/h</div>"
            )
        else:
            weather_cell = "<span class='muted-sm'>暂无记录</span>"

        # ShakeMap 状态
        sm = live.get("shakemap")
        if sm:
            mmi = sm.get("max_mmi")
            mmi_txt = f"MMI {mmi}" if mmi not in (None, "") else "已同步"
            img_link = (
                f" · <a href='/shakemap/{folder_q}/intensity.jpg' target='_blank'>烈度图</a>"
                if sm.get("has_intensity_jpg")
                else ""
            )
            sm_cell = (
                f"<div><span class='badge ok'>{html.escape(mmi_txt)}</span></div>"
                f"<div class='muted-sm'>v{html.escape(str(sm.get('shakemap_version') or '?'))} ({len(sm.get('downloaded_files') or [])}文件){img_link}</div>"
            )
        else:
            sm_cell = "<span class='muted-sm'>未收录/待发布</span>"

        af_cnt = int(live.get("aftershock_count") or 0)
        af_note = f"<div class='muted-sm'>余震归并 {af_cnt} 次（最大M{live['max_aftershock_mag']}）</div>" if af_cnt else ""

        actions = [f"<a href='/event/{folder_q}'>详情趋势</a>"]
        if live.get("has_map"):
            actions.append(f"<a href='/map/{folder_q}' target='_blank'>OD地图</a>")
        if live.get("has_road_map"):
            actions.append(f"<a href='/road-map/{folder_q}' target='_blank'>路网烈度图</a>")
        actions.append(f"<a href='/download/{folder_q}'>下载ZIP</a>")

        ev_key = str(ev["event_key"])
        ev_title = f"{ev['name']} M{ev['magnitude']}"
        ev_key_js = html.escape(json.dumps(ev_key, ensure_ascii=False), quote=True)
        ev_title_js = html.escape(json.dumps(ev_title, ensure_ascii=False), quote=True)
        ctrl_btns = []
        if status == "active":
            ctrl_btns.append(
                f"<button type='button' class='ctrl-btn warn' onclick='doEventAction({ev_key_js}, \"pause\", {ev_title_js})'>暂停</button>"
            )
            ctrl_btns.append(
                f"<button type='button' class='ctrl-btn muted' onclick='doEventAction({ev_key_js}, \"archive\", {ev_title_js})'>归档</button>"
            )
        else:
            ctrl_btns.append(
                f"<button type='button' class='ctrl-btn ok' onclick='doEventAction({ev_key_js}, \"resume\", {ev_title_js})'>继续</button>"
            )
            if status == "paused":
                ctrl_btns.append(
                    f"<button type='button' class='ctrl-btn muted' onclick='doEventAction({ev_key_js}, \"archive\", {ev_title_js})'>归档</button>"
                )

        event_rows.append(
            f"<tr>"
            f"<td><span class='badge {badge}'>{html.escape(status)}</span>"
            f"<div class='muted-sm'>{live.get('csv_count', 0)}轮 · {live.get('size_mb', 0)}MB</div></td>"
            f"<td><b>{html.escape(str(ev['name']))}</b> M{ev['magnitude']}"
            f"<div class='muted-sm'>{html.escape(str(ev['origin_time']))}</div>{af_note}</td>"
            f"<td>{html.escape(str(ev['hub']))} ({ev['county_count']}县/{ev['od_count']}对)"
            f"<div class='muted-sm'>下次 {html.escape(str(ev['next_run_at'])[5:16])}</div></td>"
            f"<td>{traffic_cell}</td>"
            f"<td>{weather_cell}</td>"
            f"<td>{sm_cell}</td>"
            f"<td class='actions'><div>{' · '.join(actions)}</div><div class='ctrl-row'>{''.join(ctrl_btns)}</div></td>"
            f"</tr>"
        )
    if not event_rows:
        event_rows.append(
            "<tr><td colspan='7' class='empty'>暂无自动触发事件（等待符合阈值的新地震，或运行 simulate 命令演练）</td></tr>"
        )

    quake_rows = []
    for q in quakes:
        act = str(q["action"])
        badge = {"trigger": "ok", "merge_aftershock": "warn"}.get(act, "muted")
        loc = str(q["location"])
        is_cn = "1" if any(
            loc.startswith(p)
            for p in (
                "北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江",
                "上海", "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南",
                "湖北", "湖南", "广东", "广西", "海南", "重庆", "四川", "贵州",
                "云南", "西藏", "陕西", "甘肃", "青海", "宁夏", "新疆", "台湾", "香港", "澳门",
            )
        ) else "0"
        quake_rows.append(
            f"<tr data-cn='{is_cn}' data-mag='{q['magnitude']}'>"
            f"<td>{html.escape(str(q['origin_time']))}</td>"
            f"<td><b>M{q['magnitude']}</b></td>"
            f"<td>{html.escape(loc)}</td>"
            f"<td>{html.escape(str(q['source']))}</td>"
            f"<td><span class='badge {badge}'>{html.escape(act)}</span></td>"
            f"<td>{html.escape(str(q['reason']))}</td>"
            f"</tr>"
        )
    if not quake_rows:
        quake_rows.append("<tr><td colspan='6' class='empty'>尚无地震评估记录</td></tr>")

    log_html = html.escape("\n".join(log_tail)) if log_tail else "暂无日志记录"
    daily_hr_val = "" if cfg["daily_report_hour"] is None else str(cfg["daily_report_hour"])
    sel_legacy = "selected" if cfg["od_strategy"] == "legacy" else ""
    sel_v2 = "selected" if cfg["od_strategy"] == "v2_hybrid" else ""
    sel_gz = "selected" if cfg["geojson_mode"] == "gzip" else ""
    sel_raw = "selected" if cfg["geojson_mode"] == "raw" else ""
    sel_none = "selected" if cfg["geojson_mode"] == "none" else ""
    chk_weather = "checked" if cfg["enable_weather_collect"] else ""
    chk_sm = "checked" if cfg["enable_shakemap_sync"] else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>中国地震道路通行自动追踪 — 实时监控看板</title>
  <style>
    body {{ font-family: "Segoe UI", "Microsoft YaHei", sans-serif; margin: 0; padding: 18px; background: #f8fafc; color: #0f172a; }}
    .wrap {{ max-width: 1320px; margin: 0 auto; }}
    .hdr {{ display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; margin-bottom: 6px; }}
    h1 {{ margin: 0; font-size: 20px; }}
    .sub {{ color: #475569; font-size: 12.5px; margin-bottom: 16px; line-height: 1.6; }}
    .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 12px; margin-bottom: 16px; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; }}
    .card .k {{ font-size: 12px; color: #64748b; margin-bottom: 5px; }}
    .card .v {{ font-size: 18px; font-weight: 700; }}
    .bar {{ height: 7px; background: #e2e8f0; border-radius: 4px; overflow: hidden; margin-top: 8px; }}
    .bar > div {{ height: 100%; background: #2563eb; }}
    .panel {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; margin-bottom: 16px; overflow-x: auto; }}
    .panel-hdr {{ display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }}
    h2 {{ margin: 0; font-size: 15px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #f1f5f9; vertical-align: top; }}
    th {{ background: #f8fafc; color: #334155; font-weight: 600; white-space: nowrap; }}
    .muted-sm {{ font-size: 11.5px; color: #64748b; margin-top: 2px; }}
    .empty {{ color: #94a3b8; text-align: center; padding: 18px; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11.5px; font-weight: 600; }}
    .badge.ok {{ background: #dcfce7; color: #166534; }}
    .badge.warn {{ background: #fef3c7; color: #92400e; }}
    .badge.muted {{ background: #e2e8f0; color: #475569; }}
    a {{ color: #1d4ed8; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .actions {{ white-space: nowrap; }}
    .ctrl-row {{ margin-top: 6px; display: flex; gap: 6px; }}
    .ctrl-btn {{ border: 1px solid #cbd5e1; background: #fff; padding: 2px 9px; border-radius: 5px; font-size: 11.5px; font-weight: 600; cursor: pointer; }}
    .ctrl-btn.ok {{ color: #166534; border-color: #86efac; background: #f0fdf4; }}
    .ctrl-btn.ok:hover {{ background: #dcfce7; }}
    .ctrl-btn.warn {{ color: #92400e; border-color: #fcd34d; background: #fffbeb; }}
    .ctrl-btn.warn:hover {{ background: #fef3c7; }}
    .ctrl-btn.muted {{ color: #475569; border-color: #cbd5e1; background: #f8fafc; }}
    .ctrl-btn.muted:hover {{ background: #e2e8f0; }}
    .strat-row {{ margin-top: 8px; display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }}
    .strat-btn {{ border: 1px solid #cbd5e1; background: #fff; color: #334155; padding: 3px 9px; border-radius: 6px; font-size: 11.5px; font-weight: 600; cursor: pointer; }}
    .strat-btn:hover {{ background: #f1f5f9; }}
    .strat-btn.active {{ background: #1d4ed8; color: #fff; border-color: #1d4ed8; }}
    .cfg-toggle {{ border: 1px solid #cbd5e1; background: #fff; color: #1e293b; padding: 4px 12px; border-radius: 6px; font-size: 12.5px; font-weight: 600; cursor: pointer; margin-right: 8px; }}
    .cfg-toggle:hover {{ background: #f1f5f9; }}
    .cfg-panel {{ display: none; background: #fff; border: 1px solid #93c5fd; border-radius: 8px; padding: 14px 16px; margin-bottom: 16px; }}
    .cfg-panel.open {{ display: block; }}
    .cfg-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 10px 14px; margin-top: 10px; }}
    .cfg-item label {{ display: block; font-size: 11.5px; color: #475569; margin-bottom: 4px; font-weight: 600; }}
    .cfg-item input, .cfg-item select {{ width: 100%; box-sizing: border-box; padding: 5px 8px; border: 1px solid #cbd5e1; border-radius: 5px; font-size: 13px; }}
    .cfg-quick {{ display: flex; gap: 4px; margin-top: 4px; flex-wrap: wrap; }}
    .cfg-quick button {{ border: 1px solid #cbd5e1; background: #f8fafc; padding: 1px 7px; border-radius: 4px; font-size: 11px; cursor: pointer; }}
    .cfg-quick button:hover {{ background: #e2e8f0; }}
    .cfg-actions {{ margin-top: 12px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
    .btn-save {{ border: 1px solid #1d4ed8; background: #1d4ed8; color: #fff; padding: 6px 16px; border-radius: 6px; font-size: 13px; font-weight: 600; cursor: pointer; }}
    .btn-save:hover {{ background: #1e40af; }}
    .btn-reset {{ border: 1px solid #cbd5e1; background: #fff; color: #475569; padding: 6px 12px; border-radius: 6px; font-size: 12.5px; cursor: pointer; }}
    .filter-btns button {{ border: 1px solid #cbd5e1; background: #fff; padding: 3px 10px; border-radius: 6px; font-size: 12px; cursor: pointer; margin-left: 4px; }}
    .filter-btns button.active {{ background: #1d4ed8; color: #fff; border-color: #1d4ed8; }}
    pre.logbox {{ margin: 0; background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 6px; font-size: 12px; line-height: 1.5; max-height: 260px; overflow: auto; white-space: pre-wrap; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="hdr">
      <h1>中国地震道路通行自动追踪看板</h1>
      <div>
        <button type="button" class="cfg-toggle" onclick="toggleConfigPanel()">&#9881; 调整参数</button>
        {health_badge}
      </div>
    </div>
    <div class="sub">
      北京时间：{html.escape(snapshot["now_beijing"])} |
      最近轮询：{mval("last_poll_at")}（源：{mval("last_poll_source")}，{mval("last_poll_note")}）|
      台网最新：{mval("latest_catalog_quake")} |
      高德探活：{mval("last_amap_probe")} |
      推送：{html.escape(notify_text)} | 每 30 秒自动刷新（打开设置时暂停刷新）
    </div>

    <div id="cfg-panel" class="cfg-panel">
      <div class="panel-hdr" style="margin-bottom:4px;">
        <h2>实时参数设置（保存即热生效，免重启容器，持久化保存）</h2>
        <span class="muted-sm">{"当前已启用网页热调覆盖" if cfg["has_overrides"] else "当前使用 .env 默认配置"}</span>
      </div>
      <div class="cfg-grid">
        <div class="cfg-item">
          <label for="f_min_mag">触发震级下限 (M)</label>
          <input id="f_min_mag" type="number" step="0.1" min="1.0" max="10.0" value="{cfg['min_magnitude']}" />
          <div class="cfg-quick">
            <button type="button" onclick="setMag(3.0)">3.0测试</button>
            <button type="button" onclick="setMag(5.0)">5.0</button>
            <button type="button" onclick="setMag(5.5)">5.5推荐</button>
            <button type="button" onclick="setMag(6.0)">6.0</button>
          </div>
        </div>
        <div class="cfg-item">
          <label for="f_poll_s">台网轮询间隔 (秒)</label>
          <input id="f_poll_s" type="number" step="10" min="30" max="3600" value="{cfg['poll_interval_seconds']}" />
        </div>
        <div class="cfg-item">
          <label for="f_strategy">新震默认建网方案</label>
          <select id="f_strategy">
            <option value="legacy" {sel_legacy}>星形三层 (legacy)</option>
            <option value="v2_hybrid" {sel_v2}>蜂窝+震中乡镇 (v2_hybrid)</option>
          </select>
        </div>
        <div class="cfg-item">
          <label for="f_counties">周边选县数 (5-40)</label>
          <input id="f_counties" type="number" min="5" max="40" value="{cfg['counties_per_event']}" />
        </div>
        <div class="cfg-item">
          <label for="f_max_od">单事件 OD 上限 (10-200)</label>
          <input id="f_max_od" type="number" min="10" max="200" value="{cfg['max_od_per_event']}" />
        </div>
        <div class="cfg-item">
          <label for="f_track_days">自动追踪总天数</label>
          <input id="f_track_days" type="number" min="1" max="180" value="{cfg['track_days']}" />
        </div>
        <div class="cfg-item">
          <label for="f_p1_days">阶段1高频天数</label>
          <input id="f_p1_days" type="number" min="1" max="180" value="{cfg['phase1_days']}" />
        </div>
        <div class="cfg-item">
          <label for="f_p1_h">阶段1采集间隔 (小时)</label>
          <input id="f_p1_h" type="number" step="0.5" min="0.5" max="24" value="{cfg['phase1_interval_hours']}" />
        </div>
        <div class="cfg-item">
          <label for="f_p2_h">阶段2采集间隔 (小时)</label>
          <input id="f_p2_h" type="number" step="0.5" min="0.5" max="24" value="{cfg['phase2_interval_hours']}" />
        </div>
        <div class="cfg-item">
          <label for="f_day_q">高德日护栏 (次/天)</label>
          <input id="f_day_q" type="number" step="100" min="100" max="1000000" value="{cfg['daily_quota_budget']}" />
        </div>
        <div class="cfg-item">
          <label for="f_mon_q">高德月护栏 (次/月)</label>
          <input id="f_mon_q" type="number" step="1000" min="1000" max="10000000" value="{cfg['monthly_quota_budget']}" />
        </div>
        <div class="cfg-item">
          <label for="f_geo_mode">GeoJSON 轨迹保存</label>
          <select id="f_geo_mode">
            <option value="gzip" {sel_gz}>gzip 压缩 (.geojson.gz)</option>
            <option value="raw" {sel_raw}>未压缩 (.geojson)</option>
            <option value="none" {sel_none}>不存轨迹 (仅CSV)</option>
          </select>
        </div>
        <div class="cfg-item">
          <label for="f_daily_hr">每日微信日报整点 (0-23, 留空关闭)</label>
          <input id="f_daily_hr" type="number" min="0" max="23" placeholder="留空关闭" value="{daily_hr_val}" />
        </div>
        <div class="cfg-item" style="display:flex;flex-direction:column;justify-content:center;gap:6px;padding-top:14px;">
          <label style="display:flex;align-items:center;gap:6px;margin:0;cursor:pointer;">
            <input id="f_weather" type="checkbox" style="width:auto" {chk_weather} /> 整点同步 Open-Meteo 气象
          </label>
          <label style="display:flex;align-items:center;gap:6px;margin:0;cursor:pointer;">
            <input id="f_shakemap" type="checkbox" style="width:auto" {chk_sm} /> 自动同步 USGS ShakeMap
          </label>
        </div>
      </div>
      <div class="cfg-actions">
        <button type="button" class="btn-save" onclick="saveRuntimeConfig()">保存并立即生效</button>
        <button type="button" class="btn-reset" onclick="resetRuntimeConfig()">恢复 .env 默认</button>
        <button type="button" class="btn-reset" onclick="toggleConfigPanel()">收起</button>
        <span class="muted-sm">注：新参数立刻对后续轮询与新地震生效，不破坏现有事件的 OD 结构。</span>
      </div>
    </div>

    <div class="cards">
      <div class="card">
        <div class="k">触发规则与新震建网方案（一键热切换）</div>
        <div class="v">M &ge; {cfg["min_magnitude"]} / {"Key 已加载" if cfg["amap_key_loaded"] else "缺少 Key"}</div>
        <div class="muted-sm">轮询 {cfg["poll_interval_seconds"]}s · 追踪 {cfg["track_days"]}天 · 备选{cfg["alternative_route"]}路 · 气象{"开" if cfg["enable_weather_collect"] else "关"} · ShakeMap{"开" if cfg["enable_shakemap_sync"] else "关"}</div>
        <div class="strat-row">
          <button type="button" class="strat-btn {"active" if cfg["od_strategy"] == "legacy" else ""}" onclick="switchStrategy('legacy')">星形三层 (legacy)</button>
          <button type="button" class="strat-btn {"active" if cfg["od_strategy"] == "v2_hybrid" else ""}" onclick="switchStrategy('v2_hybrid')">蜂窝+乡镇 (v2)</button>
        </div>
      </div>
      <div class="card">
        <div class="k">今日高德调用量</div>
        <div class="v">{quota["day_total"]} / {cfg["daily_quota_budget"]}</div>
        <div class="bar"><div style="width:{day_pct:.1f}%"></div></div>
        <div class="muted-sm">当前活跃事件预计日耗约 {snapshot["projected_daily_calls"]} 次</div>
      </div>
      <div class="card">
        <div class="k">本月高德调用量（15万免费上限）</div>
        <div class="v">{quota["month_total"]} / {cfg["monthly_quota_budget"]}</div>
        <div class="bar"><div style="width:{month_pct:.1f}%"></div></div>
        <div class="muted-sm">已使用 {month_pct:.1f}%（成功 {quota["month_ok"]} / 失败 {quota["month_fail"]}）</div>
      </div>
      <div class="card">
        <div class="k">追踪规模与磁盘占用</div>
        <div class="v">{active_cnt} 活跃 / {len(events)} 总事件</div>
        <div class="muted-sm">events/ 累计占用 {snapshot["events_disk_mb"]} MB · GeoJSON={cfg["geojson_mode"]}</div>
      </div>
    </div>

    <div class="panel">
      <div class="panel-hdr">
        <h2>追踪事件实时态势（{len(events)}）</h2>
        <span class="muted-sm">点击「详情趋势」查看每小时折线图、Top 拥堵/改道 OD 与气象历史</span>
      </div>
      <table>
        <thead>
          <tr><th>状态/轮数</th><th>事件与发震时刻</th><th>枢纽与排期</th><th>最新路况（相对首轮）</th><th>最新同期气象</th><th>USGS ShakeMap</th><th>操作</th></tr>
        </thead>
        <tbody>{"".join(event_rows)}</tbody>
      </table>
    </div>

    <div class="panel">
      <div class="panel-hdr">
        <h2>最近地震判定审计日志（前 {len(quakes)} 条）</h2>
        <div class="filter-btns">
          <button type="button" class="active" onclick="filterQuakes('all', this)">全部</button>
          <button type="button" onclick="filterQuakes('cn', this)">仅中国</button>
          <button type="button" onclick="filterQuakes('m4', this)">M &ge; 4.0</button>
        </div>
      </div>
      <table id="quake-table">
        <thead>
          <tr><th>发震时刻</th><th>震级</th><th>参考位置</th><th>来源</th><th>决策</th><th>说明</th></tr>
        </thead>
        <tbody>{"".join(quake_rows)}</tbody>
      </table>
    </div>

    <div class="panel">
      <div class="panel-hdr">
        <h2>实时运行日志（最近 {len(log_tail)} 行）</h2>
        <a href="/api/status" target="_blank" style="font-size:12px;">查看 JSON 接口</a>
      </div>
      <pre class="logbox">{log_html}</pre>
    </div>
  </div>
  <script>
    const PIN_REQUIRED = {"true" if cfg["pin_required"] else "false"};
    const CURRENT_STRATEGY = "{cfg["od_strategy"]}";
    let cfgPanelOpen = false;

    function toggleConfigPanel() {{
      const el = document.getElementById("cfg-panel");
      cfgPanelOpen = !el.classList.contains("open");
      el.classList.toggle("open", cfgPanelOpen);
    }}
    function setMag(val) {{
      document.getElementById("f_min_mag").value = val.toFixed(1);
    }}
    async function saveRuntimeConfig() {{
      const dailyRaw = document.getElementById("f_daily_hr").value.trim();
      const body = {{
        min_magnitude: parseFloat(document.getElementById("f_min_mag").value),
        poll_interval_seconds: parseInt(document.getElementById("f_poll_s").value, 10),
        od_strategy: document.getElementById("f_strategy").value,
        counties_per_event: parseInt(document.getElementById("f_counties").value, 10),
        max_od_per_event: parseInt(document.getElementById("f_max_od").value, 10),
        track_days: parseInt(document.getElementById("f_track_days").value, 10),
        phase1_days: parseInt(document.getElementById("f_p1_days").value, 10),
        phase1_interval_hours: parseFloat(document.getElementById("f_p1_h").value),
        phase2_interval_hours: parseFloat(document.getElementById("f_p2_h").value),
        daily_quota_budget: parseInt(document.getElementById("f_day_q").value, 10),
        monthly_quota_budget: parseInt(document.getElementById("f_mon_q").value, 10),
        geojson_mode: document.getElementById("f_geo_mode").value,
        daily_report_hour: dailyRaw === "" ? null : parseInt(dailyRaw, 10),
        enable_weather_collect: document.getElementById("f_weather").checked,
        enable_shakemap_sync: document.getElementById("f_shakemap").checked
      }};
      if (!confirm("确认保存并立即热生效上述参数？")) return;
      let pin = sessionStorage.getItem("quake_admin_pin") || "";
      if (PIN_REQUIRED && !pin) {{
        pin = prompt("请输入看板管理口令（DASHBOARD_ADMIN_PIN）：") || "";
        if (!pin) return;
      }}
      body.pin = pin;
      try {{
        const resp = await fetch("/api/config/runtime", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(body)
        }});
        const data = await resp.json();
        if (resp.status === 403) {{
          sessionStorage.removeItem("quake_admin_pin");
          alert("操作口令错误，请重试。");
          return;
        }}
        if (!resp.ok || !data.ok) {{
          alert("保存失败：" + (data.message || resp.status));
          return;
        }}
        if (PIN_REQUIRED && pin) sessionStorage.setItem("quake_admin_pin", pin);
        location.reload();
      }} catch (err) {{
        alert("请求异常：" + err);
      }}
    }}
    async function resetRuntimeConfig() {{
      if (!confirm("确认清除全部网页热调覆盖，恢复为 .env 文件里的默认参数？")) return;
      let pin = sessionStorage.getItem("quake_admin_pin") || "";
      if (PIN_REQUIRED && !pin) {{
        pin = prompt("请输入看板管理口令（DASHBOARD_ADMIN_PIN）：") || "";
        if (!pin) return;
      }}
      try {{
        const resp = await fetch("/api/config/runtime", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ reset: true, pin: pin }})
        }});
        const data = await resp.json();
        if (resp.status === 403) {{
          sessionStorage.removeItem("quake_admin_pin");
          alert("操作口令错误，请重试。");
          return;
        }}
        if (!resp.ok || !data.ok) {{
          alert("重置失败：" + (data.message || resp.status));
          return;
        }}
        if (PIN_REQUIRED && pin) sessionStorage.setItem("quake_admin_pin", pin);
        location.reload();
      }} catch (err) {{
        alert("请求异常：" + err);
      }}
    }}
    // 30 秒智能自动刷新：展开参数面板时自动暂停，防止打断输入
    setInterval(function () {{
      if (!cfgPanelOpen) location.reload();
    }}, 30000);
    async function switchStrategy(target) {{
      if (target === CURRENT_STRATEGY) return;
      const labels = {{ legacy: "星形三层 (legacy)", v2_hybrid: "蜂窝+震中乡镇 (v2_hybrid)" }};
      if (!confirm("确认将【后续新触发地震】的默认建网方案切换为：" + (labels[target] || target) + "？\\n（不会改变当前已在采事件的 OD 表）")) return;
      let pin = sessionStorage.getItem("quake_admin_pin") || "";
      if (PIN_REQUIRED && !pin) {{
        pin = prompt("请输入看板管理口令（DASHBOARD_ADMIN_PIN）：") || "";
        if (!pin) return;
      }}
      try {{
        const resp = await fetch("/api/config/od-strategy", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ od_strategy: target, pin: pin }})
        }});
        const data = await resp.json();
        if (resp.status === 403) {{
          sessionStorage.removeItem("quake_admin_pin");
          alert("操作口令错误，请重试。");
          return;
        }}
        if (!resp.ok || !data.ok) {{
          alert("切换失败：" + (data.message || resp.status));
          return;
        }}
        if (PIN_REQUIRED && pin) sessionStorage.setItem("quake_admin_pin", pin);
        location.reload();
      }} catch (err) {{
        alert("请求异常：" + err);
      }}
    }}
    async function doEventAction(eventKey, action, label, extra) {{
      const names = {{ pause: "暂停", resume: "继续", archive: "归档停止", set_interval: "调整频率", rebuild_map: "重绘地图" }};
      const actName = names[action] || action;
      if (!confirm("确认对「" + label + "」执行【" + actName + "】？")) return;
      let pin = sessionStorage.getItem("quake_admin_pin") || "";
      if (PIN_REQUIRED && !pin) {{
        pin = prompt("请输入看板管理口令（DASHBOARD_ADMIN_PIN）：") || "";
        if (!pin) return;
      }}
      try {{
        const resp = await fetch("/api/event/action", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(Object.assign({{ event_key: eventKey, action: action, pin: pin }}, extra || {{}}))
        }});
        const data = await resp.json();
        if (resp.status === 403) {{
          sessionStorage.removeItem("quake_admin_pin");
          alert("操作口令错误，请重试。");
          return;
        }}
        if (!resp.ok || !data.ok) {{
          alert("操作失败：" + (data.message || resp.status));
          return;
        }}
        if (PIN_REQUIRED && pin) sessionStorage.setItem("quake_admin_pin", pin);
        location.reload();
      }} catch (err) {{
        alert("请求异常：" + err);
      }}
    }}
    function filterQuakes(mode, btn) {{
      document.querySelectorAll('.filter-btns button').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      document.querySelectorAll('#quake-table tbody tr').forEach(tr => {{
        const cn = tr.getAttribute('data-cn');
        const mag = parseFloat(tr.getAttribute('data-mag') || '0');
        let show = true;
        if (mode === 'cn') show = (cn === '1');
        if (mode === 'm4') show = (mag >= 4.0);
        tr.style.display = show ? '' : 'none';
      }});
    }}
  </script>
</body>
</html>
"""


def render_event_detail_html(settings: Settings, store: StateStore, folder: str, event_dir: Path) -> str:
    ev_json = event_dir / "event.json"
    ev = json.loads(ev_json.read_text(encoding="utf-8")) if ev_json.is_file() else {"name": folder}
    folder_q = quote(folder, safe="")
    ev_key = str(ev.get("event_key") or "")
    db_ev = store.get_event(ev_key) if ev_key else None
    cur_status = str(db_ev["status"]) if db_ev else "unknown"
    cur_override = db_ev.get("interval_override_hours") if db_ev else None
    interval_note = f"每 {cur_override:g}h（手动覆盖）" if cur_override not in (None, "") else "自动分阶段"
    ev_key_js = html.escape(json.dumps(ev_key, ensure_ascii=False), quote=True)
    ev_title_js = html.escape(json.dumps(f"{ev.get('name', folder)} M{ev.get('mag', '')}", ensure_ascii=False), quote=True)
    if cur_status == "active":
        primary_ctrl_btn = (
            f"<button type='button' class='btn' style='border-color:#fcd34d;background:#fffbeb;color:#92400e;cursor:pointer' "
            f"onclick='doEventAction({ev_key_js}, \"pause\", {ev_title_js})'>暂停采集</button>"
        )
    else:
        primary_ctrl_btn = (
            f"<button type='button' class='btn' style='border-color:#86efac;background:#f0fdf4;color:#166534;cursor:pointer' "
            f"onclick='doEventAction({ev_key_js}, \"resume\", {ev_title_js})'>继续采集</button>"
        )
    archive_ctrl_btn = (
        f"<button type='button' class='btn' style='cursor:pointer' "
        f"onclick='doEventAction({ev_key_js}, \"archive\", {ev_title_js})'>归档停止</button>"
        if cur_status != "archived"
        else ""
    )

    amap_dir = event_dir / "data" / "amap"
    csvs = sorted(amap_dir.glob("*.csv")) if amap_dir.is_dir() else []

    # 最多取最近 72 轮绘趋势图，保证高并发与快速渲染
    series_files = csvs[-72:]
    tm_pts: list[tuple[str, float]] = []
    spd_pts: list[tuple[str, float]] = []
    cong_pts: list[tuple[str, float]] = []
    for cf in series_files:
        s = _summarize_csv_file(cf)
        if not s:
            continue
        if s["mean_tm_min"] is not None:
            tm_pts.append((s["time"], s["mean_tm_min"]))
        if s["mean_speed_kmh"] is not None:
            spd_pts.append((s["time"], s["mean_speed_kmh"]))
        if s["mean_cong_pct"] is not None:
            cong_pts.append((s["time"], s["mean_cong_pct"]))

    # 最新一轮最拥堵/改道 Top 15 OD
    od_rows_html = []
    latest_csv_name = ""
    if csvs:
        latest_csv_name = csvs[-1].name
        try:
            df = pd.read_csv(csvs[-1])
            df["_cong"] = pd.to_numeric(df.get("tmc_congestion_ratio"), errors="coerce").fillna(-1)
            df["_sw"] = pd.to_numeric(df.get("route_switched"), errors="coerce").fillna(0)
            top_df = df.sort_values(["_sw", "_cong"], ascending=[False, False]).head(15)
            for _, r in top_df.iterrows():
                sw_badge = "<span class='badge warn'>改道</span>" if r["_sw"] == 1 else ""
                cong_txt = f"{r['_cong'] * 100:.1f}%" if r["_cong"] >= 0 else "-"
                alts = r.get("paths_count", "")
                detour = r.get("detour_time_ratio", "")
                roads = str(r.get("major_roads") or "")
                if roads.lower() == "nan":
                    roads = ""
                od_rows_html.append(
                    f"<tr>"
                    f"<td>{html.escape(str(r.get('od_id', '')))} {sw_badge}</td>"
                    f"<td>{html.escape(str(r.get('start_region', '')))} &rarr; {html.escape(str(r.get('end_region', '')))}</td>"
                    f"<td>{html.escape(str(r.get('get_dis', '')))} m</td>"
                    f"<td>{html.escape(str(r.get('get_tm', '')))} s</td>"
                    f"<td><b>{html.escape(str(r.get('speed_kmh', '')))}</b></td>"
                    f"<td>{cong_txt}</td>"
                    f"<td>{html.escape(str(alts if pd.notna(alts) else '-'))} / {html.escape(str(detour if pd.notna(detour) else '-'))}</td>"
                    f"<td class='muted-sm'>{html.escape(roads[:40])}</td>"
                    f"<td>{html.escape(str(r.get('status', '')))}</td>"
                    f"</tr>"
                )
        except Exception:
            pass
    if not od_rows_html:
        od_rows_html.append("<tr><td colspan='9' class='empty'>尚无高德快照数据</td></tr>")

    # 最近 24 条小时级气象
    weather_rows_html = []
    wcsv = event_dir / "data" / "weather.csv"
    if wcsv.is_file():
        try:
            wdf = pd.read_csv(wcsv).tail(24).iloc[::-1]
            for _, r in wdf.iterrows():
                weather_rows_html.append(
                    f"<tr>"
                    f"<td>{html.escape(str(r.get('query_time', '')))}</td>"
                    f"<td><b>{html.escape(str(r.get('weather_desc', '')))}</b></td>"
                    f"<td>{r.get('temperature_2m', '')}°C</td>"
                    f"<td>{r.get('relative_humidity_2m', '')}%</td>"
                    f"<td>{r.get('precipitation_mm', '')} mm</td>"
                    f"<td>{r.get('snowfall_cm', '')} cm</td>"
                    f"<td>{r.get('wind_speed_10m_kmh', '')} km/h</td>"
                    f"<td>{r.get('visibility_m', '')} m</td>"
                    f"</tr>"
                )
        except Exception:
            pass
    if not weather_rows_html:
        weather_rows_html.append("<tr><td colspan='8' class='empty'>暂无小时级气象数据</td></tr>")

    # ShakeMap 区块
    sm_html = "<div class='empty'>USGS 暂未发布该地震的 ShakeMap 烈度产品</div>"
    sm_meta = event_dir / "data" / "shakemap" / "shakemap_meta.json"
    if sm_meta.is_file():
        try:
            sm = json.loads(sm_meta.read_text(encoding="utf-8"))
            files = sm.get("downloaded_files") or []
            img_block = (
                f"<div style='margin-top:10px'><img src='/shakemap/{folder_q}/intensity.jpg' style='max-width:100%;max-height:460px;border:1px solid #e2e8f0;border-radius:6px'/></div>"
                if (event_dir / "data" / "shakemap" / "intensity.jpg").is_file()
                else ""
            )
            sm_html = (
                f"<div class='muted-sm'>USGS ID：<b>{html.escape(str(sm.get('usgs_id')))}</b> | "
                f"版本：v{html.escape(str(sm.get('shakemap_version')))} | "
                f"最大烈度 maxMMI：<b>{html.escape(str(sm.get('max_mmi')))}</b> | "
                f"同步时间：{html.escape(str(sm.get('synced_at')))} | "
                f"文件：{html.escape(', '.join(files))}</div>{img_block}"
            )
        except Exception:
            pass

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta http-equiv="refresh" content="60" />
  <title>{html.escape(str(ev.get('name', folder)))} M{ev.get('mag', '')} — 事件实时追踪详情</title>
  <style>
    body {{ font-family: "Segoe UI", "Microsoft YaHei", sans-serif; margin: 0; padding: 18px; background: #f8fafc; color: #0f172a; }}
    .wrap {{ max-width: 1320px; margin: 0 auto; }}
    .topbar {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }}
    .btn {{ display: inline-block; border: 1px solid #cbd5e1; background: #fff; color: #1e293b; padding: 5px 12px; border-radius: 6px; font-size: 13px; text-decoration: none; margin-left: 6px; }}
    .btn.primary {{ background: #1d4ed8; color: #fff; border-color: #1d4ed8; }}
    h1 {{ margin: 0; font-size: 20px; }}
    .sub {{ color: #475569; font-size: 13px; margin-bottom: 16px; }}
    .charts {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; margin-bottom: 16px; }}
    .chart-card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px; }}
    .ck {{ font-size: 13px; font-weight: 600; color: #334155; margin-bottom: 6px; }}
    .panel {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; margin-bottom: 16px; overflow-x: auto; }}
    h2 {{ margin: 0 0 10px; font-size: 15px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
    th, td {{ text-align: left; padding: 7px 9px; border-bottom: 1px solid #f1f5f9; }}
    th {{ background: #f8fafc; color: #334155; font-weight: 600; white-space: nowrap; }}
    .muted-sm {{ font-size: 12px; color: #64748b; }}
    .empty {{ color: #94a3b8; text-align: center; padding: 16px; }}
    .badge {{ display: inline-block; padding: 1px 6px; border-radius: 999px; font-size: 11px; font-weight: 600; }}
    .badge.warn {{ background: #fef3c7; color: #92400e; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div>
        <h1>{html.escape(str(ev.get('name', folder)))} M{ev.get('mag', '')} 实时追踪详情</h1>
      </div>
      <div>
        <a class="btn" href="/">&larr; 返回总览</a>
        <a class="btn" href="/map/{folder_q}" target="_blank">OD 地图</a>
        <a class="btn" href="/road-map/{folder_q}" target="_blank">真实路网与烈度图</a>
        <a class="btn primary" href="/download/{folder_q}">下载轻量包 (CSV+气象+烈度)</a>
        <a class="btn" href="/download/{folder_q}?full=1">下载全量包 (含GeoJSON)</a>
      </div>
    </div>
    <div class="sub">
      状态：<b>{html.escape(cur_status)}</b> | 频率：<b>{html.escape(interval_note)}</b> |
      发震：{html.escape(str(ev.get('origin_time', ev.get('when', ''))))} |
      参考位置：{html.escape(str(ev.get('location', '')))}（{ev.get('lat', '')}, {ev.get('lon', '')}，深 {ev.get('depth_km', '')} km）|
      枢纽：{html.escape(str(ev.get('hub', '')))}（{ev.get('county_count', '')}县 / {ev.get('od_count', '')}对 OD）|
      累计已采：{len(csvs)} 轮（{_dir_size_mb(event_dir)} MB）
    </div>

    <div class="panel" style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;padding:10px 14px;">
      <div>
        <b style="font-size:13px;margin-right:8px;">实时控制：</b>
        {primary_ctrl_btn}
        {archive_ctrl_btn}
        <button type='button' class='btn' style='border-color:#93c5fd;background:#eff6ff;color:#1d4ed8;cursor:pointer' onclick='doEventAction({ev_key_js}, "collect_now", {ev_title_js})'>立即采完整一轮 ({ev.get('od_count', '')}对)</button>
        <button type='button' class='btn' style='cursor:pointer' onclick='doEventAction({ev_key_js}, "rebuild_map", {ev_title_js})'>重绘 OD 地图</button>
      </div>
      <div>
        <span class="muted-sm" style="margin-right:4px;">单独改频率：</span>
        <button type='button' class='btn' style='cursor:pointer' onclick='doEventAction({ev_key_js}, "set_interval", {ev_title_js}, {{hours: "0.5"}})'>0.5h</button>
        <button type='button' class='btn' style='cursor:pointer' onclick='doEventAction({ev_key_js}, "set_interval", {ev_title_js}, {{hours: "1"}})'>1h</button>
        <button type='button' class='btn' style='cursor:pointer' onclick='doEventAction({ev_key_js}, "set_interval", {ev_title_js}, {{hours: "2"}})'>2h</button>
        <button type='button' class='btn' style='cursor:pointer' onclick='doEventAction({ev_key_js}, "set_interval", {ev_title_js}, {{hours: "auto"}})'>恢复默认</button>
      </div>
    </div>

    <div class="charts">
      {_render_svg_sparkline(tm_pts, "全网平均通行耗时趋势（最近72轮）", " 分钟", "#dc2626")}
      {_render_svg_sparkline(spd_pts, "全网平均通行时速趋势（最近72轮）", " km/h", "#2563eb")}
      {_render_svg_sparkline(cong_pts, "全网平均非畅通占比趋势（最近72轮）", "%", "#d97706")}
    </div>

    <div class="panel">
      <h2>最新一轮 Top 15 重点关注 OD（优先改道与高拥堵，文件：{html.escape(latest_csv_name or '-')}）</h2>
      <table>
        <thead>
          <tr><th>OD编号</th><th>起讫县</th><th>距离</th><th>耗时</th><th>时速(km/h)</th><th>非畅通占比</th><th>备选路/绕行比</th><th>主要干线</th><th>状态</th></tr>
        </thead>
        <tbody>{"".join(od_rows_html)}</tbody>
      </table>
    </div>

    <div class="panel">
      <h2>震中同期小时级气象记录（最近 24 条，来源 Open-Meteo）</h2>
      <table>
        <thead>
          <tr><th>采集时间</th><th>天气</th><th>气温</th><th>湿度</th><th>降水</th><th>降雪</th><th>风速</th><th>能见度</th></tr>
        </thead>
        <tbody>{"".join(weather_rows_html)}</tbody>
      </table>
    </div>

    <div class="panel">
      <h2>USGS ShakeMap 烈度场产品</h2>
      {sm_html}
    </div>
  </div>
  <script>
    const PIN_REQUIRED = {"true" if settings.dashboard_admin_pin else "false"};
    async function doEventAction(eventKey, action, label, extra) {{
      if (!eventKey) {{ alert("缺少事件编号"); return; }}
      const names = {{ pause: "暂停采集", resume: "继续采集", archive: "归档停止", collect_now: "立即后台采集完整一轮（全部 OD）", set_interval: "调整频率为 " + ((extra && extra.hours) || ""), rebuild_map: "重绘 OD 地图" }};
      if (!confirm("确认对「" + label + "」执行【" + (names[action] || action) + "】？")) return;
      let pin = sessionStorage.getItem("quake_admin_pin") || "";
      if (PIN_REQUIRED && !pin) {{
        pin = prompt("请输入看板管理口令（DASHBOARD_ADMIN_PIN）：") || "";
        if (!pin) return;
      }}
      try {{
        const resp = await fetch("/api/event/action", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(Object.assign({{ event_key: eventKey, action: action, pin: pin }}, extra || {{}}))
        }});
        const data = await resp.json();
        if (resp.status === 403) {{
          sessionStorage.removeItem("quake_admin_pin");
          alert("操作口令错误，请重试。");
          return;
        }}
        if (!resp.ok || !data.ok) {{
          alert("操作失败：" + (data.message || resp.status));
          return;
        }}
        if (PIN_REQUIRED && pin) sessionStorage.setItem("quake_admin_pin", pin);
        if (action === "collect_now") {{
          alert(data.message || "已在后台启动完整一轮采集，约 1~2 分钟后刷新页面查看全部结果。");
        }}
        location.reload();
      }} catch (err) {{
        alert("请求异常：" + err);
      }}
    }}
  </script>
</body>
</html>
"""


def _append_action_log(log_path: Path, message: str) -> None:
    line = f"{now_beijing().strftime('%Y-%m-%d %H:%M:%S')}  [看板操作] {message}"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def apply_od_strategy_change(
    settings: Settings,
    store: StateStore,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """通过看板一键热切换新地震建网方案（legacy / v2_hybrid），写入 SQLite 免重启生效。"""
    if settings.dashboard_admin_pin:
        provided = str(payload.get("pin") or "").strip()
        if provided != settings.dashboard_admin_pin:
            return HTTPStatus.FORBIDDEN, {"ok": False, "message": "口令错误"}

    target = str(payload.get("od_strategy") or "").strip().lower()
    if target not in {"legacy", "v2_hybrid"}:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": f"不支持的建网方案: {target}"}

    now = now_beijing()
    # 同步写入 runtime_overrides 与 od_strategy 键，确保两者一致
    existing: dict[str, Any] = {}
    raw_old = store.get_meta("runtime_overrides", "").strip()
    if raw_old:
        try:
            loaded = json.loads(raw_old)
            if isinstance(loaded, dict):
                existing = loaded
        except ValueError:
            pass
    existing["od_strategy"] = target
    store.set_meta("runtime_overrides", json.dumps(existing, ensure_ascii=False), now)
    store.set_meta("od_strategy", target, now)
    label = "蜂窝+震中乡镇 (v2_hybrid)" if target == "v2_hybrid" else "星形三层 (legacy)"
    msg = f"已将后续新地震默认建网方案切换为：{label}"
    _append_action_log(settings.log_path, msg)
    return HTTPStatus.OK, {"ok": True, "od_strategy": target, "message": msg}


def apply_runtime_config_update(
    settings: Settings,
    store: StateStore,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """通过看板热更新全局运行参数（写入 SQLite runtime_overrides，免重启容器即时生效）。"""
    if settings.dashboard_admin_pin:
        provided = str(payload.get("pin") or "").strip()
        if provided != settings.dashboard_admin_pin:
            return HTTPStatus.FORBIDDEN, {"ok": False, "message": "口令错误"}

    now = now_beijing()
    if payload.get("reset") is True:
        store.set_meta("runtime_overrides", "", now)
        store.set_meta("od_strategy", "", now)
        msg = "已清除看板热调覆盖，恢复为 .env 默认配置"
        _append_action_log(settings.log_path, msg)
        return HTTPStatus.OK, {"ok": True, "message": msg}

    clean = sanitize_runtime_overrides(payload)
    if not clean:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "未提供任何有效可调参数"}

    existing: dict[str, Any] = {}
    raw_old = store.get_meta("runtime_overrides", "").strip()
    if raw_old:
        try:
            loaded = json.loads(raw_old)
            if isinstance(loaded, dict):
                existing = sanitize_runtime_overrides(loaded)
        except ValueError:
            pass
    existing.update(clean)
    store.set_meta("runtime_overrides", json.dumps(existing, ensure_ascii=False), now)
    if "od_strategy" in clean:
        store.set_meta("od_strategy", str(clean["od_strategy"]), now)

    summary = ", ".join(f"{k}={v}" for k, v in clean.items())
    msg = f"已热更新参数：{summary}"
    _append_action_log(settings.log_path, msg)
    return HTTPStatus.OK, {"ok": True, "updated": clean, "message": msg}


def apply_event_action(
    settings: Settings,
    store: StateStore,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """执行看板前端发来的事件控制动作（暂停/继续/归档/调频/重绘地图）。"""
    if settings.dashboard_admin_pin:
        provided = str(payload.get("pin") or "").strip()
        if provided != settings.dashboard_admin_pin:
            return HTTPStatus.FORBIDDEN, {"ok": False, "message": "口令错误"}

    event_key = str(payload.get("event_key") or "").strip()
    action = str(payload.get("action") or "").strip().lower()
    if not event_key or not action:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少 event_key 或 action"}

    ev = store.get_event(event_key)
    if ev is None:
        return HTTPStatus.NOT_FOUND, {"ok": False, "message": f"未找到事件 {event_key}"}

    now = now_beijing()
    if action == "pause":
        store.update_event_fields(event_key, status="paused")
        msg = f"已暂停 {event_key}（{ev['name']} M{ev['magnitude']}）"
        _append_action_log(settings.log_path, msg)
        return HTTPStatus.OK, {"ok": True, "status": "paused", "message": msg}

    if action == "resume":
        interval_h = float(ev.get("interval_override_hours") or settings.phase1_interval_hours)
        next_run = next_aligned_slot(now + timedelta(seconds=1), interval_hours=interval_h)
        updates: dict[str, Any] = {"status": "active", "next_run_at": format_dt(next_run)}
        try:
            exp_dt = parse_beijing_time(str(ev["expires_at"]))
            if exp_dt <= now:
                updates["expires_at"] = format_dt(now + timedelta(days=settings.track_days))
        except ValueError:
            pass
        store.update_event_fields(event_key, **updates)
        msg = f"已恢复 {event_key}（{ev['name']} M{ev['magnitude']}），下次采集 {format_dt(next_run)}"
        _append_action_log(settings.log_path, msg)
        return HTTPStatus.OK, {"ok": True, "status": "active", "next_run_at": format_dt(next_run), "message": msg}

    if action == "archive":
        store.update_event_fields(event_key, status="archived")
        msg = f"已归档停止 {event_key}（{ev['name']} M{ev['magnitude']}）"
        _append_action_log(settings.log_path, msg)
        return HTTPStatus.OK, {"ok": True, "status": "archived", "message": msg}

    if action == "set_interval":
        raw_h = str(payload.get("hours") or "").strip().lower()
        event_dir = settings.events_dir / str(ev["folder_name"])
        ev_json = event_dir / "event.json"
        if raw_h in {"auto", "default", "none", "0"}:
            store.update_event_fields(event_key, interval_override_hours=None)
            if ev_json.is_file():
                try:
                    data = json.loads(ev_json.read_text(encoding="utf-8"))
                    data.pop("interval_hours", None)
                    ev_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
            msg = f"已将 {event_key} 恢复为自动分阶段频率"
            _append_action_log(settings.log_path, msg)
            return HTTPStatus.OK, {"ok": True, "message": msg}
        try:
            hours = float(raw_h)
        except ValueError:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "无效小时数"}
        if not (0.25 <= hours <= 24.0):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "频率须在 0.25~24 小时之间"}
        next_run = next_aligned_slot(now + timedelta(seconds=1), interval_hours=hours)
        store.update_event_fields(event_key, interval_override_hours=hours, next_run_at=format_dt(next_run))
        msg = f"已将 {event_key} 频率设为每 {hours:g}h 一轮，下次采集 {format_dt(next_run)}"
        _append_action_log(settings.log_path, msg)
        return HTTPStatus.OK, {"ok": True, "message": msg}

    if action == "collect_now":
        if not settings.amap_key:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "缺少 AMAP_KEY"}
        with _MANUAL_COLLECT_LOCK:
            if event_key in _MANUAL_COLLECT_RUNNING:
                return HTTPStatus.CONFLICT, {"ok": False, "message": f"{event_key} 正在采集中，请稍候 1 分钟再看"}
            _MANUAL_COLLECT_RUNNING.add(event_key)

        def _bg_collect() -> None:
            try:
                from app.scheduler import MonitorEngine

                engine = MonitorEngine(settings=settings, store=store)
                engine.execute_event_round(event_key, collect_limit=0, verbose=False, advance_schedule=False)
            finally:
                with _MANUAL_COLLECT_LOCK:
                    _MANUAL_COLLECT_RUNNING.discard(event_key)

        threading.Thread(target=_bg_collect, daemon=True, name=f"manual-collect-{event_key}").start()
        msg = f"已在后台启动 {event_key} 完整一轮采集（共 {ev['od_count']} 对 OD，约 1~2 分钟后刷新页面查看完整路网烈度图）"
        _append_action_log(settings.log_path, msg)
        return HTTPStatus.OK, {"ok": True, "message": msg}

    if action == "rebuild_map":
        event_dir = settings.events_dir / str(ev["folder_name"])
        od_path = event_dir / "od" / "od.csv"
        if not od_path.is_file():
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "找不到 od/od.csv"}
        od_count = int(len(pd.read_csv(od_path)))
        ev_json = event_dir / "event.json"
        if ev_json.is_file():
            data = json.loads(ev_json.read_text(encoding="utf-8"))
            data["od_count"] = od_count
            ev_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        store.update_event_fields(event_key, od_count=od_count)
        write_od_map(event_dir)
        msg = f"已按最新 od.csv（{od_count} 对）重绘 {event_key} 的 OD 地图"
        _append_action_log(settings.log_path, msg)
        return HTTPStatus.OK, {"ok": True, "od_count": od_count, "message": msg}

    return HTTPStatus.BAD_REQUEST, {"ok": False, "message": f"不支持的操作: {action}"}


def _build_event_zip_bytes(event_dir: Path, include_geojson: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(event_dir.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(event_dir)
            if not include_geojson and "amap_geojson" in rel.parts:
                continue
            zf.write(f, arcname=str(Path(event_dir.name) / rel))
    return buf.getvalue()


def make_handler(settings: Settings, store: StateStore) -> type[BaseHTTPRequestHandler]:
    class StatusHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            raw_path, _, query_str = self.path.partition("?")
            query = parse_qs(query_str)

            if raw_path in ("/", "/index.html"):
                body = render_dashboard_html(build_status_snapshot(settings, store)).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if raw_path == "/api/status":
                body = json.dumps(build_status_snapshot(settings, store), ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if raw_path.startswith("/event/"):
                folder = unquote(raw_path[len("/event/"):]).strip("/")
                ev_dir = _safe_folder_dir(settings.events_dir, folder)
                if ev_dir is None:
                    self.send_error(HTTPStatus.NOT_FOUND, "Event folder not found")
                    return
                body = render_event_detail_html(settings, store, folder, ev_dir).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if raw_path.startswith("/map/"):
                folder = unquote(raw_path[len("/map/"):]).strip("/")
                ev_dir = _safe_folder_dir(settings.events_dir, folder)
                if ev_dir is None:
                    self.send_error(HTTPStatus.NOT_FOUND, "Event folder not found")
                    return
                map_file = ev_dir / "data" / "od_map.html"
                if not map_file.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, "od_map.html not found")
                    return
                body = map_file.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if raw_path.startswith("/road-map/"):
                folder = unquote(raw_path[len("/road-map/"):]).strip("/")
                ev_dir = _safe_folder_dir(settings.events_dir, folder)
                if ev_dir is None:
                    self.send_error(HTTPStatus.NOT_FOUND, "Event folder not found")
                    return
                body = render_road_intensity_map_html(ev_dir).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if raw_path.startswith("/shakemap/"):
                rest = raw_path[len("/shakemap/"):].strip("/")
                parts = rest.split("/", 1)
                if len(parts) != 2:
                    self.send_error(HTTPStatus.BAD_REQUEST, "Invalid shakemap path")
                    return
                folder = unquote(parts[0])
                fname = unquote(parts[1])
                if "/" in fname or "\\" in fname or ".." in fname:
                    self.send_error(HTTPStatus.BAD_REQUEST, "Invalid filename")
                    return
                ev_dir = _safe_folder_dir(settings.events_dir, folder)
                if ev_dir is None:
                    self.send_error(HTTPStatus.NOT_FOUND, "Event not found")
                    return
                target = ev_dir / "data" / "shakemap" / fname
                if not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, "ShakeMap file not found")
                    return
                ctype = "image/jpeg" if fname.endswith(".jpg") else "application/json; charset=utf-8"
                body = target.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if raw_path.startswith("/download/"):
                folder = unquote(raw_path[len("/download/"):]).strip("/")
                ev_dir = _safe_folder_dir(settings.events_dir, folder)
                if ev_dir is None:
                    self.send_error(HTTPStatus.NOT_FOUND, "Event folder not found")
                    return
                include_geo = query.get("full", ["0"])[0] in {"1", "true", "yes"}
                if include_geo and _dir_size_mb(ev_dir) > 600.0:
                    msg = (
                        "该事件含 GeoJSON 体积超过 600 MB，请下载轻量包（CSV+气象+烈度），"
                        "或直接在 NAS 文件管理中复制 events/<事件目录>/data/amap_geojson/。"
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)
                    return
                body = _build_event_zip_bytes(ev_dir, include_geojson=include_geo)
                suffix = "_full" if include_geo else "_lite"
                dl_name = quote(f"{folder}{suffix}.zip")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{dl_name}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

        def do_POST(self) -> None:  # noqa: N802
            raw_path = self.path.split("?", 1)[0]
            if raw_path not in {"/api/event/action", "/api/config/od-strategy", "/api/config/runtime"}:
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(min(length, 65536))
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                if not isinstance(payload, dict):
                    payload = {}
            except Exception:
                payload = {}
            if raw_path == "/api/config/od-strategy":
                code, res_body = apply_od_strategy_change(settings, store, payload)
            elif raw_path == "/api/config/runtime":
                code, res_body = apply_runtime_config_update(settings, store, payload)
            else:
                code, res_body = apply_event_action(settings, store, payload)
            data = json.dumps(res_body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return StatusHandler


def start_status_server_background(settings: Settings, store: StateStore) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", settings.status_http_port), make_handler(settings, store))
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="status-http")
    thread.start()
    return server
