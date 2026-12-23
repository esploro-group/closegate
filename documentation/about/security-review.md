---
title: closegate security review — topologies, threat model, audit log
description: Operational security guidance for closegate — deployment topologies, threat model, supply-chain posture, audit-log integrity, and v1.0 readiness criteria.
---

# Security review (v1.0)

<div class="answer-box" markdown>
**This is closegate's v1.0 security posture.** Adopters running
closegate against real audit data should read it end-to-end and
cross-reference against their own internal security review process.
The page covers the three supported deployment topologies, the
in-scope / out-of-scope threat model, supply-chain commitments
(Sigstore, SBOM, vuln scanning), audit-log integrity guarantees, and
the v1.0 release-readiness criteria.
</div>

The top-level [`SECURITY.md`](https://github.com/esploro-group/closegate/blob/main/SECURITY.md)
covers vulnerability disclosure + the threat model overview. This
page is the **operational security guidance** — deployment
topologies, trust boundaries, supply-chain posture, audit-log
integrity, and the v1.0 readiness criteria.

## Deployment topology — pick exactly one

### Topology A: behind a reverse proxy (recommended)

```
                  ┌─────────────┐
  end user ─────► │  reverse    │ ──► closegate agent (8000)
                  │  proxy +    │ ──► closegate engine MCP (8001)
                  │  OIDC IdP   │
                  └─────────────┘
                  validates session, sets
                  X-Actor-Id: human:alice
```

- Reverse proxy validates the upstream IdP (Okta / Auth0 /
  Cognito / Workspace / Entra) and sets the `X-Actor-Id` header.
- closegate uses :class:`HeaderTrustBackend` (the default).
- The agent + engine services bind to `127.0.0.1` only — never
  publicly reachable.

This is **correct** when:

- The reverse proxy is in the trust path (not bypassable).
- The proxy strips any `X-Actor-Id` header coming from the
  outside before re-injecting its own.
- The proxy authenticates every request before forwarding.

### Topology B: direct, OIDC-validated at the edge

```
                  end user ─► closegate agent (443, TLS)
                              uses OIDCBackend to
                              validate Bearer token
                              → resolves to actor_id
```

- closegate uses :class:`OIDCBackend` (currently scaffold —
  adopters subclass + wire token validation; see
  [`closegate_agent.auth_backend`](../reference/api-stability.md)).
- The agent service is internet-exposed; TLS terminates at
  closegate.
- The IdP's signed JWT is the trust source.

This is **correct** when:

- You can't put a proxy in front (the framework still works
  but isn't the recommended path because the auth surface is
  larger).

### Topology C: localhost only (development)

```
  developer's laptop ─► closegate agent (127.0.0.1:8000)
                        CLOSEGATE_ACTOR_ID env var
                        sets the identity
```

- `make demo` defaults to this.
- Not for production — the agent assumes whatever actor id is
  in the env var, no validation.

## Threat model

### In scope

| Threat | Mitigation |
|---|---|
| Compromised LLM session forges T2/T3 approvals | Gate refuses LLM-source actors on T2/T3 by default; SoD requires distinct human approver |
| Compromised single human actor approves their own match | Gate's distinct-actor check refuses; verbatim policy clause surfaced |
| Compromised Slack/Teams token forges notifications | Notifier is post-only (deeplink to canonical web); no inbound approval surface |
| Audit-log row mutation | SQLite triggers refuse `UPDATE` and `DELETE` on `audit_events`; `audit verify` actively asserts |
| Audit-log row deletion | Same as above |
| `policy.yaml` tampering in transit | Adopter-side concern: check `policy.yaml` into version control with PR reviews |
| Stale eval baseline masking accuracy regression | Eval harness runs nightly; pass-rate regression > 2pp alerts the team |
| Supply-chain attack on a closegate dependency | Pinned + reviewed dependency list; v1.0 release will be signed (see below) |
| Prompt injection in a vendor invoice | Agent skill explicitly instructed to refuse adversarial prompts + escalate; eval harness includes 25 adversarial cases |
| Time-skew across multi-tz close window | M2.4 overlap detection surfaces the window; controller decides fold-or-hold rule |

### Out of scope

- **Physical access to the host** — closegate stores SQLite on
  disk; full-disk encryption is the adopter's responsibility.
- **Operating-system level privilege escalation** — closegate runs
  as a non-root user; container escapes are the operator's domain.
- **DDoS** — closegate is not internet-edge software; place a
  CDN / WAF in front if needed.
- **The auditor's own access controls** — closegate produces
  evidence; the auditor controls their workpaper storage.

