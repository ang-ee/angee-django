"""Tests for IAM permission-hub GraphQL surfaces.

IAM reads the active relationship model directly, so its grant, read and
revocation cases here run under both local relationship stores, each switched
through ``relationship_storage``, which carries the session baseline into it;
the other modules run Angee's configured ``registry`` store.
"""

from __future__ import annotations

import asyncio
import importlib
from contextlib import aclosing
from functools import partial
from typing import Any

import pytest
from asgiref.sync import sync_to_async
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import transaction
from rebac import (
    ObjectRef,
    RelationshipTuple,
    backend,
    resolve_subjects,
    system_context,
    to_object_ref,
    write_relationships,
)
from rebac.actors import to_subject_ref
from rebac.models import active_relationship_model
from rebac.resources import model_for_resource_type
from rebac.roles import ROLE_RELATION, grant, revoke

from angee.base.pagination import MAX_PAGE_SIZE
from angee.base.testing.fixtures import relationship_storage
from angee.graphql.data.metadata import _grantable_relations
from angee.graphql.publishing import connect_publishers, disconnect_publishers
from angee.graphql.subscriptions import subscribe
from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.documents import result_data as _data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_platform_admin as _platform_admin

# IAM's verbs read and rotate the request session, so every operation here carries one.
_execute = partial(execute_schema, session=True)

Project = apps.get_model("projects", "Project")
User = get_user_model()
iam_schema = importlib.import_module("angee.iam.schema")
iam_roles = importlib.import_module("angee.iam.roles")


@pytest.mark.django_db(transaction=True)
def test_group_membership_notifies_only_after_commit_without_row_fields() -> None:
    member = User.objects.create_user(username="membership-event-user")
    group_model = iam_schema.Group
    with system_context(reason="test.iam.group_membership_event"):
        group = group_model.objects.create(name="Membership notifications")
    subject = f"auth/user:{member.sqid}"
    was_connected = disconnect_publishers(group_model)
    connect_publishers(group_model)

    def change(*, add: bool = False, rollback: bool = False) -> None:
        with system_context(reason="test.iam.group_membership_event"), transaction.atomic():
            if add:
                group.add_member(subject)
            else:
                assert group.remove_member(subject)
            if rollback:
                transaction.set_rollback(True)

    async def scenario() -> None:
        ready = asyncio.Event()
        async with aclosing(subscribe(group_model, ready=ready)) as stream, asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(anext(stream))
            await asyncio.wait_for(ready.wait(), timeout=5)
            await sync_to_async(change)(add=True)
            added = await asyncio.wait_for(pending, timeout=5)
            assert (added.id, added.action, added.changed_fields, added.changed_values) == (
                str(group.sqid), "update", (), {},
            )
            pending = tasks.create_task(anext(stream))
            await sync_to_async(change)(rollback=True)
            done, _ = await asyncio.wait((pending,), timeout=0.1)
            assert not done
            await sync_to_async(change)()
            removed = await asyncio.wait_for(pending, timeout=5)
            assert (removed.id, removed.action, removed.changed_fields, removed.changed_values) == (
                str(group.sqid), "update", (), {},
            )

    try:
        asyncio.run(scenario())
    finally:
        disconnect_publishers(group_model)
        if was_connected:
            connect_publishers(group_model)


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("via_group", [False, True])
def test_platform_admin_is_grantable_without_django_superuser(
    db: None,
    storage: str,
    via_group: bool,
) -> None:
    """Direct and group admin grants control both the hub and resource arrows."""

    with relationship_storage(storage):
        admin = _platform_admin(f"grant-admin-{storage}-{via_group}")
        recipient = User.objects.create_user(username=f"recipient-{storage}-{via_group}")
        unrelated = User.objects.create_user(username=f"unrelated-{storage}-{via_group}")
        subject = recipient
        if via_group:
            with system_context(reason="test.platform_admin.group"):
                subject = iam_schema.Group.objects.create(name=f"Administrators {storage}")
                subject.add_member(str(to_subject_ref(recipient)))
        console = _schema("console")
        query = "query { iam_roles { id } }"

        def can_read_unrelated() -> bool:
            return backend().check_access(
                subject=to_subject_ref(recipient), action="list", resource=to_object_ref(unrelated),
            ).allowed

        assert not recipient.is_superuser
        assert _data(_execute(console, query, user=recipient))["iam_roles"] == []
        assert not can_read_unrelated()
        for mutation, expected in (("grant_role", True), ("revoke_role", False)):
            result = _data(_execute(
                console,
                f'mutation($subject: String!) {{ {mutation}(subject: $subject, role: "angee/role:admin") }}',
                {"subject": f"auth/group:{subject.sqid}#member" if via_group else f"auth/user:{subject.sqid}"},
                user=admin,
            ))
            assert result[mutation] is True
            assert bool(_data(_execute(console, query, user=recipient))["iam_roles"]) is expected
            assert can_read_unrelated() is expected
        recipient.refresh_from_db()
        assert not recipient.is_superuser


