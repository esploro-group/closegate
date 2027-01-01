#!/usr/bin/env bash
# Run every integration smoke test against the real closegate MCP server.
#
# No LLM API key is needed: each test either drives the framework's agent
# loop with a scripted model or exercises the framework's MCP adapter
# directly. Framework dependencies live in each example's own project and
# are installed on first run by `uv run --project` / `npm install`, so the
# repo's main test suite never needs them.
#
# Usage (from anywhere):
#   examples/run_smoke.sh                 # all
#   examples/run_smoke.sh openai-agents   # only the named ones
#
# Requires: uv. The Mastra template additionally needs Node >= 20 + npm
# (skipped with a notice when npm is missing).

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

# name | command
SMOKES=(
  "claude-agent-sdk|uv run --project examples/claude-agent-sdk python examples/claude-agent-sdk/smoke_test.py"
  "openai-agents|uv run --project examples/openai-agents python examples/openai-agents/smoke_test.py"
  "langgraph|uv run --project templates/langgraph-recon python templates/langgraph-recon/smoke_test.py"
  "google-adk|uv run --project examples/google-adk python examples/google-adk/smoke_test.py"
  "crewai|uv run --project examples/crewai python examples/crewai/smoke_test.py"
  "slack-hitl-webhook|uv run python examples/slack-hitl-webhook/smoke_test.py"
  "json-webhook-notifier|uv run python examples/json-webhook-notifier/smoke_test.py"
  "siem-audit-export|uv run python examples/siem-audit-export/smoke_test.py"
  "harness-hook|bash examples/harness-hook/e2e.sh"
  "event-contract-hook|bash examples/event-contract-hook/e2e.sh"
  "ormai-ledger|bash examples/ormai-ledger/e2e.sh"
  "records-hook|bash examples/records-hook/e2e.sh"
  "mastra|npm --prefix templates/mastra-recon install --no-audit --no-fund --silent && npm --prefix templates/mastra-recon run --silent smoke"
  "strands-tool-gate|uv run --project examples/strands-tool-gate --extra strands python examples/strands-tool-gate/smoke_test.py"
)

want=("$@")
selected() {
  [ ${#want[@]} -eq 0 ] && return 0
  for w in "${want[@]}"; do [ "$w" = "$1" ] && return 0; done
  return 1
}

# Make sure the closegate workspace itself is installed (the server runs from it).
uv sync --all-packages --quiet

pass=(); fail=(); skip=()
for entry in "${SMOKES[@]}"; do
  name="${entry%%|*}"; cmd="${entry#*|}"
  selected "$name" || continue
  if [ "$name" = "mastra" ] && ! command -v npm >/dev/null; then
    echo "== $name: SKIP (npm not found)"; skip+=("$name"); continue
  fi
  echo "== $name"
  # MCP servers log each request at INFO on stderr; keep the output readable.
  if bash -c "$cmd" 2> >(grep -vE 'INFO|Processing request|Request *$' >&2); then
    pass+=("$name")
  else
    fail+=("$name")
  fi
  echo
done

echo "passed: ${pass[*]:-none}"
[ ${#skip[@]} -gt 0 ] && echo "skipped: ${skip[*]}"
if [ ${#fail[@]} -gt 0 ]; then
  echo "FAILED: ${fail[*]}"
  exit 1
fi
