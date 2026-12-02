"""Retain an identity-only view envelope for chat and workflow prompts."""

from __future__ import annotations

from collections.abc import Mapping
from itertools import islice
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import models
from rebac.resources import model_for_resource_type, model_resource_type

from angee.base.models.identity import public_id_of

if TYPE_CHECKING:
    from angee.agents.models import Agent, AgentSession


def record_view_context(record: models.Model) -> dict[str, str]:
    """Construct the native identity-only envelope; rendering owns scoped content."""
    resource_type = model_resource_type(type(record))
    if not resource_type or record.pk is None:
        raise ValueError("A record view requires a saved, actor-scoped record.")
    return {"kind": "record", "type": resource_type, "sqid": public_id_of(record)}


def admitted_view_context(
    agent: Agent | None, view: Mapping[str, Any], *, session: AgentSession | None = None,
) -> dict[str, Any]:
    """Retain only record identities admissible to the runtime's deployment."""

    resource = view.get("type")
    if not isinstance(resource, str) or model_for_resource_type(resource) is None:
        return {}
    if resource in settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES and (
        agent is None or agent.runtime_backend.inference_approval_role is None
        or agent.inference_deployment_blocker(session.effective_model if session is not None else None) is not None
    ):
        return {}
    kind = view.get("kind")
    context: dict[str, Any] = {"type": resource}
    if kind in ("record", "list", "view"):
        context["kind"] = kind
    if isinstance(sqid := view.get("sqid"), str) and len(sqid) <= 128:
        context["sqid"] = sqid
    if isinstance(sqids := view.get("sqids"), list):
        context["sqids"] = list(islice((value for value in sqids if isinstance(value, str) and len(value) <= 128), 5))
    return context


def render_view_context(agent: Agent | None, view: Mapping[str, Any], *, session: AgentSession | None = None) -> str:
    """Render view identity as a navigation hint without loading record fields."""

    context = admitted_view_context(agent, view, session=session)
    if not context:
        return ""
    kind = context.get("kind", "view")
    identifiers = context.get("sqids", [context["sqid"]] if "sqid" in context else [])
    lines = ["<system_context>", f"The user is viewing a {kind} of {context['type']}."]
    if identifiers:
        lines.append(f"Selected record IDs: {', '.join(identifiers)}.")
    lines.extend(("Use authorized tools to read records.", "</system_context>"))
    return "\n".join(lines)
