"""FastAPI app for the agent service.

Endpoints:
  POST /sessions                  Create a chat session (allocates an llm:* actor).
  POST /chat                      Send a message; returns response or approval envelope.
  POST /matches/{id}/confirm      HUMAN-actor confirmation; goes through engine MCP.
  POST /matches/{id}/reject       HUMAN-actor rejection.
  GET  /entries|/matches/{state}|/exceptions|/audit|/policy|/status   read-proxies.
  GET  /sessions/{id}/traces      latency telemetry for one session.
  GET  /approvals                 pending approvals for one session.
  GET  /healthz                   liveness.

Read endpoints proxy MCP resources rather than touching the engine DB —
this preserves the MCP-as-real-boundary architecture even for UI reads.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import ulid
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from closegate_agent import mcp_client
from closegate_agent.agent.loop import chat_turn, chat_turn_stream
from closegate_agent.agent.system_prompt import render_system_prompt
from closegate_agent.config import AgentSettings, load_agent_settings
from closegate_agent.store import db as agent_db
from closegate_agent.store.repos import (
    ChatRepo,
    PendingApprovalRepo,
    SessionRepo,
    TraceRepo,
)
from closegate_engine.config import load_matching_spec, load_settings as load_engine_settings

log = logging.getLogger(__name__)


# ---- Request/Response shapes ------------------------------------------------


class CreateSessionResponse(BaseModel):
    session_id: str
    human_actor_id: str
    llm_actor_id: str
    model: str


class ChatRequest(BaseModel):
    session_id: str
    message: str


class PendingApprovalOut(BaseModel):
    approval_id: str
    match_id: str
    reason: str
    envelope: dict


class ChatResponseOut(BaseModel):
    response: str
    pending_approvals: list[PendingApprovalOut]
    tool_calls: list[dict]
    duration_ms: float
    total_cost_usd: float | None


class ConfirmRejectRequest(BaseModel):
    session_id: str
    rationale: str


class McpCallRequest(BaseModel):
    tool: str
    args: dict
    actor_id: str | None = None  # debug-only override; defaults to demo human


class McpReadRequest(BaseModel):
    uri: str
    actor_id: str | None = None


# Request bodies for escalation / AP write routes. Defined at module scope
# (not nested in create_app) because `from __future__ import annotations` turns
# every annotation into a string FastAPI resolves against module globals at
# OpenAPI-build and request-validation time. A class nested in create_app isn't
# a module global, so it surfaces as an unresolved ForwardRef and 500s the route.
class EscalateRequest(BaseModel):
    session_id: str
    reason: str
    escalated_to: str | None = None


class ResolveEscalationRequest(BaseModel):
    session_id: str
    resolution: str  # RESOLVED_CONFIRM | RESOLVED_REJECT | WITHDRAWN


class ApMatchRequest(BaseModel):
    session_id: str
    po_id: str | None = None


class ApApproveRequest(BaseModel):
    session_id: str
    rationale: str


# ---- App factory -------------------------------------------------------------


def create_app(settings: AgentSettings | None = None) -> FastAPI:
    settings = settings or load_agent_settings()
    engine_settings = load_engine_settings()
    spec = load_matching_spec(engine_settings.matching_spec_path)
    system_prompt = render_system_prompt(spec)

    app = FastAPI(title="closegate-agent", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Auth: install middleware + /auth/* routes. Backend choice driven
    # by CLOSEGATE_AUTH_BACKEND. See packages/closegate_agent/.../auth/.
    from closegate_agent.auth.middleware import install_auth_middleware
    from closegate_agent.auth.routes import install_auth_routes
    install_auth_middleware(app)
    install_auth_routes(app)

    app.state.settings = settings
    app.state.engine_settings = engine_settings
    app.state.system_prompt = system_prompt

    # Ensure agent.db schema is in place at startup.
    cx = agent_db.connect(settings.db_path)
    try:
        agent_db.apply_schema(cx)
    finally:
        cx.close()

    # MCP connection pool lifecycle. Sessions are lazy-created on first use;
    # we just hook shutdown so DELETE is sent for every session before exit.
    @app.on_event("startup")
    async def _startup_pool() -> None:
        await mcp_client.init_pool()

    @app.on_event("shutdown")
    async def _shutdown_pool() -> None:
        await mcp_client.close_pool()

    # ---- Sessions ----

    @app.post("/sessions", response_model=CreateSessionResponse)
    def create_session() -> CreateSessionResponse:
        sid = "sess-" + str(ulid.new()).lower()[-12:]
        llm_actor = f"llm:{sid}"
        human_actor = engine_settings.demo_human_actor
        cx = agent_db.connect(settings.db_path)
        try:
            with agent_db.tx(cx):
                SessionRepo.create(cx, sid, human_actor, llm_actor, settings.model)
        finally:
            cx.close()
        return CreateSessionResponse(
            session_id=sid,
            human_actor_id=human_actor,
            llm_actor_id=llm_actor,
            model=settings.model,
        )

    # ---- Chat ----

    @app.post("/chat", response_model=ChatResponseOut)
    async def chat(req: ChatRequest) -> ChatResponseOut:
        cx = agent_db.connect(settings.db_path)
        try:
            sess = SessionRepo.get(cx, req.session_id)
        finally:
            cx.close()
        if sess is None:
            raise HTTPException(status_code=404, detail=f"unknown session {req.session_id}")

        result = await chat_turn(
            settings=settings,
            session_id=sess["id"],
            llm_actor_id=sess["llm_actor_id"],
            user_message=req.message,
            system_prompt=app.state.system_prompt,
        )
        return ChatResponseOut(
            response=result.text,
            pending_approvals=[
                PendingApprovalOut(
                    approval_id=p.approval_id,
                    match_id=p.match_id,
                    reason=p.reason,
                    envelope=p.envelope,
                )
                for p in result.pending_approvals
            ],
            tool_calls=result.tool_calls,
            duration_ms=result.duration_ms,
            total_cost_usd=result.total_cost_usd,
        )

    # ---- Streaming chat (SSE) ----

    @app.post("/chat/stream")
    async def chat_stream(req: ChatRequest):
        """Server-Sent Events stream of agent turn events.

        Each line in the response body is `data: <json>\\n\\n`. The browser
        consumes via fetch() + ReadableStream (EventSource doesn't support
        POST). Event shape lives in agent/loop.py:chat_turn_stream.
        """
        from sse_starlette.sse import EventSourceResponse
        import json as _json

        cx = agent_db.connect(settings.db_path)
        try:
            sess = SessionRepo.get(cx, req.session_id)
        finally:
            cx.close()
        if sess is None:
            raise HTTPException(status_code=404, detail=f"unknown session {req.session_id}")

        async def _gen():
            try:
                async for evt in chat_turn_stream(
                    settings=settings,
                    session_id=sess["id"],
                    llm_actor_id=sess["llm_actor_id"],
                    user_message=req.message,
                    system_prompt=app.state.system_prompt,
                ):
                    yield {"data": _json.dumps(evt)}
            except Exception as exc:
                yield {"data": _json.dumps({"event": "error", "message": repr(exc)})}

        return EventSourceResponse(_gen())

    # ---- Human-actor confirm / reject ----

    async def _human_act(
        match_id: str, action: str, body: ConfirmRejectRequest
    ) -> dict[str, Any]:
        cx = agent_db.connect(settings.db_path)
        try:
            sess = SessionRepo.get(cx, body.session_id)
        finally:
            cx.close()
        if sess is None:
            raise HTTPException(status_code=404, detail=f"unknown session {body.session_id}")

        tool = "confirm_match" if action == "confirm" else "reject_match"
        out = await mcp_client.call_tool(
            settings.engine_mcp_url,
            tool,
            {"match_id": match_id, "rationale": body.rationale},
            actor_id=sess["human_actor_id"],
        )
        # Resolve any pending approval for this match in this session.
        cx = agent_db.connect(settings.db_path)
        try:
            with agent_db.tx(cx):
                pa = PendingApprovalRepo.get_by_match(cx, match_id, body.session_id)
                if pa:
                    PendingApprovalRepo.resolve(
                        cx, pa["id"],
                        action="approved" if action == "confirm" else "rejected",
                        rationale=body.rationale,
                    )
                ChatRepo.append(cx, body.session_id, "user", {
                    "system_action": action,
                    "match_id": match_id,
                    "rationale": body.rationale,
                    "result": out,
                })
        finally:
            cx.close()
        return out

    @app.post("/matches/{match_id}/confirm")
    async def confirm_match(match_id: str, body: ConfirmRejectRequest):
        return await _human_act(match_id, "confirm", body)

    @app.post("/matches/{match_id}/reject")
    async def reject_match(match_id: str, body: ConfirmRejectRequest):
        return await _human_act(match_id, "reject", body)

    # ---- Read proxies (MCP resources, as the demo human actor) ----

    DEMO_READ_ACTOR = engine_settings.demo_human_actor

    @app.get("/policy")
    async def get_policy():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "recon://policy", DEMO_READ_ACTOR
        )

    @app.get("/status")
    async def get_status():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "recon://status", DEMO_READ_ACTOR
        )

    @app.get("/exceptions")
    async def get_exceptions():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "recon://exceptions", DEMO_READ_ACTOR
        )

    @app.get("/matches/{state}")
    async def get_matches(state: str):
        return await mcp_client.read_resource(
            settings.engine_mcp_url, f"recon://matches/{state}", DEMO_READ_ACTOR
        )

    @app.get("/entries/{entry_id}")
    async def get_entry(entry_id: str):
        return await mcp_client.read_resource(
            settings.engine_mcp_url, f"recon://entry/{entry_id}", DEMO_READ_ACTOR
        )

    @app.get("/match/{match_id}")
    async def get_match(match_id: str):
        return await mcp_client.read_resource(
            settings.engine_mcp_url, f"recon://match/{match_id}", DEMO_READ_ACTOR
        )

    @app.get("/audit")
    async def get_audit(
        since: str | None = None,
        until: str | None = None,
        actor_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
    ):
        """Audit feed.

        With no filters, returns the recent-20 page (cheap; same as before).
        With any filter, dispatches to the engine's `query_audit` MCP tool —
        backed by AuditRepo.filter, so the engine controls limits and
        consistency. Used by the Advanced tab's audit viewer.
        """
        if not (since or until or actor_id or event_type) and limit == 50:
            return await mcp_client.read_resource(
                settings.engine_mcp_url, "recon://audit", DEMO_READ_ACTOR
            )
        return await mcp_client.call_tool(
            settings.engine_mcp_url,
            "query_audit",
            {
                "since": since,
                "until": until,
                "filter_actor_id": actor_id,
                "event_type": event_type,
                "limit": limit,
            },
            actor_id=DEMO_READ_ACTOR,
        )

    @app.get("/audit/match/{match_id}")
    async def get_audit_for_match(match_id: str):
        return await mcp_client.read_resource(
            settings.engine_mcp_url, f"recon://audit/match/{match_id}", DEMO_READ_ACTOR
        )

    @app.get("/entries")
    async def get_entries(offset: int = 0):
        if offset == 0:
            return await mcp_client.read_resource(
                settings.engine_mcp_url, "recon://entries", DEMO_READ_ACTOR
            )
        return await mcp_client.read_resource(
            settings.engine_mcp_url, f"recon://entries/{offset}", DEMO_READ_ACTOR
        )

    # ---- Multi-tz close-overlap (M2.4) ----

    @app.get("/entity-overlap")
    async def get_entity_overlap():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "recon://entity-overlap", DEMO_READ_ACTOR
        )

    @app.get("/entities")
    async def get_entities():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "recon://entities", DEMO_READ_ACTOR
        )

    @app.get("/kpi-history")
    async def get_kpi_history():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "recon://kpi-history", DEMO_READ_ACTOR
        )

    # ---- Anomaly signals (M2.5) ----

    @app.get("/anomalies")
    async def get_anomalies():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "recon://anomalies", DEMO_READ_ACTOR
        )

    # ---- Manager escalation (M2.6) ----

    @app.post("/matches/{match_id}/escalate")
    async def escalate_match_endpoint(match_id: str, body: EscalateRequest):
        cx = agent_db.connect(settings.db_path)
        try:
            sess = SessionRepo.get(cx, body.session_id)
        finally:
            cx.close()
        if sess is None:
            raise HTTPException(
                status_code=404, detail=f"unknown session {body.session_id}"
            )
        return await mcp_client.call_tool(
            settings.engine_mcp_url,
            "escalate_match",
            {
                "match_id": match_id,
                "reason": body.reason,
                "escalated_to": body.escalated_to,
            },
            actor_id=sess["human_actor_id"],
        )

    @app.get("/escalations")
    async def list_escalations(escalated_to: str | None = None):
        return await mcp_client.call_tool(
            settings.engine_mcp_url,
            "list_pending_escalations",
            {"escalated_to": escalated_to},
            actor_id=DEMO_READ_ACTOR,
        )

    @app.patch("/escalations/{escalation_id}/resolve")
    async def resolve_escalation_endpoint(
        escalation_id: str, body: ResolveEscalationRequest
    ):
        cx = agent_db.connect(settings.db_path)
        try:
            sess = SessionRepo.get(cx, body.session_id)
        finally:
            cx.close()
        if sess is None:
            raise HTTPException(
                status_code=404, detail=f"unknown session {body.session_id}"
            )
        return await mcp_client.call_tool(
            settings.engine_mcp_url,
            "resolve_escalation",
            {"escalation_id": escalation_id, "resolution": body.resolution},
            actor_id=sess["human_actor_id"],
        )

    # ---- AP 3-way match (M3.5 — AP queue UI) ----

    @app.get("/ap/summary")
    async def get_ap_summary():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "ap://summary", DEMO_READ_ACTOR
        )

    @app.get("/ap/invoices")
    async def get_ap_invoices():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "ap://invoices", DEMO_READ_ACTOR
        )

    @app.get("/ap/invoice/{invoice_id}")
    async def get_ap_invoice(invoice_id: str):
        return await mcp_client.read_resource(
            settings.engine_mcp_url, f"ap://invoice/{invoice_id}", DEMO_READ_ACTOR
        )

    @app.get("/ap/kpi-history")
    async def get_ap_kpi_history():
        return await mcp_client.read_resource(
            settings.engine_mcp_url, "ap://kpi-history", DEMO_READ_ACTOR
        )

    # ---- AP write actions (M3 batch flow) ----

    @app.post("/ap/invoice/{invoice_id}/match")
    async def ap_invoice_match(invoice_id: str, body: ApMatchRequest):
        """Run the deterministic three-way matcher against one invoice (T0)."""
        cx = agent_db.connect(settings.db_path)
        try:
            sess = SessionRepo.get(cx, body.session_id)
        finally:
            cx.close()
        if sess is None:
            raise HTTPException(
                status_code=404, detail=f"unknown session {body.session_id}"
            )
        return await mcp_client.call_tool(
            settings.engine_mcp_url,
            "ap_match_three_way",
            {"invoice_id": invoice_id, "po_id": body.po_id},
            actor_id=sess["human_actor_id"],
        )

    @app.post("/ap/invoice/{invoice_id}/approve")
    async def ap_invoice_approve(invoice_id: str, body: ApApproveRequest):
        """Approve an invoice for payment (T2 — gate enforces approver ≠ requestor)."""
        cx = agent_db.connect(settings.db_path)
        try:
            sess = SessionRepo.get(cx, body.session_id)
        finally:
            cx.close()
        if sess is None:
            raise HTTPException(
                status_code=404, detail=f"unknown session {body.session_id}"
            )
        return await mcp_client.call_tool(
            settings.engine_mcp_url,
            "ap_approve_invoice_for_payment",
            {"invoice_id": invoice_id, "rationale": body.rationale},
            actor_id=sess["human_actor_id"],
        )

    # ---- MCP introspection (Advanced tab) ----

    @app.get("/mcp/tools")
    async def mcp_tools():
        return {
            "tools": await mcp_client.list_tools(
                settings.engine_mcp_url, DEMO_READ_ACTOR
            ),
        }

    @app.get("/mcp/resources")
    async def mcp_resources():
        return await mcp_client.list_resources(
            settings.engine_mcp_url, DEMO_READ_ACTOR
        )

    @app.post("/mcp/call")
    async def mcp_call(req: McpCallRequest):
        actor = req.actor_id or DEMO_READ_ACTOR
        return await mcp_client.call_tool(
            settings.engine_mcp_url, req.tool, req.args, actor_id=actor
        )

    @app.post("/mcp/read")
    async def mcp_read(req: McpReadRequest):
        actor = req.actor_id or DEMO_READ_ACTOR
        return await mcp_client.read_resource(
            settings.engine_mcp_url, req.uri, actor_id=actor
        )

    # ---- Telemetry / approvals ----

    @app.get("/sessions/{session_id}/traces")
    def session_traces(session_id: str):
        cx = agent_db.connect(settings.db_path)
        try:
            return {"items": TraceRepo.for_session(cx, session_id)}
        finally:
            cx.close()

    @app.get("/sessions/{session_id}/messages")
    def session_messages(session_id: str):
        cx = agent_db.connect(settings.db_path)
        try:
            return {"items": ChatRepo.for_session(cx, session_id)}
        finally:
            cx.close()

    @app.get("/approvals")
    def approvals(session_id: str | None = None):
        cx = agent_db.connect(settings.db_path)
        try:
            return {"items": PendingApprovalRepo.list_pending(cx, session_id)}
        finally:
            cx.close()

    @app.get("/healthz")
    def healthz():
        return {
            "status": "ok",
            "environment": settings.environment,
            "version": "0.1.0",
            "mcp_pool": mcp_client.pool_stats(),
        }

    # ---- Impact calculator (M7 F.3) ----
    #
    # Powers the workspace's RoiWidget in the Advanced tab. Pure
    # computation — no engine state changes; safe to expose to
    # authenticated browser users.
    @app.get("/impact-calc")
    def impact_calc(
        pack: str = "saas",
        fte_count: int = 5,
        hourly_rate_usd: str = "125",
        close_days: int = 6,
    ):
        from decimal import Decimal as _Decimal
        from closegate_engine.impact import ImpactInputs, calculate

        try:
            inputs = ImpactInputs(
                pack=pack,
                fte_count=fte_count,
                hourly_rate_usd=_Decimal(hourly_rate_usd),
                close_days=close_days,
            )
            return calculate(inputs).to_dict()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # ---- Eval results (Advanced tab) ----

    EVAL_RESULTS_DIR = Path("evals/results")

    @app.get("/eval/runs")
    def eval_runs():
        if not EVAL_RESULTS_DIR.exists():
            return {"runs": []}
        runs = sorted(
            (d.name for d in EVAL_RESULTS_DIR.iterdir()
             if d.is_dir() and d.name != "latest"),
            reverse=True,
        )
        return {"runs": list(runs)}

    @app.get("/eval/latest")
    def eval_latest():
        latest = EVAL_RESULTS_DIR / "latest"
        if not latest.exists():
            raise HTTPException(status_code=404, detail="no eval runs yet")
        report_json = latest / "report.json"
        if not report_json.exists():
            raise HTTPException(status_code=404, detail="report.json missing")
        import json as _json
        return _json.loads(report_json.read_text())

    @app.get("/eval/runs/{run_id}")
    def eval_run_detail(run_id: str):
        path = EVAL_RESULTS_DIR / run_id / "report.json"
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"unknown run {run_id}")
        import json as _json
        return _json.loads(path.read_text())

    return app
