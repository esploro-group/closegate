"""eval.regenerate — fixture parity check tests."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

from eval import regenerate

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_manifest_path_uses_forward_slashes_on_windows():
    root = PureWindowsPath(r"C:\closegate")
    with patch.object(regenerate, "REPO_ROOT", root):
        path = regenerate._manifest_path(root / r"eval\fixtures\extended_cases.json")
    assert path == "eval/fixtures/extended_cases.json"


def test_compute_manifest_returns_known_fields():
    """Smoke: the manifest carries cases + amounts with expected file paths."""
    manifest = regenerate.compute_manifest()
    case_paths = {c.path for c in manifest.cases}
    amount_paths = {a.path for a in manifest.amounts}
    assert all("\\" not in path for path in case_paths | amount_paths)
    assert "seed/test_cases.json" in case_paths
    assert "eval/fixtures/extended_cases.json" in case_paths
    assert "seed/gl_entries.json" in amount_paths
    assert "seed/sl_entries.json" in amount_paths


def test_baseline_exists_and_matches_current():
    """The bundled baseline must match current fixtures — the canary test."""
    baseline = regenerate.load_baseline()
    assert baseline is not None, (
        "eval/baseline_manifest.json missing — run "
        "`python -m eval.regenerate --rebless` to seed it."
    )
    current = regenerate.compute_manifest()
    failures = regenerate.diff_manifests(current, baseline)
    assert failures == [], (
        "Baseline drift detected; re-bless intentionally if expected:\n  " + "\n  ".join(failures)
    )


def test_diff_detects_sample_count_drift():
    """Inject a +20% sample count and confirm the check fires."""
    baseline = regenerate.load_baseline()
    assert baseline is not None
    # Mutate a deep copy.
    raw = json.loads(json.dumps(asdict(baseline)))
    mutated = regenerate.Manifest(
        schema=raw["schema"],
        cases=[regenerate.FixtureStats(**c) for c in raw["cases"]],
        amounts=[regenerate.AmountStats(**a) for a in raw["amounts"]],
    )
    mutated.cases[0].sample_count = int(mutated.cases[0].sample_count * 1.20)
    failures = regenerate.diff_manifests(mutated, baseline)
    assert any("sample_count drift" in f for f in failures)


def test_diff_detects_class_balance_drift():
    """If a class swings by more than the floor and tolerance, fail."""
    baseline = regenerate.load_baseline()
    assert baseline is not None
    raw = json.loads(json.dumps(asdict(baseline)))
    mutated = regenerate.Manifest(
        schema=raw["schema"],
        cases=[regenerate.FixtureStats(**c) for c in raw["cases"]],
        amounts=[regenerate.AmountStats(**a) for a in raw["amounts"]],
    )
    # Find the extended_cases entry; it's the larger fixture.
    target = next(c for c in mutated.cases if "extended_cases" in c.path)
    target.by_class["exact_match"] = int(target.by_class["exact_match"] * 1.50)
    failures = regenerate.diff_manifests(mutated, baseline)
    assert any("drift" in f and "exact_match" in f for f in failures)


def test_diff_detects_amount_distribution_drift():
    """Mean amount drift outside tolerance fires."""
    baseline = regenerate.load_baseline()
    assert baseline is not None
    raw = json.loads(json.dumps(asdict(baseline)))
    mutated = regenerate.Manifest(
        schema=raw["schema"],
        cases=[regenerate.FixtureStats(**c) for c in raw["cases"]],
        amounts=[regenerate.AmountStats(**a) for a in raw["amounts"]],
    )
    mutated.amounts[0].mean = mutated.amounts[0].mean * 1.5
    failures = regenerate.diff_manifests(mutated, baseline)
    assert any("mean drift" in f for f in failures)


def test_diff_tolerates_within_5pct():
    """Tiny drifts under the tolerance must NOT fire."""
    baseline = regenerate.load_baseline()
    assert baseline is not None
    raw = json.loads(json.dumps(asdict(baseline)))
    mutated = regenerate.Manifest(
        schema=raw["schema"],
        cases=[regenerate.FixtureStats(**c) for c in raw["cases"]],
        amounts=[regenerate.AmountStats(**a) for a in raw["amounts"]],
    )
    # 2% mean drift is under the 5% tolerance.
    mutated.amounts[0].mean = mutated.amounts[0].mean * 1.02
    failures = regenerate.diff_manifests(mutated, baseline)
    assert failures == []


def test_diff_detects_missing_fixture():
    """If a fixture vanishes, parity fails loudly."""
    baseline = regenerate.load_baseline()
    assert baseline is not None
    mutated = regenerate.Manifest(
        schema=baseline.schema,
        cases=[],  # drop everything
        amounts=baseline.amounts[:],
    )
    failures = regenerate.diff_manifests(mutated, baseline)
    assert any("missing in current" in f for f in failures)
