# Feeder service — multi-stage slim image
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8787 \
    FEEDER_ROLE=api

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 10001 feeder

COPY pyproject.toml README.md ./
COPY app ./app
COPY scripts ./scripts
COPY migrations_0001_init.sql migrations_0002_jams.sql migrations_0003_jam_runtime.sql ./

RUN pip install --upgrade pip && pip install .

USER feeder
EXPOSE 8787

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -sf http://127.0.0.1:${PORT:-8787}/health || exit 1

CMD ["sh", "-c", "if [ \"$FEEDER_ROLE\" = \"worker\" ]; then python -m app.workers.runner; else uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8787}; fi"]
