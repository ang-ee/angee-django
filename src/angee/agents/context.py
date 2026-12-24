"""Retain view identities and state the current date for prompts; evaluate current access for chat."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import tzinfo
from enum import Enum
from itertools import islice
from typing import TYPE_CHECKING, Any, TypeGuard

from django.conf import settings
from django.db import models
from django.utils.timezone import get_current_timezone, localtime
from rebac import SubjectRef, system_context
from rebac.resources import model_for_resource_type, model_resource_type, stores_rows

from angee.base.models.identity import instances_from_public_ids, public_id_of
from angee.base.permissions import require_rebac_queryset
from angee.iam.roles import PrincipalGrantPage, principal_record_grants

if TYPE_CHECKING:
    from angee.agents.models import Agent, AgentSession


_MAX_VIEW_IDS = 5
_MAX_VIEW_ID_LENGTH = 128
_VIEW_KINDS = ("record", "list", "view")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
"""English weekday names by ``date.weekday()``, like the rest of the instruction, whatever ``LC_TIME`` says."""


class AgentViewAccessStatus(Enum):
    """Fresh Read evidence for exactly the submitted attachment."""

    READABLE = "readable"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"
    RESTRICTED = "restricted"
    COLLECTION = "collection"


@dataclass(frozen=True, slots=True)
class SessionAccessEvidence:
    """The addressed session's execution identity and fresh access evidence."""

    principal: SubjectRef
    current_view: AgentViewAccessStatus | None
    grant_page: PrincipalGrantPage | None


def session_access_evidence(
    session: AgentSession,
    *,
    viewer: models.Model,
    view: Mapping[str, Any] | None,
    include_grants: bool,
    grant_offset: int,
) -> SessionAccessEvidence | None:
    """Read access evidence after the caller has authorized the exact session."""

    # A shared transcript may reveal its execution identity without granting
    # access to the agent definition or its service account fields.
    with system_context(reason="agents.session.access_principal"):
        agent = session.agent
        if agent is None or agent.user_id is None:
            return None
        principal = agent.principal_subject()
    current_view = _view_access_status(session, view, viewer=viewer, principal=principal) if view is not None else None
    grant_page = (
        principal_record_grants(principal, viewer=viewer, offset=grant_offset)
        if include_grants and agent.with_actor(viewer).has_access("write")
        else None
    )
    return SessionAccessEvidence(principal=principal, current_view=current_view, grant_page=grant_page)


@dataclass(frozen=True, slots=True)
class ViewedRecord:
    """One record a conversation attached that both its viewer and its agent read."""

    resource_type: str
    public_id: str


def readable_viewed_record(
    session: AgentSession, view: Mapping[str, Any] | None, *, viewer: models.Model | None,
) -> ViewedRecord | None:
    """Return the single record ``view`` attaches when the viewer and the agent read it now, else ``None``.

    The same fresh evidence as the session's access panel (:class:`AgentViewAccessStatus`):
    an unreadable, unavailable, restricted or multi-record view binds nothing.
    """

    if not view or view.get("kind") != "record" or viewer is None:
        return None
    evidence = session_access_evidence(session, viewer=viewer, view=view, include_grants=False, grant_offset=0)
    if evidence is None or evidence.current_view is not AgentViewAccessStatus.READABLE:
        return None
    return ViewedRecord(resource_type=str(view["type"]), public_id=str(view["sqid"]))


