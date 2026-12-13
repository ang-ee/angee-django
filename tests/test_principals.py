"""Tests for Angee principal identities."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import SubjectRef, WildcardSubject, system_context

from angee.base.permissions import actor_user_id, user_subject_ref

User = get_user_model()
Agent = apps.get_model("agents", "Agent")
Workflow = apps.get_model("workflows", "Workflow")


def test_actor_user_id_skips_wildcard_readers() -> None:
    excluded = SubjectRef.of("auth/user", "42")
    assert actor_user_id(WildcardSubject("auth/user", excluded=frozenset({excluded}))) is None


def test_actor_user_id_rejects_an_invalid_canonical_pk_without_query(
    db: None,
) -> None:
    """Malformed user subjects cannot become attribution foreign keys."""

    actor = SubjectRef.of("auth/user", "not-a-primary-key")
    with CaptureQueriesContext(connection) as captured:
        assert actor_user_id(actor) is None
    assert captured.captured_queries == []


def test_actor_user_id_uses_the_models_prefixed_resource_type(settings: Any) -> None:
    """Attribution follows the same native type namespace as subject creation."""

    settings.REBAC_TYPE_PREFIX = "tenant/"
    assert actor_user_id(SubjectRef.of("tenant/auth/user", "42")) == 42
    assert actor_user_id(SubjectRef.of("auth/user", "42")) is None


@pytest.mark.django_db
def test_user_subject_ref_is_query_free_and_inverts_actor_user_id(settings: Any) -> None:
    """A bare key needs no existing row and follows the native subject namespace."""
    settings.REBAC_TYPE_PREFIX = "tenant/"
    with CaptureQueriesContext(connection) as captured:
        reference = user_subject_ref(user_id=42)
        assert reference == SubjectRef.of("tenant/auth/user", "42")
        assert actor_user_id(reference) == 42
        assert user_subject_ref(user=User(pk=42)) == reference
    assert not captured.captured_queries
    with pytest.raises(ValueError, match="user or user_id"):
        user_subject_ref()


def test_service_user_deactivation_refuses_a_person_account(db: None) -> None:
    """Only a service principal is deactivated by the deletion of its owner."""

    person = User.objects.create_user(username="principal-person", email="principal-person@example.com")
    with system_context(reason="test.service_user.person"), pytest.raises(ValidationError):
        person.deactivate_service()
    assert User._base_manager.get(pk=person.pk).is_active is True


def test_service_user_relations_keep_their_stored_shape() -> None:
    """Each participant declares its own relation, so composing the mixin alters no stored schema."""

    from django.db.migrations.state import ModelState

    from angee.iam.models import ServiceUserMixin

    assert issubclass(Agent, ServiceUserMixin) and issubclass(Workflow, ServiceUserMixin)
    shapes = {
        model._meta.label: {
            key: value for key, value in ModelState.from_model(model).fields["user"].deconstruct()[3].items()
            if key in {"related_name", "editable", "null", "blank"}
        }
        for model in (Agent, Workflow)
    }
    assert shapes == {
        "agents.Agent": {"related_name": "agent", "null": True, "blank": True},
        "workflows.Workflow": {"related_name": "workflow_principal", "editable": False, "null": True, "blank": True},
    }


@pytest.mark.parametrize("relation", ["missing", "foreign_key", "one_to_one"])
def test_service_user_participants_must_declare_their_user_one_to_one(relation: str) -> None:
    """A participant without its ``user`` one-to-one fails the model check, not its first sync."""

    from django.db import models
    from django.test.utils import isolate_apps

    from angee.iam.models import ServiceUserMixin

    with isolate_apps("django.contrib.contenttypes"):
        fields: dict[str, Any] = {"__module__": __name__, "Meta": type("Meta", (), {"app_label": "contenttypes"})}
        if relation == "foreign_key":
            fields["user"] = models.ForeignKey(get_user_model(), on_delete=models.PROTECT, related_name="+")
        elif relation == "one_to_one":
            fields["user"] = models.OneToOneField(get_user_model(), on_delete=models.PROTECT, related_name="+")
        participant = type("ServiceParticipant", (ServiceUserMixin,), fields)
        errors = [error for error in participant.check() if error.id == "angee.iam.E002"]

    assert len(errors) == (0 if relation == "one_to_one" else 1)
    assert all(error.obj is participant for error in errors)
    assert not [error for model in (Agent, Workflow) for error in model.check() if error.id == "angee.iam.E002"]
