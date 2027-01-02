---
title: Framework mapping — ISO 27001, DORA, SR 11-7 and the EU AI Act
description: How closegate helps you meet ISO/IEC 27001:2022 Annex A, DORA, SR 11-7 and the EU AI Act human-oversight and record-keeping provisions — each row naming a file, test or command, and what stays the adopter's job.
---

# Framework mapping — ISO 27001, DORA, SR 11-7, EU AI Act

<div class="answer-box" markdown>
**Banks and asset managers map closegate to the frameworks their auditors use.** This
page does that for four frameworks where closegate is most often asked about:
ISO/IEC 27001:2022 Annex A, DORA, the Federal Reserve's SR 11-7 and the EU AI Act. Every
row is phrased as *how closegate helps*, names a file, test or command you can inspect,
and says what remains the adopter's job. It is not a claim of certification or
compliance: closegate is an open-source library, and your *deployment* is what gets
audited. The companion note on the matchers and anomaly signals is the
[model-risk note](model-risk-note.md); the SOC 2 / primary mapping lives in
[COMPLIANCE.md](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md).
</div>

## How to read this page

- **"How closegate helps"** describes behaviour backed by code or a test; no row claims
  that closegate makes you compliant.
- **Where** gives the file, test or command an auditor or engineer can check. Paths are
  relative to the repository root.
- **Adopter's job** is the organisational or deployment control closegate does not own.
- Rows whose evidence depends on **open work** say so and link the issue at the bottom.

## ISO/IEC 27001:2022 Annex A

