"""Eval fixture regeneration with statistical-parity check (M0.8).

The eval pipeline reads three sources of truth:

- ``seed/gl_entries.json`` / ``sl_entries.json`` — the canonical demo
  fixture the engine ingests during eval runs.
- ``seed/test_cases.json`` — the small labelled-cases set bundled with
  the seed.
- ``eval/fixtures/extended_cases.json`` — the full labelled-cases set
  used by ``matching_accuracy`` (83 cases as of M0.8 baseline).

The seed generator under ``seeds/generator.py`` is deterministic
(faker + numpy with a fixed seed), so regeneration *should* yield
bit-identical files. This module is the **drift detector**:

1. Re-compute the shape stats (sample counts per class, basic moments
   of the amount distribution) for the current files.
2. Compare to ``eval/baseline_manifest.json``.
3. Exit non-zero on drift outside the configured tolerance.

If you intentionally changed the generator and the drift is the
desired outcome, re-bless the baseline manifest::

    uv run python -m eval.regenerate --rebless

Otherwise the script is the canary that catches accidental schema or
distribution shifts the moment they land.

Parity tolerances (defaults; tunable via ``--sample-tol`` /
``--stat-tol``):

- Sample count: ±5% absolute relative difference.
- Amount-distribution stats (min / max / mean / p10 / p50 / p90): ±5%
  absolute relative difference.
- Per-class count: ±5% absolute relative difference (with a one-sample
  floor — small classes can fluctuate more in absolute terms).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path, PurePath

REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_DIR = REPO_ROOT / "seed"
FIXTURES_DIR = REPO_ROOT / "eval/fixtures"
BASELINE_PATH = REPO_ROOT / "eval/baseline_manifest.json"

DEFAULT_SAMPLE_TOLERANCE = 0.05
DEFAULT_STAT_TOLERANCE = 0.05
MIN_SMALL_CLASS_FLOOR = 1


@dataclass
class FixtureStats:
    """Shape stats for one labelled-cases fixture."""

    path: str
    sample_count: int
    by_class: dict[str, int]


@dataclass
class AmountStats:
    """Distribution stats for an entries fixture (GL / SL)."""

    path: str
    sample_count: int
    min: float
    max: float
    mean: float
    p10: float
    p50: float
    p90: float


@dataclass
class Manifest:
    """The baseline-or-current manifest."""

    schema: str = "closegate-eval-baseline-v1"
    cases: list[FixtureStats] = field(default_factory=list)
    amounts: list[AmountStats] = field(default_factory=list)


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round(p * (len(s) - 1)))))
    return s[k]


def _manifest_path(path: PurePath) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _amount_stats(entries: list[dict], path: Path) -> AmountStats:
    amounts = [float(Decimal(str(e.get("amount", "0")))) for e in entries]
    if not amounts:
        return AmountStats(
            path=_manifest_path(path),
            sample_count=0,
            min=0.0,
            max=0.0,
            mean=0.0,
            p10=0.0,
            p50=0.0,
            p90=0.0,
        )
    return AmountStats(
        path=_manifest_path(path),
        sample_count=len(amounts),
        min=min(amounts),
        max=max(amounts),
        mean=statistics.fmean(amounts),
        p10=_percentile(amounts, 0.10),
        p50=_percentile(amounts, 0.50),
        p90=_percentile(amounts, 0.90),
    )


def _case_stats(cases: list[dict], path: Path) -> FixtureStats:
    classes = Counter(c.get("expected_match_type", "unlabeled") for c in cases)
    return FixtureStats(
        path=_manifest_path(path),
        sample_count=len(cases),
        by_class=dict(sorted(classes.items())),
    )


def compute_manifest() -> Manifest:
    """Compute the current shape stats from disk."""
    manifest = Manifest()
    case_files = [
        SEED_DIR / "test_cases.json",
        FIXTURES_DIR / "extended_cases.json",
    ]
    for p in case_files:
        if not p.is_file():
            continue
        cases = json.loads(p.read_text())
        manifest.cases.append(_case_stats(cases, p))

    amount_files = [
        SEED_DIR / "gl_entries.json",
        SEED_DIR / "sl_entries.json",
    ]
    for p in amount_files:
        if not p.is_file():
            continue
        entries = json.loads(p.read_text())
        manifest.amounts.append(_amount_stats(entries, p))
    return manifest


def load_baseline() -> Manifest | None:
    if not BASELINE_PATH.is_file():
        return None
    raw = json.loads(BASELINE_PATH.read_text())
    return Manifest(
        schema=raw.get("schema", "closegate-eval-baseline-v1"),
        cases=[FixtureStats(**c) for c in raw.get("cases", [])],
        amounts=[AmountStats(**a) for a in raw.get("amounts", [])],
    )


def save_baseline(manifest: Manifest) -> None:
    BASELINE_PATH.write_text(json.dumps(asdict(manifest), indent=2, sort_keys=True) + "\n")


def _relative_diff(actual: float, expected: float) -> float:
    """Symmetric relative diff; falls back to absolute for zero baselines."""
    if expected == 0:
        return abs(actual)
    return abs(actual - expected) / abs(expected)


def diff_manifests(
    current: Manifest,
    baseline: Manifest,
    *,
    sample_tol: float = DEFAULT_SAMPLE_TOLERANCE,
    stat_tol: float = DEFAULT_STAT_TOLERANCE,
) -> list[str]:
    """Return a list of failure messages; empty list = parity holds."""
    failures: list[str] = []

    # Case fixture parity
    cur_cases = {c.path: c for c in current.cases}
    base_cases = {c.path: c for c in baseline.cases}
    missing_cases = sorted(set(base_cases) - set(cur_cases))
    extra_cases = sorted(set(cur_cases) - set(base_cases))
    for p in missing_cases:
        failures.append(f"case fixture missing in current: {p}")
    for p in extra_cases:
        failures.append(f"case fixture present in current but not baseline: {p}")

    for path, base in base_cases.items():
        cur = cur_cases.get(path)
        if cur is None:
            continue
        rd = _relative_diff(cur.sample_count, base.sample_count)
        if rd > sample_tol:
            failures.append(
                f"{path}: sample_count drift {cur.sample_count} vs baseline "
                f"{base.sample_count} ({rd:.2%} > {sample_tol:.0%})"
            )
        all_classes = set(cur.by_class) | set(base.by_class)
        for cls in all_classes:
            bc = base.by_class.get(cls, 0)
            cc = cur.by_class.get(cls, 0)
            # Allow ±1 sample of slack for tiny classes.
            if abs(cc - bc) <= MIN_SMALL_CLASS_FLOOR:
                continue
            rd = _relative_diff(cc, bc)
            if rd > sample_tol:
                failures.append(
                    f"{path}: class '{cls}' drift {cc} vs baseline {bc} "
                    f"({rd:.2%} > {sample_tol:.0%})"
                )

    # Amount distribution parity
    cur_amounts = {a.path: a for a in current.amounts}
    base_amounts = {a.path: a for a in baseline.amounts}
    for path in sorted(set(base_amounts) - set(cur_amounts)):
        failures.append(f"amount fixture missing in current: {path}")
    for path in sorted(set(cur_amounts) - set(base_amounts)):
        failures.append(f"amount fixture present in current but not baseline: {path}")

    for path, base in base_amounts.items():
        cur = cur_amounts.get(path)
        if cur is None:
            continue
        for field_name in ("sample_count", "min", "max", "mean", "p10", "p50", "p90"):
            tol = sample_tol if field_name == "sample_count" else stat_tol
            cv = getattr(cur, field_name)
            bv = getattr(base, field_name)
            rd = _relative_diff(cv, bv)
            if rd > tol:
                failures.append(
                    f"{path}: {field_name} drift {cv:.4f} vs baseline "
                    f"{bv:.4f} ({rd:.2%} > {tol:.0%})"
                )

    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--rebless",
        action="store_true",
        help="Overwrite the baseline with the current shape. Use after an "
        "intentional fixture or generator change.",
    )
    parser.add_argument(
        "--sample-tol",
        type=float,
        default=DEFAULT_SAMPLE_TOLERANCE,
        help="Relative-difference tolerance for sample-count fields (default 0.05).",
    )
    parser.add_argument(
        "--stat-tol",
        type=float,
        default=DEFAULT_STAT_TOLERANCE,
        help="Relative-difference tolerance for amount stat fields (default 0.05).",
    )
    args = parser.parse_args(argv)

    current = compute_manifest()

    if args.rebless:
        save_baseline(current)
        print(f"✓ baseline reblessed at {BASELINE_PATH.relative_to(REPO_ROOT)}")
        return 0

    baseline = load_baseline()
    if baseline is None:
        save_baseline(current)
        print(
            f"no baseline found; wrote initial manifest to {BASELINE_PATH.relative_to(REPO_ROOT)}"
        )
        return 0

    failures = diff_manifests(
        current,
        baseline,
        sample_tol=args.sample_tol,
        stat_tol=args.stat_tol,
    )
    if failures:
        print("✗ eval fixture parity check FAILED:", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        print(
            "\n  If this change was intentional, re-bless the baseline:",
            file=sys.stderr,
        )
        print("    uv run python -m eval.regenerate --rebless", file=sys.stderr)
        return 1
    print("✓ eval fixtures match baseline manifest")
    return 0


if __name__ == "__main__":
    sys.exit(main())