def test_permission_hub_queries_are_admin_only(
    db: None,
) -> None:
    """Console permission-hub queries require platform-admin reach."""

    plain = User.objects.create_user(username="hub-plain", email="plain@example.com")
    admin = _platform_admin("hub-admin")
    target = User.objects.create_user(username="hub-target", email="target@example.com")
    grant(actor=target, role="angee/role:auditor")
    console_schema = _schema("console")
    queries = [
        """
        query {
          rebac_schema {
            resource_type
            relations { name allowed_subject_types }
            permissions { name conditions { name } }
          }
        }
        """,
        """
        query {
          iam_overview {
            user_count
            role_count
            grant_count
            relationship_count
            privileged_grant_count
            unassigned_user_count
          }
        }
        """,
    ]

    for query in queries:
        denied = _execute(console_schema, query, user=plain)
        assert denied.errors is not None

        allowed = _execute(console_schema, query, user=admin)
        assert allowed.errors is None

    with system_context(reason="test.iam.permission_hub.promote"):
        User.objects.filter(pk=plain.pk).update(is_superuser=True)
    plain.refresh_from_db()
    assert _execute(console_schema, queries[0], user=plain).errors is not None

    grant(actor=plain, role="angee/role:admin")
    assert _execute(console_schema, queries[0], user=plain).errors is None
    revoke(actor=plain, role="angee/role:admin")
    assert _execute(console_schema, queries[0], user=plain).errors is not None


def test_users_resource_includes_service_accounts(
    db: None,
) -> None:
    """The identity catalogue includes service users so access grants can select agents."""

    admin = _platform_admin("hub-people-admin")
    User.objects.create_user(username="hub-person", email="hub-person@example.com")
    User.objects.create_user(
        username="hub-service",
        email="hub-service@example.com",
        kind="service",
    )

    data = _data(
        _execute(
            _schema("console"),
            """
            query {
              users(limit: 10) {
                username
                kind
              }
            }
            """,
            user=admin,
        )
    )

    assert {"username": "hub-person", "kind": "PERSON"} in data["users"]
    assert {"username": "hub-service", "kind": "SERVICE"} in data["users"]


def test_rebac_relationships_resource_is_admin_scoped(
    db: None,
) -> None:
    """The relationships Hasura resource lists rows for admins, empty otherwise.

    Unlike the authored queries that raised for a non-admin, the read-only
    relationship resource scopes through its ``get_queryset`` and returns the
    empty set for a non-admin actor (no forbidden error) — the admin-only
    console navigation already gates the surface.
    """

    plain = User.objects.create_user(username="rel-plain", email="rel-plain@example.com")
    admin = _platform_admin("rel-admin")
    grant(actor=admin, role="angee/role:auditor")
    console_schema = _schema("console")
    query = """
        query {
          rebac_relationships(limit: 50) {
            id
            resource_type
            resource_id
            relation
            subject_type
            subject_id
            subject_relation
            caveat_name
          }
        }
    """

    denied = _execute(console_schema, query, user=plain)
    assert denied.errors is None
    assert _data(denied)["rebac_relationships"] == []

    allowed = _execute(console_schema, query, user=admin)
    assert allowed.errors is None
    rows = _data(allowed)["rebac_relationships"]
    assert rows
    assert any(row["relation"] == ROLE_RELATION for row in rows)
    assert all(row["id"] for row in rows)


def test_roles_grants_resources_are_admin_scoped(
    db: None,
) -> None:
    """The ``iam_roles`` / ``iam_grants`` computed resources list for admins only.

    Their provider evaluates the platform-admin role graph before reading the
    tuple-backed rows. A non-admin must get the empty set.
    """

    plain = User.objects.create_user(
        username="rg-plain", email="rg-plain@example.com"
    )
    admin = _platform_admin("rg-admin")
    grant(actor=admin, role="angee/role:auditor")
    console_schema = _schema("console")
    query = """
        query {
          iam_roles(limit: 50) { id }
          iam_grants(limit: 50) { id }
        }
    """

    denied = _execute(console_schema, query, user=plain)
    assert denied.errors is None
    assert _data(denied)["iam_roles"] == []
    assert _data(denied)["iam_grants"] == []

    allowed = _execute(console_schema, query, user=admin)
    assert allowed.errors is None
    assert _data(allowed)["iam_roles"]
    assert _data(allowed)["iam_grants"]


