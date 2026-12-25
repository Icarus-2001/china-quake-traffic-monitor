<div align="center">

# China Quake Traffic Monitor

**Automated 24/7 Post-Earthquake Road Traffic & Resilience Data Collection System for China**

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square" alt="MIT License" /></a>
  <a href="https://github.com/Icarus-2001/china-quake-traffic-monitor/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Icarus-2001/china-quake-traffic-monitor/ci.yml?style=flat-square&label=CI" alt="CI Tests" /></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab.svg?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Docker-Ready-2496ed.svg?style=flat-square" alt="Docker Ready" />
  <img src="https://img.shields.io/badge/API-Single%20Amap%20Key-10b981.svg?style=flat-square" alt="Single Amap Key" />
</p>

<p>
  <a href="README.md">简体中文</a> ·
  <b>English</b> ·
  <a href="https://icarus-2001.github.io/china-quake-traffic-monitor/">Project Showcase</a> ·
  <a href="docs/server-deploy.md">Linux Server Guide</a>
</p>

</div>

---

**China Quake Traffic Monitor** is an automated, Dockerized **24/7 post-earthquake road traffic & resilience data collection system** for mainland China.

With **only a single Amap (Gaode) Web Service API Key (`AMAP_KEY`)**, it continuously monitors the China Earthquake Networks Center (CEIC) real-time catalog. Whenever a mainland China earthquake meets your magnitude threshold (default `M >= 5.5`, hot-configurable via web UI), it automatically constructs an origin-destination (OD) network around the epicenter, renders interactive maps, and collects hourly driving times, congestion segments, route trajectories, synchronous hourly meteorology, and USGS ShakeMap intensity contours.

---

## Highlights

- **Single-Key Unattended Operation**: Only `AMAP_KEY` is required. Bundled with all 3,058 Chinese county centers (`data/counties.csv`), zero-key CEIC + Wolfx/USGS seismic feeds, zero-key Open-Meteo hourly weather, and zero-key USGS ShakeMap syncing.
- **Fast Automated Post-Event Response**: 60-second incremental polling (`If-Modified-Since`) triggers automatic OD network generation and an immediate Round-0 collection within **9–15 minutes** of earthquake origin time (median ~11 min across 2026 CEIC M≥5.5 events).
- **Dual Hot-Switchable OD Strategies**:
  - `legacy` — 3-layer hub-and-spoke county network (core mesh + nearest neighbors + hub radials).
  - `v2_hybrid` — Epicenter micro-scale township ring (`layer0`, 10 nearest townships) + 5-county core mesh (`layer1`) + strictly non-crossing **Gabriel planar honeycomb mesh** (`layer2`), maximizing independent physical road coverage and graph-theoretic fidelity.
- **34-Column Zero-Extra-Quota Amap v5 Metrics**: Enables `alternative_route=3` on every request to extract alternative route redundancy, detour time ratios, highway ratios, unknown-TMC ratios, road-sequence fingerprints, and cross-round **route switching detection (`route_switched`)**.
- **Built-In Real-Time Web Dashboard**: Zero-dependency dashboard featuring live health heartbeat, daily/monthly API quota guardrails, pure-SVG hourly trend charts, interactive **Real Road Network × USGS ShakeMap MMI Overlay**, one-click pause/resume/archive, hot parameter tuning without restarting Docker, and one-click ZIP downloads.
- **Production Safety Guardrails**: Anti-backfill startup guard (6h window), 100 km aftershock deduplication & automatic deadline extension, single-channel `0.4s` pacing (strictly under Amap's 3 QPS personal cap), automatic concurrency downscaling, weekly 1-call key health probe, and optional WeChat/Webhook alerts.

---

## Visual Showcase

### OD Strategy Comparison (`legacy` vs `v2_hybrid`, Huining M5.8)
<p align="center">
  <img src="docs/assets/huining_od_v1_vs_v2.png" alt="Huining M5.8 OD comparison" width="100%" />
</p>

### Real Road Network × USGS ShakeMap MMI Overlay (Baqing M7.0, 150 ODs)
<p align="center">
  <img src="docs/assets/baqing_road_intensity.png" alt="Baqing M7.0 Road Network and ShakeMap Overlay" width="100%" />
</p>

---

## Quick Start (Docker Compose)

```bash
git clone https://github.com/Icarus-2001/china-quake-traffic-monitor.git
cd china-quake-traffic-monitor
cp .env.example .env
# Edit .env and fill in AMAP_KEY=...
docker compose up -d
```

Open `http://<host-ip>:8787` (default port `8787`, configurable via `STATUS_HTTP_PORT` or `docker-compose.yml`) in your browser to monitor live status, preview interactive OD & road-intensity maps, and adjust runtime parameters on the fly.

### Local Verification & Unit Tests

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m app.main list-ceic --min-mag 5.5
python -m app.main simulate --quake-id CC.20261214052716.9 --strategy v2_hybrid --dry-run
```

---

## Citation & License

Released under the [MIT License](LICENSE).

```bibtex
@software{china_quake_traffic_monitor_2026,
  author  = {lizao},
  title   = {China Quake Traffic Monitor: Automated Post-Earthquake Road Travel-Time and Resilience Data Collection System},
  year    = {2026},
  url     = {https://github.com/Icarus-2001/china-quake-traffic-monitor},
  license = {MIT}
}
```
