"""Tests for IAM's REBAC-native people directory surface."""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from rebac import system_context
from rebac.models import active_relationship_model

from angee.base.testing.tables import model_tables
from angee.graphql.testing.documents import execute_schema, graphql_request, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_platform_admin
from angee.iam.testing import stable_user_factory as stable_user_factory
from angee.resources.models import Resource

pytestmark = pytest.mark.django_db

User = get_user_model()
iam_schema = importlib.import_module("angee.iam.schema")

_COLLEAGUES = """
    query Colleagues($search: String, $limit: Int) {
      colleagues(search: $search, limit: $limit) {
        id
        username
        display_name
        email
        is_active
      }
    }
"""


def _console_schema() -> Any:
    """Build the IAM-only console schema the runtime composes ``colleagues`` into."""

    return addon_schema(iam_schema.schemas, "console")


def _colleagues(actor: Any, *, search: str = "", limit: int = 20) -> list[dict[str, Any]]:
    """Execute the ``colleagues`` query as ``actor`` and return its rows."""

    data = result_data(
        execute_schema(
            _console_schema(),
            _COLLEAGUES,
            {"search": search, "limit": limit},
            request=graphql_request(actor),
        )
    )
    return list(data["colleagues"])


def test_member_picker_lists_only_readable_active_people(stable_user_factory: Any) -> None:
    """An administrator picks active members; guests and service accounts stay out."""

    actor = create_platform_admin("actor")
    peer = stable_user_factory("peer")
    stable_user_factory("inactive", is_active=False)
    stable_user_factory("service", kind="service")
    stable_user_factory("guest", audience="guest")
    assert {row["username"] for row in _colleagues(actor)} == {actor.username, peer.username}


def test_user_scopes_keep_the_selected_queryset(stable_user_factory: Any) -> None:
    """Colleague scopes chain onto a selected user queryset."""

    actor = create_platform_admin("actor")
    peer = stable_user_factory("peer")
    stable_user_factory("other")
    selected = User.objects.filter(pk__in=(actor.pk, peer.pk))

    assert set(selected.colleagues(actor).values_list("pk", flat=True)) == {actor.pk, peer.pk}
    assert set(selected.filter(pk=peer.pk).colleagues(actor).values_list("pk", flat=True)) == {peer.pk}


def test_guest_has_no_directory_even_for_their_own_account(stable_user_factory: Any) -> None:
    """A readable self-reference does not give a guest directory access."""

    actor = stable_user_factory("guest", audience="guest")
    assert _colleagues(actor) == []


def test_search_ordering_and_limit_are_user_collection_mechanics() -> None:
    """Search, deterministic ordering, and caps layer over actor-scoped members."""

    actor = create_platform_admin("search-actor")
    with system_context(reason="tests.iam.picker_members"):
        User.objects.create_user(
            username="grace", email="grace@example.com", first_name="Grace", last_name="Hopper", audience="member",
        )
        User.objects.create_user(
            username="alan", email="alan@example.com", first_name="Alan", last_name="Turing", audience="member",
        )
    assert {row["username"] for row in _colleagues(actor, search="hopper")} == {"grace"}
    assert [row["username"] for row in _colleagues(actor, limit=1)] == ["alan"]


class IamDemoResourceLedger(Resource):
    """Concrete resource ledger for IAM demo resource-load tests."""

    class Meta(Resource.Meta):
        """Django model options for the test ledger."""

        app_label = "base"
        abstract = False
        managed = False
        db_table = "test_iam_demo_resource"


@pytest.fixture
def iam_demo_resource_ledger(db: Any) -> Iterator[None]:
    """Create the resource ledger table used by IAM demo load tests."""

    del db
    with model_tables((IamDemoResourceLedger,)):
        yield


def _load_iam_demo_resources() -> None:
    """Load IAM's real demo resource tier through the resource manager."""

    IamDemoResourceLedger.objects.load_addons(
        (apps.get_app_config("iam"),),
        tiers=[Resource.Tier.DEMO],
        allow_non_dev=True,
    )


@pytest.mark.django_db(transaction=True)
def test_iam_demo_directory_is_the_platform_admins(iam_demo_resource_ledger: None) -> None:
    """IAM's demo people seed no directory reader: only the demo admin lists them."""

    del iam_demo_resource_ledger
    _load_iam_demo_resources()

    with system_context(reason="test.iam.demo-directory.actors"):
        admin, alice = User.objects.get(username="admin"), User.objects.get(username="alice")

    assert {row["username"] for row in _colleagues(admin)} == {"admin", "alice", "bob"}
    assert [row["username"] for row in _colleagues(alice)] == ["alice"]
    assert not active_relationship_model().objects.filter(resource_type="iam/directory").exists()


@pytest.mark.django_db(transaction=True)
def test_iam_demo_directory_includes_user_created_after_resource_load(iam_demo_resource_ledger: None) -> None:
    """The member picker includes an admitted account created after provisioning."""

    del iam_demo_resource_ledger
    _load_iam_demo_resources()

    with system_context(reason="test.iam.demo-directory.post-load-user"):
        admin = User.objects.get(username="admin")
        created_later = User.objects.create_user(username="charlie", email="charlie@example.com", audience="member")

    assert "charlie" in {row["username"] for row in _colleagues(admin)}
    assert [row["username"] for row in _colleagues(created_later)] == ["charlie"]


def test_anonymous_actor_is_denied(db: None) -> None:
    """``colleagues`` requires a signed-in actor."""

    del db
    result = execute_schema(
        _console_schema(),
        _COLLEAGUES,
        {"search": "", "limit": 20},
        request=graphql_request(AnonymousUser()),
    )

    assert result.errors is not None
