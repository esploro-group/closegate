"""Operator CLI for the agent service.

Phase 0: doctor
Phase 3: serve, session new, chat, approvals list
Phase 6: eval (subcommands)
"""

from __future__ import annotations

import httpx
import typer
from rich.console import Console
from rich.table import Table

from closegate_agent.config import AnthropicSettings, load_agent_settings
from closegate_agent.store import db as dbmod

app = typer.Typer(
    name="closegate-agent",
    help="Operator CLI for the natural-language interaction service.",
    no_args_is_help=True,
)
session_app = typer.Typer(name="session", help="Session lifecycle.", no_args_is_help=True)
approvals_app = typer.Typer(
    name="approvals", help="Pending-approval inspection.", no_args_is_help=True
)
app.add_typer(session_app, name="session")
app.add_typer(approvals_app, name="approvals")

console = Console()


def _api_base(port: int | None = None) -> str:
    settings = load_agent_settings()
    return f"http://127.0.0.1:{port or settings.port}"


@app.command()
def doctor() -> None:
    """Pre-flight: ANTHROPIC_API_KEY set, agent.db schema applied, engine MCP reachable."""
    settings = load_agent_settings()
    anth = AnthropicSettings()
    failed: list[str] = []

    key = anth.anthropic_api_key
    if "..." in key:
        message = "ANTHROPIC_API_KEY is still the placeholder from .env.example"
        failed.append(message)
        console.print(f"[red]✗[/red] {message} — set a real key in .env")
    elif key:
        masked = (key[:8] if len(key) > 8 else "") + "…"
        console.print(f"[green]✓[/green] ANTHROPIC_API_KEY set ({masked})")
    else:
        failed.append("ANTHROPIC_API_KEY missing")
        console.print("[red]✗[/red] ANTHROPIC_API_KEY missing — set in .env")

    try:
        cx = dbmod.connect(settings.db_path)
        dbmod.apply_schema(cx)
        tables = {r[0] for r in cx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"sessions", "chat_messages", "agent_traces", "pending_approvals"}
        missing = required - tables
        if missing:
            failed.append(f"agent.db missing tables: {missing}")
            console.print(f"[red]✗[/red] agent.db missing tables: {missing}")
        else:
            console.print(f"[green]✓[/green] agent.db schema applied at {settings.db_path}")
        cx.close()
    except Exception as exc:
        failed.append(f"agent.db: {exc}")
        console.print(f"[red]✗[/red] agent.db: {exc}")

    try:
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(settings.engine_mcp_url)
        if resp.status_code < 500:
            console.print(
                f"[green]✓[/green] engine MCP reachable at {settings.engine_mcp_url} "
                f"(HTTP {resp.status_code})"
            )
        else:
            console.print(
                f"[yellow]![/yellow] engine MCP responded {resp.status_code} at "
                f"{settings.engine_mcp_url}"
            )
    except Exception as exc:
        console.print(
            f"[yellow]![/yellow] engine MCP not reachable at {settings.engine_mcp_url}: "
            f"{exc.__class__.__name__}. Start it via `closegate-engine mcp serve`."
        )

    # Skill renders cleanly?
    try:
        from closegate_engine.config import load_matching_spec
        from closegate_engine.config import load_settings as eng_settings

        from closegate_agent.agent.system_prompt import render_system_prompt

        spec = load_matching_spec(eng_settings().matching_spec_path)
        prompt = render_system_prompt(spec)
        console.print(f"[green]✓[/green] recon-operator skill renders ({len(prompt):,} chars)")
    except Exception as exc:
        failed.append(f"skill: {exc}")
        console.print(f"[red]✗[/red] skill: {exc}")

    console.print(f"[green]✓[/green] model={settings.model}, eval_model={settings.eval_model}")

    if failed:
        console.print(f"\n[red bold]DOCTOR: FAIL[/red bold] ({len(failed)} blocking issue(s))")
        for f in failed:
            console.print(f"  - {f}")
        raise typer.Exit(code=1)
    console.print("\n[green bold]✓ DOCTOR: OK[/green bold]")


@app.command()
def serve(
    port: int = typer.Option(None, help="Override CLOSEGATE_AGENT_PORT"),
    host: str = typer.Option(
        "127.0.0.1",
        help="Bind address. Use 0.0.0.0 in containers so the service is "
        "reachable cross-container and via the published port.",
    ),
) -> None:
    """Start the FastAPI agent service (uvicorn)."""
    import uvicorn

    settings = load_agent_settings()
    actual_port = port or settings.port
    console.print(f"[green]→[/green] Agent service on http://{host}:{actual_port}")
    console.print(f"    engine MCP at {settings.engine_mcp_url}")
    console.print(f"    model: {settings.model}")
    uvicorn.run(
        "closegate_agent.main:create_app",
        host=host,
        port=actual_port,
        factory=True,
        log_level="info",
    )


