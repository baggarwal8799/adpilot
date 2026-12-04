# AdPilot voice server for Cloud Run.
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY adpilot ./adpilot
COPY web ./web
# The catalog maps the scenario to real platform ids; it is produced by scripts/seed_platforms.py.
COPY var/catalog.json ./var/catalog.json
RUN useradd --uid 10001 --no-create-home app && mkdir -p /app/var && chown -R app /app/var
USER app
EXPOSE 8080
CMD ["sh", "-c", "exec /app/.venv/bin/uvicorn adpilot.server:app --host 0.0.0.0 --port ${PORT:-8080} --ws-ping-interval 20 --ws-ping-timeout 30"]
