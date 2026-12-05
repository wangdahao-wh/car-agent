# ============================================================
# car-agent 车主助手 —— Dockerfile（单 worker；runs/任务状态在进程内）
# ============================================================
FROM python:3.11-slim

WORKDIR /app

RUN sed -i 's|deb.debian.org|mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list.d/debian.sources 2>/dev/null; \
    apt-get update && apt-get install -y --no-install-recommends \
        build-essential curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

# 复制应用代码（.dockerignore 排除 .env / .venv / data 等）
COPY . .

RUN mkdir -p /app/data

ENV PYTHONUNBUFFERED=1

EXPOSE 8081

# 单 worker：RunManager 的注册表/任务在进程内，禁止多 worker
CMD ["python", "-m", "uvicorn", "src.api.main:app", "--host", "0.0.0.0", "--port", "8081", "--workers", "1"]
