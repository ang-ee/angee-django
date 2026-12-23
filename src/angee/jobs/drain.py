"""Cooperative worker shutdown across Celery's threads and prefork pools."""

from __future__ import annotations

import atexit
import logging
import os
import secrets
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path

from celery.signals import worker_process_init, worker_shutdown, worker_shutting_down
from django.conf import settings

logger = logging.getLogger(__name__)
_FILE = "ANGEE_JOBS_DRAIN_FILE"


class _Notice:
    """One delivery per uid and process, even across a race with child initialization."""

    def __init__(self) -> None:
        self.callbacks: dict[str, Callable[[], None]] = {}
        self.reset()

    def reset(self) -> None:
        self.lock = threading.Lock()
        self.sent = False

    def register(self, callback: Callable[[], None], uid: str) -> None:
        with self.lock:
            if uid in self.callbacks:
                return
            self.callbacks[uid] = callback
            if not self.sent:
                return
        # Another worker_process_init receiver can run after the watcher's first check.
        self._call(uid, callback)

    def send(self) -> None:
        with self.lock:
            self.sent = True
            callbacks = tuple(self.callbacks.items())
        for uid, callback in callbacks:
            self._call(uid, callback)

    @staticmethod
    def _call(uid: str, callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception:  # noqa: BLE001 - one holder must not prevent the others from stopping
            logger.exception("Worker shutdown callback %s failed.", uid)


_immediate = _Notice()
_holders = _Notice()
_parent: tuple[Path, float] | None
_thread: threading.Thread | None
_closed: threading.Event
_shutdown_requested: bool
_draining: bool


def _reset() -> None:
    """Keep registrations, never a parent's in-progress notification, lock or thread."""
    global _parent, _thread, _closed, _shutdown_requested, _draining
    _parent = _thread = None
    _closed = threading.Event()
    _shutdown_requested = _draining = False
    _immediate.reset()
    _holders.reset()


_reset()
os.register_at_fork(after_in_child=_reset)


def draining() -> bool:
    """Has this process reached the end of the worker's warm delay?"""
    return _draining


def on_shutdown_requested(callback: Callable[[], None], *, dispatch_uid: str) -> None:
    """Notify the worker parent immediately, outside Celery's signal handler."""
    _immediate.register(callback, dispatch_uid)


def on_drain(callback: Callable[[], None], *, dispatch_uid: str) -> None:
    """Notify a task holder once in each execution process at the end of the delay."""
    _holders.register(callback, dispatch_uid)


def delay_seconds() -> float:
    """Validate the effective delay used by the drain thread and worker grace check."""
    raw = settings.ANGEE_JOBS_DRAIN_DELAY
    try:
        delay = float(raw)
    except TypeError, ValueError, OverflowError:
        raise SystemExit("ANGEE_JOBS_DRAIN_DELAY must be a number of seconds.") from None
    if not 0 <= delay <= threading.TIMEOUT_MAX:
        raise SystemExit(f"ANGEE_JOBS_DRAIN_DELAY must be between 0 and {threading.TIMEOUT_MAX} seconds.")
    return delay


def prepare() -> None:
    """Export a fresh, absent marker before Celery constructs the worker pool."""
    global _parent
    if "REMAP_SIGTERM" in os.environ:
        # Celery catches ordinary exceptions from worker_init receivers.
        raise SystemExit("Unset REMAP_SIGTERM: the Angee worker drain requires warm SIGTERM.")
    try:
        _reset()
        delay = delay_seconds()
        path = Path(tempfile.gettempdir()) / f"angee-drain-{os.getpid()}-{secrets.token_hex(16)}"
        os.environ[_FILE] = str(path)
        _parent = path, delay
    except Exception as exc:
        raise SystemExit(f"Could not prepare the Angee worker drain. {exc}") from exc


@worker_shutting_down.connect
def _request(**kwargs: object) -> None:
    global _shutdown_requested
    _shutdown_requested = True


def _run(path: Path, hostname: str, pool: str, in_process: bool, delay: float) -> None:
    global _draining
    try:
        while not _shutdown_requested:
            if _closed.wait(0.2) and not _shutdown_requested:
                return
        _immediate.send()
        if _closed.wait(delay):
            return
        backoff = 0.1
        while True:
            published = True
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:
                pass
            except OSError:
                published = False
                logger.exception("Could not publish the worker drain marker. Retrying in %g s.", backoff)
            # Local holders can stop even while the marker is unavailable.
            if not _draining and (published or in_process):
                _draining = True
                if in_process:
                    _holders.send()
                logger.info("Worker %s draining after %g s (pool %s).", hostname, delay, pool)
            if published or _closed.wait(backoff):
                return
            backoff = min(0.5, backoff * 2)
    except Exception:  # noqa: BLE001 - report failures at the daemon thread boundary
        logger.exception("Worker %s drain failed.", hostname)


def start(hostname: str, pool: str, *, in_process: bool) -> None:
    """Start polling only after the initial prefork children have been created."""
    global _thread
    if _parent is None:
        raise SystemExit("Worker drain was not prepared during worker_init.")
    path, delay = _parent
    _thread = threading.Thread(
        target=_run,
        args=(path, hostname, pool, in_process, delay),
        name="angee-worker-drain",
        daemon=True,
    )
    _thread.start()


def _watch(path: Path, ready: Future[None]) -> None:
    global _draining
    while True:
        try:
            # Path.exists() hides even permission and I/O errors.
            path.stat()
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001 - fail initialization or keep polling after startup
            if not ready.done():
                ready.set_exception(exc)
                return
            logger.exception("Could not check the worker drain marker.")
        else:
            _draining = True
            _holders.send()
        if not ready.done():
            ready.set_result(None)
        if _draining or _closed.wait(0.5):
            return


@worker_process_init.connect
def _start_watcher(**kwargs: object) -> None:
    """Billiard resets signals after initialization. A thread survives that reset."""
    global _thread
    if _parent is not None or _thread is not None:
        return
    path = os.environ.get(_FILE)
    if not path:
        raise SystemExit(f"Worker drain watcher requires {_FILE}.")
    try:
        ready: Future[None] = Future()
        watcher = threading.Thread(target=_watch, args=(Path(path), ready), name="angee-drain-watcher", daemon=True)
        watcher.start()
        # Observe an existing marker or propagate the first check's failure before accepting work.
        ready.result()
        _thread = watcher
    except Exception as exc:
        raise SystemExit(f"Could not start the worker drain watcher. {exc}") from exc


@atexit.register
@worker_shutdown.connect
def _cleanup(**kwargs: object) -> None:
    """Only the parent owns the marker. The pool has joined by worker_shutdown."""
    global _parent
    if _parent is not None:
        _closed.set()
        if _thread is not None:
            _thread.join()
        path, _ = _parent
        path.unlink(missing_ok=True)
        _parent = None
        os.environ.pop(_FILE, None)
