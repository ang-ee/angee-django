"""Tests for guarded ``StateField`` transitions."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from functools import wraps
from inspect import signature
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connection, models, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext, isolate_apps
from rebac import system_context

from angee.agents.models import AgentLifecycle, SessionStatus, TurnStatus
from angee.agents.testing.models import Agent, AgentSession, AgentTurn, InferenceProvider
from angee.base.exceptions import TransitionNotAllowed
from angee.base.fields.state import StateField
from angee.base.models.base import AngeeModel
from angee.base.models.transitions import (
    StateTransitions,
    StateTransitionsMixin,
    get_transition_save_field,
    save_state,
    transition,
)
from angee.integrate.models import IntegrationLifecycle
from angee.integrate.testing.integration import Integration
from tests.conftest import make_integration
from tests.lock_waits import submit
from tests.tables import model_tables

POLICY_SETTING = "ANGEE_TEST_TRANSITION_POLICY"


def is_ready(instance: Any) -> bool:
    """Return whether the row can leave draft."""

    return bool(instance.ready)


def remember_success(instance: Any, source: Any, target: Any) -> None:
    """Record transition hook arguments on the instance."""

    instance.success_events.append((instance, source, target))


def persist_success(instance: Any, source: Any, target: Any) -> None:
    """Exercise a three-argument saver hook, optionally failing after the save."""

    save_state(instance, source, target)
    if error := getattr(instance, "hook_error", None):
        raise error


def persist_after_review(instance: Any, source: Any, target: Any) -> None:
    """Nest a second guarded field's write before persisting the outer field."""

    instance.outer_save_field = get_transition_save_field(instance)
    try:
        if instance.force_review:
            instance.review_transitions.force_state(instance, instance.State.DONE, reason="nested test")
        else:
            instance.persist_review()
    except (ValueError, TransitionNotAllowed) as error:
        instance.nested_error = error
    instance.restored_save_field = get_transition_save_field(instance)
    save_state(instance, source, target)


