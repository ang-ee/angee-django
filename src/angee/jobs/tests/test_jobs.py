"""Smoke tests for the framework jobs app."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from unittest.mock import Mock

import pytest
from billiard.pool import SIG_SOFT_TIMEOUT, soft_timeout_sighandler
from celery import Celery, Task, shared_task
from celery.exceptions import Retry, SoftTimeLimitExceeded
from django.apps import apps
from django.db import transaction
from django.db.utils import OperationalError
from django_celery_beat import schedulers as native
from django_celery_beat.models import IntervalSchedule, PeriodicTask
from kombu import Producer
from rebac import current_evaluator, evaluator_scope

from angee.base.deadlines import bounded_effects
from angee.base.testing.host import render_project_entrypoint
from angee.jobs import scheduler as jobs_scheduler
from angee.jobs import timeouts
from angee.jobs.enqueue import celery_app, enqueue_task
from angee.jobs.scheduler import DatabaseScheduler
from angee.jobs.testing import capture_task_sends
from angee.jobs.testing import capture_tasks as capture_tasks
from angee.jobs.timeouts import task_claim_lease, task_time_budget


@pytest.mark.skipif(SIG_SOFT_TIMEOUT is None, reason="Billiard soft limits require SIGUSR1")
def test_soft_limit_is_deferred_only_until_the_outer_section_exits():
    previous = signal.signal(SIG_SOFT_TIMEOUT, soft_timeout_sighandler)
    try:
        completed = []
        with pytest.raises(SoftTimeLimitExceeded), timeouts.defer_soft_time_limit():
            with timeouts.defer_soft_time_limit():
                signal.raise_signal(SIG_SOFT_TIMEOUT)
                completed.append("inner")
            completed.append("outer")
        assert completed == ["inner", "outer"]
        assert signal.getsignal(SIG_SOFT_TIMEOUT) is soft_timeout_sighandler
        with pytest.raises(SoftTimeLimitExceeded):
            signal.raise_signal(SIG_SOFT_TIMEOUT)
        observed = []
        signal.signal(SIG_SOFT_TIMEOUT, lambda signum, frame: observed.append(signum))
        with timeouts.defer_soft_time_limit():
            signal.raise_signal(SIG_SOFT_TIMEOUT)
            assert observed == [SIG_SOFT_TIMEOUT]
    finally:
        signal.signal(SIG_SOFT_TIMEOUT, previous)


@pytest.mark.parametrize("soft,hard,seconds", [(840, 900, 810), (180, 120, 90), (30, 60, 0)])
def test_task_time_budget_reserves_settlement_below_both_limits(
    settings: Any,
    soft: int,
    hard: int,
    seconds: int,
) -> None:
    """Bounded task bodies finish before whichever worker limit comes first."""

    settings.CELERY_TASK_SOFT_TIME_LIMIT = soft
    settings.CELERY_TASK_TIME_LIMIT = hard
    assert task_time_budget() == timedelta(seconds=seconds)


@pytest.mark.parametrize("soft,hard", [(840, 900), (180, 120)])
def test_effect_claim_lease_outlives_both_worker_limits(settings: Any, soft: int, hard: int) -> None:
    """The row reaper cannot supersede a task that survives its soft limit."""

    settings.CELERY_TASK_SOFT_TIME_LIMIT = soft
    settings.CELERY_TASK_TIME_LIMIT = hard
    assert task_claim_lease() > timedelta(seconds=max(soft, hard))


def test_every_task_body_runs_inside_one_evaluator_scope() -> None:
    """As a request does: the scope opens before the body and closes after it, whether it returned or raised."""

    seen: list[Any] = []

    @celery_app.task(name="tests.jobs.scoped")
    def scoped(fail: bool = False) -> None:
        seen.append(current_evaluator())
        if fail:
            raise RuntimeError("The body failed.")

    try:
        assert current_evaluator() is None
        scoped.apply()
        scoped.apply(kwargs={"fail": True})
        assert current_evaluator() is None
        with evaluator_scope() as held:
            scoped.apply()
            assert current_evaluator() is held
    finally:
        celery_app.tasks.pop("tests.jobs.scoped", None)
    first, second, kept = seen
    assert first is not None and second is not None and first is not second
    assert kept is held


def test_jobs_app_exports_celery_app() -> None:
    """The framework jobs app exposes one configured Celery application."""

    from angee.jobs.celery import app

    assert apps.is_installed("angee.jobs")
    assert app.main == "angee"


@pytest.mark.parametrize("module", ["settings", "project.settings"])
def test_spawned_beat_loads_the_database_scheduler(tmp_path: Path, module: str) -> None:
    """A fresh beat interpreter can resolve the ORM scheduler, including under a namespace root."""

    source = tmp_path.joinpath(*module.split(".")).with_suffix(".py")
    source.parent.mkdir(exist_ok=True)
    source.write_text(f"from {os.environ['DJANGO_SETTINGS_MODULE']} import *\n")
    environment = dict(os.environ, DJANGO_SETTINGS_MODULE=module)
    environment["PYTHONPATH"] = os.pathsep.join((str(tmp_path), environment["PYTHONPATH"]))
    environment.pop("DJANGO_PROJECT_DIR", None)
    script = tmp_path / "beat_probe.py"
    script.write_text("""
