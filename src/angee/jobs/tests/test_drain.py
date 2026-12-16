"""Worker lifetime is process-local. Give each transition its own interpreter."""

import subprocess
import sys

import pytest


def probe(body):
    script = """
import logging, os, tempfile, threading, time
from pathlib import Path
from unittest.mock import patch

import django
from celery import signals
from celery.concurrency import get_implementation
from django.conf import settings
from angee.jobs.autoconfig import SETTINGS
from angee.jobs import drain
from angee.jobs.bootsteps import DrainStep

settings.configure(SECRET_KEY="drain-probe", INSTALLED_APPS=[], **SETTINGS)
django.setup()
from angee.jobs.celery import app

worker = type("Worker", (), {"app": app, "hostname": "test@node"})()
def prepare():
    signals.worker_init.send(sender=worker)
    return Path(os.environ["ANGEE_JOBS_DRAIN_FILE"])

def request():
    signals.worker_shutting_down.send(sender=worker.hostname, how="Warm", sig="SIGTERM", exitcode=0)

def start(pool="threads"):
    worker.pool = get_implementation(pool)(limit=1)
    DrainStep(worker).start(worker)
"""
    result = subprocess.run([sys.executable, "-c", script + body], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


def test_export_replaces_inherited_path_before_pool_start():
    probe("""
os.environ["ANGEE_JOBS_DRAIN_FILE"] = "inherited"
first = prepare()
second = prepare()
assert first != second and first.parent == second.parent == Path(tempfile.gettempdir())
assert str(os.getpid()) in first.name and not first.exists() and not second.exists()
assert settings.ANGEE_JOBS_DRAIN_DELAY == 10
""")


def test_worker_init_refuses_remapped_term():
    probe("""
os.environ["REMAP_SIGTERM"] = "SIGQUIT"
try:
    signals.worker_init.send(sender=worker)
except SystemExit as exc:
    assert "REMAP_SIGTERM" in str(exc) and "drain" in str(exc).lower()
else:
    raise AssertionError("Worker accepted REMAP_SIGTERM")
""")


def test_worker_init_refuses_invalid_delay():
    probe("""
for invalid in ("bad", "-1", "nan", "inf", "1e100", None):
    settings.ANGEE_JOBS_DRAIN_DELAY = invalid
    try:
        signals.worker_init.send(sender=worker)
    except SystemExit as exc:
        assert "ANGEE_JOBS_DRAIN_DELAY" in str(exc)
    else:
        raise AssertionError(f"Accepted {invalid!r}")
""")


def test_prepare_failure_refuses_startup():
    probe("""
with patch.object(tempfile, "gettempdir", side_effect=FileNotFoundError("no temp directory")):
    try:
        signals.worker_init.send(sender=worker)
    except SystemExit as exc:
        assert "drain" in str(exc).lower() and "no temp directory" in str(exc)
    else:
        raise AssertionError("Worker continued after failed preparation")
""")


def test_unprepared_step_explains_failure():
    probe("""
try:
    start()
except SystemExit as exc:
    assert "drain" in str(exc).lower() and "prepar" in str(exc).lower()
else:
    raise AssertionError("Worker started without preparation")
""")


def test_drain_thread_logs_unexpected_failure():
    probe("""
settings.ANGEE_JOBS_DRAIN_DELAY = 0
prepare()
with (patch.object(os, "open", side_effect=RuntimeError("unexpected")),
      patch.object(logging.getLogger("angee.jobs.drain"), "exception") as logged):
    request()
    start()
    until = time.monotonic() + 1
    while not logged.called:
        assert time.monotonic() < until, "Drain thread failed without logging"
        time.sleep(0.01)
""")


@pytest.mark.parametrize("recover", [True, False])
def test_marker_retries_until_published_or_pool_joined(recover):
    probe(
        f"recover = {recover!r}\n"
        + """
import errno
settings.ANGEE_JOBS_DRAIN_DELAY = 0
path = prepare()
create = os.open
attempts = []
def publish(*args):
    attempts.append(time.monotonic())
    if len(attempts) == 1 or not recover:
        raise OSError(errno.EMFILE, "Too many open files")
    return create(*args)

with patch.object(os, "open", publish):
    request()
    start("prefork" if recover else "threads")
    until = time.monotonic() + 1
    while len(attempts) < 2 or not drain.draining():
        assert time.monotonic() < until, attempts
        time.sleep(0.01)
    assert attempts[1] - attempts[0] >= 0.04
    assert path.exists() is recover
    signals.worker_shutdown.send(sender=worker)
    assert not path.exists()
"""
    )


def test_child_requires_exported_marker_path():
    probe("""
os.environ.pop("ANGEE_JOBS_DRAIN_FILE", None)
try:
    signals.worker_process_init.send(sender=worker.hostname)
except SystemExit as exc:
    assert "ANGEE_JOBS_DRAIN_FILE" in str(exc)
else:
    raise AssertionError("Child started without a drain path")
""")


@pytest.mark.parametrize("failure", ["start", "stat"])
def test_watcher_startup_failure_refuses_child(failure):
    probe(
        f"failure = {failure!r}\n"
        + """
os.environ["ANGEE_JOBS_DRAIN_FILE"] = str(Path(tempfile.gettempdir()) / "marker")
with patch.object(threading.Thread if failure == "start" else Path, failure, side_effect=OSError("unavailable")):
    try:
        signals.worker_process_init.send(sender=worker.hostname)
    except SystemExit as exc:
        assert "watcher" in str(exc).lower() and "unavailable" in str(exc)
    else:
        raise AssertionError("Child accepted work without a watcher")
"""
    )


@pytest.mark.parametrize("pool", ["threads", "prefork"])
def test_request_only_assigns_then_step_notifies_once_in_order(pool, monkeypatch):
    monkeypatch.setenv("ANGEE_JOBS_DRAIN_DELAY", "0")
    probe(
        f"pool = {pool!r}\n"
        + """
from celery.worker.components import Pool

assert DrainStep in app.steps["worker"] and Pool in DrainStep.requires
settings.ANGEE_JOBS_DRAIN_DELAY = os.environ["ANGEE_JOBS_DRAIN_DELAY"]
path = prepare()
events = []
def observe():
    events.append((path.exists(), drain.draining(), threading.current_thread().daemon))

for _ in range(2):
    drain.on_shutdown_requested(observe, dispatch_uid="immediate")
    drain.on_drain(observe, dispatch_uid="holder")
with (patch.object(threading.Event, "set") as event, patch.object(logging.Logger, "handle") as log,
      patch.object(os, "open") as create, patch.object(os, "stat") as stat, patch.object(os, "write") as write):
    request()
    for effect in (event, log, create, stat, write):
        effect.assert_not_called()
assert not events and not path.exists() and not drain.draining()
with patch.object(os, "open", wraps=os.open) as opened, patch.object(drain.logger, "info") as log:
    start(pool)
    request()
    until = time.monotonic() + 1
    while not drain.draining() or (pool == "threads" and len(events) < 2):
        assert time.monotonic() < until, events
        time.sleep(0.01)
    assert path.read_bytes() == b""
    assert events == [(False, False, True)] + ([(True, True, True)] if pool == "threads" else [])
    [creation] = [call for call in opened.call_args_list if Path(call.args[0]) == path]
    assert creation.args[1] & os.O_EXCL and creation.args[1] & os.O_CREAT
    signals.worker_shutdown.send(sender=worker)
    message, *args = log.call_args.args
    assert f"draining after 0 s (pool {pool})" in message % tuple(args)
assert not path.exists()
"""
    )


@pytest.mark.slow
@pytest.mark.parametrize("existing", [False, True])
def test_watcher_latches_and_isolates_callbacks(existing):
    probe(
        f"existing = {existing!r}\n"
        + """
path = Path(tempfile.gettempdir()) / f"watch-{os.getpid()}"
os.environ["ANGEE_JOBS_DRAIN_FILE"] = str(path)
seen = []
finished = threading.Event()
def broken():
    seen.append("broken")
    raise ValueError("deliberate callback error")
def observe():
    seen.append(drain.draining())
    finished.set()
drain.on_drain(broken, dispatch_uid="broken")
drain.on_drain(observe, dispatch_uid="seen")
if existing:
    path.touch()
signals.worker_process_init.send(sender=worker.hostname)
if not existing:
    assert not seen and not drain.draining()
    path.touch()
assert finished.wait(0.6)
drain.on_drain(observe, dispatch_uid="seen")
late = threading.Event()
drain.on_drain(late.set, dispatch_uid="late")
assert late.wait(0.5)
assert seen == ["broken", True]
path.unlink()
"""
    )


def test_fork_forgets_flags_but_keeps_registrations():
    probe("""
settings.ANGEE_JOBS_DRAIN_DELAY = 0
path = prepare()
seen = threading.Event()
drain.on_drain(seen.set, dispatch_uid="holder")
start("prefork")
request()
until = time.monotonic() + 1
while not drain.draining():
    assert time.monotonic() < until
    time.sleep(0.01)
assert not seen.is_set()
child = os.fork()
if not child:
    if drain.draining() or drain._shutdown_requested:
        os._exit(2)
    signals.worker_process_init.send(sender=worker.hostname)
    os._exit(0 if seen.wait(0.5) and drain.draining() else 3)
assert os.waitpid(child, 0)[1] == 0
assert path.exists()
signals.worker_shutdown.send(sender=worker)
""")
