# closegate container images
#
# This Dockerfile produces four published images via multi-stage targets:
#
#   --target engine  → ghcr.io/esploro-group/closegate-engine  (MCP server)
#   --target agent   → ghcr.io/esploro-group/closegate-agent   (FastAPI + Claude Agent SDK)
#   --target web     → ghcr.io/esploro-group/closegate-web     (built Vue workspace)
#   --target demo    → ghcr.io/esploro-group/closegate-demo    (all three in one)
#
# Build a specific image locally:
#   docker build -t closegate-engine -f deploy/Dockerfile --target engine .
#   docker build -t closegate-demo   -f deploy/Dockerfile --target demo   .
#
# Run as MCP server (the headline use case from mcp/server.json):
#   docker run --rm -i \
#     -v $HOME/.closegate:/data \
#     -e CLOSEGATE_ACTOR_ID="human:you" \
#     -e CLOSEGATE_DB_PATH=/data/recon.db \
#     ghcr.io/esploro-group/closegate-engine:0.1.0 \
#     closegate-engine mcp serve --transport stdio
#
# Run as consolidated demo (fly.io / Render / Railway one-click):
#   docker run --rm -p 8000:8000 -p 8001:8001 -p 5173:5173 \
#     ghcr.io/esploro-group/closegate-demo:0.1.0
#
# Run via compose (three separate containers, recommended for self-hosting):
#   docker compose up
#
# CI publishing happens in .github/workflows/docker-publish.yml — multi-arch
# (linux/amd64 + linux/arm64) on `v*` tag push, pushed to both GHCR and
# Docker Hub. The same SERVICE env branch in entrypoint.sh is preserved
# (set per stage below) so existing compose workflows keep working.

# ---------------------------------------------------------------------------
# Stage: base — Python 3.12 + uv. Shared by every Python-running stage.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_LINK_MODE=copy

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        sqlite3 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && curl -LsSf https://astral.sh/uv/install.sh | sh \
    && mv /root/.local/bin/uv /usr/local/bin/uv

WORKDIR /app

# Copy lockfile + workspace pyprojects first for layer caching.
COPY pyproject.toml uv.lock README.md ./
COPY packages/closegate_policy/pyproject.toml packages/closegate_policy/README.md ./packages/closegate_policy/
COPY packages/closegate_engine/pyproject.toml packages/closegate_engine/README.md ./packages/closegate_engine/
COPY packages/closegate_agent/pyproject.toml packages/closegate_agent/README.md ./packages/closegate_agent/

# Install workspace dependencies (no source yet — fast rebuild on code changes).
RUN uv sync --frozen --no-install-workspace

# Copy the rest of the Python source.
COPY packages/ ./packages/
COPY Makefile ./Makefile

# Install the workspace itself now that source is present.
RUN uv sync --frozen

# Entrypoint shared by every stage; per-stage `ENV SERVICE=...` selects which
# branch fires by default. `docker run -e SERVICE=...` still overrides.
COPY deploy/entrypoint.sh /usr/local/bin/closegate-entrypoint
RUN chmod +x /usr/local/bin/closegate-entrypoint

# ---------------------------------------------------------------------------
# Stage: web-build — Node 20 + the built Vue workspace under /web-dist.
# Kept separate so the `web` and `demo` stages can copy the built assets
# without dragging Python/uv into a Node-only build layer.
# ---------------------------------------------------------------------------
FROM node:20-slim AS web-build

WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci

COPY web/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# Stage: engine — MCP server + policy gate. No Node, no Vue.
# This is the canonical artifact referenced in mcp/server.json.
# ---------------------------------------------------------------------------
FROM base AS engine

# Lets the official MCP registry verify that this image belongs to the
# server entry in mcp/server.json.
LABEL io.modelcontextprotocol.server.name="io.github.esploro-group/closegate-engine"

ENV SERVICE=engine \
    CLOSEGATE_DB_PATH=/data/recon.db \
    CLOSEGATE_SEED_DIR=/app/seed \
    CLOSEGATE_SEED_PACK=saas \
    CLOSEGATE_ENV=dev \
    CLOSEGATE_ENGINE_PORT=8001 \
    CLOSEGATE_MCP_TRANSPORT=http

