"""The additive account tier: factories, persistence guards and effective role grants."""

from contextlib import contextmanager
from dataclasses import replace

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, connections, router
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.db.models import QuerySet
from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    backend,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.models import PermissionAuditEvent, active_relationship_model
from rebac.schema import parse_zed
from rebac.testing import install_schema

from angee.base.grants import release_grants, write_grants
from angee.base.signals import pre_grant_write
from angee.base.testing.fixtures import relationship_storage
from angee.iam.roles import grant_role, revoke_role, subject_has_role
from angee.iam.testing import create_platform_admin
from angee.iam.testing.roster.fixtures import roster_manager

User = get_user_model()
ADMIN = ObjectRef("angee/role", "admin")
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("standing", ["absent", "before", "during"])
@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_marked_grants_preserve_other_origins_and_standing_shares(standing, storage):
    with relationship_storage(storage):
        member = User.objects.create_user("marked-grant", audience="member")
        grant = RelationshipTuple(ADMIN, "member", to_subject_ref(member))
        if standing == "before":
            write_grants(grants=[grant], origin="test.standing")
        write_grants(grants=[grant], origin="test.offer", mark="offer:first")
        write_grants(grants=[grant], origin="test.offer", mark="offer:second")
        if standing == "during":
            write_grants(grants=[grant], origin="test.standing")
        with pytest.raises(PermissionDenied):
            release_grants("offer:first", origin="test.end")
        with system_context(reason="test.end"):
            assert release_grants("offer:first", origin="test.end") == 0
            assert subject_has_role(to_subject_ref(member), ADMIN)
            assert release_grants("offer:second", origin="test.end") == int(standing == "absent")
            assert release_grants("offer:second", origin="test.end") == 0
        assert subject_has_role(to_subject_ref(member), ADMIN) is (standing != "absent")


def test_revoking_a_marked_grant_cannot_erase_a_later_regrant():
    member = User.objects.create_user("marked-regrant", audience="member")
    grant = RelationshipTuple(ADMIN, "member", to_subject_ref(member))
    write_grants(grants=[grant], origin="test.offer", mark="offer:first")
    write_grants(revocations=[grant], origin="test.revoke")
    write_grants(grants=[grant], origin="test.standing")
    with system_context(reason="test.end"):
        assert release_grants("offer:first", origin="test.end") == 0
    assert subject_has_role(to_subject_ref(member), ADMIN)


def test_factories_classify_new_accounts_and_service_refresh_preserves_audience(iam_admin):
    assert User._meta.get_field("audience").db_index
    assert User().audience == "guest"
    assert User.objects.create_user("unclassified").audience == "guest"
    assert User.objects.create_user("classified", audience="member").audience == "member"
    with actor_context(iam_admin):
        assert User.objects.create_person("admin-created").audience == "member"
        assert User.objects.create_person("invited", audience="guest").audience == "guest"
    with pytest.raises(TypeError, match="audience"):
        User.objects.create_person_as_system("missing", "missing@example.test", reason="test.ingress")
    for audience in ("member", "guest"):
        user = User.objects.create_person_as_system(
            audience, f"{audience}@example.test", audience=audience, reason="test.ingress",
        )
        assert user.audience == audience
        with system_context(reason="test.seed"):
            seeded = User.objects.create_user_from_seed(f"seed-{audience}", fallback="seed", audience=audience)
            assert seeded.audience == audience
    assert User.objects.create_superuser("super").audience == "member"
    with pytest.raises(ValueError, match="audience=member"):
        User.objects.create_superuser("guest-super", audience="guest")
    boot, created = User.objects.ensure_bootstrap_admin("bootstrap", password="password")
    assert created and boot.audience == "member" and subject_has_role(to_subject_ref(boot), ADMIN)
    existing = User.objects.create_user("promote")
    promoted, created = User.objects.ensure_bootstrap_admin(existing.username)
    assert not created and promoted.audience == "member"
    service = User.objects.ensure_service_user(username="service", name="Service")
    assert (service.kind, service.audience) == ("service", "member")
    service.with_actor(iam_admin).update_account({"audience": "guest"})
    refreshed = User.objects.ensure_service_user(username="service", name="Renamed", user_id=service.pk)
    assert (refreshed.first_name, refreshed.audience) == ("Renamed", "guest")


