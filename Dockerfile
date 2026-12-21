FROM ghcr.io/astral-sh/uv:0.14 AS uv
FROM docker.io/library/python:3.15-slim

RUN groupadd -r -g 10001 app && useradd -r -u 10001 -g app app && mkdir /data && chown app:app /data

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    DB_PATH=/data/telemetry.db CONFIG_PATH=/data/config.toml HOME=/tmp PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv sync --frozen --no-dev --no-install-project

COPY .streamlit ./.streamlit
COPY static ./static
COPY polestar ./polestar
COPY app.py ./

USER 10001:10001
EXPOSE 8501

# default: dashboard; the collector service overrides the command
CMD ["python", "-m", "polestar.serve", "--server.address=0.0.0.0", "--server.port=8501"]
