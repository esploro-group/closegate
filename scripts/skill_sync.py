"""Render the Claude Code copy of the recon-operator skill (`make skill-sync`).

    uv run python scripts/skill_sync.py          # write .claude/skills/recon-operator/SKILL.md
    uv run python scripts/skill_sync.py --check  # exit 1 if the committed copy is stale

The source is packages/closegate_agent/src/closegate_agent/skills/recon_operator.md. The
copy is rendered with the same code the agent service uses at startup (see ADR 0007), from
the seed spec, so reviewers get the override policy and hard rules filled in.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from closegate_agent.agent.system_prompt import load_seed_spec, render_claude_code_skill

REPO = Path(__file__).resolve().parent.parent
TARGET = REPO / ".claude/skills/recon-operator/SKILL.md"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if the copy is stale")
    args = parser.parse_args()
    rendered = render_claude_code_skill(load_seed_spec(REPO))
    if args.check:
        current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if current != rendered:
            print(f"{TARGET.relative_to(REPO)} is stale; run `make skill-sync`.")
            return 1
        print(f"ok   {TARGET.relative_to(REPO)} is up to date")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(rendered, encoding="utf-8")
    print(f"Skill rendered to {TARGET.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
