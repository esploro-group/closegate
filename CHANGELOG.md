# Changelog

All notable changes to closegate are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); closegate follows the FastAPI / Pydantic pre-1.0 versioning policy (see [ROADMAP.md](ROADMAP.md#versioning-policy-pre-10)) — `0.x.y` minor bumps may contain breaking changes; patch releases are additive only. Pin tight in your dependencies (`closegate-policy==0.X.Y`) until 1.0.

## [Unreleased]

### Added

- Added `ClosegateAdkPlugin`: Google ADK tool calls go through the closegate tool gate, with
  sign-offs handled as ADK tool confirmations (#185).

- **Per-entity materiality and currency conversion in the tool-gate map** (#94): a rule can name
  `entity` and `currency` input fields. The threshold is the entity's own from
  `policy.yaml` (`entity_materiality_overrides`; a known entity without an override uses the
  global threshold, an unknown entity the strictest one), and the amount is converted to the
  reporting currency (USD) with the configured FX adapter before it is compared with the
  threshold or `max_amount`. An optional `value_date` triggers conversion at both that date and
  the decision date, with the larger USD amount governing so a caller cannot pick a favourable
  historical rate. The resulting `currency_conversion` (currency, original and USD amounts,
  rate, quote date, source, date source and, when both dates apply, both conversions) is recorded
  on the decision and in `audit_events`. An unreadable entity, currency or
  value date, a mixed currency, a future value date, or a currency with no usable rate denies the
  call (`ENTITY_UNREADABLE`, `CURRENCY_UNREADABLE`, `CURRENCY_UNKNOWN`, `VALUE_DATE_UNREADABLE`,
  `VALUE_DATE_FUTURE`); `currency` cannot be combined with `window`. All three paths join the
  fields redaction may not hide. Rules that set none of them behave exactly as before.

- **Payment-run approval digest binding (FINOS AIGF MI-24 §4 and §6, #180):**
  `ap_approve_payment_run` computes and stores `approved_digest` (SHA-256 over canonical JSON
  of `payment_run_id`, `currency`, `total_amount`, and the ordered invoice list with string
  amounts, `digest_form: "closegate-payment-run/1"`). `ap_submit_payment_run` recomputes the
  digest, refuses with `reason="approval_does_not_match_run"` (voiding the approval back to
  `DRAFT`) when the run changed or predates approval digests, and records both digests plus
  the `resolved_action` payload in `audit_events`. Documented in
  [FINOS alignment](documentation/about/finos.md#finos-ai-governance-framework-mi-24-mapping).

- **Cursor `beforeMCPExecution` hook support** (`hooks/closegate_gate_hook.py`, #96):
  supports Cursor Hooks v1 (Cursor 1.7+) `beforeMCPExecution` payloads alongside `PreToolUse`,
  parsing Cursor's JSON-string `tool_input`, querying `POST /gate/tool-call` with
  `harness: "cursor"`, and returning `{"permission": "allow" | "deny", ...}` on stdout while
  failing closed on malformed payloads, unreachable gates, or unknown decisions. Tested in
  `tests/test_harness_hook.py` and documented in
  [agent harnesses](documentation/integrations/agent-harnesses.md#cursor).
- **Model-risk note and framework mapping** (#65): new
  [model-risk note](documentation/for-auditors/model-risk-note.md) covering every matcher,
  the FX valuation step and every anomaly signal — method, inputs, parameters and where
  they come from, known limits, and how to reproduce a run — plus the statement that the
  LLM never decides and the gate does, with links to the open gaps. New
  [framework mapping](documentation/for-auditors/framework-mapping.md) for ISO/IEC 27001:2022
  Annex A, DORA, SR 11-7 and the EU AI Act (record-keeping, transparency, human oversight,
  accuracy/robustness), each row naming a file, test or command and what remains the
  adopter's job. Both are in the mkdocs "For auditors" nav and referenced from
  `COMPLIANCE.md`.

- **Tool-call audit redaction** (#175): a tool-gate map rule can set `redact` input paths and a map
  can set `redact_patterns: [email, iban]`, replacing listed or matching values with
  `[redacted:<path or pattern>]` before `tool_input` is written to `audit_events`. Markers carry no
  hash of the value (a truncated hash of an IBAN or card number can be brute-forced); the approval
  fingerprint still binds the full arguments, `toolgate pending` shows the redacted input plus the
  fingerprint, and redaction is not retroactive for rows already written. With no redaction
  configured, stored rows are byte-for-byte unchanged. Fields the gate decides on (`amount`,
  `accounts`, `when`, `window`) cannot be redacted: `redact` paths overlapping them are rejected
  at map load, and `redact_patterns` skip them so selection and rolling-window totals still
  count. Documented in
  [tool-gate map reference](documentation/reference/tool-gate-map.md#redaction-in-the-audit-log),
  `docs/02-data-and-persistence.md` and `COMPLIANCE.md`.

- **Haystack confirmation strategy** (#172): the optional `haystack` extra routes Agent tool
  calls through the tool-call gate. Held and denied calls are blocked, and gate errors fail
  closed.

- **Tool-gate map limits** (#113): a tool-gate map rule can now set `max_amount` (its own
  threshold in place of the policy's materiality threshold, `MAP_AMOUNT_OVER_LIMIT`), `when`
  conditions on any input field (`{path, op, value}` with `eq`, `ne`, `gt`, `gte`, `lt`, `lte`,
  `in`; the rule applies only when they hold, and an unreadable field denies the call with
  `CONDITION_UNREADABLE`), and a rolling `window` (`{sum, per, period, max}`) that holds the call
  taking the total over `max` (`WINDOW_OVER_LIMIT`). Window totals are summed from earlier
  `TOOL_CALL_ALLOWED` audit rows, so they survive restarts and no tool argument can reset them;
  each audit payload now carries the gate clock's `decided_at`. A glob can list several rules,
  tried in order. `toolgate check` prints the limits, and the new
  [tool-gate map reference](documentation/reference/tool-gate-map.md) lists every key. Maps that
  use none of the new keys decide exactly as before.

- **DSPy tool-call gate adapter** (`closegate_engine.toolgate_dspy`, #166): DSPy adapter for
  the tool-call gate (`gate_tool` / `gate_tools`), fail closed. Wraps `dspy.Tool` for both
  sync `__call__` and async `acall` (mapping `allow` to tool execution, `requires_human_approval`
  and `deny` to short model-readable strings, and unreachable/invalid gate responses to
  `_UNAVAILABLE`), keeps `dspy>=3.5,<4` as an optional `dspy` extra imported lazily, and adds
  offline tests with `dspy.utils.DummyLM` (`tests/test_toolgate_dspy.py`).

- **Strands Agents tool-call gate** (`examples/strands-tool-gate/`, #106): `ClosegateToolGate`
  (`InterventionHandler` subclass) checks `POST /gate/tool-call` with `harness: "strands"`
  before any matching tool executes, mapping `allow` to `Proceed()`, `deny` to `Deny()`,
  `requires_human_approval` to `Deny()` by default or `Confirm()` when `wait_for_approval=True`
  (re-checking the gate on resume), and failing closed with `gate_unreachable` / `gate_http_error`
  when the gate cannot be reached. Keeps `strands-agents>=1.70.0` as an optional `strands` extra
  imported lazily, with offline unit tests (`tests/test_strands_tool_gate.py`) and an offline
  `smoke_test.py` listed in `examples/README.md` and `examples/run_smoke.sh`.

- **Records-management tool-gate example** (`examples/records-hook/`, #155): a non-agent
  caller — a call-recording service — asks `POST /gate/tool-call` with `harness: "voicegate"`
  before deleting a job, exporting a bundle or releasing a legal hold. Reads are allowed,
  the three writes are held for approval, and a `voicegate.*` wildcard denies anything
  unlisted. To make that caller expressible, the gate now accepts `service:` and `human:`
  requesters alongside `llm:` agents (a held call still needs a *different* human to
  approve it, so nobody approves their own request; `engine:` and unknown prefixes are
  denied), `service:` is a fourth actor kind, and existing databases are migrated on open.
  A `service:` identity's only surface is the gate: `resolve_actor()` refuses it the MCP
  tools. Listed in `examples/README.md` and `examples/run_smoke.sh`.

- **Tool-call gate rejection** (#93). `closegate-engine toolgate reject tcr_... --rationale "..."`
  lets a `human:` actor close a held tool call instead of leaving it pending forever. The
  rejection writes one `TOOL_CALL_REJECTED` audit row with the rationale, is a terminal state
  distinct from an expired approval, and races atomically with approve: the first decision wins
  and the second is refused as already decided, so a request never has two terminal rows. It is
  fingerprint-bound — an identical retry is denied with reason `REJECTED_BY_HUMAN` and returns the
  earlier rejection and its rationale instead of re-pending, while any payload change opens a new
  request. The `toolgate_approvals` index gains `REJECTED` rows (existing databases are migrated
  on open) and rejection hits are verified against the audit log, failing closed on mismatch.
  See [agent harnesses](documentation/integrations/agent-harnesses.md).

- **Periodic access reviews** (part of #80). `closegate-engine access-review report` lists every
  registered identity with its status, audit-log activity (including never-used ids), effective
  permissions and review state (`current`, `stale`, `revoked`); `--fail-on-stale` exits 2 for a
  scheduled check. `access-review attest --keep <id> --revoke <id> --reviewer human:... --note ...`
  records a review: one `ACCESS_REVIEW_ATTESTED` audit row per identity with the reviewer, time,
  decision and the permissions attested, all in one transaction. The reviewer must be an active
  human and cannot attest their own access. `revoke` suspends the identity through the kill
  switch. An identity is stale `CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS` (default 90) after its
  latest `keep`, or after registration if never reviewed. `CLOSEGATE_ACCESS_REVIEW_ENFORCEMENT`
  is `flag` (default, report only) or `refuse` (fail closed: writes by a stale or revoked
  identity are refused with reason `ACCESS_REVIEW_LAPSED` and a `POLICY_VIOLATION` row). See
  [Periodic access reviews](documentation/concepts/access-reviews.md).
- **LangChain tool-call gate** (`templates/langgraph-recon`): `ClosegateToolGateMiddleware` sends each matching tool call of a LangChain v1 agent to `POST /gate/tool-call` and maps allow, deny and human approval onto the call, failing closed (#125)
- **Pydantic AI tool-call gate** (`closegate_engine.toolgate_pydantic_ai`): `ClosegateToolGateToolset`, a Pydantic AI `WrapperToolset` that sends each matching tool call to `POST /gate/tool-call`, runs it on allow, refuses it on deny, and maps human approval onto Pydantic AI's deferred `ApprovalRequired` flow, failing closed (optional `pydantic-ai` extra) (#136)
- **CrewAI tool-call gate** (`examples/crewai`): `ClosegateToolGate` registers CrewAI before and after tool-call hooks that send each matching call to `POST /gate/tool-call` and map allow, deny and human approval onto it, failing closed and showing the agent closegate's reason
- **Hash-chained audit log** (#111). Every `audit_events` row written by closegate now carries
  `prev_hash` and `row_hash` (SHA-256 over a pinned canonical JSON form of the row plus
  `prev_hash`), computed in the same transaction as the insert. `closegate-engine audit verify`
  walks the chain, names the first edited, removed or reordered row and exits non-zero, and prints
  the head hash so it can be recorded outside the database. It is now read-only: it inspects the
  triggers in `sqlite_master` instead of writing a probe row, and `validate` no longer leaves a
  `VALIDATE_PROBE` row. Existing databases gain the two columns on open; rows written before
  that stay unhashed and are reported as such. The chain does not detect rows cut from the end.
  See [Audit trail](documentation/concepts/audit-trail.md#hash-chain).
- `closegate-engine audit tail --since/--until` prints audit events in a UTC time
  window (#23).
- **Operator kill switch** (#81). `closegate-engine actor suspend <id> --by human:... --reason ...`
  suspends an actor; the engine then refuses every state change it attempts (recon, escalation,
  AP tools and `POST /gate/tool-call`), in the same transaction as the gate, with reason
  `ACTOR_SUSPENDED` and a `POLICY_VIOLATION` audit row per refusal. Its pending proposals cannot
  be confirmed until it is resumed; they can be rejected. `actor resume` needs a different human;
  both commands write audit rows (`ACTOR_SUSPENDED`, `ACTOR_RESUMED`). `actor list` shows status.
  The `actors` table gains `status`, `suspended_by`, `suspended_at` and `suspension_reason`;
  existing databases are migrated on open. This makes the CC6.3 claim in `COMPLIANCE.md` true.
  See [Suspending an agent](documentation/concepts/agent-kill-switch.md).

- **Claude Code and Codex plugin** (`.claude-plugin/`, `.mcp.json`, `skills/`, `hooks/`): the MCP
  server, four skills (`recon-operator`, `propose-journal-or-payment`, `handle-approval`,
  `read-audit-trail`) and an opt-in PreToolUse hook that asks the gate before the agent calls a
  tool on another MCP server, blocks on deny or requires-approval, and fails closed when the gate
  is unreachable. The gate side is `POST /gate/tool-call` on the HTTP transport
  (`closegate_engine.toolgate`, `CLOSEGATE_TOOL_GATE_MAP`) with `closegate-engine toolgate
  check|pending|approve`; every decision is an audit row. Not the policy proxy of #37; actor
  identity is configured, not authenticated (#54, #55).
  See [agent harnesses](documentation/integrations/agent-harnesses.md).

- [RBI agentic AI safeguard mapping](docs/regulatory/rbi-agentic-ai.md) with
  code references, deployment assumptions and gaps (#79).

- The reconciliation gate loads `policy/policy.yaml` or `CLOSEGATE_POLICY_PATH`,
  validates entity thresholds and sensitive accounts, and records the policy
  source and SHA-256 on decisions. `validate` reports effective materiality (#20).
  YAML retains mandatory account reviews and inherits omitted strategy flags,
  aging thresholds and rule text. An explicit YAML flag can enable or disable
  a named strategy. Legacy YAML strategy limits follow USD threshold bounds. When entity
  overrides are configured, unresolved ownership requires human review.

- **MCP server.** Every tool now has a human title, MCP tool annotations
  (`readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`, derived
  from the tier) and its tier in `_meta["group.esploro.closegate/tier"]`. Every
  parameter is described in the input schema, with `enum`s for `match_type` and
  `resolution`. Descriptions are dedented docstrings.
- **MCP prompts:** `close_reconciliation`, `investigate_entry`, `review_escalations`,
  `ap_invoice_review`.
- **MCP HTTP auth:** optional `CLOSEGATE_MCP_AUTH_TOKEN` requires
  `Authorization: Bearer` on every request except `/healthz`. The bundled agent sends it
  when set, and a warning is logged when HTTP binds off-loopback without it.
- **Zero-setup stdio.** `closegate-engine` bundles the reference seed data and, when
  `CLOSEGATE_DB_PATH` does not exist, creates and seeds it on first start
  (`CLOSEGATE_MCP_AUTO_SEED=false` to opt out). `uvx ... closegate-engine mcp serve`
  now works from any directory. `CLOSEGATE_DB_PATH` expands `~`.
- `closegate-engine mcp inspect` shows tier, hints and prompts.
- `docker run IMAGE <command>` runs that command (for example the stdio MCP server)
  instead of ignoring the arguments.
- CI workflow (ruff + pytest) and a docs workflow that builds the mkdocs site for
  `docs.esploro.group/closegate/`.
- **MCP server tool-call gate** (`closegate_engine.toolgate_mcp_server`):
  `ClosegateToolGateMiddleware`, an MCP Python SDK v2 `MethodMiddleware`
  that sends matching tool calls to `POST /gate/tool-call`, resolves
  actor identity from server-side authentication, executes allowed
  calls, refuses denied calls and returns human approval instructions,
  failing closed on gate errors (tested with MCP SDK 2.4.x) (#153).
  See [agent harnesses](documentation/integrations/agent-harnesses.md).

### Changed

- The LangChain tool gate marks blocked calls as errors, reports HTTP status
  codes without response bodies, validates timeouts, rejects bearer tokens
  over non-loopback HTTP and warns about already-prefixed tool names (#150).
- **MCP registry name** is now `io.github.esploro-group/closegate-engine` (was
  `io.github.neul-labs/closegate-engine`), matching the repository's current owner. The
  manifest, PyPI README marker and container label are pinned to the same value by
  `tests/test_mcp_registry_manifest.py`.
- **MCP Python SDK 2.x.** `closegate-engine` and `closegate-agent` now require `mcp>=2.3,<3`
  (1.x is no longer supported; the APIs differ too much to support both). The server is an
  `MCPServer` (formerly `FastMCP`), so 2.x clients connect without the `server/discover`
  validation errors 1.x logged on stderr; tool titles, annotations, the
  `group.esploro.closegate/tier` `_meta` key, prompts, resources and gate results are
  unchanged, and messages such as "No actor identity" still reach the client. Code that
  embeds the engine and reads `mcp.types` fields must use 2.x snake_case names
  (`structured_content`, `is_error`). The agent's MCP client uses `streamable_http_client`
  with an `httpx2` client (#5)
- **MCP tool errors are `isError: true` results** carrying `{"error", "error_code"}`
  (`not_found`, `invalid_argument`, `invalid_state`, `sod_violation`). The structured
  payload keeps the `error` key that existing clients read. Policy-gate envelopes
  (`requires_human_approval` / `policy_violation`) are unchanged and are not errors.
- **AP T2/T3 decisions require a human actor.** An `llm:` actor calling
  `ap_approve_invoice_for_payment`, `ap_approve_payment_run` or `ap_submit_payment_run`
  now gets an approval envelope (`reason: llm_actor_requires_human`) instead of
  succeeding when no SoD conflict applied.
- `mcp/server.json` moved to the current registry schema (`2025-12-11`: `registryType`,
  `identifier`, `packageArguments`); closegate-specific fields moved under
  `_meta["io.modelcontextprotocol.registry/publisher-provided"]`. The server name
  `io.github.neul-labs/closegate-engine` is unchanged. `mcp/smithery.yaml` now uses
  Smithery's `startCommand` format.
- `mcp>=1.25,<2` for `closegate-engine`.
- Repo-wide `ruff check` and `ruff format` are clean; a duplicate test name that hid one
  test was fixed.
- `closegate-engine init` lists `seed` before `validate` in its next steps (and in the
  generated project README), since `validate` fails until `seed` has created the
  database, and notes that `ap seed` needs a clone of the repository today.
- Docs: the README, package READMEs, `COMPLIANCE.md` and the audit and auditor pages
  now say what the code does today: nothing installs from PyPI until the next release,
  audit rows do not record the model or a prompt hash, `audit verify` checks the
  append-only triggers rather than replaying decisions, the gate reads
  `matching_spec.json` rather than `policy.yaml`, and `llm:` actors are not yet routed
  to a human above materiality.

### Fixed

- The agent service opens and closes its MCP connection pool through a FastAPI
  `lifespan` handler instead of the deprecated `on_event` hooks, and the FSM
  property tests no longer call Hypothesis `assume()` outside a `@given` test
  (#10).
- YAML policy `rule_source` references now use forward slashes on Windows, matching other platforms (#157).
- **A suspended caller probing MCP write tools is refused and audited** (#83). Write tools
  checked ids, enums and payloads before the kill-switch check, so a suspended agent sending an
  unknown match id, an invalid `match_type`, an empty escalation reason or a malformed invoice
  got a not-found or invalid-argument error and no audit row. Every write tool registered
  through `catalog_tool()` now refuses a suspended caller first, with the usual
  `ACTOR_SUSPENDED` envelope and `POLICY_VIOLATION` row. New tests
  (`tests/test_actor_suspension_adversarial.py`) cover a write in flight during a suspension,
  concurrent writers and a recon pass racing one, an agent suspended mid-session, resume, and
  the audit evidence; the adversarial eval gains a scripted mid-session suspension case that
  runs without an API key.

- `closegate-engine init` reads and writes its policy and README templates as UTF-8,
  so generated YAML remains loadable and non-ASCII company names work on non-UTF-8 systems.

- `closegate-engine audit verify` rolls back its probe row, so running it no longer leaves a
  fake `AUDIT_VERIFY_PROBE` event in the audit trail (#9).
- **`Money.from_minor()` and `Money.to_minor()` no longer lose digits past 28 significant digits.**
  Both ran under the default decimal context, so a minor-unit amount longer than that was rounded
  silently: `from_minor()` dropped low digits, `to_minor()` returned a different integer, and a
  sub-minor-unit amount could round into an integer instead of raising. Both now widen the local
  precision to the operands' digit count, as `quantize()` already does. This affects ETH for very
  large amounts, and any registered currency with a large exponent (e.g. Nano at 30) for ordinary
  ones (#43).
- `make skill-sync` now renders `.claude/skills/recon-operator/SKILL.md` instead of copying it
  (#117): the override policy and hard rules are filled in from the seed spec with the
  runtime's loader, `$<digit>` is escaped so Claude Code does not read `$0.18` as an argument,
  the description says when to use it, and the extra fields sit under `metadata:`.
  `tests/test_skill_sync.py` compares the committed copy with the render.
- Corrected the MCP tool count and GitHub installation instructions on the docs home page, FAQs and architecture guides (#25).

- The policy gate now applies the always-human account list and the materiality check to
  REJECT as well as CONFIRM (#85). An engine or `llm:` actor rejecting a match on an
  always-human account (for example 1030) returns `RequireHumanApproval(ACCOUNT_FORCED_HUMAN)`,
  and one rejecting a match above the effective materiality threshold (global or per-entity)
  returns `RequireHumanApproval(MATERIALITY_OVER_THRESHOLD)`, whatever rationale it gives.
  Before, any `llm:` actor with a rationale could discount such a match. `reject_match` writes
  an `APPROVAL_REQUIRED` audit row and leaves the match proposed; the MCP tool returns the
  approval envelope. Human rejects are unchanged. The policy-enforcement eval gains three
  reject scenarios (27 in total).

- The policy gate now routes `llm:` actors to a human the same way it routes engine actors
  (#2). An `llm:` confirm of a match above the effective materiality threshold (global or
  per-entity) returns `RequireHumanApproval(MATERIALITY_OVER_THRESHOLD)` whatever rationale it
  gives, and an `llm:` confirm of a `fuzzy_match` or `multi_to_one` match returns
  `RequireHumanApproval` with the per-strategy clause. Before, any non-empty rationale let it
  through. Below-materiality `exact_match` confirms and human-actor behaviour are unchanged.
  The policy-enforcement eval gains three LLM-actor scenarios (24 in total).

- Starter policies under `documentation/policy-library` now load through
  the engine: the 1.0 -> 1.1 migration translates the legacy starter keys
  (`always_human_accounts`, `no_auto_confirm_match_types`, bare-tag/null
  `account_sensitivity` values, per-entity materiality overrides) into
  their 1.1 equivalents instead of the loader rejecting them as extra
  keys. A test loads every shipped starter policy through `load_policy`
  (#88).

- `PAYMENT_RUN_FSM` submit now rejects a payer who is the requestor, closing the requestor ≠ approver ≠ payer gap (#86).
- FSM separation-of-duties transitions now fail closed when the required `previous_actor_id` or `originator_id` is missing, instead of skipping the check (#90).
- `closegate-agent doctor` now flags placeholder Anthropic API keys copied from `.env.example` (#24).
- `recon`, `state`, and `audit tail` now prompt users to seed missing or incomplete
  databases without creating a file. `validate` reports missing tables cleanly (#22).
- `FixedRateAdapter.from_pair_strings()` now raises `FxRateError` identifying the
  pair when a rate is nonnumeric, nonfinite or nonpositive, or both currencies are
  the same (#42).
- `UK_BACS` now observes England and Wales bank holidays, including Easter Monday
  and the August bank holiday (#40).
- `Money.to_minor()` now raises `ValueError` when the amount has more precision
  than the currency supports, instead of silently rounding half-even; call
  `quantize_to_currency()` first to round explicitly.

- Eval manifests now use forward slashes on Windows so fixture paths match the baseline (#39).
- Reconciliation, manual proposals and GL exposure use the entry's FX rate for USD reporting. Missing or stale rates flag the entry for human review. Exact matching respects currency precision (#46).
- ECB conversions now use the latest publication on or before the requested date and reject gaps over four days by default (#47).
- `ROUND_FAT_FINGER` explanations now show the entry's currency code and leave the materiality threshold unlabelled (#44).

### Security

- **Hardened container images** (#59). The `engine`, `agent` and `web` images run as the
  unprivileged user `closegate` (UID/GID 10001), with `/data` owned by it. The `python`,
  `node` and `nginx-unprivileged` bases are pinned by digest, uv is copied from the pinned
  `ghcr.io/astral-sh/uv:0.12.5` image instead of an install script piped into a shell, and
  the oauth2-proxy image in `docker-compose.proxy.yml` is pinned to `v7.15.6` by digest.
  `deploy/entrypoint.sh` starts every service with `uv run --no-sync`, so start-up never
  writes to `/app/.venv`. The `web` image now serves the built UI with nginx (proxying
  `/api/*` to the agent, `/healthz` for probes) instead of `vite preview`; `SERVICE=web` in
  the Python images now exits with a pointer to the `web` image. `docker compose` builds
  each service from its own target and runs it with `read_only: true`, a `/tmp` tmpfs,
  `cap_drop: [ALL]` and `no-new-privileges`. A `closegate-data` volume created by the old
  root images needs a one-time `chown -R 10001:10001` (see `deploy/README.md`, "Running
  hardened"). The `demo` image still runs as root.
- **Workspace actions are attributed to the signed-in user** (#54). The agent service
  used `human:demo-user` as the human actor for every session, so confirm, reject,
  escalate and AP approve reached the gate as the same actor whoever signed in.
  `POST /sessions` now takes the human actor from the signed-in caller, and the
  session write routes (`/chat`, `/chat/stream`, confirm, reject, escalate, resolve
  escalation, AP match and approve) return 403 when the caller does not own the
  session. So do the session reads `/sessions/{id}/traces`, `/sessions/{id}/messages`
  and `/approvals?session_id=`; `/approvals` without a session id lists only the
  caller's sessions outside dev. Read proxies, including `/audit`, read as the
  signed-in actor.
- **`actor_id` override on `POST /mcp/call` and `POST /mcp/read` is dev-only** (#54).
  It is honoured, with a logged warning, only when `CLOSEGATE_ENV=dev` (the default
  when unset). In `staging` and `prod` a body `actor_id` that differs from the
  signed-in actor is refused with 403. Without it, both routes now run as the
  signed-in actor instead of the demo actor. The MCP Inspector's actor field now
  starts empty (signed-in user).
- Migration: clients that create a session as one user and act on it as another now
  get 403; create the session as the user who acts. Sessions created before this
  change keep `human:demo-user` as owner and can only be used by that actor.

### Migration: neul-labs to esploro-group

The repository moved to `github.com/esploro-group/closegate`. Release workflows now
publish container images to `ghcr.io/esploro-group/closegate-{engine,agent,web,demo}`.
No image was ever pushed to `ghcr.io/neul-labs/…`, so earlier docs that referenced it
never resolved. PyPI names are unchanged. Of the 0.1.0 packages, only `closegate` and
`closegate-engine` reached PyPI, and both need `closegate-policy`, which did not. Until
the next release, install from GitHub; see [`mcp/README.md`](mcp/README.md). Details:
[moving from neul-labs](documentation/about/pypi-publishing.md#moving-from-neul-labs-to-esploro-group).

## [0.1.0] — first public release

First public release. Note: only `closegate` and `closegate-engine` were uploaded to PyPI, and no container images were pushed (see Unreleased → Migration).

### Added

- **`closegate-policy`** — the standalone policy chokepoint:
  - Decimal-end-to-end `Money` + ISO 4217 + crypto registry (ROUND_HALF_EVEN default, ROUND_HALF_UP IRS adapter)
  - Per-entity business-day `Calendar` enum with adapters over `holidays` and `pandas_market_calendars` — US_FEDERAL, US_NYSE, US_SIFMA, EU_TARGET2, UK_BACS, JP_BOJ, AU_ASX, CA_TSX, NSE/BSE, civil-day calendars
  - Tier model (T0/T1/T2/T3) + `register_tool` decorator
  - 7 declarative FSMs (match, approval, workflow_run, agent_session, ingestion_job, exception, period_close)
  - `FxRateAdapter` Protocol + registry — three adapters ship (fixed, ECB daily, OpenExchangeRates scaffold) — register your own via `register_fx_adapter`
  - `IntercompanyMatcher` Protocol + registry — `NoOpMatcher`, `AccountCodePairMatcher`, `JsonRulesMatcher`
  - Atomic txn context, advisory locks, outbox worker, aged-exception sweeper

- **`closegate-engine`** — the MCP server + reference workflows:
  - Reconciliation pipeline (exact → multi-to-one → fuzzy)
  - AP 3-way matcher (PO ↔ invoice ↔ goods-receipt) with full SoD chain (requestor → coder → approver → payer)
  - 19 MCP tools tier-routed by reversibility (`mcp/server.json`)
  - Append-only SQLite audit store with `BEFORE UPDATE` / `BEFORE DELETE` triggers
  - 7 vendor ingestion adapters (Stripe, Plaid, Mercury, QuickBooks, NetSuite, Codat, Merge)
  - 11 starter `policy.yaml` libraries (US + UK + EU + JP + IN + AU + CA + holdco + SOX + fintech + saas)
  - `closegate-engine init` — `uvx` bootstrap with `policy/` + seed templates
  - SOC 2 Type 2 monitoring: nightly evidence sweep + `audit-evidence-export` PBC bundle
  - Slack + Teams approval notifiers with deeplink-back

- **`closegate-agent`** — the FastAPI agent loop + HITL approval API:
  - Claude Agent SDK integration with pinned-model support
  - HITL approval inbox + escalation queue
  - Two SSO backends: header-trust (reverse proxy) + native OIDC (authlib)
  - Per-IdP wiring guides for Entra ID, Okta, Google Workspace, Cloudflare Access, SAML via oauth2-proxy

- **`closegate`** — umbrella metapackage that pins the three siblings together

- **Distribution**
  - PyPI publish workflow (`pypi-publish.yml`) — Trusted Publisher (OIDC), `pypi` GitHub Environment with manual-approval rule
  - GHCR + Docker Hub multi-arch image publishing (`docker-publish.yml`) — `linux/amd64` + `linux/arm64`
  - MCP registry manifest (`mcp/server.json`) + Smithery listing (`mcp/smithery.yaml`)
  - LangGraph + Mastra template gallery scaffolds (`templates/langgraph-recon/`, `templates/mastra-recon/`)

### Testing

- 986 passing tests across the workspace
- 4-dimension eval harness (matching accuracy, policy enforcement, adversarial robustness, latency)

[Unreleased]: https://github.com/esploro-group/closegate/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/esploro-group/closegate/releases/tag/v0.1.0
