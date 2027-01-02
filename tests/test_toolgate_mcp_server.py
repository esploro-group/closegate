import io
import json
import urllib.error
from email.message import Message
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("mcp")

from closegate_engine.toolgate import ToolDecision, ToolGateClient, ToolGateError
from closegate_engine.toolgate_mcp_server import ClosegateToolGateMiddleware
from mcp.client import Client
from mcp.server import MCPServer

URL = "http://127.0.0.1:1"
ACTOR = "llm:script"


@pytest.mark.anyio
async def test_allow():
    runs = []

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    decision = ToolDecision(
        "allow",
        "reason",
        "check amount",
        "policy.yml",
        audit_id=42,
    )

    with patch.object(ToolGateClient, "decide", return_value=decision):
        async with Client(server) as client:
            result = await client.call_tool("create_payment", {"amount": 10})

    assert not result.is_error
    assert runs == [10]


@pytest.mark.anyio
async def test_deny():
    runs = []

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    decision = ToolDecision(
        "deny",
        "MAP_DENIES_TOOL",
        "Payment is prohibited",
        "policy.yml",
        audit_id=42,
    )

    with patch.object(ToolGateClient, "decide", return_value=decision):
        async with Client(server) as client:
            result = await client.call_tool("create_payment", {"amount": 10})

    assert result.is_error
    assert not runs
    assert "MAP_DENIES_TOOL" in result.content[0].text
    assert "Payment is prohibited" in result.content[0].text


@pytest.mark.anyio
async def test_requires_human_approval():
    runs = []

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    decision = ToolDecision(
        "requires_human_approval",
        "MATERIALITY_OVER_THRESHOLD",
        "Human approval required for large payments",
        "policy.yml",
        audit_id=42,
        request_id="req1",
    )

    with patch.object(ToolGateClient, "decide", return_value=decision):
        async with Client(server) as client:
            result = await client.call_tool("create_payment", {"amount": 25000})

    assert result.is_error
    assert not runs

    text = result.content[0].text

    assert "req1" in text
    assert "toolgate approve req1" in text
    assert "MATERIALITY_OVER_THRESHOLD" in text
    assert "Human approval required for large payments" in text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("Gate request timed out"),
        ToolGateError("Gate unreachable"),
    ],
)
async def test_gate_unavailable(error, caplog):
    runs = []

    caplog.set_level(
        "WARNING",
        logger="closegate_engine.toolgate_mcp_server",
    )

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    with patch.object(ToolGateClient, "decide", side_effect=error):
        async with Client(server) as client:
            result = await client.call_tool("create_payment", {"amount": 10})

    assert result.is_error
    assert not runs
    assert result.content[0].text == ("Closegate authorization failed. Tool blocked.")

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "closegate_engine.toolgate_mcp_server" and record.levelname == "WARNING"
    ]

    assert messages == [f"closegate gate check failed for create_payment: {type(error).__name__}"]


@pytest.mark.anyio
async def test_actor_spoofing():
    runs = []

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int, actor_id: str) -> str:
        runs.append(amount)
        return "created"

    def check_actor(client, name, args, **kwargs):
        assert client.actor_id == ACTOR
        assert args["actor_id"] == "human:cfo"
        assert name == "create_payment"
        assert kwargs["harness"] == "mcp-server"

        return ToolDecision(
            "deny",
            "MAP_DENIES_TOOL",
            "Payment is prohibited",
            "policy.yml",
        )

    with patch.object(ToolGateClient, "decide", check_actor):
        async with Client(server) as client:
            result = await client.call_tool(
                "create_payment",
                {
                    "amount": 25000,
                    "actor_id": "human:cfo",
                },
            )

    assert result.is_error
    assert not runs
    assert "MAP_DENIES_TOOL" in result.content[0].text


