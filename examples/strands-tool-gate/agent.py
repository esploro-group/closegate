"""Minimal Strands Agents example wired to closegate's POST /gate/tool-call."""

from __future__ import annotations

import os

from closegate_strands import ClosegateToolGate
from strands import Agent, tool


@tool
def post_journal(account: str, amount: float, memo: str = "") -> str:
    """Post a journal entry to the ledger."""
    return f"posted {amount} to {account} ({memo})"


@tool
def create_payment(account: str, amount: float, payee: str = "") -> str:
    """Create a payment instruction."""
    return f"paid {amount} from {account} to {payee}"


@tool
def health_check() -> str:
    """Read-only local check outside the gated tool set."""
    return "ok"


def main() -> None:
    gate = ClosegateToolGate(
        gate_url=os.environ.get("CLOSEGATE_GATE_URL", "http://127.0.0.1:8001"),
        actor_id=os.environ.get("CLOSEGATE_ACTOR_ID", "llm:strands-agent"),
        token=os.environ.get("CLOSEGATE_GATE_TOKEN"),
        tools=["post_journal", "create_payment"],
        name_prefix="mcp__ledger__",
    )
    agent = Agent(
        tools=[post_journal, create_payment, health_check],
        interventions=[gate],
    )
    print(agent("Post a $100 journal entry to account 5000."))


if __name__ == "__main__":
    main()
