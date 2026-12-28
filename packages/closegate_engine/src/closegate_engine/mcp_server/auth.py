"""Actor identity for MCP requests.

Identity is bound by transport, not by tool payload — tools never accept an
`actor_id` field. The LLM cannot impersonate; the actor is whichever the
transport says it is.

Sources:
  HTTP / SSE / streamable-http   ->  X-Actor-Id header on the underlying request
  stdio                          ->  CLOSEGATE_ACTOR_ID env var (set by the parent process)

If the actor id starts with "llm:" or is otherwise unknown to the engine, this
module auto-provisions an `actors` row on first contact so the LLM session can
be referenced from audit events without an out-of-band registration step.
"""

from __future__ import annotations

import contextvars
import os

from closegate_engine.config import EngineSettings
from closegate_engine.domain.models import Actor, ActorKind
from closegate_engine.store import db as dbmod
from closegate_engine.store.repos import ActorRepo

# ContextVar so each request carries its own actor identity without threading
# parameters through every tool handler.
actor_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "closegate_actor_id", default=None
)


def set_actor_id(actor_id: str | None) -> contextvars.Token:
    """Set the actor for the current request scope. Returns a token to reset."""
    return actor_id_var.set(actor_id)


def get_actor_id() -> str | None:
    return actor_id_var.get()


def current_actor_id() -> str | None:
    """The raw actor id for this request: the contextvar, then ``CLOSEGATE_ACTOR_ID``."""
    return get_actor_id() or os.environ.get("CLOSEGATE_ACTOR_ID")


def derive_actor_kind(actor_id: str) -> ActorKind:
    """Infer ActorKind from the id prefix.

    Convention:
      'human:*'   -> HUMAN
      'llm:*'     -> LLM
      'engine:*'  -> ENGINE
    Anything else is rejected (we want explicit identity).
    """
    if actor_id.startswith("human:"):
        return ActorKind.HUMAN
    if actor_id.startswith("llm:"):
        return ActorKind.LLM
    if actor_id.startswith("engine:"):
        return ActorKind.ENGINE
    raise ValueError(f"Actor id {actor_id!r} has no known kind prefix (human:/llm:/engine:)")


def resolve_actor(settings: EngineSettings) -> Actor:
    """Return the Actor for the current request. Auto-provisions if unknown.

    Order of resolution:
      1. The contextvar (set by HTTP middleware from X-Actor-Id).
      2. CLOSEGATE_ACTOR_ID env var (stdio path).
      3. Settings default (e.g. demo human).

    Raises ValueError if no actor can be resolved.
    """
    actor_id = current_actor_id()
    if not actor_id:
        raise ValueError(
            "No actor identity for this MCP request. Set X-Actor-Id header "
            "(HTTP) or CLOSEGATE_ACTOR_ID env var (stdio)."
        )
    kind = derive_actor_kind(actor_id)
    actor = Actor(id=actor_id, kind=kind, display_name=actor_id)
    # Auto-provision if missing (idempotent). INSERT OR IGNORE, so a known
    # actor's row, including a suspension (#81), is never reset here. A
    # suspended actor still resolves: reads stay available, and every write
    # path refuses it inside its own transaction (engine/actor_control.py).
    cx = dbmod.connect(settings.db_path)
    try:
        if ActorRepo.get(cx, actor_id) is None:
            ActorRepo.upsert(cx, actor)
    finally:
        cx.close()
    return actor
