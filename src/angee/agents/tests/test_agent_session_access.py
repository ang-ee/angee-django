"""Fresh session-scoped evidence over native Agent and IAM grants."""

import base64
import json
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import actor_context, system_context
from rebac.memberships import grant as grant_membership

from angee.agents.context import ViewedRecord, readable_viewed_record, view_default_arguments
from angee.agents.testing.providers import make_provider
from angee.agents.testing.schemas import console_schema
from angee.base.identity import public_subject_ref
from angee.base.testing.fixtures import relationship_storage
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam import roles
from angee.iam.testing import create_platform_admin

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
Group = apps.get_model("iam", "Group")
InferenceModel = apps.get_model("agents", "InferenceModel")
User = get_user_model()

QUERY = """
    query Access($session: ID!, $view: AgentViewAccessInput, $grants: Boolean!, $offset: Int!) {
      agent_session_access(session_id: $session, view: $view, include_grants: $grants, grant_offset: $offset) {
        subject subject_type subject_relation current_view next_grant_offset
        grants { id resource source source_label relation direct target_model target_id caveat_name }
      }
    }
"""


def _access(
    schema: Any, session: Any, viewer: Any, view: dict[str, Any] | None = None, *,
    grants: bool = False, offset: int = 0,
) -> Any:
    return result_data(execute_schema(
        schema, QUERY,
        {"session": str(getattr(session, "sqid", session)), "view": view, "grants": grants, "offset": offset},
        user=viewer,
    ))["agent_session_access"]


def _make_session(owner: Any, name: str) -> Any:
    with system_context(reason="test session access fixtures"):
        agent = Agent.objects.create(name=name, owner=owner, runtime_class="pydantic", runtime_status="running")
    with actor_context(owner):
        return AgentSession.objects.start(agent, user=owner, context={})


def test_session_access_binds_the_exact_conversation_and_separates_inventory(db: None) -> None:
    owner = User.objects.create_user(username="access-owner")
    participant = User.objects.create_user(username="access-participant")
    editor = User.objects.create_user(username="access-editor")
    session = _make_session(owner, "First assistant")
    other = _make_session(owner, "Second assistant")
    with actor_context(owner):
        session.grant_record_access("viewer", participant)
        session.grant_record_access("viewer", editor)
        session.agent.grant_record_access("editor", editor)
        other.agent.grant_record_access("viewer", session.agent.principal_subject())
        other.agent.grant_record_access("viewer", participant)
        other.agent.grant_record_access("viewer", editor)
    with system_context(reason="test retained service user with only a private sign-in identity"):
        service_user = session.agent.user
        service_user.first_name = ""
        service_user.last_name = ""
        service_user.save(update_fields=("first_name", "last_name"))

    assert not Agent.objects.with_actor(participant).filter(pk=session.agent_id).exists()
    schema = console_schema()
    view = {"kind": "record", "type": "agents/agent", "sqid": str(other.agent.sqid)}
    subject = public_subject_ref(session.agent.principal_subject())
    shared = _access(schema, session, participant, view, grants=True)
    assert shared == {
        "subject": str(subject), "subject_type": subject.subject_type, "subject_relation": "",
        "current_view": "READABLE", "grants": None, "next_grant_offset": None,
    }
    assert _access(schema, other, participant, view, grants=True) is None
    assert _access(schema, "forged", participant, view, grants=True) is None
    assert _access(schema, other, owner, view)["current_view"] == "DENIED"
    editor_grants = _access(schema, session, editor, grants=True)["grants"]
    assert {row["target_id"] for row in editor_grants} == {str(session.sqid), str(other.agent.sqid)}
    assert all(row["source_label"] == str(subject) and row["direct"] for row in editor_grants)
    assert service_user.username not in str(editor_grants)
    assert str(other.agent.sqid) in {row["target_id"] for row in _access(schema, session, owner, grants=True)["grants"]}
    assert _access(schema, session, owner)["grants"] is None


