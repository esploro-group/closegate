"""Operator CLI for the recon engine.

This is the primary operator interface. Every demo/eval path runs through these
commands; `make demo` is just orchestration over them.

Subcommands (Phase 0 scope):
  seed         Load seed/*.json into data/recon.db (idempotent)
  reset        Drop data/recon.db and reseed
  validate     Pre-flight: schema applied, seed sha256s, spec parses, triggers fire
  policy       Print parsed MatchingSpec
  audit verify  Check the append-only triggers and the audit hash chain (read-only)
  access-review report|attest  Periodic access reviews (#80)

Subcommands populated in later phases:
  recon run    service.run_recon_pass()
  state show   KPI dump
  audit tail   last N events
  mcp serve    start MCP server (stdio | http)
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from closegate_engine.config import EngineSettings, MatchingSpec, load_matching_spec, load_settings
from closegate_engine.domain.models import Actor, ActorKind
from closegate_engine.engine.service import ReconciliationService
from closegate_engine.store import audit_chain
from closegate_engine.store import db as dbmod
from closegate_engine.store.seed import load_entries_into_db, seed_sha_summary

app = typer.Typer(
    name="closegate-engine",
    help="Operator CLI for the closegate reconciliation engine + MCP server.",
    no_args_is_help=True,
)
audit_app = typer.Typer(name="audit", help="Audit-log operations.", no_args_is_help=True)
app.add_typer(audit_app, name="audit")

mcp_app = typer.Typer(name="mcp", help="MCP server lifecycle.", no_args_is_help=True)
app.add_typer(mcp_app, name="mcp")

sweeper_app = typer.Typer(
    name="sweeper",
    help="Background sweepers (aged-exception escalation, recovery scans).",
    no_args_is_help=True,
)

ap_app = typer.Typer(
    name="ap",
    help="AP 3-way match workflow (M3 alpha) — seed, query, run matchers.",
    no_args_is_help=True,
)
app.add_typer(ap_app, name="ap")

toolgate_app = typer.Typer(
    name="toolgate",
    help="Tool-call gate for agent-harness hooks: check the map, list and approve requests.",
    no_args_is_help=True,
)
app.add_typer(toolgate_app, name="toolgate")

actor_app = typer.Typer(
    name="actor",
    help="Operator kill switch: suspend, resume and list actors.",
    no_args_is_help=True,
)
app.add_typer(actor_app, name="actor")

access_review_app = typer.Typer(
    name="access-review",
    help="Periodic access reviews: inventory identities, attest keep or revoke.",
    no_args_is_help=True,
)
app.add_typer(access_review_app, name="access-review")


_RECON_POLICY_BLOCK = """\
# Reconciliation strategy tolerances (M0 reference workflow).
# For reference only. Set matching tolerances in matching_spec.json.
reconciliation:
  fuzzy_amount_tolerance_usd: "5.00"
  fuzzy_amount_tolerance_pct: "0.001"
  multi_sum_tolerance_usd: "1.00"
"""

_AP_POLICY_BLOCK = """\
# AP 3-way match tolerances (M3 reference workflow).
# Per-line price tolerance is max(absolute, percent * unit_price).
# Quantity tolerance is strict by default — invoicing more than received
# is flagged every time.
ap_three_way:
  price_tolerance_absolute: "0.05"   # 5 cents per unit
  price_tolerance_pct: "0.005"        # 0.5%
  quantity_tolerance_absolute: "0"    # strict
  allow_no_po: false                  # no-PO invoices route to T2 HITL