COPY seed/ /app/seed/
# Auto-seed by pack (CLOSEGATE_SEED_PACK) resolves `seeds/<pack>` relative to
# /app, so the pack tree must be present in the image — not just the default
# ./seed/ data. Without this, `closegate-engine seed --pack saas` crash-loops.
COPY seeds/ /app/seeds/

VOLUME ["/data"]
EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl --fail "http://127.0.0.1:${CLOSEGATE_ENGINE_PORT}/healthz" || exit 1

ENTRYPOINT ["closegate-entrypoint"]

# ---------------------------------------------------------------------------
# Stage: agent — FastAPI agent loop + HITL API + OIDC SSO. No Node, no Vue.
# ---------------------------------------------------------------------------
FROM base AS agent

ENV SERVICE=agent \
    CLOSEGATE_AGENT_DB_PATH=/data/agent.db \
    CLOSEGATE_ENV=dev \
    CLOSEGATE_AGENT_PORT=8000 \
    CLOSEGATE_LIVE_LLM=0 \
    CLOSEGATE_AUTH_BACKEND=header-trust

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl --fail "http://127.0.0.1:${CLOSEGATE_AGENT_PORT}/healthz" || exit 1

ENTRYPOINT ["closegate-entrypoint"]

# ---------------------------------------------------------------------------
# Stage: web — built Vue workspace served via `vite preview`. No Python.
# /api/* is proxied to the agent container (compose wires this via
# VITE_AGENT_HOST + VITE_AGENT_PORT env vars; see web/vite.config.ts).
# ---------------------------------------------------------------------------
FROM node:20-slim AS web

ENV SERVICE=web \
    CLOSEGATE_ENV=dev \
    CLOSEGATE_WEB_PORT=5173 \
    VITE_AGENT_HOST=agent \
    VITE_AGENT_PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/web

# Copy only what `vite preview` needs at runtime: the build output, the
# config (for the /api proxy), package.json, and the vite preview package.
COPY --from=web-build /web/dist ./dist
COPY --from=web-build /web/node_modules ./node_modules
COPY --from=web-build /web/package.json ./package.json
COPY --from=web-build /web/vite.config.ts ./vite.config.ts
COPY --from=web-build /web/tsconfig.json ./tsconfig.json

EXPOSE 5173

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl --fail "http://127.0.0.1:${CLOSEGATE_WEB_PORT}/" || exit 1

CMD ["sh", "-c", "npx vite preview --host 0.0.0.0 --port ${CLOSEGATE_WEB_PORT}"]

# ---------------------------------------------------------------------------
# Stage: demo — engine + agent + web in one container. The fly.io / Render /
# Railway one-click path. Bigger image; preserves the SERVICE=demo branch in
# entrypoint.sh that delegates to `make demo`.
# ---------------------------------------------------------------------------
FROM base AS demo

# Need Node for the bundled web/ runtime.
RUN apt-get update && apt-get install -y --no-install-recommends \
        nodejs npm \
    && rm -rf /var/lib/apt/lists/*

# Pull in the built web assets + the rest of the repo demo needs (seed,
# eval data for `make demo`). data/ is created at runtime by entrypoint.sh
# (mkdir -p) — never bake user data into the image.
COPY --from=web-build /web /app/web
COPY seed/ /app/seed/
COPY seeds/ /app/seeds/
COPY eval/ /app/eval/

ENV SERVICE=demo \
    CLOSEGATE_DB_PATH=/app/data/recon.db \
    CLOSEGATE_SEED_DIR=/app/seed \
    CLOSEGATE_SEED_PACK=saas \
    CLOSEGATE_LIVE_LLM=0 \
    CLOSEGATE_ENV=dev \
    CLOSEGATE_AGENT_PORT=8000 \
    CLOSEGATE_ENGINE_PORT=8001 \
    CLOSEGATE_WEB_PORT=5173

EXPOSE 8000 8001 5173

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl --fail "http://127.0.0.1:${CLOSEGATE_AGENT_PORT}/healthz" || exit 1

ENTRYPOINT ["closegate-entrypoint"]