from billiard import get_context
from celery.beat import Service
from celery.signals import worker_init
from django.apps import apps

def check_beat(beat):
    # Embedded beat closes open descriptors here. Django must have released
    # the composition lock before that, even before scheduler resolution.
    assert apps.ready
    beat.get_scheduler(lazy=True)

if __name__ == "__main__":
    from angee.jobs.celery import app

    app.loader.init_worker()
    worker_init.send(sender=app.Worker)
    beat = Service(app, scheduler_cls=app.conf.beat_scheduler)
    child = get_context("spawn").Process(target=check_beat, args=(beat,))
    child.start()
    child.join()
    assert child.exitcode == 0
""")
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_workflow_app_discovery_leaves_celery_unconstructed() -> None:
    """App discovery must finish autoconfig before Celery selects its task base."""

    # Preserve host_environ's safe import path. Pytest's sys.path includes
    # the addon directory, where inspect.py would shadow the standard library.
    environment = os.environ.copy()
    environment.pop("DJANGO_SETTINGS_MODULE", None)
    script = "import sys; import angee.workflows_agents.apps; assert 'angee.jobs.celery' not in sys.modules"
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_core_celery_app_uses_native_task_without_loading_provenance(tmp_path: Path) -> None:
    """Jobs can construct its native app and task class with no provenance owner."""

    script = """
import os
import sys
from django.conf import settings
settings.configure(SECRET_KEY="native-jobs", INSTALLED_APPS=[], CELERY_BROKER_URL="memory://")
from celery.contrib.django.task import DjangoTask
from angee.jobs.celery import app
assert app.task_cls == "celery.contrib.django.task:DjangoTask"
assert issubclass(app.Task, DjangoTask)
assert not any(name == "angee.provenance" or name.startswith("angee.provenance.") for name in sys.modules)
assert "ANGEE_PROJECT_DIR" not in os.environ
assert os.environ["DJANGO_SETTINGS_MODULE"] == "settings"
assert settings.SECRET_KEY == "native-jobs"
"""
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"DJANGO_SETTINGS_MODULE", "ANGEE_PROJECT_DIR", "PYTHONPATH"}
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.django_db(transaction=True)
def test_enqueue_task_sends_named_task(monkeypatch: Any) -> None:
    """Callers enqueue by stable task name through the Angee seam."""

    calls: list[tuple[str, dict[str, Any] | None, str | None, float | datetime | None]] = []

    def fake_send_task(
        name: str,
        *,
        kwargs: dict[str, Any] | None = None,
        queue: str | None = None,
        expires: float | datetime | None = None,
    ) -> None:
        calls.append((name, kwargs, queue, expires))

    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", fake_send_task)

    enqueue_task("test.task", kwargs={"run_id": 1}, queue="default")
    enqueue_task(
        "integrate.run_bridge_session",
        kwargs={"model_label": "messaging.channel", "pk": 1},
        queue="whatsapp",
        expires=60.0,
    )

    assert calls == [
        ("test.task", {"run_id": 1}, "default", None),
        (
            "integrate.run_bridge_session",
            {"model_label": "messaging.channel", "pk": 1},
            "whatsapp",
            60.0,
        ),
    ]


@pytest.mark.django_db(transaction=True)
def test_enqueue_task_waits_for_outer_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The jobs owner copies the payload and waits for the enclosing commit."""

    send = Mock()
    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)
    payload = {"run_id": 1}
    with transaction.atomic():
        with transaction.atomic():
            enqueue_task("test.task", kwargs=payload)
        payload["run_id"] = 2
        send.assert_not_called()

    send.assert_called_once_with("test.task", kwargs={"run_id": 1}, queue=None, expires=None)


