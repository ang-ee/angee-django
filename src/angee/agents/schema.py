"""GraphQL schema contributions for the agents addon.

Console surface for the agent catalogue: agents (and their templates), the
skills they mount, the MCP servers/tools they reach, and the inference
provider/model catalogue they run on. Catalogue operations retain their declared
permission gates; persisted chat uses the caller's row permissions. Skill
*sources* are managed in the integrate VCS console (a ``kind="skill"`` source);
this addon owns only the discovered :class:`Skill` rows.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db.models import BooleanField, CharField, ExpressionWrapper, F, Q
from rebac import current_actor
from strawberry import auto
from strawberry.permission import BasePermission
from strawberry.scalars import JSON
from strawberry_django.utils.requests import get_request

from angee.agents import provisioning
from angee.agents.context import AgentViewAccessStatus, render_view_context, session_access_evidence
from angee.agents.models import DEFAULT_SPECIALIST_LIMIT
from angee.agents.models import Agent as AgentModel
from angee.agents.models import AgentSession as AgentSessionBase
from angee.agents.models import AgentTurn as AgentTurnBase
from angee.agents.models import InferenceModel as InferenceModelBase
from angee.base.identity import public_subject_ref
from angee.base.models.identity import public_id_for
from angee.graphql.actions import (
    ActionResult,
    ActionTargetUnavailable,
    action_guard,
    action_target,
    authorized_action_target,
    authorized_permission_target,
    resolve_action_target,
    session_user,
)
from angee.graphql.capabilities import permissions_field
from angee.graphql.data.hasura import AngeeHasuraWriteBackend, hasura_model_resource, public_pk_decoder
from angee.graphql.ids import PublicID
from angee.graphql.node import AngeeNode
from angee.graphql.relations import actor_scoped_to_one
from angee.graphql.subscriptions import changes
from angee.iam.permissions import ADMIN_PERMISSION_CLASSES as _ADMIN_PERMISSION_CLASSES
from angee.iam.permissions import PlatformAdminPermission
from angee.iam.schema import IAMPrincipalGrantType, UserType
from angee.integrate.connect import connect_integration_target
from angee.integrate.oauth.errors import OAuthFlowError
from angee.integrate.schema import (
    BridgeTypeMixin,
    ConnectIntegrationResult,
    CredentialType,
    ExternalAccountType,
    IntegrationLabelMixin,
    IntegrationOAuthMixin,
    IntegrationWriteBackend,
    VendorType,
    integration_input_extensions,
)
from angee.integrate_vcs.schema import SourceType, TemplateType
from angee.storage.schema import DriveType

InferenceProvider = apps.get_model("agents", "InferenceProvider")
InferenceModel = apps.get_model("agents", "InferenceModel")
SessionRecorder = apps.get_model("agents", "SessionRecorder")
Drive = apps.get_model("storage", "Drive")
Skill = apps.get_model("agents", "Skill")
MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")
Agent = apps.get_model("agents", "Agent")
AgentRuntimeImpl = Agent._meta.get_field("runtime_class").choices_enum
strawberry.enum(cast(Any, AgentRuntimeImpl))
AgentSessionModel = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
Integration = apps.get_model("integrate", "Integration")
Vendor = apps.get_model("integrate", "Vendor")
Credential = apps.get_model("integrate", "Credential")
ExternalAccount = apps.get_model("integrate", "ExternalAccount")
Source = apps.get_model("integrate_vcs", "Source")
Template = apps.get_model("integrate_vcs", "Template")
User = get_user_model()


@strawberry_django.type(InferenceProvider)
class InferenceProviderType(IntegrationLabelMixin, IntegrationOAuthMixin, AngeeNode):
    """Admin projection of an inference provider child model."""

    vendor: VendorType
    credential: CredentialType | None
    account: ExternalAccountType | None
    owner: UserType | None
    backend_class: auto
    lifecycle: auto
    runtime_status: auto
    name: auto
    base_url: auto
    config: JSON
    created_at: auto
    updated_at: auto


@strawberry.type
class RefusedSessionFile:
    """One file an import could not read. Its name is empty when the reader cannot see the file."""

    name: str
    message: str


@strawberry_django.type(SessionRecorder)
class SessionRecorderType(BridgeTypeMixin, AngeeNode):
    """Projection of one importer of recorded conversations, with its sync health."""

    vendor: VendorType
    drive: DriveType | None = actor_scoped_to_one("drive")
    last_error: auto

    @strawberry_django.field(only=["id"])
    def refused_files(self) -> list[RefusedSessionFile]:
        """The files the last import refused, with their reasons."""

        return [RefusedSessionFile(name=name, message=text) for name, text in cast(Any, self).refused_files()]


@strawberry_django.type(Integration, name="IntegrationType", extend=True)
class IntegrationCapabilitiesExtension:
    """Contributes the inference provider and session recorder children onto integrate's IntegrationType."""

    inference_provider: InferenceProviderType | None = actor_scoped_to_one("inferenceprovider")
    session_recorder: SessionRecorderType | None = actor_scoped_to_one("sessionrecorder")


