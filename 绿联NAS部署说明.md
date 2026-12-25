# 中国地震道路通行自动追踪系统 — 绿联 NAS（UGOS Pro）部署说明

本部署方案与您已验证的会宁 NAS 容器完全同源，**只需填写 1 个高德 `AMAP_KEY`**，部署后 7×24 全天候监听中国地震台网官方目录（`https://www.ceic.ac.cn/data/data.json`，每 60 秒增量轮询）。中国大陆陆地发生 **M >= 5.5** 新地震后，自动选最近 30 县构建三层 OD（<=150 对）、生成 `od_map.html` 并立即启动整点采集。

---

## 一、明确需要上传到 NAS 的文件清单

在绿联云「文件管理」的 `docker` 共享文件夹下新建目录：
```text
docker/china-quake-monitor
```

从本地项目目录 `<项目根目录>/` 中，**只上传以下 6 项**到 `docker/china-quake-monitor`：

| 序号 | 文件 / 文件夹 | 说明 | 是否必传 |
| :---: | :--- | :--- | :---: |
| 1 | `app/`（整个文件夹） | 核心监控、建网、采集、状态页代码（不含 `__pycache__` 也可） | **必传** |
| 2 | `data/`（内含 `counties.csv`） | 内置全国 3,058 个县级行政区坐标底表 | **必传** |
| 3 | `docker-compose.yml` | 绿联 NAS 专用免 `build:` 编排配置（含健康检查与 8787 端口） | **必传** |
| 4 | `requirements.txt` | Python 依赖列表（`pandas`、`requests`、`tzdata`） | **必传** |
| 5 | `.env.example` | 参数模板（上传后复制改名为 `.env` 并填入高德 Key） | **必传** |
| 6 | `Dockerfile` | 留作后续若迁移到云服务器时用 | 可选 |

**以下本机测试产物不要上传**：
- ❌ `drill_test_beijing_m7/`（北京模拟演练目录）
- ❌ `tests/`（本机单元测试目录）
- ❌ `state/`、`events/`（本机测试残留；容器首次启动会自动在 NAS 生成全新的空目录与数据库）
- ❌ `run_local_monitor.bat`（仅 Windows 本机使用）

上传完成后，NAS 上的 `docker/china-quake-monitor` 应如下：
```text
docker/china-quake-monitor/
├── .env                  <-- 下一步手动创建并填入 AMAP_KEY
├── .env.example
├── docker-compose.yml
├── requirements.txt
├── app/
│   ├── __init__.py
│   ├── amap_collector.py
│   ├── config.py
│   ├── main.py
│   ├── map_renderer.py
│   ├── notifier.py
│   ├── od_builder.py
│   ├── quake_sources.py
│   ├── scheduler.py
│   ├── state_store.py
│   ├── status_server.py
│   └── timeutil.py
└── data/
    └── counties.csv
```

---

## 二、配置 `.env`（唯一必填项：`AMAP_KEY`）

1. 在绿联「文件管理」中，把 `.env.example` 复制一份并重命名为 `.env`（若看不到点开头文件，在右上角开启“显示隐藏文件”）。
2. 编辑 `.env`，至少填写第 1 项，强烈建议顺便填微信推送与每日报平安（用于长期防假死）：
   ```ini
   # [必填] 高德 Web 服务 Key
   AMAP_KEY=填入你的高德Key

   # [可选，强烈推荐] PushPlus 微信推送（免费 200 条/天，新地震/异常/日报直达微信）
   PUSHPLUS_TOKEN=填入你的PushPlusToken
   DAILY_REPORT_HOUR=8
   ```
   *(其余参数默认已配好：`MIN_MAGNITUDE=5.5`、`POLL_INTERVAL_SECONDS=60`、`TRACK_DAYS=14`、前 7 天 1h / 后 7 天 2h、`GEOJSON_MODE=gzip`、`AMAP_PROBE_WEEKLY=true`、`STATUS_HTTP_PORT=8787`。)*

---

## 三、在绿联云 Docker 中一键部署（UGOS Pro）

1. 打开绿联云「应用中心」→ **Docker** → 左侧 **「项目」** → 点击 **「创建」**：
   - **项目名称**：`china-quake-monitor`
   - **存放路径**：选择 `docker/china-quake-monitor`
   - **Compose 配置**：自动读取目录内的 `docker-compose.yml`（若未自动载入，复制 `docker-compose.yml` 全文粘贴进去）
2. 点击 **「立即部署」**。首次启动会自动拉取镜像并通过清华源安装依赖（约 30–60 秒），之后重启秒启。

---

## 四、部署后 3 分钟验收（确认真正发震时一定能采到）

1. **看容器状态与日志**：
   - 绿联 Docker → **「容器」** 找到 `china-quake-traffic-monitor`，确认状态为 **运行中（健康 / healthy）**。
   - 点开 **「日志」**，看到类似输出即说明启动成功且防历史回溯生效：
     ```text
     本地状态页已启动：http://127.0.0.1:8787
     中国地震道路通行自动追踪系统已启动（北京时间）| 触发阈值 M>=5.5 | 轮询间隔 60s | 高德 Key 已加载...
     地震轮询完成（源=ceic，总计 1206 条，新处理 1206 条，触发 0，余震归并 0）
     ```
