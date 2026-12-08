"""Focused contracts for the generic direct record-sharing surface."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from django.core.exceptions import ValidationError
from django.utils import translation
from django.utils.translation import gettext_noop
from rebac import PermissionDenied, SubjectRef, actor_context, system_context, to_subject_ref
from rebac.resources import model_for_resource_type, model_resource_type
from rebac.schema.parser import parse_zed

from angee.agents.models import Agent as AbstractAgent
from angee.base.models import base as base_models
from angee.base.models.identity import public_id_for
from angee.base.permissions import RecordGrant
from angee.graphql import sharing
from angee.graphql.data import metadata
from angee.graphql.sharing import RecordAccessType
from angee.projects.models import Task
from angee.projects.testing.fixtures import record_access_target as record_access_target
from angee.projects.testing.models import Project
from angee.storage.models import Drive
from angee.workflows.models import Workflow
from angee.workflows.testing.models import Workflow as ConcreteWorkflow


def test_require_access_binds_ambient_actor_until_explicitly_rebound(
    record_access_target: tuple[Project, Any, Any],
) -> None:
    project, owner, outsider = record_access_target

    with actor_context(owner):
        assert project.require_access("write") == to_subject_ref(owner)
    with actor_context(outsider):
        assert project.require_access("write") == to_subject_ref(owner)
        with pytest.raises(PermissionDenied, match="'write'"):
            project.require_access("write", outsider)
    assert project.actor() == to_subject_ref(outsider)


def test_require_access_explicit_actor_clears_sudo_and_retains_binding(
    record_access_target: tuple[Project, Any, Any],
) -> None:
    project, owner, outsider = record_access_target
    project.with_actor(owner).sudo(reason="test.require_access.instance")

    with actor_context(owner), system_context(reason="test.require_access.ambient"):
        with pytest.raises(PermissionDenied, match="'write'"):
            project.require_access("write", outsider)
        assert project.actor() == to_subject_ref(outsider)
        assert not project.is_sudo()
        project.require_access("write", owner)
    assert project.actor() == to_subject_ref(owner)


def test_require_access_pinned_actor_precedes_ambient_actor(
    record_access_target: tuple[Project, Any, Any],
) -> None:
    project, owner, outsider = record_access_target
    project.with_actor(outsider)

    with actor_context(owner), pytest.raises(PermissionDenied, match="'write'"):
        project.require_access("write")
    with system_context(reason="test.require_access.ambient"), pytest.raises(PermissionDenied, match="'write'"):
        project.require_access("write")
    project.with_actor(owner)
    with actor_context(outsider):
        assert project.require_access("write") == to_subject_ref(owner)


@pytest.mark.parametrize("binding", ["ambient", "pinned"])
def test_require_access_retains_requester_when_enforcement_is_disabled(record_access_target, settings, binding):
    project, owner, outsider = record_access_target
    settings.REBAC_ENABLED = False
    if binding == "pinned":
        project.with_actor(owner)
    with actor_context(owner if binding == "ambient" else outsider):
        assert project.require_access("write") == to_subject_ref(owner)
        assert project.actor() == to_subject_ref(owner)
    with pytest.raises(PermissionDenied, match="requires an actor"):
        type(project)(pk=project.pk).require_access("write")


@pytest.mark.parametrize("strict_mode", [False, True])
def test_require_access_fails_closed_without_actor_and_retains_system_scope(
    record_access_target: tuple[Project, Any, Any], settings: Any, strict_mode: bool,
) -> None:
    project, _owner, outsider = record_access_target

    settings.REBAC_STRICT_MODE = strict_mode
    with pytest.raises(PermissionDenied, match="requires an actor"):
        project.require_access("write")
    with system_context(reason="test.require_access.ambient"):
        project.require_access("write")
    project.sudo(reason="test.require_access.instance")
    with actor_context(outsider):
        # Native instance scope precedes ambient actors; an explicit requester clears it.
        project.require_access("write")
        with pytest.raises(PermissionDenied, match="'write'"):
            project.require_access("write", outsider)


def test_group_access_projects_canonical_subject_identity() -> None:
    access = SimpleNamespace(
        relation="viewer",
        subject=SubjectRef.of("auth/group", "42", "member"),
    )

    projected = RecordAccessType.from_direct("row_1", access, "Reviewers")

    assert projected.target_id == "row_1"
    group_model = model_for_resource_type("auth/group")
    assert group_model is not None
    assert projected.subject == f"auth/group:{public_id_for(group_model, 42)}#member"
    assert projected.subject_type == "auth/group"
    assert projected.label == "Reviewers"


def test_share_declarations() -> None:
    """Each model advertises only its declared, permission-gated sharing relations."""

    grants = dict.fromkeys(("viewer", "commenter", "editor", "manager"), "share")
    for model in (AbstractAgent, Task, Drive, Workflow):
        assert model.get_rebac_grantable() == grants


def test_share_labels_are_declared_beside_the_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """A label is its declared source-language message; an unlabelled relation is named after itself."""

    monkeypatch.setattr(Drive, "rebac_grantable", {
        "viewer": "share",
        "free_busy": "share",
        "editor": RecordGrant("share", gettext_noop("Delete")),
        # The composer renders a RecordGrant into the concrete model as this literal pair.
        "reviewer": ("share", "Reviewer"),
    })

    assert Drive.get_rebac_grantable() == dict.fromkeys(("viewer", "free_busy", "editor", "reviewer"), "share")
    with translation.override("fr"):
        assert translation.gettext("Delete") == "Supprimer"
        # The label is never translated, so metadata emitted under any active language is the same.
        assert [Drive.record_access_label(relation) for relation in ("viewer", "free_busy", "editor", "reviewer")] == [
            "Viewer", "Free busy", "Delete", "Reviewer",
        ]
    with pytest.raises(ValueError, match="does not declare grantable relation 'owner'"):
        Drive.record_access_label("owner")


def test_resource_metadata_carries_each_grant_relations_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """Share reads the label from the resource metadata, which takes it from the model's declaration."""

    definition = parse_zed(
        "definition storage/drive {\n"
        "    relation viewer: auth/user\n"
        "    relation editor: auth/user\n"
        "    permission share = viewer + editor\n"
        "}\n"
    ).get_definition("storage/drive")
    monkeypatch.setattr(metadata, "declared_rebac_definition", lambda model: definition)
    monkeypatch.setattr(Drive, "rebac_grantable", {
        "viewer": "share", "editor": RecordGrant("share", gettext_noop("Can edit")),
    })

    with translation.override("fr"):
        grantable = metadata._grantable_relations(Drive, {})

    assert [(item.relation, item.label, item.permission) for item in grantable] == [
        ("editor", "Can edit", "share"), ("viewer", "Viewer", "share"),
    ]