@pytest.mark.parametrize("factory", ["create_user", "create_superuser"])
@pytest.mark.parametrize("audience", [None, "member", "guest"])
def test_superuser_creation_defaults_to_member_and_refuses_explicit_guest(factory, audience):
    fields = {"is_superuser": True}
    if audience is not None:
        fields["audience"] = audience
    create = getattr(User.objects, factory)
    if audience == "guest":
        error = ValidationError if factory == "create_user" else ValueError
        with pytest.raises(error, match="superuser|Superuser"):
            create("superuser-default", **fields)
        assert not User._base_manager.filter(username="superuser-default").exists()
    else:
        user = create("superuser-default", **fields)
        user.refresh_from_db()
        assert user.is_superuser and user.audience == "member"


@pytest.mark.parametrize("path", [
    "save", "save_base", "direct_raw_save_base", "update", "base_update", "bulk_update", "base_bulk_update",
])
def test_platform_role_holder_cannot_be_demoted_even_by_system(path):
    user = create_platform_admin(f"demote-{path}")
    user.audience = "guest"
    with system_context(reason="test.demote"), pytest.raises(ValidationError, match="guest cannot hold"):
        if path == "direct_raw_save_base":
            user.save_base(raw=True, update_fields=["audience"])
        elif path in {"save", "save_base"}:
            getattr(user, path)(update_fields=["audience"])
        elif "bulk" in path:
            manager = User._base_manager if path.startswith("base") else User.objects
            manager.bulk_update([user], ["audience"])
        else:
            manager = User._base_manager if path.startswith("base") else User.objects
            manager.filter(pk=user.pk).update(audience="guest")
    assert User._base_manager.get(pk=user.pk).audience == "member"


def test_only_platform_admin_changes_audience_through_account_and_native_writes(iam_admin):
    manager = roster_manager("tier-manager")
    target = User.objects.create_user("tier-target")
    with actor_context(manager):
        for write in (
            lambda: target.with_actor(manager).update_account({"audience": "member"}),
            lambda: User.objects.with_actor(manager).filter(pk=target.pk).update(audience="member"),
            lambda: User._base_manager.filter(pk=target.pk).update(audience="member"),
        ):
            with pytest.raises(PermissionDenied, match="platform administrator"):
                write()
    target = User._base_manager.get(pk=target.pk)
    target.with_actor(iam_admin).update_account({"audience": "member"})
    assert User._base_manager.get(pk=target.pk).audience == "member"
    # The administrator can edit a protected peer's tier after its elevated role is removed.
    peer = create_platform_admin("peer")
    assert revoke_role(subject=str(to_subject_ref(peer)), role=str(ADMIN))
    peer.with_actor(iam_admin).update_account({"audience": "guest"})
    assert User._base_manager.get(pk=peer.pk).audience == "guest"


@pytest.mark.parametrize("path", ["account", "update", "base_update"])
def test_platform_admin_changes_a_protected_staff_accounts_audience(iam_admin, path):
    staff = User.objects.create_user(f"staff-{path}", audience="member", is_staff=True)
    with actor_context(iam_admin):
        if path == "account":
            staff.with_actor(iam_admin).update_account({"audience": "guest"})
        else:
            manager = User._base_manager if path == "base_update" else User.objects
            manager.filter(pk=staff.pk).update(audience="guest")
    staff.refresh_from_db()
    assert staff.audience == "guest" and staff.is_staff


def test_guest_role_grants_fail_atomically_directly_and_through_groups(iam_admin):
    guest = User.objects.create_user("guest-admin")
    guest_ref = to_subject_ref(guest)
    with pytest.raises(ValidationError, match="guest cannot hold"):
        grant_role(subject=str(guest_ref), role=str(ADMIN))
    assert not subject_has_role(guest_ref, ADMIN)
    group_model = apps.get_model("iam", "Group")
    with actor_context(iam_admin):
        group = group_model.objects.create(name="Guest group")
        group.add_member(str(guest_ref))
        with pytest.raises(ValidationError, match="guest cannot hold"):
            grant_role(subject=str(to_subject_ref(group)), role=str(ADMIN))
        assert group.remove_member(str(guest_ref))
        grant_role(subject=str(to_subject_ref(group)), role=str(ADMIN))
        with pytest.raises(ValidationError, match="guest cannot hold"):
            group.add_member(str(guest_ref))
    assert not subject_has_role(guest_ref, ADMIN)
    assert not group.member_rows().exists()


