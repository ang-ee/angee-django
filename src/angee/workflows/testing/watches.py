"""Drive observation through a typed, persisted workflow subject."""

from django.apps import apps

from angee.workflows.testing.drivers import load_workflow, start_run
from angee.workflows.testing.steps import Echo, document


def start_watcher(step, record, actor, *, key="watch"):
    """Admit a real single-node run against a typed subject."""
    StepRun = apps.get_model('workflows', 'StepRun')
    workflow = load_workflow(document("entry", step=step.key), key=key, actor=actor,
                             subject_model=record._meta.label_lower)
    run = start_run(workflow, actor=actor, subject=record, input={"value": 7})
    return run, StepRun.system_queryset().get(run=run)


def record_deliveries(sent):
    """Expose only the shared watch wake task payloads captured after actual commits."""
    return [envelope["kwargs"] for name, envelope in sent if name == "workflows.wake_records"]


class Watch(Echo):
    """Read the predicate under the same target lock that installs observation."""
    key = "watch_value"

    def run(self, ctx):
        record = ctx.subject_for_update()
        if record.name == "Ready":
            return ctx.done(ctx.input)
        ctx.watch(record, record)
        return ctx.wait(state={"observed": True})
