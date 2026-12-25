# 标准 Docker 镜像构建文件（供通用 Linux 云服务器或 Docker Desktop 使用）
# 如在国内环境构建时拉取超时，可把下面基础镜像改为：
# FROM docker.m.daocloud.io/library/python:3.11-slim
FROM python:3.11-slim

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

COPY app/ ./app/
COPY data/ ./data/

EXPOSE 8787

HEALTHCHECK --interval=2m --timeout=15s --start-period=1m --retries=3 \
    CMD python -m app.main healthcheck --max-age-seconds 600

CMD ["python", "-u", "-m", "app.main", "daemon"]
