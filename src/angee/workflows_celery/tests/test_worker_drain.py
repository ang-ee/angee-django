"""Worker IO interruption uses the executor's real attempt settlement."""

import os
import signal

import pytest
from django.apps import apps

from angee.jobs.testing import run_worker
from angee.workflows.execution import executor
from angee.workflows.steps import StepMode
from angee.workflows.testing.drivers import load_workflow, start_run
from angee.workflows.testing.steps import Echo, document


class Effect(Echo):
    mode = StepMode.IO

    def run(self, ctx):
        os.kill(int(os.environ["PROBE_PARENT"]), signal.SIGTERM)
        executor.stopping.wait(3)
        ctx.begin_effect()
        return ctx.done(ctx.input)


@pytest.mark.slow
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("method", ["spawn", "fork"])
def test_worker_drain_interrupts_before_effect(tmp_path, celery_execution, register_step, method):
    actor, _ = celery_execution
    register_step(Effect)
    run = start_run(load_workflow(document("entry"), actor=actor), actor=actor)
    step = apps.get_model("workflows", "StepRun").system_queryset().get(run=run)
    module = f"""
from celery import shared_task
from celery.signals import worker_ready
from angee.jobs.testing import capture_task_sends
from angee.workflows.testing.drivers import register_steps
from angee.workflows_celery.tasks import execute
from angee.workflows_celery.tests.test_worker_drain import Effect

@shared_task
def trial():
    with register_steps(Effect), capture_task_sends():
        return execute.run({step.pk})

@worker_ready.connect
def submit(**kwargs):
    trial.delay()
"""
    output = run_worker(tmp_path, module, method=method)
    step.refresh_from_db()
    attempt = apps.get_model("workflows", "StepAttempt").system_queryset().get(step_run=step)
    assert attempt.result == "interrupted" and attempt.finished_at and attempt.effect_started_at is None, output
    assert (step.status, step.attempt, step.retries) == ("ready", 1, 0)
