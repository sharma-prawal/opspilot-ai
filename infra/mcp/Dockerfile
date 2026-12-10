# MCP server image for MCP_ISOLATION=container (v0.22, D208-D212). Built locally by `make mcp-image`, which labels it
# with a digest of the sources; the API refuses an image built from other sources and never pulls one.
# The final image holds the installed packages only: no checkout, no .env, no datasets.
FROM ghcr.io/astral-sh/uv:0.11.8 AS uv

FROM python:3.13.18-slim-trixie AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY plugins/opspilot-elasticsearch plugins/opspilot-elasticsearch
COPY apps/api apps/api
COPY packages packages
COPY services/simulator services/simulator
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.13.18-slim-trixie
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin mcp
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPSPILOT_NO_DOTENV=1
WORKDIR /
USER 10001:10001
ENTRYPOINT ["opspilot-mcp"]
