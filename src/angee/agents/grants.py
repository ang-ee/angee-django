"""Tool grant policy over the MCP catalogue.

``MCPTool.objects`` owns the catalogue rows and their primary-key identities;
this module owns the REBAC side: the grant object one public server/tool key
resolves to, and the sync-owned grants of the ``resource_reader`` bundle.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import Any

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Q
from fastmcp.tools import Tool
from rebac import ObjectRef, RelationshipTuple, SubjectRef, evaluator_scope
from rebac.backends import backend
from rebac.types import RelationshipFilter

from angee.agents.reader_role import RESOURCE_READER_ROLE
from angee.base.grants import write_grants
from angee.base.permissions import actor_user_id
from angee.mcp.tool_tags import RESOURCE_READER_TOOL_TAG

TOOL_GRANT_RESOURCE_TYPE = "agents/tool_grant"
"""REBAC definition for primary-keyed MCPTool catalogue rows."""

TOOL_ROLE_RELATION = "role"
"""Stored tool-bundle relation resolved through ToolRole.member."""


def tool_grant_ref(server_sqid: str, tool_name: str) -> ObjectRef:
    """Resolve one public server/tool key to its model-backed grant object.

    The server sqid and tool name remain catalogue/API keys. The persisted tool
    row owns authorization identity, so grant writers and runtime checkers resolve
    that boundary once and store its primary key.
    """

    tool_model = apps.get_model("agents", "MCPTool")
    grant_ids = tool_model.objects.authorization_ids(server_sqid, (tool_name,))
    try:
        grant_id = grant_ids[tool_name]
    except KeyError as error:
        raise tool_model.DoesNotExist(f"No MCP tool {tool_name!r} exists for server {server_sqid!r}.") from error
    return ObjectRef(TOOL_GRANT_RESOURCE_TYPE, grant_id)


def accessible_tool_grant_ids(principal: SubjectRef) -> frozenset[str]:
    """Resolve the principal's advertised REBAC grants once per model run."""

    return frozenset(
        backend().accessible(subject=principal, action="use", resource_type=TOOL_GRANT_RESOURCE_TYPE)
    )


def _agent_tool_rule(agent: Any, *, selected_only: bool) -> Q:
    """Apply runtime posture and explicit remote server/tool selections."""

    builtin = apps.get_model("agents", "MCPServer").objects.builtin(required=False)
    native = Q(server_id=builtin.pk) if builtin is not None else Q(pk__in=[])
    if selected_only:
        return native & Q(agents=agent)
    return native | Q(agents=agent, server__agents=agent)


def session_tool_catalogue(session: Any) -> Any:
    """Project the session's grant-eligible native and remote catalogue choices."""

    tool_model = apps.get_model("agents", "MCPTool")
    agent = session.agent
    if agent is None:
        return tool_model.objects.none()
    restricted = agent.runtime_backend.native_read_tools_only
    rows = tool_model.objects.system_context(reason="agents.session.tool_choices").filter(
        _agent_tool_rule(agent, selected_only=restricted),
        pk__in=accessible_tool_grant_ids(agent.principal_subject()),
    )
    if restricted:
        rows = rows.filter(tool_model.objects.native_read_eligible_rule())
    else:
        rows = rows.filter(tool_model.invocation_rule(allows_approval=True))
        builtin = apps.get_model("agents", "MCPServer").objects.builtin(required=False)
        if builtin is not None:
            rows = rows.filter(~Q(server_id=builtin.pk) | tool_model.objects.native_tool_rule(builtin))
    return rows.order_by("name", "pk").distinct()


def allowed_tools(
    principal: SubjectRef,
    server_sqid: str,
    names: Iterable[str],
    *,
    advertised_ids: Collection[str] | None = None,
    selected_only: bool = False,
    allows_approval: bool = True,
    session: Any = None,
) -> dict[str, bool]:
    """Return each permitted enabled tool's name and approval requirement.

    An invocation omits the advertisement snapshot and gets a fresh decision.
    The catalogue records which tools require approval; transports unable to
    ask for it must not advertise or run those tools.
    """

    tool_model = apps.get_model("agents", "MCPTool")
    rows = tool_model.objects.named_for_server(server_sqid, names).filter(
        tool_model.invocation_rule(allows_approval=allows_approval),
    )
    if session is not None:
        rows = rows.filter(_agent_tool_rule(session.agent, selected_only=selected_only)).exclude(
            pk__in=session.disabled_tool_ids(),
        )
    elif selected_only:
        rows = rows.filter(agents__user_id=actor_user_id(principal))
    tools_by_id = {
        str(key): (str(name), bool(requires_approval))
        for key, name, requires_approval in rows.values_list("pk", "name", "requires_approval")
    }
    if advertised_ids is None:
        with evaluator_scope():
            advertised_ids = backend().held(
                subject=principal, action="use", resource_type=TOOL_GRANT_RESOURCE_TYPE, ids=tools_by_id,
            )
    return {name: requires_approval for key, (name, requires_approval) in tools_by_id.items() if key in advertised_ids}


def http_tool_names(principal: SubjectRef, names: tuple[str, ...]) -> frozenset[str]:
    """Authorize the mounted built-in transport with no per-call approval channel."""

    server_model = apps.get_model("agents", "MCPServer")
    try:
        server = server_model.objects.builtin()
    except ImproperlyConfigured:
        return frozenset()
    return frozenset(allowed_tools(principal, str(server.sqid), names, allows_approval=False))


def sync_resource_reader_grants(server: Any, registered: Sequence[Tool]) -> None:
    """Replace the sync-owned generated-reader grants for ``resource_reader``."""

    subject = SubjectRef(RESOURCE_READER_ROLE)
    write_grants(
        origin="agents.resource_reader.sync",
        revocations=[RelationshipFilter(
            resource_type=TOOL_GRANT_RESOURCE_TYPE,
            relation=TOOL_ROLE_RELATION,
            subject_type=subject.subject_type,
            subject_id=subject.subject_id,
            optional_subject_relation=subject.optional_relation,
        )],
    )
    reader_names = tuple(tool.name for tool in registered if RESOURCE_READER_TOOL_TAG in tool.tags)
    grant_ids = apps.get_model("agents", "MCPTool").objects.authorization_ids(str(server.sqid), reader_names)
    writes = [
        RelationshipTuple(
            resource=ObjectRef(TOOL_GRANT_RESOURCE_TYPE, grant_ids[name]),
            relation=TOOL_ROLE_RELATION,
            subject=subject,
        )
        for name in reader_names
    ]
    if writes:
        write_grants(grants=writes, origin="agents.resource_reader.sync")
