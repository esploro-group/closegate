"""Skill sync: the Claude Code skill must be the rendered copy of the runtime canonical.

`make skill-sync` renders `.claude/skills/recon-operator/SKILL.md` from
`recon_operator.md` with the same placeholder code the agent service runs at startup
(ADR 0007), escapes `$<digit>` and rewrites the front matter. If this test fails, edit
the canonical (or the seed spec), then re-run `make skill-sync`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from closegate_agent.agent.system_prompt import (
    load_seed_spec,
    render_claude_code_skill,
    render_system_prompt,
)

REPO = Path(__file__).resolve().parent.parent
CANONICAL = REPO / "packages/closegate_agent/src/closegate_agent/skills/recon_operator.md"
CLAUDE_CODE = REPO / ".claude/skills/recon-operator/SKILL.md"
PLUGIN_SKILL = REPO / "skills/recon-operator/SKILL.md"


def _frontmatter(text: str) -> dict[str, object]:
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match, "no front matter"
    data = yaml.safe_load(match.group(1))
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def committed() -> str:
    if not CLAUDE_CODE.exists():
        pytest.fail("Claude Code skill copy is missing. Run `make skill-sync`.")
    return CLAUDE_CODE.read_text(encoding="utf-8")


def test_claude_code_copy_is_the_rendered_canonical(committed: str) -> None:
    assert committed == render_claude_code_skill(load_seed_spec(REPO)), (
        "The Claude Code skill has drifted from the canonical. Edit "
        "packages/closegate_agent/src/closegate_agent/skills/recon_operator.md, then run "
        "`make skill-sync`."
    )


def test_rendered_copy_has_no_placeholders_or_bare_dollar_digits(committed: str) -> None:
    assert "{INJECTED_AT_LOAD:" not in committed
    assert not re.search(r"(?<!\\)\$\d", committed)


def test_rendered_copy_carries_the_spec_rule_text(committed: str) -> None:
    spec = load_seed_spec(REPO)
    assert spec.override_policy in committed
    for rule in spec.constraint_hard_rules:
        assert re.sub(r"\$(?=\d)", r"\\$", rule) in committed


def test_body_matches_the_runtime_prompt_apart_from_escapes(committed: str) -> None:
    runtime = render_system_prompt(load_seed_spec(REPO))
    runtime_body = runtime.split("\n---\n", 1)[1].lstrip("\n")
    copy_body = committed.split("\n---\n", 1)[1].split("-->\n", 1)[1].lstrip("\n")
    assert copy_body.replace("\\$", "$") == runtime_body


def test_front_matter_is_valid_and_distinct_from_the_plugin_skill(committed: str) -> None:
    fields = _frontmatter(committed)
    assert set(fields) == {"name", "description", "metadata"}
    assert fields["name"] == "recon-operator"
    description = str(fields["description"])
    assert "Use when" in description
    assert description != _frontmatter(PLUGIN_SKILL.read_text(encoding="utf-8"))["description"]
    metadata = fields["metadata"]
    assert isinstance(metadata, dict)
    assert {"version", "audience", "spec_source", "stance"} <= set(metadata)


def test_drift_is_detected(tmp_path: Path) -> None:
    edited = tmp_path / "recon_operator.md"
    edited.write_text(CANONICAL.read_text(encoding="utf-8") + "\nNew rule.\n", encoding="utf-8")
    spec = load_seed_spec(REPO)
    assert render_claude_code_skill(spec, edited) != render_claude_code_skill(spec)