def test_view_read_changes_with_native_parent_grant_and_revocation(db: None, settings: Any) -> None:
    owner = User.objects.create_user(username="access-model-owner")
    session = _make_session(owner, "Inference model assistant")
    with system_context(reason="fixtures.load"):
        provider = make_provider("access-inherited", owner=owner)
        model = InferenceModel.objects.create(provider=provider, name="Selected model")
    schema = console_schema()
    view = {"kind": "record", "type": "agents/inference_model", "sqid": str(model.sqid)}
    assert _access(schema, session, owner, view)["current_view"] == "DENIED"

    with actor_context(owner):
        provider.integration_ptr.grant_record_access("viewer", session.agent.principal_subject())
    assert _access(schema, session, owner, view)["current_view"] == "READABLE"
    settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES = ["agents/inference_model"]
    assert _access(schema, session, owner, view)["current_view"] == "RESTRICTED"
    assert _access(schema, session, owner, {**view, "sqid": "not-an-id"})["current_view"] == "UNAVAILABLE"

    settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES = []
    with actor_context(owner):
        provider.integration_ptr.revoke_record_access("viewer", session.agent.principal_subject())
    assert _access(schema, session, owner, view)["current_view"] == "DENIED"


def test_a_viewed_record_binds_tool_arguments_only_while_viewer_and_agent_read_it(
    db: None, settings: Any,
) -> None:
    """The access panel's own evidence decides; only an absent argument takes the record."""

    owner = User.objects.create_user(username="viewed-record-owner")
    stranger = User.objects.create_user(username="viewed-record-stranger")
    session = _make_session(owner, "Viewed record assistant")
    with system_context(reason="fixtures.load"):
        provider = make_provider("viewed-model-source", owner=owner)
        model = InferenceModel.objects.create(provider=provider, name="Viewed model")
    view = {"kind": "record", "type": "agents/inference_model", "sqid": str(model.sqid)}
    # The agent cannot read it yet: nothing binds, so a search keeps its unbound scope.
    assert readable_viewed_record(session, view, viewer=owner) is None

    with actor_context(owner):
        provider.integration_ptr.grant_record_access("viewer", session.agent.principal_subject())
    viewed = readable_viewed_record(session, view, viewer=owner)
    assert viewed == ViewedRecord(resource_type="agents/inference_model", public_id=str(model.sqid))
    assert readable_viewed_record(session, view, viewer=stranger) is None
    assert readable_viewed_record(session, view, viewer=None) is None
    assert readable_viewed_record(session, {"kind": "list", "type": "agents/inference_model"}, viewer=owner) is None
    settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES = ["agents/inference_model"]
    assert readable_viewed_record(session, view, viewer=owner) is None

    bound = {"model": "agents/inference_model"}
    assert view_default_arguments(bound, {"query": "q"}, viewed) == {"query": "q", "model": str(model.sqid)}
    # An explicit null or value is the caller's choice and stays.
    assert view_default_arguments(bound, {"model": None}, viewed) == {"model": None}
    assert view_default_arguments(bound, {"model": ""}, viewed) == {"model": ""}
    assert view_default_arguments({"vault": "knowledge/vault"}, {}, viewed) == {}
    assert view_default_arguments(bound, {}, None) == {}


def test_protected_view_uses_the_sessions_effective_model(db: None, settings: Any) -> None:
    admin = create_platform_admin("access-deployment-admin")
    provider = make_provider("access-deployment", backend_class="ollama", credential=None)
    with system_context(reason="fixtures.load"):
        default = InferenceModel.objects.create(provider=provider, name="Default deployment")
        selected = InferenceModel.objects.create(provider=provider, name="Selected deployment")
        agent = Agent.objects.create(
            name="Deployment assistant",
            owner=admin,
            runtime_class="pydantic_restricted",
            runtime_status="running",
            model=default,
        )
        target = Agent.objects.create(name="Protected access target", owner=admin)
        target.system_grant_record_access("viewer", agent.principal_subject())
        default_deployment = default.deployment_identity()
        selected_deployment = selected.deployment_identity()
    settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES = ["agents/agent"]
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [default_deployment, selected_deployment]}

    session = AgentSession.objects.start(agent, actor=admin, user=admin, context={})
    session.select_model(str(selected.sqid), actor=admin)
    schema = console_schema()
    view = {"kind": "record", "type": "agents/agent", "sqid": str(target.sqid)}
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [selected_deployment]}
    assert _access(schema, session, admin, view)["current_view"] == "READABLE"
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [default_deployment]}
    assert _access(schema, session, admin, view)["current_view"] == "RESTRICTED"


