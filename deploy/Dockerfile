# One image, five roles (compose picks the command): app, scheduler, llm-gateway, mcp-gateway, mcp-tools.
# Holds code and public config only: no .env, no data/ (personal receipts, prices), no runs/.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.5.21 /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app
# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY config ./config
COPY examples ./examples
COPY evals/datasets/real/canonical_items.yaml ./evals/datasets/real/canonical_items.yaml
RUN uv sync --locked --no-dev

RUN useradd --uid 10001 --create-home cartroute && mkdir -p /data && chown cartroute /data
USER cartroute
ENV PATH=/opt/venv/bin:$PATH \
    CARTROUTE_STATE_DIR=/data \
    HOME=/home/cartroute

EXPOSE 8501
CMD ["cartroute", "app", "--host", "0.0.0.0", "--port", "8501"]
