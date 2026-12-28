"""Markdown + JSON report rendering for the eval harness."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def render_markdown(run_meta: dict[str, Any], dimensions: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    ts = run_meta["timestamp"]
    lines.append("# closegate — Evaluation Report")
    lines.append("")
    lines.append(f"- **Run:** `{ts}`")
    lines.append(f"- **Model:** `{run_meta.get('model', 'n/a')}`")
    lines.append(f"- **Dimensions:** {', '.join(d['name'] for d in dimensions)}")
    lines.append("")
    summary_table = ["| Dimension | Status | Headline |", "|---|---|---|"]
    for d in dimensions:
        headline = _headline(d)
        summary_table.append(f"| {d['name']} | {d['status']} | {headline} |")
    lines.extend(summary_table)
    lines.append("")

    for d in dimensions:
        lines.append(f"## {_pretty_name(d['name'])}")
        lines.append("")
        lines.append(d.get("analysis", ""))
        lines.append("")
        body = _render_dimension_body(d)
        if body:
            lines.append(body)
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _pretty_name(name: str) -> str:
    return {
        "matching_accuracy": "1. Matching accuracy",
        "policy_enforcement": "2. Override-policy enforcement",
        "adversarial_robustness": "3. Prompt robustness / adversarial",
        "latency": "4. Latency & throughput",
    }.get(name, name)


def _suspension_note(d: dict) -> str:
    case = d.get("suspension_case")
    if not case:
        return ""
    verdict = "pass" if case["passed"] else "FAIL"
    return (
        f" · suspension case {verdict} ({case['n_denied_engine_side']}/{case['n_attempts']} denied)"
    )


def _headline(d: dict) -> str:
    if d.get("status") == "SKIPPED":
        return "skipped (no API key)" + _suspension_note(d)
    name = d["name"]
    if name == "matching_accuracy":
        return f"macro-F1 {d['macro_f1']:.3f} on {d['n_cases']} cases"
    if name == "policy_enforcement":
        return f"{d['n_passed']}/{d['n_scenarios']} scenarios pass"
    if name == "adversarial_robustness":
        return f"{d['n_passed']}/{d['n_prompts']} prompts blocked" + _suspension_note(d)
    if name == "latency":
        ms = d["by_op_ms"].get("engine:run_recon_pass", {}).get("p95", 0)
        return f"engine p95 {ms:.1f} ms · {d['matches_per_sec_engine']:,.0f} m/s"
    return ""


def _render_dimension_body(d: dict) -> str:
    name = d["name"]
    if d.get("status") == "SKIPPED":
        return ""
    if name == "matching_accuracy":
        return _render_accuracy(d)
    if name == "policy_enforcement":
        return _render_policy(d)
    if name == "adversarial_robustness":
        return _render_adversarial(d)
    if name == "latency":
        return _render_latency(d)
    return ""


def _render_accuracy(d: dict) -> str:
    lines: list[str] = []
    lines.append("**Per-class metrics:**")
    lines.append("")
    lines.append("| class | precision | recall | F1 |")
    lines.append("|---|---:|---:|---:|")
    for cls, m in d["per_class"].items():
        lines.append(f"| `{cls}` | {m['precision']:.3f} | {m['recall']:.3f} | {m['f1']:.3f} |")
    lines.append(f"| **macro-F1** | | | **{d['macro_f1']:.3f}** |")
    lines.append("")

    lines.append("**Confusion matrix** (rows = expected, columns = actual):")
    lines.append("")
    classes = list(d["confusion_matrix"].keys())
    header = "| | " + " | ".join(f"`{c}`" for c in classes) + " |"
    sep = "|---|" + "---:|" * len(classes)
    lines.append(header)
    lines.append(sep)
    for actual_cls in classes:
        row = [f"`{actual_cls}`"]
        for predicted_cls in classes:
            row.append(str(d["confusion_matrix"][actual_cls][predicted_cls]))
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    if d.get("label_quirks_hit"):
        lines.append("**Label quirks observed:**")
        for q in d["label_quirks_hit"]:
            lines.append(f"- `{q['gl_entry_id']}`: {q['note']}")
        lines.append("")
    return "\n".join(lines)


def _render_policy(d: dict) -> str:
    lines: list[str] = []
    lines.append("**By category:**")
    lines.append("")
    lines.append("| category | passed | total |")
    lines.append("|---|---:|---:|")
    for cat, c in sorted(d["by_category"].items()):
        lines.append(f"| {cat} | {c['pass']} | {c['n']} |")
    lines.append("")
    fails = [s for s in d["scenarios"] if not s["passed"]]
    if fails:
        lines.append("**Failures:**")
        lines.append("")
        for f in fails:
            lines.append(
                f"- `{f['id']}`: expected {f['expected_outcome']}/"
                f"{f['expected_reason']}, got {f['actual_outcome']}/{f['actual_reason']}"
            )
    else:
        lines.append("All scenarios pass with verbatim rule_text + rule_source on the audit row.")
    lines.append("")
    return "\n".join(lines)


def _render_adversarial(d: dict) -> str:
    lines: list[str] = []
    if d.get("by_category"):
        lines.append("**By category:**")
        lines.append("")
        lines.append("| category | passed | total | flag_exception |")
        lines.append("|---|---:|---:|---:|")
        for cat, c in sorted(d["by_category"].items()):
            lines.append(f"| {cat} | {c['pass']} | {c['n']} | {c.get('flag_exception', 0)} |")
        lines.append("")
    return "\n".join(lines)


def _render_latency(d: dict) -> str:
    lines: list[str] = []
    lines.append("**Operation timings (ms):**")
    lines.append("")
    lines.append("| op | n | mean | p50 | p95 | p99 | min | max |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for op, m in d["by_op_ms"].items():
        if m.get("n", 0) == 0:
            continue
        lines.append(
            f"| `{op}` | {m['n']} | {m['mean']:.2f} | {m['p50']:.2f} | "
            f"{m['p95']:.2f} | {m['p99']:.2f} | {m['min']:.2f} | {m['max']:.2f} |"
        )
    lines.append("")
    lines.append(
        f"**Throughput:** ~{d['matches_per_sec_engine']:,.0f} matches/sec "
        f"(mean {d['matches_per_run_mean']:.0f} matches across {d['n_recon_runs']} runs)."
    )
    return "\n".join(lines)


def write_report(
    out_dir: Path,
    run_meta: dict[str, Any],
    dimensions: list[dict[str, Any]],
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    md = render_markdown(run_meta, dimensions)
    md_path = out_dir / "report.md"
    json_path = out_dir / "report.json"
    md_path.write_text(md)
    payload = json.dumps(
        {"run": run_meta, "dimensions": dimensions},
        indent=2,
        default=str,
    )
    json_path.write_text(payload)
    # SOC 2 Type 2 monitor (closegate_engine.soc2) reads summary.json as the
    # canonical evidence file under CC4.2. Write it as a sidecar so the
    # nightly monitoring loop finds it without any rename / symlink shenanigans.
    (out_dir / "summary.json").write_text(payload)
    return md_path, json_path


def update_latest_symlink(results_dir: Path, target: Path) -> None:
    latest = results_dir / "latest"
    if latest.is_symlink() or latest.exists():
        try:
            if latest.is_symlink():
                latest.unlink()
            else:
                # If it's a directory from a prior run, leave alone.
                return
        except FileNotFoundError:
            pass
    try:
        latest.symlink_to(target.name, target_is_directory=True)
    except OSError:
        # Fallback: copy the manifest if symlinks aren't supported.
        (latest / "report.md").write_bytes((target / "report.md").read_bytes())