@strawberry_django.type(InferenceModel)
class InferenceModelType(AngeeNode):
    """Admin projection of one model in a provider's catalogue."""

    provider: InferenceProviderType
    publisher: VendorType | None
    name: auto
    display_name: auto
    description: auto
    model_use: auto
    is_default: auto
    status: auto
    context_window: auto
    max_output_tokens: auto
    capabilities: JSON
    config: JSON
    created_at: auto
    updated_at: auto


@strawberry_django.type(Skill)
class SkillType(AngeeNode):
    """Admin projection of one discovered skill."""

    source: SourceType
    name: auto
    description: auto
    path: auto
    metadata: JSON
    created_at: auto
    updated_at: auto


@strawberry_django.type(MCPServer)
class MCPServerType(AngeeNode):
    """Admin projection of one MCP server."""

    name: auto
    description: auto
    placement: auto
    transport: auto
    url: auto
    credential: CredentialType | None
    config: JSON
    created_at: auto
    updated_at: auto


@strawberry_django.type(MCPTool)
class MCPToolType(AngeeNode):
    """Admin projection of one MCP tool."""

    server: MCPServerType
    name: auto
    description: auto
    input_schema: JSON
    enabled: auto
    requires_approval: auto
    created_at: auto
    updated_at: auto


@strawberry_django.type(Agent)
class AgentType(AngeeNode):
    """Projection of an agent or template under the reader's configuration access."""

    owner: UserType | None
    user: UserType | None = actor_scoped_to_one("user")
    permissions = permissions_field((
        "comment", "manage", "delete", "read", "write", *Agent.get_rebac_grantable().values(),
    ))

    @strawberry.field
    def assignment_subject(self) -> str:
        """Return the public service-user subject that acts for this agent."""

        return str(public_subject_ref(cast(Any, self).principal_subject()))

    name: auto
    description: auto
    is_template: auto
    instructions: auto
    model: InferenceModelType | None = actor_scoped_to_one("model")

    @strawberry_django.field(only=["model_id"])
    def model_configured(self) -> bool:
        """Whether an inference model is set, including when the reader cannot see it."""

        return cast(AgentModel, self).model_id is not None

    inference_credential: CredentialType | None = actor_scoped_to_one("inference_credential")
    skills: list[SkillType]
    mcp_servers: list[MCPServerType]
    mcp_tools: list[MCPToolType]
    resource_reader: auto
    runtime_class: auto
    workspace_template: TemplateType | None = actor_scoped_to_one("workspace_template")
    service_inputs: JSON
    workspace_inputs: JSON
    service: auto
    workspace: auto
    lifecycle: auto
    runtime_status: auto
    last_error: auto
    conflict_kind: auto
    conflict_name: auto
    expects_service: bool = strawberry_django.field(only=["runtime_class"])
    runs_in_process: bool = strawberry_django.field(only=["runtime_class"])

    @strawberry_django.field(only=["runtime_class"])
    def native_read_tools_only(self) -> bool:
        """Whether this runtime allows only selected native read tools."""

        return cast(AgentModel, self).runtime_backend.native_read_tools_only

    can_chat: bool = strawberry_django.field(
        only=["is_template", "runtime_status", "runtime_class", "service", "model_id"],
    )
    can_provision: bool = strawberry_django.field(
        only=["is_template", "lifecycle", "runtime_status", "workspace", "conflict_kind", "conflict_name"]
    )
    can_adopt: bool = strawberry_django.field(only=["lifecycle", "conflict_kind"])
    can_replace: bool = strawberry_django.field(only=["lifecycle", "conflict_kind"])
    can_reprovision: bool = strawberry_django.field(
        only=["lifecycle", "workspace", "conflict_kind", "conflict_name", "runtime_class"]
    )
    can_deprovision: bool = strawberry_django.field(only=["lifecycle", "workspace", "service", "conflict_kind"])
    can_delete: bool = strawberry_django.field(
        only=["lifecycle", "workspace", "service", "conflict_kind"],
        annotate={"_has_active_turns": lambda info: Agent.has_active_turns_expression()},
    )
    created_at: auto
    updated_at: auto


@strawberry_django.type(AgentSessionModel)
class AgentSessionType(AngeeNode):
    """Projection of one persisted conversation under its participation grants."""

    permissions = permissions_field(('comment', 'write', 'manage', *AgentSessionModel.get_rebac_grantable().values()))

    agent: AgentType | None
    user: UserType | None
    recorder: SessionRecorderType | None = actor_scoped_to_one("recorder")
    parent: AgentSessionType | None = actor_scoped_to_one("parent")
    title: auto
    context: JSON | None
    started_at: auto
    last_activity_at: auto
    workspace_path: auto
    vcs_ref: auto
    status: auto
    usage: JSON
    last_error: str | None
    created_at: auto
    updated_at: auto

    @strawberry_django.field(only=["agent_id"])
    def agent_id(self) -> PublicID | None:
        """Identify the session host without loading the Agent record; an imported conversation has none."""

        agent_id = cast(Any, self).agent_id
        return PublicID(public_id_for(Agent, agent_id)) if agent_id is not None else None

    @strawberry_django.field(only=["agent_id"])
    def recorded(self) -> bool:
        """Whether this conversation was imported and is read-only."""

        return cast(AgentSessionBase, self).recorded


