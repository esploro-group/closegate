# AGENTS.md

Notes for coding agents (and humans) working on closegate, the policy gate for finance AI agents:
every write an agent attempts goes through one policy gate (segregation of duties, materiality,
sensitive accounts, human sign-off) and is recorded in an append-only audit log. It ships as an MCP
server, a Python library and a web workspace.

## Commands

Python 3.12 (`.python-version`), managed with [uv](https://docs.astral.sh/uv/). These match
`.github/workflows/ci.yml`.

```sh
uv sync --frozen --all-packages                          # install the workspace (all three packages)
uv run --frozen pytest -q                                # all tests (about 1,000; 2-3 minutes)
uv run --frozen pytest packages/closegate_policy/tests   # policy package only (fast)
uv run --frozen pytest tests/test_policy_gate.py -q      # one file
uv run --frozen ruff check .                             # lint
uv run --frozen ruff format --check .                    # format check (`ruff format .` to fix)
```

Web workspace (Vue 3 + Vite, Node 20):

```sh
cd web && npm ci && npm run build                        # type-check and build
```

Packages (CI's `packages` job):

```sh
for p in closegate-policy closegate-engine closegate-agent; do uv build --package "$p" -o dist/; done
uv build -o dist/                                        # the `closegate` umbrella metapackage
uvx twine check dist/*
```

Integration smoke tests (no API keys needed; each framework installs into its own project on
first run, so this takes several minutes and a few GB of disk):

```sh
examples/run_smoke.sh                 # all eight
examples/run_smoke.sh openai-agents   # one
```

Docs (mkdocs Material, strict; the social-card plugin needs cairo and pango system libraries):

```sh
uv sync --frozen --all-packages --group docs
uv run --frozen mkdocs build --strict
```

Running things locally:

```sh
export CLOSEGATE_DB_PATH="$(mktemp -d)/recon.db"
uv run closegate-engine seed && uv run closegate-engine recon     # demo data + one matching pass
CLOSEGATE_ACTOR_ID=human:me uv run closegate-engine mcp serve --transport stdio
uv run closegate-engine --help
```

## CI

- `ci.yml` (push to `main`, pull requests): ruff check and format, pytest, the harness-hook
  end-to-end script, the plugin manifest check (`scripts/check_plugin.py`), web build, building
  all four distributions plus a check that the installed engine wheel serves MCP over stdio.
- `docs.yml`: strict mkdocs build on docs changes; the deploy job is skipped until the docs
  bucket is configured (#7).
- `pypi-publish.yml`, `docker-publish.yml`: run on `v*` tags only. Maintainers only.
- `soc2-monitor-nightly.yml`: scheduled evidence check.
- The integration smoke tests are not in CI yet (#12); run them yourself if you touch
  `examples/`, `templates/` or the MCP server.

## Layout

- `packages/closegate_policy/`: the gate as a pure library, no I/O. `gate.py` (`evaluate()`,
  the decision matrix), `clauses.py` (verbatim policy text attached to every decision),
  `tiers.py` (T0-T3), `fsm/` (state machines for matches, approvals, payment runs, period
  close...), `money.py`, `fx.py`, `calendar.py`, `clock.py`. Tests in `packages/closegate_policy/tests/`.
- `packages/closegate_engine/`: SQLite book of record, matchers, the `closegate-engine` CLI and
  the MCP server.
  - `engine/`: `service.py` (`ReconciliationService`, every state change), `policy.py` (adapter
    to the gate), `actor_control.py` (operator kill switch: `actor_tx()` wraps every write),
    `pipeline.py` and `matchers/`.
  - `mcp_server/`: `server.py` (FastMCP app), `tools.py`, `catalog.py` (title, tier and
    annotations for every tool), `auth.py` (actor identity), `transport.py` (stdio and HTTP).
  - `store/`: `schema.sql` (including the append-only triggers on `audit_events`), `repos.py`.
  - `workflows/ap_three_way/`: the AP three-way-match workflow.
  - `ingest/`: CSV, JSON and vendor adapters (Stripe, Plaid, QuickBooks, NetSuite, ...).
  - `init_template/`: what `closegate-engine init` writes, including `policy/policy.yaml`
    (it contains `${...}` placeholders, so it is not valid YAML until rendered).
- `packages/closegate_agent/`: FastAPI agent service (Claude Agent SDK loop, HITL approval API,
  OIDC), with its own SQLite store.
- `tests/`: integration tests across packages. `eval/`: evaluation harness
  (`uv run python -m eval.runner`). `bench/`: benchmarks.
- `web/`: Vue workspace. `examples/`, `templates/`: framework integrations with smoke tests.
- `seed/`: reference demo data and `matching_spec.json`. `seeds/`: generators and packs for
  other demo companies.
- `.claude-plugin/`, `.mcp.json`, `skills/`, `hooks/`: the Claude Code and Codex plugin. `skills/`
  are user-facing; `hooks/closegate_gate_hook.py` is stdlib-only and talks to `POST /gate/tool-call`
  (`packages/closegate_engine/src/closegate_engine/toolgate.py`). `scripts/check_plugin.py` checks
  the manifests. `.claude/skills/` is separate (see "Do not touch").
- `mcp/`: MCP registry manifests (`server.json`, `smithery.yaml`). `deploy/`: Dockerfile and
  Fly config.
- `docs/`: engineering docs and ADRs (`docs/adr/`), formal RFCs (`docs/rfcs/`).
  `documentation/`: the mkdocs site for finance teams, auditors and engineers.

## Conventions

- Money is `decimal.Decimal`, never `float`; SQLite money columns are `TEXT`. The policy tests
  enable the `decimal.FloatOperation` trap (`packages/closegate_policy/tests/conftest.py`).
- Read the time through `closegate_policy.clock` (`gate_now_utc()`), not `datetime.now()`, so
  tests can fix it with `fake_now()`.
- Actor identity comes from the transport (`CLOSEGATE_ACTOR_ID` or the `X-Actor-Id` header),
  never from a tool argument. `tests/test_mcp_tools.py::test_no_tool_accepts_actor_id_param`
  enforces this; do not add `actor` or `actor_id` parameters to tools.
- Every state change goes through `ReconciliationService` and the gate; on a `Deny` the audit
  row is written before the error is raised. Do not add write paths that skip the gate.
- Open write transactions with `actor_tx()` (`engine/actor_control.py`), not `dbmod.tx()`, so a
  suspended actor is refused (#81). `tests/test_actor_kill_switch.py` fails if a write tool is
  added to the MCP catalog without a kill-switch case.
- Register MCP write tools with `catalog_tool(app, name, settings)`: it refuses a suspended
  caller before the tool validates its arguments (#83), and raises if `settings` is missing.
  `tests/test_actor_suspension_adversarial.py` needs a probe case for each new write tool.
- Policy decisions carry the verbatim rule text and its source (`docs/adr/0006-verbatim-spec-text.md`).
  Tests assert the exact text; do not paraphrase it.
- New MCP tools need an entry in `mcp_server/catalog.py` and in `mcp/server.json`;
  `tests/test_mcp_registry_manifest.py` checks they agree with the running server.
- `class Foo(str, Enum)` stays as is (ruff `UP042` is ignored on purpose: `StrEnum` changes
  how values print in audit payloads).
- Add tests for behaviour changes; prefer Hypothesis for invariants (FSMs, gate decisions,
  calendars). Tests must not need network access or API keys.
- Add a line to `CHANGELOG.md` under `[Unreleased]` for user-visible changes.

## Do not touch

- The decision matrix in `packages/closegate_policy/src/closegate_policy/gate.py` without an
  issue that says so, and without updating `eval/dimensions/policy_enforcement.py` to match.
  Changing it changes the meaning of every audit row written afterwards.
- The append-only triggers on `audit_events` in `store/schema.sql`.
- `seed/` data files: many tests, the eval baselines and the README walkthrough depend on their
  exact amounts and rule text. `packages/closegate_engine/src/closegate_engine/demo_seed/` is the
  copy bundled into the wheel; keep the two identical (`tests/test_mcp_server_quality.py` checks).
- `.claude/skills/recon-operator/SKILL.md`: rendered by `make skill-sync` from
  `packages/closegate_agent/src/closegate_agent/skills/recon_operator.md` and the seed spec.
  Edit the source.
- `.github/workflows/pypi-publish.yml`, `docker-publish.yml` and `scripts/bump-version.sh`
  unless the issue is about releases; they publish with maintainer credentials.
- Compliance claims in `README.md`, `COMPLIANCE.md` and `documentation/for-auditors/`: only
  change them to match what the code does, and cite the code.
- `uv.lock` and `web/package-lock.json` beyond what your change needs.

## Picking work

- Issues labelled [`agent-ready`](https://github.com/esploro-group/closegate/issues?q=is%3Aissue+is%3Aopen+label%3Aagent-ready)
  name the files involved and list "Done when" criteria.
- All open work is on the roadmap board: https://github.com/orgs/esploro-group/projects/1
- Comment on the issue to claim it, keep the pull request to one issue, and link it with `Fixes #N`.
- See `CONTRIBUTING.md` for the pull request flow.