@session_app.command("new")
def session_new(port: int = typer.Option(None)) -> None:
    """Create a new chat session via the running agent service."""
    base = _api_base(port)
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(f"{base}/sessions")
            resp.raise_for_status()
            data = resp.json()
    except httpx.RequestError as exc:
        console.print(f"[red]✗[/red] could not reach {base}: {exc}")
        console.print("    is the agent service running? `closegate-agent serve`")
        raise typer.Exit(code=1) from exc
    console.print("[green]✓[/green] new session")
    console.print(f"  session_id:    {data['session_id']}")
    console.print(f"  human_actor:   {data['human_actor_id']}")
    console.print(f"  llm_actor:     {data['llm_actor_id']}")
    console.print(f"  model:         {data['model']}")


@app.command()
def chat(
    session: str = typer.Option(..., "--session", "-s"),
    message: str = typer.Argument(...),
    port: int = typer.Option(None),
) -> None:
    """Send one message to an existing session and print the response."""
    base = _api_base(port)
    try:
        with httpx.Client(timeout=120.0) as client:
            resp = client.post(
                f"{base}/chat",
                json={"session_id": session, "message": message},
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.RequestError as exc:
        console.print(f"[red]✗[/red] could not reach {base}: {exc}")
        raise typer.Exit(code=1) from exc
    except httpx.HTTPStatusError as exc:
        console.print(f"[red]✗[/red] {exc.response.status_code}: {exc.response.text[:300]}")
        raise typer.Exit(code=1) from exc

    console.print("[bold]Assistant[/bold]")
    console.print(data.get("response") or "(no text)")
    if data.get("tool_calls"):
        console.print(f"\n[dim]({len(data['tool_calls'])} tool calls)[/dim]")
    if data.get("pending_approvals"):
        console.print("\n[bold yellow]⚠ pending approvals[/bold yellow]")
        for p in data["pending_approvals"]:
            pv = p["envelope"].get("policy_violation", {})
            console.print(f"  approval_id: {p['approval_id']}")
            console.print(f"    match:    {p['match_id']}")
            console.print(f"    reason:   {p['reason']}")
            console.print(f"    rule:     {pv.get('rule_text', '')}")
            console.print(f"    source:   {pv.get('rule_source', '')}")
    console.print(
        f"\n[dim]duration {data['duration_ms']:.0f} ms"
        f"{' · cost $' + format(data['total_cost_usd'], '.4f') if data.get('total_cost_usd') else ''}[/dim]"
    )


@approvals_app.command("list")
def approvals_list(
    session: str | None = typer.Option(None, "--session", "-s"),
    port: int = typer.Option(None),
) -> None:
    """List pending approvals via the running service."""
    base = _api_base(port)
    params = {"session_id": session} if session else {}
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(f"{base}/approvals", params=params)
        resp.raise_for_status()
        items = resp.json()["items"]
    if not items:
        console.print("(no pending approvals)")
        return
    table = Table()
    for col in ("id", "match", "reason", "session", "created_at"):
        table.add_column(col)
    for p in items:
        table.add_row(p["id"], p["match_id"], p["reason"], p["session_id"], p["created_at"])
    console.print(table)


# Eval subcommands.
eval_app = typer.Typer(name="eval", help="Evaluation harness.", no_args_is_help=True)
app.add_typer(eval_app, name="eval")


@eval_app.command("run")
def eval_run(
    dimension: str = typer.Option(
        "all", help="comma-separated: accuracy,policy,adversarial,latency,all"
    ),
    model: str = typer.Option(
        None, help="Override model id; defaults to CLOSEGATE_AGENT_EVAL_MODEL"
    ),
    engine_mcp_url: str = typer.Option(None, help="Required for adversarial dimension"),
) -> None:
    """Run the evaluation harness. Writes evals/results/{ts}/report.{md,json}."""
    from eval.runner import parse_dimension_arg
    from eval.runner import run as run_eval

    settings = load_agent_settings()
    selected = parse_dimension_arg(dimension)
    actual_model = model or settings.eval_model
    actual_url = engine_mcp_url or settings.engine_mcp_url
    run_dir = run_eval(selected, model=actual_model, engine_mcp_url=actual_url)
    console.print(f"\n[green]✓[/green] Eval complete: {run_dir}")


@eval_app.command("report")
def eval_report(latest: bool = typer.Option(True, "--latest/--no-latest")) -> None:
    """Print the latest report.md to stdout."""
    from pathlib import Path

    results_dir = Path("evals/results")
    if latest:
        latest_dir = results_dir / "latest"
        if not latest_dir.exists():
            console.print("[yellow]no eval runs yet — run `closegate-agent eval run`[/yellow]")
            raise typer.Exit(code=1)
        report = latest_dir / "report.md"
    else:
        runs = sorted(d for d in results_dir.iterdir() if d.is_dir() and d.name != "latest")
        if not runs:
            raise typer.Exit(code=1)
        report = runs[-1] / "report.md"
    console.print(report.read_text())


if __name__ == "__main__":
    app()