@pytest.mark.django_db
def test_enqueue_task_discards_rolled_back_savepoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rolling back the producer's savepoint discards its task submission."""

    send = Mock()
    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)
    with transaction.atomic():
        with pytest.raises(ValueError, match="rollback"), transaction.atomic():
            enqueue_task("test.task", kwargs={})
            raise ValueError("rollback")
    send.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("atomic", [False, True])
def test_enqueue_task_propagates_send_failure(monkeypatch: pytest.MonkeyPatch, atomic: bool) -> None:
    """Broker failure is observable at an immediate send or the outer commit."""

    send = Mock(side_effect=RuntimeError("broker unavailable"))
    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)
    with pytest.raises(RuntimeError, match="broker unavailable"):
        if atomic:
            with transaction.atomic():
                enqueue_task("test.task", kwargs={})
                send.assert_not_called()
        else:
            enqueue_task("test.task", kwargs={})


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("atomic", [False, True])
def test_robust_enqueue_logs_failure_without_suppressing_later_delivery(monkeypatch, caplog, atomic):
    """The queue owner owns robustness as well as the single commit boundary."""
    delivered = []

    def send(name, **kwargs):
        if name == "unavailable":
            raise RuntimeError("Transport temporarily unavailable")
        delivered.append(name)

    monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", send)
    if atomic:
        with transaction.atomic():
            enqueue_task("unavailable", kwargs={}, robust=True)
            enqueue_task("later", kwargs={})
            assert delivered == []
    else:
        enqueue_task("unavailable", kwargs={}, robust=True)
        enqueue_task("later", kwargs={})
    assert delivered == ["later"]
    assert "Transport temporarily unavailable" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_enqueue_bounds_publish_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inspect what reaches Kombu, including Celery's policy defaults."""
    publish = Mock()
    monkeypatch.setattr(Producer, "publish", publish)
    enqueue_task("tests.outage", kwargs={})
    publish.assert_called_once()
    options = publish.call_args.kwargs
    assert options["retry"] is True
    assert options["retry_policy"]["max_retries"] == 1
    assert options["retry_policy"]["interval_max"] <= 0.2


def test_job_transport_bounds_redis_io_without_renaming_the_default_queue() -> None:
    assert celery_app.conf.task_default_queue == "celery"
    options = celery_app.conf.broker_transport_options
    assert options["visibility_timeout"] == 3600
    assert 0 < options["socket_connect_timeout"] <= 2
    assert 0 < options["socket_timeout"] <= 5
    assert options["max_retries"] <= 1
    assert options["interval_start"] == 0
    assert options["interval_step"] == options["interval_max"] == 0.2


def test_job_autoconfig_declares_celery_defaults_only() -> None:
    """The framework jobs app owns Celery defaults, not addon task schedules."""

    from angee.jobs.autoconfig import SETTINGS

    assert "CELERY_BEAT_SCHEDULE" not in SETTINGS
    assert "CELERY_BEAT_SCHEDULE:append" not in SETTINGS
    assert SETTINGS["CELERY_TASK_IGNORE_RESULT"] is True
    assert SETTINGS["CELERY_WORKER_PREFETCH_MULTIPLIER"] == 1
    # Beat keeps its schedule in the database through the jobs-owned scheduler.
    assert SETTINGS["CELERY_BEAT_SCHEDULER"] == "angee.jobs.scheduler:DatabaseScheduler"
    assert "CELERY_BEAT_SCHEDULE_FILENAME" not in SETTINGS


