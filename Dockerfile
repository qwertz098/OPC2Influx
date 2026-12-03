# --- Build stage: collect every requirement as a wheel. The compiler is only
# used if some package has no binary wheel for the target platform, and it
# never reaches the final image.
FROM python:3.12-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libssl-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

# --- Runtime stage ---
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
# Bind-mount the wheels instead of copying them, so they add no image layer
RUN --mount=type=bind,from=builder,source=/wheels,target=/wheels \
    pip install --no-cache-dir --no-index --find-links /wheels -r requirements.txt \
    && pip uninstall -y pip

COPY app/ ./app/
COPY templates/ ./templates/
COPY static/ ./static/
COPY scripts/ ./scripts/
COPY README.md .

# Download vendored JS libraries (HTMX, ECharts) for offline operation
RUN python scripts/download_vendor.py

# Config and data directories are Docker volume mount points.
# The app runs as the unprivileged user "app" (see CMD).
RUN useradd --system --uid 10001 --no-create-home app     && mkdir -p /config /data     && chown app:app /config /data

EXPOSE 8000
# Modbus TCP server of the app (Outputs page), off by default
EXPOSE 5020

# MALLOC_ARENA_MAX: glibc otherwise keeps a malloc arena per thread, which costs
# RAM on small devices for no gain here
ENV APP_CONFIG_DIR=/config \
    APP_DATA_DIR=/data \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000 \
    PYTHONPATH=/app \
    MALLOC_ARENA_MAX=2

VOLUME ["/config", "/data"]

# Release shown on the settings page; the release workflow passes the tag
ARG APP_RELEASE=dev
ENV APP_RELEASE=${APP_RELEASE}

# The container starts as root only to hand /config and /data to the user "app"
# (volumes written by an earlier image belong to root), then drops to that user.
# It stays root if that is not possible, or if APP_RUN_AS_ROOT=1 is set (e.g. to
# let the Modbus server listen on a port below 1024 on an old Docker).
# exec: uvicorn replaces the shell and receives the stop signal itself
CMD ["sh", "-c", "if [ \"$(id -u)\" = 0 ] && [ \"${APP_RUN_AS_ROOT:-0}\" != 1 ] && command -v setpriv >/dev/null 2>&1 && chown -R app:app \"$APP_CONFIG_DIR\" \"$APP_DATA_DIR\" 2>/dev/null; then exec setpriv --reuid=app --regid=app --init-groups uvicorn app.main:app --host ${APP_HOST} --port ${APP_PORT}; else exec uvicorn app.main:app --host ${APP_HOST} --port ${APP_PORT}; fi"]