class TransitionTask(AngeeModel):
    """Concrete throwaway model used for guarded-transition tests."""

    class State(models.TextChoices):
        """Finite states for the transition tests."""

        DRAFT = "draft", "Draft"
        RUNNING = "running", "Running"
        PAUSED = "paused", "Paused"
        DONE = "done", "Done"
        ARCHIVED = "archived", "Archived"

    state = StateField(choices_enum=State, default=State.DRAFT)
    review_state = StateField(choices_enum=State, default=State.RUNNING)
    ready = models.BooleanField(default=True)
    note = models.CharField(max_length=64, blank=True)

    state_transitions = StateTransitions(
        state,
        {
            State.DRAFT: [State.RUNNING],
            State.RUNNING: [State.DONE],
            State.PAUSED: [State.DONE],
        },
    )
    review_transitions = StateTransitions(review_state, {State.RUNNING: [State.DONE]})

    class Meta:
        """Model options for the test model."""

        app_label = "tests"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Observe the public transition context inside a real model save."""

        self.save_contexts = getattr(self, "save_contexts", [])
        self.save_contexts.append(get_transition_save_field(self))
        super().save(*args, **kwargs)

    @transition(
        state,
        source=State.DRAFT,
        target=State.RUNNING,
        conditions=[is_ready],
        on_success=remember_success,
    )
    def mark_running(self, *, note: str = "") -> str:
        """Record body execution before the primitive writes the target state."""

        self.note = note
        self.body_state = self.state
        return "started"

    @transition(state, source=[State.RUNNING, State.PAUSED], target=State.DONE)
    def mark_done(self) -> None:
        """Move a running or paused row to done."""

        self.body_state = self.state

    @transition(state, source=State.RUNNING, target=State.DONE, on_success=save_state)
    def persist_done(self) -> None:
        """Move a running row to done and save touched fields."""

        self.note = "persisted"
        self.transition_fields = {"note"}

    @transition(state, source=State.RUNNING, target=State.DONE, on_success=persist_success)
    def persist_with_body_write(self) -> None:
        """Write another field and defer a callback until the complete transition commits."""

        self.body_save_field = get_transition_save_field(self)
        self.commit_states = []
        with transaction.atomic():
            type(self).objects.filter(pk=self.pk).update(ready=False)
            self.refresh_from_db(fields=["note"])
            self.note = "persisted"
            self.transition_fields = {"note"}
            transaction.on_commit(
                lambda: self.commit_states.append(type(self).objects.get(pk=self.pk).state),
            )

    @transition(state, source=State.RUNNING, target=State.DONE, on_success=persist_after_review)
    def persist_with_review(self, *, force_review: bool) -> None:
        """Start an outer transition whose success hook changes another field."""

        self.body_save_field = get_transition_save_field(self)
        self.force_review = force_review

    @transition(review_state, source=State.RUNNING, target=State.DONE, on_success=persist_success)
    def persist_review(self) -> None:
        """Observe the outer save context before the nested success hook starts."""

        self.review_body_save_field = get_transition_save_field(self)


def test_field_names_include_both_state_transition_declarations() -> None:
    assert StateTransitions.get_field_names(TransitionTask) == {"state", "review_state"}


@isolate_apps()
def test_transition_host_requires_state_transitions_mixin() -> None:
    """A concrete host must compose the owner of guarded reload authorization."""

    with pytest.raises(ImproperlyConfigured, match=r"tests.PlainTransitionTask.*StateTransitionsMixin"):

        class PlainTransitionTask(models.Model):
            state = StateField(choices_enum=TransitionTask.State, default=TransitionTask.State.DRAFT)
            state_transitions = StateTransitions(state, {})

            class Meta:
                app_label = "tests"


@isolate_apps()
def test_composition_missing_declared_state_field_names_host_and_declaration() -> None:
    """Removing an abstract field cannot leave its inherited declaration dangling."""

    class StateSource(AngeeModel):
        state = StateField(choices_enum=TransitionTask.State, default=TransitionTask.State.DRAFT)
        state_transitions = StateTransitions(state, {})

        class Meta:
            app_label = "tests"
            abstract = True

    with pytest.raises(
        ImproperlyConfigured,
        match=r"tests.test_transitions.*MissingStateTask.state_transitions.*'state'",
    ):

        class MissingStateTask(StateSource):
            state = None

            class Meta:
                app_label = "tests"


@pytest.fixture
def transition_task_table() -> Iterator[None]:
    """Create the throwaway table for one test."""

    with model_tables((TransitionTask,)), system_context(reason="test guarded transition host"):
        yield


@pytest.mark.django_db(transaction=True)
def test_deferred_transition_refreshes_state_and_saves_before_commit(transition_task_table: None) -> None:
    """Deferred source state, the hook save and commit callbacks retain their ordering."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    task = TransitionTask.objects.defer("state").get(pk=task.pk)
    with transaction.atomic():
        task.persist_with_body_write()
        assert task.commit_states == []

    assert task.body_save_field is None
    assert task.save_contexts == ["state"]
    assert task.commit_states == [TransitionTask.State.DONE]
    task.refresh_from_db()
    assert task.note == "persisted"
    assert task.ready is False
    assert task.state == TransitionTask.State.DONE
    assert get_transition_save_field(task) is None


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Row locks are a PostgreSQL contract.")
@pytest.mark.django_db(transaction=True)
def test_a_guarded_transition_holds_its_row_lock_until_commit(transition_task_table: None) -> None:
    """The guarded save reloads its source state under a row lock that no contender takes before commit."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    task = TransitionTask.objects.defer("state").get(pk=task.pk)

    def lock_now() -> list[Any]:
        with transaction.atomic():
            return list(TransitionTask._base_manager.select_for_update(nowait=True).filter(pk=task.pk))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            task.persist_with_body_write()
            contender, _pid = submit(pool, lock_now)
            with pytest.raises(OperationalError):
                contender.result(timeout=10)
        assert [row.state for row in submit(pool, lock_now)[0].result(timeout=10)] == [TransitionTask.State.DONE]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fail_hook", [False, True])
def test_transition_body_and_hook_share_one_commit(transition_task_table: None, fail_hook: bool) -> None:
    """A body write, saved state and callback commit or roll back together."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    assert get_transition_save_field(task) is None
    if fail_hook:
        failure = ValueError("hook failed after saving")
        task.hook_error = failure
        with pytest.raises(ValueError) as caught:
            task.persist_with_body_write()
        assert caught.value is failure
    else:
        task.persist_with_body_write()

    assert get_transition_save_field(task) is None
    assert task.body_save_field is None
    assert task.save_contexts == [None, "state"]
    assert not task.transition_fields
    assert task.commit_states == ([] if fail_hook else [TransitionTask.State.DONE])
    stored = TransitionTask.objects.get(pk=task.pk)
    assert stored.ready is fail_hook
    assert stored.note == ("" if fail_hook else "persisted")
    assert stored.state == (TransitionTask.State.RUNNING if fail_hook else TransitionTask.State.DONE)


