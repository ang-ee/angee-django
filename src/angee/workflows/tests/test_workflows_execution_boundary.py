"""Workflow execution can run end to end without importing the Celery owner."""

import os
import subprocess
import sys

import pytest
from django.db import connection


@pytest.mark.django_db(transaction=True)
def test_fake_scheduler_executes_a_real_attempt_with_vendor_imports_blocked(execution):
    actor, _ = execution
    script = """
import builtins
import importlib.abc
import sys
from datetime import timedelta

class NoWorkflowAdapter(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in ('angee.workflows.delivery', 'angee.workflows.tasks'):
            raise AssertionError('workflow execution imported ' + fullname)

# Other installed addons still use Celery. Reject workflow imports even when
# a dependency already populated sys.modules during Django setup.
original_import = builtins.__import__

def no_workflow_vendor(name, globals=None, locals=None, fromlist=(), level=0):
    importer = (globals or {}).get('__name__', '')
    vendor = name == 'celery' or name.startswith(('celery.', 'angee.jobs'))
    if importer.startswith('angee.workflows.') and vendor:
        raise AssertionError(importer + ' imported ' + name)
    return original_import(name, globals, locals, fromlist, level)

sys.meta_path.insert(0, NoWorkflowAdapter())
builtins.__import__ = no_workflow_vendor

import django
from django.conf import settings

settings.DATABASES['default']['NAME'] = sys.argv[1]
django.setup()

from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context
from angee.provenance.context import changeset
from angee.workflows.execution import executor
from angee.workflows.scheduling import ExecutionLimits
from angee.workflows.states import RunStatus
from angee.workflows.steps import StepMode
from angee.workflows.testing.drivers import load_workflow, register_steps, start_run
from angee.workflows.testing.scheduling import FakeScheduler
from angee.workflows.testing.steps import Echo, document

assert 'workflows.tick' not in settings.CELERY_BEAT_SCHEDULE
assert settings.ANGEE_WORKFLOW_SCHEDULER == 'angee.workflows.testing.scheduling.FakeScheduler'
limits = ExecutionLimits(timedelta(seconds=15), timedelta(seconds=10, microseconds=1))

class BoundaryStep(Echo):
    mode = StepMode.IO
    timeout = timedelta(seconds=10)

    def run(self, ctx):
        ctx.begin_effect()
        ctx.heartbeat()
        assert ctx.step_run.deadline_at == ctx.attempt.started_at + limits.io_budget
        return ctx.done(ctx.input)

with system_context(reason='test execution boundary'):
    actor = get_user_model().objects.get(pk=int(sys.argv[2]))
with register_steps(BoundaryStep):
    with changeset(fresh=True):
        workflow = load_workflow(document('entry'), key='no_worker_imports', actor=actor)
        run = start_run(workflow, actor=actor, input={'value': 42})
    step = apps.get_model('workflows', 'StepRun').system_queryset().get(run=run)
    assert FakeScheduler.deliveries == [('execute', (step.pk,))]
    # A changed deployment budget would refuse this IO step on re-resolution.
    FakeScheduler.limits = ExecutionLimits(timedelta(seconds=2), timedelta())
    assert executor.execute(step.pk, limits=limits)
    assert not executor.execute(step.pk, limits=limits)
    with system_context(reason='test execution boundary'):
        run.refresh_from_db()

attempt = apps.get_model('workflows', 'StepAttempt').system_queryset().get(step_run=step)
assert run.status == RunStatus.SUCCEEDED and run.output == {'value': 42}, (run.status, run.error, attempt.error)
assert FakeScheduler.deliveries == [('execute', (step.pk,)), ('wake_run', (run.pk,))]
assert attempt.effect_started_at is not None and attempt.result == 'succeeded'
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(connection.settings_dict["NAME"]), str(actor.pk)],
        env={**os.environ, "ANGEE_WORKFLOW_SCHEDULER": "angee.workflows.testing.scheduling.FakeScheduler"},
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