@pytest.mark.parametrize("relation,selectable", [("member", True), ("owner", False)])
def test_subject_picker_resource_matches_the_declared_relation(
    monkeypatch: pytest.MonkeyPatch, relation: str, selectable: bool,
) -> None:
    """A member-subject picker cannot submit another group subject relation."""

    group_model = model_for_resource_type("auth/group")
    assert group_model is not None
    definition = parse_zed(
        "definition storage/drive {\n"
        f"    relation viewer: auth/group#{relation}\n"
        "    permission share = viewer\n"
        "}\n"
    ).get_definition("storage/drive")
    monkeypatch.setattr(metadata, "declared_rebac_definition", lambda model: definition)
    resource = SimpleNamespace(model_label="iam.Group", subject_field="assignment_subject")

    grantable = metadata._grantable_relations(Drive, {group_model: cast(Any, resource)})

    assert len(grantable) == 1
    subject = grantable[0].subjects[0]
    assert subject.relation == relation
    assert subject.resource == ("iam.Group" if selectable else None)


@pytest.mark.parametrize(
    "backing",
    ("field=created_by", "const=admin", 'attribute={"field":"kind"}'),
)
def test_backed_share_relation_reports_a_system_check_error(
    monkeypatch: pytest.MonkeyPatch, backing: str,
) -> None:
    """Native backing objects need no kind attribute to reject a grant surface."""

    definition = parse_zed(
        "definition storage/drive {\n"
        f"    relation owner: auth/user // rebac:{backing}\n"
        "    permission write = owner\n"
        "}\n"
    ).get_definition("storage/drive")
    monkeypatch.setattr(Drive, "rebac_grantable", {"owner": "write"})
    monkeypatch.setattr(base_models, "declared_rebac_definition", lambda model: definition)

    errors = Drive._check_rebac_grantable()

    assert [error.id for error in errors] == ["angee.E016"]
    assert "backed relations cannot be granted" in errors[0].msg


def test_relation_options_are_authorized_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    target = SimpleNamespace(validate_record_access_target=lambda: None)

    class ShareModel:
        @classmethod
        def get_rebac_grantable(cls) -> dict[str, str]:
            return {"viewer": "share", "editor": "admin"}

    def authorize(_info: Any, _model: Any, _id: Any, permission: str) -> Any:
        if permission == "admin":
            raise ValidationError("denied")
        return target

    monkeypatch.setattr(sharing, "authorized_permission_target", authorize)

    resolved, allowed = sharing.authorized_record_access(None, ShareModel, "row_1")

    assert resolved is target
    assert allowed == ["viewer"]


def test_relation_options_require_authority_on_every_selected_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mixed selection cannot offer a relation authorized on just one target."""

    target = SimpleNamespace(validate_record_access_target=lambda: None)

    def authorize(_info: Any, _model: Any, target_id: str, permission: str) -> Any:
        if target_id == "limited":
            raise ValidationError("denied")
        return target

    monkeypatch.setattr(sharing, "authorized_permission_target", authorize)
    workflows = model_resource_type(ConcreteWorkflow)  # every relation is granted on ``share``
    query = sharing.RecordAccessQuery()

    assert [option.relation for option in query.record_access_options(None, workflows, ["full"])] == [
        "viewer", "commenter", "editor", "manager",
    ]
    with pytest.raises(ValidationError):  # no relation is authorized on every selected record
        query.record_access_options(None, workflows, ["full", "limited"])
    with pytest.raises(ValueError, match="at least one"):
        query.record_access_options(None, workflows, [])

