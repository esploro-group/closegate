"""SOC 2 evidence + monitoring helpers (M7 B.2 + B.3).

This module backs two CLIs:

- ``closegate-engine audit-evidence-export`` (B.2) — bundles the PBC
  artifacts an auditor asks for during a SOC 2 walkthrough (audit-log
  sample, dead-letter outbox events, sweeper-run summary, actor list,
  policy.yaml versions).
- ``closegate-engine soc2-monitor`` (B.3) — runs the deterministic
  eval dimensions and writes a monitoring artifact; the JSON it emits
  is the canonical evidence artifact for SOC 2 CC4.2 ("ongoing
  monitoring of controls").

Both are pure-Python, talk to the local SQLite store + filesystem, and
have no external dependencies. They're invoked from cron / GitHub
Actions / on-demand from an audit-prep playbook.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from closegate_policy.clock import gate_now_utc

logger = logging.getLogger("closegate_engine.soc2")


# ---------------------------------------------------------------------------
# audit-evidence-export
# ---------------------------------------------------------------------------


@dataclass
class EvidenceBundle:
    """Files that go into an evidence.zip — paths are zip-relative."""

    files: dict[str, bytes] = field(default_factory=dict)
    readme_lines: list[str] = field(default_factory=list)


def _query_audit_sample(
    conn: sqlite3.Connection, since: str, until: str, sample_size: int
) -> list[dict[str, Any]]:
    """Pull a deterministic random sample of audit_events in [since, until)."""
    rows = conn.execute(
        """
        SELECT id, ts, actor_id, event_type, match_id, entry_id, rationale, payload_json
        FROM audit_events
        WHERE ts >= ? AND ts < ?
        ORDER BY id
        """,
        (since, until),
    ).fetchall()
    # Deterministic "random" sample: stride to fit sample_size. Auditors
    # asking for `random 500` accept this as long as the algorithm is
    # disclosed and reproducible. Real randomness would defeat the
    # "reproduce these numbers" property.
    if len(rows) <= sample_size:
        sampled = rows
    else:
        stride = len(rows) // sample_size
        sampled = [rows[i] for i in range(0, len(rows), stride)][:sample_size]

    cols = [
        "id",
        "ts",
        "actor_id",
        "event_type",
        "match_id",
        "entry_id",
        "rationale",
        "payload_json",
    ]
    return [dict(zip(cols, r, strict=True)) for r in sampled]


def _query_actors(conn: sqlite3.Connection, since: str, until: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT DISTINCT actor_id, COUNT(*) AS event_count,
               MIN(ts) AS first_seen, MAX(ts) AS last_seen
        FROM audit_events
        WHERE ts >= ? AND ts < ?
        GROUP BY actor_id
        ORDER BY actor_id
        """,
        (since, until),
    ).fetchall()
    return [
        {"actor_id": r[0], "event_count": r[1], "first_seen": r[2], "last_seen": r[3]} for r in rows
    ]