def test_additional_member_only_role_hook_guards_grants_and_demotions(iam_admin, monkeypatch):
    group_model = apps.get_model("iam", "Group")
    with actor_context(iam_admin):
        group = group_model.objects.create(name="Member-only roster")
    monkeypatch.setattr(User, "extra_member_only_roles", classmethod(lambda cls: ((to_object_ref(group), "member"),)))
    guest = User.objects.create_user("extended-guest")
    with actor_context(iam_admin), pytest.raises(ValidationError, match="guest cannot hold"):
        group.add_member(str(to_subject_ref(guest)))
    guest.with_actor(iam_admin).update_account({"audience": "member"})
    with actor_context(iam_admin):
        group.add_member(str(to_subject_ref(guest)))
    with pytest.raises(ValidationError, match="guest cannot hold"):
        guest.with_actor(iam_admin).update_account({"audience": "guest"})


def test_shared_writer_records_origin_and_keeps_exact_revoke_and_rollback(django_capture_on_commit_callbacks):
    member = User.objects.create_user("grant-origin", audience="member")
    grant = RelationshipTuple(resource=ADMIN, relation="member", subject=to_subject_ref(member))
    with django_capture_on_commit_callbacks(execute=True):
        write_grants(grants=[grant], origin="test.grant.origin")
        assert write_grants(revocations=[grant], origin="test.revoke.origin") == 1
        assert write_grants(revocations=[grant], origin="test.revoke.absent") == 0
    assert PermissionAuditEvent.objects.filter(reason="test.grant.origin", target_repr=str(grant)).exists()
    assert PermissionAuditEvent.objects.filter(reason="test.revoke.origin", target_repr=str(grant)).exists()
    assert PermissionAuditEvent.objects.filter(kind="rel.grant", target_repr=str(grant)).count() == 1
    assert PermissionAuditEvent.objects.filter(kind="rel.revoke", target_repr=str(grant)).count() == 1
    assert not PermissionAuditEvent.objects.filter(reason="test.revoke.absent").exists()
    guest = User.objects.create_user("batch-guest")
    with django_capture_on_commit_callbacks(execute=True), pytest.raises(ValidationError):
        write_grants(grants=[grant, RelationshipTuple(
            resource=ADMIN, relation="member", subject=to_subject_ref(guest),
        )], origin="test.failed.origin")
    assert not active_relationship_model().objects.filter(resource_type="angee/role", resource_id="admin").exists()
    assert not PermissionAuditEvent.objects.filter(reason="test.failed.origin").exists()


def test_thread_and_system_record_grants_name_the_calling_flow(iam_admin, django_capture_on_commit_callbacks):
    guest = User.objects.create_user("origin-reader")
    with actor_context(iam_admin):
        thread = apps.get_model("messaging", "Thread").objects.create(owner=iam_admin)
    with django_capture_on_commit_callbacks(execute=True):
        thread.with_actor(iam_admin).grant_reader(user=guest)
        thread.with_actor(iam_admin).revoke_reader(user=guest)
        with system_context(reason="test.caller.grant"):
            thread.system_grant_record_access("viewer", guest)
        with system_context(reason="test.caller.revoke"):
            thread.system_revoke_record_access("viewer", guest)
    target = str(RelationshipTuple(resource=to_object_ref(thread), relation="viewer", subject=to_subject_ref(guest)))
    reasons = PermissionAuditEvent.objects.filter(target_repr=target).order_by("pk").values_list("reason", flat=True)
    assert list(reasons) == [
        "messaging.thread.grant_reader", "messaging.thread.revoke_reader", "test.caller.grant", "test.caller.revoke",
    ]