@pytest.mark.django_db(transaction=True)
def test_outer_atomic_rolls_back_transition(transition_task_table: None) -> None:
    """A consumer's outer decorator retains ownership of the eventual commit."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    failure = ValueError("consumer failed after transition")

    @transaction.atomic()
    def persist_task() -> None:
        task.persist_with_body_write()
        assert task.commit_states == []
        assert TransitionTask.objects.get(pk=task.pk).state == TransitionTask.State.DONE
        raise failure

    with pytest.raises(ValueError) as caught:
        persist_task()

    assert caught.value is failure
    assert task.commit_states == []
    assert get_transition_save_field(task) is None
    stored = TransitionTask.objects.get(pk=task.pk)
    assert stored.ready is True
    assert stored.note == ""
    assert stored.state == TransitionTask.State.RUNNING


@pytest.mark.django_db(transaction=True)
def test_caught_hook_failure_leaves_outer_atomic_usable(transition_task_table: None) -> None:
    """The failed transition rolls back to its savepoint inside a consumer block."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    task.hook_error = ValueError("hook failed after saving")

    @transaction.atomic()
    def persist_task() -> None:
        with pytest.raises(ValueError) as caught:
            task.persist_with_body_write()
        assert caught.value is task.hook_error
        stored = TransitionTask.objects.get(pk=task.pk)
        assert stored.ready is True
        assert stored.note == ""
        assert stored.state == TransitionTask.State.RUNNING
        TransitionTask.objects.filter(pk=task.pk).update(note="outer survived")

    persist_task()

    assert task.commit_states == []
    assert get_transition_save_field(task) is None
    assert not task.transition_fields
    assert TransitionTask.objects.get(pk=task.pk).note == "outer survived"


@pytest.mark.django_db(transaction=True)
def test_transition_body_rolls_back_after_concurrent_state_change(transition_task_table: None) -> None:
    """A stale instance loses its body write and clears hook context."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    TransitionTask.objects.filter(pk=task.pk).update(state=TransitionTask.State.DONE)
    with pytest.raises(TransitionNotAllowed, match="concurrent transition"):
        task.persist_with_body_write()
    assert get_transition_save_field(task) is None
    assert not task.transition_fields
    assert task.commit_states == []
    stored = TransitionTask.objects.get(pk=task.pk)
    assert stored.ready is True
    assert stored.note == ""
    assert stored.state == TransitionTask.State.DONE


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("force_review", [False, True])
@pytest.mark.parametrize("fail_nested", [False, True])
def test_nested_transition_restores_outer_save_context(
    transition_task_table: None,
    force_review: bool,
    fail_nested: bool,
) -> None:
    """Nested transitions and force-state saves restore the outer field."""

    seed = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    task = TransitionTask(pk=seed.pk, state=TransitionTask.State.RUNNING, created_at=seed.created_at)
    task.save()
    if fail_nested:
        if force_review:
            TransitionTask.objects.filter(pk=task.pk).update(review_state=TransitionTask.State.DONE)
        else:
            task.hook_error = ValueError("nested hook failed after saving")

    task.persist_with_review(force_review=force_review)

    assert task.body_save_field is None
    assert task.outer_save_field == "state"
    assert task.restored_save_field == "state"
    assert get_transition_save_field(task) is None
    if not force_review:
        assert task.review_body_save_field == "state"
    expected_saves: list[str | None] = [None]
    if not (force_review and fail_nested):
        expected_saves.append("review_state")
    expected_saves.append("state")
    assert task.save_contexts == expected_saves
    if fail_nested:
        if force_review:
            assert isinstance(task.nested_error, TransitionNotAllowed)
            assert "concurrent transition" in str(task.nested_error)
        else:
            assert task.nested_error is task.hook_error
    else:
        assert not hasattr(task, "nested_error")
    stored = TransitionTask.objects.get(pk=task.pk)
    assert stored.state == TransitionTask.State.DONE
    reviewed = TransitionTask.objects.get(pk=task.pk)
    assert reviewed.review_state == (
        TransitionTask.State.RUNNING if fail_nested and not force_review else TransitionTask.State.DONE
    )


def test_unsaved_force_state_has_no_save_context() -> None:
    """An unsaved force changes memory without entering a transition save."""

    task = TransitionTask()
    task.transition_fields = {"note"}
    assert get_transition_save_field(task) is None

    task.state_transitions.force_state(task, TransitionTask.State.ARCHIVED, reason="unsaved test")

    assert task.state == TransitionTask.State.ARCHIVED
    assert task.transition_fields == frozenset()
    assert get_transition_save_field(task) is None
    assert not hasattr(task, "save_contexts")


@pytest.mark.django_db(transaction=True)
def test_allowed_and_blocked_transitions(transition_task_table: None) -> None:
    """A declared transition runs once from its allowed source."""

    task = TransitionTask.objects.create()
    task.success_events = []

    result = task.mark_running(note="started by test")

    assert result == "started"
    assert task.state == TransitionTask.State.RUNNING
    assert task.body_state == TransitionTask.State.DRAFT
    assert task.note == "started by test"

    with pytest.raises(TransitionNotAllowed):
        task.mark_running()


@pytest.mark.django_db(transaction=True)
def test_condition_false_blocks_transition(transition_task_table: None) -> None:
    """A false condition prevents the method body and target write."""

    task = TransitionTask.objects.create(ready=False)
    task.success_events = []

    with pytest.raises(TransitionNotAllowed):
        task.mark_running()

    assert task.state == TransitionTask.State.DRAFT
    assert not hasattr(task, "body_state")
    assert task.success_events == []


@pytest.mark.django_db(transaction=True)
def test_on_success_fires_with_instance_source_and_target(transition_task_table: None) -> None:
    """The explicit success hook receives the instance, source, and target."""

    task = TransitionTask.objects.create()
    task.success_events = []

    task.mark_running()

    assert task.success_events == [
        (task, TransitionTask.State.DRAFT, TransitionTask.State.RUNNING),
    ]


@pytest.mark.django_db(transaction=True)
def test_save_state_persists_transition_and_touched_fields(transition_task_table: None) -> None:
    """Companion fields have an empty default and are consumed by the state save."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    assert task.transition_fields == frozenset()

    task.persist_done()

    assert task.transition_fields == frozenset()
    assert TransitionTask().transition_fields == frozenset()
    task.refresh_from_db()
    assert task.state == TransitionTask.State.DONE
    assert task.note == "persisted"


