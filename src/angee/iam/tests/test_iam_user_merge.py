"""Merging one person's second account into the account they keep."""

from datetime import timedelta
from typing import Any, cast

import pytest
from django.apps import apps
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.utils import timezone
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref
from rebac.models import active_relationship_model
from rebac.roles import ROLE_RELATION

from angee.base.grants import write_grants
from angee.graphql import records
from angee.graphql.testing.documents import execute_schema, graphql_request, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam import schema as iam_schema
from angee.iam.auth import ModelBackend
from angee.iam.models import PROTECTED_ACCOUNT_MESSAGE
from angee.iam.testing import create_platform_admin, create_user

User = get_user_model()
MERGE = """mutation($id: ID!, $records: [ID!]!) {
  merge_records(target_type: "auth/user", target_id: $id, records: $records, confirm: true) {
    ok message code validation_errors
  }
}"""
LIFECYCLE = "tests.iam.merge.lifecycle"


def _stored(user: Any) -> Any:
    return User._base_manager.get(pk=user.pk)


def _group(name: str) -> Any:
    with system_context(reason="tests.iam.merge"):
        return apps.get_model("iam", "Group")._base_manager.create(name=name)


def _member(group: Any, user: Any, *, mark: str | None = None) -> RelationshipTuple:
    grant = RelationshipTuple(resource=to_object_ref(group), relation=ROLE_RELATION, subject=to_subject_ref(user))
    with system_context(reason="tests.iam.merge"):
        write_grants(grants=[grant], origin="tests.iam.merge", mark=mark)
    return grant


def _memberships(user: Any) -> set[str]:
    subject = to_subject_ref(user)
    rows = active_relationship_model().objects.for_subject(subject.subject_type, subject.subject_id)
    return {row["resource_id"] for row in rows.wire_projection()}


def _merge(actor: Any, kept: Any, merged: Any) -> dict[str, Any]:
    schema = addon_schema(iam_schema.schemas, "console", records.schemas)
    variables = {"id": kept.public_id, "records": [merged.public_id]}
    return cast(dict[str, Any], result_data(execute_schema(schema, MERGE, variables, user=actor))["merge_records"])


def test_a_merge_moves_what_the_account_owns_and_retires_it_as_a_redirect_that_signs_nobody_in(db: None) -> None:
    """Owned and attributed rows, memberships with their claims and the member audience move; the account retires."""

    admin = create_platform_admin("merge-admin")
    kept = create_user("kept", "kept@example.com", "kept-password", audience="guest")
    merged = create_user("merged", "merged@example.com", "merged-password")
    team, lifecycle, shared = _group("Team"), _group("Lifecycle"), _group("Shared")
    _member(team, merged)
    marked = _member(lifecycle, merged, mark=LIFECYCLE)
    _member(shared, merged)
    _member(shared, kept)
    with system_context(reason="tests.iam.merge"):
        project = apps.get_model("projects", "Project")._base_manager.create(title="Engine", created_by=merged)
        link = apps.get_model("iam_messaging", "SignInLink")._base_manager.create(
            user=merged, token_hash="0" * 64, account_hash="0" * 64, expires_at=timezone.now() + timedelta(hours=1),
        )

    assert _merge(admin, kept, merged) == {"ok": True, "message": "Merged.", "code": None, "validation_errors": None}

    project.refresh_from_db()
    assert (project.owner_id, project.created_by_id) == (kept.pk, kept.pk)
    assert _memberships(kept) == {str(group.pk) for group in (team, lifecycle, shared)}
    assert _memberships(merged) == set()
    origins = apps.get_model("base", "GrantOrigin")._base_manager
    subject = to_subject_ref(kept)
    moved = active_relationship_model().objects.for_subject(subject.subject_type, subject.subject_id).get(
        resource_type=marked.resource.resource_type, resource_id=marked.resource.resource_id,
    )
    claim = {origins.model.relationship_field(): moved.pk}
    assert list(origins.filter(**claim).values_list("origin", flat=True)) == [LIFECYCLE]
    assert _stored(kept).audience == "member"

    retired = _stored(merged)
    assert retired.merged_into_id == kept.pk
    assert (retired.is_active, retired.username, retired.email) == (False, f"merged-{merged.public_id}", "")
    assert not retired.has_usable_password()
    assert authenticate(graphql_request(AnonymousUser()), username="merged", password="merged-password") is None
    assert ModelBackend().get_user(merged.pk) is None
    link.refresh_from_db()
    assert link.user_id == merged.pk and link.expires_at <= timezone.now()

    # The merged account's sign-in names are free for the kept account to take over.
    with system_context(reason="tests.iam.merge"):
        taken = _stored(kept)
        taken.username, taken.email = "merged", "merged@example.com"
        taken.save(update_fields=["username", "email", "updated_at"])
    assert authenticate(graphql_request(AnonymousUser()), username="merged", password="kept-password") == kept