@strawberry_django.type(AgentTurn)
class AgentTurnType(AngeeNode):
    """Projection of one persisted agent turn, readable through its session."""

    session: AgentSessionType
    index: auto
    kind: auto
    prompt: auto
    model_name: auto
    started_at: auto
    context: JSON | None
    status: auto
    text: auto
    usage: JSON
    error: str | None
    created_at: auto
    updated_at: auto

    @strawberry_django.field(name="updates", only=["status", "updates"])
    def effective_updates(self) -> JSON | None:
        """Respect the field mask on the loaded row, including for a status-only refetch."""
        turn = cast(AgentTurnBase, self)
        return turn.updates if "updates" in turn.redacted_fields() else JSON(turn.effective_updates())


@strawberry.type
class AgentSpecialist:
    """Public identity of a callable specialist."""

    agent_id: PublicID
    name: str


@strawberry.type
class AgentSpecialistPage:
    """A page of specialists the current caller can message."""

    agents: list[AgentSpecialist]
    next_offset: int | None


@strawberry.type
class AgentMessageReceipt:
    """Handle returned when a specialist prompt has been accepted."""

    session_id: PublicID
    turn_id: PublicID
    status: str


@strawberry.type
class AgentResultSource:
    """A record link whose identity supports a read check on display."""

    model: str
    id: str
    label: str


@strawberry.type
class AgentMessageResult:
    """Execution status, answer text page and readable record links for one turn."""

    status: str
    text: str | None
    text_total_chars: int | None
    next_offset: int | None
    references: list[AgentResultSource]
    next_reference_offset: int | None
    notice: str | None


@strawberry.type
class AgentSessionBootstrap:
    """The signed-in caller's latest open native session, if any."""

    session_id: PublicID | None


@strawberry.type
class AgentChatEndpoint:
    """Browser-reachable chat endpoint for a running agent.

    In-process chat uses a same-origin WebSocket and the Django session cookie.
    Container chat uses an operator-routed URL with ``token`` in the query string.
    ``mcp_servers`` is the container agent's rendered ``.mcp.json`` server map.
    ``model_handle`` is the selected agent model in the service runtime's convention,
    used to select the ACP session model explicitly after session creation.
    """

    url: str
    token: str
    expires_at: str
    mcp_servers: JSON
    model_handle: str
    protocol_version: int = strawberry.field(
        description="the ACP protocol version the endpoint speaks; the client must know it before it connects",
    )
    can_start: bool
    session_bootstrap: AgentSessionBootstrap | None = strawberry.field(
        default=None,
        description="Present for native session startup. Container sessions use ACP discovery.",
    )


@strawberry.type
class AgentChatTarget:
    """Read-only view resolution for either persisted or container chat."""

    agent_id: PublicID
    agent_name: str
    owner_name: str | None
    status: str
    model_handle: str
    runs_in_process: bool
    can_start: bool
    session_id: PublicID | None = None

    @classmethod
    def from_agent(
        cls, agent: AgentModel, *, model_handle: str, owner_name: str | None, session_id: str | None,
    ) -> AgentChatTarget:
        """Project an already admitted chat target for the current caller."""

        return cls(
            agent_id=PublicID(str(agent.sqid)),
            agent_name=str(agent.name),
            owner_name=owner_name,
            status=str(agent.runtime_status),
            model_handle=model_handle,
            runs_in_process=agent.runs_in_process,
            can_start=agent.can_start_chat(),
            session_id=PublicID(session_id) if session_id is not None else None,
        )


@strawberry.type
class AgentHomeTarget:
    """Only the home assistant's chat identity and authorized setup affordance."""

    agent_id: PublicID
    agent_name: str
    can_chat: bool
    can_configure: bool
    can_configure_tools: bool