@pytest.mark.django_db(transaction=True)
def test_batch_transitions_use_the_ordered_lock_as_their_source(transition_task_table: None) -> None:
    tasks = [TransitionTask.objects.create(state=TransitionTask.State.RUNNING) for _ in range(2)]
    with (
        CaptureQueriesContext(connection) as queries,
        TransitionTask.state_transitions.lock_rows(TransitionTask.objects.order_by("-pk")) as locked,
    ):
        assert list(locked) == tasks
        for row in locked:
            row.persist_done()
            assert row.save_contexts == ["state"]
            assert not row.transition_fields

    reads = [q["sql"] for q in queries if 'FROM "tests_transitiontask"' in q["sql"]]
    assert len(reads) == 1 and 'ORDER BY "tests_transitiontask"."id" ASC' in reads[0]
    assert TransitionTask.objects.filter(state=TransitionTask.State.DONE, note="persisted").count() == 2


@pytest.mark.django_db(transaction=True)
def test_locked_transition_source_is_scoped_to_its_row_and_field(transition_task_table: None) -> None:
    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    with TransitionTask.state_transitions.lock_rows(TransitionTask.objects.all()) as (locked,):
        TransitionTask.objects.filter(pk=task.pk).update(review_state=TransitionTask.State.DONE)
        with pytest.raises(TransitionNotAllowed):
            locked.persist_review()
        stale = copy(locked)
        locked.persist_done()
        with pytest.raises(TransitionNotAllowed):
            stale.persist_done()

    with TransitionTask.state_transitions.lock_rows(TransitionTask.objects.all()) as (unused,):
        assert unused.state == TransitionTask.State.DONE
    TransitionTask.objects.filter(pk=task.pk).update(state=TransitionTask.State.RUNNING)
    with pytest.raises(TransitionNotAllowed):
        unused.state_transitions.force_state(unused, TransitionTask.State.ARCHIVED, reason="stale after release")


@pytest.mark.django_db(transaction=True)
def test_locked_transition_rejects_an_unpersisted_source(transition_task_table: None) -> None:
    task = TransitionTask.objects.create()
    with TransitionTask.state_transitions.lock_rows(TransitionTask.objects.all()) as (locked,):
        locked.success_events = []
        locked.mark_running()  # Only changes the in-memory state.
        with pytest.raises(TransitionNotAllowed, match="state changed"):
            locked.persist_done()
    task.refresh_from_db()
    assert task.state == TransitionTask.State.DRAFT


@pytest.mark.django_db(transaction=True)
def test_save_state_loses_a_concurrent_transition_race(transition_task_table: None) -> None:
    """Two racing transitions: the one whose committed source already moved loses.

    A concurrent transition is simulated by advancing the committed row behind the
    stale instance's back. The stale instance still reads ``running`` in memory, so
    it clears the source/graph checks and runs its body — but the compare-and-swap
    persist finds the committed state already ``done`` and raises rather than
    double-applying the transition. The losing body's touched fields never persist.
    """

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    # A racer commits the running -> done transition first, behind this instance.
    TransitionTask.objects.filter(pk=task.pk).update(state=TransitionTask.State.DONE)

    with pytest.raises(TransitionNotAllowed):
        task.persist_done()

    assert task.transition_fields == frozenset()
    task.refresh_from_db()
    assert task.state == TransitionTask.State.DONE
    assert task.note == ""


@pytest.mark.django_db(transaction=True)
def test_save_state_wins_when_the_committed_source_still_holds(transition_task_table: None) -> None:
    """The winning racer — the one whose committed source still holds — persists once."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)

    task.persist_done()

    task.refresh_from_db()
    assert task.state == TransitionTask.State.DONE
    assert task.note == "persisted"


@pytest.mark.django_db(transaction=True)
def test_force_state_bypasses_graph_and_persists_with_save_state_guard(transition_task_table: None) -> None:
    """The public escape hatch can force a data-dependent target outside the graph."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    task = TransitionTask.objects.get(pk=task.pk)
    task.note = "forced"
    task.transition_fields = {"note"}

    task.state_transitions.force_state(task, TransitionTask.State.ARCHIVED, reason="test force")

    assert task.transition_fields == frozenset()
    assert task.save_contexts == ["state"]
    task.refresh_from_db()
    assert task.state == TransitionTask.State.ARCHIVED
    assert task.note == "forced"