def test_roles_query_excludes_role_types_missing_from_rebac_schema(
    db: None,
) -> None:
    """Tuple-derived roles are limited to resource types in the installed schema."""

    admin = _platform_admin("hub-role-filter-admin")
    target = User.objects.create_user(
        username="hub-role-filter-target",
        email="target@example.com",
    )
    grant(actor=target, role="angee/role:auditor")
    subject_ref = to_subject_ref(target)
    with system_context(reason="test orphaned role tuple"):
        active_relationship_model().objects.create(
            resource_type="notes/role",
            resource_id="note_admin",
            relation=ROLE_RELATION,
            subject_type=subject_ref.subject_type,
            subject_id=subject_ref.subject_id,
            optional_subject_relation=subject_ref.optional_relation,
            caveat_name="",
            caveat_context=None,
            expires_at=None,
        )
    console_schema = _schema("console")

    data = _data(
        _execute(
            console_schema,
            """
            query {
              iam_roles { id namespace label }
              iam_grants(limit: 10) { role }
            }
            """,
            user=admin,
        )
    )
    roles = data["iam_roles"]
    grants = data["iam_grants"]
    schema_role_types = iam_roles.schema_role_resource_types()

    assert {"id": "angee/role:admin", "namespace": "angee", "label": "Admin"} in roles
    assert {"id": "notes/role:note_admin", "namespace": "notes", "label": "Note Admin"} not in roles
    assert {f"{role['namespace']}/role" for role in roles} <= schema_role_types
    assert "angee/role:auditor" in {grant["role"] for grant in grants}
    assert "notes/role:note_admin" not in {grant["role"] for grant in grants}
    assert {grant["role"].split(":", 1)[0] for grant in grants} <= schema_role_types


def test_roles_include_declared_empty_and_tuple_only_legacy_rows(
    db: None,
) -> None:
    """Schema names are grantable while retained tuple-only role ids stay visible."""

    admin = _platform_admin("hub-role-catalogue-admin")
    target = User.objects.create_user(username="hub-role-catalogue-target")
    subject = to_subject_ref(target)
    with system_context(reason="test tuple-only legacy role"):
        active_relationship_model().objects.create(
            resource_type="angee/role",
            resource_id="retired_operator",
            relation=ROLE_RELATION,
            subject_type=subject.subject_type,
            subject_id=subject.subject_id,
            optional_subject_relation=subject.optional_relation,
            caveat_name="",
            caveat_context=None,
        )

    rows = _data(
        _execute(
            _schema("console"),
            "query { iam_roles(limit: 1000) { id declared grantable } }",
            user=admin,
        )
    )["iam_roles"]

    assert {
        "id": "knowledge/role:vault_viewer",
        "declared": True,
        "grantable": True,
    } in rows
    assert {
        "id": "angee/role:retired_operator",
        "declared": False,
        "grantable": False,
    } in rows
    admin_role = next(row for row in rows if row["id"] == "angee/role:admin")
    assert admin_role == {
        "id": "angee/role:admin",
        "declared": True,
        "grantable": True,
    }
    rejected = _execute(
        _schema("console"),
        """
        mutation($subject: String!) {
          grant_role(subject: $subject, role: "angee/role:retired_operator")
        }
        """,
        {"subject": str(subject)},
        user=admin,
    )
    assert rejected.errors is not None


def test_the_overview_reads_only_grantable_roles_within_one_page(db: None) -> None:
    """The overview's grant picker reads ``where: {grantable}`` with ``limit`` at the page bound.

    The grantable catalogue is the composition's declared role objects; this one
    composes every framework addon, and it fits the page with room to spare.
    """

    admin = _platform_admin("hub-role-page-admin")
    subject = to_subject_ref(User.objects.create_user(username="hub-role-page-target"))
    with system_context(reason="test tuple-only legacy role"):
        active_relationship_model().objects.create(
            resource_type="angee/role", resource_id="retired_reviewer", relation=ROLE_RELATION,
            subject_type=subject.subject_type, subject_id=subject.subject_id,
            optional_subject_relation=subject.optional_relation, caveat_name="", caveat_context=None,
        )
    rows = _data(_execute(
        _schema("console"),
        f"query {{ iam_roles(where: {{grantable: {{_eq: true}}}}, limit: {MAX_PAGE_SIZE}) {{ id grantable }} }}",
        user=admin,
    ))["iam_roles"]
    grantable = [row for row in iam_roles.permission_hub_roles(limit=None) if row.grantable]
    assert {row["id"] for row in rows} == {row.id for row in grantable}
    assert all(row["grantable"] for row in rows)
    assert "angee/role:retired_reviewer" not in {row["id"] for row in rows}
    assert len(grantable) * 2 < MAX_PAGE_SIZE


