# AI Workstation API host + web console.  docker compose up -d --build
FROM python:3.11-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 TZ=Asia/Shanghai
COPY requirements.txt .
# v4.0.24 ffmpeg: 通话录音转文字 cuts long recordings into ASR segments (callrec.py); v4.0.79 tzdata; v4.0.82 fonts-wqy-zenhei for CJK annotation rendering
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata fonts-wqy-zenhei fonts-noto-cjk && rm -rf /var/lib/apt/lists/*
RUN pip install -r requirements.txt
COPY . .
ARG AIW_VERSION=dev
ENV AIW_VERSION=$AIW_VERSION
RUN chmod +x run-api.sh && mkdir -p workspace/artifacts
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=3)" || exit 1
CMD ["./run-api.sh"]