@pytest.mark.django_db(transaction=True)
def test_force_state_reuses_the_concurrency_guard(transition_task_table: None) -> None:
    """A force-state write still loses when the committed source changed first."""

    task = TransitionTask.objects.create(state=TransitionTask.State.RUNNING)
    TransitionTask.objects.filter(pk=task.pk).update(state=TransitionTask.State.DONE)
    task.transition_fields = set()

    with pytest.raises(TransitionNotAllowed, match="concurrent transition"):
        task.state_transitions.force_state(task, TransitionTask.State.ARCHIVED, reason="test stale force")

    assert TransitionTask.objects.get(pk=task.pk).state == TransitionTask.State.DONE


@pytest.mark.django_db(transaction=True)
def test_direct_assignment_rejected_on_guarded_fields(transition_task_table: None) -> None:
    """Guarded state columns cannot be changed by assignment."""

    task = TransitionTask.objects.create()

    with pytest.raises(TransitionNotAllowed):
        task.state = TransitionTask.State.RUNNING

    assert task.state == TransitionTask.State.DRAFT


@pytest.mark.parametrize("from_db", [False, True])
@pytest.mark.parametrize(
    ("model", "field_name", "initial", "target"),
    [
        (Agent, "lifecycle", AgentLifecycle.READY, AgentLifecycle.DRAFT),
        (AgentSession, "status", SessionStatus.IDLE, SessionStatus.CLOSED),
        (AgentTurn, "status", TurnStatus.PENDING, TurnStatus.RUNNING),
        (Integration, "lifecycle", IntegrationLifecycle.CONNECTED, IntegrationLifecycle.DISCONNECTED),
        (InferenceProvider, "lifecycle", IntegrationLifecycle.CONNECTED, IntegrationLifecycle.DISCONNECTED),
    ],
)
def test_composed_models_guard_inherited_state_after_loading(
    model: type[models.Model],
    field_name: str,
    initial: Any,
    target: Any,
    from_db: bool,
) -> None:
    """Abstract declarations guard concrete copies and inherited MTI columns."""

    instance = model(**{field_name: initial})
    if from_db:
        fields = model._meta.concrete_fields
        instance = model.from_db(
            "default",
            [field.attname for field in fields],
            [getattr(instance, field.attname) for field in fields],
        )
        assert not instance._state.adding
    assert getattr(instance, field_name) == initial

    with pytest.raises(TransitionNotAllowed, match="direct assignment is not allowed"):
        setattr(instance, field_name, target)

    assert getattr(instance, field_name) == initial


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Integration, InferenceProvider])
def test_composed_transitions_persist_inherited_state(model: type[models.Model]) -> None:
    """Inherited methods retain their guarded saves on the parent and MTI child."""

    instance = make_integration("guarded-integration", model=model)
    with system_context(reason="test composed integration transition"):
        instance.pause()
        instance.refresh_from_db()
        assert instance.lifecycle == IntegrationLifecycle.PAUSED
        with pytest.raises(TransitionNotAllowed, match="direct assignment is not allowed"):
            instance.lifecycle = IntegrationLifecycle.CONNECTED
        instance.connect()
        instance.refresh_from_db()
        assert instance.lifecycle == IntegrationLifecycle.CONNECTED


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Integration, InferenceProvider])
@pytest.mark.parametrize("missing", [False, True])
def test_composed_state_reload_preserves_assignment_guard(model: type[models.Model], missing: bool) -> None:
    """Reloading another instance's transition or failing a reload never leaves a bypass."""

    instance = make_integration("reloaded-integration", model=model)
    with system_context(reason="test committed integration state reload"):
        winner = model.objects.get(pk=instance.pk)
        winner.pause()
        if missing:
            model.objects.filter(pk=instance.pk).delete()
            with pytest.raises(model.DoesNotExist):
                instance.refresh_from_db(fields=["lifecycle"])
        else:
            instance.refresh_from_db(fields=["lifecycle"])
            assert instance.lifecycle == IntegrationLifecycle.PAUSED
        with pytest.raises(TransitionNotAllowed, match="direct assignment is not allowed"):
            instance.lifecycle = IntegrationLifecycle.DISCONNECTED


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Integration, InferenceProvider])
def test_composed_deferred_state_rejects_assignment_before_read(model: type[models.Model]) -> None:
    """A deferred database column is loaded before checking a direct assignment."""

    seed = make_integration("deferred-integration", model=model)
    with system_context(reason="test deferred integration state guard"):
        instance = model.objects.defer("lifecycle").get(pk=seed.pk)
        assert "lifecycle" in instance.get_deferred_fields()
        with pytest.raises(TransitionNotAllowed, match="direct assignment is not allowed"):
            instance.lifecycle = IntegrationLifecycle.DISCONNECTED
        assert instance.lifecycle == IntegrationLifecycle.CONNECTED
        instance.pause()
        instance.refresh_from_db()
        assert instance.lifecycle == IntegrationLifecycle.PAUSED


