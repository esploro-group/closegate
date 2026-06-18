#!/usr/bin/env bash
# closegate container entrypoint.
#
# Branches on $SERVICE to start the right process inside a shared image:
#   engine  → auto-seed (if empty) + start MCP server on :8001
#   agent   → start FastAPI agent loop on :8000
#   web     → serve the built Vue UI on :5173
#   demo    → legacy `make demo` flow (all three in one container) — default
#             when running the consolidated single-image deploy.
#
# Auto-seed (engine + demo modes):
#   CLOSEGATE_SEED_PACK=saas|acme|holdco|fintech|none   (default: saas)
#     Loads the named synthetic pack on first start when the DB is empty.
#     'none' opts out — controllers managing their own bootstrap should set
#     this in production.
#
# Idempotent across restarts. Re-running on an already-seeded DB is a no-op.
#
# All paths and ports are env-driven; see .env.example.

set -euo pipefail

CLOSEGATE_SERVICE="${SERVICE:-demo}"
CLOSEGATE_DB_PATH="${CLOSEGATE_DB_PATH:-/app/data/recon.db}"
CLOSEGATE_SEED_PACK="${CLOSEGATE_SEED_PACK:-saas}"
CLOSEGATE_ENV="${CLOSEGATE_ENV:-dev}"
CLOSEGATE_ENGINE_PORT="${CLOSEGATE_ENGINE_PORT:-8001}"
CLOSEGATE_AGENT_PORT="${CLOSEGATE_AGENT_PORT:-8000}"
CLOSEGATE_WEB_PORT="${CLOSEGATE_WEB_PORT:-5173}"

mkdir -p "$(dirname "$CLOSEGATE_DB_PATH")"

maybe_seed() {
    if [[ "$CLOSEGATE_SEED_PACK" == "none" ]]; then
        echo "[entrypoint] CLOSEGATE_SEED_PACK=none → skipping auto-seed."
        return 0
    fi

    local count=0
    if [[ -f "$CLOSEGATE_DB_PATH" ]]; then
        count=$(sqlite3 "$CLOSEGATE_DB_PATH" "SELECT COUNT(*) FROM entries" 2>/dev/null || echo 0)
    fi

    if [[ "$count" -gt 0 ]]; then
        echo "[entrypoint] DB already has $count entries — skipping auto-seed."
        return 0
    fi

    echo "[entrypoint] empty DB at $CLOSEGATE_DB_PATH — loading '$CLOSEGATE_SEED_PACK' pack."
    cd /app
    uv run closegate-engine seed --pack "$CLOSEGATE_SEED_PACK"
}

maybe_recon() {
    # `make demo` runs a recon pass so the workspace has proposed matches + a
    # HITL approval inbox on first load; the consolidated docker demo should do
    # the same. Idempotent — skipped when matches already exist (incl. packs an
    # operator seeded with their own matches). Non-fatal: a failed pass leaves
    # the engine serving entries, just without matches to approve.
    if [[ "$CLOSEGATE_SEED_PACK" == "none" ]]; then
        return 0
    fi
    local mcount=0
    if [[ -f "$CLOSEGATE_DB_PATH" ]]; then
        mcount=$(sqlite3 "$CLOSEGATE_DB_PATH" "SELECT COUNT(*) FROM matches" 2>/dev/null || echo 0)
    fi
    if [[ "$mcount" -gt 0 ]]; then
        echo "[entrypoint] DB already has $mcount matches — skipping auto-recon."
        return 0
    fi
    echo "[entrypoint] no matches yet — running recon pass to populate proposed matches + HITL approvals."
    cd /app
    CLOSEGATE_ACTOR_ID="${CLOSEGATE_ACTOR_ID:-human:demo-user}" \
        uv run closegate-engine recon >/dev/null 2>&1 || \
        echo "[entrypoint] recon pass failed (non-fatal); workspace will show entries but no matches."
}

start_engine() {
    maybe_seed
    maybe_recon
    # M2.8 — release stale advisory locks left behind by crashed workflows
    # on previous boots before serving MCP traffic. Idempotent; no-op on
    # a clean DB. Threshold tunable via CLOSEGATE_STALE_LOCK_SECONDS.
    local stale_threshold="${CLOSEGATE_STALE_LOCK_SECONDS:-3600}"
    echo "[entrypoint] sweeping stale advisory locks (threshold=${stale_threshold}s)"
    cd /app
    uv run closegate-engine sweep-stale-locks \
        --max-age-seconds "$stale_threshold" || true
    echo "[entrypoint] starting engine MCP on :$CLOSEGATE_ENGINE_PORT (env=$CLOSEGATE_ENV)"
    # Bind all interfaces inside the container so the agent service can reach
    # http://engine:8001/mcp over the compose network and the published port
    # works. Override with CLOSEGATE_ENGINE_HOST if you front it with a proxy.
    exec uv run closegate-engine mcp serve \
        --transport http \
        --host "${CLOSEGATE_ENGINE_HOST:-0.0.0.0}" \
        --port "$CLOSEGATE_ENGINE_PORT"
}

start_agent() {
    echo "[entrypoint] starting agent service on :$CLOSEGATE_AGENT_PORT (env=$CLOSEGATE_ENV)"
    cd /app
    # Bind all interfaces so the web container's /api proxy (http://agent:8000)
    # and the published port reach it. Override with CLOSEGATE_AGENT_HOST.
    exec uv run closegate-agent serve \
        --host "${CLOSEGATE_AGENT_HOST:-0.0.0.0}" \
        --port "$CLOSEGATE_AGENT_PORT"
}

start_web() {
    echo "[entrypoint] serving built web on :$CLOSEGATE_WEB_PORT (env=$CLOSEGATE_ENV)"
    cd /app/web
    # The image-build step runs `npm run build`, so dist/ exists. `vite preview`
    # serves it; we bind to 0.0.0.0 so container networking works.
    exec npx vite preview --host 0.0.0.0 --port "$CLOSEGATE_WEB_PORT"
}

start_demo() {
    maybe_seed
    maybe_recon
    # Release stale locks before the consolidated demo brings up engine + agent + web.
    local stale_threshold="${CLOSEGATE_STALE_LOCK_SECONDS:-3600}"
    echo "[entrypoint] sweeping stale advisory locks (threshold=${stale_threshold}s)"
    cd /app
    uv run closegate-engine sweep-stale-locks \
        --max-age-seconds "$stale_threshold" || true
    echo "[entrypoint] running consolidated demo (engine + agent + web) via make demo"
    exec make demo
}

case "$CLOSEGATE_SERVICE" in
    engine) start_engine ;;
    agent)  start_agent ;;
    web)    start_web ;;
    demo)   start_demo ;;
    *)
        echo "[entrypoint] unknown SERVICE='$CLOSEGATE_SERVICE'" >&2
        echo "  expected one of: engine | agent | web | demo" >&2
        exit 2
        ;;
esac
