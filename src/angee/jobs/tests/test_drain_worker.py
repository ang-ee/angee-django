"""Exercise billiard's real BlockingPool and AsynPool across their signal resets."""

import os

import pytest

from angee.jobs.testing import run_worker

TASKS = """
import os, signal, time
from pathlib import Path
import billiard
from celery import shared_task
from celery.signals import worker_process_init, worker_ready, worker_shutting_down

parent = int(os.environ["PROBE_PARENT"])

@worker_process_init.connect
def initialized(**kwargs):
    if scenario == "delayed":
        # A slow broker may start consuming well after a forked child starts.
        until = time.monotonic() + 10
        while not Path("requested").exists():
            assert time.monotonic() < until
            time.sleep(0.01)
        time.sleep(0.8)
    Path(f"child-{os.getpid()}").write_text(billiard.get_start_method())

@shared_task
def trial(number):
    pid = os.getpid()
    assert os.getpgrp() == parent and pid != parent
    Path(f"ran-{number}").write_text(str(pid))
    if scenario == "group":
        time.sleep(0.25)  # Let the worker record the child's acceptance first.
        os.killpg(parent, signal.SIGTERM)
        time.sleep(4)
        return "survived"
    if scenario == "parent":
        assert not draining()
        os.kill(parent, signal.SIGTERM)
    if scenario == "delayed" or number == 2:
        assert draining(), "Missed a marker already present at child startup"
    until = time.monotonic() + 3
    while not draining():
        assert time.monotonic() < until
        time.sleep(0.01)
    Path(f"drained-{number}").touch()
    if scenario == "delayed" or number == 2:
        os.kill(parent, signal.SIGTERM)
    return "drained"

@worker_ready.connect
def ready(sender, **kwargs):
    Path("pool").write_text(type(sender.pool._pool).__name__)
    trial.delay(1)
    if scenario == "replacement":
        trial.delay(2)
    if scenario in ("delayed", "replacement"):
        # Send Celery's real notice while the pool is still open. A closed
        # pool neither replaces children nor sends new work to late starters.
        worker_shutting_down.send(sender=sender.hostname, sig="SIGTERM", how="Warm", exitcode=0)
        Path("requested").touch()
"""


@pytest.mark.slow
@pytest.mark.parametrize("transport", ["memory", "redis"])
@pytest.mark.parametrize("method", ["fork", "spawn"])
@pytest.mark.parametrize("scenario", ["parent", "delayed", "replacement", "group"])
def test_prefork_drain(tmp_path, transport, method, scenario):
    broker = "memory://"
    if transport == "redis":
        broker = os.environ.get("ANGEE_TEST_CHANNEL_REDIS_URL")
        if not broker:
            pytest.skip("Set ANGEE_TEST_CHANNEL_REDIS_URL to a disposable test Redis database")
    module = f"scenario = {scenario!r}\n" + TASKS
    if scenario != "group":
        module = "from angee.jobs.drain import draining\n" + module
    output = run_worker(tmp_path, module, method=method, broker=broker, recycle=scenario == "replacement")
    pool = (tmp_path / "pool").read_text()
    assert pool == ("AsynPool" if transport == "redis" else "Pool"), output
    first = (tmp_path / "ran-1").read_text()
    assert (tmp_path / f"child-{first}").read_text() == method
    if scenario == "group":
        assert "WorkerLostError" in output and "survived" not in output, output
        return
    assert "Warm shutdown" in output and "WorkerLostError" not in output, output
    assert output.count("draining after 0 s (pool prefork)") == 1, output
    assert (tmp_path / "drained-1").exists() and "'drained'" in output, output
    if scenario == "replacement":
        second = (tmp_path / "ran-2").read_text()
        assert first != second and (tmp_path / f"child-{second}").read_text() == method
        assert (tmp_path / "drained-2").exists(), output