@pytest.mark.django_db
def test_copy_persisted_state_copies_loaded_values_and_invalidates_relation_cache(
    django_assert_num_queries: Any,
) -> None:
    """An owner can copy its saved state and FK without a reload or an open bypass."""

    instance = make_integration("persisted-state-copy")
    other = make_integration("persisted-state-other-vendor")
    with system_context(reason="test copy persisted integration fields"):
        assert instance.vendor.pk != other.vendor.pk
        source = Integration.objects.get(pk=instance.pk)
        source.vendor = other.vendor
        source.save(update_fields={"vendor"})
        source.pause()
        with django_assert_num_queries(0):
            StateTransitions.copy_persisted_state(instance, source, ("lifecycle", "vendor"))

        assert instance.lifecycle == IntegrationLifecycle.PAUSED
        assert instance.vendor_id == source.vendor_id
        assert not Integration._meta.get_field("vendor").is_cached(instance)
        assert instance._angee_transition_write_fields is None
        with pytest.raises(TransitionNotAllowed, match="direct assignment is not allowed"):
            instance.lifecycle = IntegrationLifecycle.DISCONNECTED


@pytest.mark.parametrize("invalid_source", ["model", "pk", "unsaved"])
def test_copy_persisted_state_rejects_a_different_or_unsaved_row(invalid_source: str) -> None:
    """Construction with a matching pk does not authorize state copying."""

    instance = TransitionTask(pk=1)
    model = PolicyTask if invalid_source == "model" else TransitionTask
    source = model(pk=2 if invalid_source == "pk" else 1)
    if invalid_source != "unsaved":
        source = model.from_db("default", ["id", "state"], [source.pk, source.state])

    with pytest.raises(
        (TypeError, ValueError),
        match={
            "model": "same concrete model",
            "pk": "same primary key",
            "unsaved": "persisted source row",
        }[invalid_source],
    ):
        StateTransitions.copy_persisted_state(instance, source, ("state",))

    assert instance.state == TransitionTask.State.DRAFT
    assert instance._angee_transition_write_fields is None


@pytest.mark.django_db(transaction=True)
def test_copy_persisted_state_rejects_deferred_values_before_copying(
    transition_task_table: None,
    django_assert_num_queries: Any,
) -> None:
    """Copying uses loaded values only and cannot partially apply a deferred source."""

    instance = TransitionTask.objects.create()
    TransitionTask.objects.filter(pk=instance.pk).update(note="committed", state=TransitionTask.State.RUNNING)
    source = TransitionTask.objects.defer("state").get(pk=instance.pk)
    with django_assert_num_queries(0), pytest.raises(KeyError, match="state"):
        StateTransitions.copy_persisted_state(instance, source, ("note", "state"))

    assert instance.note == ""
    assert instance.state == TransitionTask.State.DRAFT
    assert "state" in source.get_deferred_fields()
    assert instance._angee_transition_write_fields is None


@pytest.mark.django_db(transaction=True)
def test_transition_not_allowed_message_names_field_source_and_target(transition_task_table: None) -> None:
    """Illegal transition errors include the field, source, and target."""

    task = TransitionTask.objects.create(state=TransitionTask.State.DONE)

    with pytest.raises(TransitionNotAllowed) as error:
        task.mark_running()

    message = str(error.value)
    assert "state" in message
    assert "done" in message
    assert "running" in message


@pytest.mark.django_db(transaction=True)
def test_not_allowed_public_helper_raises_the_transition_error(transition_task_table: None) -> None:
    """Consumers can raise the primitive's standard error without private reaches."""

    task = TransitionTask.objects.create()

    with pytest.raises(TransitionNotAllowed) as error:
        task.state_transitions.not_allowed(task.state, TransitionTask.State.ARCHIVED)

    assert "state transition from draft to archived" in str(error.value)


class PolicyTask(AngeeModel):
    """Throwaway model exercising the settings-backed transition policy overlay."""

    class State(models.TextChoices):
        """Finite states for the policy-overlay tests."""

        DRAFT = "draft", "Draft"
        POSTED = "posted", "Posted"
        CANCELLED = "cancelled", "Cancelled"

    state = StateField(choices_enum=State, default=State.DRAFT)

    state_transitions = StateTransitions(
        state,
        {State.DRAFT: [State.POSTED, State.CANCELLED]},
        policy_setting=POLICY_SETTING,
    )

    class Meta:
        """Model options for the policy test model."""

        app_label = "tests"

    @transition(state, source=State.DRAFT, target=State.POSTED)
    def post(self) -> None:
        """Post a draft row — a declared edge."""

    @transition(state, source=State.DRAFT, target=State.CANCELLED)
    def cancel(self) -> None:
        """Cancel a draft row — a declared edge a deny overlay can disable."""

    @transition(state, source=State.POSTED, target=State.DRAFT, policy="posted->draft")
    def reopen(self) -> None:
        """Reopen a posted row — a policy edge, absent from the declared graph."""


