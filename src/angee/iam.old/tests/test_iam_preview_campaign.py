"""Preview authority and role exclusions are scoped in SQL before the cap."""

import re

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import (
    system_context,
    to_subject_ref,
)
from rebac.roles import grant as grant_role

from angee.base.testing.queries import statement_body, statement_startswith
from angee.iam.testing import create_platform_admin, create_user
from angee.iam.testing.fixtures import iam_admin as iam_admin

Group = apps.get_model("iam", "Group")


User = get_user_model()


def test_viewable_people_excludes_self_inactive_service_staff_superuser_and_effective_admin(iam_admin):
    target = create_user("ordinary", password=None)
    for name, attrs in [
        ("inactive", {"is_active": False}),
        ("service", {"kind": "service"}),
        ("staff", {"is_staff": True}),
        ("superuser", {"is_superuser": True}),
    ]:
        create_user(name, **attrs)
    direct_admin = create_platform_admin("direct-admin", password=None)
    inherited_admin = create_user("inherited-admin", audience="member", password=None)
    with system_context(reason="test.preview.group-admin"):
        group = Group.objects.create(name="Administrators")
        group.add_member(str(to_subject_ref(inherited_admin)))
        grant_role(actor=group, role="angee/role:admin")
    assert not direct_admin.is_staff and not direct_admin.is_superuser
    assert not inherited_admin.is_staff and not inherited_admin.is_superuser
    assert User.objects.admit_view_as(iam_admin, str(target.sqid)) == target
    assert User.objects.admit_view_as(iam_admin, str(direct_admin.sqid)) is None
    assert User.objects.admit_view_as(iam_admin, str(inherited_admin.sqid)) is None
    assert User.objects.viewable_people(iam_admin) == [target]


def test_own_account_read_does_not_grant_preview(iam_admin):
    actor = create_user("reader")
    target = create_user("target")
    assert User.objects.visible_people(actor) == [actor]
    assert User.objects.viewable_people(actor) == []
    assert not target.with_actor(actor).has_access("manage")


def test_viewable_people_search_and_ordering_precede_limit(iam_admin):
    for username, first, last, email in [
        ("zoe", "Zoe", "Target", "zoe@example.com"),
        ("amy", "Amy", "Target", "amy@example.com"),
        ("other", "Other", "Person", "unique@example.com"),
    ]:
        create_user(username, email, first_name=first, last_name=last, password=None)
    assert [u.username for u in User.objects.viewable_people(iam_admin, search=" target ", limit=1)] == ["amy"]
    assert [u.username for u in User.objects.viewable_people(iam_admin, search="unique@")] == ["other"]


@pytest.mark.parametrize("limit,cap", [(0, 1), (2, 2), (1000, 25)])
def test_picker_applies_sql_admission_before_the_capped_limit(iam_admin, monkeypatch, limit, cap):
    User._base_manager.bulk_create([User(username=f"candidate-{i:03}", password="!") for i in range(80)])
    for name, attrs in [
        ("000-staff", {"is_staff": True}),
        ("000-superuser", {"is_superuser": True}),
        ("000-inactive", {"is_active": False}),
        ("000-service", {"kind": "service"}),
    ]:
        create_user(name, **attrs)
    def readmission(*args):
        pytest.fail("The picker must not re-admit individual candidates")

    monkeypatch.setattr(User._default_manager, "admit_view_as", readmission)
    with CaptureQueriesContext(connection) as captured:
        people = User.objects.viewable_people(iam_admin, limit=limit)
    assert [person.username for person in people] == [f"candidate-{i:03}" for i in range(cap)]
    table = User._meta.db_table
    reads = [sql for q in captured for sql in (statement_body(q["sql"]),)
             if statement_startswith(sql, "SELECT") and f'FROM "{table}"' in sql]
    # 0.31 (1 -> 2): the selection, then one batched decision of the page's gated fields over
    # exactly the fetched ids.
    [sql, decision] = reads
    assert decision.partition(",")[0].endswith(' AS "pk"'), decision
    page = re.search(rf'WHERE "{table}"\."id" IN \(([0-9, ]+)\)$', decision)
    assert page is not None, decision
    assert {int(pk) for pk in page.group(1).split(",")} == {person.pk for person in people}
    assert f"LIMIT {cap}" in sql
    where = sql.split(" WHERE ", 1)[1]
    assert all(f'"{field}"' in where for field in ("kind", "is_active", "is_staff", "is_superuser"))
    assert "person" in where and "NOT" in where


def test_viewable_people_returns_at_most_twenty_five_people(iam_admin):
    User._base_manager.bulk_create([User(username=f"person-{i:03}", password="!") for i in range(30)])
    assert [u.username for u in User.objects.viewable_people(iam_admin, limit=1000)] == [
        f"person-{i:03}" for i in range(25)
    ]
