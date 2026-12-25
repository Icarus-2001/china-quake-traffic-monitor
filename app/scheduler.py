# -*- coding: utf-8 -*-
"""全局单通道守护调度器：地震轮询、自动建网、整点串行采集、余震合并与高德配额护栏。"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from app.amap_collector import RoundResult, collect_event_round, fetch_amap_od
from app.aux_collectors import collect_weather_snapshot, sync_usgs_shakemap
from app.config import Settings, apply_runtime_overrides
from app.notifier import Notifier
from app.od_builder import (
    append_aftershock_json,
    build_event_plan,
    load_gazetteer,
    materialize_event_dir,
)
from app.quake_sources import QuakeEvent, QuakeFeedManager, evaluate_quake
from app.state_store import StateStore
from app.timeutil import format_dt, next_aligned_slot, now_beijing, parse_beijing_time

CollectorFn = Callable[..., RoundResult]


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not process:
        return False
    ctypes.windll.kernel32.CloseHandle(process)
    return True


class MonitorEngine:
    def __init__(
        self,
        settings: Settings,
        store: StateStore | None = None,
        feed_manager: QuakeFeedManager | None = None,
        notifier: Notifier | None = None,
        collector_fn: CollectorFn = collect_event_round,
        gazetteer: pd.DataFrame | None = None,
    ) -> None:
        self._base_settings = settings
        self.store = store or StateStore(settings.db_path)
        self.settings = apply_runtime_overrides(settings, self.store)
        self.feed_manager = feed_manager or QuakeFeedManager(self.settings)
        self.notifier = notifier or Notifier(self.settings)
        self.collector_fn = collector_fn
        self.gazetteer = (
            gazetteer
            if gazetteer is not None
            else load_gazetteer(self.settings.gazetteer_path, include_taiwan=self.settings.include_taiwan)
        )
        self._stop_requested = False

    def refresh_runtime_settings(self) -> Settings:
        """从 SQLite 热加载看板最新修改的参数（免重启即时生效）。"""
        self.settings = apply_runtime_overrides(self._base_settings, self.store)
        if hasattr(self.feed_manager, "settings"):
            self.feed_manager.settings = self.settings
        return self.settings

    def log(self, message: str) -> None:
        line = f"{now_beijing().strftime('%Y-%m-%d %H:%M:%S')}  {message}"
        print(line, flush=True)
        try:
            self.settings.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.settings.log_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            print(f"[日志写入失败] {exc}", flush=True)

    # ---------- 锁管理 ----------
    def acquire_lock(self) -> bool:
        lock_path = self.settings.lock_path
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        if lock_path.is_file():
            try:
                old_pid = int(lock_path.read_text(encoding="utf-8").strip())
            except ValueError:
                old_pid = None
            if old_pid and _pid_alive(old_pid):
                self.log(f"已有监控进程正在运行（PID {old_pid}），停止旧进程后再启动。")
                return False
        lock_path.write_text(str(os.getpid()), encoding="utf-8")
        return True

    def release_lock(self) -> None:
        lock_path = self.settings.lock_path
        try:
            if lock_path.is_file() and lock_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                lock_path.unlink()
        except OSError:
            pass

    # ---------- 阶段调频与并发配额护栏 ----------
    def _read_event_json_interval(self, event_row: dict[str, Any]) -> float | None:
        ev_json = self.settings.events_dir / str(event_row["folder_name"]) / "event.json"
        if not ev_json.is_file():
            return None
        try:
            data = json.loads(ev_json.read_text(encoding="utf-8"))
            val = data.get("interval_hours")
            if val not in (None, ""):
                fval = float(val)
                if 0.25 <= fval <= 24.0:
                    return fval
        except (OSError, ValueError, TypeError):
            return None
        return None

    def compute_interval_hours(
        self,
        event_row: dict[str, Any],
        active_events: list[dict[str, Any]],
        now: datetime,
    ) -> float:
        # 优先级 1：用户直接编辑事件目录 event.json 中的 interval_hours（热生效，免重启）
        json_override = self._read_event_json_interval(event_row)
        if json_override is not None:
            return json_override

        # 优先级 2：命令行 set-interval 写入数据库的单事件覆盖间隔
        db_override = event_row.get("interval_override_hours")
        if db_override not in (None, ""):
            try:
                fval = float(db_override)
                if 0.25 <= fval <= 24.0:
                    return fval
            except (ValueError, TypeError):
                pass

        started = parse_beijing_time(str(event_row["started_at"]))
        elapsed_days = max(0.0, (now - started).total_seconds() / 86400.0)
        base_interval = (
            self.settings.phase1_interval_hours
            if elapsed_days < self.settings.phase1_days
            else self.settings.phase2_interval_hours
        )

        # 多事件并发配额保护：若所有活跃事件按当前频率预计月消耗超过预算，自动平滑降频
        if len(active_events) >= 2:
            total_od = sum(int(ev["od_count"]) for ev in active_events)
            projected_monthly = (total_od / max(0.5, base_interval)) * 24.0 * 30.0
            if projected_monthly > self.settings.monthly_quota_budget:
                needed = (total_od * 24.0 * 30.0) / float(self.settings.monthly_quota_budget)
                # 向上取整到 1.0 小时档位（如 2h、3h、4h）
                scaled = float(max(2, int(needed + 0.999)))
                return max(base_interval, min(scaled, 6.0))
        return base_interval

    def check_quota_allowance(self, needed_calls: int, now: datetime) -> tuple[bool, str]:
        usage = self.store.get_quota_summary(now)
        month_budget = self.settings.monthly_quota_budget
        day_budget = self.settings.daily_quota_budget

        month_ratio = usage["month_total"] / max(1, month_budget)
        month_key = f"quota_warn_80_{now.strftime('%Y-%m')}"
        if month_ratio >= 0.80 and not self.store.get_meta(month_key):
            self.store.set_meta(month_key, "sent", now)
            self.notifier.send(
                "【预警】高德月度调用量已达 80%",
                f"本月累计请求：{usage['month_total']} / {month_budget}（{month_ratio * 100:.1f}%）\n"
                f"今日请求：{usage['day_total']} / {day_budget}",
            )

        if usage["month_total"] + needed_calls > int(month_budget * 0.98):
            return False, f"本月调用 {usage['month_total']} 接近月预算上限 {month_budget}，暂停采集以防超额"
        if usage["day_total"] + needed_calls > day_budget:
            return False, f"今日调用 {usage['day_total']} 达到日预算上限 {day_budget}，等待次日恢复"
        return True, ""

    # ---------- 激活事件与单轮执行 ----------
    def get_active_od_strategy(self) -> str:
        self.refresh_runtime_settings()
        return self.settings.od_strategy

    def activate_quake(
        self,
        quake: QuakeEvent,
        now: datetime | None = None,
        run_initial_round: bool = True,
        collect_limit: int = 0,
        verbose: bool = False,
        od_strategy: str | None = None,
    ) -> dict[str, Any]:
        self.refresh_runtime_settings()
        current = now or now_beijing()
        strategy = (od_strategy or self.settings.od_strategy).strip().lower()
        event_meta, counties, od = build_event_plan(
            quake,
            self.gazetteer,
            self.settings,
            od_strategy=strategy,
        )
        event_key = str(event_meta["event_key"])

        existing = self.store.get_event(event_key)
        if existing is not None:
            self.log(f"事件已存在，跳过重复创建：{event_key}")
            return existing

        event_dir = materialize_event_dir(
            self.settings.events_dir,
            event_meta,
            counties,
            od,
            started_at=current,
        )
        expires_at = current + timedelta(days=self.settings.track_days)
        next_slot = next_aligned_slot(
            current + timedelta(seconds=1),
            interval_hours=self.settings.phase1_interval_hours,
        )
        row = {
            "event_key": event_key,
            "quake_id": quake.quake_id,
            "name": event_meta["name"],
            "tag": event_meta["tag"],
            "magnitude": event_meta["mag"],
            "origin_time": event_meta["origin_time"],
            "lat": event_meta["lat"],
            "lon": event_meta["lon"],
            "depth_km": event_meta["depth_km"],
            "location": event_meta["location"],
            "hub": event_meta["hub"],
            "folder_name": event_meta["folder_name"],
            "county_count": event_meta["county_count"],
            "od_count": event_meta["od_count"],
            "status": "active",
            "started_at": format_dt(current),
            "expires_at": format_dt(expires_at),
            "next_run_at": format_dt(next_slot),
            "rounds_ok": 0,
            "rounds_fail": 0,
            "in_alert": 0,
            "last_run_at": "",
            "last_summary": "",
            "last_error": "",
        }
        self.store.insert_tracked_event(row)
        self.log(
            f"已自动建网并激活追踪：{event_key} | {quake.location} M{quake.magnitude:.1f} | "
            f"方案={event_meta['od_strategy']} | 枢纽={event_meta['hub']} | "
            f"{event_meta['county_count']}点 {event_meta['od_count']}对 OD | 目录={event_dir}"
        )
        self.notifier.send(
            f"【触发采集】{event_meta['name']} M{event_meta['mag']} 地震",
            f"发震时间：{event_meta['origin_time']}（北京时间）\n"
            f"参考位置：{event_meta['location']}（{event_meta['lat']}, {event_meta['lon']}）\n"
            f"已自动构建：{event_meta['county_count']} 个周边县，{event_meta['od_count']} 对 OD（枢纽：{event_meta['hub']}）\n"
            f"计划追踪至：{format_dt(expires_at)}（前 {self.settings.phase1_days} 天每 {self.settings.phase1_interval_hours:g}h，之后每 {self.settings.phase2_interval_hours:g}h）",
        )

        if run_initial_round:
            self.execute_event_round(
                event_key,
                now=current,
                collect_limit=collect_limit,
                verbose=verbose,
                advance_schedule=False,
            )
        return self.store.get_event(event_key) or row

    def execute_event_round(
        self,
        event_key: str,
        now: datetime | None = None,
        collect_limit: int = 0,
        verbose: bool = False,
        advance_schedule: bool = True,
    ) -> RoundResult | None:
        current = now or now_beijing()
        ev = self.store.get_event(event_key)
        if ev is None:
            return None

        active_events = self.store.list_events(status="active")
        interval_hours = self.compute_interval_hours(ev, active_events, current)
        next_run = next_aligned_slot(current + timedelta(seconds=1), interval_hours=interval_hours)

        if not self.settings.amap_key:
            msg = "缺少 AMAP_KEY，无法执行高德采集"
            self.log(f"[{event_key}] {msg}")
            self.store.update_event_fields(
                event_key,
                last_error=msg,
                next_run_at=format_dt(next_run) if advance_schedule else ev["next_run_at"],
            )
            return None

        needed = collect_limit if collect_limit > 0 else int(ev["od_count"])
        allowed, reason = self.check_quota_allowance(needed, current)
        if not allowed:
            self.log(f"[{event_key}] 配额护栏触发：{reason}")
            self.store.update_event_fields(
                event_key,
                last_error=reason,
                next_run_at=format_dt(next_run) if advance_schedule else ev["next_run_at"],
            )
            return None

        event_dir = self.settings.events_dir / str(ev["folder_name"])
        try:
            res = self.collector_fn(
                event_dir=event_dir,
                tag=str(ev["tag"]),
                api_key=self.settings.amap_key,
                delay_s=self.settings.amap_delay_seconds,
                show_fields=self.settings.show_fields,
                geojson_mode=self.settings.geojson_mode,
                alternative_route=self.settings.alternative_route,
                limit=collect_limit,
                verbose=verbose,
            )
        except Exception:
            detail = traceback.format_exc()
            self.log(f"[{event_key}] 采集异常:\n{detail}")
            self.store.update_event_fields(
                event_key,
                rounds_fail=int(ev["rounds_fail"]) + 1,
                in_alert=1,
                last_run_at=format_dt(current),
                last_error=detail.strip().splitlines()[-1][:200],
                next_run_at=format_dt(next_run) if advance_schedule else ev["next_run_at"],
            )
            self.notifier.send(
                f"【告警】{ev['name']} 交通采集执行异常",
                f"事件：{event_key}\n时间：{format_dt(current)}\n错误：{detail.strip().splitlines()[-1]}",
            )
            return None

        self.store.add_quota_usage(res.api_calls_ok, res.api_calls_fail, now=current)
        geo_note = f" + {len(res.geojson_paths)} GeoJSON" if res.geojson_paths else ""
        sw_note = f"，改道 {res.switched_count} 条" if res.switched_count > 0 else ""
        summary = f"{res.ok_count}/{res.total_count} OK -> {res.csv_path.name}{geo_note}{sw_note}"
        self.log(f"[{event_key}] 本轮完成：{summary}（下次排期 {format_dt(next_run)}，当前间隔 {interval_hours:g}h）")

        # 零高德配额辅助采集：同期小时级气象（Open-Meteo）与 USGS ShakeMap（异常绝不影响主流程）
        self._run_aux_collectors(event_key, ev, event_dir, current)

        was_alert = bool(ev["in_alert"])
        if res.fail_count >= self.settings.alert_fail_threshold:
            self.store.update_event_fields(
                event_key,
                rounds_fail=int(ev["rounds_fail"]) + 1,
                in_alert=1,
                last_run_at=format_dt(current),
                last_summary=summary,
                last_error=res.failure_summary or "",
                next_run_at=format_dt(next_run) if advance_schedule else ev["next_run_at"],
            )
            self.notifier.send(
                f"【告警】{ev['name']} 交通采集 {res.fail_count}/{res.total_count} 失败",
                f"事件：{event_key}\n时间：{format_dt(current)}\n{res.failure_summary or ''}",
            )
        else:
            self.store.update_event_fields(
                event_key,
                rounds_ok=int(ev["rounds_ok"]) + 1,
                in_alert=0,
                last_run_at=format_dt(current),
                last_summary=summary,
                last_error="",
                next_run_at=format_dt(next_run) if advance_schedule else ev["next_run_at"],
            )
            if was_alert:
                self.notifier.send(
                    f"【恢复】{ev['name']} 交通采集已恢复正常",
                    f"事件：{event_key}\n时间：{format_dt(current)}\n结果：{summary}",
                )
        return res

    def _run_aux_collectors(
        self,
        event_key: str,
        ev: dict[str, Any],
        event_dir: Path,
        current: datetime,
    ) -> None:
        if self.settings.enable_weather_collect:
            try:
                ok_w, msg_w = collect_weather_snapshot(
                    event_dir=event_dir,
                    lat=float(ev["lat"]),
                    lon=float(ev["lon"]),
                    now=current,
                    open_meteo_url=self.settings.open_meteo_url,
                )
                if ok_w:
                    self.log(f"[{event_key}] 同期气象已记录：{msg_w}")
                else:
                    self.log(f"[{event_key}] 同期气象跳过：{msg_w}")
            except Exception as exc:
                self.log(f"[{event_key}] 同期气象异常：{exc.__class__.__name__}")

        if self.settings.enable_shakemap_sync:
            try:
                origin_dt = parse_beijing_time(str(ev["origin_time"]))
                since_origin_h = (current - origin_dt).total_seconds() / 3600.0
                meta_key = f"shakemap_last_check_{event_key}"
                last_check_str = self.store.get_meta(meta_key, "")
                need_check = False
                if not last_check_str:
                    need_check = True
                elif since_origin_h <= 96.0:
                    elapsed_h = (current - parse_beijing_time(last_check_str)).total_seconds() / 3600.0
                    if elapsed_h >= self.settings.shakemap_sync_interval_hours:
                        need_check = True

                if need_check:
                    self.store.set_meta(meta_key, format_dt(current), current)
                    updated, msg_sm = sync_usgs_shakemap(
                        event_dir=event_dir,
                        origin_time_str=str(ev["origin_time"]),
                        lat=float(ev["lat"]),
                        lon=float(ev["lon"]),
                        mag=float(ev["magnitude"]),
                        usgs_query_url=self.settings.usgs_query_url,
                        now=current,
                    )
                    if updated:
                        self.log(f"[{event_key}] {msg_sm}")
                    else:
                        self.log(f"[{event_key}] ShakeMap 检查：{msg_sm}")
            except Exception as exc:
                self.log(f"[{event_key}] ShakeMap 同步异常：{exc.__class__.__name__}")

    # ---------- 地震轮询与评估 ----------
    def poll_once(
        self,
        now: datetime | None = None,
        force_full: bool = False,
        run_initial_round: bool = True,
    ) -> dict[str, Any]:
        self.refresh_runtime_settings()
        current = now or now_beijing()
        events, source_name, changed, note = self.feed_manager.poll(force_full=force_full)
        self.store.set_meta("last_poll_at", format_dt(current), current)
        self.store.set_meta("last_poll_source", source_name, current)
        self.store.set_meta("last_poll_note", note or ("304 未变化" if not changed else f"获取 {len(events)} 条"), current)

        if note:
            self.log(f"地震源提示：{note}")

        # 地震源连续失败主动告警与恢复通知
        if source_name == "none":
            fail_streak = int(self.store.get_meta("poll_fail_streak", "0") or "0") + 1
            self.store.set_meta("poll_fail_streak", str(fail_streak), current)
            if fail_streak == 3:
                self.store.set_meta("poll_in_alert", "1", current)
                self.notifier.send(
                    "【告警】地震监测数据源连续失败",
                    f"时间：{format_dt(current)}（北京时间）\n已连续 {fail_streak} 次拉取地震台网及备源失败。\n详情：{note}",
                )
            return {"source": source_name, "changed": False, "fetched": 0, "triggered": [], "merged": []}

        if self.store.get_meta("poll_in_alert", "0") == "1":
            self.store.set_meta("poll_in_alert", "0", current)
            self.notifier.send(
                "【恢复】地震监测数据源已恢复正常",
                f"时间：{format_dt(current)}（北京时间）\n当前恢复使用源：{source_name}",
            )
        self.store.set_meta("poll_fail_streak", "0", current)

        if events:
            latest = max(events, key=lambda q: q.origin_time)
            self.store.set_meta(
                "latest_catalog_quake",
                f"{latest.origin_time_str} M{latest.magnitude:.1f} {latest.location}",
                current,
            )

        if not changed:
            return {"source": source_name, "changed": False, "fetched": 0, "triggered": [], "merged": []}

        triggered: list[str] = []
        merged: list[str] = []
        new_seen = 0
        seen_ids = self.store.get_seen_quake_ids()
        ignored_batch: list[tuple[Any, ...]] = []
        stamp = format_dt(current)

        # 按发震时间正序处理，确保先处理主震再处理后续余震
        for quake in sorted(events, key=lambda q: q.origin_time):
            if quake.quake_id in seen_ids:
                continue
            seen_ids.add(quake.quake_id)
            new_seen += 1
            active_events = self.store.list_events(status="active")
            ev_res = evaluate_quake(quake, self.gazetteer, active_events, self.settings, now=current)

            if ev_res.action == "ignore":
                ignored_batch.append(
                    (
                        quake.quake_id,
                        quake.source,
                        quake.origin_time_str,
                        float(quake.magnitude),
                        float(quake.lat),
                        float(quake.lon),
                        quake.depth_km,
                        quake.location,
                        "ignore",
                        ev_res.reason,
                        "",
                        stamp,
                    )
                )
                continue

            if ev_res.action == "merge_aftershock":
                parent_key = ev_res.linked_event_key
                dist_km = float(ev_res.aftershock_dist_km or 0.0)
                self.store.record_seen_quake(
                    quake_id=quake.quake_id,
                    source=quake.source,
                    origin_time=quake.origin_time_str,
                    magnitude=quake.magnitude,
                    lat=quake.lat,
                    lon=quake.lon,
                    depth_km=quake.depth_km,
                    location=quake.location,
                    action="merge_aftershock",
                    reason=ev_res.reason,
                    linked_event_key=parent_key,
                    now=current,
                )
                self.store.record_aftershock(
                    event_key=parent_key,
                    quake_id=quake.quake_id,
                    origin_time=quake.origin_time_str,
                    magnitude=quake.magnitude,
                    lat=quake.lat,
                    lon=quake.lon,
                    depth_km=quake.depth_km,
                    location=quake.location,
                    dist_km=dist_km,
                    now=current,
                )
                parent = self.store.get_event(parent_key)
                if parent:
                    event_dir = self.settings.events_dir / str(parent["folder_name"])
                    if event_dir.is_dir():
                        append_aftershock_json(
                            event_dir,
                            {
                                "quake_id": quake.quake_id,
                                "origin_time": quake.origin_time_str,
                                "magnitude": quake.magnitude,
                                "lat": quake.lat,
                                "lon": quake.lon,
                                "depth_km": quake.depth_km,
                                "location": quake.location,
                                "dist_km": round(dist_km, 2),
                            },
                        )
                    extend_note = ""
                    if self.settings.extend_on_aftershock:
                        old_exp = parse_beijing_time(str(parent["expires_at"]))
                        new_exp = max(old_exp, current + timedelta(days=self.settings.track_days))
                        if new_exp > old_exp:
                            self.store.update_event_fields(parent_key, expires_at=format_dt(new_exp))
                            extend_note = f"，追踪截止已顺延至 {format_dt(new_exp)}"
                    self.log(f"强余震归并：{quake.location} M{quake.magnitude:.1f} -> {parent_key}（距 {dist_km:.1f}km{extend_note}）")
                    self.notifier.send(
                        f"【余震归并】{quake.location} M{quake.magnitude:.1f}",
                        f"发震时间：{quake.origin_time_str}\n归并至活跃追踪：{parent_key}（{parent['name']}），距离 {dist_km:.1f} km{extend_note}",
                    )
                merged.append(quake.quake_id)
                continue

            # action == "trigger"
            if len(active_events) >= self.settings.max_active_events:
                reason = f"当前活跃事件已达上限 {self.settings.max_active_events}，暂未自动启动"
                self.store.record_seen_quake(
                    quake_id=quake.quake_id,
                    source=quake.source,
                    origin_time=quake.origin_time_str,
                    magnitude=quake.magnitude,
                    lat=quake.lat,
                    lon=quake.lon,
                    depth_km=quake.depth_km,
                    location=quake.location,
                    action="skipped_capacity",
                    reason=reason,
                    now=current,
                )
                self.log(f"触发跳过：{quake.location} M{quake.magnitude:.1f} — {reason}")
                self.notifier.send(
                    f"【容量预警】发现新震 {quake.location} M{quake.magnitude:.1f} 未自动启动",
                    f"{reason}。如需纳入追踪，可归档旧事件后手动执行 trigger 命令。",
                )
                continue

            created = self.activate_quake(
                quake,
                now=current,
                run_initial_round=run_initial_round,
            )
            self.store.record_seen_quake(
                quake_id=quake.quake_id,
                source=quake.source,
                origin_time=quake.origin_time_str,
                magnitude=quake.magnitude,
                lat=quake.lat,
                lon=quake.lon,
                depth_km=quake.depth_km,
                location=quake.location,
                action="trigger",
                reason=ev_res.reason,
                linked_event_key=str(created["event_key"]),
                now=current,
            )
            triggered.append(str(created["event_key"]))

        if ignored_batch:
            self.store.record_seen_quakes_batch(ignored_batch)

        if new_seen > 0:
            self.log(
                f"地震轮询完成（源={source_name}，总计 {len(events)} 条，新处理 {new_seen} 条，"
                f"触发 {len(triggered)}，余震归并 {len(merged)}）"
            )
        return {
            "source": source_name,
            "changed": True,
            "fetched": len(events),
            "new_seen": new_seen,
            "triggered": triggered,
            "merged": merged,
        }

    # ---------- 到期归档与整点采集 ----------
    def run_due_collections(self, now: datetime | None = None) -> list[str]:
        self.refresh_runtime_settings()
        current = now or now_beijing()
        executed: list[str] = []
        active_events = self.store.list_events(status="active")

        for ev in active_events:
            event_key = str(ev["event_key"])
            expires_at = parse_beijing_time(str(ev["expires_at"]))
            if current >= expires_at:
                self.store.update_event_fields(event_key, status="archived")
                self.log(
                    f"事件追踪到期已自动归档：{event_key}（累计正常 {ev['rounds_ok']} 轮，异常 {ev['rounds_fail']} 轮）"
                )
                self.notifier.send(
                    f"【归档】{ev['name']} M{ev['magnitude']} 追踪到期",
                    f"事件：{event_key}\n开始：{ev['started_at']}\n到期：{ev['expires_at']}\n"
                    f"累计正常轮次：{ev['rounds_ok']}，异常轮次：{ev['rounds_fail']}",
                )
                continue

            next_run_at = parse_beijing_time(str(ev["next_run_at"]))
            if current >= next_run_at:
                self.execute_event_round(event_key, now=current, advance_schedule=True)
                executed.append(event_key)

        return executed

    def probe_amap_key_once(self, now: datetime | None = None) -> tuple[bool, str]:
        """发送 1 条轻量路径请求（仅 cost）验证 AMAP_KEY 与网络是否畅通。"""
        current = now or now_beijing()
        if not self.settings.amap_key:
            msg = "未配置 AMAP_KEY"
            self.store.set_meta("last_amap_probe", f"FAIL({msg})", current)
            return False, msg
        dist_m, dur_s, status, _extras, c_ok, c_fail = fetch_amap_od(
            39.9087,
            116.3975,
            39.8949,
            116.3220,
            self.settings.amap_key,
            show_fields="cost",
        )
        self.store.add_quota_usage(c_ok, c_fail, now=current)
        if status == "OK":
            msg = f"OK ({format_dt(current)}, dis={dist_m}m, tm={dur_s}s)"
            self.store.set_meta("last_amap_probe", msg, current)
            return True, msg
        msg = f"FAIL ({format_dt(current)}, status={status})"
        self.store.set_meta("last_amap_probe", msg, current)
        return False, msg

    def maybe_probe_amap_weekly(self, now: datetime | None = None) -> None:
        if not self.settings.amap_probe_weekly or not self.settings.amap_key:
            return
        current = now or now_beijing()
        iso = current.isocalendar()
        week_tag = f"{iso.year}-W{iso.week:02d}"
        if self.store.get_meta("last_amap_probe_week") == week_tag:
            return
        # 每周一 09:00 后（或本周尚未探活时）执行 1 次探活（仅 4 次/月）
        if current.weekday() == 0 and current.hour < 9:
            return
        self.store.set_meta("last_amap_probe_week", week_tag, current)
        ok, msg = self.probe_amap_key_once(current)
        self.log(f"每周高德 Key 探活：{msg}")
        if not ok:
            self.notifier.send(
                "【告警】高德 AMAP_KEY 周检探活失败",
                f"时间：{format_dt(current)}（北京时间）\n结果：{msg}\n请及时检查高德 Key 额度、状态或网络连接，以免发震时无法采集。",
            )

    def maybe_send_daily_report(self, now: datetime | None = None) -> None:
        hour = self.settings.daily_report_hour
        if hour is None:
            return
        current = now or now_beijing()
        today_str = current.strftime("%Y-%m-%d")
        if current.hour != hour or self.store.get_meta("last_daily_report_date") == today_str:
            return
        self.store.set_meta("last_daily_report_date", today_str, current)
        active = self.store.list_events(status="active")
        usage = self.store.get_quota_summary(current)
        latest_q = self.store.get_meta("latest_catalog_quake", "暂无")
        probe_info = self.store.get_meta("last_amap_probe", "尚未探活")
        lines = [
            f"时间：{format_dt(current)}（北京时间）",
            f"触发阈值：M >= {self.settings.min_magnitude:.1f}（轮询 {self.settings.poll_interval_seconds}s）",
            f"台网最新目录：{latest_q}",
            f"高德 Key 探活：{probe_info}",
            f"当前活跃事件：{len(active)} 个",
            f"高德调用统计：今日 {usage['day_total']} / {self.settings.daily_quota_budget}，"
            f"本月 {usage['month_total']} / {self.settings.monthly_quota_budget}",
        ]
        for ev in active:
            lines.append(
                f"  - {ev['name']} M{ev['magnitude']}: 正常 {ev['rounds_ok']} 轮 / 异常 {ev['rounds_fail']} 轮，到期 {ev['expires_at']}"
            )
        self.notifier.send("【日报】中国地震交通自动追踪运行正常", "\n".join(lines))

    # ---------- 主守护循环 ----------
    def request_stop(self, signum: int = 0, _frame: object = None) -> None:
        self._stop_requested = True
        self.log(f"收到停止信号({signum})，正在安全退出…")

    def run_forever(self, start_http: bool = True) -> int:
        if not self.acquire_lock():
            return 1

        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)

        http_server = None
        if start_http and self.settings.status_http_port > 0:
            from app.status_server import start_status_server_background

            http_server = start_status_server_background(self.settings, self.store)
            self.log(f"本地状态页已启动：http://127.0.0.1:{self.settings.status_http_port}")

        channels = "/".join(self.notifier.enabled_channels) if self.notifier.enabled_channels else "未配置"
        key_state = f"已加载（来源: {self.settings.amap_key_source}）" if self.settings.amap_key else "未配置（仅监控不采高德）"
        self.log(
            f"中国地震道路通行自动追踪系统已启动（北京时间）| "
            f"触发阈值 M>={self.settings.min_magnitude:.1f} | 轮询间隔 {self.settings.poll_interval_seconds}s | "
            f"高德 Key {key_state} | 追踪周期 {self.settings.track_days}天 | "
            f"GeoJSON={self.settings.geojson_mode} | 推送={channels}"
        )
        self.store.set_meta("daemon_started_at", format_dt(now_beijing()))

        last_poll_mono = 0.0
        try:
            while not self._stop_requested:
                self.refresh_runtime_settings()
                now = now_beijing()
                self.store.set_meta("heartbeat_at", format_dt(now), now)

                mono = time.monotonic()
                if last_poll_mono == 0.0 or (mono - last_poll_mono) >= self.settings.poll_interval_seconds:
                    last_poll_mono = mono
                    try:
                        self.poll_once(now=now)
                    except Exception:
                        self.log(f"地震轮询异常:\n{traceback.format_exc()}")

                try:
                    self.run_due_collections(now=now_beijing())
                except Exception:
                    self.log(f"采集调度异常:\n{traceback.format_exc()}")

                try:
                    self.maybe_probe_amap_weekly(now=now_beijing())
                except Exception:
                    self.log(f"高德 Key 探活异常:\n{traceback.format_exc()}")

                self.maybe_send_daily_report(now=now_beijing())

                # 分段短休眠，确保 Ctrl+C / SIGTERM 秒级响应
                for _ in range(10):
                    if self._stop_requested:
                        break
                    time.sleep(1.0)
        finally:
            if http_server is not None:
                http_server.shutdown()
                http_server.server_close()
            self.release_lock()
            self.log("监控服务已安全停止。")
        return 0