@pytest.fixture
def policy_task_table() -> Iterator[None]:
    """Create the throwaway policy table for one test."""

    with model_tables((PolicyTask,)), system_context(reason="test transition policy host"):
        yield


@pytest.mark.django_db(transaction=True)
@override_settings(**{POLICY_SETTING: None})
def test_policy_unset_uses_declared_graph(policy_task_table: None) -> None:
    """With no overlay set, declared edges run and the policy edge stays disabled."""

    task = PolicyTask.objects.create()
    task.post()
    assert task.state == PolicyTask.State.POSTED

    with pytest.raises(TransitionNotAllowed):
        task.reopen()
    assert task.state == PolicyTask.State.POSTED


@pytest.mark.django_db(transaction=True)
@override_settings(**{POLICY_SETTING: {"allow": [["posted", "draft"]]}})
def test_policy_allow_enables_edge_forbidden_by_graph(policy_task_table: None) -> None:
    """An ``allow`` overlay enables a transition the declared graph omits."""

    task = PolicyTask.objects.create(state=PolicyTask.State.POSTED)
    task.reopen()
    assert task.state == PolicyTask.State.DRAFT


@pytest.mark.django_db(transaction=True)
@override_settings(**{POLICY_SETTING: {"deny": [["draft", "cancelled"]]}})
def test_policy_deny_disables_declared_edge(policy_task_table: None) -> None:
    """A ``deny`` overlay disables a transition the declared graph allows."""

    task = PolicyTask.objects.create()
    with pytest.raises(TransitionNotAllowed):
        task.cancel()
    assert task.state == PolicyTask.State.DRAFT

    # A declared edge the overlay leaves untouched still runs.
    task.post()
    assert task.state == PolicyTask.State.POSTED


@pytest.mark.django_db(transaction=True)
@override_settings(**{POLICY_SETTING: [["posted", "draft"]]})
def test_policy_overlay_must_be_a_mapping(policy_task_table: None) -> None:
    """A non-mapping overlay fails fast, naming the setting, not mid-transition."""

    task = PolicyTask.objects.create()
    with pytest.raises(ImproperlyConfigured, match=POLICY_SETTING):
        task.post()


@pytest.mark.django_db(transaction=True)
@override_settings(**{POLICY_SETTING: {"allow": "posted->draft"}})
def test_policy_overlay_edge_list_must_be_a_list(policy_task_table: None) -> None:
    """A string where an edge list is expected is rejected, not iterated char-wise."""

    task = PolicyTask.objects.create()
    with pytest.raises(ImproperlyConfigured, match="allow"):
        task.post()


@pytest.mark.django_db(transaction=True)
@override_settings(**{POLICY_SETTING: {"allow": [["posted", "draft", "extra"]]}})
def test_policy_overlay_edge_must_be_a_pair(policy_task_table: None) -> None:
    """A malformed edge (not a [source, target] pair) is rejected with a clear error."""

    task = PolicyTask.objects.create()
    with pytest.raises(ImproperlyConfigured, match="pair"):
        task.post()


@pytest.mark.django_db(transaction=True)
@override_settings(**{POLICY_SETTING: {"deny": [["draft", "bogus"]]}})
def test_policy_overlay_rejects_unknown_state(policy_task_table: None) -> None:
    """An edge naming a state outside the field's enum is rejected by name."""

    task = PolicyTask.objects.create()
    with pytest.raises(ImproperlyConfigured, match="unknown state"):
        task.post()


def test_policy_marker_requires_a_policy_setting() -> None:
    """A ``policy`` transition on a declaration without ``policy_setting`` fails fast."""

    with pytest.raises(ImproperlyConfigured):

        class Unresolvable(AngeeModel):
            """Model whose policy edge has no settings key to resolve it."""

            class State(models.TextChoices):
                """States for the misconfigured policy model."""

                DRAFT = "draft", "Draft"
                POSTED = "posted", "Posted"

            state = StateField(choices_enum=State, default=State.DRAFT)
            state_transitions = StateTransitions(state, {State.DRAFT: [State.POSTED]})

            class Meta:
                """Model options for the misconfigured policy model."""

                app_label = "tests"

            @transition(state, source=State.POSTED, target=State.DRAFT, policy="posted->draft")
            def reopen(self) -> None:
                """A policy edge with no ``policy_setting`` to govern it."""