def test_member_audience_is_required_to_create_projects(iam_admin):
    person = User.objects.create_user("classified-policy")
    project_model = apps.get_model("projects", "Project")
    with actor_context(person), pytest.raises(PermissionDenied):
        project_model.objects.create(title="Guest project")
    person.with_actor(iam_admin).update_account({"audience": "member"})
    with actor_context(person):
        project = project_model.objects.create(title="Member project")
    assert project.owner_id == person.pk


def test_audience_guard_keeps_noop_and_partial_saves_and_rejects_invalid_values(iam_admin):
    person = User.objects.create_user("partial", audience="member")
    person.audience = "guest"
    with system_context(reason="test.partial"):
        person.first_name = "Updated"
        person.save(update_fields=["first_name"])
    assert User._base_manager.get(pk=person.pk).audience == "member"
    with system_context(reason="test.invalid"), pytest.raises(ValidationError, match="Choose member or guest"):
        User._base_manager.filter(pk=person.pk).update(audience="other")
    with system_context(reason="test.invalid.bulk"), pytest.raises(ValidationError, match="Choose member or guest"):
        User._base_manager.bulk_create([User(username="invalid-bulk", audience="other")])


def test_platform_admin_through_a_group_cannot_be_demoted(iam_admin):
    member = User.objects.create_user("group-admin-member", audience="member")
    with actor_context(iam_admin):
        group = apps.get_model("iam", "Group").objects.create(name="Administrators")
        group.add_member(str(to_subject_ref(member)))
        grant_role(subject=str(to_subject_ref(group)), role=str(ADMIN))
    with system_context(reason="test.demote.group"), pytest.raises(ValidationError, match=str(member.pk)):
        User._base_manager.filter(pk=member.pk).update(audience="guest")


def test_an_included_role_cannot_admit_its_guests_to_a_member_only_role(monkeypatch):
    guest = User.objects.create_user("included-role-guest")
    # Exercise the hook with a native hierarchical role; IAM's platform role has no includes relation.
    original = backend().schema()
    extension = parse_zed("""
        definition audience_test/role {
            relation member: auth/user
            relation includes: audience_test/role
            permission effective_member = member + includes->effective_member
        }
    """)
    install_schema(replace(original, definitions=[*original.definitions, *extension.definitions]))
    parent, child = ObjectRef("audience_test/role", "parent"), ObjectRef("audience_test/role", "child")
    monkeypatch.setattr(User, "extra_member_only_roles", classmethod(lambda cls: ((parent, "effective_member"),)))
    write_grants(grants=[RelationshipTuple(resource=child, relation="member", subject=to_subject_ref(guest))],
                 origin="test.child.role")
    with pytest.raises(ValidationError, match=str(guest.pk)):
        write_grants(grants=[RelationshipTuple(resource=parent, relation="includes", subject=SubjectRef(child))],
                     origin="test.parent.role")
    assert not subject_has_role(to_subject_ref(guest), parent)


@pytest.mark.parametrize("subject_kind", ["user", "group"])
def test_unrelated_inconsistent_guest_never_blocks_or_gets_locked(iam_admin, monkeypatch, subject_kind):
    inconsistent = User.objects.create_user("unrelated-inconsistent")
    write_relationships([RelationshipTuple(resource=ADMIN, relation="member", subject=to_subject_ref(inconsistent))])
    member = User.objects.create_user("unrelated-member", audience="member")
    guest = User.objects.create_user("related-guest")
    with actor_context(iam_admin):
        groups = apps.get_model("iam", "Group")
        target = groups.objects.create(name="Unrelated roster")
        subject = groups.objects.create(name="Subject roster")
        subject.add_member(str(to_subject_ref(member)))
        subject.add_member(str(to_subject_ref(guest)))
    locked = []
    original = QuerySet.select_for_update

    def capture(queryset, *args, **kwargs):
        if queryset.model is User:
            # The guard's lock leaves foreign-key checks naming the account free (FOR NO KEY UPDATE).
            locked.extend((pk, kwargs.get("no_key", False)) for pk in queryset.values_list("pk", flat=True))
        return original(queryset, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "select_for_update", capture)
    with actor_context(iam_admin):
        if subject_kind == "user":
            target.add_member(str(to_subject_ref(member)))
        else:
            write_grants(grants=[RelationshipTuple(
                resource=ObjectRef("angee/role", "unrelated"), relation="member", subject=to_subject_ref(subject),
            )], origin="test.unrelated.group")
    assert locked == [(member.pk, True)] if subject_kind == "user" else locked == [(guest.pk, True)]


