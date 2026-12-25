# -*- coding: utf-8 -*-
"""配置加载与校验（只从环境变量或 .env 读取，绝不打印或复制 Key）。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 允许通过看板热修改的安全参数白名单（绝不包含 AMAP_KEY / 推送 Token 等敏感凭证）
RUNTIME_EDITABLE_FIELDS = {
    "min_magnitude",
    "poll_interval_seconds",
    "od_strategy",
    "counties_per_event",
    "max_od_per_event",
    "track_days",
    "phase1_days",
    "phase1_interval_hours",
    "phase2_interval_hours",
    "daily_quota_budget",
    "monthly_quota_budget",
    "geojson_mode",
    "enable_weather_collect",
    "enable_shakemap_sync",
    "daily_report_hour",
}


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    with path.open(encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                values[key] = val
    return values


def _as_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _as_int(raw: str | None, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        val = int(float(str(raw).strip())) if raw not in (None, "") else default
    except ValueError:
        val = default
    if minimum is not None:
        val = max(minimum, val)
    if maximum is not None:
        val = min(maximum, val)
    return val


def _as_float(
    raw: str | None,
    default: float,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    try:
        val = float(str(raw).strip()) if raw not in (None, "") else default
    except ValueError:
        val = default
    if minimum is not None:
        val = max(minimum, val)
    if maximum is not None:
        val = min(maximum, val)
    return val


@dataclass(frozen=True)
class Settings:
    project_root: Path
    data_dir: Path
    gazetteer_path: Path
    events_dir: Path
    state_dir: Path
    db_path: Path
    log_path: Path
    lock_path: Path

    amap_key: str
    amap_key_source: str

    min_magnitude: float
    poll_interval_seconds: int
    max_event_age_hours: float
    include_taiwan: bool
    include_offshore: bool
    border_trigger_km: float
    enable_backup_sources: bool
    ceic_data_url: str
    wolfx_cenc_url: str
    usgs_query_url: str

    counties_per_event: int
    max_od_per_event: int
    od_strategy: str  # "legacy" | "v2_hybrid"
    show_fields: str
    alternative_route: int
    geojson_mode: str  # "gzip" | "raw" | "none"
    amap_delay_seconds: float
    enable_weather_collect: bool
    open_meteo_url: str
    enable_shakemap_sync: bool
    shakemap_sync_interval_hours: float

    track_days: int
    phase1_days: int
    phase1_interval_hours: float
    phase2_interval_hours: float
    aftershock_radius_km: float
    extend_on_aftershock: bool
    max_active_events: int
    monthly_quota_budget: int
    daily_quota_budget: int

    status_http_port: int
    dashboard_admin_pin: str
    amap_probe_weekly: bool

    pushplus_token: str
    serverchan_key: str
    webhook_url: str
    alert_fail_threshold: int
    daily_report_hour: int | None


def _discover_amap_key(project_root: Path, merged: dict[str, str]) -> tuple[str, str]:
    """查找 AMAP_KEY：优先环境变量 / 项目 .env，本机模式兼容回退工作区同级 .env（不复制 Key）。"""
    env_key = os.environ.get("AMAP_KEY", "").strip()
    if env_key:
        return env_key, "env:AMAP_KEY"
    local_key = merged.get("AMAP_KEY", "").strip()
    if local_key:
        return local_key, str(project_root / ".env")

    parent = project_root.parent
    if parent.is_dir():
        candidates = [parent / ".env"]
        candidates.extend(sorted(p for p in parent.glob("*/.env") if p.parent != project_root))
        for cand in candidates:
            vals = _parse_env_file(cand)
            key = vals.get("AMAP_KEY", "").strip()
            if key:
                return key, f"fallback:{cand.parent.name}/.env"
    return "", "missing"


def load_settings(project_root: Path | None = None, env_file: Path | None = None) -> Settings:
    root = (project_root or PROJECT_ROOT).resolve()
    env_path = env_file or (root / ".env")
    file_values = _parse_env_file(env_path)

    def get(name: str) -> str | None:
        if name in os.environ and os.environ[name].strip() != "":
            return os.environ[name].strip()
        return file_values.get(name)

    amap_key, amap_key_source = _discover_amap_key(root, file_values)

    geojson_mode = (get("GEOJSON_MODE") or "gzip").strip().lower()
    if geojson_mode not in {"gzip", "raw", "none"}:
        geojson_mode = "gzip"

    od_strategy = (get("OD_STRATEGY") or "legacy").strip().lower()
    if od_strategy not in {"legacy", "v2_hybrid"}:
        od_strategy = "legacy"

    daily_raw = (get("DAILY_REPORT_HOUR") or "").strip()
    daily_report_hour: int | None = None
    if daily_raw:
        try:
            h = int(daily_raw)
            if 0 <= h <= 23:
                daily_report_hour = h
        except ValueError:
            daily_report_hour = None

    events_dir = Path(get("EVENTS_DIR") or (root / "events"))
    state_dir = Path(get("STATE_DIR") or (root / "state"))
    data_dir = root / "data"

    return Settings(
        project_root=root,
        data_dir=data_dir,
        gazetteer_path=data_dir / "counties.csv",
        events_dir=events_dir,
        state_dir=state_dir,
        db_path=state_dir / "monitor.db",
        log_path=state_dir / "monitor.log",
        lock_path=state_dir / "monitor.lock",
        amap_key=amap_key,
        amap_key_source=amap_key_source,
        min_magnitude=_as_float(get("MIN_MAGNITUDE"), 5.5, minimum=1.0, maximum=10.0),
        poll_interval_seconds=_as_int(get("POLL_INTERVAL_SECONDS"), 60, minimum=30, maximum=3600),
        max_event_age_hours=_as_float(get("MAX_EVENT_AGE_HOURS"), 6.0, minimum=0.5, maximum=720.0),
        include_taiwan=_as_bool(get("INCLUDE_TAIWAN"), False),
        include_offshore=_as_bool(get("INCLUDE_OFFSHORE"), False),
        border_trigger_km=_as_float(get("BORDER_TRIGGER_KM"), 50.0, minimum=0.0, maximum=300.0),
        enable_backup_sources=_as_bool(get("ENABLE_BACKUP_SOURCES"), True),
        ceic_data_url=(get("CEIC_DATA_URL") or "https://www.ceic.ac.cn/data/data.json").strip(),
        wolfx_cenc_url=(get("WOLFX_CENC_URL") or "https://api.wolfx.jp/cenc_eqlist.json").strip(),
        usgs_query_url=(get("USGS_QUERY_URL") or "https://earthquake.usgs.gov/fdsnws/event/1/query").strip(),
        counties_per_event=_as_int(get("COUNTIES_PER_EVENT"), 30, minimum=5, maximum=40),
        max_od_per_event=_as_int(get("MAX_OD_PER_EVENT"), 150, minimum=10, maximum=200),
        od_strategy=od_strategy,
        show_fields=(get("SHOW_FIELDS") or "cost,tmcs,polyline").strip(),
        alternative_route=_as_int(get("ALTERNATIVE_ROUTE"), 3, minimum=1, maximum=3),
        geojson_mode=geojson_mode,
        amap_delay_seconds=_as_float(get("AMAP_DELAY_SECONDS"), 0.4, minimum=0.35, maximum=5.0),
        enable_weather_collect=_as_bool(get("ENABLE_WEATHER_COLLECT"), True),
        open_meteo_url=(get("OPEN_METEO_URL") or "https://api.open-meteo.com/v1/forecast").strip(),
        enable_shakemap_sync=_as_bool(get("ENABLE_SHAKEMAP_SYNC"), True),
        shakemap_sync_interval_hours=_as_float(get("SHAKEMAP_SYNC_INTERVAL_HOURS"), 6.0, minimum=1.0, maximum=48.0),
        track_days=_as_int(get("TRACK_DAYS"), 14, minimum=1, maximum=180),
        phase1_days=_as_int(get("PHASE1_DAYS"), 7, minimum=1, maximum=180),
        phase1_interval_hours=_as_float(get("PHASE1_INTERVAL_HOURS"), 1.0, minimum=0.5, maximum=24.0),
        phase2_interval_hours=_as_float(get("PHASE2_INTERVAL_HOURS"), 2.0, minimum=0.5, maximum=24.0),
        aftershock_radius_km=_as_float(get("AFTERSHOCK_RADIUS_KM"), 100.0, minimum=10.0, maximum=500.0),
        extend_on_aftershock=_as_bool(get("EXTEND_ON_AFTERSHOCK"), True),
        max_active_events=_as_int(get("MAX_ACTIVE_EVENTS"), 3, minimum=1, maximum=10),
        monthly_quota_budget=_as_int(get("MONTHLY_QUOTA_BUDGET"), 140000, minimum=1000, maximum=10000000),
        daily_quota_budget=_as_int(get("DAILY_QUOTA_BUDGET"), 4800, minimum=100, maximum=1000000),
        status_http_port=_as_int(get("STATUS_HTTP_PORT"), 8787, minimum=0, maximum=65535),
        dashboard_admin_pin=(get("DASHBOARD_ADMIN_PIN") or "").strip(),
        amap_probe_weekly=_as_bool(get("AMAP_PROBE_WEEKLY"), True),
        pushplus_token=(get("PUSHPLUS_TOKEN") or "").strip(),
        serverchan_key=(get("SERVERCHAN_KEY") or "").strip(),
        webhook_url=(get("WEBHOOK_URL") or "").strip(),
        alert_fail_threshold=_as_int(get("ALERT_FAIL_THRESHOLD"), 3, minimum=1, maximum=200),
        daily_report_hour=daily_report_hour,
    )


def sanitize_runtime_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    """校验并规范化来自看板的运行时参数覆盖字典。"""
    clean: dict[str, Any] = {}
    if not isinstance(raw, dict):
        return clean

    if "min_magnitude" in raw and raw["min_magnitude"] not in (None, ""):
        clean["min_magnitude"] = round(_as_float(str(raw["min_magnitude"]), 5.5, minimum=1.0, maximum=10.0), 1)
    if "poll_interval_seconds" in raw and raw["poll_interval_seconds"] not in (None, ""):
        clean["poll_interval_seconds"] = _as_int(str(raw["poll_interval_seconds"]), 60, minimum=30, maximum=3600)
    if "od_strategy" in raw and raw["od_strategy"] not in (None, ""):
        val = str(raw["od_strategy"]).strip().lower()
        if val in {"legacy", "v2_hybrid"}:
            clean["od_strategy"] = val
    if "counties_per_event" in raw and raw["counties_per_event"] not in (None, ""):
        clean["counties_per_event"] = _as_int(str(raw["counties_per_event"]), 30, minimum=5, maximum=40)
    if "max_od_per_event" in raw and raw["max_od_per_event"] not in (None, ""):
        clean["max_od_per_event"] = _as_int(str(raw["max_od_per_event"]), 150, minimum=10, maximum=200)
    if "track_days" in raw and raw["track_days"] not in (None, ""):
        clean["track_days"] = _as_int(str(raw["track_days"]), 14, minimum=1, maximum=180)
    if "phase1_days" in raw and raw["phase1_days"] not in (None, ""):
        clean["phase1_days"] = _as_int(str(raw["phase1_days"]), 7, minimum=1, maximum=180)
    if "phase1_interval_hours" in raw and raw["phase1_interval_hours"] not in (None, ""):
        clean["phase1_interval_hours"] = _as_float(str(raw["phase1_interval_hours"]), 1.0, minimum=0.5, maximum=24.0)
    if "phase2_interval_hours" in raw and raw["phase2_interval_hours"] not in (None, ""):
        clean["phase2_interval_hours"] = _as_float(str(raw["phase2_interval_hours"]), 2.0, minimum=0.5, maximum=24.0)
    if "daily_quota_budget" in raw and raw["daily_quota_budget"] not in (None, ""):
        clean["daily_quota_budget"] = _as_int(str(raw["daily_quota_budget"]), 4800, minimum=100, maximum=1000000)
    if "monthly_quota_budget" in raw and raw["monthly_quota_budget"] not in (None, ""):
        clean["monthly_quota_budget"] = _as_int(str(raw["monthly_quota_budget"]), 140000, minimum=1000, maximum=10000000)
    if "geojson_mode" in raw and raw["geojson_mode"] not in (None, ""):
        gm = str(raw["geojson_mode"]).strip().lower()
        if gm in {"gzip", "raw", "none"}:
            clean["geojson_mode"] = gm
    if "enable_weather_collect" in raw and raw["enable_weather_collect"] is not None:
        v = raw["enable_weather_collect"]
        clean["enable_weather_collect"] = v if isinstance(v, bool) else _as_bool(str(v), True)
    if "enable_shakemap_sync" in raw and raw["enable_shakemap_sync"] is not None:
        v = raw["enable_shakemap_sync"]
        clean["enable_shakemap_sync"] = v if isinstance(v, bool) else _as_bool(str(v), True)
    if "daily_report_hour" in raw:
        v = raw["daily_report_hour"]
        if v in (None, "", "none", "off"):
            clean["daily_report_hour"] = None
        else:
            try:
                h = int(float(str(v).strip()))
                if 0 <= h <= 23:
                    clean["daily_report_hour"] = h
            except ValueError:
                pass
    return clean


def apply_runtime_overrides(base: Settings, store: Any) -> Settings:
    """将 SQLite kv_meta 中保存的看板热调参数叠加到 base Settings 上（免重启生效）。"""
    if store is None:
        return base
    merged: dict[str, Any] = {}
    raw_json = store.get_meta("runtime_overrides", "").strip()
    if raw_json:
        try:
            loaded = json.loads(raw_json)
            if isinstance(loaded, dict):
                merged.update(sanitize_runtime_overrides(loaded))
        except ValueError:
            pass
    # 兼容独立保存的 od_strategy 键
    legacy_strat = store.get_meta("od_strategy", "").strip().lower()
    if legacy_strat in {"legacy", "v2_hybrid"} and "od_strategy" not in merged:
        merged["od_strategy"] = legacy_strat
    if not merged:
        return base
    return replace(base, **merged)
