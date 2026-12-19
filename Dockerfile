FROM docker.io/library/python:3.15-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

RUN groupadd -r -g 10001 app && useradd -r -u 10001 -g app app && mkdir /data && chown app:app /data

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH" \
    DB_PATH=/data/telemetry.db CONFIG_PATH=/data/config.toml HOME=/tmp PYTHONUNBUFFERED=1

ARG TARGETARCH
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv,id=uv-${TARGETARCH},sharing=locked \
    uv sync --frozen --no-dev --no-install-project

COPY .streamlit ./.streamlit
COPY static ./static
COPY polestar ./polestar
COPY app.py ./

USER app
VOLUME /data
EXPOSE 8501

# default: dashboard; the collector service overrides the command
CMD ["streamlit", "run", "app.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", "--browser.gatherUsageStats=false", "--secrets.files=/data/secrets.toml", "--secrets.files=/app/.streamlit/secrets.toml"]