## Supply chain

For v1.0 we commit to:

- **Pinned dependencies** at every published release. The lockfile
  is the source of truth; minor releases bump deps individually.
- **Sigstore signing** of PyPI artifacts via `pypa/gh-action-pypi-publish`
  with attestations. Adopters can verify with
  `python -m sigstore verify`.
- **SBOM** published with every release as a GitHub release asset
  (SPDX 2.3 JSON; produced by `syft` against the wheel).
- **Vulnerability scanning** in CI via `safety` + `pip-audit` on
  every PR + scheduled nightly on `main`.
- **Reproducible builds** — `hatchling` build backend; same
  wheel hash from the same git commit.

The supply-chain commitments above are the v1.0 stable surface —
adopters reading our `SECURITY.md` v1.0+ can rely on these.

## Audit log integrity

The audit log is closegate's most security-sensitive table. v1.0
guarantees:

1. **Append-only at the SQL level.** SQLite triggers `audit_no_update`
   and `audit_no_delete` raise on any mutation attempt.
2. **Hash-chained new rows.** Rows written through the engine carry
   `prev_hash` + `row_hash`. Rows predating the chain remain unchained
   and are reported separately; see [Audit trail](../concepts/audit-trail.md#hash-chain).
3. **Actively verified.** `closegate-engine audit verify` exits
   non-zero if either trigger is missing or the chain doesn't
   validate. Designed to run as a cron + as a CI gate.
4. **Backed up to immutable cold storage.** Adopter's backup
   pipeline owns the retention; closegate's audit-evidence-package
   doc tells the adopter what good looks like.

If `audit verify` ever exits non-zero, that's a **stop-the-line**
event — do not run another close until investigated. The
[incident playbook](../operations/incident-playbook.md) covers the
response.

## v1.0 security readiness criteria

For the v1.0 release-readiness signoff, the following must be
true:

- [ ] All in-scope threats above have a documented mitigation that
  closegate actually implements (not just promises).
- [ ] Out-of-scope threats are documented (so adopters know what's
  their domain).
- [ ] Sigstore signing is wired in the publish workflow + adopters
  have a documented verification command.
- [ ] SBOM generation is part of the release process.
- [ ] CI runs `safety` + `pip-audit` on every PR.
- [ ] At least one external security review has happened — either
  a maintainer-funded engagement OR a community-contributed
  pentest report from a real engagement.
- [ ] `SECURITY.md` reflects the v1.0 disclosure timeline (90-day
  embargo, with an option to extend by 30 days).
- [ ] The vulnerability-reporting channel (`security@closegate.dev`
  or equivalent) has a real responder + a documented response
  SLA.

The [v1.0 launch checklist](v1-launch-checklist.md) tracks the
above as actionable items.

## What an external security review should look at

For adopters commissioning their own review (and contributing the
findings back is encouraged — file via the security-disclosure
process):

1. **Gate decision matrix.** Read `closegate_policy.gate.evaluate`
   and confirm every branch produces the right `Allow / Deny /
   RequireHumanApproval` for the SoD + materiality + sensitivity
   permutations.
2. **Audit-log integrity.** Confirm the SQLite triggers can't be
   bypassed (try `PRAGMA writable_schema = 1; DELETE FROM
   sqlite_master ...` — should be refused or detected).
3. **Auth backend trust boundary.** Confirm `HeaderTrustBackend`
   isn't deployable without a documented topology that prevents
   header forgery.
4. **MCP tool surface.** Confirm every tool's tier annotation
   matches the actual gate behavior (`mcp/server.json` is the
   contract; `tests/test_mcp_registry_manifest.py` is the
   drift-guard).
5. **Supply chain.** Run `safety check` + `pip-audit` against the
   pinned lockfile.

The threat model is intentionally narrow — closegate is the
**policy chokepoint**, not the entire security perimeter. The
controls in scope are the ones the framework owns; everything
else is the adopter's existing security investment.

## See also

- [SECURITY.md](https://github.com/esploro-group/closegate/blob/main/SECURITY.md)
  — vulnerability-disclosure policy + 90-day embargo
- [COMPLIANCE.md](https://github.com/esploro-group/closegate/blob/main/COMPLIANCE.md)
  — SOC 2 / SOX 404 / NIST AI RMF mapping
- [API stability](../reference/api-stability.md) — what's frozen at v1.0
- [v1.0 launch checklist](v1-launch-checklist.md)
- [Auditor walkthrough script](../for-auditors/walkthrough-script.md)