def test_grants_query_labels_principals_by_display_name(
    db: None,
) -> None:
    """The grants list surfaces each principal's display name, not a raw id."""

    admin = _platform_admin("hub-label-admin")
    named = User.objects.create_user(
        username="hub-label-named",
        email="named@example.com",
        first_name="Named",
        last_name="Owner",
    )
    plain = User.objects.create_user(
        username="hub-label-plain",
        email="plain@example.com",
    )
    grant(actor=named, role="angee/role:auditor")
    grant(actor=plain, role="angee/role:auditor")

    data = _data(
        _execute(
            _schema("console"),
            """
            query {
              iam_grants(limit: 50) { subject_id subject_label }
            }
            """,
            user=admin,
        )
    )
    labels = {
        row["subject_id"]: row["subject_label"]
        for row in data["iam_grants"]
    }
    assert labels[str(named.sqid)] == "Named Owner"
    assert labels[str(plain.sqid)] == "hub-label-plain"


def test_iam_overview_aggregates_do_not_depend_on_paginated_rows(
    db: None,
) -> None:
    """The IAM overview is a backend aggregate, not a summary of page-limited rows."""

    admin = _platform_admin("hub-overview-admin")
    for index in range(505):
        User.objects.create_user(
            username=f"hub-overview-target-{index:03d}",
            email=f"target-{index:03d}@example.com",
        )
    User.objects.create_user(
        username="zz-hub-overview-service",
        kind="service",
    )
    targets = list(
        User.objects.sudo(reason="test.iam.overview.targets")
        .filter(username__startswith="hub-overview-target-")
        .order_by("username")
    )
    # Installed principals (statement sources) carry their own grants; the test
    # asserts what it adds on top of that seeded baseline.
    seeded = _data(
        _execute(
            _schema("console"),
            """
            query {
              iam_grants_aggregate { aggregate { count } }
              iam_overview { grant_count relationship_count }
            }
            """,
            user=admin,
        )
    )
    seeded_grants = seeded["iam_grants_aggregate"]["aggregate"]["count"]
    seeded_relationships = seeded["iam_overview"]["relationship_count"]
    grant(actor=targets[0], role="angee/role:auditor")
    grant(actor=targets[-1], role="angee/role:auditor")
    grant(actor=targets[-1], role="angee/role:admin")

    data = _data(
        _execute(
            _schema("console"),
            """
            query {
              users(limit: 1) { username }
              users_aggregate {
                aggregate { count }
              }
              iam_grants(limit: 1) { role }
              iam_grants_aggregate {
                aggregate { count }
              }
              iam_overview(peek_limit: 2) {
                user_count
                role_count
                grant_count
                relationship_count
                privileged_grant_count
                unassigned_user_count
                namespaces {
                  namespace
                  role_count
                  grant_count
                }
                privileged_grants {
                  subject_id
                  subject_label
                  role
                }
                unassigned_users {
                  username
                }
              }
            }
            """,
            user=admin,
        )
    )

    overview = data["iam_overview"]
    assert len(data["users"]) == 1
    assert len(data["iam_grants"]) == 1
    assert data["users_aggregate"]["aggregate"]["count"] == 507
    assert data["iam_grants_aggregate"]["aggregate"]["count"] == seeded_grants + 3
    assert overview["user_count"] == 507
    assert overview["role_count"] == len(iam_roles.permission_hub_roles(limit=None))
    assert overview["grant_count"] == seeded_grants + 3
    assert overview["relationship_count"] == seeded_relationships + 3
    assert overview["privileged_grant_count"] == 2
    assert overview["unassigned_user_count"] == 504
    angee_namespace = next(row for row in overview["namespaces"] if row["namespace"] == "angee")
    assert angee_namespace["grant_count"] == 4
    assert [row["role"] for row in overview["privileged_grants"]] == [
        "angee/role:admin",
        "angee/role:admin",
    ]
    assert [row["username"] for row in overview["unassigned_users"]] == [
        "hub-overview-target-001",
        "hub-overview-target-002",
    ]


