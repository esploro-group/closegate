# Contributing to closegate

Thank you for the interest. closegate is **pre-1.0** and the design surface
is still settling — that shapes how contributions get reviewed.

## TL;DR

- **Small fixes (typos, docs, lint, minor bugs):** open a PR directly.
- **Anything else:** open an issue first describing the use case and the
  smallest concrete change you'd like to see. We will discuss before you
  invest time in code.
- **Large drive-by PRs without a prior issue are declined.** Not because
  the work isn't valued — because the maintainer can't responsibly merge
  large architectural changes without a design conversation.

## What we want

| ✅ Great contributions | ❌ Decline without discussion |
|---|---|
| Bug reports with a minimal reproduction | Large refactors of the gate / FSM core |
| Documentation improvements + clarifications | New top-level packages |
| Test additions that close coverage gaps | Performance optimizations that change semantics |
| New ingestion adapters (Stripe, Plaid, ERP-specific) following the existing pattern | Switching from SQLite to another DB engine |
| New `policy.yaml` starter packs for jurisdictions / industries | Renaming public APIs |
| Translations of documentation | New LLM-provider integrations beyond Claude / MCP |

## Finding and claiming work

- All open work is on the roadmap board: https://github.com/orgs/esploro-group/projects/1
- New here? Start with an issue labelled
  [`good first issue`](https://github.com/esploro-group/closegate/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).
  Issues labelled `agent-ready` name the files involved and list "Done when" criteria.
- Finance, audit or compliance background? Issues labelled
  [`domain-review`](https://github.com/esploro-group/closegate/issues?q=is%3Aissue+is%3Aopen+label%3Adomain-review)
  need no code, just your judgement. Issues labelled `research` are open questions where a
  notebook, benchmark or write-up is the contribution.
- **To claim an issue, comment on it** saying you are working on it. A maintainer will
  assign it to you. If there has been no activity for two weeks, someone else may pick it up.
- Design questions are discussed in [Discussions](https://github.com/esploro-group/closegate/discussions)
  (Ideas category for RFCs, Q&A for questions).

## Process

1. **Search existing issues** before opening a new one — duplicates are
   common and we'll just close yours pointing at the original.
2. **Open an issue** describing your use case and proposed change. Use
   the issue templates where applicable.
3. **Wait for maintainer triage.** Pre-1.0 we aim for a 5-business-day
   response. If you don't hear back in two weeks, ping the issue.
4. **Once we agree on the change**, open a PR. Keep it to one issue and
   link it with `Fixes #N`.
5. **Run the checks CI runs** before pushing (more in [`AGENTS.md`](AGENTS.md)):

   ```sh
   uv sync --frozen --all-packages
   uv run --frozen pytest -q                  # about 1,000 tests
   uv run --frozen ruff check .               # lint
   uv run --frozen ruff format --check .      # format
   cd web && npm ci && npm run build          # if you touched web/
   make docs-build                            # if you touched documentation/ (mkdocs strict build)
   ```

6. **PR description should include** the linked issue, what changed, why,
   and how you verified.

## Code style

closegate is opinionated. The non-negotiables are documented in
[`SECURITY.md`](SECURITY.md) and the engineering docs; the linting rules in
`pyproject.toml` enforce them mechanically.

| Rule | Enforced by |
|---|---|
| No `float` anywhere money/precision matters | `decimal.FloatOperation` trap in tests + review |
| No naive `datetime` in finance modules | `closegate_policy.clock.fake_now()` check + review |
| No `datetime.now()` / `utcnow()` / `time.time()` outside `closegate_policy.clock` | `tests/test_source_rules.py` |
| No `round()` on a `Decimal` (use `quantize`) | Review (hard to detect statically without types) |
| No `REAL` SQLite column for any money/price/rate/usd column | `tests/test_source_rules.py` |
| Type hints required on public functions | Planned (mypy not yet configured) |
| Docstrings on every public function | Planned (ruff D-rules not yet configured) |
| 100-char line length | ruff |

Note: `tests/test_source_rules.py` enforces the wall-clock and SQLite `REAL`
money-column rules above. `round()` on a `Decimal`, mypy, and ruff D-rules are
still enforced by review until static typing is added.

## Tests

- **Add tests for new behavior.** If you can't add a test, explain why.
- **Don't break existing tests.** If a test seems wrong, fix the test in a
  separate PR with explanation.
- **Property-based tests (Hypothesis) preferred** for invariant-bearing
  code (FSMs, gate decisions, calendar arithmetic).

## Documentation

- **Engineering docs** (`docs/`) — for integrators. Markdown, ADR format.
- **Finance-team docs** (`documentation/`, mkdocs Material) — for
  controllers, CFOs, auditors. Plain English; no Python in the non-tech
  sections.
- **Tier 1 pages** (listed in `mkdocs.yml` nav) get real content; everything
  else is a stub. If you add a new page, add a `mkdocs.yml` nav entry too.
- **Read level:** target Flesch reading score ≥ 50 (10th grade) for
  non-tech sections.

## Commit messages

We don't enforce conventional commits, but we appreciate:

- A one-line summary in imperative mood ("Add Stripe ingestion adapter")
- A body explaining *why* (not *what*) if the diff is non-trivial
- A link to the issue this closes

Co-authorship: **do not add `Co-Authored-By` lines** for tooling that
generated parts of the diff (AI assistants, codemods). Attribution is for
human contributors only.

## Security issues

**Do not open public issues for security problems.** See
[`SECURITY.md`](SECURITY.md#reporting-a-vulnerability) for the disclosure
process and timeline policy.

## Credit, and getting hired

- Every merged pull request puts you on this project's contributor wall and the [org wall](https://github.com/esploro-group), and you are credited by GitHub handle in the release notes.
- An [`integration` issue](https://github.com/search?q=org%3Aesploro-group+is%3Aissue+is%3Aopen+label%3Aintegration&type=issues) credits you on the walls of both projects it connects, and a no-code [`listing` issue](https://github.com/search?q=org%3Aesploro-group+is%3Aissue+is%3Aopen+label%3Alisting&type=issues) credits you once the list merges your entry. See [ways to contribute](https://github.com/esploro-group/.github/blob/main/notes/contributing-paths.md).
- Once you have a merged contribution, a complete GitHub profile and your own profile picture, add yourself to **[Esploro talent](https://github.com/esploro-group/talent)**, the hub where organisations find people for the new era of financial work. Your page links your merged pull requests as proof of work.

Contributions stay volunteer. Esploro doesn't broker work or take fees; organisations contact you directly.

## License

By contributing you agree your changes ship under the project's open-source
license (see [`LICENSE`](LICENSE)). If your employer holds copyright on
work-time contributions, please verify they're OK with the license before
opening the PR.

## Code of conduct

[`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) applies to all project spaces.
Short version: be respectful, be specific about technical disagreements,
and assume good faith. Report violations via the contact in `SECURITY.md`.

## Maintainership

closegate is currently solo-maintained. A formal maintainer organization
forms at v1.0. Until then, response times reflect that reality — please
be patient.

Thank you for helping closegate exist.