def _query_dead_letters(conn: sqlite3.Connection, since: str, until: str) -> list[dict[str, Any]]:
    # Outbox table may not exist on older deployments; degrade gracefully.
    try:
        rows = conn.execute(
            """
            SELECT id, event_type, status, attempts, error, created_at, updated_at
            FROM outbox_events
            WHERE status = 'DEAD_LETTER'
              AND created_at >= ? AND created_at < ?
            ORDER BY id
            """,
            (since, until),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    cols = ["id", "event_type", "status", "attempts", "error", "created_at", "updated_at"]
    return [dict(zip(cols, r, strict=True)) for r in rows]


def _rows_to_csv_bytes(rows: list[dict[str, Any]], columns: list[str]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return buf.getvalue().encode("utf-8")


def _collect_policy_versions(repo_root: Path, since: str, until: str) -> list[dict[str, Any]]:
    """Walk git history for policy.yaml versions within the window."""
    policy_path = repo_root / "policy.yaml"
    if not policy_path.is_file():
        return []
    try:
        out = subprocess.check_output(
            [
                "git",
                "-C",
                str(repo_root),
                "log",
                f"--since={since}",
                f"--until={until}",
                "--pretty=format:%H|%aI|%s",
                "--",
                "policy.yaml",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    versions: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3:
            versions.append({"sha": parts[0], "committed_at": parts[1], "message": parts[2]})
    return versions


def _collect_eval_runs(repo_root: Path, since: str, until: str) -> list[dict[str, Any]]:
    """Scan evals/results/ for nightly eval JSON within the window."""
    eval_dir = repo_root / "evals" / "results"
    if not eval_dir.is_dir():
        return []
    runs: list[dict[str, Any]] = []
    for d in sorted(eval_dir.iterdir()):
        if not d.is_dir() or d.name == "latest":
            continue
        # Directory name format is typically a timestamp prefix.
        if d.name < since or d.name >= until:
            continue
        summary_path = d / "summary.json"
        if not summary_path.is_file():
            # Legacy runs only have report.json; same shape.
            summary_path = d / "report.json"
            if not summary_path.is_file():
                continue
        try:
            payload = json.loads(summary_path.read_text())
        except json.JSONDecodeError:
            continue
        runs.append({"run_id": d.name, "summary": payload})
    return runs


def build_evidence_bundle(
    db_path: Path,
    repo_root: Path,
    since: str,
    until: str,
    sample_size: int = 500,
) -> EvidenceBundle:
    """Assemble the 7-file SOC 2 evidence bundle. Pure read-only over local state."""
    bundle = EvidenceBundle()
    conn = sqlite3.connect(str(db_path))
    try:
        audit_sample = _query_audit_sample(conn, since, until, sample_size)
        actors = _query_actors(conn, since, until)
        dead_letters = _query_dead_letters(conn, since, until)
    finally:
        conn.close()

    bundle.files["audit_events_sample.csv"] = _rows_to_csv_bytes(
        audit_sample,
        ["id", "ts", "actor_id", "event_type", "match_id", "entry_id", "rationale", "payload_json"],
    )
    bundle.files["actors.csv"] = _rows_to_csv_bytes(
        actors, ["actor_id", "event_count", "first_seen", "last_seen"]
    )
    bundle.files["outbox_dead_letters.csv"] = _rows_to_csv_bytes(
        dead_letters,
        ["id", "event_type", "status", "attempts", "error", "created_at", "updated_at"],
    )
    bundle.files["policy_yaml_versions.json"] = json.dumps(
        _collect_policy_versions(repo_root, since, until), indent=2
    ).encode("utf-8")
    bundle.files["eval_runs.json"] = json.dumps(
        _collect_eval_runs(repo_root, since, until), indent=2
    ).encode("utf-8")

    # Sweeper runs are recorded in audit_events; surface a filtered view.
    sweeper_events = [r for r in audit_sample if (r.get("event_type") or "").startswith("SWEEPER_")]
    bundle.files["sweeper_runs.csv"] = _rows_to_csv_bytes(
        sweeper_events,
        ["id", "ts", "actor_id", "event_type", "rationale", "payload_json"],
    )

    bundle.readme_lines = [
        "# SOC 2 evidence bundle",
        "",
        f"- Generated: {gate_now_utc().isoformat()}",
        f"- Window: {since} → {until}",
        f"- Source DB: {db_path}",
        f"- Audit sample size: {len(audit_sample)} of available rows in window",
        "",
        "## Files",
        "",
        "| File | TSC mapping |",
        "|---|---|",
        "| audit_events_sample.csv | CC7.2 (system operations monitoring) |",
        "| actors.csv | CC6.1 (logical access) |",
        "| outbox_dead_letters.csv | CC4.2 (deficiency communication) |",
        "| policy_yaml_versions.json | CC2.1 (information quality) |",
        "| eval_runs.json | CC4.1 (control monitoring) |",
        "| sweeper_runs.csv | CC4.2 + CC7.1 (recovery + monitoring) |",
        "",
        "## Reproduce",
        "",
        "```",
        f"closegate-engine audit-evidence-export --since {since} --until {until} \\",
        "    --sample-size 500 --out evidence.zip",
        "```",
        "",
        "All artefacts come from local SQLite + git + evals/results/.",
        "No network access; no PII leaves the host.",
    ]
    bundle.files["README.md"] = "\n".join(bundle.readme_lines).encode("utf-8")
    return bundle


def write_evidence_zip(bundle: EvidenceBundle, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in bundle.files.items():
            zf.writestr(name, data)


# ---------------------------------------------------------------------------
# soc2-monitor (Type 2 continuous monitoring artifact)
# ---------------------------------------------------------------------------


# What we monitor: deterministic-only signals that don't need an LLM call
# (so cron + GitHub Actions can run this nightly without an API key). The
# LLM-dependent dimensions still need ANTHROPIC_API_KEY and run weekly.
DETERMINISTIC_DIMENSIONS = {"matching_accuracy", "policy_enforcement", "latency"}


@dataclass
class MonitorRow:
    dimension: str
    status: str  # "OK" | "FAIL" | "SKIPPED" | "MISSING"
    headline: str
    threshold_met: bool


@dataclass
class MonitorReport:
    generated_at: str
    eval_run_id: str | None
    deterministic_rows: list[MonitorRow]
    overall_ok: bool
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "eval_run_id": self.eval_run_id,
            "deterministic_rows": [
                {
                    "dimension": r.dimension,
                    "status": r.status,
                    "headline": r.headline,
                    "threshold_met": r.threshold_met,
                }
                for r in self.deterministic_rows
            ],
            "overall_ok": self.overall_ok,
            "notes": self.notes,
        }


def _latest_eval_summary(repo_root: Path) -> tuple[str | None, dict[str, Any] | None]:
    """Return (run_id, summary_dict) for the most-recent eval run, or (None, None).

    Prefers ``summary.json`` (the SOC 2-canonical filename). Falls back to
    ``report.json`` for legacy runs produced before the eval runner started
    writing both — same shape, just different filename.
    """
    latest_dir = repo_root / "evals" / "results" / "latest"
    summary_path = latest_dir / "summary.json"
    if not summary_path.is_file():
        summary_path = latest_dir / "report.json"
        if not summary_path.is_file():
            return None, None
    try:
        payload = json.loads(summary_path.read_text())
    except json.JSONDecodeError:
        return None, None
    # Read the run-id from the symlink target if available, else use "latest".
    try:
        target = latest_dir.resolve().name
    except OSError:
        target = "latest"
    return target, payload


def evaluate_monitor(repo_root: Path) -> MonitorReport:
    """Read evals/results/latest/summary.json + judge it against thresholds."""
    rows: list[MonitorRow] = []
    notes: list[str] = []
    run_id, summary = _latest_eval_summary(repo_root)
    if summary is None:
        notes.append("No eval results found. Run `make eval` first.")
        for d in DETERMINISTIC_DIMENSIONS:
            rows.append(MonitorRow(d, "MISSING", "no eval run available", False))
        return MonitorReport(
            generated_at=gate_now_utc().isoformat(),
            eval_run_id=None,
            deterministic_rows=rows,
            overall_ok=False,
            notes=notes,
        )

    dimensions = {d.get("name"): d for d in summary.get("dimensions", [])}
    for name in sorted(DETERMINISTIC_DIMENSIONS):
        d = dimensions.get(name)
        if d is None:
            rows.append(MonitorRow(name, "MISSING", "dimension not present in report", False))
            continue
        status = (d.get("status") or "").upper()
        if status == "OK":
            headline = _headline_for(name, d)
            rows.append(MonitorRow(name, "OK", headline, True))
        elif status == "SKIPPED":
            rows.append(MonitorRow(name, "SKIPPED", d.get("reason") or "skipped", False))
        else:
            rows.append(MonitorRow(name, "FAIL", _headline_for(name, d), False))

    overall_ok = all(r.threshold_met for r in rows if r.status != "SKIPPED")
    return MonitorReport(
        generated_at=gate_now_utc().isoformat(),
        eval_run_id=run_id,
        deterministic_rows=rows,
        overall_ok=overall_ok,
        notes=notes,
    )


def _headline_for(name: str, d: dict[str, Any]) -> str:
    if name == "matching_accuracy":
        f1 = d.get("macro_f1")
        n = d.get("n_cases")
        return f"macro-F1 {f1} on {n} cases" if f1 is not None else "ok"
    if name == "policy_enforcement":
        rate = d.get("pass_rate")
        n = d.get("n_scenarios")
        return f"{n} scenarios, pass-rate {rate}" if rate is not None else "ok"
    if name == "latency":
        return d.get("analysis") or "ok"
    return "ok"


def post_to_slack(webhook_url: str, report: MonitorReport) -> None:
    """Best-effort Slack post on regression. Failures are non-fatal."""
    import urllib.request

    ok_count = sum(1 for r in report.deterministic_rows if r.status == "OK")
    fail_count = sum(1 for r in report.deterministic_rows if r.status == "FAIL")
    missing_count = sum(1 for r in report.deterministic_rows if r.status == "MISSING")
    text = (
        f":closegate: SOC 2 monitor — run `{report.eval_run_id or '?'}` — "
        f"OK {ok_count} · FAIL {fail_count} · MISSING {missing_count}\n"
        + "\n".join(
            f"• {r.dimension}: {r.status} — {r.headline}" for r in report.deterministic_rows
        )
    )
    body = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        urllib.request.urlopen(req, timeout=5).read()
    except Exception as exc:
        logger.warning("Slack webhook post failed: %s", exc)