def test_iam_overview_privileged_grants_on_registry_relationship_storage(
    db: None,
) -> None:
    """Privileged-grant filtering works on the FK-backed registry relationship store.

    The denormalized relationship field names exist there only through the
    storage mode's queryset kwargs translation; a filter built from Q objects
    bypasses it.
    """

    admin = _platform_admin("hub-registry-admin")
    auditor = User.objects.create_user(
        username="hub-registry-auditor",
        email="registry-auditor@example.com",
    )
    grant(actor=auditor, role="angee/role:auditor")

    overview = _data(
        _execute(
            _schema("console"),
            """
            query {
              iam_overview(peek_limit: 5) {
                grant_count
                privileged_grant_count
                privileged_grants { role }
              }
            }
            """,
            user=admin,
        )
    )["iam_overview"]

    assert overview["grant_count"] == 2
    assert overview["privileged_grant_count"] == 1
    assert [row["role"] for row in overview["privileged_grants"]] == ["angee/role:admin"]


def test_permission_hub_mutations_are_admin_only(
    db: None,
) -> None:
    """Console role-grant mutations require platform-admin reach."""

    plain = User.objects.create_user(username="hub-mutate-plain", email="plain@example.com")
    admin = _platform_admin("hub-mutate-admin")
    target = User.objects.create_user(username="hub-mutate-target", email="target@example.com")
    console_schema = _schema("console")
    grant_mutation = """
        mutation Grant($subject: String!, $role: String!) {
          grant_role(subject: $subject, role: $role)
        }
    """
    revoke_mutation = """
        mutation Revoke($subject: String!, $role: String!) {
          revoke_role(subject: $subject, role: $role)
        }
    """
    variables = {
        "subject": f"auth/user:{target.sqid}",
        "role": "knowledge/role:vault_viewer",
    }

    denied_grant = _execute(console_schema, grant_mutation, variables, user=plain)
    assert denied_grant.errors is not None

    granted = _data(_execute(console_schema, grant_mutation, variables, user=admin))
    assert granted["grant_role"] is True
    stored = active_relationship_model().objects.get(
        resource_type="knowledge/role",
        resource_id="vault_viewer",
        relation=ROLE_RELATION,
        subject_type="auth/user",
    )
    assert stored.subject_id == str(target.pk)

    denied_revoke = _execute(console_schema, revoke_mutation, variables, user=plain)
    assert denied_revoke.errors is not None

    revoked = _data(_execute(console_schema, revoke_mutation, variables, user=admin))
    assert revoked["revoke_role"] is True


def test_grant_role_then_revoke_role_writes_and_removes_role_tuple(
    db: None,
) -> None:
    """The permission-hub mutations persist and remove direct role tuples."""

    admin = _platform_admin("hub-write-admin")
    target = User.objects.create_user(username="hub-write-target", email="target@example.com")
    console_schema = _schema("console")
    variables = {
        "subject": str(to_subject_ref(target)),
        "role": "knowledge/role:vault_viewer",
    }

    granted = _data(
        _execute(
            console_schema,
            """
            mutation Grant($subject: String!, $role: String!) {
              grant_role(subject: $subject, role: $role)
            }
            """,
            variables,
            user=admin,
        )
    )

    assert granted["grant_role"] is True
    assert _role_membership_exists(target, variables["role"])

    revoked = _data(
        _execute(
            console_schema,
            """
            mutation Revoke($subject: String!, $role: String!) {
              revoke_role(subject: $subject, role: $role)
            }
            """,
            variables,
            user=admin,
        )
    )

    assert revoked["revoke_role"] is True
    assert not _role_membership_exists(target, variables["role"])


def test_grant_role_accepts_canonical_user_subject(
    db: None,
) -> None:
    """The grant mutation accepts the canonical subject exposed by UserType."""

    admin = _platform_admin("hub-relay-admin")
    target = User.objects.create_user(
        username="hub-relay-target",
        email="target@example.com",
    )
    console_schema = _schema("console")
    variables = {
        "subject": str(to_subject_ref(target)),
        "role": "knowledge/role:vault_viewer",
    }

    granted = _data(
        _execute(
            console_schema,
            """
            mutation Grant($subject: String!, $role: String!) {
              grant_role(subject: $subject, role: $role)
            }
            """,
            variables,
            user=admin,
        )
    )

    assert granted["grant_role"] is True
    assert _role_membership_exists(target, variables["role"])

    revoked = _data(
        _execute(
            console_schema,
            """
            mutation Revoke($subject: String!, $role: String!) {
              revoke_role(subject: $subject, role: $role)
            }
            """,
            variables,
            user=admin,
        )
    )

    assert revoked["revoke_role"] is True
    assert not _role_membership_exists(target, variables["role"])


