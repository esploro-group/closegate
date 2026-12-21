"""A toy general-ledger MCP server, the "third-party" server the closegate hook gates.

It does what an ERP's MCP server might: list accounts, post a journal, create a
payment. It has no policy of its own; that is the point. Run it over stdio:

    uv run python examples/harness-hook/toy_ledger.py

Postings are kept in memory and lost when the server stops.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from mcp.server.mcpserver import MCPServer

app = MCPServer("ledger")
_ACCOUNTS = {
    "1010": "Operating Cash",
    "1030": "Customer Funds (Settlement)",
    "2010": "Accounts Payable",
    "6100": "Office Expenses",
}
_JOURNALS: list[dict[str, Any]] = []


@app.tool()
def list_accounts() -> dict[str, str]:
    """List the chart of accounts."""
    return _ACCOUNTS


@app.tool()
def post_journal(lines: list[dict[str, Any]], memo: str) -> dict[str, Any]:
    """Post a balanced journal entry. Each line has account, debit and credit."""
    debit = sum(Decimal(str(line.get("debit", 0))) for line in lines)
    credit = sum(Decimal(str(line.get("credit", 0))) for line in lines)
    if debit != credit:
        return {"error": f"unbalanced: debits {debit} != credits {credit}"}
    journal_id = f"JE-{len(_JOURNALS) + 1:04d}"
    _JOURNALS.append({"id": journal_id, "lines": lines, "memo": memo})
    return {"journal_id": journal_id, "posted": True, "total": str(debit)}


@app.tool()
def create_payment(vendor: str, amount: float, currency: str, from_account: str) -> dict[str, Any]:
    """Create a vendor payment from a cash account."""
    return {"payment_id": f"PAY-{vendor[:4].upper()}-1", "amount": str(amount), "status": "sent"}


if __name__ == "__main__":
    app.run(transport="stdio")
