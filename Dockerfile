FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY requirements.node.txt ./
COPY start.sh ./

COPY visual_driver/ ./visual_driver/
COPY migrations/ ./migrations/
COPY alembic.ini ./
COPY docker-entrypoint.sh ./
RUN chmod +x /app/docker-entrypoint.sh

FROM base AS server
EXPOSE 8080
ENTRYPOINT ["/app/docker-entrypoint.sh"]

FROM base AS headless
RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb xclip xsel wmctrl xdotool python3-tk scrot firefox-esr \
    && rm -rf /var/lib/apt/lists/*
ENTRYPOINT ["xvfb-run", "-a", "-s", "-screen 0 1920x1080x24", "python", "-m", "visual_driver.agent_worker"]