def test_grant_role_rejects_noncanonical_subject(
    db: None,
) -> None:
    """Encoded Relay IDs are not accepted as public principal IDs."""

    admin = _platform_admin("hub-relay-guard-admin")
    target = User.objects.create_user(
        username="hub-relay-guard-target",
        email="target@example.com",
    )
    console_schema = _schema("console")
    role = "angee/role:relay_guard"
    result = _execute(
        console_schema,
        """
        mutation Grant($subject: String!, $role: String!) {
          grant_role(subject: $subject, role: $role)
        }
        """,
        {
            "subject": f"OAuthClientType:{getattr(target, 'sqid', target.pk)}",
            "role": role,
        },
        user=admin,
    )

    assert result.errors is not None
    assert not _role_membership_exists(target, role)


def test_revoke_role_returns_false_for_missing_membership(
    db: None,
) -> None:
    """No-op role revocation reports false."""

    admin = _platform_admin("hub-noop-admin")
    target = User.objects.create_user(username="hub-noop-target", email="target@example.com")
    role = "angee/role:missing"
    console_schema = _schema("console")

    result = _data(
        _execute(
            console_schema,
            """
            mutation Revoke($subject: String!, $role: String!) {
              revoke_role(subject: $subject, role: $role)
            }
            """,
            {"subject": str(to_subject_ref(target)), "role": role},
            user=admin,
        )
    )

    assert result["revoke_role"] is False
    assert not _role_membership_exists(target, role)


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_caveat_metadata_keeps_grant_identity_and_revokes_membership(db: None, storage: str) -> None:
    """Changing a condition keeps the grant's ID; revocation removes its current metadata."""

    with relationship_storage(storage):
        admin = _platform_admin(f"hub-caveat-{storage}-admin")
        target = User.objects.create_user(username=f"hub-caveat-{storage}-target")
        subject = to_subject_ref(target)
        role = "angee/role:auditor"
        role_ref = ObjectRef.parse(role)
        with system_context(reason="test caveated grants"):
            row = active_relationship_model().objects.create(
                resource_type=role_ref.resource_type,
                resource_id=role_ref.resource_id,
                relation=ROLE_RELATION,
                subject_type=subject.subject_type,
                subject_id=subject.subject_id,
                optional_subject_relation=subject.optional_relation,
            )
        for caveat_name in ("", "business_hours", "trusted_network"):
            with system_context(reason="test grant metadata"):
                row.caveat_name = caveat_name
                row.caveat_context = {"version": 1} if caveat_name else None
                row.save(update_fields=["caveat_name", "caveat_context"])
            listed = _data(_execute(
                _schema("console"),
                "query { iam_grants(limit: 50) { id subject_id role caveat_name } }",
                user=admin,
            ))["iam_grants"]
            selected = [item for item in listed if item["subject_id"] == str(target.sqid) and item["role"] == role]
            assert selected == [{
                "id": f"{subject.subject_type}:{subject.subject_id}:{role}",
                "subject_id": str(target.sqid), "role": role, "caveat_name": caveat_name,
            }]

        revoked = _data(_execute(
            _schema("console"),
            """
            mutation Revoke($subject: String!, $role: String!) {
              revoke_role(subject: $subject, role: $role)
            }
            """,
            {"subject": str(subject), "role": role},
            user=admin,
        ))
        assert revoked["revoke_role"] is True
        assert not active_relationship_model().objects.filter(pk=row.pk).exists()


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_group_revocation_removes_caveated_membership(db: None, storage: str) -> None:
    with relationship_storage(storage):
        admin = _platform_admin(f"group-caveat-{storage}-admin")
        target = User.objects.create_user(username=f"group-caveat-{storage}-target")
        subject = to_subject_ref(target)
        with system_context(reason="test caveated group membership"):
            group = iam_schema.Group.objects.create(name="Conditional membership")
            resource = to_object_ref(group)
            row = active_relationship_model().objects.create(
                resource_type=resource.resource_type, resource_id=resource.resource_id, relation=ROLE_RELATION,
                subject_type=subject.subject_type, subject_id=subject.subject_id,
                caveat_name="business_hours", caveat_context={"version": 1},
            )
        result = _data(_execute(
            _schema("console"),
            """mutation Remove($group: ID!, $subject: String!) {
                remove_group_member(group_id: $group, subject: $subject)
            }""",
            {"group": str(group.sqid), "subject": str(subject)}, user=admin,
        ))
        assert result["remove_group_member"] is True
        assert not active_relationship_model().objects.filter(pk=row.pk).exists()


