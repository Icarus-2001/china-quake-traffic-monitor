# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest
from datetime import datetime
from pathlib import Path

from app.config import load_settings
from app.od_builder import load_gazetteer
from app.quake_sources import (
    QuakeEvent,
    evaluate_quake,
    parse_ceic_records,
    parse_usgs_geojson,
    parse_wolfx_records,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestQuakeFilter(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.settings = load_settings(project_root=PROJECT_ROOT)
        cls.gazetteer = load_gazetteer(cls.settings.gazetteer_path, include_taiwan=False)

    def test_default_threshold_is_5_5(self) -> None:
        self.assertAlmostEqual(self.settings.min_magnitude, 5.5)
        self.assertEqual(self.settings.poll_interval_seconds, 60)

    def test_parsers(self) -> None:
        ceic = parse_ceic_records(
            [
                {
                    "id": "CC.20261214052716.9",
                    "time": "2026-12-14 05:13:19",
                    "latitude": 35.79,
                    "longitude": 105.38,
                    "depth": 10,
                    "magnitude": 5.8,
                    "location": "甘肃白银市会宁县",
                }
            ]
        )
        self.assertEqual(len(ceic), 1)
        self.assertEqual(ceic[0].quake_id, "CC.20261214052716.9")
        self.assertAlmostEqual(ceic[0].magnitude, 5.8)

        wolfx = parse_wolfx_records(
            {
                "No1": {
                    "type": "automatic",
                    "EventID": "AUTO.1",
                    "time": "2026-12-23 01:00:00",
                    "location": "四川",
                    "magnitude": "6.0",
                    "depth": "10",
                    "latitude": "30.0",
                    "longitude": "103.0",
                },
                "No2": {
                    "type": "reviewed",
                    "EventID": "CC.20261214052716.9",
                    "time": "2026-12-14 05:13:19",
                    "location": "甘肃白银市会宁县",
                    "magnitude": "5.8",
                    "depth": "10",
                    "latitude": "35.79",
                    "longitude": "105.38",
                },
            },
            reviewed_only=True,
        )
        self.assertEqual(len(wolfx), 1)
        self.assertEqual(wolfx[0].quake_id, "CC.20261214052716.9")

        usgs = parse_usgs_geojson(
            {
                "features": [
                    {
                        "id": "us7000abcd",
                        "properties": {
                            "mag": 6.1,
                            "time": 1797225199000,
                            "place": "20 km E of Huining, China",
                            "status": "reviewed",
                        },
                        "geometry": {"coordinates": [105.38, 35.79, 10.0]},
                    }
                ]
            }
        )
        self.assertEqual(len(usgs), 1)
        self.assertTrue(usgs[0].quake_id.startswith("USGS."))

    def test_trigger_and_filters(self) -> None:
        now = datetime(2026, 12, 14, 6, 0, 0)

        # 1. 甘肃会宁 M5.8 应触发
        huining = QuakeEvent("CC.1", "ceic", datetime(2026, 12, 14, 5, 13, 19), 5.8, 35.79, 105.38, 10.0, "甘肃白银市会宁县")
        res = evaluate_quake(huining, self.gazetteer, [], self.settings, now=now)
        self.assertEqual(res.action, "trigger")

        # 2. M5.4 低于 5.5 阈值应忽略
        small = QuakeEvent("CC.2", "ceic", datetime(2026, 12, 14, 5, 20, 0), 5.4, 35.79, 105.38, 10.0, "甘肃白银市会宁县")
        res = evaluate_quake(small, self.gazetteer, [], self.settings, now=now)
        self.assertEqual(res.action, "ignore")

        # 3. 青海海西州直辖区 M6.3（距最近县 >160km）因属于中国大陆地名必须触发
        haixi = QuakeEvent("CC.3", "ceic", datetime(2026, 12, 14, 5, 0, 0), 6.3, 37.98, 92.80, 10.0, "青海海西州直辖区")
        res = evaluate_quake(haixi, self.gazetteer, [], self.settings, now=now)
        self.assertEqual(res.action, "trigger")

        # 4. 台湾海域 / 台湾陆地 / 冰岛默认应忽略
        tw_sea = QuakeEvent("CC.4", "ceic", datetime(2026, 12, 14, 5, 0, 0), 6.2, 23.9, 121.8, 15.0, "台湾花莲县海域")
        self.assertEqual(evaluate_quake(tw_sea, self.gazetteer, [], self.settings, now=now).action, "ignore")

        tw_land = QuakeEvent("CC.5", "ceic", datetime(2026, 12, 14, 5, 0, 0), 6.0, 23.98, 121.60, 10.0, "台湾花莲县")
        self.assertEqual(evaluate_quake(tw_land, self.gazetteer, [], self.settings, now=now).action, "ignore")

        iceland = QuakeEvent("CC.6", "ceic", datetime(2026, 12, 14, 5, 0, 0), 6.5, 64.65, -17.25, 10.0, "冰岛")
        self.assertEqual(evaluate_quake(iceland, self.gazetteer, [], self.settings, now=now).action, "ignore")

        # 5. 超出 6 小时历史旧震应防回溯忽略
        old_quake = QuakeEvent("CC.7", "ceic", datetime(2026, 12, 13, 18, 0, 0), 6.8, 35.79, 105.38, 10.0, "甘肃白银市会宁县")
        self.assertEqual(evaluate_quake(old_quake, self.gazetteer, [], self.settings, now=now).action, "ignore")

    def test_aftershock_merge(self) -> None:
        now = datetime(2026, 10, 25, 20, 0, 0)
        active = [
            {
                "event_key": "20261022_巴青_M7.0_44540",
                "name": "巴青",
                "lat": 32.40,
                "lon": 93.79,
            }
        ]
        aftershock = QuakeEvent(
            "CC.20261025193441.9",
            "ceic",
            datetime(2026, 10, 25, 19, 25, 55),
            5.7,
            32.45,
            93.85,
            10.0,
            "西藏那曲市巴青县",
        )
        res = evaluate_quake(aftershock, self.gazetteer, active, self.settings, now=now)
        self.assertEqual(res.action, "merge_aftershock")
        self.assertEqual(res.linked_event_key, "20261022_巴青_M7.0_44540")
        self.assertIsNotNone(res.aftershock_dist_km)
        self.assertLess(res.aftershock_dist_km or 999.0, 20.0)


if __name__ == "__main__":
    unittest.main()
