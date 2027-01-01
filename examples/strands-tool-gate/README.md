# Strands Agents tool-call gate example

Gates plain Python `@tool` functions on a Strands `Agent` through closegate's
`POST /gate/tool-call` endpoint using `ClosegateToolGate` (`InterventionHandler`).

## What it shows

- `allow` -> `Proceed()`
- `deny` -> `Deny(reason="policy_denied: ...")`
- `requires_human_approval` -> `Deny(...)` with `request_id` and `approve_command`,
  or `Confirm(...)` when `wait_for_approval=True` so the run pauses (`interrupt`)
  and re-checks the gate on resume
- unreachable gate -> `Deny(reason="gate_unreachable: ...")` (fail closed)
- tools outside `tools` -> `Proceed()` without contacting the gate

## Run the offline smoke test

```bash
uv run --project examples/strands-tool-gate --extra strands python examples/strands-tool-gate/smoke_test.py
```