def test_role_refs_are_current_user_only(
    db: None,
) -> None:
    """Role refs are exposed only for the session user."""

    alice = User.objects.create_user(username="hub-alice", email="alice@example.com")
    bob = User.objects.create_user(username="hub-bob", email="bob@example.com")
    grant(actor=alice, role="angee/role:alice_only")
    grant(actor=bob, role="angee/role:bob_only")
    public_schema = _schema("public")

    data = _data(
        _execute(
            public_schema,
            """
            query {
              current_user { username role_refs }
            }
            """,
            user=alice,
        )
    )

    assert data["current_user"] == {
        "username": "hub-alice",
        "role_refs": ["angee/role:alice_only"],
    }
    public_sdl = public_schema.as_str()
    assert "users(" not in public_sdl
    assert "grants(" not in public_sdl
    assert "rebac_relationships(" not in public_sdl
    assert "role_refs" not in _type_block(public_sdl, "UserType")


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_group_members_and_bindings_preserve_canonical_tuple_identity(
    db: None,
    storage: str,
) -> None:
    """Group detail projects direct members and group-set bindings in both stores."""

    with relationship_storage(storage):
        admin = _platform_admin(f"group-detail-{storage}-admin")
        member = User.objects.create_user(username=f"group-detail-{storage}-member")
        with system_context(reason="test group detail setup"):
            group = iam_schema.Group.objects.create(name=f"Reviewers {storage}")
        subject = f"auth/user:{member.sqid}"
        schema = _schema("console")

        added = _data(
            _execute(
                schema,
                """
                mutation($group: ID!, $subject: String!) {
                  add_group_member(group_id: $group, subject: $subject)
                }
                """,
                {"group": group.sqid, "subject": subject},
                user=admin,
            )
        )
        assert added["add_group_member"] is True
        group_subject = to_subject_ref(group)
        with system_context(reason="test group role binding"):
            write_relationships([
                RelationshipTuple(
                    resource=ObjectRef("storage/role", "storage_admin"),
                    relation=ROLE_RELATION,
                    subject=group_subject,
                ),
            ])

        detail = _data(
            _execute(
                schema,
                """
                query($group: String!) {
                  groups_by_pk(id: $group) {
                    id
                    assignment_subject
                    members { id subject subject_type subject_id label caveat_name }
                    bindings {
                      id resource resource_type resource_id relation caveat_name
                      target_model target_id
                    }
                  }
                }
                """,
                {"group": group.sqid},
                user=admin,
            )
        )["groups_by_pk"]
        assert detail["assignment_subject"] == f"auth/group:{group.sqid}#member"
        assert detail["members"][0]["subject"] == subject
        assert detail["members"][0]["subject_id"] == str(member.sqid)
        assert detail["members"][0]["label"] == member.username
        binding = next(row for row in detail["bindings"] if row["resource"] == "storage/role:storage_admin")
        assert binding["target_model"] == "iam.Role"
        assert binding["target_id"] == "storage/role:storage_admin"

        removed = _data(
            _execute(
                schema,
                """
                mutation($group: ID!, $subject: String!) {
                  remove_group_member(group_id: $group, subject: $subject)
                }
                """,
                {"group": group.sqid, "subject": subject},
                user=admin,
            )
        )
        assert removed["remove_group_member"] is True


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_recipient_resources_follow_user_and_group_read_permissions(
    db: None,
    storage: str,
) -> None:
    """A non-admin sharer discovers readable service users and its member groups."""

    with relationship_storage(storage):
        actor = User.objects.create_user(username=f"recipient-{storage}")
        service = User.objects.create_user(
            username=f"recipient-service-{storage}", kind="service", first_name="Research agent",
        )
        hidden = User.objects.create_user(username=f"recipient-hidden-{storage}")
        with system_context(reason="test recipient group setup"):
            group = iam_schema.Group.objects.create(name=f"Project reviewers {storage}")
            hidden_group = iam_schema.Group.objects.create(name=f"Other reviewers {storage}")
        with system_context(reason="test.iam.recipient.grants"):
            write_relationships([
                RelationshipTuple(
                    resource=to_object_ref(service), relation="directory_reader", subject=to_subject_ref(actor),
                ),
                RelationshipTuple(
                    resource=to_object_ref(group), relation="member", subject=to_subject_ref(actor),
                ),
            ])
        schema = _schema("console")
        metadata = {item.model_label: item for item in schema.angee_resources}
        user_subject_field = metadata["iam.User"].subject_field
        group_subject_field = metadata["iam.Group"].subject_field
        assert user_subject_field and group_subject_field
        assert metadata["iam.Group"].resource_type == "auth/group"
        assert model_for_resource_type("auth/group") is iam_schema.Group
        grantable = _grantable_relations(
            Project, {item.model: item for item in schema.angee_resources if item.model is not None},
        )
        reader = next(item for item in grantable if item.relation == "reader")
        assert {(subject.type, subject.relation, subject.resource) for subject in reader.subjects} == {
            ("auth/user", None, "iam.User"),
            ("auth/group", "member", "iam.Group"),
        }
        group_id = group.sqid
        query = f"""
            query {{
              users(limit: 50) {{ id username first_name {user_subject_field} }}
              groups(limit: 50) {{ id name {group_subject_field} }}
            }}
        """
        data = _data(_execute(schema, query, user=actor))
        # The sharer is offered their own account and the account named to them.
        assert sorted(data["users"], key=lambda row: row["username"]) == [
            {
                "id": actor.sqid,
                "username": actor.username,
                "first_name": "",
                user_subject_field: f"auth/user:{actor.sqid}",
            },
            {
                "id": service.sqid,
                "username": service.username,
                "first_name": "Research agent",
                user_subject_field: f"auth/user:{service.sqid}",
            },
        ]
        assert data["groups"] == [{
            "id": group_id,
            "name": group.name,
            group_subject_field: f"auth/group:{group.sqid}#member",
        }]
        assert to_subject_ref(group).subject_id == str(group.pk)
        assert to_subject_ref(group).subject_id != group_id
        assert str(resolve_subjects([to_subject_ref(group)])[to_subject_ref(group)]) == group.name
        assert _execute(schema, query).errors is not None

        admin = _platform_admin(f"recipient-admin-{storage}")
        all_data = _data(_execute(schema, query, user=admin))
        assert hidden.username in {row["username"] for row in all_data["users"]}
        assert hidden_group.name in {row["name"] for row in all_data["groups"]}


