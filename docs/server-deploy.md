# Linux / 轻量云服务器（阿里云、腾讯云、实验室服务器）部署指南

本指南适用于任何已安装 Docker 与 Docker Compose 的 Linux 服务器（最低 1 核 1 GB 内存、20–40 GB 磁盘即可 7×24 长期稳定运行）。

---

## 一、快速部署（3 步上线）

### 1. 克隆仓库
```bash
git clone https://github.com/Icarus-2001/china-quake-traffic-monitor.git
cd china-quake-traffic-monitor
```

### 2. 配置 `.env`（唯一必填：`AMAP_KEY`）
```bash
cp .env.example .env
nano .env
```
至少填入高德 Web 服务 Key，建议同时填写推送渠道与公网管理口令：
```ini
AMAP_KEY=你的高德Web服务Key

# 可选：课题组群机器人（企业微信 / 飞书 / 钉钉）或个人微信（PushPlus）
WEBHOOK_URL=
PUSHPLUS_TOKEN=
DAILY_REPORT_HOUR=8

# 公网开放 8787 看板时强烈建议设置管理口令（外人只能只读看图，无法暂停或改参数）
DASHBOARD_ADMIN_PIN=设置你的管理口令
```

### 3. 一键启动并验收
```bash
docker compose up -d
docker exec china-quake-traffic-monitor python -m app.main probe-key
docker exec china-quake-traffic-monitor python -m app.main test-notify
```
在云厂商控制台安全组 / 防火墙放行 TCP 端口 **`8787`**，浏览器访问 `http://你的服务器公网IP:8787` 即可查看实时监控看板。

---

## 二、标准镜像构建方式（可选）

仓库默认 `docker-compose.yml` 采用免 `build:` 挂载运行方式（兼顾绿联 NAS 图形化部署与国内快速启动）。如需在海外或标准服务器使用 `Dockerfile` 预先打包镜像：
```bash
docker build -t china-quake-traffic-monitor:latest .
docker run -d --name china-quake-traffic-monitor --restart unless-stopped \
  -p 8787:8787 \
  -v "$(pwd)/.env:/app/.env:ro" \
  -v "$(pwd)/events:/app/events" \
  -v "$(pwd)/state:/app/state" \
  china-quake-traffic-monitor:latest
```

---

## 三、日常更新与数据备份

- **无损更新代码**：
  ```bash
  git pull && docker compose restart
  ```
- **将已有独立采集目录导入托管**：
  将旧目录放入 `events/<目录名>/` 后执行：
  ```bash
  docker exec china-quake-traffic-monitor python -m app.main import-event <目录名> --days 30 --interval-hours 1
  ```
- **导出数据回本地分析**：
  直接通过 8787 看板点击 **「下载轻量包（CSV+气象+烈度）」**，或使用 `rsync` / `scp` 拉取 `./events/` 目录。
