# closegate integration examples

Working examples that put closegate in front of an agent framework, a chat
approval channel, a SIEM, or a service's own sensitive actions. The framework
examples talk to the real closegate MCP server over stdio; the hook examples
ask its tool-call gate over HTTP. Every one has a smoke test that runs
without an LLM API key.

| Integration | What it shows | Run the example | Smoke-tested |
|---|---|---|---|
| [Claude Agent SDK](claude-agent-sdk/) | `mcp_servers` + `strict_mcp_config`, read-only tools in `allowed_tools`, a `can_use_tool` callback that sends T1/T2 calls to a human | `uv run --project examples/claude-agent-sdk python examples/claude-agent-sdk/agent.py` | yes: CLI connects to closegate, tools listed, policy refusal, callback routing |
| [OpenAI Agents SDK](openai-agents/) | `MCPServerStdio` with a tool filter and `require_approval`, resuming from `RunState` after a human decision | `uv run --project examples/openai-agents python examples/openai-agents/agent.py` | yes: full `Runner.run` loop with a scripted model |
| [LangGraph](../templates/langgraph-recon/) | `langchain-mcp-adapters` + `create_agent` + `HumanInTheLoopMiddleware` interrupts | `uv run --project templates/langgraph-recon python templates/langgraph-recon/main.py` | yes: full graph run with a scripted chat model |
| [Google ADK](google-adk/) | One `McpToolset` behind `ClosegateAdkPlugin`: the tool-call gate allows, denies or holds each call, and a sign-off pauses and resumes the run | `uv run --project examples/google-adk python examples/google-adk/agent.py` | yes: full `InMemoryRunner` loop with a scripted `BaseLlm` |
| [CrewAI](crewai/) | `MCPServerAdapter` from crewai-tools, a `before_tool_call` hook gating T1/T2 tools | `uv run --project examples/crewai python examples/crewai/agent.py` | yes: full `Crew.kickoff` with a scripted `BaseLLM` |
| [Mastra (TypeScript)](../templates/mastra-recon/) | `MCPClient` from `@mastra/mcp`, an Agent `beforeToolCall` hook | `cd templates/mastra-recon && npm install && npm run demo` | yes: tools listed and executed through `MCPClient` (no agent loop) |
| [Slack HITL via webhook](slack-hitl-webhook/) | Agent refused, escalates; the engine outbox posts a Block Kit card to a Slack Incoming Webhook; a human approves under their own identity | `SLACK_WEBHOOK_URL=... uv run python examples/slack-hitl-webhook/demo.py` | yes: local webhook receiver, full flow, audit trail checked |
| [JSON webhook notifier (m9m)](json-webhook-notifier/) | Generic `ApprovalNotifier` that POSTs `approval.notify` / `escalation.notify` JSON to any URL (with `X-API-Key` and an m9m email-forwarding workflow) | `CLOSEGATE_NOTIFY_WEBHOOK_URL=... uv run python examples/json-webhook-notifier/demo.py` | yes: local HTTP receiver, `X-API-Key`, both envelopes, non-2xx retry signal |
| [SIEM audit export](siem-audit-export/) | `audit_events` as ECS-style JSON Lines, with an incremental cursor, for Splunk, Datadog or Elastic | `uv run python examples/siem-audit-export/export_audit_jsonl.py --db data/recon.db` | yes: smoke script, plus unit tests in the default `pytest` run |
| [Event-contract hook](event-contract-hook/) | `PreToolUse` tool-call gate for simulated event-contract orders (`notional_usd` materiality, `require_approval`, wildcard deny) | `bash examples/event-contract-hook/e2e.sh` | yes: offline `e2e.sh` against local HTTP gate + audit-row check |
| [Records hook (voicegate)](records-hook/) | A non-agent caller: a call-recording service asks `POST /gate/tool-call` as `service:voicegate-api` / `human:reviewer-1` before deleting a job, exporting a bundle or releasing a hold (read allowed, writes held, wildcard deny, approver ≠ requester) | `bash examples/records-hook/e2e.sh` | yes: offline `e2e.sh` against local HTTP gate + audit-row check |
| [OrmAI ledger gate](ormai-ledger/) | `PreToolUse` tool-call gate in front of an OrmAI-shaped SQLite MCP server (`read` pass, `db.create` materiality/1030/unreadable, `db.update` held, `db.delete` denied) | `bash examples/ormai-ledger/e2e.sh` | yes: offline `e2e.sh` against local HTTP gate + audit-row check |
| [Strands Agents tool-call gate](strands-tool-gate/) | Strands `InterventionHandler` (`ClosegateToolGate`) checking `POST /gate/tool-call` (`Proceed`, `Deny`, `Confirm`/resume, fail-closed `gate_unreachable`) | `uv run --project examples/strands-tool-gate --extra strands python examples/strands-tool-gate/smoke_test.py` | yes: offline `smoke_test.py` against local HTTP gate |

Run every smoke test:

```bash
examples/run_smoke.sh               # all of them
examples/run_smoke.sh openai-agents # just one (names as in the script)
```

The agent examples need a model key when you run them for real
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GOOGLE_API_KEY`). The smoke tests
don't.

## What every example has in common

- **Identity comes from the transport.** The agent process sets
  `CLOSEGATE_ACTOR_ID` (stdio) or `X-Actor-Id` (HTTP). No tool takes an
  `actor_id` argument, so the model can't pick who it is.
- **Client-side approval prompts are a courtesy. The server is the control.**
  Each framework example pauses T1/T2 calls for a human, but even an
  approved call is still evaluated by closegate's policy gate under the
  agent's own `llm:` identity. Every smoke test shows this: the operator
  approves `confirm_match` on an account the policy routes to humans
  (account 1030), and closegate still answers `requires_human_approval`
  with the verbatim `rule_text` and `rule_source`.
- **The demo database is real.** `_shared/closegate_local.py` seeds a fresh
  SQLite DB from `seed/` and runs one recon pass as `engine:v1` (the
  `run_recon_pass` tool only accepts `engine:` actors), so the agent has
  proposed matches to work on.

## Launching the server today

The `closegate-engine` release on PyPI can't be installed on its own yet,
because its `closegate-policy` dependency isn't published. Until it is, the
examples run the server from this checkout:

```bash
uv run --directory /path/to/closegate closegate-engine mcp serve --transport stdio
# env: CLOSEGATE_ACTOR_ID=llm:my-agent  CLOSEGATE_DB_PATH=...  CLOSEGATE_SEED_DIR=/path/to/closegate/seed
```

When both packages are on PyPI, this form will work without a checkout
(`CLOSEGATE_MCP_LAUNCHER=uvx` switches the examples to it):

```bash
uvx closegate-engine mcp serve --transport stdio
```

To point an example at a checkout somewhere else, set
`CLOSEGATE_REPO=/path/to/closegate`.

## Layout and dependencies

Each framework example has its own `pyproject.toml`, so its dependencies
never enter the closegate workspace. `uv run --project <dir>` creates the
environment on first use. The Slack and SIEM examples only need what the
workspace already installs. None of the smoke tests are collected by the
repo's default `uv run pytest`. Its testpaths are `tests/` and
`packages/*/tests`; the SIEM exporter's unit tests live in
`tests/integrations/` and need no extra dependencies.

Docs: [documentation/integrations/agent-frameworks.md](../documentation/integrations/agent-frameworks.md).