def _role_membership_exists(user: Any, role: str) -> bool:
    """Return whether ``user`` directly holds ``role``."""

    subject_ref = to_subject_ref(user)
    role_ref = ObjectRef.parse(role)
    with system_context(reason="test iam permission hub assertions"):
        return active_relationship_model().objects.filter(
            resource_type=role_ref.resource_type,
            resource_id=role_ref.resource_id,
            relation=ROLE_RELATION,
            subject_type=subject_ref.subject_type,
            subject_id=subject_ref.subject_id,
            optional_subject_relation=subject_ref.optional_relation,
            caveat_name="",
        ).exists()


def _schema(name: str) -> Any:
    """Build one IAM-only GraphQL schema bucket."""

    return addon_schema(iam_schema.schemas, name)


def _type_block(sdl: str, type_name: str) -> str:
    """Return one GraphQL type block from ``sdl``."""

    marker = f"type {type_name} "
    start = sdl.index(marker)
    end = sdl.index("\n}", start) + 2
    return sdl[start:end]

def test_stored_assignment_subject_labels_ignore_activity_and_option_pagination(db: None) -> None:
    """Stored user/group aliases retain names; people's names resolve for everyone, unreadable groups never."""
    admin = _platform_admin("subject-label-admin")
    reader = User.objects.create_user(username="subject-label-reader", first_name="Reader")
    inactive = User.objects.create_user(username="subject-label-inactive", first_name="Former", is_active=False)
    with system_context(reason="test subject label group fixture"):
        group = iam_schema.Group.objects.create(name="Stored group")
    subjects = [str(to_subject_ref(inactive)), f"auth/user:{inactive.sqid}",
                f"auth/group:{group.sqid}#member", f"auth/user:{reader.sqid}", "invalid", "auth/user:999999"]
    query = """query($subjects: [String!]!) {
      users(limit: 1, order_by: [{first_name: asc}]) { assignment_subject }
      iam_assignment_subject_labels(subjects: $subjects) { subject label }
    }"""
    result = _data(_execute(_schema("console"), query, {"subjects": subjects}, user=admin))
    labels = {row["subject"]: row["label"] for row in result["iam_assignment_subject_labels"]}
    assert labels == {subjects[0]: "Former", subjects[1]: "Former", subjects[2]: "Stored group", subjects[3]: "Reader"}
    assert subjects[1] not in {row["assignment_subject"] for row in result["users"]}
    visible = _data(_execute(_schema("console"), """query($subjects: [String!]!) {
      iam_assignment_subject_labels(subjects: $subjects) { subject label }
    }""", {"subjects": subjects}, user=reader))
    # Everyone signed in reads a person's name; a group the reader cannot read stays unlabelled.
    assert visible["iam_assignment_subject_labels"] == [
        {"subject": subjects[0], "label": "Former"},
        {"subject": subjects[1], "label": "Former"},
        {"subject": subjects[3], "label": "Reader"},
    ]
