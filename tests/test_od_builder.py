# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.config import load_settings
from app.od_builder import (
    build_event_plan,
    extract_place_name,
    load_gazetteer,
    materialize_event_dir,
)
from app.quake_sources import QuakeEvent

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestOdBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.settings = load_settings(project_root=PROJECT_ROOT)
        cls.gazetteer = load_gazetteer(cls.settings.gazetteer_path, include_taiwan=False)

    def test_extract_place_name(self) -> None:
        self.assertEqual(extract_place_name("甘肃白银市会宁县"), "会宁")
        self.assertEqual(extract_place_name("西藏那曲市巴青县"), "巴青")
        self.assertEqual(extract_place_name("青海海西州直辖区"), "海西")
        self.assertEqual(extract_place_name("云南普洱市墨江县"), "墨江")
        self.assertEqual(extract_place_name("青海海西州德令哈市"), "德令哈")
        self.assertEqual(extract_place_name("20 km E of Huining, China", fallback="会宁"), "会宁")

    def test_build_and_materialize_huining(self) -> None:
        quake = QuakeEvent(
            "CC.20261214052716.9",
            "ceic",
            datetime(2026, 12, 14, 5, 13, 19),
            5.8,
            35.79,
            105.38,
            10.0,
            "甘肃白银市会宁县",
        )
        meta, counties, od = build_event_plan(quake, self.gazetteer, self.settings)
        self.assertEqual(meta["name"], "会宁")
        self.assertEqual(meta["hub"], "会宁")
        self.assertEqual(len(counties), 30)
        self.assertLessEqual(len(od), 150)
        self.assertGreater(len(od), 60)
        self.assertEqual(len(od), len(set(zip(od["region_start"], od["region_end"]))))

        with tempfile.TemporaryDirectory() as tmp:
            ev_dir = materialize_event_dir(
                Path(tmp), meta, counties, od, started_at=datetime(2026, 12, 14, 5, 30, 0)
            )
            self.assertTrue((ev_dir / "event.json").is_file())
            self.assertTrue((ev_dir / "od" / "nodes.csv").is_file())
            self.assertTrue((ev_dir / "od" / "od.csv").is_file())
            map_file = ev_dir / "data" / "od_map.html"
            self.assertTrue(map_file.is_file())
            html_text = map_file.read_text(encoding="utf-8")
            self.assertIn("会宁", html_text)
            self.assertIn("L.control.scale", html_text)
            loaded_meta = json.loads((ev_dir / "event.json").read_text(encoding="utf-8"))
            self.assertEqual(loaded_meta["hub"], "会宁")

    def test_build_sparse_western_plateau(self) -> None:
        quake = QuakeEvent(
            "CC.20260616171532.2",
            "ceic",
            datetime(2026, 6, 16, 17, 6, 53),
            6.3,
            37.98,
            92.80,
            10.0,
            "青海海西州直辖区",
        )
        meta, counties, od = build_event_plan(quake, self.gazetteer, self.settings)
        self.assertEqual(meta["name"], "海西")
        self.assertEqual(len(counties), 30)
        self.assertLessEqual(len(od), 150)
        # 即使 150km 内不足 3 个县，也应自动取最近 3 县作为 layer1（3*2 = 6 对）
        l1 = od[od["layer"] == "layer1"]
        self.assertGreaterEqual(len(l1), 6)

    def test_build_v2_hybrid_no_ctrl_full_honeycomb(self) -> None:
        quake = QuakeEvent(
            "CC.20261214052716.9",
            "ceic",
            datetime(2026, 12, 14, 5, 13, 19),
            5.8,
            35.79,
            105.38,
            10.0,
            "甘肃白银市会宁县",
        )
        meta, nodes, od = build_event_plan(
            quake, self.gazetteer, self.settings, od_strategy="v2_hybrid", fetch_towns=False
        )
        self.assertEqual(meta["od_strategy"], "v2_hybrid")
        self.assertLessEqual(len(od), 150)
        self.assertGreaterEqual(len(od), 110)
        self.assertNotIn("layer_ctrl", set(od["layer"]))
        self.assertNotIn("layer3", set(od["layer"]))
        self.assertIn("layer1", set(od["layer"]))
        self.assertIn("layer2", set(od["layer"]))


if __name__ == "__main__":
    unittest.main()