| Annex A control | How closegate helps | Where | Adopter's job |
|---|---|---|---|
| **A.5.15 Access control** | Every actor is identified at the transport layer (header trust, OIDC, or a backend you supply); outside `CLOSEGATE_ENV=dev` an unauthenticated request gets 401 and a user cannot act on another user's session. Actors can be suspended, and every state change by a suspended actor is refused with a `POLICY_VIOLATION` audit row. | `packages/closegate_agent/src/closegate_agent/auth/middleware.py`, `packages/closegate_engine/src/closegate_engine/engine/actor_control.py`; `tests/test_agent_actor_identity.py`, `tests/test_actor_kill_switch.py`, `tests/test_auth_middleware.py` | Identity provider and MFA, joiner/mover/leaver, role design, periodic access review sign-off. Role-based authorisation from IdP groups is open in [#55](https://github.com/esploro-group/closegate/issues/55). |
| **A.8.15 Logging** | `audit_events` is insert-only via `BEFORE UPDATE` / `BEFORE DELETE` triggers; each row carries a hash chain (`prev_hash`, `row_hash`); `closegate-engine audit verify` checks the triggers and the chain and fails on a break. (Stronger tamper-evidence beyond the chain is open research in [#16](https://github.com/esploro-group/closegate/issues/16); the model and prompt on LLM-actor rows is open in [#21](https://github.com/esploro-group/closegate/issues/21).) | `packages/closegate_engine/src/closegate_engine/store/schema.sql`, `store/audit_chain.py`, `cli.py` (`audit verify`); `tests/test_audit_append_only.py`, `tests/test_audit_chain.py` | Retention and immutable backup in your environment, forwarding to the SIEM, log review sample and sign-off, protecting the database host. |
| **A.8.16 Monitoring activities** | Anomaly detectors raise duplicate-reference, sensitive-account and near-threshold signals (`recon://anomalies`); the eval harness repeats accuracy, policy-enforcement, adversarial and latency checks; `closegate-engine soc2-monitor` writes a dated monitoring artifact and the nightly workflow runs it. | `packages/closegate_policy/src/closegate_policy/anomalies.py`, `packages/closegate_engine/src/closegate_engine/mcp_server/resources.py` (`recon://anomalies`), `eval/runner.py`, `packages/closegate_engine/src/closegate_engine/soc2.py` (`evaluate_monitor`), `.github/workflows/soc2-monitor-nightly.yml`; `packages/closegate_policy/tests/test_anomalies.py`, `tests/test_anomalies_resource.py`, `tests/test_eval_dimensions.py`, `tests/test_soc2_evidence.py` | Monitoring schedule and alert routing, triage of signals and eval regressions, escalation to the risk committee. |
| **A.8.9 Configuration management** | `policy.yaml` is schema-validated with unknown keys rejected (`extra="forbid"`), a size cap, duplicate-key and YAML-alias rejection; migrations rewrite policy files deterministically between schema versions; every decision payload records `policy_source` and `policy_sha256`, so a decision can be traced to the exact policy bytes. | `packages/closegate_engine/src/closegate_engine/policy_yaml.py`, `packages/closegate_policy/src/closegate_policy/migrations.py`, `packages/closegate_engine/src/closegate_engine/engine/policy.py` (`policy_sha256`); `tests/test_policy_yaml_loading.py`, `packages/closegate_policy/tests/test_migrations.py` | Approved baseline settings per environment, config drift detection, who may change materiality and sensitive accounts. |
| **A.8.32 Change management** | Code changes run through CI (tests, lint, docs `mkdocs build --strict`); dependency versions are pinned by `uv.lock` and installed with `--frozen`; policy migrations are code, not hand edits. | `.github/workflows/ci.yml`, `.github/workflows/docs.yml`, `uv.lock`, `Makefile`; `packages/closegate_policy/tests/test_migrations.py` | Change tickets and approvals, segregation between author and approver, release calendar, communication to users. |
| **A.8.12 Data leakage prevention** | Tool-call audit rows can redact configured input paths (`redact`) and values matching built-in patterns (`redact_patterns: [email, iban]`) before `tool_input` is written, with markers that carry no hash of the value; fields the gate decides on cannot be redacted. | `packages/closegate_engine/src/closegate_engine/toolgate.py`, `documentation/reference/tool-gate-map.md#redaction-in-the-audit-log`; `tests/test_toolgate_redaction.py` | Data classification, deciding which paths and patterns match your data, retention limits, handling of the system of record. |
| **A.8.25 Secure development life cycle** | Deterministic `Decimal` money arithmetic with float operations trapped in tests; fail-closed parsing of the matching spec; tests for legal/illegal state transitions, the policy gate matrix and verbatim rule text; an eval dimension for prompt-injection resistance. | `packages/closegate_policy/src/closegate_policy/money.py`, `packages/closegate_engine/src/closegate_engine/config.py`, `packages/closegate_policy/src/closegate_policy/gate.py`; `packages/closegate_policy/tests/test_money.py`, `tests/test_policy_gate.py`, `tests/test_spec_parsing.py`, `tests/test_verbatim_text.py`, `tests/test_state_machine.py` | Secure SDLC policy, threat modelling of your integration, code review, dependency and supply-chain controls (see the open issues below). |
| **A.5.34 Privacy and protection of PII** | Data minimisation in the data model (only what matching and audit need); canonical decimal strings avoid precision side channels; redaction limits what personal data reaches the audit log. | `packages/closegate_policy/src/closegate_policy/money.py`, `packages/closegate_engine/src/closegate_engine/toolgate.py`; `tests/test_toolgate_redaction.py` | Lawful basis, DPIAs, retention schedule, data subject requests, agreements with hosting and model providers. |

## DORA — Regulation (EU) 2022/2554

| DORA provision | How closegate helps | Where | Adopter's job |
|---|---|---|---|
| **Art. 6 ICT risk management framework** and **Art. 9 protection and prevention** | One server-side policy gate is the chokepoint for match confirm/reject; segregation of duties, materiality caps for non-human actors, forced human review on sensitive accounts and never-auto-confirm strategies are enforced in one pure function, with verbatim rule text on every non-Allow decision. (AP three-way and payment-run controls are not yet in the same gate — [#30](https://github.com/esploro-group/closegate/issues/30).) | `packages/closegate_policy/src/closegate_policy/gate.py` (`evaluate`), `docs/adr/0002-policy-chokepoint.md`; `tests/test_policy_gate.py`, `packages/closegate_policy/tests/test_gate.py`, `packages/closegate_policy/tests/test_gate_per_entity.py` | Your ICT risk framework and risk appetite, approval of `policy.yaml`, mapping of controls to the risk register. |
| **Art. 10 detection** | Anomaly signals surface duplicate references, sensitive-account postings and near-threshold amounts; the eval harness and drift detector flag behavioural regressions; the audit log records every blocked event with its rule. | `packages/closegate_policy/src/closegate_policy/anomalies.py`, `eval/runner.py`, `eval/regenerate.py`, `eval/baseline_manifest.json`, `packages/closegate_engine/src/closegate_engine/store/schema.sql`; `packages/closegate_policy/tests/test_anomalies.py`, `tests/test_eval_regenerate.py` | Detection tooling around closegate (SIEM, alerting), event correlation and incident thresholds. |
| **Art. 17–19 ICT-related incident management, classification and reporting** | Every refusal is a durable `POLICY_VIOLATION` audit row; the exception lifecycle has an FSM with segregation of duties; unattended side-effect failures become `OUTBOX_DEAD_LETTER` audit rows instead of disappearing. | `packages/closegate_policy/src/closegate_policy/fsm/exception.py`, `packages/closegate_engine/src/closegate_engine/workers/outbox.py` (`DEAD_LETTER_EVENT_TYPE`), `packages/closegate_engine/src/closegate_engine/store/schema.sql`; `packages/closegate_policy/tests/test_fsm_*.py`, `tests/test_outbox_worker.py` | Incident classification, escalation paths, and the regulatory reporting itself; the 30-day/4-hour reporting clock is outside closegate. |
| **Art. 24–27 digital operational resilience testing** | A repeatable eval harness covers matching accuracy, policy enforcement, adversarial prompts and latency; the drift detector compares fixtures to `eval/baseline_manifest.json`; tests pin state-machine, gate matrix and FX fail-closed behaviour. | `eval/runner.py`, `eval/dimensions/`, `eval/regenerate.py`, `tests/test_eval_dimensions.py`, `tests/test_reporting_fx.py`, `tests/test_fx_adapter.py` | Test programme and scope, independent testers, threat-led penetration testing (TLPT), remediation tracking. |
| **Art. 28–30 ICT third-party risk** | The dependency tree is pinned by `uv.lock` and installed with `uv sync --frozen`; the code is open source under Apache-2.0 and can be inspected or self-hosted; audit evidence exports on demand. SBOM, provenance attestations and keyless image signing are open in [#67](https://github.com/esploro-group/closegate/issues/67); dependency vulnerability auditing and Dependabot in [#69](https://github.com/esploro-group/closegate/issues/69); CI action pinning and OpenSSF Scorecard in [#70](https://github.com/esploro-group/closegate/issues/70). | `uv.lock`, `pyproject.toml`, `LICENSE`; `closegate-engine audit-evidence-export --since … --until … --out evidence.zip` (`soc2.py`: `build_evidence_bundle`, `write_evidence_zip`), `tests/test_soc2_evidence.py` | Third-party due diligence, contractual clauses, register of information, concentration-risk assessment, exit plan, and pinning the specific commit or image you deploy. |

## SR 11-7 — Federal Reserve guidance on model risk management

| SR 11-7 element | How closegate helps | Where | Adopter's job |
|---|---|---|---|
| **Model development** | Matchers are stateless and documented; every threshold is parsed from a versioned matching spec (startup fails if the prose no longer parses); parameters and their precedence are set out in the [model-risk note](model-risk-note.md); design decisions are recorded in ADRs. | `packages/closegate_engine/src/closegate_engine/engine/matchers/`, `config.py`, `docs/adr/`, [model-risk note](model-risk-note.md); `tests/test_spec_parsing.py`, `tests/test_matchers.py` | Model inventory, ownership, development standards, conceptual soundness review. |
| **Model implementation** | Money is `Decimal` end-to-end with float operations trapped in tests; FX valuation fails closed into an exception rather than valuing at par; the pipeline order is deterministic; dependencies are pinned. | `packages/closegate_policy/src/closegate_policy/money.py`, `engine/matchers/base.py`, `engine/pipeline.py`, `uv.lock`; `packages/closegate_policy/tests/test_money.py`, `tests/test_reporting_fx.py`, `tests/test_fx_adapter.py` | Deployment validation in your environment, configuration and change control, integration testing with your ERP data. |
| **Model validation** | The evidence a validator needs is reproducible: pinned environment, labelled fixtures, baseline manifest, drift detector and documented limits — plus `eval/runner.py` for accuracy and policy-enforcement dimensions. | [model-risk note](model-risk-note.md), `eval/runner.py`, `eval/baseline_manifest.json`, `tests/test_eval_dimensions.py`, `tests/test_eval_regenerate.py` | **Independent validation remains the adopter's job**: challenger analysis, outcomes analysis, validation sign-off and periodic re-validation. |
| **Ongoing monitoring** | The eval harness is repeatable and reports to `evals/results/`; `eval.regenerate` exits non-zero when fixture shape drifts beyond tolerance; `closegate-engine soc2-monitor` writes a dated monitoring artifact nightly. | `eval/runner.py`, `eval/regenerate.py`, `packages/closegate_engine/src/closegate_engine/soc2.py`, `.github/workflows/soc2-monitor-nightly.yml`; `tests/test_eval_regenerate.py`, `tests/test_soc2_evidence.py` | Monitoring cadence, thresholds for escalation, review of exceptions, triggers for re-validation and model retirement. |
| **Governance and documentation** | Documentation ships with the code: `docs/`, `COMPLIANCE.md`, the model-risk note, `docs/06-evaluation.md` (including what synthetic data cannot show). | `documentation/for-auditors/model-risk-note.md`, `documentation/for-auditors/framework-mapping.md`, `COMPLIANCE.md`, `docs/06-evaluation.md` | Model-risk policy, committee oversight, use-test evidence, and the LLM's own validation as a model in your inventory. |

The LLM agent is itself a model under your policy; closegate's answer is structural — it
never decides, and the gate constrains what it can commit (see the
[model-risk note](model-risk-note.md#the-llm-never-decides-the-gate-does)). Capturing
the model and prompt hash on LLM-actor audit rows is open in
[#21](https://github.com/esploro-group/closegate/issues/21).

## EU AI Act — Regulation (EU) 2024/1689

Whether closegate, or a system built with it, is a high-risk AI system under Annex III
is the adopter's classification decision. Where it is treated as one — or where the
same evidence is expected contractually — these are the provisions closegate helps with.

| Provision | How closegate helps | Where | Adopter's job |
|---|---|---|---|
| **Art. 12 Record-keeping** (automatically generated logs over the lifetime) | `audit_events` records gate decisions, state transitions and blocked events with actor, rationale and verbatim rule text; the table is insert-only via SQLite triggers and carries a hash chain checked by `closegate-engine audit verify`; tool-call rows can be redacted before storage. (Recording the model and prompt hash on LLM-actor rows is open in [#21](https://github.com/esploro-group/closegate/issues/21); stronger tamper-evidence research in [#16](https://github.com/esploro-group/closegate/issues/16).) | `packages/closegate_engine/src/closegate_engine/store/schema.sql`, `store/audit_chain.py`, `engine/service.py`, `toolgate.py`; `tests/test_audit_append_only.py`, `tests/test_audit_chain.py`, `tests/test_toolgate_redaction.py` | Retention and integrity of the database in your environment, log access controls, and the record-keeping policy. |
| **Art. 13 Transparency and provision of information to deployers** | Non-Allow decisions carry the verbatim rule text and its JSON-pointer source; `recon://policy` returns the parsed matching spec including the verbatim rules; documentation describes what the gate does and does not decide. | `packages/closegate_policy/src/closegate_policy/gate.py` (`PolicyClause.to_payload`), `packages/closegate_engine/src/closegate_engine/mcp_server/resources.py` (`recon://policy`), `docs/03-engine-and-policy.md`; `tests/test_verbatim_text.py` | Instructions for use for your deployment, notices to affected persons, and explaining individual decisions to them. |
| **Art. 14 Human oversight** | Tier model (T0–T3) with forced human review on sensitive accounts and never-auto-confirm strategies; segregation of duties between proposer and confirmer; approval envelopes; actors can be suspended so a human can stop an agent; the LLM self-confirm path is denied. | `packages/closegate_policy/src/closegate_policy/tiers.py`, `packages/closegate_policy/src/closegate_policy/gate.py`, `packages/closegate_policy/src/closegate_policy/fsm/approval.py`, `packages/closegate_engine/src/closegate_engine/engine/actor_control.py`; `packages/closegate_policy/tests/test_tiers.py`, `tests/test_policy_gate.py`, `tests/test_actor_kill_switch.py` | Assigning competent overseers with the authority and resources to override or halt the system (Art. 26(2)), staffing the approval queue, training. |
| **Art. 15 Accuracy, robustness and cybersecurity** | Deterministic `Decimal` arithmetic and fail-closed parsing and FX valuation; the eval harness measures matching accuracy and policy enforcement and runs an adversarial prompt dimension; input parsing rejects ambiguous YAML; unknown tool calls and gate failures fail closed. | `packages/closegate_policy/src/closegate_policy/money.py`, `packages/closegate_engine/src/closegate_engine/config.py`, `eval/runner.py` (`accuracy`, `policy`, `adversarial`), `tests/test_spec_parsing.py`, `tests/test_eval_dimensions.py` | Cybersecurity management system, robustness testing for your deployment and data, monitoring for anomalous inputs, and the technical documentation required for your system. |
| **Art. 26 Deployer obligations** | Mechanical support for the deployer duties: logs are generated by default (Art. 26(6) expects them kept at least six months unless Union or national law provides otherwise), human oversight is enforced by the gate rather than left to policy wording, and the evidence export gives a ready bundle. | `packages/closegate_engine/src/closegate_engine/store/schema.sql`, `closegate-engine audit-evidence-export` (`soc2.py`), `documentation/for-auditors/audit-evidence-package.md`, `documentation/for-auditors/type-2-evidence-package.md` | Retaining logs for the required period, a data protection impact assessment under GDPR Art. 35 where applicable (Art. 26(9)) and a fundamental rights impact assessment where Art. 27 applies (for example, deployers using AI for creditworthiness or life and health insurance pricing), informing affected workers, and compliance with the remaining deployer duties. |

## What this mapping does not claim

- It does **not** say that closegate makes your organisation compliant with ISO 27001,
  DORA, SR 11-7 or the EU AI Act. It is an open-source library without certification or
  attestation; your deployment, policies and operating context are what an auditor
  tests.
- It does **not** classify your system under the EU AI Act. High-risk classification
  depends on your intended purpose and Annex III — that determination is yours.
- It does **not** replace the adopter's own model validation, incident reporting,
  third-party due diligence or risk-policy ownership.

## Open work referenced above

| Issue | What remains open |
|---|---|
| [#16](https://github.com/esploro-group/closegate/issues/16) | Research on stronger tamper-evidence for the audit log, and its cost at closegate's write volumes |
| [#21](https://github.com/esploro-group/closegate/issues/21) | Record the model, system-prompt hash and session id on LLM-actor audit rows |
| [#30](https://github.com/esploro-group/closegate/issues/30) | Move AP and payment-run controls into `evaluate()` under one action model |
| [#55](https://github.com/esploro-group/closegate/issues/55) | Roles from IdP groups and MCP tokens scoped to actor prefixes |
| [#67](https://github.com/esploro-group/closegate/issues/67) | Image releases with SBOM, provenance attestations and keyless cosign signatures |
| [#69](https://github.com/esploro-group/closegate/issues/69) | CI dependency vulnerability audit and Dependabot |
| [#70](https://github.com/esploro-group/closegate/issues/70) | Pin Actions to commit SHAs and add an OpenSSF Scorecard workflow |

## See also

- [Model-risk note](model-risk-note.md)
- [COMPLIANCE.md](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md)
- [Control mapping — detailed](control-mapping-detailed.md)
- [Audit evidence package](audit-evidence-package.md) · [Type 2 evidence package](type-2-evidence-package.md)
- [SOC 2 readiness mapping](../about/soc2-readiness.md)
