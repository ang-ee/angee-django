"""Holder-only preferences and the live, constant-query roster audience."""

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import PermissionDenied, actor_context, system_context

from angee.base.checks import check_ownership
from angee.graphql.testing.documents import execute_schema, result_data
from angee.messaging.models import NotificationPolicy
from angee.spaces.testing.fixtures import roster as roster
from angee.spaces.testing.fixtures import spaces_console as spaces_console

Membership = apps.get_model("spaces", "Membership")
MessageSubtype = apps.get_model("messaging", "MessageSubtype")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
Queue = apps.get_model("work", "Queue")
ThreadFollower = apps.get_model("messaging", "ThreadFollower")


def test_only_the_confirmed_holder_sets_preferences_in_model_and_graphql(roster, spaces_console):
    """The holder gate: the member sets its own row; another seat and an unconfirmed holder are refused."""

    for target_seat, actor_seat, allowed in (
        ("member", "member", True), ("member", "moderator", False), ("member", "owner", False),
        ("member", "column_owner", False), ("member", "administrator", False),
        ("pending", "pending", False), ("dismissed", "dismissed", False),
    ):
        actor = roster.actors[actor_seat]
        row = Membership._base_manager.get(pk=roster.rows[target_seat].pk)
        before = (row.notification_policy, row.subtype_keys, row.updated_at)
        with actor_context(actor):
            if allowed:
                row.with_actor(actor).set_notifications(NotificationPolicy.EMAIL, [])
            else:
                with pytest.raises(PermissionDenied):
                    row.with_actor(actor).set_notifications(NotificationPolicy.EMAIL, [])
        result = execute_schema(
            spaces_console,
            '''mutation($id: ID!) { set_membership_notifications(
                id: $id, policy: MUTED, subtype_keys: ["comment"]
            ) { id notification_policy subtype_keys viewer_is_holder } }''',
            {"id": row.sqid}, user=actor,
        )
        if allowed:
            assert result_data(result)["set_membership_notifications"] == {
                "id": row.sqid, "notification_policy": "MUTED", "subtype_keys": ["comment"], "viewer_is_holder": True,
            }
        else:
            assert result.errors
            assert all(error.original_error is not None for error in result.errors)
            row.refresh_from_db()
            assert (row.notification_policy, row.subtype_keys, row.updated_at) == before


@pytest.mark.parametrize(("target_seat", "actor_seat", "expected"), [
    ("member", "member", True), ("viewer", "viewer", True),
    ("moderator", "moderator", True), ("owner", "owner", True),
    ("member", "moderator", False), ("member", "owner", False),
    ("member", "column_owner", False), ("member", "administrator", False),
    ("pending", "pending", False), ("dismissed", "dismissed", False),
])
def test_viewer_is_holder_follows_the_confirmed_seat(roster, spaces_console, target_seat, actor_seat, expected):
    """Reading a seat never makes an editor, manager, or inactive holder its preference owner."""

    # Keep pending and dismissed holders able to read the seat independently of its role.
    with system_context(reason="fixtures.load"):
        roster.group.visibility = "public"
        roster.group.save(update_fields=["visibility"])
    row = roster.rows[target_seat]
    result = execute_schema(
        spaces_console,
        '''query($id: String!) {
            space_memberships_by_pk(id: $id) { id viewer_is_holder }
        }''',
        {"id": row.sqid}, user=roster.actors[actor_seat],
    )
    assert result_data(result)["space_memberships_by_pk"] == {"id": row.sqid, "viewer_is_holder": expected}


def test_roster_holder_projection_has_a_constant_query_count(roster, spaces_console, django_assert_num_queries):
    """The optimized roster batches holder eligibility, including parties without user accounts."""

    with system_context(reason="fixtures.load"):
        for index in range(20):
            party = Party.objects.create(display_name=f"Roster guest {index}")
            Membership.objects.create(group=roster.group, party=party, role="member", status="confirmed")
    query = '''query($group: String!, $limit: Int!) {
        space_memberships(where: {group: {_eq: $group}}, limit: $limit) { id viewer_is_holder }
    }'''
    actor = roster.actors["member"]
    variables = {"group": roster.group.sqid, "limit": 1}
    result_data(execute_schema(spaces_console, query, variables, user=actor))
    with CaptureQueriesContext(connection) as captured:
        one = result_data(execute_schema(spaces_console, query, variables, user=actor))["space_memberships"]
    assert len(one) == 1
    with django_assert_num_queries(len(captured)):
        rows = result_data(execute_schema(spaces_console, query, {**variables, "limit": 30}, user=actor))[
            "space_memberships"
        ]
    assert len(rows) == len(roster.rows) + 20
    assert {row["id"] for row in rows if row["viewer_is_holder"]} == {roster.rows["member"].sqid}