@pytest.fixture
def beat_app(monkeypatch: pytest.MonkeyPatch) -> Iterator[Celery]:
    """Keep beat's connection recycling from closing the test transaction."""
    monkeypatch.setattr(native, "close_old_connections", lambda: None)
    with Celery("beat-test", set_as_current=False, broker="memory://") as app:
        yield app


@pytest.mark.django_db
def test_beat_database_schedule_is_owned_by_code(beat_app: Celery) -> None:
    """Setup writes declared entries and prunes rows code no longer declares."""

    every_minute = IntervalSchedule.objects.create(every=60, period=IntervalSchedule.SECONDS)
    PeriodicTask.objects.create(name="retired.tick", task="retired.tick", interval=every_minute)
    beat_app.conf.beat_schedule = {"kept.tick": {"task": "kept.tick", "schedule": 30.0}}

    scheduler = DatabaseScheduler(app=beat_app)

    names = set(PeriodicTask.objects.values_list("name", flat=True))
    assert "retired.tick" not in names
    assert "kept.tick" in names
    assert "expires" not in scheduler.schedule["kept.tick"].options
    # Library defaults (the result backend cleanup) are declared too, never pruned.
    assert PeriodicTask.objects.get(name="celery.backend_cleanup").expire_seconds == 12 * 3600


@pytest.mark.django_db
@pytest.mark.parametrize(
    "expires,seconds",
    [
        pytest.param(45, 45, id="integer"),
        pytest.param(0.25, 1, id="fractional"),
        pytest.param(timedelta(days=1, seconds=5), 86_405, id="timedelta"),
    ],
)
def test_beat_rebuilds_relative_expiry(expires: float | timedelta, seconds: int) -> None:
    DatabaseScheduler.Entry.from_entry("tick", task="tick", schedule=15.0, options={"expires": expires})

    row = PeriodicTask.objects.get(name="tick")
    assert (row.expire_seconds, row.expires) == (seconds, None)
    assert native.ModelEntry(row).options["expires"] == seconds


@pytest.mark.django_db
@pytest.mark.parametrize("naive", [False, True])
def test_beat_rebuilds_absolute_expiry(naive: bool) -> None:
    deadline = datetime(2050, 1, 1, tzinfo=UTC)
    expires = deadline.replace(tzinfo=None) if naive else deadline
    entry = DatabaseScheduler.Entry.from_entry("tick", task="tick", schedule=15.0, options={"expires": expires})
    assert entry.options["expires"] == deadline

    row = PeriodicTask.objects.get(name="tick")
    assert (row.expire_seconds, row.expires) == (None, deadline)
    assert native.ModelEntry(row).options["expires"] == deadline


@pytest.mark.django_db
def test_beat_rejects_conflicting_expiry_options() -> None:
    with pytest.raises(ValueError, match="expires.*expire_seconds"):
        DatabaseScheduler.Entry.from_entry(
            "tick", task="tick", schedule=15.0, options={"expires": 45, "expire_seconds": 60}
        )


