<div align="center">

# China Quake Traffic Monitor

**中国地震道路通行全天候自动追踪系统**

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square" alt="MIT License" /></a>
  <a href="https://github.com/Icarus-2001/china-quake-traffic-monitor/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Icarus-2001/china-quake-traffic-monitor/ci.yml?style=flat-square&label=CI" alt="CI Tests" /></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab.svg?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Docker-Ready-2496ed.svg?style=flat-square" alt="Docker Ready" />
  <img src="https://img.shields.io/badge/API-Single%20Amap%20Key-10b981.svg?style=flat-square" alt="Single Amap Key" />
</p>

<p>
  <b>简体中文</b> ·
  <a href="README_EN.md">English</a> ·
  <a href="https://icarus-2001.github.io/china-quake-traffic-monitor/">项目展示页</a> ·
  <a href="绿联NAS部署说明.md">绿联 NAS 部署</a> ·
  <a href="docs/server-deploy.md">云服务器部署</a>
</p>

</div>

---

**China Quake Traffic Monitor（中国地震道路通行全天候自动追踪系统）** 是一套面向**灾害交通韧性评估、灾后路网性能监测与应急响应研究**的开源自动化采集平台。

**只需提供 1 个高德 Web 服务 `AMAP_KEY`**，即可通过 Docker 在云服务器或 NAS 上 7×24 全天候无人值守运行：当中国大陆发生达到阈值（默认 `M >= 5.5`，支持网页热调）的新地震后，系统自动以震中周边构建县域/乡镇 OD 网络、生成交互式地图，并持续采集高德驾车 v5 通行时间、分段路况、路径几何轨迹、小时级气象与 USGS ShakeMap 烈度场。

---

## 核心特性

| 维度 | 能力说明 |
| :--- | :--- |
| **极简零门槛部署** | 仅需 **1 个高德 `AMAP_KEY`**；内置全国 3,058 县坐标底表（GCJ-02），地震源、气象源、烈度场与底图全部免费免 Key；支持标准 Docker、阿里云轻量云与绿联 NAS（UGOS Pro 免 `build:`）一键运行 |
| **全天候自动响应** | 每 60 秒增量轮询中国地震台网中心官方目录（`If-Modified-Since`），支持 Wolfx / USGS 自动降级；震后 **9~15 分钟**自动触发建网并抢采第 0 轮，随后按北京时间整点持续追踪 |
| **双 OD 建网方案热切换** | 同时支持 **`legacy`（星形三层）** 与 **`v2_hybrid`（震中 10 乡镇急救圈 + 核心 5 县 + Gabriel 平面无交叉蜂窝网）**，在 8787 看板顶部一键热切换，免重启容器 |
| **零额外配额高精度指标** | 单次高德 v5 请求开启 `alternative_route=3`，兼容原 21 列并扩展至 **34 列 CSV**：涵盖备选路线冗余度、绕行时间比、高速里程占比、未知路况占比、主干道序列指纹与**跨轮自动改道识别（`route_switched`）** |
| **多源科研协变量同步** | 整点自动同步 **Open-Meteo 16 列小时气象**（`weather.csv`，用于剥离降雪/降雨/大雾干扰）与 **USGS ShakeMap 烈度场**（`cont_mmi.json`、`cont_pga.json`、`intensity.jpg`、`grid.xml`） |
| **8787 实时可视化看板** | 内置零依赖 Web 控制台：展示系统心跳、高德月/日配额、每事件路况/气象/烈度态势、**纯 SVG 实时趋势折线图**、**真实路网 × 地震烈度叠加地图**、**网页一键暂停/继续/归档/热调全部参数**与数据包 ZIP 下载 |
| **长期无人值守护栏** | 启动防历史旧震回溯、100 km 内强余震自动归并顺延、单通道 `0.4s` 防 3 QPS 限流、多事件并发自动降频、日/月免费额度护栏、每周 1 次高德 Key 探活 + 微信/企业微信/飞书/钉钉推送 |

---

## 系统架构