def test_notification_preferences_validate_catalogue_and_preserve_row_on_error(roster):
    actor = roster.actors["member"]
    row = roster.rows["member"]
    with system_context(reason="fixtures.load"):
        MessageSubtype.objects.create(key="review_ready", name="Review ready")
    with actor_context(actor):
        for policy, keys in (
            (NotificationPolicy.INBOX, []), (NotificationPolicy.EMAIL, ["comment"]),
            (NotificationPolicy.MUTED, ["review_ready"]),
            (NotificationPolicy.INBOX, ["comment", "review_ready"]),
        ):
            row.with_actor(actor).set_notifications(policy, keys)
            row.refresh_from_db()
            assert row.notification_policy == policy
            assert row.subtype_keys == keys
        before = (row.notification_policy, row.subtype_keys, row.updated_at)
        for policy, keys in (
            ("unknown", []), (NotificationPolicy.EMAIL, [""]),
            (NotificationPolicy.EMAIL, [None]), (NotificationPolicy.EMAIL, [1]),
            (NotificationPolicy.EMAIL, ["comment", "comment"]),
            (NotificationPolicy.EMAIL, ["not_declared"]),
        ):
            with pytest.raises(ValidationError):
                row.with_actor(actor).set_notifications(policy, keys)
            row.refresh_from_db()
            assert (row.notification_policy, row.subtype_keys, row.updated_at) == before


def test_graphql_generated_writes_do_not_accept_preference_columns(roster, spaces_console):
    actor = roster.actors["column_owner"]
    row = roster.rows["member"]
    for column, value in (("notification_policy", '"muted"'), ("subtype_keys", '["comment"]')):
        for query in (
            f'''mutation {{ update_space_memberships_by_pk(pk_columns: {{id: "{row.sqid}"}},
                _set: {{{column}: {value}}}) {{ id }} }}''',
            f'''mutation {{ insert_space_memberships_one(object: {{group: "{roster.group.sqid}",
                party: "{roster.people['outsider'].sqid}", role: "member", {column}: {value}}}) {{ id }} }}''',
        ):
            result = execute_schema(spaces_console, query, user=actor)
            assert result.errors
            assert any(f"unknown field '{column}'" in error.message for error in result.errors)
    row.refresh_from_db()
    assert row.notification_policy == "inbox" and row.subtype_keys == []
    assert not Membership._base_manager.filter(group=roster.group, party=roster.people["outsider"]).exists()


def test_audience_has_one_audited_read_at_two_sizes_and_keeps_external_parties(roster, django_assert_num_queries):
    expected = {roster.people[role].pk: (NotificationPolicy.INBOX, ()) for role in ("owner", "moderator", "member")}
    for size in (3, 20):
        with system_context(reason="fixtures.load"):
            while len(expected) < size:
                party = Party.objects.create(display_name=f"External member {len(expected)}")
                Membership.objects.create(
                    group=roster.group, party=party, status="confirmed", role="member",
                    notification_policy="email", subtype_keys=["comment"],
                )
                expected[party.pk] = (NotificationPolicy.EMAIL, ("comment",))
        # One system-queryset audit INSERT and one roster SELECT at either size.
        with django_assert_num_queries(2):
            actual = {member.party_id: (member.notification_policy, member.subtype_keys)
                      for member in roster.group.thread_audience()}
        assert actual == expected
    assert not ThreadFollower._base_manager.exists()
    assert not Person._base_manager.filter(pk__in=set(expected) - {p.pk for p in roster.people.values()}).exists()


def test_queue_inherits_parent_audience_and_roster_changes_never_create_followers(roster, django_assert_num_queries):
    with system_context(reason="fixtures.load"):
        queue = Queue.objects.create(name="Queue", provision_stages=False)
        row = Membership.objects.create(
            group=queue, party=roster.people["member"], role="member", status="confirmed",
            notification_policy="muted",
        )
    assert queue._meta.get_field("owner").model is type(roster.group)
    assert not [error for error in check_ownership([apps.get_app_config("work")]) if error.obj is Queue]
    with django_assert_num_queries(2):
        audience = [(member.party_id, member.notification_policy) for member in queue.thread_audience()]
    assert audience == [(row.party_id, NotificationPolicy.MUTED)]
    with system_context(reason="fixtures.load"):
        row.delete()
    with django_assert_num_queries(2):
        assert list(queue.thread_audience()) == []
    assert not ThreadFollower._base_manager.exists()
