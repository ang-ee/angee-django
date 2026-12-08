"""Native publication holds serialize release writers and keep the graph stable."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, transaction
from rebac import actor_context

from angee.iam.testing import create_user
from angee.provenance.context import changeset, current_changeset
from angee.workflows.managers import PublicationHeld
from angee.workflows.testing.drivers import load_workflow, run_until
from angee.workflows.testing.steps import document

Workflow = apps.get_model("workflows", "Workflow")
WorkflowVersion = apps.get_model("workflows", "WorkflowVersion")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


def test_publication_hold_is_exact_atomic_authorized_and_explicitly_released(execution):
    actor, _ = execution
    first = load_workflow(document("entry"), key="held_first", actor=actor)
    second = load_workflow(document("entry"), key="held_second", actor=actor)
    other = create_user("no-hold-write", audience="member")
    expected = {first.pk: first.published_id, second.pk: second.published_id}
    token, competing = uuid4(), uuid4()

    with pytest.raises(PermissionDenied):
        Workflow.objects.acquire_publication_hold(expected, token=token, actor=other)
    with pytest.raises(PublicationHeld):
        Workflow.objects.acquire_publication_hold({**expected, second.pk: -1}, token=token, actor=actor)
    Workflow.objects.acquire_publication_hold({second.pk: second.published_id}, token=competing, actor=actor)
    with pytest.raises(PublicationHeld):
        Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
    assert Workflow.system_queryset().get(pk=first.pk).publication_hold is None
    Workflow.objects.release_publication_hold({second.pk: second.published_id}, token=competing, actor=actor)

    subset = {first.pk: first.published_id}
    Workflow.objects.acquire_publication_hold(subset, token=token, actor=actor)
    with pytest.raises(PublicationHeld, match="different workflow publication selection"):
        Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
    Workflow.objects.release_publication_hold(subset, token=token, actor=actor)

    Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
    Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
    with pytest.raises(PublicationHeld, match="different workflow publication selection"):
        Workflow.objects.release_publication_hold(subset, token=token, actor=actor)
    with pytest.raises(PublicationHeld, match="different workflow publication selection"):
        Workflow.objects.verify_publication_hold(subset, token=token, actor=actor)
    with pytest.raises(PublicationHeld):
        Workflow.objects.release_publication_hold(expected, token=competing, actor=actor)
    Workflow.objects.verify_publication_hold(expected, token=token, actor=actor)
    Workflow.objects.release_publication_hold(expected, token=token, actor=actor)
    with pytest.raises(PublicationHeld):
        Workflow.objects.verify_publication_hold(expected, token=token, actor=actor)


def test_held_workflow_allows_drafts_noop_and_unrelated_publication(execution):
    actor, _ = execution
    workflow = load_workflow(document("entry"), key="held_publication", actor=actor)
    other = load_workflow(document("entry"), key="unrelated_publication", actor=actor)
    expected, token = {workflow.pk: workflow.published_id}, uuid4()
    Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
    with actor_context(actor), changeset(fresh=True, change_reason="Synthetic draft changes"):
        same = Workflow.objects.publish(workflow, expected_revision=workflow.draft_revision, actor=actor)
        assert same.version.pk == expected[workflow.pk]
        held = Workflow.objects.save_draft(
            workflow, draft=document("different"), expected_revision=workflow.draft_revision, actor=actor,
        )
        saved = Workflow.objects.save_draft(
            other, draft=document("different"), expected_revision=other.draft_revision, actor=actor,
        )
        Workflow.objects.publish(other, expected_revision=saved.revision, actor=actor)
        with pytest.raises(PublicationHeld):
            Workflow.objects.publish(workflow, expected_revision=held.revision, actor=actor)
        assert WorkflowVersion.system_queryset().filter(workflow=workflow).count() == 1
        Workflow.objects.release_publication_hold(expected, token=token, actor=actor)
        released = Workflow.objects.publish(workflow, expected_revision=held.revision, actor=actor)
        assert released.version.pk != expected[workflow.pk]


def test_held_workflow_preserves_token_on_stale_save_and_refuses_collection_edits(execution):
    actor, _ = execution
    workflow = load_workflow(document("entry"), key="held_identity", actor=actor)
    expected, token = {workflow.pk: workflow.published_id}, uuid4()
    Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
    with actor_context(actor), changeset(fresh=True, change_reason="Synthetic held workflow edit"):
        workflow.name = "Display label can change"
        workflow.save()
        Workflow.objects.verify_publication_hold(expected, token=token, actor=actor)
        workflow.key = "changed_key"
        with pytest.raises(PublicationHeld):
            workflow.save(update_fields=("key",))
        with pytest.raises(PublicationHeld):
            Workflow._base_manager.filter(pk=workflow.pk).update(published=None)
        with pytest.raises(PublicationHeld):
            Workflow.objects.bulk_update([workflow], ("key",))
        with pytest.raises(PublicationHeld):
            Workflow.objects.filter(pk=workflow.pk).update(publication_hold=None)
        with pytest.raises(PublicationHeld):
            workflow.save(update_fields=("publication_hold",))
        reconstructed = Workflow(pk=workflow.pk, key="stale_detached_identity", name="Detached instance")
        with pytest.raises(PublicationHeld):
            reconstructed.save()


def test_async_child_uses_held_live_publication(child_graph):
    actor, _, admitted, build = child_graph
    parent, child = build()
    expected, token = {child.pk: child.published_id}, uuid4()
    Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
    with actor_context(actor), changeset(fresh=True, change_reason="Synthetic child draft"):
        saved = Workflow.objects.save_draft(
            child, draft=document("changed"), expected_revision=child.draft_revision, actor=actor,
        )
        with pytest.raises(PublicationHeld):
            Workflow.objects.publish(child, expected_revision=saved.revision, actor=actor)
    run_until(parent)
    assert admitted[0].version_id == expected[child.pk]


@pytest.mark.django_db(transaction=True)
def test_history_cannot_restore_a_different_held_publication(execution):
    actor, _ = execution
    workflow = load_workflow(document("entry"), key="held_history", actor=actor)
    original = workflow.published_id
    with actor_context(actor), changeset(fresh=True, change_reason="Synthetic change"):
        draft = Workflow.objects.save_draft(
            workflow, draft=document("changed"), expected_revision=workflow.draft_revision, actor=actor,
        )
        newer = Workflow.objects.publish(workflow, expected_revision=draft.revision, actor=actor)
    with actor_context(actor), changeset(fresh=True, change_reason="Synthetic pointer restore"):
        workflow.published_id = original
        workflow.save(update_fields=("published",))
        publication = current_changeset(required=True)
    publication.refresh_from_db()
    expected, token = {workflow.pk: original}, uuid4()
    Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
    assert "publication_hold" not in {field.name for field in workflow.history.model._meta.fields}
    with pytest.raises(PublicationHeld):
        publication.with_actor(actor).revert()
    Workflow.objects.verify_publication_hold(expected, token=token, actor=actor)
    Workflow.objects.release_publication_hold(expected, token=token, actor=actor)
    publication.with_actor(actor).revert()
    assert Workflow.system_queryset().get(pk=workflow.pk).published_id == newer.version.pk


@pytest.mark.django_db(transaction=True)
def test_concurrent_publication_cannot_overtake_acquired_hold(execution):
    if connection.vendor != "postgresql":
        pytest.skip("Native row-lock concurrency requires PostgreSQL.")
    actor, _ = execution
    workflow = load_workflow(document("entry"), key="hold_race", actor=actor)
    with actor_context(actor), changeset(fresh=True, change_reason="Synthetic draft"):
        draft = Workflow.objects.save_draft(
            workflow, draft=document("changed"), expected_revision=workflow.draft_revision, actor=actor,
        )
    expected, token = {workflow.pk: workflow.published_id}, uuid4()
    started = Event()

    def publish():
        try:
            with actor_context(actor), changeset(fresh=True, change_reason="Synthetic racing publisher"):
                started.set()
                Workflow.objects.publish(workflow, expected_revision=draft.revision, actor=actor)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            Workflow.objects.acquire_publication_hold(expected, token=token, actor=actor)
            attempt = executor.submit(publish)
            assert started.wait(timeout=5)
        with pytest.raises(PublicationHeld):
            attempt.result(timeout=10)
    Workflow.objects.verify_publication_hold(expected, token=token, actor=actor)
    assert WorkflowVersion.system_queryset().filter(workflow=workflow).count() == 1


def test_scoped_collection_ignores_nonwritable_held_matches(execution):
    admin, _ = execution
    actor = create_user("scoped-workflow-writer", audience="member")
    visible = load_workflow(document("entry"), key="writable_workflow", actor=admin)
    hidden = load_workflow(document("entry"), key="hidden_held_workflow", actor=admin)
    with actor_context(admin):
        visible.with_actor(admin).grant_record_access("editor", actor)
    assert not hidden.with_actor(actor).has_access("read")
    expected, token = {hidden.pk: hidden.published_id}, uuid4()
    Workflow.objects.acquire_publication_hold(expected, token=token, actor=admin)
    with actor_context(actor), changeset(fresh=True, change_reason="Synthetic scoped collection edit"):
        count = Workflow.objects.with_actor(actor).with_action("write").filter(
            pk__in=(visible.pk, hidden.pk),
        ).update(key="renamed_writable_workflow")
    assert count == 1
    Workflow.objects.verify_publication_hold(expected, token=token, actor=admin)
    assert Workflow.system_queryset().get(pk=hidden.pk).key == "hidden_held_workflow"


@pytest.mark.django_db(transaction=True)
def test_concurrent_disjoint_selection_cannot_share_token(execution):
    if connection.vendor != "postgresql":
        pytest.skip("Native advisory-lock concurrency requires PostgreSQL.")
    actor, _ = execution
    first = load_workflow(document("entry"), key="same_token_first", actor=actor)
    second = load_workflow(document("entry"), key="same_token_second", actor=actor)
    token, started = uuid4(), Event()

    def acquire_other_selection():
        try:
            started.set()
            Workflow.objects.acquire_publication_hold(
                {second.pk: second.published_id}, token=token, actor=actor,
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            Workflow.objects.acquire_publication_hold({first.pk: first.published_id}, token=token, actor=actor)
            attempt = executor.submit(acquire_other_selection)
            assert started.wait(timeout=5)
        with pytest.raises(PublicationHeld, match="different workflow publication selection"):
            attempt.result(timeout=10)
    assert Workflow.system_queryset().get(pk=second.pk).publication_hold is None
