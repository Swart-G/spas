FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY vendor/spas/pyproject.toml vendor/spas/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY vendor/spas/llm ./llm
COPY vendor/spas/agents ./agents
COPY vendor/spas/core ./core
COPY vendor/spas/shared ./shared
COPY vendor/spas/executer ./executer
COPY vendor/spas/apps ./apps
RUN uv sync --locked --no-dev && useradd --uid 10001 --create-home spas
COPY stand ./stand
COPY config/expectations.json ./config/expectations.json
ARG STAND_SHA=unrecorded
LABEL spas.stand.sha256=$STAND_SHA
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 EXECUTOR_LOG_DIR=/tmp/executor-logs
USER 10001:10001
CMD ["uvicorn", "stand.service:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
