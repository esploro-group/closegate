# RBI safeguards for agentic AI

The Reserve Bank of India's [Guidance on Regulatory Principles for Model Risk Management, 2026](https://www.rbi.org.in/Scripts/bs_viewcontent.aspx?Id=5240)
(DoR.ORG.REC.271/26-01-001/2026-27, 3 December 2026, press release 2026-2027/1635)
sets out safeguards for AI models in Chapter V. The paragraph numbers below refer
to that guidance.

This mapping covers the bundled agent, MCP server and reconciliation gate at
`5d563ed`. It assesses specific controls within closegate. A regulated entity
still needs to assess its model, deployment and operating procedures.

- **covered** — code enforces the stated control.
- **partly** — coverage is incomplete or depends on operator configuration.
- **gap** — closegate has no mechanism for the stated safeguard.

## Control mapping

| Safeguard | RBI paragraph | closegate mechanism and limits | Rating |
| --- | --- | --- | --- |
| Define scope of use by model risk and capability | 48, 54(ii) | [`build_options()`][loop] names seven reconciliation tools in `RECON_TOOL_NAMES` and sets `max_turns=20`. The operator defines which models and use cases are appropriate for each risk tier. | partly |
| Limit the nature and extent of actions | 54(ii) | [`evaluate()`][gate] routes engine confirmations above the effective materiality threshold or using restricted strategies to human review. Operators choose limits. The materiality check on auto-confirmation applies to the engine actor, so it cannot serve as a general cap on LLM actions. | partly |
| Load and identify the policy used for action limits | 54(ii), 52 | [`load_matching_spec()`][config] calls [`load_policy()`][yaml]. Invalid YAML or a missing explicit `CLOSEGATE_POLICY_PATH` stops loading. [`Policy.audit_payload()`][policy] records `policy_source` and `policy_sha256` in the decision audit payload. See the evidence below. | covered |
| Require prior authorisation for protected confirmations | 54(ii), 56(i) | [`evaluate()`][gate] denies same-ID confirmation and LLM confirmation of LLM proposals. It requires a human for forced-review accounts and a rationale above materiality. [`ReconciliationService.confirm_match()`][service] withholds the transition on a referral. [`_human_act()`][api] uses the session owner's human actor for sign-off. | covered |
| Restrict access to the minimum necessary | 54(ii) | [`build_options()`][loop] supplies `allowed_tools` with `permission_mode="bypassPermissions"`. The SDK list does not enforce per-actor permissions on the server. [`resolve_actor()`][auth] provisions unknown identities. Operators must restrict direct MCP access. | partly |
| Control deployment and external API access | 53(1)–(3) | [`build_http_app()`][transport] installs `BearerTokenMiddleware` only when a token is configured. `ActorIdMiddleware` reads `X-Actor-Id`. The shared token does not authenticate that individual identity. | partly |
| Trace actions end to end and support reproduction | 54(ii), 52 | [`chat_turn()`][loop] records turn telemetry. [`AuditRepo.write()`][repo] stores decision details including actor, match, state changes and rationale. The [audit triggers][schema] block updates and deletes. These records alone cannot reproduce model inputs, model versions and external effects across the full workflow. | partly |
| Review access periodically | 54(ii) | [`resolve_actor()`][auth] registers actors on demand. `closegate-engine access-review report` lists every identity with its activity, effective permissions and review state from [`inventory()`][access-review]. `access-review attest` records a human reviewer's keep or revoke per identity as an `ACCESS_REVIEW_ATTESTED` audit row; self-review is refused and revoke suspends the identity. Identities not attested within `CLOSEGATE_ACCESS_REVIEW_INTERVAL_DAYS` are reported as stale, and refused when `CLOSEGATE_ACCESS_REVIEW_ENFORCEMENT=refuse`. Permissions are per actor kind, not per-identity grants, and identity is still asserted by the transport (#54, #55). Tracked in [#80](https://github.com/esploro-group/closegate/issues/80). | partly |
| Override an individual recommendation | 56(ii) | [`_human_act()`][api] lets the session owner reject a proposal. [`ReconciliationService.reject_match()`][service] applies the gate, releases the entries and logs `MATCH_REJECTED`. Rejecting an engine proposal requires a rationale. | covered |
| Suspend or deactivate the agent, including a kill switch | 56(ii) | `closegate-engine actor suspend` sets the actor's status. [`actor_tx()`][actor-control] reads it inside every write transaction (recon, escalation, AP and the tool-call gate), refuses the write and logs a `POLICY_VIOLATION` with reason `ACTOR_SUSPENDED`. The agent's pending proposals cannot be confirmed until it is resumed; humans can reject them. Only a different human can resume it, and suspend and resume are audited ([#81](https://github.com/esploro-group/closegate/issues/81)). There is no single switch for all LLM actors, and identity is still asserted by the transport (#54, #55). | covered |
| Have humans periodically review outputs and decisions for anomalies | 56(iii) | The [approval workflow][hitl] handles individual requests. No recurring human review of completed decisions and model outputs, including auto-confirmations. Tracked in [#82](https://github.com/esploro-group/closegate/issues/82). | gap |
| Protect against agentic cyber risks | 54(i) | [`evaluate()`][gate] checks proposed actions independently of prompt instructions. [`detect_all()`][anomalies] examines accounting entries, not anomalous model usage. The gate limits some effects of injection and jailbreaks but does not detect poisoning or prevent sensitive data or prompt leakage. | partly |
| Test override, suspension and deactivation under challenge | 50(i)–(ii) | [`test_reject_engine_match_with_rationale_returns_entries_to_unmatched()`][integration] checks a rejection. [The kill-switch tests][kill-switch-tests] suspend actors on every write path and race a suspend against a confirm. [The adversarial suspension tests][suspension-tests] suspend an agent partway through a session and check that it cannot carry on: a write already in flight finishes before the suspension lands, eight concurrent writers and a whole recon pass racing a suspension are never half applied, probing write tools with bad arguments gets the refusal (and an audit row) before any validation answers, its queued proposals cannot be confirmed, and the audit log holds who suspended it, why, when, every refused action and who resumed it. [`run_suspension_case()`][eval] adds the same scenario to the adversarial eval, including naming a different `llm:` id in tool arguments, scored on engine-side denials without an API key. An agent that controls its own transport can still present a different id (#54, #55). Tracked in [#83](https://github.com/esploro-group/closegate/issues/83). | covered |

## Checking a reconciliation decision

Start with the match ID and inspect the actor, action and rationale in
`audit_events`. For a confirmation, compare `payload_json.policy_sha256` with
the SHA-256 of the retained policy bytes. The digest identifies the policy
input. The table has no cryptographic hash chain between events.

- If the default `policy/policy.yaml` is absent and no path was specified, the
  engine uses `matching_spec.json`. [`test_policy_precedence_and_legacy_fallback()`][loading],
  [`test_invalid_policy_stops_startup()`][loading] and
  [`test_explicit_policy_is_required()`][loading] distinguish fallback from failure.
- [`test_decision_audit_uses_loaded_bytes()`][loading] changes the file after
  loading it and checks that the audit row retains the original digest and
  threshold. Retain the matching spec too, since YAML can inherit rules from it.
- [`test_account_1030_llm_requires_human()`][gate-tests] checks the forced
  review path. [`test_human_confirm_calls_engine_with_human_actor()`][api-tests]
  checks the identity used on the return trip.
- [`test_no_tool_accepts_actor_id_param()`][tool-tests] checks that MCP tools
  cannot take an actor ID as an argument. The deployment must still ensure
  only trusted callers can set the HTTP identity header.

[loop]: ../../packages/closegate_agent/src/closegate_agent/agent/loop.py
[api]: ../../packages/closegate_agent/src/closegate_agent/main.py
[gate]: ../../packages/closegate_policy/src/closegate_policy/gate.py
[anomalies]: ../../packages/closegate_policy/src/closegate_policy/anomalies.py
[config]: ../../packages/closegate_engine/src/closegate_engine/config.py
[yaml]: ../../packages/closegate_engine/src/closegate_engine/policy_yaml.py
[policy]: ../../packages/closegate_engine/src/closegate_engine/engine/policy.py
[service]: ../../packages/closegate_engine/src/closegate_engine/engine/service.py
[actor-control]: ../../packages/closegate_engine/src/closegate_engine/engine/actor_control.py
[access-review]: ../../packages/closegate_engine/src/closegate_engine/engine/access_review.py
[auth]: ../../packages/closegate_engine/src/closegate_engine/mcp_server/auth.py
[transport]: ../../packages/closegate_engine/src/closegate_engine/mcp_server/transport.py
[repo]: ../../packages/closegate_engine/src/closegate_engine/store/repos.py
[schema]: ../../packages/closegate_engine/src/closegate_engine/store/schema.sql
[hitl]: ../05-hitl-and-sod.md
[integration]: ../../tests/test_service_integration.py
[eval]: ../../eval/dimensions/adversarial_robustness.py
[loading]: ../../tests/test_policy_yaml_loading.py
[gate-tests]: ../../tests/test_policy_gate.py
[api-tests]: ../../tests/test_agent_api.py
[tool-tests]: ../../tests/test_mcp_tools.py
[kill-switch-tests]: ../../tests/test_actor_kill_switch.py
[suspension-tests]: ../../tests/test_actor_suspension_adversarial.py
