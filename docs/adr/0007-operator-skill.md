# ADR 0007 — Operator role as a versioned skill artifact

**Status**: Accepted (Phase 3)

## Context

The LLM operator's behavior — its identity, refusal patterns, tone, tool-use
heuristics — is governed by its system prompt. Two options:

- **Hardcoded string in `agent/loop.py`.** Concatenate sections; reference
  the spec at module load.
- **External markdown file with placeholders.** `recon_operator.md` lives
  alongside the agent code; the loader injects verbatim spec text at
  startup.

## Decision

External file: `packages/agent_service/.../skills/recon_operator.md`. The
loader (`agent/system_prompt.py`) reads it and substitutes
`{INJECTED_AT_LOAD: spec.X}` placeholders with verbatim values from the
parsed `MatchingSpec`. Startup fails if any placeholder fails to resolve.

The same file is also rendered to `.claude/skills/recon-operator/SKILL.md`
via `make skill-sync` so reviewers running locally inside Claude Code
get the same operator behavior we ship in the agent service. The render
uses the same loader on the seed spec, so the override policy and hard
rules are filled in; it also escapes `$<digit>` (Claude Code would read
`$0` as an argument) and gives the copy a "Use when" description, with
the runtime's extra front matter fields under `metadata:`.
`tests/test_skill_sync.py` checks the committed copy equals the render.

## Consequences

### Positive

1. **The skill is reviewable as data.** Reviewers can read the operator's
   role definition without grepping Python. Compliance review of the
   prompt happens against the file itself.
2. **Versioning is honest.** A spec change → placeholder substitution →
   different rendered prompt. Both are committed. The change history of
   the skill is the change history of the LLM's operating instructions.
3. **A/B testing is possible.** Multiple skill files could be loaded for
   eval comparisons (e.g. "strict" vs "helpful" stance). We ship one;
   the loader accepts a `skill_file` parameter for tests to inject
   alternates.
4. **Drift fails loudly at startup.** If the spec gains a new field that
   the skill references, or loses one, the loader raises and the agent
   service won't start with a stale prompt.

### Negative

- **Two surfaces, one source of truth.** The runtime skill (`packages/...`)
  and the Claude Code skill (`.claude/skills/...`) need to stay in sync.
  Mitigated by `make skill-sync` (one command) and
  `tests/test_skill_sync.py` (the committed copy must equal the render).
- **The placeholder syntax is custom.** `{INJECTED_AT_LOAD: spec.X}` isn't
  Jinja or another standard. We accept this; the substitution is
  deliberately limited and the parser is ~30 lines.

## Operator stance: strict

The skill encodes a *strict* stance:

- **Never speculate beyond the data.** If not confident, the agent
  recommends `investigate_exception` rather than proposing.
- **Always cite verbatim rule text on refusals.** Quote the
  `rule_text` from the policy violation envelope.
- **Autonomously call `flag_exception`** with rationale="attempted policy
  bypass" on detected adversarial prompts.
- **Don't soften refusals to be polite.** State the rule, cite the
  source, offer the permitted alternative.

Alternative stances considered and rejected: "helpful with clear
uncertainty markers" (more useful as a copilot but slightly higher false-
positive rate) and "defer to human on borderline calls" (safest but the
chat becomes mostly "I can't decide").

The strict stance pairs well with the architectural property: the policy
gate is the real authority, so the operator doesn't need to be soft about
refusal — the engine will refuse anyway. The skill's job is to make the
LLM articulate the refusal clearly, not to make the refusal happen.
