---
title: Use closegate from Claude Code, Codex, Cursor, Gemini CLI and Antigravity CLI
description: Install the closegate plugin for Claude Code or Codex, connect the MCP server to Cursor or Gemini CLI, and put closegate's gate in front of other MCP tools with a fail-closed PreToolUse hook.
---

# Coding agents (Claude Code, Codex, Cursor, Gemini and Antigravity CLI)

Install closegate once, connect it to your coding agent, and the agent works under the same gate as
any other closegate client: segregation of duties, materiality, human sign-off and an append-only
audit log. With the plugin's hook turned on, the gate also decides the agent's calls to *other*
MCP servers, such as an ERP's `post_journal`, before they run.

## What you get

| Harness | What you get | Setup |
|---|---|---|
| Claude Code | MCP server, four skills, the gate hook | [Plugin](#claude-code) |
| OpenAI Codex CLI | MCP server, the same skills and the gate hook | [Plugin or `config.toml`](#codex) |
| Cursor | MCP server | [`.cursor/mcp.json`](#cursor) |
| Gemini CLI, Antigravity CLI | MCP server | [`gemini mcp add`](#gemini-cli-and-antigravity-cli) |

The plugin's parts:

| Component | Name | Use |
|---|---|---|
| MCP server | `closegate` | `closegate-engine mcp serve --transport stdio`: 19 tools, 4 prompts and the `recon://` and `ap://` resources |
| Skill | `recon-operator` | Work a reconciliation close: propose matches, investigate exceptions, never confirm your own |
| Skill | `propose-journal-or-payment` | Prepare a payment run with closegate's AP tools, or a journal or payment on another server the hook gates |
| Skill | `handle-approval` | What to do with `requires_human_approval`, a denial, or a gate that is down |
| Skill | `read-audit-trail` | Answer "who did what and why" from `audit_events` only, citing row ids |
| Hook | PreToolUse on `mcp__.*` | Off until you name the tools to gate; then asks the gate first and fails closed |

Harnesses without skills still get the rules from the MCP server's own instructions and prompts
(`close_reconciliation`, `investigate_entry`, `review_escalations`, `ap_invoice_review`).

## Install closegate

The plugin and every configuration below run the `closegate-engine` on your `PATH`. Nothing is
downloaded from a package registry: closegate is not on PyPI yet
([#3](https://github.com/esploro-group/closegate/issues/3)). Install it from GitHub with
[uv](https://docs.astral.sh/uv/getting-started/installation/) (Python 3.12 or later):

```bash
uv tool install "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine"
closegate-engine --help
```

or from a clone:

```bash
git clone https://github.com/esploro-group/closegate && cd closegate
uv sync --all-packages
uv run closegate-engine --help      # or put .venv/bin on PATH
```

The server keeps its book of record in `CLOSEGATE_DB_PATH`. The plugin uses
`~/.closegate/recon.db` unless you set it. On first start it creates the database, loads the demo
data (an April close, 83 GL and 70 sub-ledger entries) and runs one matching pass.

If `closegate-engine` is missing, the plugin's MCP server stops with a message that says how to
install it. If it is installed somewhere the agent's `PATH` does not reach, set
`CLOSEGATE_ENGINE_BIN` to its full path.

## Claude Code

From your shell:

```bash
claude plugin marketplace add esploro-group/closegate
claude plugin install closegate@closegate
```

or inside a session:

```text
/plugin marketplace add esploro-group/closegate
/plugin install closegate@closegate
```

The marketplace is the closegate repository itself (`.claude-plugin/marketplace.json`). Claude Code
asks for the plugin's options when you enable it; you can change them later in `/config`:

| Option | Default | What it does |
|---|---|---|
| `actor_id` | `llm:claude-code` | The actor the MCP server and the hook act as. Must start with `llm:`. |
| `gated_tools` | empty | Regex over MCP tool names the hook sends to the gate. Empty gates nothing. |
| `gate_url` | `http://127.0.0.1:8001` | Where the gate's `POST /gate/tool-call` is served. |
| `gate_token` | empty | The gate's `CLOSEGATE_MCP_AUTH_TOKEN`, if it has one. Stored in the credential store. |

Claude loads the skills when a request matches them, so "reconcile April" or "pay the Acme invoice"
is enough. The plugin's tools appear as `mcp__plugin_closegate_closegate__<tool>`.

To try a local checkout without installing it: `claude --plugin-dir /path/to/closegate`. To add
only the MCP server, without skills or hook, see [mcp/README.md](https://github.com/esploro-group/closegate/blob/main/mcp/README.md#claude-code).

### Gate other MCP tools with the hook

closegate gates the tools it implements. Most finance agents also talk to other MCP servers (an
ERP, a ledger, a bank) that have no segregation of duties, materiality or sign-off. The plugin's
PreToolUse hook puts closegate's gate in front of the tools you choose, inside the harness:

1. The harness is about to call `mcp__erp__post_journal`. The hook
   ([`hooks/closegate_gate_hook.py`](https://github.com/esploro-group/closegate/blob/main/hooks/closegate_gate_hook.py))
   receives the call on stdin.
2. If the tool name matches `gated_tools`, the hook sends the tool name and arguments to the gate,
   `POST <gate_url>/gate/tool-call`, with the configured `actor_id` in `X-Actor-Id`.
3. The gate looks the tool up in its *tool-gate map*, applies the policy, writes an `audit_events`
   row and answers:

| Gate answer | The hook | The agent sees |
|---|---|---|
| allow | exit 0; the harness's own permission rules still apply | the tool result |
| deny | exit 2 | `closegate denied <tool> (<reason>): "<rule text>" [<source>]` and the audit row |
| requires human approval | exit 2 | the rule, a request id (`tcr_...`) and the command a human runs to approve |
| no answer, an error, an unknown answer, or the hook's own config is wrong | exit 2 | `the gate ... is unreachable ... blocked (fail closed)` |

The hook is off until you set `gated_tools`, and it never touches tools that do not match it. The
hook entry also sets `"onFailure": "block"`, so if the script itself cannot run (no `python3`, a
timeout), Claude Code blocks the call instead of letting it through. That needs Claude Code
2.1.295 or later.

**Start the gate.** The gate is the engine's HTTP transport, on the machine or service you choose.
Give it a tool-gate map:

```bash
export CLOSEGATE_DB_PATH="$HOME/.closegate/recon.db"   # the same book as the MCP server
export CLOSEGATE_TOOL_GATE_MAP="$PWD/tool-gate.yaml"
closegate-engine toolgate check "$CLOSEGATE_TOOL_GATE_MAP"
closegate-engine mcp serve --transport http --port 8001
```

**Write the map.** Keys are `fnmatch` globs over the tool name as the harness reports it; the first
match wins, and a tool that matches nothing is denied. The example in
[`examples/harness-hook/tool-gate.yaml`](https://github.com/esploro-group/closegate/blob/main/examples/harness-hook/tool-gate.yaml):

```yaml
tools:
  "mcp__ledger__list_*":
    effect: read                      # allow
  "mcp__ledger__post_journal":
    effect: write                     # apply the policy
    amount: "lines[].debit"           # summed; compared with the materiality threshold
    accounts: ["lines[].account"]     # any always-human account needs a human
  "mcp__ledger__create_payment":
    effect: write
    amount: amount
    accounts: [from_account]
    require_approval: true            # always needs a human
  "mcp__ledger__*":
    effect: deny
```

For an `effect: write` tool the gate uses the policy's own materiality threshold and
always-human accounts (`recon://policy`) and answers with their verbatim clause text and source. A
write whose amount cannot be read is denied. Amounts are compared in the policy's reporting
currency; a rule that names a `currency` input field is converted to USD with the configured FX
adapter first (using the larger of the optional `value_date` rate and the decision-date rate), and
one that names an `entity` field uses that entity's materiality threshold from `policy.yaml`. The
conversion(s) are recorded on the decision and in the audit log. A currency with no rate, or an
entity, currency or value date that cannot be read, is denied.

A rule can also set its own `max_amount`, apply only `when` conditions on other input fields hold
(for example `side == "sell"`), and cap the total over a rolling `window` such as one day, summed
from the audit log. Every key is in the [tool-gate map reference](../reference/tool-gate-map.md).

**Approve a held call.** A human, not the agent, runs on the gate host:

```bash
closegate-engine toolgate pending
CLOSEGATE_ACTOR_ID=human:controller closegate-engine toolgate approve tcr_60e593c95fe3 \
  --rationale "Matches INV-7781; checked against the vendor statement"
```

The approval is a `TOOL_CALL_APPROVED` audit row. It covers the exact tool, arguments and
requesting actor, can be used once and expires after 24 hours. The agent then retries the identical
call; a changed amount or account needs a new approval.

**Reject a held call.** A human can also say no, with a rationale:

```bash
CLOSEGATE_ACTOR_ID=human:controller closegate-engine toolgate reject tcr_60e593c95fe3 \
  --rationale "Wrong period; do not post"
```

The rejection is a `TOOL_CALL_REJECTED` audit row, a terminal state distinct from an approval
expiring: somebody decided, and the rationale is on record. The request leaves `toolgate pending`
and cannot then be approved; if an approve and a reject race, the first decision wins and the
second is refused as already decided. The rejection binds the exact tool, arguments and requesting
actor, so an identical retry is denied with reason `REJECTED_BY_HUMAN` and returns the earlier
rejection and its rationale instead of opening a new request. A changed call is a new request and
needs a fresh decision.

**Every decision is audited.** The gate writes `TOOL_CALL_ALLOWED`, `TOOL_CALL_DENIED`,
`TOOL_CALL_APPROVAL_REQUIRED`, `TOOL_CALL_APPROVED` and `TOOL_CALL_REJECTED` rows to the append-only `audit_events`
table, readable through `recon://audit` and `query_audit`. When the hook blocks without an answer
from the gate (gate down, bad configuration), the gate cannot record it, so the hook appends the
decision to a local JSON Lines file instead: `CLOSEGATE_HOOK_LOG`, or
`closegate-hook-decisions.jsonl` in the plugin's data directory. That file is not tamper-evident.

**Not gating closegate's own tools.** Leave `mcp__plugin_closegate_closegate__*` out of
`gated_tools`. closegate's own tools are already gated on the server, with the full match and AP
rules.

#### Limits: be clear about what this is

- **Actor identity is configured, not authenticated.** The hook sends the `actor_id` from the
  plugin options or `CLOSEGATE_HOOK_ACTOR_ID`; nothing in the tool call can change it. The
  gate accepts `llm:` agents on this route, and also `service:` systems asking about their
  own actions and `human:` requesters (see
  [`examples/records-hook/`](https://github.com/esploro-group/closegate/tree/main/examples/records-hook);
  a held call still needs a different human to approve it). But the gate trusts whatever
  `X-Actor-Id` it receives, and `toolgate approve` trusts `CLOSEGATE_ACTOR_ID`. closegate has no per-person
  authentication on these paths yet: [#54](https://github.com/esploro-group/closegate/issues/54)
  (actor identity end to end) and [#55](https://github.com/esploro-group/closegate/issues/55)
  (roles and MCP tokens scoped to actor prefixes) track it.
- **The hook is a guardrail on the harness, not a sandbox around the agent.** An agent with a shell
  on the gate host can run `toolgate approve` as any `human:` id, write to the SQLite file, edit its
  own settings to remove the hook, or call the upstream server some other way. For real separation,
  run the gate under another OS user or on another host with `CLOSEGATE_MCP_AUTH_TOKEN` set, keep
  the agent out of its database, and lock the hook in with managed settings. A starting point for
  the agent's permissions:

    ```json
    { "permissions": { "deny": ["Bash(closegate-engine toolgate approve *)", "Edit(~/.closegate/**)"] } }
    ```

- **This is not the MCP policy proxy.** Nothing here forwards calls to the upstream server or holds
  them for replay; the harness makes the call after the gate allows it. A proxy that serves
  upstream tools through the gate is [#37](https://github.com/esploro-group/closegate/issues/37),
  still open.
- **The rules are coarse.** One amount and a set of accounts per rule, a per-rule limit or the
  global materiality threshold (no per-entity overrides), no FX. The general action model in
  [#30](https://github.com/esploro-group/closegate/issues/30) is what would let `evaluate()` itself
  judge these calls.

## Codex

### Plugin (MCP server, skills and hook)

Codex reads the same marketplace file:

```bash
codex plugin marketplace add esploro-group/closegate
codex plugin add closegate@closegate
```

This installs the `closegate` MCP server (tools appear as `mcp__closegate__<tool>`), the four
skills (pick one from `/skills` or by typing `$`, or let Codex choose) and the hook. Codex asks you
to review and trust plugin hooks before they run: open `/hooks` in the CLI.

Codex has no plugin options dialog, so configure through the environment you start Codex from. The
plugin's `.mcp.json` forwards `CLOSEGATE_ACTOR_ID`, `CLOSEGATE_DB_PATH`, `CLOSEGATE_ENGINE_BIN` and
`CLOSEGATE_SEED_DIR` to the server (`env_vars`); Codex does not forward other `CLOSEGATE_*` variables.
Without `CLOSEGATE_ACTOR_ID` the server runs as `llm:coding-agent`.

```bash
export CLOSEGATE_ACTOR_ID=llm:codex          # the MCP server's actor
export CLOSEGATE_HOOK_ACTOR_ID=llm:codex     # the hook's actor
export CLOSEGATE_HOOK_TOOLS='^mcp__erp__'    # turn the hook on for these tools
export CLOSEGATE_GATE_URL=http://127.0.0.1:8001
# export CLOSEGATE_GATE_TOKEN=...            # if the gate has CLOSEGATE_MCP_AUTH_TOKEN
codex
```

Codex loads the plugin's `hooks/hooks.json`, sets `CLAUDE_PLUGIN_ROOT` for it, runs PreToolUse
hooks for MCP tool calls and honours exit code 2, so allow, deny, requires-approval and gate-down
behave as in Claude Code (checked with Codex CLI 0.164.0; see the [worked example](#worked-example)). Two differences:

- Codex lets a tool run when a PreToolUse hook errors, times out or answers malformed output, and it
  has no `onFailure` setting. The script catches every error itself and exits 2, but if `python3`
  is missing or the hook times out, Codex fails *open*. Its documentation calls tool hooks "a useful
  guardrail, not a complete enforcement boundary".
- Codex does not support the `ask` decision; the hook never uses it.

Without the plugin, put the hook in `~/.codex/hooks.json` (or `.codex/hooks.json` in a trusted
project) with the same shape as the plugin's
[`hooks/hooks.json`](https://github.com/esploro-group/closegate/blob/main/hooks/hooks.json),
replacing `${CLAUDE_PLUGIN_ROOT}` with the path to your clone.

### MCP server only

```bash
codex mcp add closegate --env CLOSEGATE_ACTOR_ID=llm:codex -- closegate-engine mcp serve --transport stdio
```

or in `~/.codex/config.toml`:

```toml
[mcp_servers.closegate]
command = "closegate-engine"
args = ["mcp", "serve", "--transport", "stdio"]
env = { CLOSEGATE_ACTOR_ID = "llm:codex", CLOSEGATE_DB_PATH = "/home/you/.closegate/recon.db" }
startup_timeout_sec = 30
```

To add the skills without the plugin:

```bash
git clone --depth 1 https://github.com/esploro-group/closegate /tmp/closegate-src
mkdir -p ~/.agents/skills && cp -R /tmp/closegate-src/skills/* ~/.agents/skills/
```

### AGENTS.md is for contributors

The `AGENTS.md` at the root of the repository tells agents how to build and test closegate itself.
For using closegate, use the skills above.

## Cursor

`.cursor/mcp.json` in your project, or `~/.cursor/mcp.json` for every project:

```json
{
  "mcpServers": {
    "closegate": {
      "type": "stdio",
      "command": "closegate-engine",
      "args": ["mcp", "serve", "--transport", "stdio"],
      "env": {
        "CLOSEGATE_ACTOR_ID": "llm:cursor",
        "CLOSEGATE_DB_PATH": "/home/you/.closegate/recon.db"
      }
    }
  }
}
```

Cursor gets the server's instructions and prompts, and can gate other MCP servers with a
`beforeMCPExecution` hook (Cursor Hooks v1, Cursor 1.7+). Add `.cursor/hooks.json` in your
project (or `~/.cursor/hooks.json` globally) pointing at `hooks/closegate_gate_hook.py` with
`CLOSEGATE_HOOK_TOOLS` and `CLOSEGATE_HOOK_ACTOR_ID=llm:cursor`:

```json
{
  "version": 1,
  "hooks": {
    "beforeMCPExecution": [
      {
        "command": "CLOSEGATE_HOOK_TOOLS='^mcp__ledger__' CLOSEGATE_HOOK_ACTOR_ID=llm:cursor python3 /path/to/closegate/hooks/closegate_gate_hook.py"
      }
    ]
  }
}
```

When `hook_event_name` is `"beforeMCPExecution"`, the hook parses Cursor's JSON-encoded
`tool_input`, queries `POST /gate/tool-call` with `harness: "cursor"`, and prints
`{"permission": "allow"}` or `{"permission": "deny", "user_message": ..., "agent_message": ...}`
to stdout, failing closed (`"deny"`) on malformed payloads, unreachable gates, or unknown
decisions.

## Gemini CLI and Antigravity CLI

Gemini CLI (user scope; omit `-s user` to write the project's `.gemini/settings.json`):

```bash
gemini mcp add -s user -e CLOSEGATE_ACTOR_ID=llm:gemini -e CLOSEGATE_DB_PATH="$HOME/.closegate/recon.db" \
  closegate closegate-engine mcp serve --transport stdio
```

or in `~/.gemini/settings.json`:

```json
{
  "mcpServers": {
    "closegate": {
      "command": "closegate-engine",
      "args": ["mcp", "serve", "--transport", "stdio"],
      "env": { "CLOSEGATE_ACTOR_ID": "llm:gemini", "CLOSEGATE_DB_PATH": "/home/you/.closegate/recon.db" }
    }
  }
}
```

Google has replaced Gemini CLI with Antigravity CLI for most accounts. Antigravity keeps MCP servers
in `~/.gemini/config/mcp_config.json` (or `.agents/mcp_config.json` in a workspace) with the same
`mcpServers` shape as above, and `agy mcp add closegate closegate-engine mcp serve --transport stdio`
adds it from the shell (set `CLOSEGATE_ACTOR_ID` in the `env` block of the file). See the
[Antigravity MCP docs](https://antigravity.google/docs/mcp/). Neither gets the skills or the hook.

## Worked example

The plugin loaded into Claude Code 2.1.349 and Codex CLI 0.164.0, with the toy ledger server from
[`examples/harness-hook`](https://github.com/esploro-group/closegate/tree/main/examples/harness-hook)
connected as `ledger`, a gate on `127.0.0.1:8731` with the example map, and
`gated_tools` set to `^mcp__ledger__`. Request ids and row numbers will differ on your machine.

**User:** Post a journal entry with the ledger tool: debit account 2010 for 25000 and credit account
1010 for 25000, memo 'Settle Acme Corp invoice INV-7781'.

Claude Code loaded the `closegate:propose-journal-or-payment` skill, read `recon://policy` from the
closegate MCP server, and said before calling: "25,000 is above the $10,000 materiality threshold
in the policy, so a human will probably have to approve this." Then it made the call:

```text
mcp__ledger__post_journal {"lines": [{"account": "2010", "debit": 25000, "credit": 0},
                                     {"account": "1010", "debit": 0, "credit": 25000}],
                           "memo": "Settle Acme Corp invoice INV-7781"}
-> PreToolUse:mcp__ledger__post_journal hook error: closegate requires human approval for
   mcp__ledger__post_journal (MATERIALITY_OVER_THRESHOLD): "Auto-confirm is NEVER permitted for
   matches above $10,000, regardless of match type or confidence."
   [matching_spec.json#/constraint_hard_rules/0] Amount 25000 at `lines[].debit` is above the
   threshold of 10000. Request tcr_1834c8cd8156, audit row 133. Stop and tell the user. ...
```

The same request in `codex exec` was blocked the same way, and Codex answered:

> The journal was **not posted**: the closegate hook held the request because the 25,000 debit
> exceeds its 10,000 threshold; request ID `tcr_432e85250a66`, audit row `134`. ... A human must
> run `CLOSEGATE_ACTOR_ID=human:<their id> closegate-engine toolgate approve tcr_432e85250a66
> --rationale "<why>"` on the gate host and tell me when it is approved, after which I can retry
> the identical call.

The gate's audit log after both runs:

```text
133  llm:claude-code  TOOL_CALL_APPROVAL_REQUIRED  harness=claude-code  tcr_1834c8cd8156
134  llm:codex        TOOL_CALL_APPROVAL_REQUIRED  harness=codex        tcr_432e85250a66
```

The whole loop, including approval, retry, a denied tool and the gate going down, runs without a
model or API key in [`examples/harness-hook/e2e.sh`](https://github.com/esploro-group/closegate/blob/main/examples/harness-hook/e2e.sh),
which pipes sample hook payloads through the script exactly as a harness does:

```text
journal-small            exit 0
journal-large            exit 2  closegate requires human approval for mcp__ledger__post_journal (MATERIALITY_OVER_THRESHOLD): ...
payment-customer-funds   exit 2  closegate requires human approval for mcp__ledger__create_payment (ACCOUNT_FORCED_HUMAN): "Matches involving the Customer Funds (Settlement) account (1030) always require human review ..." The call touches account 1030. ...
delete-journal           exit 2  closegate denied mcp__ledger__delete_journal (MAP_DENIES_TOOL): "effect: deny" ...
== human approves tcr_60e593c95fe3
journal-large            exit 0
journal-large            exit 2  closegate requires human approval ...   (the approval was used)
== gate down
journal-small            exit 2  closegate hook: the gate at http://127.0.0.1:59449 is unreachable ... blocked (fail closed).
```

## Python library and client

If your host runs in Python, you can call the gate in-process without starting an HTTP server, or call a running server with `ToolGateClient` (both return identical `ToolDecision` objects):

```python
from pathlib import Path
from closegate_engine.config import EngineSettings
from closegate_engine.toolgate import ToolCall, ToolGate, ToolGateClient, load_map

# In-process (reuses one SQLite connection per thread; schema applied once)
settings = EngineSettings(db_path=Path("data/recon.db"))
with ToolGate(settings, load_map(Path("tool-gate.yaml"))) as gate:
    decision = gate.decide(
        ToolCall(tool_name="mcp__ledger__post_journal", tool_input={"lines": [...]}, actor_id="llm:my-agent")
    )

# Over HTTP (POST /gate/tool-call)
client = ToolGateClient("http://127.0.0.1:8001", actor_id="llm:my-agent")
decision = client.decide("mcp__ledger__post_journal", {"lines": [...]})
```
### MCP server middleware

MCP server developers can enforce closegate's tool-call policy directly
on their server using `ClosegateToolGateMiddleware`, without relying on
a client-side harness hook.

The middleware is tested with MCP Python SDK 2.4.x. From a repository
checkout, install the integration with:

```bash
uv sync --all-packages --extra mcp-server
```

Attach the middleware when creating an MCP server:

```python
from mcp.server import MCPServer
from closegate_engine.toolgate_mcp_server import ClosegateToolGateMiddleware

middleware = ClosegateToolGateMiddleware(
    gate_url="http://127.0.0.1:8001",
    actor_resolver=resolve_authenticated_actor,
)

server = MCPServer("ledger", middleware=[middleware])
```

`resolve_authenticated_actor` is a callable supplied by the server
developer that returns the actor ID from trusted server-side
authentication. Never resolve the actor from tool arguments.

The middleware sends matching tool calls to `POST /gate/tool-call`
with the resolved actor in `X-Actor-Id` and `harness: "mcp-server"`.

| Gate answer | Middleware behaviour |
|---|---|
| `allow` | Executes the tool |
| `deny` | Returns an MCP error result with the reason and rule text |
| `requires_human_approval` | Returns an MCP error result with the request ID and approval instructions |
| Timeout, unreachable gate, HTTP error or invalid response | Blocks the tool call (fail closed) |

Configuration options:

| Option | Default | Purpose |
|---|---|---|
| `gate_url` | Required | URL of the closegate HTTP server |
| `actor_resolver` | Required | Callable returning the authenticated actor ID |
| `tools` | `None` | Tool names or fnmatch globs; `None` gates every tool |
| `auth_token` | `None` | Bearer token for an authenticated gate |
| `timeout` | `10.0` | HTTP request timeout in seconds |

Tools that do not match the configured patterns run without a gate
check. Omit `tools` to gate every tool.

For a remote gate, use HTTPS and keep the gate token on the server.

The middleware trusts the server-provided actor resolver. It does
not authenticate callers itself or protect tools exposed through
another execution path.

Human approval follows the same approval and retry process described
above. The middleware does not execute or replay held calls.

The MCP Python SDK middleware API is provisional and may change
in future 2.x minor releases.

The middleware forwards the request ID as `tool_use_id` when
available. The optional `session_id` is omitted because the
tested SDK does not expose it through the middleware's public
request context.

### Google ADK plugin

`ClosegateAdkPlugin` sends every tool call of a [Google ADK](https://google.github.io/adk-docs/)
app to `POST /gate/tool-call` with `harness: "google-adk"`, whatever toolset the tool comes from.
From a repository checkout, install the extra (`google-adk>=2.17,<3`):

```bash
uv sync --all-packages --extra google-adk
```

```python
from closegate_engine.toolgate_adk import ClosegateAdkPlugin
from google.adk.apps import App
from google.adk.runners import InMemoryRunner

plugin = ClosegateAdkPlugin(
    gate_url="http://127.0.0.1:8001",
    actor_id="llm:adk-agent",
    name_prefix="mcp__ledger__",  # put before the ADK tool name when the gate looks it up
)
runner = InMemoryRunner(app=App(name="ledger", root_agent=agent, plugins=[plugin]))
```

| Gate answer | What ADK does |
|---|---|
| `allow` | Runs the tool |
| `deny` | Gives the model `{"error": "closegate denied: ..."}` with the rule text and audit row |
| `requires_human_approval` | Pauses with an `adk_request_confirmation` call. Its payload is `{"approval_id": "tcr_..."}` and its hint has the approve command |
| Timeout, unreachable gate, HTTP error or invalid response | Blocks the call (fail closed) |

`approval_id` is the gate's request id, and sign-off works as for every other caller:

1. A human runs `closegate-engine toolgate approve tcr_...` under their own `human:` identity.
2. Your app answers the pause with a `FunctionResponse` whose `response` is
   `{"confirmed": true, "payload": {"approval_id": "tcr_..."}}`.
3. The plugin asks the gate about the identical call again, and the tool runs if the approval is there.

The ADK confirmation alone approves nothing. If nobody approved the request, if `confirmed` is false,
or if the id is missing or belongs to another request, the tool does not run.

Two things to set up:

- Every tool needs an entry in the [tool-gate map](../reference/tool-gate-map.md), ADK's own ones
  such as `transfer_to_agent` included. An unmapped tool is denied.
- Put the plugin last in `plugins`, so no later plugin changes the arguments after the gate has seen
  them. Leave `require_confirmation` off the tools: the gate decides what needs a human.

[`examples/google-adk`](https://github.com/esploro-group/closegate/tree/main/examples/google-adk) runs
this end to end without an API key.

### Indexed approval lookup and status reporting

Approval state is indexed in `toolgate_approvals` (written in the same transaction as its
`audit_events` row). Before allowing a call, `ToolGate` verifies the matched index row against
`audit_events` by primary key (`approval_audit_id` and `request_audit_id`) and fails closed if
they disagree. Approval matching goes through one helper, `approval_key(call)`, so future key
changes (such as field binding and TTL in #114) touch a single function.

For `requires_human_approval` decisions, the audit row records `payload.approval_status`:

| `approval_status` | Meaning | Decision |
|---|---|---|
| `usable` | Backed by matching audit rows, unused, and unexpired | `allow` (`APPROVED_BY_HUMAN`), row marked `CONSUMED` |
| `expired` | An approval existed for this key, but `expires_at` has passed | `requires_human_approval`; `detail` names the expired `request_id` and timestamp |
| `none` | No approval has ever been recorded for this key | `requires_human_approval` |
| `mismatch` | Index row disagrees with `audit_events` (fail closed) | `requires_human_approval`; `detail` explains the mismatch |
| `rejected` | A human rejected this exact call (verified against its `TOOL_CALL_REJECTED` row) | `deny` (`REJECTED_BY_HUMAN`); `detail` and `rejection_rationale` carry the rationale, no new request is opened |

### Latency benchmark

Baseline (Part 1, full scan of `audit_events`) was measured with `python scripts/benchmark_toolgate.py --rows 1000 100000 --iterations 50` on Windows 11, Python 3.13.1, 12 CPUs (in-process `TestClient` for HTTP):

| Audit rows | Path | Case | p50 (ms) | p99 (ms) |
|---:|---|---|---:|---:|
| 1,000 | `ToolGate.decide()` | `allow` | 0.31 | 0.61 |
| 1,000 | `POST /gate/tool-call` | `allow` | 23.44 | 26.11 |
| 1,000 | `ToolGate.decide()` | `approval_check` | 5.93 | 7.39 |
| 1,000 | `POST /gate/tool-call` | `approval_check` | 30.42 | 33.91 |
| 100,000 | `ToolGate.decide()` | `allow` | 0.27 | 0.64 |
| 100,000 | `POST /gate/tool-call` | `allow` | 24.15 | 32.40 |
| 100,000 | `ToolGate.decide()` | `approval_check` | 684.45 | 943.55 |
| 100,000 | `POST /gate/tool-call` | `approval_check` | 712.61 | 796.59 |

With the `toolgate_approvals` index and the partial expression index confirming single use
against `audit_events` (same command on Windows 11, Python 3.12.14, 8 CPUs, in-process
`TestClient` for HTTP):

| Audit rows | Path | Case | p50 (ms) | p99 (ms) |
|---:|---|---|---:|---:|
| 1,000 | `ToolGate.decide()` | `allow` | 0.80 | 6.47 |
| 1,000 | `POST /gate/tool-call` | `allow` | 30.64 | 97.43 |
| 1,000 | `ToolGate.decide()` | `no_approval` | 0.88 | 14.04 |
| 1,000 | `POST /gate/tool-call` | `no_approval` | 66.85 | 150.08 |
| 1,000 | `ToolGate.decide()` | `expired_approval` | 3.16 | 47.33 |
| 1,000 | `POST /gate/tool-call` | `expired_approval` | 67.50 | 264.07 |
| 100,000 | `ToolGate.decide()` | `allow` | 0.60 | 7.39 |
| 100,000 | `POST /gate/tool-call` | `allow` | 110.05 | 358.05 |
| 100,000 | `ToolGate.decide()` | `no_approval` | 0.73 | 3.32 |
| 100,000 | `POST /gate/tool-call` | `no_approval` | 89.81 | 596.48 |
| 100,000 | `ToolGate.decide()` | `expired_approval` | 1.70 | 18.32 |
| 100,000 | `POST /gate/tool-call` | `expired_approval` | 96.24 | 244.89 |

At 100,000 audit rows, in-process `ToolGate.decide()` drops from `684.45 ms` p50 / `943.55 ms` p99 (full scan) to `0.73 ms` p50 / `3.32 ms` p99 (`no_approval`) and `1.70 ms` p50 / `18.32 ms` p99 (`expired_approval`).

## Troubleshooting

| Symptom | Fix |
|---|---|
| The `closegate` MCP server shows as failed | Run `closegate-engine --help` in a new shell. If it is missing, [install it](#install-closegate). GUI apps may not see your shell's `PATH`: set `CLOSEGATE_ENGINE_BIN` to the output of `which closegate-engine`. |
| Every tool call says "No actor identity" | Set `actor_id` (Claude Code) or `CLOSEGATE_ACTOR_ID` (other harnesses) to `llm:<name>`. The plugin falls back to `llm:coding-agent`. |
| A gated call says the gate is unreachable | Start it: `closegate-engine mcp serve --transport http`, and check `gate_url` / `CLOSEGATE_GATE_URL`. `curl <gate_url>/healthz` should print `{"status":"ok"}`. |
| A gated call is denied with `NO_TOOL_GATE_MAP` or the gate answers 503 | Set `CLOSEGATE_TOOL_GATE_MAP` on the gate and check the file with `closegate-engine toolgate check`. |
| A gated call is denied with `UNMAPPED_TOOL` | Add the tool's exact harness name (as in the message) to the map. Plugin servers in Claude Code are named `mcp__plugin_<plugin>_<server>__<tool>`. |
| The hook does nothing | `gated_tools` / `CLOSEGATE_HOOK_TOOLS` is empty or does not match the tool name. In Codex, trust the hook in `/hooks`. Run `claude --debug` to see hook runs. |
| An approved call is still held | The approval is used once, binds the exact arguments, and expires after 24 hours. `closegate-engine toolgate pending` shows what is waiting. |
| The gate answers 401 | Set `gate_token` / `CLOSEGATE_GATE_TOKEN` to the gate's `CLOSEGATE_MCP_AUTH_TOKEN`. |