@pytest.mark.parametrize(
    ("merged_as", "kept_as", "refusal"),
    [
        pytest.param("admin", "person", PROTECTED_ACCOUNT_MESSAGE, id="protected-account"),
        pytest.param("service", "person", "Only person accounts can be managed.", id="service-merged"),
        pytest.param("person", "service", "Only person accounts can be merged.", id="service-kept"),
        pytest.param("person", "person-itself", "A record cannot be merged into itself.", id="itself"),
    ],
)
def test_a_merge_refuses_an_account_the_actor_could_not_deactivate(
    db: None, merged_as: str, kept_as: str, refusal: str,
) -> None:
    """A merged account ends inactive, so it meets deactivation's refusals; nothing moves on a refusal."""

    actor = create_platform_admin("merge-actor")
    accounts = {
        "admin": lambda: create_platform_admin("merge-other-admin"),
        "person": lambda: create_user("merge-person", audience="member"),
        "service": lambda: User.objects.ensure_service_user(username="merge-service", name="Service"),
    }
    merged = accounts[merged_as]()
    kept = merged if kept_as == "person-itself" else accounts[kept_as]() if kept_as != "person" else create_user(
        "merge-kept", audience="member",
    )
    group = _group("Team")
    _member(group, merged)

    with actor_context(actor), pytest.raises(ValidationError, match=refusal):
        kept.with_actor(actor).merge(records=[merged.public_id])

    assert _stored(merged).merged_into_id is None
    assert str(group.pk) in _memberships(merged)


def test_only_a_platform_administrator_merges_accounts(db: None) -> None:
    """``write`` on the kept account and ``delete`` on the merged one are platform-admin permissions."""

    colleague = create_user("merge-colleague", audience="member")
    kept, merged = create_user("merge-kept", audience="member"), create_user("merge-merged", audience="member")

    refused = _merge(colleague, kept, merged)

    # A denial is projected as the verb's summary; the same pair merges for an administrator below.
    assert (refused["ok"], refused["message"]) == (False, "Merging the records failed.")
    assert _stored(merged).merged_into_id is None
    assert _merge(create_platform_admin("merge-admin"), kept, merged)["ok"] is True


def test_an_account_merge_cannot_be_reverted(db: None, django_capture_on_commit_callbacks: Any) -> None:
    """Accounts keep no history, so replaying the merge would leave the merged account retired: revert refuses."""

    admin = create_platform_admin("merge-revert-admin")
    kept, merged = create_user("merge-revert-kept"), create_user("merge-revert-merged")
    with system_context(reason="tests.iam.merge"):
        project = apps.get_model("projects", "Project")._base_manager.create(title="Engine", created_by=merged)
    # The merge's changeset closes on commit; only a closed changeset reverts.
    with actor_context(admin), django_capture_on_commit_callbacks(execute=True):
        kept.with_actor(admin).merge(records=[merged.public_id])
    boundary = project.history.order_by("-history_id").first().changeset

    with actor_context(admin), pytest.raises(ValidationError, match="cannot be reverted"):
        boundary.with_actor(admin).revert()
    assert apps.get_model("projects", "Project")._base_manager.get(pk=project.pk).owner_id == kept.pk
    assert boundary.pk not in project.revertable_changesets([boundary], actor=admin)


def test_an_account_with_work_across_addons_merges(db: None) -> None:
    """Owned rows follow the account, the session it owns among them; receipts (a turn's audit stamps) stay.

    The turn carries the audit stamps a real post writes. Storage's own
    account-merge test covers a drive's folders, files and Trash; messaging's,
    the inbox.
    """

    admin = create_platform_admin("merge-work-admin")
    kept, merged = create_user("merge-work-kept"), create_user("merge-work-merged")
    model = apps.get_model
    with system_context(reason="fixtures.load"):
        agent = model("agents", "Agent").objects.create(name="Helper", owner=merged, lifecycle="deprovisioned")
        session = model("agents", "AgentSession").objects.create(agent=agent, user=merged, title="Planning")
        turn = model("agents", "AgentTurn").objects.create(
            session=session, index=1, prompt="Plan", status="completed", created_by=merged, updated_by=merged,
        )
        project = model("projects", "Project")._base_manager.create(title="Engine", owner=merged, created_by=merged)
        milestone = model("projects", "Milestone").objects.create(project=project, name="Start", reached_by=merged)

    with actor_context(admin):
        kept.with_actor(admin).merge(records=[merged.public_id])

    def stored(row: Any) -> Any:
        return type(row)._base_manager.get(pk=row.pk)

    assert (stored(agent).owner_id, stored(project).owner_id, stored(session).user_id) == (kept.pk,) * 3
    receipts = (stored(turn).created_by_id, stored(turn).updated_by_id, stored(milestone).reached_by_id)
    assert receipts == (merged.pk,) * 3