@pytest.mark.django_db
@pytest.mark.parametrize("expires,seconds", [(45, 45), (0, 0), (-1, 0)])
def test_beat_publishes_expiry_after_reload(beat_app: Celery, expires: int, seconds: int) -> None:
    task = Mock()
    beat_app.tasks["tick"] = task
    beat_app.conf.beat_schedule = {
        "tick": {"task": "tick", "schedule": 15.0, "options": {"expires": expires, "queue": "periodic"}},
    }
    scheduler = DatabaseScheduler(app=beat_app)

    scheduler.apply_async(scheduler.all_as_schedule()["tick"])

    task.apply_async.assert_called_once()
    options = task.apply_async.call_args.kwargs
    assert (options["expires"], options["queue"]) == (seconds, "periodic")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "previous,options,seconds",
    [
        pytest.param(None, {"expires": 45}, 45, id="upgrade"),
        pytest.param(datetime(2050, 1, 1, tzinfo=UTC), {"expires": 45}, 45, id="replace-deadline"),
        pytest.param(datetime(2050, 1, 1, tzinfo=UTC), {}, None, id="remove-deadline"),
    ],
)
def test_beat_setup_updates_existing_expiry(
    beat_app: Celery, previous: datetime | None, options: dict[str, int], seconds: int | None
) -> None:
    interval = IntervalSchedule.objects.create(every=15, period=IntervalSchedule.SECONDS)
    row = PeriodicTask.objects.create(name="tick", task="tick", interval=interval, expires=previous, total_run_count=7)
    beat_app.conf.beat_schedule = {"tick": {"task": "tick", "schedule": 15.0, "options": options}}

    DatabaseScheduler(app=beat_app, lazy=True).setup_schedule()

    row.refresh_from_db()
    assert (row.expire_seconds, row.expires, row.total_run_count) == (seconds, None, 7)