2. **打开浏览器状态面板**：
   - 电脑或手机（同一局域网）访问：`http://你的NAS局域网IP:8787`
   - 确认顶部显示 **`源：ceic`**、**`台网最新`** 显示最近一条台网真实地震、**`Key 已加载`**。
3. **（推荐）容器中执行 3 条验收命令**（绿联 Docker → 该容器 → **「终端」** → 连接 `/bin/sh`）：
   - 验通高德 Key（仅消耗 1 次额度）：
     ```sh
     python -m app.main probe-key
     ```
   - 验通微信推送（若已配置 `PUSHPLUS_TOKEN`）：
     ```sh
     python -m app.main test-notify
     ```
   - 验通全流程（用会宁 M5.8 做 3 条 OD 演练，检查 `events/` 下生成了 CSV、`geojson.gz` 与 `od_map.html`，看完后用 `archive` 归档即可）：
     ```sh
     python -m app.main simulate --quake-id CC.20261214052716.9 --collect-limit 3
     python -m app.main status
     python -m app.main archive 20261214_会宁_M5.8_527169
     ```

---

## 五、后续修改频率、OD 对与日常维护

| 操作场景 | 最简做法 | 是否需重启容器 |
| :--- | :--- | :---: |
| **改全局规则**（如阈值 `5.5 -> 6.0`、追踪 `14 -> 30` 天、全局频率） | 在 NAS 文件管理里改 `.env` → Docker 点「重启」 | 需要（3 秒） |
| **改正在采的某次地震的 OD 对**（增删路线、补关键通道） | 直接编辑/替换 `events/<该地震目录>/od/od.csv` | **不需要**（下个整点热生效） |
| **改完 `od.csv` 后重绘 `od_map.html`** | 容器终端运行：`python -m app.main rebuild-map <event_key>` | **不需要** |
| **单独改某次地震的采集频率**（如前 2 天加密到 0.5h） | 容器终端：`python -m app.main set-interval <event_key> 0.5`（填 `auto` 恢复默认）；或在 `event.json` 加 `"interval_hours": 0.5` | **不需要** |
| **延长某次地震的追踪天数 / 提前结束** | `python -m app.main extend <event_key> 14` / `pause` / `resume` / `archive` | **不需要** |
| **拉取采到的数据回电脑分析** | 直接复制或用绿联客户端单向同步 `docker/china-quake-monitor/events/` 到本地 | — |

> [!WARNING]
> **与现有会宁容器共用高德 Key 提醒**：平时未发新震时，本容器只做台网轮询（零高德消耗）和每周 1 次 1 条探活（4 次/月），可与您现有的 `huining-traffic-collect` 安心共存。若未来触发新地震，请留意两套容器合计不要超过个人高德 Key 的 3 QPS / 15 万月额度（发震后微信会第一时间推送通知，届时可按需暂停旧的会宁容器或为本容器单独配一把高德 Key）。

---

## 六、如何无损更新 NAS 上的 Docker 代码（不丢任何数据与配置）

因为绿联 NAS 上的 `docker-compose.yml` 是直接把 NAS 目录挂载为容器的 `/app`（`./:/app`），**更新代码完全不需要删容器、不需要重新拉镜像、不会丢失 `state/`、`events/` 和 `.env`！**

### 标准 3 步无损更新流程（全程不到 1 分钟）
1. **上传覆盖新版代码文件**：
   - 打开绿联「文件管理」→ 进入 `docker/china-quake-monitor/app/`；
   - 把电脑上最新的 `中国地震交通自动追踪\app\` 里的 `.py` 文件全部上传到 NAS 的 `docker/china-quake-monitor/app/`，弹窗提示重名时选择 **「覆盖 / 替换」**；
   - *(切勿覆盖 `.env`、`state/`、`events/`！如果新版新增了 `.env` 可选参数，程序都自带默认值，不改 `.env` 也能直接生效；想自定义时手动把新配置行粘贴进 NAS 现有的 `.env` 末尾即可。)*
2. **重启容器加载新代码**（建议避开整点前 2 分钟，比如 `XX:10 ~ XX:55` 操作）：
   - 打开绿联 **Docker → 容器** → 找到 `china-quake-traffic-monitor` → 点击 **「重启」**（约 3 秒秒启，因为依赖未变化会跳过 `pip install`）。
3. **验证新版本生效**：
   - 查看容器日志确认无报错并恢复 `60s` 轮询；
   - 如需立即验收新功能，在容器终端执行：
     ```sh
     python -m app.main status
     python -m app.main --help
     ```
     确认出现新增命令 `fetch-weather`、`fetch-shakemap`，下一轮采集的 CSV 将自动升级为 34 列并在事件目录下同步生成 `data/weather.csv` 与 `data/shakemap/`。