```mermaid
flowchart LR
    subgraph Feed["实时地震源（60s 增量，零 Key）"]
        CEIC["CEIC 官方 data.json"]
        BK["备源: Wolfx / USGS"]
    end

    subgraph Core["Docker 守护进程 (SQLite WAL + 单通道调度)"]
        EVAL["震级 / 大陆陆地 / 6h防回溯<br/>100km 余震归并顺延"]
        OD["双方案自动建网<br/>legacy 星形 / v2 蜂窝+乡镇"]
        AMAP["高德驾车 v5 采集器<br/>34列 CSV + GeoJSON.gz"]
        AUX["零配额辅助采集<br/>Open-Meteo 气象 + USGS ShakeMap"]
        UI["8787 实时看板<br/>SVG趋势 / 路网烈度图 / 热调参"]
        PUSH["微信 / 群机器人推送"]
    end

    CEIC --> EVAL
    BK -.-> EVAL
    EVAL -->|新主震触发| OD
    OD --> AMAP
    AMAP --> AUX
    AMAP --> UI
    AUX --> UI
    EVAL --> PUSH
    AMAP --> PUSH
```

---

## 视觉效果与双 OD 算法对比

### 1. 双建网方案对比（以 2026-12-14 甘肃会宁 M5.8 为例，同为 ≤150 对）
- **`legacy`（星形三层）**：`layer1` 核心县全连通 + `layer2` 最近邻 + `layer3` 其余县进出枢纽，直观反映全区进出震中耗时；
- **`v2_hybrid`（蜂窝 + 震中乡镇）**：`layer0` 自动下钻震中 20 km 内 10 个真实乡镇（填补震中空心区）+ `layer1` 核心 5 县全连通 + `layer2` 严格无交叉 Gabriel 平面蜂窝网（消除主干道重叠，天然适配 Dijkstra 全矩阵推演、图论效率与一阶/二阶莫兰 I 分析）。

<p align="center">
  <img src="docs/assets/huining_od_v1_vs_v2.png" alt="Huining M5.8 legacy vs v2_hybrid OD comparison" width="100%" />
</p>

### 2. 真实采集路网 × USGS ShakeMap 烈度场自动叠加（西藏巴青 M7.0 实测）
系统内置纯 Python `WGS-84 → GCJ-02` 坐标对齐算法，自动将 USGS ShakeMap 烈度等值线（`cont_mmi.json`）精准叠加到高德真实采集路径与异常拥堵路段上，在 8787 看板一键交互预览：

<p align="center">
  <img src="docs/assets/baqing_road_intensity.png" alt="Baqing M7.0 Real Road Network and USGS ShakeMap MMI Overlay" width="100%" />
</p>

---

## 3 步快速启动

### 方式 A：Docker Compose 一键部署（推荐：Linux 服务器 / 阿里云 / 绿联 NAS）

```bash
# 1. 克隆仓库
git clone https://github.com/Icarus-2001/china-quake-traffic-monitor.git
cd china-quake-traffic-monitor

# 2. 复制配置并填写高德 AMAP_KEY（其余均有生产级默认值）
cp .env.example .env
# 编辑 .env，填入 AMAP_KEY=你的高德Web服务Key

# 3. 一键启动（内置国内加速镜像与清华 PyPI 源）
docker compose up -d
```

启动后浏览器访问 **`http://<你的IP>:8787`** 即可打开实时监控看板，可直接在页面右上角 **「⚙ 调整参数」** 中热修改震级阈值、建网方案、追踪周期与配额护栏。

> 详细平台文档：[绿联 NAS（UGOS Pro）部署指南](绿联NAS部署说明.md) · [Linux / 阿里云服务器部署指南](docs/server-deploy.md)

### 方式 B：本机 Python 直接运行与演练

要求 Python `3.11+`：
```bash
pip install -r requirements.txt
cp .env.example .env   # 填入 AMAP_KEY

# 查看中国地震台网当前满足阈值的目标地震（零高德消耗）
python -m app.main list-ceic --min-mag 5.5

# 使用真实历史震例演练自动建网与地图生成（--collect-limit 3 仅消耗 3 次高德配额）
python -m app.main simulate --quake-id CC.20261214052716.9 --strategy v2_hybrid --collect-limit 3

# 启动持续监控 + 8787 看板
python -u -m app.main daemon
```

---

## 产出文件结构与数据字典

每场触发的地震在 `events/` 下独立建目录，互不覆盖，且向后兼容单事件分析脚本：

