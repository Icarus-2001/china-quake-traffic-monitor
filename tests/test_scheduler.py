# -*- coding: utf-8 -*-
from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from app.amap_collector import RoundResult, _extract_route_extras, _write_geojson_snapshots
from app.aux_collectors import _extract_current_visibility, weather_code_to_zh
from app.config import load_settings
from app.od_builder import load_gazetteer
from app.quake_sources import QuakeEvent
from app.scheduler import MonitorEngine
from app.state_store import StateStore
from app.status_server import (
    _build_event_zip_bytes,
    apply_event_action,
    apply_od_strategy_change,
    apply_runtime_config_update,
    build_status_snapshot,
    render_dashboard_html,
    render_event_detail_html,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FakeFeedManager:
    def __init__(self, events: list[QuakeEvent]) -> None:
        self.events = events

    def poll(self, force_full: bool = False):
        return list(self.events), "ceic_mock", True, ""


class TestScheduler(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_settings = load_settings(project_root=PROJECT_ROOT)
        cls.gazetteer = load_gazetteer(cls.base_settings.gazetteer_path, include_taiwan=False)

    def _make_engine(self, tmp: Path, events: list[QuakeEvent], call_log: list[str]) -> MonitorEngine:
        settings = replace(
            self.base_settings,
            events_dir=tmp / "events",
            state_dir=tmp / "state",
            db_path=tmp / "state" / "monitor.db",
            log_path=tmp / "state" / "monitor.log",
            lock_path=tmp / "state" / "monitor.lock",
            amap_key="TEST_DUMMY_KEY",
            amap_key_source="test",
            pushplus_token="",
            serverchan_key="",
            webhook_url="",
            enable_weather_collect=False,
            enable_shakemap_sync=False,
        )

        def fake_collector(event_dir: Path, tag: str, **kwargs) -> RoundResult:
            call_log.append(tag)
            csv_path = event_dir / "data" / "amap" / f"1-1mock-{tag}.csv"
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            csv_path.write_text("status\nOK\n", encoding="utf-8")
            return RoundResult(
                csv_path=csv_path,
                geojson_paths=[],
                ok_count=150,
                fail_count=0,
                total_count=150,
                api_calls_ok=150,
                api_calls_fail=0,
                failure_summary=None,
            )

        store = StateStore(settings.db_path)
        return MonitorEngine(
            settings=settings,
            store=store,
            feed_manager=FakeFeedManager(events),  # type: ignore[arg-type]
            collector_fn=fake_collector,
            gazetteer=self.gazetteer,
        )

    def test_trigger_dedupe_aftershock_and_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            calls: list[str] = []
            t0 = datetime(2026, 12, 14, 5, 30, 0)
            mainshock = QuakeEvent(
                "CC.20261214052716.9",
                "ceic",
                datetime(2026, 12, 14, 5, 13, 19),
                5.8,
                35.79,
                105.38,
                10.0,
                "甘肃白银市会宁县",
            )
            engine = self._make_engine(tmp, [mainshock], calls)

            # 首次轮询：自动建网 + 立刻采首轮
            r1 = engine.poll_once(now=t0)
            self.assertEqual(len(r1["triggered"]), 1)
            self.assertEqual(calls, ["会宁"])
            event_key = r1["triggered"][0]
            usage = engine.store.get_quota_summary(t0)
            self.assertEqual(usage["month_total"], 150)

            # 二次轮询同一目录：绝不重复触发
            r2 = engine.poll_once(now=t0 + timedelta(minutes=3))
            self.assertEqual(r2["triggered"], [])
            self.assertEqual(calls, ["会宁"])

            # 2 天后同一区域发生 5.6 级余震 -> 自动归并并延期
            t_after = t0 + timedelta(days=2)
            aftershock = QuakeEvent(
                "CC.20261216053000.1",
                "ceic",
                t_after - timedelta(minutes=10),
                5.6,
                35.85,
                105.42,
                10.0,
                "甘肃白银市会宁县",
            )
            engine.feed_manager = FakeFeedManager([aftershock, mainshock])  # type: ignore[assignment]
            ev_before = engine.store.get_event(event_key)
            assert ev_before is not None
            r3 = engine.poll_once(now=t_after)
            self.assertEqual(r3["triggered"], [])
            self.assertEqual(len(r3["merged"]), 1)
            ev_after = engine.store.get_event(event_key)
            assert ev_after is not None
            self.assertGreater(ev_after["expires_at"], ev_before["expires_at"])

            # 状态面板、详情页与 ZIP 打包验证
            snap = build_status_snapshot(engine.settings, engine.store)
            html_page = render_dashboard_html(snap)
            self.assertIn("会宁", html_page)
            self.assertIn("150", html_page)
            self.assertIn("详情趋势", html_page)
            ev_dir = engine.settings.events_dir / str(ev_after["folder_name"])
            detail_html = render_event_detail_html(engine.settings, engine.store, str(ev_after["folder_name"]), ev_dir)
            self.assertIn("实时追踪详情", detail_html)
            self.assertIn("下载轻量包", detail_html)
            self.assertIn("暂停采集", detail_html)
            zip_bytes = _build_event_zip_bytes(ev_dir, include_geojson=False)
            self.assertGreater(len(zip_bytes), 100)

            # 看板按钮控制：暂停 -> 继续 -> 调频 -> 口令校验
            code, body = apply_event_action(engine.settings, engine.store, {"event_key": event_key, "action": "pause"})
            self.assertEqual(code, 200)
            self.assertEqual(engine.store.get_event(event_key)["status"], "paused")

            code, body = apply_event_action(engine.settings, engine.store, {"event_key": event_key, "action": "resume"})
            self.assertEqual(code, 200)
            self.assertEqual(engine.store.get_event(event_key)["status"], "active")

            code, body = apply_event_action(
                engine.settings, engine.store, {"event_key": event_key, "action": "set_interval", "hours": "0.5"}
            )
            self.assertEqual(code, 200)
            self.assertAlmostEqual(engine.store.get_event(event_key)["interval_override_hours"], 0.5)
            # 恢复为默认自动分阶段以便后续断言
            apply_event_action(
                engine.settings, engine.store, {"event_key": event_key, "action": "set_interval", "hours": "auto"}
            )
            ev_after = engine.store.get_event(event_key)
            assert ev_after is not None

            # 口令校验保护
            pin_settings = replace(engine.settings, dashboard_admin_pin="9527")
            code_bad, _ = apply_event_action(pin_settings, engine.store, {"event_key": event_key, "action": "pause", "pin": "0000"})
            self.assertEqual(code_bad, 403)
            code_ok, _ = apply_event_action(pin_settings, engine.store, {"event_key": event_key, "action": "pause", "pin": "9527"})
            self.assertEqual(code_ok, 200)
            apply_event_action(pin_settings, engine.store, {"event_key": event_key, "action": "resume", "pin": "9527"})

            # 看板一键切换建网方案（热生效）
            self.assertEqual(engine.get_active_od_strategy(), "legacy")
            sc, sbody = apply_od_strategy_change(engine.settings, engine.store, {"od_strategy": "v2_hybrid"})
            self.assertEqual(sc, 200)
            self.assertEqual(sbody["od_strategy"], "v2_hybrid")
            self.assertEqual(engine.get_active_od_strategy(), "v2_hybrid")
            apply_od_strategy_change(engine.settings, engine.store, {"od_strategy": "legacy"})
            self.assertEqual(engine.get_active_od_strategy(), "legacy")

            # 看板热调震级阈值与多参数 -> 即时生效 -> 一键恢复默认
            rc, rbody = apply_runtime_config_update(
                engine.settings,
                engine.store,
                {
                    "min_magnitude": 4.2,
                    "daily_quota_budget": 9000,
                    "track_days": 21,
                    "od_strategy": "v2_hybrid",
                },
            )
            self.assertEqual(rc, 200)
            engine.refresh_runtime_settings()
            self.assertAlmostEqual(engine.settings.min_magnitude, 4.2)
            self.assertEqual(engine.settings.daily_quota_budget, 9000)
            self.assertEqual(engine.settings.track_days, 21)
            self.assertEqual(engine.settings.od_strategy, "v2_hybrid")

            rc2, _ = apply_runtime_config_update(engine.settings, engine.store, {"reset": True})
            self.assertEqual(rc2, 200)
            engine.refresh_runtime_settings()
            self.assertAlmostEqual(engine.settings.min_magnitude, 5.5)
            self.assertEqual(engine.settings.od_strategy, "legacy")

            # 第 1 天间隔应为 1h；第 9 天应进入阶段 2（2h）
            active = engine.store.list_events(status="active")
            self.assertAlmostEqual(engine.compute_interval_hours(ev_after, active, t0 + timedelta(days=1)), 1.0)
            self.assertAlmostEqual(engine.compute_interval_hours(ev_after, active, t0 + timedelta(days=9)), 2.0)

            # 到期后自动归档
            engine.run_due_collections(now=t_after + timedelta(days=engine.settings.track_days + 1))
            ev_done = engine.store.get_event(event_key)
            assert ev_done is not None
            self.assertEqual(ev_done["status"], "archived")

    def test_concurrency_interval_scaling_and_quota_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            calls: list[str] = []
            t0 = datetime(2026, 12, 14, 5, 30, 0)
            q1 = QuakeEvent("CC.Q1", "ceic", t0 - timedelta(minutes=10), 5.8, 35.79, 105.38, 10.0, "甘肃白银市会宁县")
            q2 = QuakeEvent("CC.Q2", "ceic", t0 - timedelta(minutes=5), 6.2, 32.40, 93.79, 10.0, "西藏那曲市巴青县")
            engine = self._make_engine(tmp, [q1, q2], calls)
            engine.poll_once(now=t0)
            active = engine.store.list_events(status="active")
            self.assertEqual(len(active), 2)
            # 两个 150 对并发（300*24*30=216000 > 140000）应自动平滑降频到 >= 2h
            scaled_interval = engine.compute_interval_hours(active[0], active, t0 + timedelta(hours=1))
            self.assertGreaterEqual(scaled_interval, 2.0)

            # 模拟当月调用接近上限，触发配额护栏
            engine.store.add_quota_usage(engine.settings.monthly_quota_budget, 0, now=t0)
            allowed, reason = engine.check_quota_allowance(150, t0)
            self.assertFalse(allowed)
            self.assertIn("月预算上限", reason)

    def test_geojson_gzip_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            ev_dir = Path(tmp_str)
            bundle = {
                "polyline": [{"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[105.0, 35.0], [105.1, 35.1]]}, "properties": {"od_id": "L1-01"}}],
                "tmcs": [],
            }
            paths = _write_geojson_snapshots(ev_dir, bundle, datetime(2026, 12, 14, 6, 0, 0), "会宁", "gzip")
            self.assertEqual(len(paths), 1)
            self.assertTrue(paths[0].name.endswith(".geojson.gz"))
            loaded = json.loads(gzip.decompress(paths[0].read_bytes()).decode("utf-8"))
            self.assertEqual(loaded["type"], "FeatureCollection")
            self.assertEqual(len(loaded["features"]), 1)

    def test_hot_interval_override_and_feed_alert(self) -> None:
        class FailingFeed:
            def poll(self, force_full: bool = False):
                return [], "none", False, "CEIC timeout"

        class SpyNotifier:
            enabled_channels = ["Spy"]

            def __init__(self) -> None:
                self.sent: list[str] = []

            def send(self, title: str, content: str) -> list[str]:
                self.sent.append(title)
                return ["Spy:OK"]

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            calls: list[str] = []
            t0 = datetime(2026, 12, 14, 5, 30, 0)
            q1 = QuakeEvent("CC.HOT1", "ceic", t0 - timedelta(minutes=10), 5.8, 35.79, 105.38, 10.0, "甘肃白银市会宁县")
            engine = self._make_engine(tmp, [q1], calls)
            spy = SpyNotifier()
            engine.notifier = spy  # type: ignore[assignment]
            res = engine.poll_once(now=t0)
            key = res["triggered"][0]
            ev = engine.store.get_event(key)
            assert ev is not None

            # 1. 数据库单事件频率覆写生效
            engine.store.update_event_fields(key, interval_override_hours=0.5)
            ev2 = engine.store.get_event(key)
            assert ev2 is not None
            self.assertAlmostEqual(engine.compute_interval_hours(ev2, [ev2], t0 + timedelta(hours=1)), 0.5)

            # 2. event.json 热覆写优先级更高
            ev_json = engine.settings.events_dir / str(ev2["folder_name"]) / "event.json"
            data = json.loads(ev_json.read_text(encoding="utf-8"))
            data["interval_hours"] = 3.0
            ev_json.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            self.assertAlmostEqual(engine.compute_interval_hours(ev2, [ev2], t0 + timedelta(hours=1)), 3.0)

            # 3. 地震源连续 3 次失败应触发告警，恢复后发恢复通知
            engine.feed_manager = FailingFeed()  # type: ignore[assignment]
            for i in range(3):
                engine.poll_once(now=t0 + timedelta(minutes=i + 1))
            self.assertTrue(any("监测数据源连续失败" in t for t in spy.sent))

            engine.feed_manager = FakeFeedManager([q1])  # type: ignore[assignment]
            engine.poll_once(now=t0 + timedelta(minutes=5))
            self.assertTrue(any("监测数据源已恢复" in t for t in spy.sent))
            self.assertIn("会宁", engine.store.get_meta("latest_catalog_quake"))

    def test_zero_quota_metrics_and_aux_parsers(self) -> None:
        paths = [
            {
                "distance": "100000",
                "restriction": "0",
                "cost": {"duration": "4000", "tolls": "45", "toll_distance": "60000", "traffic_lights": "3"},
                "steps": [
                    {
                        "road_name": "G22青兰高速入口",
                        "step_distance": "60000",
                        "polyline": "105.0,35.0;105.5,35.5",
                        "tmcs": [
                            {"tmc_status": "畅通", "tmc_distance": "50000", "tmc_polyline": "105.0,35.0;105.4,35.4"},
                            {"tmc_status": "未知", "tmc_distance": "10000", "tmc_polyline": "105.4,35.4;105.5,35.5"},
                        ],
                    },
                    {
                        "road_name": "312国道",
                        "step_distance": "40000",
                        "polyline": "105.5,35.5;105.8,35.8",
                        "tmcs": [
                            {"tmc_status": "拥堵", "tmc_distance": "40000", "tmc_polyline": "105.5,35.5;105.8,35.8"},
                        ],
                    },
                ],
            },
            {"distance": "120000", "cost": {"duration": "5000"}},
            {"distance": "135000", "cost": {"duration": "6000"}},
        ]
        ex = _extract_route_extras(paths, {"cost", "tmcs", "polyline"}, 100000, 4000)
        self.assertEqual(ex["restriction"], 0)
        self.assertEqual(ex["paths_count"], 3)
        self.assertEqual(ex["alt1_dis"], 120000)
        self.assertEqual(ex["alt1_tm"], 5000)
        self.assertEqual(ex["alt2_tm"], 6000)
        self.assertEqual(ex["detour_time_ratio"], "1.2500")
        self.assertEqual(ex["highway_distance_m"], 60000)
        self.assertEqual(ex["highway_ratio"], "0.6000")
        self.assertEqual(ex["tmc_unknown_ratio"], "0.1000")
        self.assertEqual(ex["major_roads"], "G22青兰高速|312国道")
        self.assertEqual(len(ex["route_hash"]), 12)

        self.assertEqual(weather_code_to_zh(71), "小雪")
        self.assertEqual(
            _extract_current_visibility(
                {"hourly": {"time": ["2026-12-25T13:00", "2026-12-25T14:00"], "visibility": [18000, 12000]}},
                "2026-12-25T14:15",
            ),
            12000,
        )


if __name__ == "__main__":
    unittest.main()