"""

_WORKFLOW_OPTIONS = {
    "reconciliation": _RECON_POLICY_BLOCK,
    "ap-three-way": _AP_POLICY_BLOCK,
    "both": _RECON_POLICY_BLOCK + "\n" + _AP_POLICY_BLOCK,
}


@app.command("init")
def init(
    project_name: str = typer.Argument(
        ...,
        help="The directory name to create (e.g. 'closegate-acme'). Becomes the project root.",
    ),
    company_name: str = typer.Option(
        "Your Company, Inc.",
        "--company",
        help="Company name to template into policy.yaml + README.md.",
    ),
    entity_id: str = typer.Option(
        "us-parent",
        "--entity-id",
        help="Default entity_id for the policy.yaml entities[] block.",
    ),
    timezone: str = typer.Option(
        "America/New_York",
        "--timezone",
        help="Default IANA timezone for the entity.",
    ),
    workflow: str = typer.Option(
        "both",
        "--workflow",
        help="Which workflow(s) to scaffold: reconciliation | ap-three-way | both.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing directory (DANGEROUS — only use on a fresh init).",
    ),
) -> None:
    """Scaffold a new closegate deployment in `project_name/`.

    Copies the init template (policy.yaml + .env.example + README.md +
    .gitignore + data/ directory) into a new directory, templating the
    company name + entity ID + timezone + selected workflow(s) into the
    policy file.

    Run this once per closegate deployment.
    """
    import shutil
    from datetime import date

    if workflow not in _WORKFLOW_OPTIONS:
        console.print(
            f"[red]✗ unknown --workflow {workflow!r}; "
            f"expected one of: {', '.join(_WORKFLOW_OPTIONS)}[/red]"
        )
        raise typer.Exit(1)

    target = Path(project_name)
    if target.exists() and not force:
        console.print(f"[red]✗ {target} already exists. Use --force to overwrite.[/red]")
        raise typer.Exit(1)

    template_dir = Path(__file__).parent / "init_template"
    if not template_dir.exists():
        console.print(f"[red]✗ Template directory missing: {template_dir}[/red]")
        raise typer.Exit(1)

    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(template_dir, target)

    today = date.today().isoformat()
    substitutions = {
        "${PROJECT_NAME}": project_name,
        "${COMPANY_NAME}": company_name,
        "${ENTITY_ID}": entity_id,
        "${TIMEZONE}": timezone,
        "${INIT_DATE}": today,
        "${WORKFLOW_BLOCK}": _WORKFLOW_OPTIONS[workflow].rstrip(),
    }
    for templated in (
        target / "policy" / "policy.yaml",
        target / "README.md",
    ):
        if not templated.exists():
            continue
        text = templated.read_text(encoding="utf-8")
        for placeholder, value in substitutions.items():
            text = text.replace(placeholder, value)
        templated.write_text(text, encoding="utf-8")

    (target / "data").mkdir(exist_ok=True)
    (target / "data" / ".gitkeep").write_text(
        "# closegate writes recon.db + agent.db here on first run\n"
    )

    console.print(f"[green]✓ Initialized {project_name}/[/green]")
    console.print(f"  workflow(s): [bold]{workflow}[/bold]")
    console.print()
    console.print("Next steps:")
    console.print(f"  cd {project_name}")
    console.print("  cp .env.example .env  # add your ANTHROPIC_API_KEY")
    # Seed first: it creates data/recon.db, and `validate` fails without it.
    if workflow in ("reconciliation", "both"):
        console.print("  closegate-engine seed         # create recon.db, load reconciliation seed")
    if workflow in ("ap-three-way", "both"):
        # The AP demo pack is not bundled in the wheel yet; it lives in the repo's seeds/.
        console.print("  closegate-engine ap seed      # AP demo data; needs a repo clone today")
    console.print("  closegate-engine validate     # check schema, spec and audit triggers")
    if workflow in ("reconciliation", "both"):
        console.print("  closegate-engine recon        # run the matcher")
    if workflow in ("ap-three-way", "both"):
        console.print("  closegate-engine ap match-all # run the AP matcher")
    console.print()
    console.print("Read [bold]README.md[/bold] in your new project for the full quickstart.")


@ap_app.command("seed")
def ap_seed(
    pack: str = typer.Option(
        "saas",
        "--pack",
        help="Which seed pack's AP data to load (saas in M3.2; more in M3.4).",
    ),
    pack_dir: Path | None = typer.Option(
        None,
        "--pack-dir",
        help="Override the pack directory (default: seeds/<pack>/ap).",
    ),
) -> None:
    """Load synthetic AP data (vendor master + POs + GRs + invoices) into ap_records.

    Idempotent — re-running upserts the same records. Run after `make seed`
    to bootstrap the AP workflow.
    """
    from closegate_engine.workflows.ap_three_way.seed_loader import load_ap_pack

    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    try:
        dbmod.apply_schema(cx)
        target = pack_dir or (Path("seeds") / pack / "ap")
        if not target.exists():
            console.print(
                f"[red]✗ AP pack {target} not found. "
                f"Run `python -m seeds.ap_generator --pack {pack}` first.[/red]"
            )
            raise typer.Exit(1)
        counts = load_ap_pack(cx, pack_dir=target)
    finally:
        cx.close()

    console.print(
        f"[green]Loaded AP pack {pack!r}:[/green] "
        f"vendors={counts['vendor_master']} "
        f"POs={counts['purchase_order']} "
        f"invoices={counts['invoice']} "
        f"GRs={counts['goods_receipt']}"
    )


@ap_app.command("status")
def ap_status() -> None:
    """KPI dump for the AP workflow — counts by record kind + state."""
    from closegate_engine.workflows.ap_three_way.repos import ap_state_counts

    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    try:
        counts = ap_state_counts(cx)
    finally:
        cx.close()

    table = Table(title="AP records — counts by kind + state")
    table.add_column("Record kind")
    table.add_column("State")
    table.add_column("Count", justify="right")
    for kind, by_state in sorted(counts.items()):
        for state, n in sorted(by_state.items()):
            table.add_row(kind, state, str(n))
    console.print(table)


@ap_app.command("match-all")
def ap_match_all(
    persist: bool = typer.Option(
        True,
        "--persist/--no-persist",
        help="Persist match records to ap_records (--no-persist for dry-run).",
    ),
) -> None:
    """Run the deterministic three-way matcher across every loaded invoice.

    Surfaces a per-outcome summary; persists ThreeWayMatch records for the
    audit trail unless --no-persist is set.
    """
    from collections import Counter

    from closegate_engine.workflows.ap_three_way.matchers import ThreeWayMatcher
    from closegate_engine.workflows.ap_three_way.models import MatchOutcome
    from closegate_engine.workflows.ap_three_way.repos import (
        GoodsReceiptRepo,
        InvoiceRepo,
        POrepo,
        ThreeWayMatchRepo,
        VendorMasterRepo,
    )

    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    matcher = ThreeWayMatcher()
    outcomes: Counter[MatchOutcome] = Counter()
    try:
        invoices = InvoiceRepo.list_all(cx)
        if not invoices:
            console.print(
                "[yellow]No invoices loaded. Run "
                "`closegate-engine ap seed --pack saas` first.[/yellow]"
            )
            return
        if persist:
            with dbmod.tx(cx):
                for invoice in invoices:
                    po = POrepo.get(cx, invoice.po_id) if invoice.po_id else None
                    grs = GoodsReceiptRepo.list_by_po(cx, invoice.po_id) if invoice.po_id else []
                    vm = VendorMasterRepo.get(cx, invoice.vendor_id)
                    result = matcher.match(
                        invoice=invoice,
                        po=po,
                        goods_receipts=grs,
                        vendor_master=vm,
                        match_id=f"M-{invoice.invoice_id}",
                        proposed_by="engine:matcher",
                    )
                    outcomes[result.outcome] += 1
                    ThreeWayMatchRepo.insert(cx, result)
        else:
            for invoice in invoices:
                po = POrepo.get(cx, invoice.po_id) if invoice.po_id else None
                grs = GoodsReceiptRepo.list_by_po(cx, invoice.po_id) if invoice.po_id else []
                vm = VendorMasterRepo.get(cx, invoice.vendor_id)
                result = matcher.match(
                    invoice=invoice,
                    po=po,
                    goods_receipts=grs,
                    vendor_master=vm,
                    match_id=f"M-{invoice.invoice_id}",
                    proposed_by="engine:matcher",
                )
                outcomes[result.outcome] += 1
    finally:
        cx.close()

    table = Table(title=f"Three-way match results ({len(invoices)} invoices)")
    table.add_column("Outcome")
    table.add_column("Count", justify="right")
    table.add_column("% of total", justify="right")
    total = sum(outcomes.values())
    for outcome, n in sorted(outcomes.items(), key=lambda x: -x[1]):
        pct = (n / total) * 100 if total else 0
        table.add_row(outcome.value, str(n), f"{pct:.1f}%")
    console.print(table)
    if persist:
        console.print(f"[green]Persisted {total} ThreeWayMatch records to ap_records.[/green]")


app.add_typer(sweeper_app, name="sweeper")

console = Console()


@sweeper_app.command("aged-exception")
def sweeper_aged_exception(
    threshold_business_days: int = typer.Option(
        5,
        "--threshold-days",
        help="Escalate exceptions older than this many business days.",
    ),
    calendar: str = typer.Option(
        "US_FEDERAL",
        "--calendar",
        help="Business-day calendar enum (US_FEDERAL, EU_TARGET2, UK_BACS, ...).",
    ),
    outbox_event_type: str | None = typer.Option(
        None,
        "--outbox-event",
        help=(
            "Optional outbox event_type to queue per escalation (e.g. 'exception.escalated.slack')."
        ),
    ),
) -> None:
    """Run the aged-exception sweeper once. Exits with the counts.

    Idempotent: re-running on the same period produces no duplicate
    audit rows. Suitable for nightly cron; close-week deployments may
    want hourly.
    """
    from closegate_policy.calendar import Calendar

    from closegate_engine.workers.aged_exception import AgedExceptionSweeper

    settings = load_settings()
    sweeper = AgedExceptionSweeper(
        db_path=settings.db_path,
        threshold_business_days=threshold_business_days,
        calendar=Calendar(calendar) if calendar in Calendar.__members__ else calendar,
        outbox_event_type=outbox_event_type,
    )
    counts = sweeper.run()
    console.print(
        f"[green]aged-exception sweep:[/green] "
        f"scanned={counts.scanned} "
        f"escalated={counts.escalated} "
        f"skipped_already_escalated={counts.skipped_already_escalated}"
    )


@sweeper_app.command("recovery")
def sweeper_recovery(
    max_age_seconds: int = typer.Option(
        3600,
        "--max-age-seconds",
        help=(
            "Release advisory locks acquired more than this many seconds "
            "ago. Default matches the workflow_run FSM timeout (1h)."
        ),
    ),
    outbox_event_type: str | None = typer.Option(
        None,
        "--outbox-event",
        help="Optional outbox event_type to queue per recovered lock.",
    ),
) -> None:
    """Release stale advisory locks left behind by crashed workflows.

    Should run at process startup (the container entrypoint does this
    in `engine` mode). Idempotent: re-running on a clean DB is a no-op.
    """
    from closegate_engine.workers.recovery_sweeper import RecoverySweeper

    settings = load_settings()
    sweeper = RecoverySweeper(
        db_path=settings.db_path,
        stale_threshold_seconds=max_age_seconds,
        outbox_event_type=outbox_event_type,
    )
    counts = sweeper.run()
    console.print(
        f"[green]recovery sweep:[/green] scanned={counts.scanned} recovered={counts.recovered}"
    )


@app.command("sweep-stale-locks")
def sweep_stale_locks(
    max_age_seconds: int = typer.Option(
        3600,
        "--max-age-seconds",
        help="Same as `sweeper recovery --max-age-seconds`.",
    ),
) -> None:
    """Alias for `sweeper recovery` — one-shot recovery sweep at startup.

    Intended to be wired into container start (`deploy/entrypoint.sh`)
    or `make demo` before serving traffic.
    """
    sweeper_recovery(max_age_seconds=max_age_seconds, outbox_event_type=None)


outbox_app = typer.Typer(
    name="outbox",
    help="Outbox queue inspection + worker invocation (M7; SOC 2 CC4.2).",
    no_args_is_help=True,
)
app.add_typer(outbox_app, name="outbox")


@outbox_app.command("status")
def outbox_status(
    limit: int = typer.Option(
        20,
        "--limit",
        "-n",
        help="Max rows to display in the dead-letter tail.",
    ),
) -> None:
    """Report pending + dead-letter outbox queue depth.

    Output is structured so the SOC 2 nightly monitor can parse it +
    detect dead-letter accumulation as a CC4.2 deficiency. Non-zero
    dead-letter count exits with code 2 so cron / CI / soc2-monitor
    can detect alert state.
    """
    from closegate_engine.store import db as dbmod
    from closegate_engine.workers.outbox import OutboxRepo

    settings = load_settings()
    cx = dbmod.connect(settings.db_path)
    try:
        rows = cx.execute("SELECT status, COUNT(*) c FROM outbox GROUP BY status").fetchall()
        counts = {r["status"]: r["c"] for r in rows}
        dead_letter = OutboxRepo.list_dead_letter(cx, limit=limit)
    finally:
        cx.close()

    console.print("[bold]Outbox queue status[/bold]")
    for status in ("PENDING", "PROCESSED", "FAILED", "DEAD_LETTER"):
        n = counts.get(status, 0)
        colour = "red" if status == "DEAD_LETTER" and n > 0 else "white"
        console.print(f"  [{colour}]{status:12s}{n}[/{colour}]")

    if dead_letter:
        console.print()
        console.print(f"[red bold]Dead-letter tail (latest {len(dead_letter)}):[/red bold]")
        for entry in dead_letter:
            console.print(
                f"  [red]{entry.id[:8]}…[/red] {entry.event_type!r:30s} "
                f"attempts={entry.attempts} last_error={entry.last_error}"
            )

    if counts.get("DEAD_LETTER", 0) > 0:
        raise typer.Exit(code=2)


@outbox_app.command("drain")
def outbox_drain(
    once: bool = typer.Option(
        True,
        "--once/--forever",
        help="One-shot drain (default) or run-forever loop.",
    ),
    poll_seconds: float = typer.Option(
        10.0,
        "--poll-seconds",
        help="When --forever: poll interval between drain passes.",
    ),
) -> None:
    """Drain the outbox by calling a no-op dispatcher.

    For real deployments, wire your own dispatcher (Slack, webhook, etc.)
    into a custom `OutboxWorker` instance. This command exists so the
    SOC 2 monitor can exercise the dead-letter path on demand without a
    real downstream service.
    """
    from closegate_engine.workers.outbox import OutboxWorker

    def _noop_dispatcher(event_type: str, payload: dict) -> None:
        console.print(f"[dim]dispatched {event_type!r}[/dim]")

    settings = load_settings()
    worker = OutboxWorker(db_path=settings.db_path, dispatcher=_noop_dispatcher)
    if once:
        counts = worker.drain()
        console.print(f"[green]drained:[/green] {counts}")
    else:
        worker.run_forever(poll_interval_seconds=poll_seconds)


demo_app = typer.Typer(
    name="demo",
    help="Reference workflow demos (M7 multi-jurisdiction, etc.).",
    no_args_is_help=True,
)
app.add_typer(demo_app, name="demo")


@demo_app.command("multi-jurisdiction")
def demo_multi_jurisdiction(
    pack: str = typer.Option(
        "apac-holdco",
        "--pack",
        help="Multi-entity seed pack to load. apac-holdco is the 5-entity reference.",
    ),
    fx_adapter: str = typer.Option(
        "fixed",
        "--fx-adapter",
        help="FxRateAdapter name (fixed | ecb_daily | open_exchange_rates).",
    ),
    ic_matcher: str = typer.Option(
        "account_code_pair",
        "--ic-matcher",
        help="IntercompanyMatcher name (none | account_code_pair | json_rules).",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit a machine-readable summary instead of pretty rich output.",
    ),
) -> None:
    """Run an end-to-end multi-jurisdiction reconciliation close.

    Loads the named seed pack, runs the IC matcher first, then the
    regular reconciliation pipeline, then surfaces multi-tz overlap
    windows from the entity registry. Output summarises per-entity
    activity for the case-study + auditor-walkthrough flow.
    """
    import json as _json
    import os as _os
    from calendar import monthrange as _monthrange
    from datetime import date as _date
    from datetime import datetime as _datetime
    from decimal import Decimal as _Decimal

    from closegate_policy.entity_overlap import (
        detect_overlap_windows,
        overlap_analysis_to_dict,
        parse_entities_from_dicts,
    )
    from closegate_policy.fx import get_fx_adapter

    from closegate_engine.domain.models import Entry, EntrySide, EntryState
    from closegate_engine.engine.matchers.intercompany import get_ic_matcher
    from closegate_engine.store import db as dbmod
    from closegate_engine.store.seed import load_entries_into_db

    pack_dir = Path("seeds") / pack
    if not pack_dir.is_dir():
        console.print(
            f"[red]✗ seed pack directory not found: {pack_dir}[/red]\n"
            f"  Run `python -m seeds.generator --pack {pack} --seed 42 "
            f"--out seeds/{pack}` first."
        )
        raise typer.Exit(code=1)

    settings = load_settings().model_copy(
        update={
            "seed_dir": pack_dir,
            "fx_adapter_name": fx_adapter,
            "ic_matcher_name": ic_matcher,
        }
    )

    # Env-driven resolvers pick up the chosen adapters.
    _os.environ["CLOSEGATE_FX_ADAPTER"] = fx_adapter
    _os.environ["CLOSEGATE_IC_MATCHER"] = ic_matcher

    if settings.db_path.exists():
        settings.db_path.unlink()
    cx = dbmod.connect(settings.db_path)
    dbmod.apply_schema(cx)
    counts = load_entries_into_db(cx, settings)

    fx = get_fx_adapter(fx_adapter)
    ic = get_ic_matcher(ic_matcher)

    entities_data = []
    if settings.entities_path.is_file():
        entities_data = _json.loads(settings.entities_path.read_text())

    # Pull all entries to feed the IC matcher.
    rows = cx.execute("SELECT * FROM entries").fetchall()
    entries: list[Entry] = []
    for r in rows:
        try:
            entries.append(
                Entry(
                    entry_id=r["entry_id"],
                    side=EntrySide(r["side"]),
                    account_code=r["account_code"],
                    account_name=r["account_name"],
                    amount=_Decimal(str(r["amount"])),
                    currency=r["currency"],
                    counterparty=r["counterparty"],
                    reference=r["reference"],
                    ts=_datetime.fromisoformat(r["ts"]),
                    state=EntryState(r["state"]),
                )
            )
        except Exception:
            continue

    ic_pairs = ic.find_pairs(entries, entities_data)

    by_entity: dict[str, int] = {}
    for entry in entries:
        ref = entry.reference or ""
        owner = ref.split("::", 1)[0] if "::" in ref else "<unattributed>"
        by_entity[owner] = by_entity.get(owner, 0) + 1

    today = _date.today()
    period_end = _date(today.year, today.month, _monthrange(today.year, today.month)[1])
    overlap = overlap_analysis_to_dict(
        detect_overlap_windows(
            parse_entities_from_dicts(entities_data) if entities_data else [],
            period_end,
        )
    )

    cx.close()

    summary = {
        "pack": pack,
        "seed_dir": str(pack_dir),
        "entries_loaded": counts,
        "per_entity_entry_counts": dict(sorted(by_entity.items())),
        "fx_adapter": {
            "name": fx.name,
            "health": {"healthy": fx.health().healthy, "reason": fx.health().reason},
        },
        "ic_matcher": {
            "name": ic.name,
            "pairs_found": len(ic_pairs),
            "sample": [
                {
                    "from_entity": p.from_entity_id,
                    "to_entity": p.to_entity_id,
                    "from_entry": p.from_entry_id,
                    "to_entry": p.to_entry_id,
                    "amount": str(p.amount),
                    "currency_pair": p.currency_pair,
                }
                for p in ic_pairs[:5]
            ],
        },
        "multi_tz_overlap": overlap,
        "period_end": period_end.isoformat(),
    }

    if json_output:
        console.print_json(_json.dumps(summary))
        return

    console.print(f"[bold cyan]Multi-jurisdiction demo: {pack}[/bold cyan]")
    console.print(f"  Seed:           {pack_dir}")
    console.print(f"  Entries loaded: {counts['gl']} GL + {counts['sl']} SL")
    console.print()
    console.print("[bold]Per-entity entry counts[/bold]")
    for entity_id, n in sorted(by_entity.items()):
        console.print(f"  {entity_id:20s} {n} entries")
    console.print()
    console.print(
        f"[bold]FX adapter:[/bold] {fx.name} — "
        f"{'[green]healthy[/green]' if fx.health().healthy else '[red]unhealthy[/red]'}"
    )
    console.print(f"[bold]IC matcher:[/bold] {ic.name} → {len(ic_pairs)} pairs found")
    if ic_pairs:
        for p in ic_pairs[:5]:
            console.print(
                f"  [dim]{p.from_entity_id:12s}[/dim] → "
                f"[dim]{p.to_entity_id:12s}[/dim] "
                f"[yellow]{p.amount:>12}[/yellow] {p.currency_pair} "
                f"({p.from_entry_id} ↔ {p.to_entry_id})"
            )
        if len(ic_pairs) > 5:
            console.print(f"  [dim]… +{len(ic_pairs) - 5} more[/dim]")
    console.print()
    if overlap.get("has_overlap"):
        console.print(f"[bold]Multi-tz overlap windows ({period_end}):[/bold]")
        for w in overlap.get("windows", []):
            console.print(
                f"  [magenta]{w.get('start_utc')} → {w.get('end_utc')}[/magenta] "
                f"(closed: {', '.join(w.get('entities_closed', []))})"
            )
    else:
        console.print("[dim]No multi-tz overlap windows (single-entity or aligned cutoffs)[/dim]")


@app.command("impact-calc")
def impact_calc(
    seed_pack: str = typer.Option(
        "saas",
        "--seed-pack",
        help="Seed pack to ground the impact calc in (saas|acme|holdco|fintech|jp-multi|apac-holdco).",
    ),
    fte_count: int = typer.Option(
        5,
        "--fte-count",
        help="Finance-team FTE count used to spread saved hours.",
    ),
    hourly_rate_usd: str = typer.Option(
        "125",
        "--hourly-rate-usd",
        help="Fully-loaded hourly cost per FTE (USD).",
    ),
    close_days: int = typer.Option(
        6,
        "--close-days",
        help="Business days the close takes today; used for sensitivity tooling.",
    ),
    out: str = typer.Option(
        "",
        "--out",
        help="Path to write the JSON report (omit → stdout).",
    ),
) -> None:
    """Compute the close-cycle impact of closegate against a seed pack.

    Outputs a JSON report with: time savings (hours/year, $/year), cost,
    ROI%, payback months, the SOC 2 evidence outputs the pack produces,
    and citation anchors for every number. Reproducible: same inputs →
    same outputs.

    Powers (a) `make case-study` (regenerates case-study markdown from
    live runs), (b) the `/api/impact-calc` endpoint that drives the
    workspace's RoiWidget, and (c) ad-hoc CFO-pitch math.
    """
    from decimal import Decimal as _Decimal

    from closegate_engine.impact import ImpactInputs, calculate

    inputs = ImpactInputs(
        pack=seed_pack,
        fte_count=fte_count,
        hourly_rate_usd=_Decimal(hourly_rate_usd),
        close_days=close_days,
    )
    report = calculate(inputs)

    blob = json.dumps(report.to_dict(), indent=2)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(blob)
        console.print(f"[green]✓ wrote impact report to {out}[/green]")
    else:
        console.print(blob)


def _missing_tables(cx: sqlite3.Connection) -> set[str]:
    tables = {r[0] for r in cx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {"actors", "entries", "matches", "audit_events"} - tables


def _require_seeded(db_path: Path) -> None:
    if not db_path.is_file():
        console.print("[red]✗[/red] Database not found — run `closegate-engine seed` first")
        raise typer.Exit(code=1)
    with closing(sqlite3.connect(db_path)) as cx:
        if _missing_tables(cx):
            console.print(
                "[red]✗[/red] Database missing tables — run `closegate-engine seed` first"
            )
            raise typer.Exit(code=1)


def _operator_spec(settings: EngineSettings) -> MatchingSpec:
    try:
        return load_matching_spec(settings.matching_spec_path, settings=settings)
    except (OSError, ValueError) as exc:
        console.print(f"✗ configuration: {exc}", markup=False)
        raise typer.Exit(code=1) from exc


def _entries_count(cx: sqlite3.Connection) -> int:
    return cx.execute("SELECT COUNT(*) FROM entries").fetchone()[0]


@app.command()
def seed(
    pack: str = typer.Option(
        "",
        "--pack",
        "-p",
        help=(
            "Synthetic seed pack to load: 'saas', 'acme', 'holdco', 'fintech'. "
            "When set, loads from 'seeds/<pack>/' instead of the default "
            "CLOSEGATE_SEED_DIR (typically './seed/'). The four packs differ "
            "by company shape, materiality threshold, and multi-tz / multi-"
            "entity coverage; see documentation/policy-library/."
        ),
    ),
    seed_dir: str = typer.Option(
        "",
        "--seed-dir",
        help=(
            "Override the seed source directory directly. Mutually exclusive "
            "with --pack. Useful when developing a custom seed pack outside "
            "the bundled 'seeds/<pack>/' tree."
        ),
    ),
) -> None:
    """Load seed JSON into data/recon.db. Idempotent.

    Without flags, loads the legacy single-pack at ./seed/ (the canonical
    M0 demo pack). Pass --pack to load one of the four synthetic packs
    under ./seeds/<pack>/; pass --seed-dir for a fully custom path.
    """
    if pack and seed_dir:
        console.print("[red]✗ --pack and --seed-dir are mutually exclusive[/red]")
        raise typer.Exit(code=1)

    settings = load_settings()
    if pack:
        valid = {"saas", "acme", "holdco", "fintech"}
        if pack not in valid:
            console.print(f"[red]✗ unknown pack {pack!r}; expected one of {sorted(valid)}[/red]")
            raise typer.Exit(code=1)
        pack_dir = Path("seeds") / pack
        if not pack_dir.is_dir():
            console.print(
                f"[red]✗ seed pack directory not found: {pack_dir}[/red]\n"
                "  Run `python -m seeds.generator --pack {pack} --seed 42` first."
            )
            raise typer.Exit(code=1)
        settings = settings.model_copy(update={"seed_dir": pack_dir})
    elif seed_dir:
        custom = Path(seed_dir)
        if not custom.is_dir():
            console.print(f"[red]✗ seed directory not found: {custom}[/red]")
            raise typer.Exit(code=1)
        settings = settings.model_copy(update={"seed_dir": custom})

    cx = dbmod.connect(settings.db_path)
    dbmod.apply_schema(cx)
    counts = load_entries_into_db(cx, settings)
    total = _entries_count(cx)
    cx.close()
    label = f" [{pack}]" if pack else (f" [{seed_dir}]" if seed_dir else "")
    console.print(
        f"[green]✓[/green] Seeded{label} {counts['gl']} GL + {counts['sl']} SL "
        f"(new). entries table now has {total} rows."
    )


@app.command()
def reset(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    keep_actors: bool = typer.Option(False, help="Preserve the actors table."),
) -> None:
    """Drop data/recon.db and reseed. DESTRUCTIVE."""
    settings = load_settings()
    if not yes:
        confirm = typer.confirm(f"Delete {settings.db_path} and reseed?")
        if not confirm:
            console.print("[yellow]aborted[/yellow]")
            raise typer.Exit(code=1)
    if keep_actors and settings.db_path.exists():
        # Future phase: snapshot actors table before delete and restore after.
        console.print("[yellow]--keep-actors not yet implemented; performing full reset.[/yellow]")
    if settings.db_path.exists():
        settings.db_path.unlink()
        wal = settings.db_path.with_suffix(settings.db_path.suffix + "-wal")
        shm = settings.db_path.with_suffix(settings.db_path.suffix + "-shm")
        for f in (wal, shm):
            if f.exists():
                f.unlink()
    seed()


@app.command()
def validate() -> None:
    """Pre-flight: schema, seed sha256s, spec parses, triggers fire.

    Exits non-zero on any failure. This is the gate every other operator
    command should be preceded by in CI/scripts.
    """
    settings = load_settings()
    failed: list[str] = []

    # 1. Spec parses (and derives all fields).
    try:
        spec = load_matching_spec(settings.matching_spec_path, settings=settings)
        console.print("[green]✓[/green] matching_spec.json parses")
        if spec._policy:
            console.print(f"    policy loaded: {spec._policy.path}", markup=False)
            for entity, cap in spec._policy.policy.entity_materiality_overrides.items():
                console.print(f"    {entity} materiality=${cap:,f}", markup=False)
        else:
            console.print("    No policy.yaml found. matching_spec.json governs.")
        console.print(
            f"    materiality=${spec.materiality_threshold_usd:,f}, "
            f"always_human={spec.always_human_accounts}, "
            f"fuzzy=$ {spec.fuzzy_amount_tolerance_usd}/{spec.fuzzy_amount_tolerance_pct:.3%}, "
            f"multi=${spec.multi_sum_tolerance_usd}, aged={spec.aged_exception_business_days}d"
        )
    except Exception as exc:
        failed.append(f"configuration: {exc}")
        console.print(f"✗ configuration: {exc}", markup=False)

    # 2. Seed file sha256s.
    try:
        shas = seed_sha_summary(settings)
        console.print("[green]✓[/green] seed/* sha256s")
        for name, sha in shas.items():
            console.print(f"    {name}: {sha[:16]}…")
    except Exception as exc:
        failed.append(f"seed sha256: {exc}")
        console.print(f"[red]✗[/red] seed sha256: {exc}")

    # 3. DB schema applied (and entries loaded if `seed` was run).
    if not settings.db_path.exists():
        failed.append("DB missing: run `closegate-engine seed` first")
        console.print(f"[red]✗[/red] {settings.db_path} not found — run `seed` first")
    else:
        cx = dbmod.connect(settings.db_path)
        try:
            missing = _missing_tables(cx)
            if missing:
                failed.append(f"missing tables: {missing}")
                console.print(f"[red]✗[/red] missing tables: {missing}")
            else:
                console.print("[green]✓[/green] schema applied (all tables present)")
                n_entries = _entries_count(cx)
                console.print(f"[green]✓[/green] entries loaded: {n_entries}")

                # 4. Append-only triggers in place. Read from sqlite_master, so validate
                # adds no row to the append-only log (#9, #111).
                for name, status in audit_chain.check_triggers(cx).items():
                    if status == "ok":
                        console.print(f"[green]✓[/green] {name} trigger in place")
                    else:
                        failed.append(f"{name} trigger {status}")
                        console.print(f"[red]✗[/red] {name} trigger {status}")
        finally:
            cx.close()

    if failed:
        console.print(f"\n[red bold]VALIDATION FAILED[/red bold] ({len(failed)} issue(s))")
        for f in failed:
            console.print(f"  - {f}", markup=False)
        raise typer.Exit(code=1)
    console.print("\n[green bold]✓ VALIDATION PASSED[/green bold]")


@app.command("policy-migrate")
def policy_migrate(
    path: Path = typer.Argument(
        ...,
        help="Path to your policy.yaml — backed up to <name>.v<from>.bak before write.",
    ),
    target: str | None = typer.Option(
        None,
        "--to",
        help="Target schema version (default: latest registered).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print what would change without writing.",
    ),
) -> None:
    """Walk a policy.yaml from its current schema-version to the latest.

    Each registered migration is idempotent — re-running on an already-
    upgraded file is a no-op. The previous version is preserved as
    ``<name>.v<from>.bak`` next to the original.

    See ``closegate_policy.migrations.registered_migrations()`` for the
    chain.
    """
    from closegate_policy.migrations import migrate_file

    if not path.is_file():
        console.print(f"[red]✗ {path} not found[/red]")
        raise typer.Exit(1)

    summary = migrate_file(path, target=target, dry_run=dry_run)

    if summary.no_op:
        console.print(
            f"[green]✓ {path} already at version {summary.from_version} — no migration needed.[/green]"
        )
        return

    console.print(f"[bold]{path}[/bold]: {summary.from_version} → {summary.to_version}")
    console.print()
    console.print("[bold]Steps applied:[/bold]")
    for step in summary.steps_applied:
        console.print(f"  • {step}")
    console.print()
    console.print("[bold]Changes:[/bold]")
    for change in summary.changes:
        console.print(f"  • {change}")
    console.print()
    if dry_run:
        console.print("[yellow](dry-run — no files written)[/yellow]")
    else:
        backup = path.with_suffix(path.suffix + f".v{summary.from_version}.bak")
        console.print(f"[green]✓ Wrote upgraded {path}[/green]")
        console.print(f"  Backup: {backup}")


@app.command()
def policy() -> None:
    """Print the parsed MatchingSpec, including derived fields and verbatim rules."""
    settings = load_settings()
    spec = _operator_spec(settings)
    console.print("[bold]MatchingSpec[/bold] (parsed from", settings.matching_spec_path, ")")
    source = str(spec._policy.path) if spec._policy else "matching_spec.json"
    console.print(f"  policy: {source}", markup=False)
    console.print(f"  version: {spec.version}")
    console.print(f"  materiality_threshold_usd: ${spec.materiality_threshold_usd:,f}")
    console.print()
    console.print("[bold]Override policy (verbatim)[/bold]")
    console.print(f"  {spec.override_policy}")
    console.print()
    console.print(
        f"[bold]Constraint hard rules (verbatim, source: {source}#/constraint_hard_rules)[/bold]"
    )
    for i, rule in enumerate(spec.constraint_hard_rules):
        console.print(f"  [{i}] {rule}")
    console.print()
    console.print("[bold]Strategies[/bold]")
    table = Table(show_lines=False)
    table.add_column("name")
    table.add_column("auto_confirm")
    table.add_column("limit")
    table.add_column("description")
    for s in spec.strategies:
        table.add_row(
            s.name,
            "yes" if s.auto_confirm else "no",
            f"${s.auto_confirm_limit_usd:,.0f}" if s.auto_confirm_limit_usd else "—",
            s.description,
        )
    console.print(table)
    console.print()
    console.print("[bold]Derived[/bold] (parsed from rule/description text)")
    console.print(f"  always_human_accounts: {spec.always_human_accounts}")
    console.print(
        f"  fuzzy: ${spec.fuzzy_amount_tolerance_usd} or {spec.fuzzy_amount_tolerance_pct:.3%}"
    )
    console.print(f"  multi sum tolerance: ${spec.multi_sum_tolerance_usd}")
    console.print(f"  aged exception business days: {spec.aged_exception_business_days}")


@audit_app.command("verify")
def audit_verify() -> None:
    """Check the append-only triggers and walk the audit hash chain. Read-only.

    Opens the database read-only, so it never adds a row (#9). Exits non-zero
    if a trigger is missing or altered, or if any chained row fails its hash
    check, naming the first broken row. Prints the head hash: record it
    somewhere outside the database to detect rows later cut from the end.
    """
    settings = load_settings()
    if not settings.db_path.exists():
        console.print("[red]✗[/red] DB missing — run `seed` first")
        raise typer.Exit(code=1)
    ok = True
    with closing(sqlite3.connect(f"{settings.db_path.resolve().as_uri()}?mode=ro", uri=True)) as cx:
        for name, status in audit_chain.check_triggers(cx).items():
            op = audit_chain.EXPECTED_TRIGGERS[name][0]
            if status == "ok":
                console.print(f"[green]✓[/green] {op} blocked by {name} trigger")
            else:
                ok = False
                console.print(
                    f"[red]✗[/red] {name} trigger {status}: {op} on audit_events is not blocked"
                )
        report = audit_chain.verify_chain(cx)

    if report.columns_missing:
        console.print(
            f"[yellow]![/yellow] audit_events has no hash columns yet; "
            f"{report.total_rows} row(s) not chained. The next write through closegate "
            "adds the columns and starts the chain."
        )
    elif report.unchained_prefix:
        console.print(
            f"[yellow]![/yellow] {report.unchained_prefix} row(s) written before the hash "
            "chain started have no hashes and are not covered."
        )
    if report.ok:
        console.print(
            f"[green]✓[/green] hash chain intact: {report.chained_rows} chained row(s) "
            f"of {report.total_rows}"
        )
        last = f"row {report.head_id}" if report.head_id is not None else "no chained rows"
        console.print(f"  head: {report.head_hash} ({last})", markup=False, soft_wrap=True)
    else:
        ok = False
        console.print(
            f"[red]✗[/red] hash chain broken at audit_events row {report.broken_id}: "
            f"{report.broken_reason}",
        )
        console.print(f"  {report.chained_rows} row(s) before it verified", markup=False)
    if not ok:
        raise typer.Exit(code=1)


def _audit_bound(value: str | None, option: str) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise typer.BadParameter(
            f"{option} must be an ISO 8601 date or timestamp, "
            "for example 2025-04-01 or 2025-04-01T12:00:00Z"
        ) from None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed.isoformat(sep=" ")


@audit_app.command("tail")
def audit_tail(
    n: int = typer.Option(50, "-n", help="Number of events to show."),
    since: str | None = typer.Option(None, help="Window start (ISO 8601, inclusive, UTC)."),
    until: str | None = typer.Option(None, help="Window end (ISO 8601, exclusive, UTC)."),
) -> None:
    """Print audit events, optionally limited to a UTC time window."""
    settings = load_settings()
    _require_seeded(settings.db_path)
    since_bound = _audit_bound(since, "--since")
    until_bound = _audit_bound(until, "--until")
    clauses = []
    params: list[str | int] = []
    if since_bound is not None:
        clauses.append("ts >= ?")
        params.append(since_bound)
    if until_bound is not None:
        clauses.append("ts < ?")
        params.append(until_bound)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    order = "ASC" if clauses else "DESC"
    cx = dbmod.connect(settings.db_path)
    rows = cx.execute(
        "SELECT id, ts, actor_id, event_type, match_id, rationale FROM audit_events"
        f"{where} ORDER BY id {order} LIMIT ?",
        (*params, n),
    ).fetchall()
    cx.close()
    table = Table()
    for col in ("id", "ts", "actor", "event", "match", "rationale"):
        table.add_column(col)
    for r in rows if clauses else reversed(rows):
        table.add_row(
            str(r["id"]),
            r["ts"],
            r["actor_id"],
            r["event_type"],
            r["match_id"] or "—",
            (r["rationale"] or "")[:60],
        )
    console.print(table)


@app.command("recon")
def recon_run() -> None:
    """Run a recon pass. Persists proposals, auto-confirms where the policy allows."""
    settings = load_settings()
    _require_seeded(settings.db_path)
    spec = _operator_spec(settings)
    service = ReconciliationService(settings, spec)
    actor = Actor(id="engine:v1", kind=ActorKind.ENGINE, display_name="Reconciliation Engine v1")
    from closegate_engine.domain.errors import AccessReviewLapsed, ActorSuspended

    try:
        result = service.run_recon_pass(actor)
    except AccessReviewLapsed as exc:
        console.print(
            f"[red]✗[/red] {actor.id}'s access review is {exc.review_state}; a human must "
            "attest it with `access-review attest --keep`."
        )
        raise typer.Exit(code=1) from exc
    except ActorSuspended as exc:
        console.print(f"[red]✗[/red] {actor.id} is suspended; resume it with `actor resume`.")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]✓[/green] Recon pass complete\n"
        f"    proposed:           {len(result.matches_proposed)}\n"
        f"    auto-confirmed:     {len(result.auto_confirmed)}\n"
        f"    requires approval:  {len(result.requires_approval)}\n"
        f"    GLs unmatched:      {len(result.exceptions)}"
    )
    for entry_id, reason in result.fx_errors.items():
        console.print(f"    {entry_id}: {reason}", markup=False)
    if result.requires_approval:
        console.print("\n[bold]Awaiting approval[/bold]")
        table = Table()
        for col in ("match_id", "type", "amount_usd", "reason", "rule_source"):
            table.add_column(col)
        for m, clause in result.requires_approval:
            table.add_row(
                m.id,
                m.match_type.value,
                f"${m.amount_usd:,.2f}",
                clause.reason.value,
                clause.rule_source,
            )
        console.print(table)


@app.command("state")
def state_show() -> None:
    """Print KPIs: entry-state and match-state counts."""
    settings = load_settings()
    _require_seeded(settings.db_path)
    spec = _operator_spec(settings)
    service = ReconciliationService(settings, spec)
    counts = service.state_counts()
    console.print("[bold]Entries[/bold]")
    for state, n in sorted(counts["entries"].items()):
        console.print(f"  {state:18s} {n:>4d}")
    console.print("[bold]Matches[/bold]")
    if counts["matches"]:
        for state, n in sorted(counts["matches"].items()):
            console.print(f"  {state:18s} {n:>4d}")
    else:
        console.print("  (no matches yet)")


@mcp_app.command("serve")
def mcp_serve(
    transport: str = typer.Option(
        "http", help="stdio (desktop clients) | http (streamable HTTP at /mcp)"
    ),
    port: int = typer.Option(8001),
    host: str = typer.Option("127.0.0.1"),
) -> None:
    """Start the MCP server (stdio or streamable-http transport)."""
    if transport == "stdio":
        from closegate_engine.mcp_server.transport import run_stdio

        run_stdio()
    elif transport in ("http", "streamable-http"):
        from closegate_engine.mcp_server.transport import run_http

        console.print(f"[green]→[/green] MCP HTTP serving on http://{host}:{port}/mcp")
        console.print("    actor identity is read from the X-Actor-Id header per request.")
        if load_settings().mcp_auth_token is not None:
            console.print("    bearer-token auth is ON (CLOSEGATE_MCP_AUTH_TOKEN).")
        run_http(host=host, port=port)
    else:
        console.print(f"[red]✗[/red] unknown transport: {transport!r} (use stdio|http)")
        raise typer.Exit(code=1)


@mcp_app.command("inspect")
def mcp_inspect() -> None:
    """List the registered tools (with tier and hints), prompts and resources."""
    import asyncio

    from rich.table import Table

    from closegate_engine.mcp_server.catalog import TIER_META_KEY
    from closegate_engine.mcp_server.server import build_app

    app_, _service = build_app()
    tools = asyncio.run(app_.list_tools())
    prompts = asyncio.run(app_.list_prompts())
    resources = asyncio.run(app_.list_resources())
    templates = asyncio.run(app_.list_resource_templates())
    console.print(
        f"[bold]MCP server: {app_.name}[/bold]  "
        f"{len(tools)} tools · {len(prompts)} prompts · "
        f"{len(resources)} resources · {len(templates)} resource templates"
    )
    table = Table(title="Tools", title_justify="left", show_lines=False)
    table.add_column("tool", style="bold")
    table.add_column("tier")
    table.add_column("hints")
    table.add_column("title")
    for t in tools:
        ann = t.annotations
        hints = []
        if ann is not None:
            if ann.read_only_hint:
                hints.append("read-only")
            if ann.destructive_hint:
                hints.append("destructive")
            if ann.idempotent_hint and not ann.read_only_hint:
                hints.append("idempotent")
            if ann.open_world_hint:
                hints.append("open-world")
        tier = (t.meta or {}).get(TIER_META_KEY, "?")
        table.add_row(t.name, tier, ", ".join(hints), t.title or "")
    console.print(table)
    console.print("\n[bold]Prompts[/bold]")
    for p in prompts:
        console.print(f"  - {p.name}: {p.description or ''}")
    console.print("\n[bold]Static resources[/bold]")
    for r in resources:
        console.print(f"  - {r.uri}")
    console.print("\n[bold]Resource templates[/bold]")
    for t in templates:
        console.print(f"  - {t.uri_template}")


# ---------------------------------------------------------------------------
# SOC 2 evidence + monitoring (M7 B.2 + B.3)
# ---------------------------------------------------------------------------


@app.command("audit-evidence-export")
def audit_evidence_export(
    since: str = typer.Option(..., help="ISO-8601 start of window (inclusive). e.g. 2026-01-01"),
    until: str = typer.Option(..., help="ISO-8601 end of window (exclusive). e.g. 2026-04-01"),
    sample_size: int = typer.Option(500, help="Audit-log sample size"),
    out: Path = typer.Option(Path("evidence.zip"), help="Path to write the zip bundle"),
) -> None:
    """Bundle the SOC 2 PBC artifacts for a window into a single zip.

    Reads from the local SQLite (audit_events, outbox_events), git
    history (policy.yaml versions), and evals/results/. No network
    access; safe to run during an audit walkthrough.

    The zip contains: audit_events_sample.csv, actors.csv,
    outbox_dead_letters.csv, policy_yaml_versions.json, eval_runs.json,
    sweeper_runs.csv, README.md (TSC mapping).
    """
    from closegate_engine.soc2 import build_evidence_bundle, write_evidence_zip

    settings = load_settings()
    db_path = Path(settings.db_path)
    if not db_path.is_file():
        console.print(f"[red]✗[/red] database not found at {db_path}")
        raise typer.Exit(code=1)

    repo_root = Path.cwd()
    bundle = build_evidence_bundle(
        db_path=db_path,
        repo_root=repo_root,
        since=since,
        until=until,
        sample_size=sample_size,
    )
    write_evidence_zip(bundle, out)
    console.print(f"[green]✓[/green] wrote {len(bundle.files)} files to {out}")
    for name, data in bundle.files.items():
        console.print(f"    · {name} ({len(data)} bytes)")


@app.command("soc2-monitor")
def soc2_monitor(
    out: Path = typer.Option(
        Path("soc2-monitor.json"),
        help="Path to write the monitor JSON artifact",
    ),
    slack_webhook: str | None = typer.Option(
        None,
        envvar="CLOSEGATE_SLACK_HOOK",
        help="Optional Slack webhook URL — posts on regression",
    ),
    fail_on_regression: bool = typer.Option(
        True,
        help="Exit with code 2 when any deterministic dimension is FAIL/MISSING",
    ),
) -> None:
    """Type 2 continuous-monitoring artifact for SOC 2 CC4.2.

    Reads ``evals/results/latest/summary.json`` + judges the
    deterministic dimensions (matching_accuracy, policy_enforcement,
    latency) against thresholds. Writes a JSON artifact + optionally
    posts to Slack on regression.

    Intended to run nightly via GitHub Actions or cron. Pairs with
    ``audit-evidence-export`` for the auditor walkthrough.
    """
    from closegate_engine.soc2 import evaluate_monitor, post_to_slack

    repo_root = Path.cwd()
    report = evaluate_monitor(repo_root)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.to_dict(), indent=2))

    for row in report.deterministic_rows:
        icon = {
            "OK": "[green]✓[/green]",
            "FAIL": "[red]✗[/red]",
            "MISSING": "[yellow]?[/yellow]",
            "SKIPPED": "[blue]·[/blue]",
        }.get(row.status, " ")
        console.print(f"  {icon} {row.dimension}: {row.status} — {row.headline}")

    if not report.overall_ok and slack_webhook:
        post_to_slack(slack_webhook, report)

    if not report.overall_ok and fail_on_regression:
        console.print(f"[red]→[/red] SOC 2 monitor failed: see {out}")
        raise typer.Exit(code=2)
    console.print(f"[green]✓[/green] monitor artifact: {out}")


# ---------------------------------------------------------------------------
# toolgate: the tool-call gate behind the Claude Code / Codex PreToolUse hook
# ---------------------------------------------------------------------------


def _toolgate_value(value: object) -> str:
    if isinstance(value, tuple):
        return "[" + ", ".join(_toolgate_value(v) for v in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


@toolgate_app.command("check")
def toolgate_check(
    path: Path = typer.Argument(..., help="Tool-gate map (YAML) to validate."),
) -> None:
    """Validate a tool-gate map and print its rules."""
    from closegate_engine.toolgate import ToolGateError, load_map

    try:
        gate_map = load_map(path)
    except ToolGateError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1) from exc
    table = Table(title=str(path), title_justify="left")
    for col in ("tool (glob)", "effect", "amount", "accounts", "require_approval", "limits"):
        table.add_column(col)
    for rule in gate_map.rules:
        limits = [f"when {p.path} {p.op} {_toolgate_value(p.value)}" for p in rule.when]
        if rule.entity is not None:
            limits.append(f"entity {rule.entity}")
        if rule.currency is not None:
            limits.append(f"currency {rule.currency}")
        if rule.value_date is not None:
            limits.append(f"value_date {rule.value_date}")
        if rule.max_amount is not None:
            limits.append(f"max_amount {rule.max_amount}")
        if rule.window is not None:
            limits.append(rule.window.text())
        if rule.redact:
            limits.extend(f"redact {p}" for p in rule.redact)
        table.add_row(
            rule.pattern if rule.index is None else f"{rule.pattern} [{rule.index}]",
            rule.effect,
            rule.amount or "—",
            ", ".join(rule.accounts) or "—",
            "yes" if rule.require_approval else "no",
            "; ".join(limits) or "—",
        )
    console.print(table)
    if gate_map.redact_patterns:
        console.print(f"Map-wide redact_patterns: {', '.join(gate_map.redact_patterns)}")
    console.print("Tools that match no rule are denied.")


@toolgate_app.command("pending")
def toolgate_pending(
    json_output: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """List tool calls waiting for a human approval."""
    from closegate_engine.toolgate import ToolGate

    with ToolGate(load_settings()) as gate:
        rows = gate.pending()
    if json_output:
        typer.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        console.print("No tool calls are waiting for approval.")
        return
    table = Table()
    for col in ("request", "audit", "ts", "actor", "tool", "reason", "fingerprint", "input"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            r["request_id"],
            str(r["audit_id"]),
            r["ts"],
            r["actor_id"],
            r["tool_name"] or "",
            r["reason"] or "",
            (r.get("fingerprint") or "")[:16],
            json.dumps(r["tool_input"])[:80],
        )
    console.print(table)


@toolgate_app.command("approve")
def toolgate_approve(
    request_id: str = typer.Argument(..., help="Request id from the gate's answer (tcr_...)."),
    rationale: str = typer.Option(..., "--rationale", help="Why you approve this call."),
) -> None:
    """Approve one held tool call, as the human in CLOSEGATE_ACTOR_ID.

    The approval covers the exact tool name and arguments the agent sent, can
    be used once and expires after 24 hours. The agent then retries the call.
    """
    import os

    from closegate_engine.domain.errors import ActorSuspended
    from closegate_engine.toolgate import ToolGate, ToolGateError

    approver = os.environ.get("CLOSEGATE_ACTOR_ID", "")
    try:
        with ToolGate(load_settings()) as gate:
            audit_id = gate.approve(request_id, approver, rationale)
    except (ToolGateError, ActorSuspended) as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]✓[/green] {request_id} approved by {approver} (audit row {audit_id}); "
        "the requester can retry the identical call once within 24 hours."
    )


@toolgate_app.command("reject")
def toolgate_reject(
    request_id: str = typer.Argument(..., help="Request id from the gate's answer (tcr_...)."),
    rationale: str = typer.Option(..., "--rationale", help="Why you reject this call."),
) -> None:
    """Reject one held tool call, as the human in CLOSEGATE_ACTOR_ID.

    The rejection is terminal: the request leaves `toolgate pending`, cannot
    then be approved, and an identical retry returns this rejection and its
    rationale instead of opening a new request. A changed call asks again.
    """
    import os

    from closegate_engine.domain.errors import ActorSuspended
    from closegate_engine.toolgate import ToolGate, ToolGateError

    rejecter = os.environ.get("CLOSEGATE_ACTOR_ID", "")
    try:
        with ToolGate(load_settings()) as gate:
            audit_id = gate.reject(request_id, rejecter, rationale)
    except (ToolGateError, ActorSuspended) as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]✓[/green] {request_id} rejected by {rejecter} (audit row {audit_id}); "
        "an identical retry returns this rejection."
    )


# ---------------------------------------------------------------------------
# actor: the operator kill switch (#81)
# ---------------------------------------------------------------------------

_BY_OPTION_HELP = "The human operator, e.g. human:controller (default: $CLOSEGATE_ACTOR_ID)."


def _actor_row(record) -> dict:
    return record.model_dump(mode="json")


@actor_app.command("suspend")
def actor_suspend(
    actor_id: str = typer.Argument(..., help="Actor to suspend, e.g. llm:recon-agent."),
    by: str = typer.Option(..., "--by", envvar="CLOSEGATE_ACTOR_ID", help=_BY_OPTION_HELP),
    reason: str = typer.Option(..., "--reason", help="Why the actor is being suspended."),
) -> None:
    """Suspend an actor: the engine refuses every state change it attempts.

    Takes effect for the next write on every transport (MCP stdio and HTTP,
    the tool-call gate, the Python API), including servers already running.
    Matches the actor proposed stay PROPOSED_MATCH and cannot be confirmed
    until it is resumed; they can still be rejected. An id the engine has not
    seen yet is registered as suspended. Writes an ACTOR_SUSPENDED audit row.
    """
    from closegate_engine.domain.errors import ActorControlError
    from closegate_engine.engine.actor_control import suspend_actor

    settings = load_settings()
    with closing(dbmod.connect(settings.db_path)) as cx:
        dbmod.apply_schema(cx)
        try:
            audit_id = suspend_actor(cx, actor_id, by=by, reason=reason)
        except ActorControlError as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1) from exc
    console.print(f"[green]✓[/green] {actor_id} suspended by {by} (audit row {audit_id}).")


@actor_app.command("resume")
def actor_resume(
    actor_id: str = typer.Argument(..., help="Suspended actor to resume."),
    by: str = typer.Option(..., "--by", envvar="CLOSEGATE_ACTOR_ID", help=_BY_OPTION_HELP),
    reason: str = typer.Option(..., "--reason", help="Why it is safe to resume the actor."),
) -> None:
    """Resume a suspended actor. Needs a human other than the actor itself.

    Writes an ACTOR_RESUMED audit row that records the suspension it lifts.
    """
    from closegate_engine.domain.errors import ActorControlError
    from closegate_engine.engine.actor_control import resume_actor

    settings = load_settings()
    with closing(dbmod.connect(settings.db_path)) as cx:
        dbmod.apply_schema(cx)
        try:
            audit_id = resume_actor(cx, actor_id, by=by, reason=reason)
        except ActorControlError as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1) from exc
    console.print(f"[green]✓[/green] {actor_id} resumed by {by} (audit row {audit_id}).")


@actor_app.command("list")
def actor_list(
    suspended: bool = typer.Option(False, "--suspended", help="Only suspended actors."),
    json_output: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """List actors with their status."""
    from closegate_engine.domain.models import ActorStatus
    from closegate_engine.engine.actor_control import list_actor_records

    settings = load_settings()
    with closing(dbmod.connect(settings.db_path)) as cx:
        dbmod.apply_schema(cx)
        records = list_actor_records(cx, status=ActorStatus.SUSPENDED if suspended else None)
    if json_output:
        typer.echo(json.dumps([_actor_row(r) for r in records], indent=2))
        return
    table = Table()
    for col in ("actor", "kind", "status", "suspended by", "suspended at", "reason"):
        table.add_column(col)
    for r in records:
        table.add_row(
            r.id,
            r.kind.value,
            r.status.value,
            r.suspended_by or "",
            r.suspended_at or "",
            r.suspension_reason or "",
        )
    console.print(table)


# ---------------------------------------------------------------------------
# access-review: periodic access reviews (#80)
# ---------------------------------------------------------------------------


@access_review_app.command("report")
def access_review_report(
    include: list[str] = typer.Option(
        [], "--include", help="External SYSTEM=FILE inventory (repeatable)."
    ),
    stale: bool = typer.Option(
        False, "--stale", help="Only identities that need review (stale or revoked)."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print JSON."),
    fail_on_stale: bool = typer.Option(
        False, "--fail-on-stale", help="Exit 2 if any identity needs review (for cron or CI)."
    ),
) -> None:
    """Inventory every identity: status, activity, effective permissions, review state.

    An identity is stale one review interval (CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS,
    default 90) after its latest keep, or after it was registered if it was
    never reviewed. Read-only: writes no audit row.
    """
    from rich.markup import escape

    from closegate_engine.domain.errors import AccessReviewError
    from closegate_engine.engine.access_review import ExternalAccess, external_inventory, inventory

    settings = load_settings()
    with closing(dbmod.connect(settings.db_path)) as cx:
        dbmod.apply_schema(cx)
        rows = inventory(cx)
        if include:
            try:
                rows += external_inventory(cx, include)
            except AccessReviewError as exc:
                typer.echo(str(exc), err=True)
                raise typer.Exit(code=1) from exc
    flagged = [r for r in rows if r.needs_review]
    if stale:
        rows = flagged
    if json_output:
        data = [r.model_dump(mode="json") for r in rows]
        if include:
            for item in data:
                item.setdefault("system", "closegate")
        typer.echo(json.dumps(data, indent=2))
    else:
        table = Table()
        if include:
            table.add_column("system")
        for col in ("actor", "kind", "status", "events", "last seen", "review", "due", "by"):
            table.add_column(col)
        for r in rows:
            if isinstance(r, ExternalAccess):
                table.add_row(
                    r.system,
                    escape(r.id),
                    escape(r.kind),
                    "revoked" if r.revoked_at else "active",
                    "-",
                    r.last_used_at.isoformat() if r.last_used_at else "never",
                    r.review_state.value,
                    r.review_due_at or "",
                    escape(r.last_reviewed_by or ""),
                )
                continue
            table.add_row(
                *(["closegate"] if include else []),
                r.id,
                r.kind.value,
                r.status.value,
                str(r.event_count),
                r.last_seen or "never",
                r.review_state.value,
                r.review_due_at or "",
                r.last_reviewed_by or "",
            )
        console.print(table)
    if fail_on_stale and flagged:
        raise typer.Exit(code=2)


@access_review_app.command("attest")
def access_review_attest(
    system: str = typer.Option("closegate", "--system", help="External decisions are audit only."),
    keep: list[str] = typer.Option(
        [], "--keep", help="Identity whose access stays (repeatable), e.g. llm:recon-agent."
    ),
    revoke: list[str] = typer.Option(
        [], "--revoke", help="Revoke access (suspends local identities only, repeatable)."
    ),
    reviewer: str = typer.Option(
        ...,
        "--reviewer",
        envvar="CLOSEGATE_ACTOR_ID",
        help="The human reviewer, e.g. human:controller (default: $CLOSEGATE_ACTOR_ID).",
    ),
    note: str = typer.Option(..., "--note", help="What was checked (ticket, evidence)."),
) -> None:
    """Attest identities' access: keep or revoke. Needs a human who is not among them.

    Writes one ACCESS_REVIEW_ATTESTED audit row per identity, in one
    transaction. Revoke suspends local identities only. Apply external changes in the source system.
    """
    from closegate_engine.domain.errors import AccessReviewError
    from closegate_engine.engine.access_review import Decision, attest

    overlap = set(keep) & set(revoke)
    if overlap:
        console.print(f"[red]✗[/red] both keep and revoke given for: {', '.join(sorted(overlap))}")
        raise typer.Exit(code=1)
    decisions = {a: Decision.KEEP for a in keep} | {a: Decision.REVOKE for a in revoke}
    settings = load_settings()
    with closing(dbmod.connect(settings.db_path)) as cx:
        dbmod.apply_schema(cx)
        try:
            audit_ids = attest(cx, decisions, reviewer=reviewer, note=note, system=system)
        except AccessReviewError as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1) from exc
    if system != "closegate":
        typer.echo(f"Audit only. Apply any access changes in {system}.")
    for (actor_id, decision), audit_id in zip(decisions.items(), audit_ids, strict=True):
        console.print(
            f"[green]✓[/green] {actor_id}: {decision.value} by {reviewer} (audit row {audit_id})."
        )


if __name__ == "__main__":
    app()
