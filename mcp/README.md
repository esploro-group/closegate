# closegate MCP server: install and connect

`closegate-engine` is a [Model Context Protocol](https://modelcontextprotocol.io) server.
It exposes 19 finance tools, 4 prompts and 20 JSON resources (12 static, 8 templates), and every write goes
through the closegate policy gate (segregation of duties, materiality, HITL, append-only
audit log). It speaks **stdio** (desktop and IDE clients) and **streamable HTTP**
(`/mcp`, for services and remote agents).

Every snippet below was run against this repository. You need
[`uv`](https://docs.astral.sh/uv/getting-started/installation/) (for `uvx`) and Python 3.12+.

> **Install source.** Until `closegate-engine` 0.1.1 and its `closegate-policy`
> dependency are on PyPI, install from GitHub with
> `uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine`.
> After that release, the shorter `uvx closegate-engine` works in every snippet.

## Identity and data

| Variable | Required | What it does |
|---|---|---|
| `CLOSEGATE_ACTOR_ID` | yes | Who this connection acts as: `human:<id>`, `llm:<id>` or `engine:<id>`. Used for SoD checks and audit attribution. Tools never take an actor id, so a model cannot claim to be someone else. |
| `CLOSEGATE_DB_PATH` | recommended | SQLite book of record. If the file does not exist, the server creates it on first start, loads the bundled demo data (83 GL + 70 SL entries) and runs one recon pass as `engine:v1`, so there are proposed matches to review. Use an absolute path: desktop clients start servers from an arbitrary working directory. |
| `CLOSEGATE_SEED_DIR` | no | Your own `matching_spec.json` + GL/SL files. Defaults to `./seed`, else the bundled demo data. |
| `CLOSEGATE_MCP_AUTO_SEED` | no | `false` to never create a database on start. |

## Claude Code

```sh
claude mcp add closegate \
  -e CLOSEGATE_ACTOR_ID=human:you \
  -e CLOSEGATE_DB_PATH="$HOME/.closegate/recon.db" \
  -- uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" \
     closegate-engine mcp serve --transport stdio
```

Add `-s project` to write it to a shared `.mcp.json`. Then try the prompts as slash
commands, for example `/mcp__closegate__close_reconciliation`.

## Claude Desktop

Settings → Developer → Edit Config (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "closegate": {
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine",
        "closegate-engine", "mcp", "serve", "--transport", "stdio"
      ],
      "env": {
        "CLOSEGATE_ACTOR_ID": "human:you",
        "CLOSEGATE_DB_PATH": "/Users/you/.closegate/recon.db"
      }
    }
  }
}
```

If Claude Desktop cannot find `uvx`, use its absolute path (`which uvx`).

## Cursor

`~/.cursor/mcp.json` (all projects) or `.cursor/mcp.json` (one project). It uses the
same `mcpServers` block as Claude Desktop above.

## VS Code (GitHub Copilot agent mode)

`.vscode/mcp.json`:

```json
{
  "servers": {
    "closegate": {
      "type": "stdio",
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine",
        "closegate-engine", "mcp", "serve", "--transport", "stdio"
      ],
      "env": {
        "CLOSEGATE_ACTOR_ID": "human:you",
        "CLOSEGATE_DB_PATH": "${userHome}/.closegate/recon.db"
      }
    }
  }
}
```

## Smithery

[`smithery.yaml`](smithery.yaml) is the Smithery project config (stdio, with an actor id
and database path as config). closegate is **not listed on Smithery yet**. Once it is,
the install is `npx -y @smithery/cli install closegate-engine --client claude`.

## Streamable HTTP (services, remote agents, the bundled agent)

```sh
export CLOSEGATE_MCP_AUTH_TOKEN="$(openssl rand -hex 32)"   # optional but recommended
closegate-engine mcp serve --transport http --host 127.0.0.1 --port 8001
# endpoint: http://127.0.0.1:8001/mcp   probe: /healthz
```

Each request carries `X-Actor-Id: human:alice` (identity) and, when the token is set,
`Authorization: Bearer $CLOSEGATE_MCP_AUTH_TOKEN`. The token authenticates the *calling
service*; that service asserts the actor. Without a token the transport trusts its
network: keep it on loopback or behind an authenticating proxy (the server logs a warning
when it listens on a non-loopback address without one). Requests from hosts other than
localhost need `CLOSEGATE_MCP_ALLOWED_HOSTS` (DNS-rebinding protection).

```sh
claude mcp add --transport http closegate http://127.0.0.1:8001/mcp \
  -H "X-Actor-Id: human:you" -H "Authorization: Bearer $CLOSEGATE_MCP_AUTH_TOKEN"
```

## Docker

```sh
docker build -t closegate-engine -f deploy/Dockerfile --target engine .
docker run --rm -i -v "$HOME/.closegate:/data" -e CLOSEGATE_ACTOR_ID=human:you \
  closegate-engine closegate-engine mcp serve --transport stdio
```

Prebuilt images are published to `ghcr.io/esploro-group/closegate-engine` by the release
workflow from the first tagged release onward. None have been published yet.

## Check it works

```sh
closegate-engine mcp inspect     # tools with tier + hints, prompts, resources
npx @modelcontextprotocol/inspector uvx --from "git+https://github.com/esploro-group/closegate#subdirectory=packages/closegate_engine" closegate-engine mcp serve --transport stdio
```

`tests/test_mcp_server_quality.py::test_stdio_server_launches_from_an_empty_directory`
spawns the real CLI over stdio from an empty directory, the way the clients above do.

## What the server exposes

See the [MCP server reference](../documentation/reference/mcp-server.md) for the tool
list with tiers and annotations, the prompts, the resources and the error contract.

## Registry manifests

| File | Target | Status |
|---|---|---|
| [`server.json`](server.json) | [Official MCP registry](https://registry.modelcontextprotocol.io) (schema `2025-12-11`) | Not published. Name `io.github.esploro-group/closegate-engine`. |
| [`smithery.yaml`](smithery.yaml) | [Smithery](https://smithery.ai) | Not listed. |

Publishing checklist:

- [ ] `closegate-policy` and `closegate-engine` are on PyPI at the version in `server.json`.
      The registry checks for the `mcp-name:` marker in the PyPI README
      (`packages/closegate_engine/README.md`).
- [ ] `ghcr.io/esploro-group/closegate-engine:<version>` is public. The registry checks the
      `io.modelcontextprotocol.server.name` label (set in `deploy/Dockerfile`).
- [ ] `mcp-publisher login github` as a member of `esploro-group`, then
      `mcp-publisher publish mcp/server.json`. See the
      [publishing playbook](../documentation/about/pypi-publishing.md#moving-from-neul-labs-to-esploro-group).
- [ ] `pytest tests/test_mcp_registry_manifest.py`: tool list and tiers match the runtime.
