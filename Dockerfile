FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY smoke_render.py .
RUN useradd -r -u 10001 -m render && mkdir -p /tmp/x1-render && chown render:render /tmp/x1-render
USER render
ENV PYTHONUNBUFFERED=1
# Staging-only, opt-in, fail-closed FFmpeg execution test. Never touches customer media.
CMD ["sh", "-c", "if [ \"${RUN_FFMPEG_SMOKE_TEST:-false}\" = \"true\" ]; then python smoke_render.py || exit 1; fi; exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1"]