```text
events/
└── 会宁交通采集20261214_M5.8_527169/
    ├── event.json                       # 震中、震级、枢纽、建网方案元数据
    ├── aftershocks.json                 # 100km 内自动归并的强余震记录
    ├── od/
    │   ├── nodes.csv                    # 选中的县级与震中乡镇节点表（GCJ-02）
    │   └── od.csv                       # 分层有向 OD 表（<=150 对）
    └── data/
        ├── od_map.html                  # 交互式 OD 拓扑地图（Leaflet）
        ├── weather.csv                  # 整点同期 16 列小时气象（Open-Meteo）
        ├── shakemap/                    # USGS ShakeMap 烈度场（cont_mmi/pga, info, intensity.jpg, grid.xml）
        ├── amap/
        │   └── 1-1{时间}-{地名}.csv     # 每轮 34 列高德驾车 v5 通行与路况快照
        └── amap_geojson/
            ├── 1-1{时间}-{地名}-polyline.geojson.gz  # 完整路径几何 LineString（GCJ-02）
            └── 1-1{时间}-{地名}-tmcs.geojson.gz      # 分段实时路况 LineString（GCJ-02）
```

<details>
<summary><b>展开查看 34 列高德 CSV 与 16 列气象 CSV 完整字段字典</b></summary>

#### 高德驾车 v5 快照（`data/amap/*.csv`，34 列）
- **基础通行（1–10 列）**：`start_region`, `end_region`, `get_dis`（米）, `get_tm`（秒）, `speed_kmh`（时速）, `status`, `source`, `query_time`, `od_id`, `layer`
- **费用与路况汇总（11–21 列）**：`tolls`（元）, `toll_distance`（米）, `traffic_lights`, `tmc_smooth_m`, `tmc_slow_m`, `tmc_jam_m`, `tmc_severe_jam_m`, `tmc_unknown_m`, `tmc_segment_count`, `tmc_congestion_ratio`, `polyline_points`
- **零额外配额高精度扩展（22–34 列）**：
  - `restriction`（限行/管制标记）、`paths_count`（返回备选路径数 1–3）
  - `alt1_dis`, `alt1_tm`, `alt2_dis`, `alt2_tm`（备选路径 2/3 距离与耗时）
  - `detour_time_ratio`（`alt1_tm / get_tm`，备选绕行时间冗余比）
  - `highway_distance_m`, `highway_ratio`（高速里程与占比）
  - `tmc_unknown_ratio`（无路况覆盖/空路代理占比）
  - `major_roads`（经过的高速与国省道序列）、`route_hash`（12 位路径指纹）、`route_switched`（相对上一轮是否改道：`0`/`1`）

#### 同期小时气象（`data/weather.csv`，16 列）
`query_time`, `meteo_time`, `lat`, `lon`, `temperature_2m`, `relative_humidity_2m`, `precipitation_mm`, `rain_mm`, `snowfall_cm`, `weather_code`, `weather_desc`, `cloud_cover_pct`, `wind_speed_10m_kmh`, `wind_gusts_10m_kmh`, `visibility_m`, `source`

</details>

---

## 常用运维命令

| 命令 | 说明 |
| :--- | :--- |
| `python -m app.main status` | 查看监控心跳、阈值、高德日/月额度与事件列表 |
| `python -m app.main probe-key` | 发 1 次轻量请求验证高德 `AMAP_KEY` 连通性 |
| `python -m app.main test-notify` | 立即测试 PushPlus / Server酱 / 群机器人推送 |
| `python -m app.main collect-now <event_key>` | 立即对指定事件执行完整一轮全量采集 |
| `python -m app.main import-event <目录名>` | 无损导入既有历史采集目录纳入统一托管 |
| `python -m app.main set-interval <event_key> 0.5` | 单独修改某事件频率（填 `auto` 恢复默认） |
| `python -m app.main rebuild-map <event_key>` | 手动修改 `od/od.csv` 后重绘 `od_map.html` |
| `python -m app.main refresh-gazetteer` | 复用 `AMAP_KEY` 刷新内置全国县级底表 |

---

## 单元测试

```bash
python -m unittest discover -s tests -v
```

---

## 学术引用与开源协议

如果本项目对您的科研或教学工作有所帮助，欢迎点亮 Star 或按以下格式引用：

```bibtex
@software{china_quake_traffic_monitor_2026,
  author  = {lizao},
  title   = {China Quake Traffic Monitor: Automated Post-Earthquake Road Travel-Time and Resilience Data Collection System},
  year    = {2026},
  url     = {https://github.com/Icarus-2001/china-quake-traffic-monitor},
  license = {MIT}
}
```

- **开源协议**：本项目基于 [MIT License](LICENSE) 开源。
- **使用说明**：请合理遵守高德开放平台、中国地震台网中心（CEIC）、Open-Meteo 与 USGS 的服务条款与频率限制；高德坐标为 **GCJ-02**，地震台网与 USGS 为 **WGS-84**，做精细空间叠加分析时请注意坐标系对齐（本系统内置转换工具）。
