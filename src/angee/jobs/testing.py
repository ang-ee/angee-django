"""Test helpers for committed Celery task transport and worker lifecycle."""

import os
import signal
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection


@contextmanager
def capture_task_sends(*, error: Exception | None = None) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Capture Celery sends after commit; optionally simulate a failed delivery.

    Each send is recorded as ``(name, envelope)``: the envelope holds the send's
    options, with ``args`` and ``kwargs`` when the send gives them. The capture
    takes ``Celery.send_task``'s own signature, so a task's retry, which re-queues
    with its name, args and kwargs given positionally, is captured like
    :func:`angee.jobs.enqueue.enqueue_task`'s keyword send.
    """

    from angee.jobs.enqueue import celery_app

    sent: list[tuple[str, dict[str, Any]]] = []

    def send(
        name: str, args: Sequence[Any] | None = None, kwargs: Mapping[str, Any] | None = None, **options: Any,
    ) -> None:
        envelope = dict(options)
        if args is not None:
            envelope["args"] = args
        if kwargs is not None:
            envelope["kwargs"] = kwargs
        sent.append((name, envelope))
        if error is not None:
            raise error

    with patch.object(celery_app, "send_task", send):
        yield sent


@pytest.fixture
def capture_tasks() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Capture task sends at commit, including callbacks a rollback test executes explicitly."""

    with capture_task_sends() as sent:
        yield sent


@pytest.fixture
def routed_tasks() -> Iterator[list[tuple[str, str]]]:
    """Observe the queue Celery selected at the final AMQP publication boundary."""
    from angee.jobs.enqueue import celery_app

    sent: list[tuple[str, str]] = []

    def publish(producer: Any, name: str, message: Any, *, queue: Any, **options: Any) -> None:
        sent.append((name, queue.name))

    with patch.object(celery_app.amqp, "send_task_message", publish):
        yield sent


def run_worker(
    tmp_path: Path,
    tasks: str,
    *,
    pool: str = "prefork",
    queues: Sequence[str] = (),
    method: str = "spawn",
    broker: str = "memory://",
    delay: float = 0,
    recycle: bool = False,
    remote_control: bool = False,
) -> str:
    """Run an importable task module on the test host in a private process group.

    The module submits work on worker_ready and terminates its own worker.
    A spawned child also needs the pytest database name, including any parallel suffix.
    """
    prefix = "" if remote_control else f"test-{uuid4()}:"
    (tmp_path / "worker_probe.py").write_text(tasks)
    (tmp_path / "worker_settings.py").write_text(
        f"from {os.environ['DJANGO_SETTINGS_MODULE']} import *\n"
        f"DATABASES['default']['NAME'] = {connection.settings_dict['NAME']!r}\n"
        f"ANGEE_JOBS_DRAIN_DELAY = {delay!r}\n"
        f"CELERY_BROKER_TRANSPORT_OPTIONS = dict(CELERY_BROKER_TRANSPORT_OPTIONS, global_keyprefix={prefix!r})\n"
        f"CELERY_WORKER_ENABLE_REMOTE_CONTROL = {remote_control!r}\n"
        "CELERY_WORKER_PROC_ALIVE_TIMEOUT = 30\n"
        "CELERY_WORKER_LOST_WAIT = 1\n"
    )
    launcher = """
import os, sys
import billiard, django
from django.db import connections

pool, method, recycle, *queues = sys.argv[1:]
billiard.set_start_method(method, force=True)
os.environ["PROBE_PARENT"] = str(os.getpid())
django.setup()
from angee.jobs.celery import app
from angee.jobs.bootsteps import RequireProvisioned

# pytest builds tables without migrations or a deployment provision receipt.
app.steps["worker"].remove(RequireProvisioned)
connections.close_all()
worker = app.Worker(pool=pool, queues=queues or None, pool_start_method=method, concurrency=1, include=["worker_probe"],
                    max_tasks_per_child=1 if recycle == "True" else None,
                    without_gossip=True, without_mingle=True, without_heartbeat=True, loglevel="INFO")
worker.start()
sys.exit(worker.exitcode)
"""
    environment = dict(
        os.environ,
        CELERY_BROKER_URL=broker,
        DJANGO_SETTINGS_MODULE="worker_settings",
        PYTHONPATH=os.pathsep.join((str(tmp_path), os.environ["PYTHONPATH"])),
        TMPDIR=str(tmp_path),
    )
    with subprocess.Popen(
        [sys.executable, "-c", launcher, pool, method, str(recycle), *queues],
        cwd=tmp_path,
        env=environment,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as worker:
        try:
            output, _ = worker.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(worker.pid, signal.SIGKILL)
            output, _ = worker.communicate()
            pytest.fail(f"Worker timed out\n{output}")
        assert worker.returncode == 0, output
        return output