def test_view_selection_with_an_unavailable_record_discloses_no_principal_verdict(db: None) -> None:
    owner = User.objects.create_user(username="access-view-owner")
    other = User.objects.create_user(username="private-view-owner")
    session = _make_session(owner, "Selection assistant")
    with system_context(reason="test mixed view selection fixtures"):
        granted = Agent.objects.create(name="Shared target", owner=owner)
        withheld = Agent.objects.create(name="Unshared target", owner=owner)
        hidden = Agent.objects.create(name="Hidden target", owner=other)
        granted.system_grant_record_access("viewer", session.agent.principal_subject())
        hidden.system_grant_record_access("viewer", session.agent.principal_subject())

    schema = console_schema()
    view = {"kind": "list", "type": "agents/agent"}
    assert _access(schema, session, owner, view)["current_view"] == "COLLECTION"
    dashboard = {**view, "kind": "dashboard"}
    assert _access(schema, session, owner, dashboard)["current_view"] == "COLLECTION"
    assert _access(schema, session, owner, {
        **dashboard, "sqids": [str(granted.sqid)],
    })["current_view"] == "UNAVAILABLE"
    assert _access(schema, session, owner, {**dashboard, "type": "overview"})["current_view"] == "UNAVAILABLE"
    assert _access(schema, session, owner, {**view, "sqids": [str(granted.sqid)]})["current_view"] == "READABLE"
    assert _access(schema, session, owner, {
        **view, "sqids": [str(granted.sqid), str(withheld.sqid)],
    })["current_view"] == "DENIED"
    for invalid in (str(hidden.sqid), "invalid-sqid"):
        assert _access(schema, session, owner, {
            **view, "sqids": [str(granted.sqid), invalid],
        })["current_view"] == "UNAVAILABLE"
        assert _access(schema, session, owner, {
            "kind": "record", "type": "agents/agent", "sqid": invalid,
        })["current_view"] == "UNAVAILABLE"


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_agent_grant_pages_exclude_hidden_targets_and_source_groups(
    db: None, monkeypatch: pytest.MonkeyPatch, storage: str,
) -> None:
    monkeypatch.setattr(roles, "PRINCIPAL_GRANT_PAGE_SIZE", 2)
    with relationship_storage(storage):
        owner = User.objects.create_user(username="grant-page-owner")
        other = User.objects.create_user(username="grant-page-outsider")
        session = _make_session(owner, "Grant inventory assistant")
        subject = session.agent.principal_subject()
        with system_context(reason="test visible grant inventory fixtures"):
            hidden = Agent.objects.create(name="Hidden grant target", owner=other)
            direct = Agent.objects.create(name="Direct grant target", owner=owner)
            group_visible = Agent.objects.create(name="Group grant target", owner=owner)
            hidden_source = Agent.objects.create(name="Hidden source target", owner=owner)
            visible_group = Group.objects.create(name="Visible source group")
            hidden_group = Group.objects.create(name="Hidden source group")
            grant_membership(container=visible_group, subject=owner)
            grant_membership(container=visible_group, subject=subject)
            grant_membership(container=hidden_group, subject=subject)
            direct.system_grant_record_access("viewer", subject)
            hidden.system_grant_record_access("viewer", subject)
            group_visible.system_grant_record_access("viewer", visible_group)
            hidden_source.system_grant_record_access("viewer", hidden_group)

        schema = console_schema()
        all_rows = []
        offset = 0
        while offset is not None:
            data = _access(schema, session, owner, grants=True, offset=offset)
            all_rows.extend(data["grants"])
            offset = data["next_grant_offset"]
        assert {row["target_id"] for row in all_rows} == {
            str(direct.sqid), str(group_visible.sqid), str(session.sqid), str(visible_group.sqid),
        }
        assert len(all_rows) == 4
        inherited = next(row for row in all_rows if row["target_id"] == str(group_visible.sqid))
        assert inherited["source_label"] == visible_group.name
        assert inherited["direct"] is False
        assert str(hidden.sqid) not in str(all_rows)
        assert str(hidden_group.sqid) not in str(all_rows)
        assert hidden_group.name not in str(all_rows)
        encoded = inherited["id"].removeprefix("grant_v1_")
        public_key = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        assert public_key[1] == str(group_visible.sqid)
        assert public_key[4] == str(visible_group.sqid)

        with system_context(reason="test administrative report compatibility"):
            admin_grants = roles.principal_access(subject).grants
        same_binding = next(row for row in admin_grants if row.target_id == str(group_visible.sqid))
        encoded = same_binding.id.removeprefix("grant_v1_")
        legacy_key = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        assert legacy_key[1] == str(group_visible.pk)
        assert legacy_key[4] == str(visible_group.pk)
        assert {str(hidden.sqid), str(hidden_source.sqid)} <= {row.target_id for row in admin_grants}