_AGENT_RESOURCE = hasura_model_resource(
    AgentType,
    model=Agent,
    name="agents",
    filterable=["id", "owner", "model", "name", "is_template", "lifecycle", "runtime_status", "updated_at"],
    sortable=["name", "is_template", "lifecycle", "runtime_status", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["is_template", "lifecycle", "runtime_status", "updated_at"],
    insertable=[
        "name",
        "description",
        "is_template",
        "instructions",
        "model",
        "inference_credential",
        "skills",
        "mcp_servers",
        "mcp_tools",
        "resource_reader",
        "runtime_class",
        "workspace_template",
        "service_inputs",
        "workspace_inputs",
    ],
    updatable=[
        "name",
        "description",
        "is_template",
        "instructions",
        "model",
        "inference_credential",
        "skills",
        "mcp_servers",
        "mcp_tools",
        "resource_reader",
        "runtime_class",
        "workspace_template",
        "service_inputs",
        "workspace_inputs",
    ],
    field_id_decode={
        "owner": public_pk_decoder(User),
        "model": public_pk_decoder(InferenceModel),
        "inference_credential": public_pk_decoder(Credential),
        "skills": public_pk_decoder(Skill),
        "mcp_servers": public_pk_decoder(MCPServer),
        "mcp_tools": public_pk_decoder(MCPTool),
        "workspace_template": public_pk_decoder(Template),
    },
    write_backend=AngeeHasuraWriteBackend(
        Agent,
        public_id_fields=(
            "model",
            "inference_credential",
            "skills",
            "mcp_servers",
            "mcp_tools",
            "workspace_template",
        ),
    ),
)
_AGENT_SESSION_RESOURCE = hasura_model_resource(
    AgentSessionType,
    model=AgentSessionModel,
    name="agent_sessions",
    filterable=[
        "id", "title", "agent", "user", "status", "updated_at", "recorded", "tool", "parent", "workspace_path",
        "vcs_ref", "started_at", "last_activity_at",
    ],
    filter_expressions={
        "recorded": ExpressionWrapper(Q(recorder__isnull=False), output_field=BooleanField()),
        "tool": ExpressionWrapper(F("recorder__backend_class"), output_field=CharField(null=True)),
    },
    record_search_fields=("title",),
    sortable=["title", "status", "created_at", "updated_at", "started_at", "last_activity_at", "workspace_path"],
    aggregatable=["id"],
    groupable=["agent", "user", "status", "workspace_path", "last_activity_at"],
    insert=False,
    update=False,
    write_backend=AngeeHasuraWriteBackend(AgentSessionModel),
    field_id_decode={
        "agent": public_pk_decoder(Agent),
        "parent": public_pk_decoder(AgentSessionModel),
        "user": public_pk_decoder(User),
    },
)
_AGENT_TURN_RESOURCE = hasura_model_resource(
    AgentTurnType,
    model=AgentTurn,
    name="agent_turns",
    filterable=["id", "prompt", "text", "session", "index", "kind", "status", "updated_at"],
    record_search_fields=("prompt", "text"),
    sortable=["session", "index", "status", "created_at", "updated_at"],
    aggregatable=["id", "index"],
    groupable=["session", "status"],
    insert=False,
    update=False,
    delete=False,
    field_id_decode={"session": public_pk_decoder(AgentSessionModel)},
)
_SKILL_RESOURCE = hasura_model_resource(
    SkillType,
    model=Skill,
    name="skills",
    filterable=["id", "source", "name", "path", "updated_at"],
    sortable=["source", "name", "path", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["source", "source__path", "updated_at"],
    insert=False,
    update=False,
    delete=True,
    field_id_decode={"source": public_pk_decoder(Source)},
)
_MCP_SERVER_RESOURCE = hasura_model_resource(
    MCPServerType,
    model=MCPServer,
    name="mcp_servers",
    filterable=["id", "name", "placement", "transport", "credential", "updated_at"],
    sortable=["name", "placement", "transport", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["placement", "transport"],
    insertable=["name", "description", "placement", "transport", "url", "credential", "config"],
    updatable=["name", "description", "placement", "transport", "url", "credential", "config"],
    field_id_decode={"credential": public_pk_decoder(Credential)},
    write_backend=AngeeHasuraWriteBackend(MCPServer, public_id_fields=("credential",)),
)
_MCP_TOOL_RESOURCE = hasura_model_resource(
    MCPToolType,
    model=MCPTool,
    name="mcp_tools",
    filterable=["id", "server", "name", "enabled", "updated_at", "native_read_eligible"],
    filter_expressions={"native_read_eligible": MCPTool.objects.native_read_eligible_expression},
    sortable=["server", "name", "enabled", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["server", "server__name", "enabled", "updated_at"],
    insertable=["server", "name", "description", "input_schema", "enabled", "requires_approval"],
    updatable=["description", "input_schema", "enabled", "requires_approval"],
    field_id_decode={"server": public_pk_decoder(MCPServer)},
    write_backend=AngeeHasuraWriteBackend(MCPTool, public_id_fields=("server",)),
)
_INFERENCE_PROVIDER_RESOURCE = hasura_model_resource(
    InferenceProviderType,
    model=InferenceProvider,
    name="inference_providers",
    filterable=["id", "vendor", "owner", "backend_class", "lifecycle", "runtime_status", "name", "updated_at"],
    sortable=["vendor", "backend_class", "lifecycle", "runtime_status", "name", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["backend_class", "lifecycle", "runtime_status", "vendor", "vendor__display_name"],
    delete=True,
    insertable=["vendor", "credential", "account", "backend_class", "lifecycle", "config", "name", "base_url"],
    updatable=["vendor", "credential", "account", "lifecycle", "config", "name", "base_url"],
    write_backend=IntegrationWriteBackend(
        InferenceProvider,
        public_id_fields=("vendor", "owner", "credential", "account"),
    ),
    write_permission_classes=_ADMIN_PERMISSION_CLASSES,
    field_id_decode={
        "vendor": public_pk_decoder(Vendor),
        "owner": public_pk_decoder(User),
        "credential": public_pk_decoder(Credential),
        "account": public_pk_decoder(ExternalAccount),
    },
)

class InferenceModelWriteBackend(AngeeHasuraWriteBackend):
    """Dispatch catalogue configuration to its admitted model writers."""

    model: type[InferenceModelBase]

    def _require_create(self, info: strawberry.Info, values: dict[str, Any]) -> None:
        self.model(**values).require_access("create")

    def _create_decided(self, info: strawberry.Info, values: dict[str, Any]) -> Any:
        del info
        return self.model.objects.add_catalogue(**values)

    def _update_row(self, info: strawberry.Info, instance: Any, data: dict[str, Any]) -> Any:
        del info
        return instance.configure(**data)


_INFERENCE_MODEL_RESOURCE = hasura_model_resource(
    InferenceModelType,
    model=InferenceModel,
    name="inference_models",
    filterable=["id", "provider", "publisher", "name", "display_name", "model_use", "is_default", "status"],
    sortable=["provider", "publisher", "name", "display_name", "model_use", "is_default", "status", "updated_at"],
    aggregatable=["id", "context_window", "max_output_tokens"],
    groupable=["provider", "provider__name", "model_use", "status"],
    insertable=["provider", *InferenceModel.catalogue_fields],
    updatable=InferenceModel.catalogue_fields,
    delete=False,
    field_id_decode={
        "provider": public_pk_decoder(InferenceProvider),
        "publisher": public_pk_decoder(Vendor),
    },
    write_backend=InferenceModelWriteBackend(
        InferenceModel,
        public_id_fields=("provider", "publisher"),
    ),
)


@strawberry.type
class InferenceProviderConnectMutation:
    """Authenticated OAuth connect for an inference provider child row."""

    @strawberry.mutation
    def connect_inference_provider(
        self,
        info: strawberry.Info,
        id: PublicID,
        redirect_uri: str = "",
        next: str = "/agents/providers",
    ) -> ConnectIntegrationResult:
        """Attach the current user's OAuth credential to this inference provider."""

        try:
            provider = resolve_action_target(
                InferenceProvider,
                id,
                reason="agents.graphql.connect_inference_provider",
                queryset=InferenceProvider._default_manager.select_related("vendor"),
            )
            started = connect_integration_target(
                provider, provider.connect_oauth_client("Inference provider"),
                user=session_user(info), request=get_request(info),
                redirect_uri=redirect_uri, next_path=next,
            )
            return ConnectIntegrationResult.from_connection(provider, started)
        except OAuthFlowError as error:
            return ConnectIntegrationResult(error=error.public_message, error_code=error.code)


strawberry.enum(AgentViewAccessStatus)


@strawberry.input
class AgentViewAccessInput:
    """The current view's resource and optional exact public IDs."""

    type: str
    kind: str
    sqid: PublicID | None = None
    sqids: list[PublicID] | None = None


@strawberry.type
class AgentSessionAccess:
    """Current-view Read evidence and optional agent-wide grant evidence."""

    subject: str
    subject_type: str
    subject_relation: str
    current_view: AgentViewAccessStatus | None
    grants: list[IAMPrincipalGrantType] | None
    next_grant_offset: int | None


@strawberry.type
class AgentSessionQuery:
    """Authenticated agent session queries for chat surfaces."""

    @strawberry.field
    def agent_session_access(
        self,
        info: strawberry.Info,
        session_id: PublicID,
        view: AgentViewAccessInput | None = None,
        include_grants: bool = False,
        grant_offset: int = 0,
    ) -> AgentSessionAccess | None:
        """Read fresh access evidence for the exact conversation's agent."""

        try:
            session = cast(AgentSessionBase, authorized_permission_target(
                info, AgentSessionModel, session_id, "read",
            ))
        except ActionTargetUnavailable:
            return None

        evidence = session_access_evidence(
            session, viewer=session_user(info), view=strawberry.asdict(view) if view is not None else None,
            include_grants=include_grants, grant_offset=grant_offset,
        )
        if evidence is None:
            return None
        subject = public_subject_ref(evidence.principal)
        page = evidence.grant_page
        return AgentSessionAccess(
            subject=str(subject),
            subject_type=subject.subject_type,
            subject_relation=subject.optional_relation,
            current_view=evidence.current_view,
            grants=cast(list[IAMPrincipalGrantType], page.grants) if page is not None else None,
            next_grant_offset=page.next_offset if page is not None else None,
        )

    @strawberry.field
    def list_agents(
        self, info: strawberry.Info, offset: int = 0, limit: int = DEFAULT_SPECIALIST_LIMIT,
    ) -> AgentSpecialistPage:
        """List agents eligible for in-process collaboration with the caller."""

        agents, next_offset = Agent.objects.specialist_page(session_user(info), offset=offset, limit=limit)
        return AgentSpecialistPage(
            agents=[AgentSpecialist(agent_id=PublicID(str(agent.sqid)), name=agent.name) for agent in agents],
            next_offset=next_offset,
        )

    @strawberry.field
    def read_agent_result(
        self, info: strawberry.Info, session_id: PublicID, turn_id: PublicID, offset: int = 0,
        reference_offset: int = 0,
    ) -> AgentMessageResult:
        """Check the caller's exact turn and read a page of its finished answer."""

        result = AgentSessionModel.objects.specialist_result(
            user=session_user(info), session_id=str(session_id), turn_id=str(turn_id),
            offset=offset, reference_offset=reference_offset,
        )
        return AgentMessageResult(
            status=result.status,
            text=result.text,
            text_total_chars=result.text_total_chars,
            next_offset=result.next_offset,
            references=[AgentResultSource(**reference) for reference in result.references],
            next_reference_offset=result.next_reference_offset,
            notice=result.notice,
        )

    @strawberry.field
    def home_agent(self, info: strawberry.Info) -> AgentHomeTarget | None:
        """Resolve Angee without exposing its instructions, tools or credentials."""

        user = session_user(info)
        agent = Agent.objects.home_for_user(user)
        if agent is None:
            return None
        can_chat = agent.has_access('comment') and (
            agent.supports_chat_for(user)
            or (
                agent.runs_in_process and agent.supports_chat_for(user, reconnecting=True)
                and AgentSessionModel.objects.current_id_for_agent(agent) is not None
            )
        )
        return AgentHomeTarget(
            agent_id=PublicID(str(agent.sqid)), agent_name=agent.name,
            can_chat=can_chat, can_configure=agent.has_access("write"),
            can_configure_tools=agent.has_access("write__mcp_tools"),
        )

    @strawberry.field
    def chat_agents(self, info: strawberry.Info) -> list[AgentChatTarget]:
        """List callable agents and their latest open sessions.

        Container runtimes own session discovery through ACP.
        """

        user = session_user(info)
        agents = tuple(Agent.objects.callable_for_user(user, reconnecting=True))
        handles = Agent.objects.readable_model_handles(agents, actor=user)
        owner_names = Agent.objects.readable_owner_names(agents, actor=user)
        sessions = AgentSessionModel.objects.current_ids_for_agents(agents, actor=user)
        return [
            AgentChatTarget.from_agent(
                agent,
                model_handle=handles.get(agent.pk, ""),
                owner_name=owner_names.get(agent.owner_id),
                session_id=sessions.get(agent.pk),
            )
            for agent in agents
        ]

    @strawberry.field
    def resolve_session_for_view(self, view: JSON) -> AgentChatTarget | None:
        """Return the actor's current chat agent and open in-process session.

        ``view`` remains accepted by the public query; selection is actor-wide.
        """

        del view
        agent = Agent.objects.chat_for_actor()
        if agent is None:
            return None
        session_id = AgentSessionModel.objects.current_id_for_agent(agent)
        actor = current_actor()
        return AgentChatTarget.from_agent(
            agent,
            model_handle=agent.readable_model_handle(actor),
            owner_name=Agent.objects.readable_owner_names((agent,), actor=actor).get(agent.owner_id),
            session_id=session_id,
        )


@strawberry.type
class InferenceActionMutation:
    """Operational actions on an inference provider."""

    @strawberry.mutation(permission_classes=_ADMIN_PERMISSION_CLASSES)
    def refresh_provider_models(self, id: PublicID) -> ActionResult:
        """Re-list one provider's models into the catalogue now."""

        with action_target(
            InferenceProvider,
            id,
            reason="agents.graphql.refresh_provider_models",
            queryset=InferenceProvider._default_manager.select_related("credential__oauth_client", "vendor"),
        ) as provider:
            try:
                count = provider.refresh_models()
            except Exception as error:  # noqa: BLE001 — backend failure is the result, not a 500
                return ActionResult(ok=False, message=f"Refresh failed: {error}")
        return ActionResult(ok=True, message=f"Synced {count} model(s).")


@strawberry.type
class SessionUploadTarget:
    """Where a person's transcripts go before their recorder imports them."""

    recorder_id: PublicID
    drive_id: PublicID


@strawberry.type
class SessionRecorderMutation:
    """Import a person's own recorded conversations."""

    @strawberry.mutation
    def ensure_session_upload_target(self, info: strawberry.Info, backend_class: str) -> SessionUploadTarget:
        """Return the caller's own recorder and its private drive, created at first use."""

        recorder = SessionRecorder.objects.ensure_own(session_user(info), backend_class)
        return SessionUploadTarget(
            recorder_id=PublicID(recorder.public_id), drive_id=PublicID(public_id_for(Drive, recorder.drive_id)),
        )

    @strawberry.mutation
    @action_guard("Unable to import conversations.")
    def import_recorded_sessions(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Read what changed in a recorder's drive now."""

        recorder = authorized_action_target(info, SessionRecorder, id, "write")
        queued = recorder.request_sync()
        message = "Import started." if queued else "An import is already running. The next one reads files added since."
        return ActionResult(ok=True, message=message)

    @strawberry.mutation
    @action_guard("Unable to import conversations again.")
    def reimport_recorded_sessions(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Rebuild a recorder's conversations from all its files. Deleted ones stay deleted."""

        recorder = authorized_action_target(info, SessionRecorder, id, "write")
        queued = recorder.reimport()
        message = "Reading every file again." if queued else "An import is running. The next one starts over."
        return ActionResult(ok=True, message=message)


class AgentChatPermission(BasePermission):
    """Require chat connection access and the runtime’s transport policy."""

    message = PlatformAdminPermission.message
    error_extensions = {"code": "PERMISSION_DENIED"}

    def has_permission(self, source: Any, info: strawberry.Info, **kwargs: Any) -> bool:
        agent = Agent.objects.for_chat_connection(session_user(info), kwargs["id"])
        return agent.runtime_backend.allows_chat_for(session_user(info))


def _provisioning_result(verb: Callable[[], str]) -> ActionResult:
    """Run one provisioning verb on the addressed agent and format its outcome in band."""

    try:
        return ActionResult(ok=True, message=verb())
    except provisioning.ProvisioningError as error:
        return ActionResult(ok=False, message=str(error))


@strawberry.type
class AgentActionMutation:
    """GraphQL action bridge for agent runtime operations."""

    @strawberry.mutation
    def message_agent(
        self, info: strawberry.Info, agent_id: PublicID, text: str, idempotency_key: str,
        session_id: PublicID | None = None,
    ) -> AgentMessageReceipt:
        """Submit an asynchronous specialist prompt or return the handle from an exact retry."""

        turn = AgentSessionModel.objects.post_to_specialist(
            user=session_user(info), agent_id=str(agent_id), text=text, idempotency_key=idempotency_key,
            session_id=str(session_id) if session_id is not None else None,
        )
        return AgentMessageReceipt(
            session_id=PublicID(public_id_for(AgentSessionModel, turn.session_id)),
            turn_id=PublicID(str(turn.sqid)),
            status=str(turn.status),
        )

    @strawberry.mutation
    @action_guard("Could not create an agent from this template.", camel_case_keys=False)
    def create_agent_from_template(
        self, info: strawberry.Info, id: PublicID, idempotency_key: str, name: str | None = None,
    ) -> ActionResult:
        """Create an independently owned draft and return its public ID."""

        template = authorized_permission_target(info, Agent, id, "comment")
        agent = Agent.objects.create_from_template(template, idempotency_key=idempotency_key, name=name)
        return ActionResult(ok=True, message="Created the agent.", id=strawberry.ID(str(agent.sqid)))

    @strawberry.mutation
    def provision_agent(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Provision an owned in-process agent or an administrator's external deployment."""

        agent = authorized_permission_target(info, Agent, id, 'manage')
        return _provisioning_result(lambda: provisioning.provision_agent(agent, actor=session_user(info)))

    @strawberry.mutation
    @action_guard("Could not close the conversation.")
    def close_agent_session(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Close a session and cancel its open turns."""

        session = authorized_permission_target(info, AgentSessionModel, id, 'write')
        session.close(actor=session_user(info))
        return ActionResult(ok=True, message="Closed the conversation.")

    @strawberry.mutation(permission_classes=_ADMIN_PERMISSION_CLASSES)
    def reprovision_agent(self, id: PublicID) -> ActionResult:
        """Recreate the agent service over its existing workspace."""

        agent = resolve_action_target(Agent, id, reason="agents.graphql.reprovision_agent")
        return _provisioning_result(lambda: provisioning.reprovision_agent(agent))

    @strawberry.mutation(permission_classes=_ADMIN_PERMISSION_CLASSES)
    def adopt_agent(self, id: PublicID) -> ActionResult:
        """Record the conflicting instance as the agent's own, keeping its container as it is."""

        agent = resolve_action_target(Agent, id, reason="agents.graphql.adopt_agent")
        return _provisioning_result(lambda: provisioning.adopt_agent(agent))

    @strawberry.mutation(permission_classes=_ADMIN_PERMISSION_CLASSES)
    def replace_agent(self, id: PublicID) -> ActionResult:
        """Destroy the conflicting instance, then provision the agent afresh."""

        agent = resolve_action_target(Agent, id, reason="agents.graphql.replace_agent")
        return _provisioning_result(lambda: provisioning.replace_agent(agent))

    @strawberry.mutation(permission_classes=[AgentChatPermission])
    def agent_chat_endpoint(self, info: strawberry.Info, id: PublicID) -> AgentChatEndpoint:
        """Format the endpoint selected by the agent's runtime."""

        agent = Agent.objects.for_chat_connection(session_user(info), id)
        endpoint = agent.runtime_backend.chat_endpoint(agent, get_request(info))
        if (bootstrap := endpoint.get("session_bootstrap")) is not None:
            session_id = bootstrap["session_id"]
            endpoint = {
                **endpoint,
                "session_bootstrap": AgentSessionBootstrap(
                    session_id=PublicID(session_id) if session_id is not None else None,
                ),
            }
        return AgentChatEndpoint(can_start=agent.can_start_chat(), **endpoint)

    @strawberry.mutation(permission_classes=[AgentChatPermission])
    def render_agent_prompt(self, info: strawberry.Info, id: PublicID, view: JSON) -> str:
        """Render the ``<system_context>`` block for an agent and the user's open view.

        ``view`` contains a resource type and selected public IDs. The preview
        leaves the stored session and prompt untouched.
        In-process chat supplies the envelope on each ACP prompt; its runtime
        renders the retained turn context through the same ``agents.context`` owner.
        """

        agent = Agent.objects.for_chat_connection(session_user(info), id)
        return render_view_context(agent, view if isinstance(view, dict) else {})

    @strawberry.mutation(permission_classes=_ADMIN_PERMISSION_CLASSES)
    def deprovision_agent(self, id: PublicID) -> ActionResult:
        """Tear down the agent's operator workspace and service."""

        agent = resolve_action_target(Agent, id, reason="agents.graphql.deprovision_agent")
        return _provisioning_result(lambda: provisioning.deprovision_agent(agent))

_SESSION_RECORDER_RESOURCE = hasura_model_resource(
    SessionRecorderType,
    model=SessionRecorder,
    name="session_recorders",
    filterable=["id", "display_name", "owner", "backend_class", "drive", "lifecycle", "runtime_status", "updated_at"],
    sortable=["display_name", "backend_class", "lifecycle", "runtime_status", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["backend_class", "lifecycle", "runtime_status"],
    delete=True,
    insertable=["display_name", "backend_class", "drive", "vendor", "lifecycle"],
    updatable=["display_name", "drive", "lifecycle"],
    field_id_decode={"drive": public_pk_decoder(Drive), "owner": public_pk_decoder(User)},
    write_backend=IntegrationWriteBackend(SessionRecorder, public_id_fields=("drive", "vendor", "owner")),
    write_permission_classes=_ADMIN_PERMISSION_CLASSES,
)

_CONSOLE_TYPES: list[object] = [
    SessionRecorderType,
    SessionUploadTarget,
    *_SESSION_RECORDER_RESOURCE.types,
    InferenceProviderType,
    InferenceModelType,
    SkillType,
    MCPServerType,
    MCPToolType,
    AgentType,
    AgentSessionType,
    AgentTurnType,
    AgentChatEndpoint,
    AgentChatTarget,
    *_AGENT_RESOURCE.types,
    *_AGENT_SESSION_RESOURCE.types,
    *_AGENT_TURN_RESOURCE.types,
    *_SKILL_RESOURCE.types,
    *_MCP_SERVER_RESOURCE.types,
    *_MCP_TOOL_RESOURCE.types,
    *_INFERENCE_PROVIDER_RESOURCE.types,
    *_INFERENCE_MODEL_RESOURCE.types,
]


schemas = {
    "console": {
        "input_extensions": [
            *integration_input_extensions(_INFERENCE_PROVIDER_RESOURCE),
            *integration_input_extensions(_SESSION_RECORDER_RESOURCE),
        ],
        "query": [
            AgentSessionQuery,
            _AGENT_RESOURCE.query,
            _AGENT_SESSION_RESOURCE.query,
            _AGENT_TURN_RESOURCE.query,
            _SKILL_RESOURCE.query,
            _MCP_SERVER_RESOURCE.query,
            _MCP_TOOL_RESOURCE.query,
            _INFERENCE_PROVIDER_RESOURCE.query,
            _INFERENCE_MODEL_RESOURCE.query,
            _SESSION_RECORDER_RESOURCE.query,
        ],
        "mutation": [
            _AGENT_RESOURCE.mutation,
            _AGENT_SESSION_RESOURCE.mutation,
            _AGENT_TURN_RESOURCE.mutation,
            InferenceProviderConnectMutation,
            _SKILL_RESOURCE.mutation,
            _MCP_SERVER_RESOURCE.mutation,
            _MCP_TOOL_RESOURCE.mutation,
            _INFERENCE_PROVIDER_RESOURCE.mutation,
            _INFERENCE_MODEL_RESOURCE.mutation,
            _SESSION_RECORDER_RESOURCE.mutation,
            SessionRecorderMutation,
            InferenceActionMutation,
            AgentActionMutation,
        ],
        "subscription": [
            changes(Agent, field="agentChanged"),
            changes(AgentSessionModel, field="agentSessionChanged"),
            changes(AgentTurn, field="agentTurnChanged"),
            changes(SessionRecorder, field="sessionRecorderChanged"),
        ],
        "types": _CONSOLE_TYPES,
        "type_extensions": [IntegrationCapabilitiesExtension],
    },
}
"""GraphQL contributions installed by the agents addon."""