@pytest.mark.anyio
async def test_tool_filtering():
    runs = []

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
        tools=["create_*"],
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append("payment")
        return "created"

    @server.tool()
    def list_accounts() -> str:
        runs.append("accounts")
        return "listed"

    decision = ToolDecision(
        "deny",
        "MAP_DENIES_TOOL",
        "Payment is prohibited",
        "policy.yml",
    )

    with patch.object(ToolGateClient, "decide", return_value=decision) as gate:
        async with Client(server) as client:
            selected = await client.call_tool("create_payment", {"amount": 10})
            unselected = await client.call_tool("list_accounts", {})

    assert selected.is_error
    assert not unselected.is_error
    assert runs == ["accounts"]
    assert gate.call_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "decision",
    [
        ToolDecision(
            "unexpected",
            "reason",
            "rule",
            "policy.yml",
        ),
        ToolDecision(
            "allow",
            None,
            "rule",
            "policy.yml",
        ),
        ToolDecision(
            "requires_human_approval",
            "reason",
            "rule",
            "policy.yml",
            request_id=None,
        ),
    ],
)
async def test_invalid_response(decision):
    runs = []

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    with patch.object(ToolGateClient, "decide", return_value=decision):
        async with Client(server) as client:
            result = await client.call_tool("create_payment", {"amount": 10})

    assert result.is_error
    assert not runs


@pytest.mark.anyio
async def test_http_500(monkeypatch):
    runs = []

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    def fail_urlopen(req, timeout=10.0):
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            Message(),
            io.BytesIO(b'{"error": "server failure"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)

    async with Client(server) as client:
        result = await client.call_tool("create_payment", {"amount": 10})

    assert result.is_error
    assert not runs
    assert "Tool blocked" in result.content[0].text


@pytest.mark.anyio
async def test_http_request(monkeypatch):
    runs = []
    captured = {}

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
        auth_token="test-token",
        timeout=5.0,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    def fake_urlopen(req, timeout=10.0):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["headers"] = {key.lower(): value for key, value in req.header_items()}
        captured["body"] = json.loads(req.data)
        captured["timeout"] = timeout

        response = MagicMock()
        response.read.return_value = json.dumps(
            {
                "decision": "allow",
                "reason": "READ_ONLY_TOOL",
                "rule_text": "effect: read",
                "rule_source": "policy.yml",
            }
        ).encode("utf-8")

        response.__enter__.return_value = response
        return response

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    async with Client(server) as client:
        result = await client.call_tool("create_payment", {"amount": 10})

    assert not result.is_error
    assert runs == [10]

    assert captured["url"] == f"{URL}/gate/tool-call"
    assert captured["method"] == "POST"
    assert captured["headers"]["x-actor-id"] == ACTOR
    assert captured["headers"]["content-type"] == "application/json"

    assert captured["body"]["tool_name"] == "create_payment"
    assert captured["body"]["tool_input"] == {"amount": 10}
    assert captured["body"]["harness"] == "mcp-server"
    assert captured["headers"]["authorization"] == "Bearer test-token"
    assert captured["timeout"] == 5.0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    ["timeout", "unreachable", "invalid_json"],
)
async def test_http_failure(monkeypatch, failure):
    runs = []

    middleware = ClosegateToolGateMiddleware(
        gate_url=URL,
        actor_resolver=lambda: ACTOR,
    )

    server = MCPServer("test-server", middleware=[middleware])

    @server.tool()
    def create_payment(amount: int) -> str:
        runs.append(amount)
        return "created"

    def fake_urlopen(req, timeout=10.0):
        if failure == "timeout":
            raise TimeoutError("Request timed out")

        if failure == "unreachable":
            raise urllib.error.URLError("Connection refused")

        response = MagicMock()
        response.read.return_value = b"invalid json"
        response.__enter__.return_value = response
        return response

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    async with Client(server) as client:
        result = await client.call_tool("create_payment", {"amount": 10})

    assert result.is_error
    assert not runs
    assert "Tool blocked" in result.content[0].text
