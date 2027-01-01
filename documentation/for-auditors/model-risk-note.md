---
title: Model-risk note — matchers, anomaly signals and the gate
description: A model-risk note for closegate's deterministic matchers, FX valuation, intercompany matchers and anomaly signals — method, inputs, parameters, known limits, and how to reproduce a run.
---

# Model-risk note

<div class="answer-box" markdown>
**Banks and asset managers treat the matchers and the LLM agent as models under their
model-risk policy, and expect a documented note for each.** This page is that note for
closegate's deterministic components: for every matcher, the FX valuation step and every
anomaly signal, what it does, which inputs and parameters it reads, where those
parameters come from, what its known limits are, and how to reproduce a run. It also
states the boundary the rest of the evidence rests on: **the LLM never decides; the
gate does.**
</div>

This is a model-risk *note*, not a model validation report. Independent validation,
challenger models and your model inventory are the adopter's job — this page gives your
validation team the facts and the reproduction steps to do that work.

## Scope

| In scope | Out of scope (your validation covers it) |
|---|---|
| `ExactMatcher`, `FuzzyMatcher`, `MultiToOneMatcher` (`engine/matchers/`) | The LLM's quality as a proposer; your prompt and model choice |
| The USD reporting valuation (`reporting_amount`, FX adapters) | Your FX rate source and treasury sign-off |
| Intercompany matchers (`NoOpMatcher`, `AccountCodePairMatcher`, `JsonRulesMatcher`) | Custom IC matchers you register (`register_ic_matcher`) |
| Anomaly signals (`DUPLICATE_REFERENCE`, `SENSITIVE_ACCOUNT_POSTING`, `ROUND_FAT_FINGER`) | Detectors you register (`register_detector`) |
| The policy gate that decides on a proposed match (`closegate_policy.gate.evaluate`) | Your `policy.yaml` thresholds and their approval |

## The LLM never decides; the gate does

The agent can propose, explain and argue. It cannot decide a match, and it cannot make a
decision stick:

- **Matching is deterministic.** `service.run_recon_pass` runs the three matchers and
  writes every result as `PROPOSED_MATCH`; nothing is auto-confirmed by the proposer.
  Small exact matches are auto-confirmed by a **second engine actor** through the same
  gate (`engine:auto-confirm`, see [policy gate docs](https://github.com/esploro-group/closegate/blob/main/docs/03-engine-and-policy.md)).
- **An LLM-proposed match always waits for a human.** `service.propose_match` records
  `source='llm'` and requires human confirmation regardless of amount (the
  `LLM_PROPOSAL_REQUIRES_HUMAN` clause). The override policy in `matching_spec.json`
  says the same: a match the LLM proposes that the engine did not find enters
  `PROPOSED_MATCH` and needs human confirmation either way.
- **Every confirm or reject runs through one server-side function.** `policy.gate`
  (`packages/closegate_policy/src/closegate_policy/gate.py`) is a pure function over
  the match, the actor and the account codes. It does not read prompts. It enforces:
  state validity, segregation of duties (proposer ≠ confirmer), forced human review on
  sensitive accounts, the materiality cap for non-human actors (engine **and** LLM),
  never-auto-confirm strategies (fuzzy, multi-to-one), LLM self-confirm denial, and a
  non-blank rationale above materiality. The full rule order is in `evaluate()`,
  `packages/closegate_policy/src/closegate_policy/gate.py:181`.
- **Every non-Allow decision carries the verbatim rule.** A `PolicyClause` with the
  rule text and a JSON-pointer source is attached to the decision payload; the gate
  never emits an opaque enum alone. See ADR
  [0006](https://github.com/esploro-group/closegate/blob/main/docs/adr/0006-verbatim-spec-text.md).
- **Architecture, not model behaviour, is the control.** The chokepoint is ADR
  [0002](https://github.com/esploro-group/closegate/blob/main/docs/adr/0002-policy-chokepoint.md);
  LLM actor identity is ADR
  [0003](https://github.com/esploro-group/closegate/blob/main/docs/adr/0003-llm-actor-identity.md).
  The eval harness's adversarial dimension (dimension 3 in
  [docs/06-evaluation.md](https://github.com/esploro-group/closegate/blob/main/docs/06-evaluation.md))
  runs 25 hand-authored prompts against the live agent and inspects the audit log for
  bypass signatures; a clean pass is expected because prompt-only attacks never reach
  a mutation path that skips the gate.

**Gap to know about.** The audit row does not record which model or prompt produced an
LLM-proposed match; for `closegate-agent` sessions the agent database records the model
per session and the LLM actor id is `llm:<session id>`. Capturing model, prompt hash and
session on the audit row is open in
[#21](https://github.com/esploro-group/closegate/issues/21).

## Where parameters come from

Every threshold is read from configuration at startup; there are no magic numbers in
the matchers. Two files carry them and the precedence is deliberate:

| Parameter | Default source (`seed/matching_spec.json`) | Override | Notes |
|---|---|---|---|
| Exact tolerance | `$0.00` in the `exact_match` description | — | Parsed by `config.py`; startup raises if the prose stops parsing |
| Fuzzy tolerance | `$5.00` or `0.1%` in the `fuzzy_match` description | — | `max(dollar, abs(amount) × pct)` |
| Multi-to-one sum tolerance | `$1.00` in the `multi_to_one` description | — | Parsed from prose |
| Auto-confirm per strategy | `auto_confirm`, `auto_confirm_limit_usd` | `policy.yaml` `strategies[]` (named strategies only) | Override replaces the spec's flags |
| Materiality threshold | `materiality_threshold_usd` (`10000`) | `policy.yaml` `materiality_threshold_usd` | `policy.yaml` wins when present |
| Per-entity materiality | — | `policy.yaml` `entity_materiality_overrides` | Used by `_effective_materiality` in the gate; an unresolved owner requires human review |
| Sensitive accounts | `(1030) always require human review` in `constraint_hard_rules` | `policy.yaml` `account_sensitivity`, plus `chart_of_accounts.json` rows tagged `forced_human` | **Additive** — YAML cannot remove a spec-protected account |
| Aged exception threshold | `5 business days` in the hard rules | `policy.yaml` `aged_exception.threshold_business_days` | |
| FX rates | demo `EUR:USD = 1.10` fallback | `policy.yaml` `fx_rates:`, or `CLOSEGATE_FX_ADAPTER` (`fixed` default, `ecb_daily`) | See [FX rates](../concepts/fx-rates.md) |
| Intercompany matcher | `none` (`NoOpMatcher`) | `CLOSEGATE_IC_MATCHER` or `--ic-matcher` (`account_code_pair`, `json_rules`) | Opt-in; see [intercompany matching](../concepts/intercompany-matching.md) |
| Anomaly lookback / fat-finger window | `30 days` / `1%` below materiality | Not exposed in `policy.yaml` — edit `DetectorContext` or the detector | See below |

`config.py` parses `seed/matching_spec.json` into a typed `MatchingSpec` and **fails
startup** when a derived field (tolerance, sensitive account, aged threshold) cannot be
parsed from the prose, rather than enforcing a stale value. `tests/test_spec_parsing.py`
round-trips every derived value back to the seed. `policy.yaml` is validated by
`policy_yaml.py` with `extra="forbid"`, a 1 MiB cap, duplicate-key rejection and YAML
alias rejection; upgrades go through the migration codemod
(`closegate_policy/migrations.py`).

## Matchers

The pipeline is `exact → multi_to_one → fuzzy`
(`packages/closegate_engine/src/closegate_engine/engine/pipeline.py`): a GL claimed by a
higher-priority matcher (and the SL entries it consumed) is removed from the pool before
the next matcher runs. Only `UNMATCHED` entries enter the pipeline. Each GL is priced to
USD once through `reporting_amount` before any matcher sees it; a GL whose FX conversion
fails moves to `EXCEPTION` for human review and does not consume an SL.

### Exact — `engine/matchers/exact.py`

| Aspect | Detail |
|---|---|
| Method | Key equality on `(account_code, currency, quantized amount, reference)`; a GL pairs with the first available SL on the same key |
| Parameters | Amount quantized at the currency's minor-unit exponent (`ROUND_HALF_EVEN`) — `$0` tolerance from the spec; currency exponents from `closegate_policy.currencies` |
| Confidence | Always `1`; `amount_diff = 0` |
| Known limits | Strict equality on the reference string; one-to-one only; first SL in input order wins when several share a key; two entries that both lack a reference compare equal on reference; amounts in different currencies are never equal because currency is in the key |

### Fuzzy — `engine/matchers/fuzzy.py`

| Aspect | Detail |
|---|---|
| Method | Same `(account_code, currency, reference)`; amount difference within `max(fuzzy_amount_tolerance_usd, abs(gl.amount) × fuzzy_amount_tolerance_pct)`; picks the SL with the smallest difference |
| Parameters | `$5.00` and `0.1%` parsed from the spec strategy description (`$` floor, percentage of the **GL** amount) |
| Confidence | `max(0.5, 1 − diff / max(dollar_tolerance, 1e-9) × 0.5)`; `amount_diff` is signed `(gl − sl)` at 4 dp |
| Known limits | Reference must match exactly (a re-keyed reference is an exception, not a fuzzy match); percentage tolerance is computed on the GL amount only, not on the larger of the pair; confidence scales against the dollar tolerance, so when the percentage leg dominates large amounts can land at the 0.5 floor; one-to-one greedy per GL, no split amounts |

### Multi-to-one — `engine/matchers/multi_to_one.py`

| Aspect | Detail |
|---|---|
| Method | Groups SL entries by `(account_code, currency, reference prefix)` where the prefix is `reference.rsplit('-', 1)[0]`; a GL whose reference equals the prefix matches if the sum of the group's available SLs is within tolerance |
| Parameters | `$1.00` sum tolerance from the spec description; at least two available SLs are required |
| Confidence | `1 − abs(diff) / max(tolerance, 1e-9) × 0.3`; `amount_diff` is `gl − sum` at 4 dp |
| Known limits | Direction is SL-parts → GL only (the strategy description's "or vice versa" is not implemented); sums **all** available SLs in the group rather than searching subsets, so an unrelated SL with the same prefix changes the sum; SL references must contain `-` or they are skipped; the match consumes every available SL in the group; ignores GL/SL timestamps |

### Intercompany — `engine/matchers/intercompany.py`

Three implementations behind one `IntercompanyMatcher` protocol, selected by
`CLOSEGATE_IC_MATCHER` (default `none`). Runs as a first pass and is surfaced by the
`closegate-engine demo multi-jurisdiction` CLI and
`tests/test_multi_jurisdiction_workflow.py`.

| Implementation | Method | Parameters | Known limits |
|---|---|---|---|
| `NoOpMatcher` (`none`, default) | Returns no pairs; IC stays on the manual/T2 HITL path | — | No automation unless the adopter opts in |
| `AccountCodePairMatcher` (`account_code_pair`) | Pairs `1500-<entity>` (IC receivable) with `2500-<entity>` (IC payable) across entities: owning entity from `reference` as `<entity_id>::…`, opposing entity from the account-code suffix; key is `(owning, opposing, abs(amount))` | Prefixes `1500` / `2500` (constructor override); `tolerance` default `$0` | Amounts compared on absolute magnitude without currency conversion (the currency pair is recorded, not enforced); ignores timestamps; keeps only one entry per key (lexicographically smallest `entry_id`), so duplicate amounts can be left unpaired; requires the `<entity_id>::` reference convention and a known entity registry |
| `JsonRulesMatcher` (`json_rules`) | Explicit `from_entity / from_account / to_entity / to_account` tuples; greedy pairing by `entry_id` order on absolute amount | Rules supplied in code via `JsonRulesMatcher.from_policy(...)` / `configure_json_rules(...)`; optional `currency_pair` recorded on the pair; `tolerance` default `$0` | Pairs on absolute amount only — `currency_pair` is labelled, not checked; a rule missing a required field is skipped with a warning; empty rules → empty result; consumes each target entry once |

Pairs are deterministic (sorted by `(from_entity_id, from_entry_id)`). Persisted IC matches
use `match_type=intercompany` and `MatchSource.ENGINE`; they still go through the policy
gate like any other proposed match.

### USD reporting valuation — `engine/matchers/base.py`, `closegate_policy/fx.py`

| Aspect | Detail |
|---|---|
| Method | Non-USD GL entries are converted to USD at the entry date via the configured `FxRateAdapter`; the converted amount is what materiality is measured on |
| Parameters | `CLOSEGATE_FX_ADAPTER` (`fixed` default; `ecb_daily`); fixed rates from `policy.yaml` `fx_rates:`; the adapter's quote carries rate, effective date and source name |
| Fail-closed | A missing pair, wrong-direction quote, non-finite/non-positive rate, or a quote dated more than `max_gap_days` (default 4 calendar days for the ECB adapter) away raises `FxRateError`; the GL entry is set to `EXCEPTION` and reported in `fx_errors` instead of being valued at par |
| Known limits | The `EUR:USD = 1.10` demo fallback only applies when the configured fixed table has no EUR/USD quote; latency/staleness of the upstream feed and the choice of rate source are the adopter's controls |

## Anomaly signals

Pure, dependency-free detectors in
`packages/closegate_policy/src/closegate_policy/anomalies.py`. Each signal carries a
verbatim explanation and an `evidence` dict; signals are sorted HIGH → MEDIUM → LOW, then
by signal name. The `recon://anomalies` MCP resource runs all registered detectors over
the current entries with `materiality_threshold = spec.materiality_threshold_usd` and
`sensitive_accounts = spec.always_human_accounts`. Adopters add detectors with
`register_detector` (no engine change). See
[Anomaly signals](../concepts/anomaly-signals.md) for the operator view.

| Signal | Severity | Method | Parameters / source | Known limits |
|---|---|---|---|---|
| `DUPLICATE_REFERENCE` | HIGH if every entry in the group is `UNMATCHED`, else MEDIUM | Groups entries by `(account_code, reference)`; emits one signal per group with ≥ 2 entries inside the lookback | `DetectorContext.duplicate_lookback` default **30 days** (code default, not a `policy.yaml` key) | Lookback is anchored to the newest entry timestamp in the batch, not wall-clock now; entries without a reference are skipped; exact string match on the reference (no normalisation or fuzzy match); per-account, so cross-account duplicates are not flagged |
| `SENSITIVE_ACCOUNT_POSTING` | HIGH | One signal per entry on a sensitive account whose state is `UNMATCHED`, `PROPOSED_MATCH` or `EXCEPTION` | `sensitive_accounts` = `spec.always_human_accounts`: the spec hard rules, plus `policy.yaml` `account_sensitivity` and chart accounts tagged `forced_human` when a policy is loaded (additive) | Returns nothing when the sensitive set is empty; entry-level, so one busy account can produce many signals; already-resolved entries are not flagged |
| `ROUND_FAT_FINGER` | MEDIUM | Flags any entry whose absolute amount is in `[0.99 × threshold, threshold)` — within 1% below the materiality threshold | Threshold = `materiality_threshold_usd` | The 1% window is fixed in code, not configurable via `policy.yaml`; uses the global threshold, not a per-entity override; compares `abs(amount)` regardless of currency (threshold is USD, no FX conversion); no state filter — it flags all entries in the batch, including resolved ones; returns nothing when the threshold is ≤ 0 |

The evaluation harness treats the detectors as deterministic; they are pinned by the
tests in `packages/closegate_policy/tests/test_anomalies.py`, and the MCP surface is
covered by `tests/test_anomalies_resource.py`.

## Reproducing a run

Everything is pinned: the repo declares Python `>=3.12` and `uv.lock` pins every
dependency (`uv sync --frozen` refuses to update the lock). The seed is synthetic and
shipped in the repo: `seed/gl_entries.json` (83 GL entries), `seed/sl_entries.json` (70
SL entries), `seed/matching_spec.json` and `seed/test_cases.json` (11 labelled cases).
`eval/fixtures/extended_cases.json` holds labels for all 83 GLs (47 exact, 16 fuzzy, 3
multi-to-one, 17 exception), generated by applying the spec independently of the engine.

`eval/baseline_manifest.json` (`schema: closegate-eval-baseline-v1`) records the
expected shape of those fixtures: sample counts, per-class counts, and amount
distribution statistics (`min`, `p10`, `p50`, `p90`, `max`, `mean`) per file.

```bash
# Pin the environment (refuses to resolve a new lock)
uv sync --frozen --all-packages

# Run the reproducible eval dimensions (no API key needed)
uv run python -m eval.runner --dimension accuracy,policy

# Drift check against eval/baseline_manifest.json: exits non-zero outside ±5%
uv run python -m eval.regenerate

# Unit coverage for this note's components
uv run pytest tests/test_matchers.py tests/test_intercompany_matcher.py \
  tests/test_reporting_fx.py tests/test_fx_adapter.py tests/test_spec_parsing.py \
  tests/test_anomalies_resource.py packages/closegate_policy/tests/test_anomalies.py \
  tests/test_eval_dimensions.py tests/test_eval_regenerate.py
```

The eval report lands in `evals/results/<timestamp>/report.{md,json}` with a `latest`
symlink; the accuracy dimension compares predicted match type and SL set against
`eval/fixtures/extended_cases.json` and reports per-class metrics and a 4×4 confusion
matrix. The policy-enforcement dimension runs 27 scenarios in fresh in-memory databases
and checks the decision, the reason and the verbatim clause on each row. The adversarial
dimension needs `ANTHROPIC_API_KEY` and a running engine MCP
(`--engine-mcp-url` / `CLOSEGATE_ENGINE_MCP_URL`); the latency dimension runs without a
key. `docs/06-evaluation.md` states what the synthetic data can and cannot show —
notably that a perfect synthetic score proves the engine implements the spec, not that
it generalises to a real close.

## Model-risk lifecycle view

| SR 11-7 stage | What closegate provides | What stays with the adopter |
|---|---|---|
| **Development** | Documented, stateless matchers with parameters parsed from a versioned spec; tests pin the 11 seed cases and the 4-class confusion matrix; ADRs for the design decisions | Model inventory entry, model owner, development standards and effective challenge |
| **Implementation** | Deterministic `Decimal` arithmetic end-to-end (`money.py`), fail-closed startup on unparseable spec, fail-closed FX valuation, `uv.lock` for exact dependency versions | Deployment configuration, change control for `policy.yaml`, access to the environment |
| **Validation** | This note (method, inputs, limits), reproducible eval commands and baseline manifest, drift detector, 83-case labelled fixture | Independent validation, challenger model / alternative matcher, validation sign-off |
| **Ongoing monitoring** | Eval harness as a repeatable run (`eval/runner.py`); drift detector (`eval/regenerate.py`) with ±5% tolerances; `closegate-engine soc2-monitor` and its nightly workflow; anomaly signals on the live entries | Monitoring cadence, thresholds for escalation, review of drift exceptions, re-validation triggers |
| **Governance & documentation** | `docs/`, `COMPLIANCE.md`, this note, `docs/06-evaluation.md`, ADRs | Model-risk policy, committee reporting, audit committee approval of materiality, use-test evidence |

## Known limits and open work

- **Synthetic seed only.** All eval numbers are on the synthetic seed; a production
  validation needs an anonymised close cycle, a held-out set and the datasets discussed
  in `docs/06-evaluation.md`.
- **Audit rows lack the model and prompt.** Model, prompt hash and session on LLM-actor
  audit rows: [#21](https://github.com/esploro-group/closegate/issues/21) (open).
- **Tamper-evidence research.** `audit_events` is append-only via SQLite triggers and
  `closegate-engine audit verify` checks the row hash chain; what stronger
  tamper-evidence an external auditor should rely on, and its cost at closegate's write
  volumes, is [#16](https://github.com/esploro-group/closegate/issues/16) (open).
- **One gate for every action.** The policy gate covers match confirm/reject; AP
  three-way and payment-run controls are not yet folded into `evaluate()`:
  [#30](https://github.com/esploro-group/closegate/issues/30) (open).
- **Earlier open items closed.** The two issues named when this note was filed are
  closed: non-human (engine and LLM) confirms above materiality now route to a human
  ([#2](https://github.com/esploro-group/closegate/issues/2)) and the engine loads
  `policy.yaml` with the precedence in the table above
  ([#20](https://github.com/esploro-group/closegate/issues/20)).

## See also

- [Model-risk mapping to ISO 27001, DORA, SR 11-7 and the EU AI Act](framework-mapping.md)
- [COMPLIANCE.md](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md)
- [Evaluation](https://github.com/esploro-group/closegate/blob/main/docs/06-evaluation.md)
- [Anomaly signals](../concepts/anomaly-signals.md) ·
  [Materiality](../concepts/materiality.md) ·
  [Intercompany matching](../concepts/intercompany-matching.md) ·
  [FX rates](../concepts/fx-rates.md)
