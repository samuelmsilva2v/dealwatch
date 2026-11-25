FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first so code changes don't invalidate this layer
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY fixtures ./fixtures
RUN uv sync --frozen --no-dev

ENV PATH=/app/.venv/bin:$PATH \
    TG_SESSION_PATH=/data/dealwatch \
    DB_PATH=/data/dealwatch.db \
    CONFIG_PATH=/config/config.yaml \
    TZ=America/Sao_Paulo

VOLUME ["/data"]
ENTRYPOINT ["dealwatch"]
CMD ["run"]