def view_default_arguments(
    defaults: Mapping[str, str], arguments: Mapping[str, Any], viewed: ViewedRecord | None,
) -> dict[str, Any]:
    """Fill each view-bound argument the call omits with the viewed record of its resource type.

    ``defaults`` maps an argument to the REBAC resource type that supplies it, as the tool's meta
    publishes it (``angee.mcp.graphql.tool_view_defaults``). Only an absent argument takes the record: an explicit
    ``null`` or value stays, so a caller can still widen or redirect the call.
    """

    filled = dict(arguments)
    if viewed is None:
        return filled
    for argument, resource_type in defaults.items():
        if argument not in filled and resource_type == viewed.resource_type:
            filled[argument] = viewed.public_id
    return filled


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
    if not _view_deployment_allows(resource, agent, session):
        return {}
    kind = view.get("kind")
    context: dict[str, Any] = {"type": resource}
    if kind in _VIEW_KINDS:
        context["kind"] = kind
    if _is_view_id(sqid := view.get("sqid")):
        context["sqid"] = sqid
    if isinstance(sqids := view.get("sqids"), list):
        context["sqids"] = list(islice(filter(_is_view_id, sqids), _MAX_VIEW_IDS))
    return context


def _view_access_status(
    session: AgentSession, view: Mapping[str, Any], *, viewer: models.Model, principal: SubjectRef,
) -> AgentViewAccessStatus:
    """Evaluate a current view for an already authorized session reader.

    Unreadable and invalid exact selections have one result. Only an entirely
    viewer-readable selection may disclose anything about the agent's access.
    """

    status = AgentViewAccessStatus
    resource = view.get("type")
    kind = view.get("kind")
    model = model_for_resource_type(resource) if isinstance(resource, str) else None
    if not isinstance(resource, str) or model is None or not stores_rows(model):
        return status.UNAVAILABLE
    if kind not in _VIEW_KINDS and kind != "dashboard":
        return status.UNAVAILABLE

    sqid, sqids = view.get("sqid"), view.get("sqids")
    ids: tuple[str, ...]
    if kind == "record":
        if sqids is not None or not _is_view_id(sqid):
            return status.UNAVAILABLE
        ids = (sqid,)
    elif kind == "dashboard" and sqids:
        return status.UNAVAILABLE
    elif sqid is not None or (
        sqids is not None
        and (not isinstance(sqids, list) or len(sqids) > _MAX_VIEW_IDS or not all(map(_is_view_id, sqids)))
    ):
        return status.UNAVAILABLE
    else:
        ids = tuple(dict.fromkeys(sqids or ()))

    if ids:
        readable = require_rebac_queryset(model, actor=viewer).with_action("read")
        if len(instances_from_public_ids(model, ids, queryset=readable)) != len(ids):
            return status.UNAVAILABLE
    with system_context(reason="agents.session.view_deployment"):
        if not _view_deployment_allows(resource, session.agent, session):
            return status.RESTRICTED
    if not ids:
        return status.COLLECTION

    agent_readable = require_rebac_queryset(model, actor=principal).with_action("read")
    return (
        status.READABLE
        if len(instances_from_public_ids(model, ids, queryset=agent_readable)) == len(ids)
        else status.DENIED
    )


def _is_view_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) <= _MAX_VIEW_ID_LENGTH


def _view_deployment_allows(resource: str, agent: Agent | None, session: AgentSession | None) -> bool:
    return resource not in settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES or (
        agent is not None
        and agent.runtime_backend.inference_approval_role is not None
        and agent.inference_deployment_blocker(session.effective_model if session is not None else None) is None
    )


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


def render_current_date(zone: tzinfo | None = None) -> str:
    """State today's date in ``zone`` so a model can resolve relative dates.

    The text names the weekday in English, the ISO date, the zone and its UTC offset.
    ``zone`` defaults to Django's current time zone: the project ``TIME_ZONE`` unless a
    caller activated one. Resolve it on the thread that holds the caller's Django
    context: a worker thread, where pydantic-ai runs synchronous instruction functions,
    does not see an activated zone. The text changes only with the date, the zone name
    or its offset, so it can follow a cached instruction prefix; it is an instruction
    and never belongs in a stored prompt.
    """

    if zone is None:
        zone = get_current_timezone()
    today = localtime(None, zone)
    return (
        f"Current date: {_WEEKDAYS[today.weekday()]}, {today:%Y-%m-%d}, {zone} (UTC{today:%:z}). "
        "Resolve relative dates such as today, this month or overdue from it."
    )
