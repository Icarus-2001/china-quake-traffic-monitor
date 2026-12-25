# -*- coding: utf-8 -*-
"""SQLite 状态库：持久化已见地震、活跃事件、余震记录、高德日/月配额与运行心跳。"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.timeutil import format_dt, now_beijing


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS seen_quakes (
    quake_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    origin_time TEXT NOT NULL,
    magnitude REAL NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    depth_km REAL,
    location TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT DEFAULT '',
    linked_event_key TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracked_events (
    event_key TEXT PRIMARY KEY,
    quake_id TEXT NOT NULL,
    name TEXT NOT NULL,
    tag TEXT NOT NULL,
    magnitude REAL NOT NULL,
    origin_time TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    depth_km REAL,
    location TEXT NOT NULL,
    hub TEXT NOT NULL,
    folder_name TEXT NOT NULL,
    county_count INTEGER NOT NULL,
    od_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    next_run_at TEXT NOT NULL,
    rounds_ok INTEGER NOT NULL DEFAULT 0,
    rounds_fail INTEGER NOT NULL DEFAULT 0,
    in_alert INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT DEFAULT '',
    last_summary TEXT DEFAULT '',
    last_error TEXT DEFAULT '',
    interval_override_hours REAL
);

CREATE TABLE IF NOT EXISTS aftershocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL,
    quake_id TEXT NOT NULL UNIQUE,
    origin_time TEXT NOT NULL,
    magnitude REAL NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    depth_km REAL,
    location TEXT NOT NULL,
    dist_km REAL NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_ledger (
    day_str TEXT PRIMARY KEY,
    month_str TEXT NOT NULL,
    calls_ok INTEGER NOT NULL DEFAULT 0,
    calls_fail INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class StateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # 兼容已有旧库自动补列
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(tracked_events)").fetchall()
            }
            if "interval_override_hours" not in cols:
                conn.execute("ALTER TABLE tracked_events ADD COLUMN interval_override_hours REAL")

    # ---------- kv_meta ----------
    def set_meta(self, key: str, value: str, now: datetime | None = None) -> None:
        stamp = format_dt(now or now_beijing())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_meta(key, value, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, stamp),
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_meta WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def all_meta(self) -> dict[str, dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value, updated_at FROM kv_meta").fetchall()
            return {
                str(r["key"]): {"value": str(r["value"]), "updated_at": str(r["updated_at"])}
                for r in rows
            }

    # ---------- seen_quakes ----------
    def has_seen_quake(self, quake_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM seen_quakes WHERE quake_id=?", (quake_id,)).fetchone()
            return row is not None

    def get_seen_quake_ids(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT quake_id FROM seen_quakes").fetchall()
            return {str(r["quake_id"]) for r in rows}

    def record_seen_quakes_batch(self, rows: list[tuple[Any, ...]]) -> None:
        if not rows:
            return
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO seen_quakes(
                    quake_id, source, origin_time, magnitude, lat, lon, depth_km,
                    location, action, reason, linked_event_key, created_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def record_seen_quake(
        self,
        quake_id: str,
        source: str,
        origin_time: str,
        magnitude: float,
        lat: float,
        lon: float,
        depth_km: float | None,
        location: str,
        action: str,
        reason: str = "",
        linked_event_key: str = "",
        now: datetime | None = None,
    ) -> None:
        stamp = format_dt(now or now_beijing())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO seen_quakes(
                    quake_id, source, origin_time, magnitude, lat, lon, depth_km,
                    location, action, reason, linked_event_key, created_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    quake_id,
                    source,
                    origin_time,
                    float(magnitude),
                    float(lat),
                    float(lon),
                    depth_km,
                    location,
                    action,
                    reason,
                    linked_event_key,
                    stamp,
                ),
            )

    def recent_seen_quakes(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM seen_quakes ORDER BY origin_time DESC, created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- tracked_events ----------
    def insert_tracked_event(self, payload: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tracked_events(
                    event_key, quake_id, name, tag, magnitude, origin_time, lat, lon, depth_km,
                    location, hub, folder_name, county_count, od_count, status,
                    started_at, expires_at, next_run_at, rounds_ok, rounds_fail,
                    in_alert, last_run_at, last_summary, last_error
                ) VALUES(
                    :event_key, :quake_id, :name, :tag, :magnitude, :origin_time, :lat, :lon, :depth_km,
                    :location, :hub, :folder_name, :county_count, :od_count, :status,
                    :started_at, :expires_at, :next_run_at, :rounds_ok, :rounds_fail,
                    :in_alert, :last_run_at, :last_summary, :last_error
                )
                """,
                payload,
            )

    def get_event(self, event_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tracked_events WHERE event_key=?",
                (event_key,),
            ).fetchone()
            return dict(row) if row else None

    def list_events(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tracked_events WHERE status=? ORDER BY started_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tracked_events ORDER BY CASE status "
                    "WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, started_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def update_event_fields(self, event_key: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [event_key]
        with self._connect() as conn:
            conn.execute(f"UPDATE tracked_events SET {cols} WHERE event_key=?", vals)

    # ---------- aftershocks ----------
    def record_aftershock(
        self,
        event_key: str,
        quake_id: str,
        origin_time: str,
        magnitude: float,
        lat: float,
        lon: float,
        depth_km: float | None,
        location: str,
        dist_km: float,
        now: datetime | None = None,
    ) -> None:
        stamp = format_dt(now or now_beijing())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO aftershocks(
                    event_key, quake_id, origin_time, magnitude, lat, lon, depth_km,
                    location, dist_km, recorded_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_key,
                    quake_id,
                    origin_time,
                    float(magnitude),
                    float(lat),
                    float(lon),
                    depth_km,
                    location,
                    float(dist_km),
                    stamp,
                ),
            )

    def list_aftershocks(self, event_key: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM aftershocks WHERE event_key=? ORDER BY origin_time DESC",
                (event_key,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- quota_ledger ----------
    def add_quota_usage(self, calls_ok: int, calls_fail: int, now: datetime | None = None) -> None:
        dt = now or now_beijing()
        day_str = dt.strftime("%Y-%m-%d")
        month_str = dt.strftime("%Y-%m")
        stamp = format_dt(dt)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO quota_ledger(day_str, month_str, calls_ok, calls_fail, updated_at)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(day_str) DO UPDATE SET
                    calls_ok = calls_ok + excluded.calls_ok,
                    calls_fail = calls_fail + excluded.calls_fail,
                    updated_at = excluded.updated_at
                """,
                (day_str, month_str, int(calls_ok), int(calls_fail), stamp),
            )

    def get_quota_summary(self, now: datetime | None = None) -> dict[str, int]:
        dt = now or now_beijing()
        day_str = dt.strftime("%Y-%m-%d")
        month_str = dt.strftime("%Y-%m")
        with self._connect() as conn:
            drow = conn.execute(
                "SELECT calls_ok, calls_fail FROM quota_ledger WHERE day_str=?",
                (day_str,),
            ).fetchone()
            mrow = conn.execute(
                "SELECT COALESCE(SUM(calls_ok), 0) AS ok, COALESCE(SUM(calls_fail), 0) AS fail "
                "FROM quota_ledger WHERE month_str=?",
                (month_str,),
            ).fetchone()
        day_ok = int(drow["calls_ok"]) if drow else 0
        day_fail = int(drow["calls_fail"]) if drow else 0
        month_ok = int(mrow["ok"]) if mrow else 0
        month_fail = int(mrow["fail"]) if mrow else 0
        return {
            "day_ok": day_ok,
            "day_fail": day_fail,
            "day_total": day_ok + day_fail,
            "month_ok": month_ok,
            "month_fail": month_fail,
            "month_total": month_ok + month_fail,
        }