@isolate_apps()
def test_scalar_state_copy_does_not_inherit_the_source_models_transition_policy() -> None:
    """Copied column values belong to their new model, while source writes stay guarded."""

    class ScalarCopy(models.Model):
        state = copy(TransitionTask._meta.get_field("state"))

        class Meta:
            app_label = "tests"

    copied = ScalarCopy(state=TransitionTask.State.DRAFT)
    copied.state = TransitionTask.State.RUNNING
    assert copied.state == TransitionTask.State.RUNNING
    source = TransitionTask(state=TransitionTask.State.DRAFT)
    with pytest.raises(TransitionNotAllowed, match="direct assignment"):
        source.state = TransitionTask.State.RUNNING


def test_transition_eligibility_uses_execution_guards_without_side_effects():
    task = TransitionTask(ready=True)
    assert task.state_transitions.can_run(task, "mark_running")
    assert task.state == task.State.DRAFT
    assert not hasattr(task, "body_state")
    task.ready = False
    assert not task.state_transitions.can_run(task, "mark_running")
    task.ready = True
    done = TransitionTask(state=TransitionTask.State.DONE)
    assert not done.state_transitions.can_run(done, "mark_running")


def test_lock_subject_preparation_hydrates_guarded_state_without_transition():
    row = TransitionTask.from_db("default", ["id", "state"], [123, TransitionTask.State.RUNNING])

    candidate = row.prepare_lock_subject({"state": TransitionTask.State.PAUSED})

    assert candidate.pk == row.pk
    assert not candidate._state.adding
    assert candidate.get_deferred_fields() == row.get_deferred_fields()
    assert candidate.state == TransitionTask.State.PAUSED
    assert row.state == TransitionTask.State.RUNNING
    assert "save_contexts" not in candidate.__dict__
    assert "body_state" not in candidate.__dict__
    with pytest.raises(TransitionNotAllowed):
        candidate.state = TransitionTask.State.DONE


@isolate_apps()
def test_a_donor_guards_only_hosts_that_compose_it() -> None:
    """A foreign abstract field declaration never changes the source or a sibling host."""

    class Source(AngeeModel):
        state = StateField(choices_enum=TransitionTask.State, default=TransitionTask.State.DRAFT)

        class Meta:
            abstract = True
            app_label = "tests"

    class Donor(StateTransitionsMixin):
        state_transitions = StateTransitions(Source._meta.get_field("state"), {})

        class Meta:
            abstract = True
            app_label = "tests"

    class Guarded(Donor, Source):
        class Meta:
            app_label = "tests"

    class Unguarded(Source):
        class Meta:
            app_label = "tests"

    class Child(Guarded):
        class Meta:
            app_label = "tests"

    assert Source._meta.get_field("state").transition_guard is None
    plain = Unguarded()
    plain.state = TransitionTask.State.DONE
    assert StateTransitions.get_field_names(Unguarded) == frozenset()
    for model in (Guarded, Child):
        row = model()
        with pytest.raises(TransitionNotAllowed, match="direct assignment"):
            row.state = TransitionTask.State.DONE
        row.state_transitions.write_state(row, TransitionTask.State.DONE, reason="tests.projection")
        assert row.state == TransitionTask.State.DONE
        assert StateTransitions.get_field_names(model) == {"state"}


@isolate_apps()
def test_donor_guards_refuse_competing_declarations() -> None:
    class Source(AngeeModel):
        state = StateField(choices_enum=TransitionTask.State, default=TransitionTask.State.DRAFT)

        class Meta:
            abstract = True
            app_label = "tests"

    class First(StateTransitionsMixin):
        first = StateTransitions(Source._meta.get_field("state"), {})

        class Meta:
            abstract = True
            app_label = "tests"

    class Second(StateTransitionsMixin):
        second = StateTransitions(Source._meta.get_field("state"), {})

        class Meta:
            abstract = True
            app_label = "tests"

    with pytest.raises(ImproperlyConfigured, match="competing transition guards"):

        class Conflicting(First, Second, Source):
            class Meta:
                app_label = "tests"


@pytest.mark.django_db
@isolate_apps()
def test_wrapped_transition_keeps_declaration_and_bound_signature() -> None:
    def outer(method):
        @wraps(method)
        def wrapped(*args, **kwargs):
            return method(*args, **kwargs)

        return wrapped

    class WrappedTask(AngeeModel):
        state = StateField(choices_enum=TransitionTask.State, default=TransitionTask.State.DRAFT)
        transitions = StateTransitions(state, {TransitionTask.State.DRAFT: [TransitionTask.State.RUNNING]})

        class Meta:
            app_label = "tests"

        @outer
        @transition(state, source=TransitionTask.State.DRAFT, target=TransitionTask.State.RUNNING)
        def start(self, note: str = "ready") -> str:
            """Return the caller's note."""
            return note

    row = WrappedTask()
    assert tuple(signature(row.start).parameters) == ("note",)
    assert row.start.__doc__ == "Return the caller's note."
    assert row.start("wrapped") == "wrapped"
    assert row.state == TransitionTask.State.RUNNING
    assert row._angee_transition_write_fields is None
