---
title: CLI reference
description: Every closegate-engine and closegate-agent command, plus the synthetic seed packs.
---

# CLI reference

closegate installs two command-line tools. Run either with `--help` for the
full option list; this page is the map.

## `closegate-engine`

The engine owns the book of record (`data/recon.db`) and the MCP server.

| Command | What it does |
|---|---|
| `init <project>` | Scaffold a new closegate deployment in `<project>/`. |
| `seed` | Load seed JSON into `data/recon.db`. Idempotent. `--pack <name>` picks a synthetic pack. |
| `reset --yes` | Drop `data/recon.db` and reseed. Destructive. |
| `validate` | Pre-flight: schema, seed sha256s, the spec parses, the append-only triggers fire. |
| `policy` | Print the parsed matching spec, including derived fields and verbatim rules. |
| `policy-migrate` | Walk a `policy.yaml` from its schema version to the latest. |
| `recon` | Run a recon pass. Persists proposals and auto-confirms where the policy allows. |
| `state` | Print KPIs: entry-state and match-state counts. |
| `audit verify` | Read-only check: the `audit_events` append-only triggers are in place and the hash chain is unbroken. Names the first broken row and exits non-zero; prints the head hash. See [Audit trail](../concepts/audit-trail.md#hash-chain). |
| `audit tail [-n N] [--since ISO] [--until ISO]` | Print audit events, optionally in a UTC window (`--since` inclusive, `--until` exclusive; date-only values mean midnight UTC). With a date filter rows are oldest-first and `-n` caps the result. |
| `mcp serve --transport stdio` | Run the MCP server over stdio (for desktop and IDE clients). |
| `mcp serve --transport http` | Run the MCP server over streamable HTTP at `http://127.0.0.1:8001/mcp`. |
| `toolgate check <map.yaml>` | Validate a tool-gate map for `POST /gate/tool-call` and print its rules and limits. See the [tool-gate map reference](tool-gate-map.md). |
| `toolgate pending [--json]` | List tool calls the gate is holding for a human. |
| `toolgate approve <tcr_id> --rationale "..."` | Approve one held tool call as the `human:` actor in `CLOSEGATE_ACTOR_ID`. See [coding agents](../integrations/agent-harnesses.md#gate-other-mcp-tools-with-the-hook). |
| `toolgate reject <tcr_id> --rationale "..."` | Reject one held tool call as the `human:` actor in `CLOSEGATE_ACTOR_ID`. Terminal: an identical retry returns the rejection and its rationale. |
| `actor suspend <id> --by human:... --reason "..."` | Suspend an actor: the engine refuses every state change it attempts until it is resumed. `--by` defaults to `CLOSEGATE_ACTOR_ID`. See [Suspending an agent](../concepts/agent-kill-switch.md). |
| `actor resume <id> --by human:... --reason "..."` | Resume a suspended actor. The operator must be a human other than the suspended actor. |
| `actor list [--suspended] [--json]` | List actors with their status, and who suspended them, when and why. |
| `access-review report [--stale] [--json] [--fail-on-stale]` | Inventory every identity: status, activity, effective permissions and review state (`current`, `stale`, `revoked`). `--fail-on-stale` exits 2 if any identity needs review. See [Periodic access reviews](../concepts/access-reviews.md). |
| `access-review attest --keep <id> --revoke <id> --reviewer human:... --note "..."` | Attest identities' access (both options repeatable). The reviewer must be a human not among the identities reviewed; `--reviewer` defaults to `CLOSEGATE_ACTOR_ID`. Writes one `ACCESS_REVIEW_ATTESTED` audit row per identity; `--revoke` also suspends. |
| `mcp inspect` | List the registered tools (with tier and hints), prompts and resources. |
| `ap seed` / `ap status` / `ap match-all` | AP three-way match workflow (alpha): load data, KPIs, run the matcher. |
| `sweeper aged-exception` / `sweeper recovery` | Run a background sweeper once. |
| `sweep-stale-locks` | Alias for `sweeper recovery`. |
| `outbox status` / `outbox drain` | Inspect the outbox queue and its dead letters. |
| `demo multi-jurisdiction` | Run an end-to-end multi-jurisdiction reconciliation close. |
| `impact-calc --seed-pack <pack> --out report.json` | Compute close-cycle impact figures against a seed pack. |
| `audit-evidence-export --since <iso> --until <iso> --out evidence.zip` | Bundle audit evidence for a window into one zip for your auditor. |
| `soc2-monitor --out soc2-monitor.json` | Write a continuous-monitoring artifact that helps with SOC 2 CC4.2 evidence. |

See [MCP server](mcp-server.md) for transports, authentication and identity.

## `closegate-agent`

The agent service drives an LLM against the engine over MCP and backs the web
workspace.

| Command | What it does |
|---|---|
| `doctor` | Pre-flight: `ANTHROPIC_API_KEY` set, `agent.db` schema applied, engine MCP reachable. |
| `serve [--port 8000]` | Start the FastAPI agent service. |
| `session new` | Create a chat session via the running service. |
| `chat -s <session> "..."` | Send one message to a session and print the response. |
| `approvals list -s <session>` | List pending approvals. |
| `eval run --dimension all` | Run the evaluation harness; writes `evals/results/{ts}/report.{md,json}`. |
| `eval report --latest` | Print the latest report. |

## Synthetic seed packs

closegate ships deterministic synthetic data packs, so you can pilot against
a company that resembles yours without exposing real financial data.

```sh
python -m seeds.generator --pack saas --seed 42         # B2B SaaS (Northwind Software)
python -m seeds.generator --pack acme --seed 42         # Generic mid-market (Acme Corp)
python -m seeds.generator --pack holdco --seed 42       # 3-entity holdco (US/UK/DE)
python -m seeds.generator --pack fintech --seed 42      # Payments processor (Lumen Pay)
python -m seeds.generator --pack jp-multi --seed 42     # JP parent + IN subsidiary
python -m seeds.generator --pack apac-holdco --seed 42  # 5-entity APAC holdco
```

Each pack writes GL and subledger entries, a `matching_spec.json`, a chart
of accounts, per-entity timezone and calendar policy, and a set of
hand-designed anomalies (above-materiality matches, vendor bank-change
attempts, fat-finger amounts, multi-timezone close-window overlaps). The
multi-entity packs include intercompany pairs in `1500-X` / `2500-X` form.
Amounts are JSON strings parsed with `decimal.Decimal`, never floats.

With Docker Compose, pick the pack at start-up:

```sh
CLOSEGATE_SEED_PACK=holdco docker compose up
CLOSEGATE_SEED_PACK=none docker compose up   # bring your own data
```
