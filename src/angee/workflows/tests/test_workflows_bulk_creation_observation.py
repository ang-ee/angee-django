"""Bulk creation retains native receivers, source admission and record watches."""

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import connection, connections
from django.db.models.signals import post_save
from rebac import actor_context, to_subject_ref

from angee.base.testing.queries import statement_startswith
from angee.workflows.testing.drivers import load_workflow, run_until
from angee.workflows.testing.models import StepWatch, Trigger, TriggerEvent
from angee.workflows.testing.steps import document
from angee.workflows.testing.triggers import trigger_resource_schema as trigger_resource_schema
from angee.workflows.testing.watches import Watch, record_wakes, start_watcher

Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("workflow_step_classes")]


@pytest.mark.parametrize(("batch_size", "parameter_budget", "watch_all", "fail_lookup"), [
    pytest.param(2, None, True, False, id="all-watched"),
    pytest.param(7, 4, True, False, id="parameter-limit"),
    pytest.param(25, 7, False, False, id="sparse-watches"),
    pytest.param(2, None, True, True, id="watch-lookup-failure"),
])
def test_clone_native_batch_delivers_all_receivers_triggers_and_new_watches(
    execution, trigger_resource_schema, register_step, monkeypatch, caplog,
    batch_size, parameter_budget, watch_all, fail_lookup,
):
    """An earlier native receiver can register watches before final batch capture."""
    actor, sent = execution
    with actor_context(actor):
        source = Vault.objects.create_for(actor, name="Template")
        for index in range(batch_size):
            Page.objects.create_in(source, title=f"Folder {index}", kind=Page.PageKind.FOLDER)
        waiting = Vault.objects.create_for(actor, name="Waiting")
    workflow = load_workflow(document("entry"), key="copy-source", actor=actor, subject_model="knowledge.page")
    with actor_context(actor):
        trigger = Trigger.objects.create(workflow=workflow, source="record_changed", model_label="knowledge.Page")
    Trigger.objects.enable(trigger, actor=actor)
    register_step(Watch)
    run, step = start_watcher(Watch, waiting, actor, key="copy-watch")
    run_until(run)
    sent.clear()
    observed = []
    watched_keys = set()
    watch_statements = []

    def native_receiver(sender, instance, created, raw, created_batch=None, **kwargs):
        assert created and not raw and isinstance(created_batch, tuple)
        assert all(row.pk is not None and row._rebac_actor == to_subject_ref(actor) for row in created_batch)
        observed.append(instance.pk)
        if instance is created_batch[0]:
            assert not TriggerEvent.system_queryset().filter(trigger=trigger).exists()
            watched = created_batch if watch_all else (created_batch[0], created_batch[-1])
            StepWatch.objects.register(step, watched, actor=actor)
            watched_keys.update(row.pk for row in watched)
            if parameter_budget is not None:
                # The driver declares a smaller parameter limit: swap in its feature set.
                wrapper = connections["default"]
                declared = type("BudgetedFeatures", (wrapper.features_class,), {"max_query_params": parameter_budget})
                monkeypatch.setattr(wrapper, "features", declared(wrapper))

    def enforce_budget(execute, sql, params, many, context):
        # Start after the ordinary receiver has installed its real watches.
        if watched_keys:
            watch_statement = StepWatch._meta.db_table in sql
            if watch_statement:
                watch_statements.append(sql)
            if statement_startswith(sql, "SELECT"):
                if fail_lookup and watch_statement:
                    return execute("SELECT missing_watch_lookup_column", None, many, context)
                if parameter_budget is not None and (watch_statement or Page._meta.db_table in sql):
                    assert len(params or ()) <= parameter_budget, "Observation exceeded the parameter budget."
        return execute(sql, params, many, context)

    uid = "test.clone.native-batch"
    post_save.connect(native_receiver, sender=Page, weak=False, dispatch_uid=uid)
    try:
        with connection.execute_wrapper(enforce_budget), actor_context(actor):
            copy = Vault.objects.create_from(source, name="Observed copy")
    finally:
        post_save.disconnect(sender=Page, dispatch_uid=uid)
    copies = tuple(Page.objects.with_actor(actor).filter(vault=copy).order_by("pk"))
    copied_keys = {page.pk for page in copies}
    assert len(observed) == batch_size and set(observed) == copied_keys
    events = TriggerEvent.system_queryset().filter(trigger=trigger)
    assert set(events.values_list("record_object_id", flat=True)) == copied_keys
    content_type = ContentType.objects.get_for_model(Page)
    watches = StepWatch.system_queryset().using(connection.alias).filter(
        step_run=step, content_type=content_type, object_id__in=copied_keys,
    )
    assert set(watches.values_list("object_id", flat=True)) == watched_keys
    expected_pending = set() if fail_lookup else watched_keys
    assert set(watches.filter(pending=True).values_list("object_id", flat=True)) == expected_pending
    wakes = record_wakes(sent)
    assert len(wakes) == len(expected_pending)
    assert set(wakes) == {(content_type.pk, key) for key in expected_pending}
    if fail_lookup:
        assert "Workflow watch capture failed" in caplog.text and "missing_watch_lookup_column" in caplog.text
    if not watch_all:
        assert len(watch_statements) <= 15, watch_statements
    assert Page.history.filter(vault_id=copy.pk).count() == batch_size
