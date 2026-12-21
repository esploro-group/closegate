"""Skill loader: substitutes verbatim spec text into recon_operator.md.

The skill file is the canonical operator-role definition. It contains
placeholders of the form `{INJECTED_AT_LOAD: spec.X}` which we replace at
startup with the verbatim contents of the parsed MatchingSpec. If a placeholder
fails to resolve, startup fails — we never ship a system prompt with stale or
missing rule text.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from closegate_engine.config import MatchingSpec

SKILL_FILE = Path(__file__).resolve().parent.parent / "skills" / "recon_operator.md"

_PLACEHOLDER_RE = re.compile(r"\{INJECTED_AT_LOAD:\s*spec\.(\w+)\}")


def _resolve(value_name: str, spec: MatchingSpec) -> str:
    """Render a single placeholder. Lists become bullet points; strings pass through."""
    if not hasattr(spec, value_name):
        raise ValueError(
            f"recon_operator.md references {{INJECTED_AT_LOAD: spec.{value_name}}} "
            f"but MatchingSpec has no field named {value_name!r}. Update the skill "
            f"text or add the field."
        )
    value = getattr(spec, value_name)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        # Render as a numbered list with the JSON-pointer source.
        if all(isinstance(v, str) for v in value):
            return "\n".join(
                f"{i}. {text}\n   _source: matching_spec.json#/{value_name}/{i}_"
                for i, text in enumerate(value)
            )
    raise ValueError(
        f"Cannot render spec.{value_name} of type {type(value).__name__} into the skill prompt."
    )


def render_system_prompt(spec: MatchingSpec, skill_file: Path | None = None) -> str:
    """Read the skill file and substitute placeholders. Returns the final prompt.

    Raises ValueError if any placeholder fails to resolve.
    """
    path = skill_file or SKILL_FILE
    text = path.read_text()
    unresolved: list[str] = []

    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        try:
            return _resolve(name, spec)
        except ValueError as exc:
            unresolved.append(str(exc))
            return match.group(0)

    rendered = _PLACEHOLDER_RE.sub(repl, text)
    if unresolved:
        raise ValueError(
            "Failed to render system prompt; unresolved placeholders:\n  " + "\n  ".join(unresolved)
        )
    # Sanity: no leftover placeholders.
    leftover = _PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"recon_operator.md still contains unresolved placeholders: {leftover!r}")
    return rendered


# ---- Claude Code reviewer copy (`make skill-sync`) ---------------------------

CLAUDE_CODE_SKILL_DESCRIPTION = (
    "Act as the closegate agent service's strict reconciliation operator, with the exact "
    "system prompt it ships (the seed spec's override policy and hard rules filled in "
    "verbatim). Use when reviewing or testing how the shipped closegate operator behaves "
    "inside Claude Code, such as its refusals of policy-bypass requests, its tool-use "
    "heuristics or its tone. To work a close through the closegate MCP server, use the "
    "plugin's recon-operator skill instead."
)

_FRONTMATTER_RE = re.compile(r"---\n(.*?)\n---\n", re.S)
_DOLLAR_DIGIT_RE = re.compile(r"(?<!\\)\$(?=\d)")


def load_seed_spec(repo_root: Path) -> MatchingSpec:
    """Load ``seed/matching_spec.json`` the way the runtime does, with no local policy.

    ``load_matching_spec`` also reads ``policy/policy.yaml`` relative to the working
    directory when no policy path is set. Running it from the seed folder (which has no
    ``policy/``) keeps the rendered reviewer copy the same on every machine.
    """
    import contextlib

    from closegate_engine.config import EngineSettings, load_matching_spec

    seed_dir = repo_root / "seed"
    with contextlib.chdir(seed_dir):
        return load_matching_spec(
            seed_dir / "matching_spec.json", settings=EngineSettings(policy_path=None)
        )


def render_claude_code_skill(spec: MatchingSpec, skill_file: Path | None = None) -> str:
    """Render the Claude Code copy of the operator skill.

    The body is ``render_system_prompt`` (placeholders filled from ``spec``), with every
    ``$<digit>`` escaped as ``\\$<digit>`` so Claude Code does not read ``$0.18`` as an
    argument placeholder. The front matter keeps ``name``, gets a "Use when" description
    and moves the runtime's other fields under ``metadata:``.
    """
    rendered = render_system_prompt(spec, skill_file)
    match = _FRONTMATTER_RE.match(rendered)
    if not match:
        raise ValueError("recon_operator.md has no front matter")
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep and not line.startswith(" "):
            fields[key.strip()] = value.strip()
    name = fields.pop("name", "recon-operator")
    fields.pop("description", None)
    lines = ["---", f"name: {name}", f"description: {json.dumps(CLAUDE_CODE_SKILL_DESCRIPTION)}"]
    if fields:
        lines.append("metadata:")
        lines += [f"  {key}: {json.dumps(value)}" for key, value in fields.items()]
    lines += [
        "---",
        "",
        "<!-- Generated by `make skill-sync` from "
        "packages/closegate_agent/src/closegate_agent/skills/recon_operator.md and "
        "seed/matching_spec.json. Edit those, not this file. -->",
        "",
    ]
    body = _DOLLAR_DIGIT_RE.sub(r"\\$", rendered[match.end() :])
    return "\n".join(lines) + body