@pytest.mark.parametrize("path", ["save", "save_base", "update", "base_update", "bulk_update", "bulk_create"])
@pytest.mark.parametrize("promote", [False, True])
def test_a_superuser_cannot_be_a_guest(path, promote):
    user = User.objects.create_user("superuser-invariant", audience="guest" if promote else "member",
                                    is_superuser=not promote)
    field, value = ("is_superuser", True) if promote else ("audience", "guest")
    setattr(user, field, value)
    with system_context(reason="test.superuser.invariant"), pytest.raises(ValidationError, match="superuser cannot"):
        if path in {"save", "save_base"}:
            getattr(user, path)(update_fields=[field])
        elif path == "bulk_update":
            User._base_manager.bulk_update([user], [field])
        elif path == "bulk_create":
            User._base_manager.bulk_create([User(username="new-guest-superuser", is_superuser=True, audience="guest")])
        else:
            manager = User._base_manager if path == "base_update" else User.objects
            manager.filter(pk=user.pk).update(**{field: value})


def test_partial_superuser_save_validates_stored_fields_not_unsaved_changes():
    user = User.objects.create_user("partial-superuser", audience="member", is_superuser=True)
    user.is_superuser, user.audience = False, "guest"
    with system_context(reason="test.partial.superuser"), pytest.raises(ValidationError, match="superuser cannot"):
        user.save(update_fields=["audience"])


@pytest.mark.django_db(transaction=True)
def test_grant_transaction_and_audit_follow_the_write_database(monkeypatch, django_db_blocker):
    alias = "grant_writer_probe"
    model = active_relationship_model()
    database = DatabaseWrapper({**connection.settings_dict, "NAME": ":memory:"}, alias=alias)
    connections[alias] = database
    original_router = router.db_for_write
    monkeypatch.setattr(router, "db_for_write", lambda owner, **hints:
                        alias if owner is model else original_router(owner, **hints))
    grant = RelationshipTuple(resource=ObjectRef("projects/project", "1"), relation="viewer",
                              subject=to_subject_ref(User.objects.create_user("routed-guest")))

    @contextmanager
    def refuse_after_write():
        assert database.in_atomic_block
        assert not connection.in_atomic_block
        yield
        assert model.objects.using(alias).count() == 1
        raise ValidationError("routed rollback")

    def guard(*, contexts, **kwargs):
        contexts.enter_context(refuse_after_write())

    try:
        with django_db_blocker.unblock():
            with database.schema_editor() as editor:
                editor.create_model(apps.get_model("contenttypes", "ContentType"))
                editor.create_model(apps.get_model("rebac", "RebacResource"))
                editor.create_model(apps.get_model("rebac", "Relationship"))
                editor.create_model(apps.get_model("rebac", "RelationshipRegistry"))
                editor.create_model(apps.get_model("base", "GrantOrigin"))
            pre_grant_write.connect(guard)
            try:
                with pytest.raises(ValidationError, match="routed rollback"):
                    write_grants(grants=[grant], origin="test.routed.failed")
            finally:
                pre_grant_write.disconnect(guard)
            assert model.objects.using(alias).count() == 0
            assert not PermissionAuditEvent.objects.filter(reason="test.routed.failed").exists()
            write_grants(grants=[grant], origin="test.routed.success", mark="routed:share")
            assert model.objects.using(alias).count() == 1
            assert PermissionAuditEvent.objects.filter(reason="test.routed.success").count() == 1
            with system_context(reason="test.routed.revoke"):
                assert release_grants("routed:share", origin="test.routed.revoke") == 1
            assert write_grants(revocations=[grant], origin="test.routed.absent") == 0
            assert PermissionAuditEvent.objects.filter(
                reason="test.routed.revoke", kind=PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE,
            ).count() == 1
            assert not PermissionAuditEvent.objects.filter(reason="test.routed.absent").exists()
    finally:
        database.close()
        del connections[alias]
