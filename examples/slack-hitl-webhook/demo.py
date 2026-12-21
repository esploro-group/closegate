"""End-to-end HITL demo: agent refused -> Slack notified -> human approves.

Everything here goes through the real closegate MCP server (stdio) and
the engine's own outbox + notifier code. Two identities take part, each
bound by the transport (``CLOSEGATE_ACTOR_ID``), never by a tool argument:

1. ``llm:recon-agent`` tries ``confirm_match`` on a match that the policy
   always routes to a human. closegate answers ``requires_human_approval``
   with the verbatim rule text. The agent then calls ``escalate_match``
   to ``human:controller``; that writes a ``MATCH_ESCALATED`` audit event
   and an ``escalation.notify`` outbox row in one transaction.
2. The outbox worker (``OutboxWorker`` + ``NotifierDispatcher``) drains the
   row and posts a Block Kit card to the Slack Incoming Webhook in
   ``SLACK_WEBHOOK_URL`` via ``SlackWebhookNotifier``.
3. ``human:controller`` connects as themselves, sees the escalation in
   ``list_pending_escalations``, confirms the match with a rationale and
   resolves the escalation. The agent cannot do either step: the gate and
   the escalation SoD checks are keyed to the caller's identity.
4. The audit trail for the match is printed.

Note: closegate's gate does not enqueue an ``approval.notify`` row by
itself when it returns ``requires_human_approval``; the outbound
notification in this flow comes from the agent's escalation.

Run from the repo root (no extra dependencies)::

    SLACK_WEBHOOK_URL=https://hooks.slack.com/services/... \\
        uv run python examples/slack-hitl-webhook/demo.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from closegate_engine.notifiers import NotifierDispatcher
from closegate_engine.workers.outbox import OutboxWorker
from mcp.client.stdio import stdio_client

from mcp import ClientSession, StdioServerParameters

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "_shared"))

from closegate_local import (  # noqa: E402
    find_forced_human_match,
    prepare_demo_db,
    server_command,
    server_env,
)
from webhook_notifier import SlackWebhookNotifier  # noqa: E402

AGENT = "llm:recon-agent"
CONTROLLER = "human:controller"
WEB_BASE_URL = os.environ.get("CLOSEGATE_WEB_BASE_URL", "http://localhost:3000")


@dataclass
class DemoResult:
    match_id: str
    agent_refusal: dict
    escalation: dict
    outbox_counts: dict
    agent_resolve_attempt: dict
    controller_confirm: dict
    controller_resolve: dict
    audit: list[dict] = field(default_factory=list)


async def call(actor_id: str, db_path: Path, tool: str, args: dict) -> dict:
    """Open an MCP session as `actor_id`, call one tool, return its JSON."""
    command, cmd_args = server_command()
    params = StdioServerParameters(
        command=command, args=cmd_args, env=server_env(actor_id, db_path)
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool(tool, args)
    text = result.content[0].text
    try:
        return json.loads(text)
    except json.JSONDecodeError:  # tool raised; the SDK returns the message as text
        return {"error": text}


async def run_demo(db_path: Path) -> DemoResult:
    match = find_forced_human_match(db_path)
    match_id = match["id"]
    print(
        f"[setup] match {match_id} on account {match['account_code']} "
        f"(${float(match['amount_usd']):,.2f})"
    )

    # 1. The agent tries to confirm; the gate routes it to a human.
    refusal = await call(
        AGENT,
        db_path,
        "confirm_match",
        {"match_id": match_id, "rationale": "amounts and dates agree"},
    )
    pv = refusal["policy_violation"]
    held = refusal.get("requires_human_approval")
    print(f"[agent] confirm_match -> requires_human_approval={held}")
    print(f"        reason={pv['reason']} rule_source={pv['rule_source']}")
    print(f"        rule_text: {pv['rule_text']}")

    escalation = await call(
        AGENT,
        db_path,
        "escalate_match",
        {
            "match_id": match_id,
            "escalated_to": CONTROLLER,
            "reason": f"closegate requires human review: {pv['rule_text']}",
        },
    )
    print(f"[agent] escalate_match -> {escalation['status']} ({escalation['escalation_id']})")

    # 2. Drain the outbox -> Slack webhook.
    worker = OutboxWorker(
        db_path=db_path,
        dispatcher=NotifierDispatcher([SlackWebhookNotifier(web_base_url=WEB_BASE_URL)]),
        max_attempts=3,
    )
    counts = worker.drain()
    print(f"[outbox] drained: {counts}")

    # The agent cannot resolve an escalation addressed to someone else.
    agent_resolve = await call(
        AGENT,
        db_path,
        "resolve_escalation",
        {"escalation_id": escalation["escalation_id"], "resolution": "RESOLVED_CONFIRM"},
    )
    print(f"[agent] resolve_escalation -> {agent_resolve.get('error')}")

    # 3. The controller acts under their own identity.
    pending = await call(
        CONTROLLER, db_path, "list_pending_escalations", {"escalated_to": CONTROLLER}
    )
    assert any(i["id"] == escalation["escalation_id"] for i in pending["items"]), pending
    print(f"[human] {pending['total']} escalation(s) waiting for {CONTROLLER}")

    confirm = await call(
        CONTROLLER,
        db_path,
        "confirm_match",
        {
            "match_id": match_id,
            "rationale": "Checked bank statement line and settlement report; amounts agree.",
        },
    )
    print(f"[human] confirm_match -> {confirm.get('state') or confirm}")

    resolve = await call(
        CONTROLLER,
        db_path,
        "resolve_escalation",
        {"escalation_id": escalation["escalation_id"], "resolution": "RESOLVED_CONFIRM"},
    )
    print(f"[human] resolve_escalation -> {resolve.get('status') or resolve}")

    # 4. Audit trail for the match (read-only query).
    audit = await call(CONTROLLER, db_path, "query_audit", {"match_id": match_id, "limit": 50})
    print("[audit]")
    for item in reversed(audit["items"]):  # oldest first
        print(f"        {item['ts']}  {item['actor_id']:<18} {item['event_type']}")

    return DemoResult(
        match_id, refusal, escalation, counts, agent_resolve, confirm, resolve, audit["items"]
    )


def main() -> int:
    if not os.environ.get("SLACK_WEBHOOK_URL"):
        print(
            "SLACK_WEBHOOK_URL is not set; the outbox row will fail and be retried.",
            file=sys.stderr,
        )
    db_path = prepare_demo_db(Path(tempfile.mkdtemp(prefix="closegate-hitl-")) / "recon.db")
    asyncio.run(run_demo(db_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