def test_beat_keeps_its_last_schedule_when_the_database_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduler continues dispatching through a transient database read failure."""

    recycled: list[bool] = []
    monkeypatch.setattr(jobs_scheduler, "close_old_connections", lambda: recycled.append(True))
    scheduler = DatabaseScheduler.__new__(DatabaseScheduler)
    scheduler._schedule = {"kept.tick": object()}

    def unavailable(self: object) -> dict[str, object]:
        raise OperationalError("database restarting")

    monkeypatch.setattr(native.DatabaseScheduler, "all_as_schedule", unavailable)

    assert scheduler.all_as_schedule() == {"kept.tick": scheduler._schedule["kept.tick"]}
    # The broken connection is dropped so the next re-read reconnects.
    assert recycled == [True]


def test_integrate_owns_its_periodic_celery_schedule() -> None:
    """Integrate contributes its bridge sweep to the shared beat scheduler."""

    from angee.integrate.autoconfig import SETTINGS as INTEGRATE_SETTINGS

    integrate_schedule = INTEGRATE_SETTINGS["CELERY_BEAT_SCHEDULE:append"]
    assert isinstance(integrate_schedule, dict)

    assert integrate_schedule["integrate.sync_due_bridges"]["task"] == "integrate.sync_due_bridges"


@pytest.mark.parametrize(
    "installed,arguments,code,message",
    [
        (True, ["worker", "--help"], 0, "Start worker instance"),
        (True, ["worker", "--not-a-celery-option"], 2, "No such option"),
        (False, ["worker", "--help"], 1, "Unknown command: 'celery'"),
    ],
)
def test_celery_command_loads_declared_roots_before_importing_jobs(
    tmp_path: Path,
    installed: bool,
    arguments: list[str],
    code: int,
    message: str,
) -> None:
    """Native installed roots expose Celery without activating provenance."""

    source = Path(__file__).resolve().parents[4]
    (tmp_path / "settings.yaml").write_text(
        "SECRET_KEY: celery-entrypoint-test\n"
        "ANGEE_SERVER_COMMAND_CONTEXT: []\n"
        f"COMPOSE_OUTPUT_DIR: {str(tmp_path / 'runtime')!r}\n"
        "COMPOSE_OUTPUT_MODULE: runtime\n"
        f"INSTALLED_APPS: {['angee.jobs'] if installed else []!r}\n"
        "DATABASES:\n  default:\n    ENGINE: django.db.backends.sqlite3\n    NAME: ':memory:'\n",
    )
    (tmp_path / "settings.py").write_text(render_project_entrypoint(source, "settings.py"))
    launcher = render_project_entrypoint(source, "manage.py", project_name="celery-probe")
    # Keep the native launcher call; this assertion observes both successful and
    # failing CLI exits without adding a command/context dispatcher.
    launcher = launcher.replace(
        "    execute()",
        "    try:\n        execute()\n"
        "    finally:\n"
        "        import sys\n"
        "        assert not any(n == 'angee.provenance' or n.startswith('angee.provenance.') for n in sys.modules)",
    )
    (tmp_path / "manage.py").write_text(launcher)
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ANGEE_", "COMPOSE_", "YAMLCONF_", "SENTRY_"))
        and key not in {"DJANGO_SETTINGS_MODULE", "DJANGO_COMPOSE_MODE", "DATABASE_URL", "PYTHONPATH"}
    }
    # The child needs its own settings even when Python's safe-path mode is inherited.
    environment["PYTHONPATH"] = str(tmp_path)
    built = subprocess.run(
        [sys.executable, str(tmp_path / "manage.py"), "compose"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    result = subprocess.run(
        [sys.executable, str(tmp_path / "manage.py"), "celery", *arguments],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == code, result.stdout + result.stderr
    assert message in result.stdout + result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "arguments",
    [
        ["beat", "--loglevel=INFO"],
        ["worker", "-Q", "control", "--pool", "threads", "--concurrency", "2", "--disable-prefetch"],
        ["worker", "-Q", "whatsapp,telegram", "--pool", "threads", "--concurrency", "16", "--loglevel=INFO"],
    ],
)
def test_celery_management_command_delegates_native_arguments_and_exit_status(
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
) -> None:
    """The Django adapter adds no worker parser or worker lifecycle."""

    from angee.jobs.management.commands.celery import Command, app

    seen = []

    def start(argv: list[str]) -> int:
        seen.append(argv)
        return 7

    monkeypatch.setattr(app, "start", start)
    with pytest.raises(SystemExit) as error:
        Command().run_from_argv(["manage.py", "celery", *arguments])
    assert error.value.code == 7
    assert seen == [arguments]


def test_capture_tasks_fixture_and_scoped_failure(capture_tasks):
    """The fixture and context manager restore the previous sender after failure."""
    celery_app.send_task("outer", kwargs={"id": 1})
    with capture_task_sends(error=RuntimeError("send failed")) as nested:
        with pytest.raises(RuntimeError, match="send failed"):
            celery_app.send_task("inner", kwargs={"id": 2})
    celery_app.send_task("outer-again", kwargs={"id": 3})
    assert [name for name, _ in capture_tasks] == ["outer", "outer-again"]
    assert [name for name, _ in nested] == ["inner"]


@shared_task(bind=True, name="tests.jobs.retried_once", max_retries=1, default_retry_delay=5)
def retried_once(self: Task, value: int) -> None:
    """A task that asks to be tried again, as a busy refresh does."""

    del value
    raise self.retry()


def test_a_retried_task_is_captured_as_celery_sends_it() -> None:
    """A retry re-queues through ``send_task`` positionally; the capture records it like any send."""

    retried_once.push_request(args=[], kwargs={"value": 7}, id="first-try", retries=0, called_directly=False)
    try:
        with capture_task_sends() as sent, pytest.raises(Retry):
            retried_once.run(value=7)
    finally:
        retried_once.pop_request()
    [(name, envelope)] = sent
    assert name == "tests.jobs.retried_once"
    assert (tuple(envelope["args"]), envelope["kwargs"]) == ((), {"value": 7})
    assert (envelope["task_id"], envelope["retries"], envelope["countdown"]) == ("first-try", 1, 5)


@pytest.mark.django_db(transaction=True)
def test_effect_deadline_is_opt_in(capture_tasks):
    with transaction.atomic():
        with bounded_effects(monotonic() - 1):
            enqueue_task("expired", kwargs={}, robust=True)
            enqueue_task("required", kwargs={})
        with bounded_effects(monotonic() + 10):
            enqueue_task("bounded", kwargs={}, robust=True)
        enqueue_task("ordinary", kwargs={}, robust=True)
    assert [(name, options.get("retry")) for name, options in capture_tasks] == [
        ("required", None),
        ("bounded", False),
        ("ordinary", None),
    ]
    with capture_task_sends(error=OperationalError("offline")) as failed, bounded_effects(monotonic() + 10):
        enqueue_task("first", kwargs={}, robust=True)
        enqueue_task("skipped", kwargs={}, robust=True)
    assert [name for name, _ in failed] == ["first"]
