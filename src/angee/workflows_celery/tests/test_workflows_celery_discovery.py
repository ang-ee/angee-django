"""Native Django app activation, Celery discovery, and historical imports."""

import os
import subprocess
import sys

import pytest

from angee.base.testing.host import compose, host_environ, write
from angee.workflows_celery.autoconfig import SETTINGS

LEGACY = "angee.workflows.delivery.CeleryScheduler"
CANONICAL = "angee.workflows_celery.delivery.CeleryScheduler"
FAKE = "angee.workflows.testing.scheduling.FakeScheduler"


def test_celery_workflow_setting_surface() -> None:
    assert {name for name in SETTINGS if name.startswith("ANGEE_WORKFLOW_")} == {
        "ANGEE_WORKFLOW_QUEUE",
        "ANGEE_WORKFLOW_SCHEDULER",
    }


@pytest.mark.parametrize(("adapter", "scheduler", "beat"), [
    (False, None, False),
    (True, None, True),
    (True, LEGACY, True),
    (True, FAKE, False),
], ids=["core-and-jobs", "default", "historical", "alternate"])
def test_native_workflow_task_discovery(tmp_path, adapter, scheduler, beat):
    """Only the installed workflow adapter contributes tasks and scheduler defaults."""
    roots = ("angee.workflows", "angee.jobs")
    if adapter:
        roots += ("angee.workflows_celery",)
    write(tmp_path, roots, {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"})
    if scheduler is not None:
        with (tmp_path / "settings.yaml").open("a") as settings_yaml:
            settings_yaml.write(f"\nANGEE_WORKFLOW_SCHEDULER: {scheduler}\n")
    env = host_environ(tmp_path, os.environ)
    compose(tmp_path, env, if_stale=False, timeout=90)
    script = """
import sys
import django

django.setup()

from django.conf import settings
from angee.jobs.celery import app

app.loader.import_default_modules()
names = ("cancel", "execute", "tick", "wake_decisions", "wake_records", "wake_run")
expected = {f"workflows.{name}" for name in names}
found = {name for name in app.tasks if name.startswith("workflows.")}
assert getattr(settings, "ANGEE_WORKFLOW_SCHEDULER", "") == sys.argv[2]
assert ("workflows.tick" in getattr(settings, "CELERY_BEAT_SCHEDULE", {})) == (sys.argv[3] == "True")
if sys.argv[1] == "False":
    assert found == set(), found
    assert "angee.workflows.tasks" in sys.modules
    assert "angee.workflows_celery.tasks" not in sys.modules
    assert "angee.workflows_celery.delivery" not in sys.modules
    assert not hasattr(settings, "ANGEE_WORKFLOW_QUEUE")
else:
    from angee.workflows import delivery, tasks
    from angee.workflows.testing import drivers, fixtures, watches
    from angee.workflows_celery import tasks as canonical_tasks, testing
    from angee.workflows_celery.delivery import CeleryScheduler
    from angee.workflows_celery.testing import fixtures as canonical_fixtures

    assert found == expected
    assert delivery.CeleryScheduler is CeleryScheduler
    for name in names:
        task = getattr(canonical_tasks, name)
        assert getattr(tasks, name) is getattr(delivery, name) is task
        assert task.name == f"workflows.{name}"
    assert drivers.capture_tasks is testing.capture_tasks
    assert drivers.deliver_decision_wakes is testing.deliver_decision_wakes
    assert fixtures.capture_tasks is canonical_fixtures.capture_tasks
    assert watches.record_deliveries is testing.record_deliveries
    assert not hasattr(tasks, "__pytest_unknown__")
    assert not hasattr(delivery, "__pytest_unknown__")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(adapter), scheduler or (CANONICAL if adapter else ""), str(beat)],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
