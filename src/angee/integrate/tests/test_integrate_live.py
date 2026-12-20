"""Tests for the generic live bridge/session runtime."""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from django.apps import apps
from django.core.checks import run_checks
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from rebac import system_context

from angee.base.locks import task_lock_is_held
from angee.integrate.live import PairingState
from angee.integrate.models import Bridge, IntegrationRuntimeStatus
from angee.integrate.session import PASSWORD_SKIPPED, LiveSession, PasswordSkipped
from angee.integrate.testing.live import FakeLiveChannelBackend, FakeLiveSession
from angee.integrate.testing.records import make_integration
from angee.jobs.testing import routed_tasks as routed_tasks
from angee.jobs.testing import run_worker
from angee.messaging.backends import ParsedMessage, ParsedPart, ParsedThread

Channel = apps.get_model("messaging", "Channel")
Message = apps.get_model("messaging", "Message")

Sent = list[tuple[str, dict[str, Any]]]
"""The task sends ``capture_tasks`` records at the Celery boundary."""


def test_run_bridge_session_skips_actual_periodic_vcs_bridge(db: None) -> None:
    """A stale live-session delivery for a periodic VCS bridge exits cleanly."""

    VcsBridge = apps.get_model("integrate_vcs", "VcsBridge")

    from angee.integrate import tasks as tasks_module

    bridge = make_integration("periodic-vcs", model=VcsBridge)

    assert tasks_module.run_bridge_session(bridge._meta.label_lower, bridge.pk) == {
        "ok": True,
        "skipped": True,
        "reason": "not-live-capable",
    }


class PasswordInputSession(FakeLiveSession):
    """Fake vendor thread that requests one password and reports sign-in success."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.received_password: str | None = None
        self.password_received = threading.Event()

    def _connect(self) -> None:
        self.received_password = self.request_password("Enter the account password.")
        self.password_received.set()
        if self.received_password is not None:
            self.events.put(("paired", "account-1"))
            self.events.put(("disconnected", None))
            self._stopping.wait(timeout=1)

    def _shutdown(self, connection: threading.Thread) -> bool:
        connection.join(timeout=0.5)
        return not connection.is_alive()


class RePromptingPasswordInputSession(FakeLiveSession):
    """Fake vendor that rejects one password before accepting the next round."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.received_passwords: list[str | None] = []
        self.first_password_received = threading.Event()
        self.second_password_received = threading.Event()

    def _connect(self) -> None:
        first = self.request_password("Enter the account password.")
        self.received_passwords.append(first)
        self.first_password_received.set()
        if first is None:
            return
        second = self.request_password("Wrong password, try again.")
        self.received_passwords.append(second)
        self.second_password_received.set()
        if second is not None:
            self.events.put(("paired", "account-1"))
            self.events.put(("disconnected", None))
            self._stopping.wait(timeout=1)

    def _shutdown(self, connection: threading.Thread) -> bool:
        connection.join(timeout=0.5)
        return not connection.is_alive()


class OptionalPasswordInputSession(FakeLiveSession):
    """Fake vendor that requests a skippable secret under a non-password key."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.received_password: str | PasswordSkipped | None = None
        self.password_received = threading.Event()

    def _connect(self) -> None:
        self.received_password = self.request_password(
            "Enter the recovery key.",
            material_key="recovery_key",
            optional=True,
        )
        self.password_received.set()
        if self.received_password is not None:
            self.events.put(("paired", "account-1"))
            self.events.put(("disconnected", None))
            self._stopping.wait(timeout=1)

    def _shutdown(self, connection: threading.Thread) -> bool:
        connection.join(timeout=0.5)
        return not connection.is_alive()


@dataclass(frozen=True)
class _QueuedLiveMessage:
    """Vendor-shaped queued DTO for the default media-attachment hook."""

    metadata: dict[str, Any] = field(default_factory=dict)
    media: tuple[Any, ...] = ()

    def with_media(self, media: tuple[Any, ...]) -> _QueuedLiveMessage:
        """Return the vendor DTO with its resolved media attached."""

        return replace(self, media=media)


@pytest.fixture
def live_tables(settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Register the fake live backend."""

    settings.ANGEE_DATA_DIR = str(tmp_path / "data")
    monkeypatch.setattr("angee.integrate.tasks.models_with", lambda *, base: (Channel,))


def _live_channel(slug: str = "fake-live") -> Any:
    """Create a connected, live-desired fake Channel row."""

    channel = make_integration(
        slug,
        model=Channel,
        backend_class="fake_live",
        lifecycle="connected",
    )
    with system_context(reason="fixtures.load"):
        channel.subscription_state["desired"] = Channel.LiveState.LIVE
        channel.save(update_fields=["subscription_state", "updated_at"])
    return channel


def _after_live_retry(channel: Any) -> int:
    """Return a beat timestamp just past the channel's transient-failure deferral."""

    channel.refresh_from_db()
    assert channel.live_retry_at is not None
    return int((channel.live_retry_at + timedelta(seconds=1)).timestamp())


def _wait_until(predicate: Any, *, timeout: float = 1.0) -> None:
    """Wait until a cross-thread session assertion becomes true."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate()


@pytest.mark.django_db(transaction=True)
def test_live_session_wake_honors_persisted_stop_desire(live_tables: Any) -> None:
    """The bounded wake reads the base-owned desire — a stop ends the session."""

    channel = _live_channel()
    session = FakeLiveSession(
        channel,
        stop_event=threading.Event(),
    )
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        assert session._still_wanted() is True
        row = Channel._base_manager.get(pk=channel.pk)
        row.subscription_state["desired"] = Channel.LiveState.STOPPED
        row.save(update_fields=["subscription_state", "updated_at"])
        assert session._still_wanted() is False
        assert session.pairing == PairingState.STOPPED


@pytest.mark.django_db(transaction=True)
def test_live_session_wake_honors_paused_lifecycle(live_tables: Any) -> None:
    """A generic pause stops a live session without clearing its account identity."""

    channel = _live_channel()
    with system_context(reason="fixtures.load"):
        channel.merge_subscription_state(own_id="account-1")
        channel.pause()
    session = FakeLiveSession(
        channel,
        stop_event=threading.Event(),
    )
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        assert session._still_wanted() is False
        assert session.pairing == PairingState.PAUSED


@pytest.mark.django_db(transaction=True)
def test_live_session_lost_lock_exits_for_clean_restart(live_tables: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dropped advisory lock ends the session instead of racing a duplicate."""

    from angee.integrate import session as session_module

    monkeypatch.setattr(session_module, "WAKE_SECONDS", 0.05)
    channel = _live_channel()
    session = FakeLiveSession(
        channel,
        stop_event=threading.Event(),
    )
    with system_context(reason="fixtures.load"):
        assert not channel.sync_is_locked()  # nothing holds the bridge's advisory lock
        assert session.run() == PairingState.STARTING


def test_empty_live_queue_names_the_backend_at_configuration(settings, monkeypatch):
    from angee.integrate.registry import live_session_queues

    monkeypatch.setattr(FakeLiveChannelBackend, "session_queue", "")
    settings.ANGEE_JOB_QUEUES = "celery,test-live"
    errors = run_checks(tags=["jobs"])
    assert not any(e.id == "integrate.E005" for e in errors)
    assert any("FakeLiveChannelBackend" in e.msg and "session_queue" in e.msg for e in errors)
    assert live_session_queues() == {"test-live"}


def test_live_queues_cover_each_registered_backend(settings):
    from angee.integrate.registry import live_session_queues

    assert live_session_queues() == {"fake-live", "test-live"}
    assert settings.ANGEE_JOB_EXPLICIT_QUEUES == {"live": "angee.integrate.registry.live_session_queues"}
    for queues, missing in [(None, False), ("celery,fake-live", True), ("fake-live,test-live", False)]:
        settings.ANGEE_JOB_QUEUES = queues
        errors = [e for e in run_checks(tags=["jobs"]) if e.id == "integrate.E005"]
        assert bool(errors) == missing
        if missing:
            assert "test-live" in errors[0].msg and "fake-live" not in errors[0].msg


@pytest.mark.django_db(transaction=True)
def test_session_routes_to_explicit_live_queue(live_tables, routed_tasks, settings):
    settings.ANGEE_BULK_QUEUE = "bulk"
    channel = _live_channel()
    channel.backend.start_live()
    assert ("integrate.run_bridge_session", "fake-live") in routed_tasks


@pytest.mark.slow
def test_worker_notifies_live_sessions_immediately_off_signal_thread(tmp_path):
    module = """
import os, signal, threading
from pathlib import Path
from celery import shared_task
from celery.signals import worker_ready
from angee.integrate.tasks import _shutdown
from angee.integrate.testing.live import FakeLiveChannelBackend
from angee.jobs.drain import draining, on_shutdown_requested

def notified():
    if threading.current_thread() is not threading.main_thread() and _shutdown.is_set() and not draining():
        Path("notified").touch()

on_shutdown_requested(notified, dispatch_uid="test.bridge")

@shared_task
def trial():
    assert not _shutdown.is_set()
    os.kill(os.getpid(), signal.SIGTERM)
    assert _shutdown.wait(0.5)
    Path("immediate").touch()

@worker_ready.connect
def submit(**kwargs):
    trial.apply_async(queue=FakeLiveChannelBackend.session_queue)
"""
    output = run_worker(tmp_path, module, pool="threads", delay=10, queues=[FakeLiveChannelBackend.session_queue])
    assert (tmp_path / "notified").exists() and (tmp_path / "immediate").exists(), output


@pytest.mark.django_db(transaction=True)
def test_live_session_worker_shutdown_exits_within_one_wake(live_tables: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A warm worker shutdown ends an idle live session without waiting on the socket."""

    from angee.integrate import session as session_module

    monkeypatch.setattr(session_module, "WAKE_SECONDS", 0.05)
    channel = _live_channel()
    stop_event = threading.Event()
    stop_event.set()
    session = FakeLiveSession(
        channel,
        stop_event=stop_event,
    )
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        assert session.run() == PairingState.STOPPED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "terminal",
    ["disconnected", "logged_out", None, "error_after_pairing", "error_before_pairing", "error_before_logout"],
)
def test_live_session_drains_events_after_vendor_thread_exits(live_tables: Any, terminal: str | None) -> None:
    """Thread completion preserves queued work and the vendor's terminal outcome."""

    from angee.integrate.live import SessionLoggedOut

    handled: list[int] = []
    vendor_error = ConnectionError("Vendor receive failed.")

    class FinishedSession(FakeLiveSession):
        def _connect(self) -> None:
            self.vendor_thread = threading.current_thread()
            self.events.put(("item", 1))
            self.events.put(("item", 2))
            if terminal == "error_after_pairing":
                self.events.put(("paired", "account-1"))
                self.events.put(("error", vendor_error))
                self.events.put(("disconnected", None))
            elif terminal == "error_before_pairing":
                self.events.put(("error", vendor_error))
                self.events.put(("paired", "account-1"))
                self.events.put(("disconnected", None))
            elif terminal == "error_before_logout":
                self.events.put(("error", vendor_error))
                self.events.put(("logged_out", None))
            elif terminal is not None:
                self.events.put((terminal, None))

        def _handle(self, kind: str, payload: Any) -> bool:
            # Guarantee the real producer has exited before the first drain returns.
            self.vendor_thread.join(timeout=1)
            assert not self.vendor_thread.is_alive()
            handled.append(payload)
            return self._still_wanted()

    channel = _live_channel()
    session = FinishedSession(channel, stop_event=threading.Event())
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        if terminal in {"logged_out", "error_before_logout"}:
            with pytest.raises(SessionLoggedOut):
                session.run()
            assert session.pairing is PairingState.LOGGED_OUT
        elif terminal is None:
            with pytest.raises(ConnectionError, match="connection ended unexpectedly"):
                session.run()
        elif terminal in {"error_after_pairing", "error_before_pairing"}:
            assert session.run() is PairingState.PAIRED
        else:
            assert session.run() is PairingState.STARTING
    expected_error = vendor_error if terminal in {"error_after_pairing", "error_before_logout"} else None
    assert session.outcome_error is expected_error
    assert handled == [1, 2]
    assert session.store_released


@pytest.mark.django_db(transaction=True)
def test_live_session_hands_off_submitted_password_and_consumes_it_once(
    live_tables: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The task thread delivers encrypted material to the waiting vendor thread once."""

    from angee.integrate import session as session_module

    monkeypatch.setattr(session_module, "AWAITING_PASSWORD_WAKE_SECONDS", 0.01)
    channel = _live_channel("fake-live-password")
    session = PasswordInputSession(
        channel,
        stop_event=threading.Event(),
    )
    password = "one-use-secret"
    submitted_material: list[str] = []

    def submit_password() -> None:
        _wait_until(lambda: session.pairing is PairingState.AWAITING_PASSWORD)
        with system_context(reason="fixtures.load"):
            operator_channel = type(channel).objects.get(pk=channel.pk)
            operator_channel.submit_pairing_password(password)
            submitted_material.append(operator_channel.credential.reveal()["password"])

    operator_thread = threading.Thread(target=submit_password, daemon=True)

    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        session_credential = channel.credential
        assert "password" not in session_credential.reveal()
        operator_thread.start()
        outcome = session.run()
        operator_thread.join(timeout=1)
        assert not operator_thread.is_alive()
        assert channel.subscription_state["awaiting"] == ""
        assert channel.sync_progress["details"]["pairing"] == {
            "state": PairingState.PAIRED,
            "own_id": "account-1",
            "account_label": "account-1",
        }
        assert submitted_material == [password]
        assert session.password_received.is_set()
        assert session.received_password == password

    assert outcome is PairingState.PAIRED
    with system_context(reason="fixtures.load"):
        fresh_credential = type(session_credential).objects.get(pk=session_credential.pk)
        assert "password" not in fresh_credential.reveal()
        observer = type(channel).objects.get(pk=channel.pk)
        assert password not in str(observer.subscription_state)
        assert password not in str(observer.sync_progress)


@pytest.mark.django_db(transaction=True)
def test_live_session_reports_the_non_secret_password_prompt(live_tables: Any) -> None:
    """The awaiting report carries the vendor prompt but never a password value."""

    channel = _live_channel("fake-live-password-prompt")
    session = FakeLiveSession(
        channel,
        stop_event=threading.Event(),
    )

    with system_context(reason="fixtures.load"):
        session._mark_awaiting_password("Enter the account password.")

    assert channel.subscription_state["awaiting"] == "password"
    assert channel.sync_progress["details"]["pairing"] == {
        "state": PairingState.AWAITING_PASSWORD,
        "message": "Enter the account password.",
    }


@pytest.mark.django_db(transaction=True)
def test_optional_material_round_skips_without_touching_durable_password(
    live_tables: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-password round carries its key, projects skip, and returns the sentinel."""

    from angee.integrate import session as session_module

    monkeypatch.setattr(session_module, "AWAITING_PASSWORD_WAKE_SECONDS", 0.01)
    channel = _live_channel("fake-live-recovery-skip")
    channel.credential.update_material(password="durable-login-password")
    session = OptionalPasswordInputSession(
        channel,
        stop_event=threading.Event(),
    )
    operator_failures: list[BaseException] = []

    def skip_round() -> None:
        try:
            _wait_until(lambda: session.pairing is PairingState.AWAITING_PASSWORD)
            with system_context(reason="fixtures.load"):
                operator_channel = type(channel).objects.get(pk=channel.pk)
                assert operator_channel.subscription_state["awaiting"] == "recovery_key"
                assert operator_channel.live_impl.pairing().can_skip is True
                operator_channel.skip_pairing_password()
        except BaseException as error:  # noqa: BLE001 — surface operator-thread failures.
            operator_failures.append(error)

    operator_thread = threading.Thread(target=skip_round, daemon=True)
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        operator_thread.start()
        outcome = session.run()
        operator_thread.join(timeout=1)
        assert not operator_thread.is_alive()

    assert operator_failures == []
    assert outcome is PairingState.PAIRED
    assert session.password_received.is_set()
    assert session.received_password is PASSWORD_SKIPPED
    with system_context(reason="fixtures.load"):
        credential = type(channel.credential).objects.get(pk=channel.credential_id)
        assert credential.reveal()["password"] == "durable-login-password"
        assert "recovery_key" not in credential.reveal()


@pytest.mark.django_db(transaction=True)
def test_credential_update_material_merges_stale_writers_and_deletes_none(live_tables: Any) -> None:
    """Credential material edits re-read under lock and encode through one owner."""

    channel = _live_channel("fake-live-material-merge")
    with system_context(reason="fixtures.load"):
        first = channel.credential
        second = type(first).objects.get(pk=first.pk)
        original = first.reveal()

        first.update_material(password="round-1")
        second.update_material(other_transient="preserved")

        fresh = type(first).objects.get(pk=first.pk)
        assert fresh.reveal() == {
            **original,
            "other_transient": "preserved",
            "password": "round-1",
        }
        assert fresh.material == type(fresh).encode_material(fresh.reveal())

        second.update_material(password=None)

        fresh = type(first).objects.get(pk=first.pk)
        assert fresh.reveal() == {**original, "other_transient": "preserved"}
        assert "password" not in fresh.reveal()


@pytest.mark.django_db(transaction=True)
def test_password_rearm_scrubs_stale_material_and_queued_answers(live_tables: Any) -> None:
    """A new prompt round invalidates both persisted and in-memory old answers."""

    channel = _live_channel("fake-live-password-rearm")
    channel.credential.update_material(password="abandoned-secret")
    session = FakeLiveSession(
        channel,
        stop_event=threading.Event(),
    )
    session.inputs.put("late-answer")
    session._password_delivered = True

    with system_context(reason="fixtures.load"):
        session._mark_awaiting_password("Try again.")

    with pytest.raises(queue.Empty):
        session.inputs.get_nowait()
    assert session._password_delivered is False
    with system_context(reason="fixtures.load"):
        fresh_credential = type(channel.credential).objects.get(pk=channel.credential_id)
        assert "password" not in fresh_credential.reveal()
    assert "abandoned-secret" not in str(channel.subscription_state)
    assert "late-answer" not in str(channel.sync_progress)


@pytest.mark.django_db(transaction=True)
def test_live_session_end_discards_queued_password_answers(live_tables: Any) -> None:
    """A stopped session cannot leave an answer queued for a later session round."""

    channel = _live_channel("fake-live-password-end")
    stop_event = threading.Event()
    stop_event.set()
    session = FakeLiveSession(
        channel,
        stop_event=stop_event,
    )
    session.inputs.put("late-answer")
    session._password_delivered = True

    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        assert session.run() is PairingState.STOPPED

    with pytest.raises(queue.Empty):
        session.inputs.get_nowait()
    assert session._password_delivered is False


@pytest.mark.django_db(transaction=True)
def test_second_round_resubmit_delivers_the_new_password(
    live_tables: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected first password cannot satisfy the vendor's second prompt."""

    from angee.integrate import session as session_module

    monkeypatch.setattr(session_module, "AWAITING_PASSWORD_WAKE_SECONDS", 0.01)
    channel = _live_channel("fake-live-password-round2")
    with system_context(reason="fixtures.load"):
        channel = type(channel).objects.get(pk=channel.pk)
    session = RePromptingPasswordInputSession(
        channel,
        stop_event=threading.Event(),
    )
    operator_failures: list[BaseException] = []

    def submit_both_rounds() -> None:
        try:
            _wait_until(
                lambda: (
                    session.pairing is PairingState.AWAITING_PASSWORD
                    and channel.sync_progress.get("details", {}).get("pairing", {}).get("message")
                    == "Enter the account password."
                )
            )
            with system_context(reason="fixtures.load"):
                first_operator_channel = type(channel).objects.get(pk=channel.pk)
                first_operator_channel.submit_pairing_password("wrong-password-1")
            assert session.first_password_received.wait(timeout=0.5)
            _wait_until(
                lambda: (
                    channel.sync_progress.get("details", {}).get("pairing", {}).get("message")
                    == "Wrong password, try again."
                )
            )
            with system_context(reason="fixtures.load"):
                second_operator_channel = type(channel).objects.get(pk=channel.pk)
                second_operator_channel.submit_pairing_password("correct-password-2")
                assert second_operator_channel.credential.reveal()["password"] == "correct-password-2"
        except BaseException as error:  # noqa: BLE001 — surface operator-thread failures.
            operator_failures.append(error)

    operator_thread = threading.Thread(target=submit_both_rounds, daemon=True)

    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        operator_thread.start()
        outcome = session.run()
        operator_thread.join(timeout=1)
        assert not operator_thread.is_alive()

    assert operator_failures == []
    assert outcome is PairingState.PAIRED
    assert session.received_passwords == ["wrong-password-1", "correct-password-2"]
    with system_context(reason="fixtures.load"):
        fresh_channel = type(channel).objects.get(pk=channel.pk)
        assert "password" not in fresh_channel.credential.reveal()
        assert "wrong-password-1" not in str(fresh_channel.subscription_state)
        assert "correct-password-2" not in str(fresh_channel.subscription_state)
        assert "wrong-password-1" not in str(fresh_channel.sync_progress)
        assert "correct-password-2" not in str(fresh_channel.sync_progress)


@pytest.mark.django_db(transaction=True)
def test_missing_credential_at_password_delivery_is_a_latched_session_outcome(
    live_tables: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A credential removed after prompting ends and latches instead of raising."""

    from angee.integrate import session as session_module
    from angee.integrate import tasks as tasks_module

    monkeypatch.setattr(session_module, "AWAITING_PASSWORD_WAKE_SECONDS", 0.01)
    channel = _live_channel("fake-live-password-missing-credential")
    session = PasswordInputSession(
        channel,
        stop_event=threading.Event(),
    )
    operator_failures: list[BaseException] = []

    def remove_credential_and_signal_ready() -> None:
        try:
            _wait_until(lambda: session.pairing is PairingState.AWAITING_PASSWORD)
            with system_context(reason="fixtures.load"):
                operator_channel = type(channel).objects.get(pk=channel.pk)
                operator_channel.credential = None
                operator_channel.save(update_fields=["credential", "updated_at"])
                operator_channel.merge_subscription_state(awaiting="")
        except BaseException as error:  # noqa: BLE001 — surface operator-thread failures.
            operator_failures.append(error)

    operator_thread = threading.Thread(target=remove_credential_and_signal_ready, daemon=True)
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        operator_thread.start()
        outcome = session.run()
        operator_thread.join(timeout=1)
        assert not operator_thread.is_alive()

    assert operator_failures == []
    assert outcome is PairingState.STOPPED
    with system_context(reason="fixtures.load"):
        fresh_channel = type(channel).objects.get(pk=channel.pk)
        assert fresh_channel.runtime_status == IntegrationRuntimeStatus.ERROR
        assert fresh_channel.sync_stage == fresh_channel.SyncStage.FAILED
        assert fresh_channel.sync_progress["details"]["pairing"]["state"] == PairingState.STOPPED
        assert fresh_channel.sync_error == "Integration operation failed."
    assert "live bridge has no credential" in caplog.text.lower()
    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}


@pytest.mark.django_db(transaction=True)
def test_missing_password_at_consume_time_reports_and_rearms(
    live_tables: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A readiness marker without material re-prompts and latches without raising."""

    from angee.integrate import session as session_module
    from angee.integrate import tasks as tasks_module

    monkeypatch.setattr(session_module, "AWAITING_PASSWORD_WAKE_SECONDS", 0.01)
    channel = _live_channel("fake-live-password-missing-material")
    stop_event = threading.Event()
    session = PasswordInputSession(
        channel,
        stop_event=stop_event,
    )
    operator_failures: list[BaseException] = []

    def signal_ready_without_material() -> None:
        try:
            _wait_until(lambda: session.pairing is PairingState.AWAITING_PASSWORD)
            with system_context(reason="fixtures.load"):
                operator_channel = type(channel).objects.get(pk=channel.pk)
                operator_channel.merge_subscription_state(awaiting="")
            _wait_until(lambda: channel.runtime_status == IntegrationRuntimeStatus.ERROR)
            stop_event.set()
        except BaseException as error:  # noqa: BLE001 — surface operator-thread failures.
            operator_failures.append(error)
            stop_event.set()

    operator_thread = threading.Thread(target=signal_ready_without_material, daemon=True)
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        operator_thread.start()
        outcome = session.run()
        operator_thread.join(timeout=1)
        assert not operator_thread.is_alive()

    assert operator_failures == []
    assert outcome is PairingState.STOPPED
    with system_context(reason="fixtures.load"):
        fresh_channel = type(channel).objects.get(pk=channel.pk)
        assert fresh_channel.runtime_status == IntegrationRuntimeStatus.ERROR
        assert fresh_channel.sync_stage == fresh_channel.SyncStage.FAILED
        assert fresh_channel.subscription_state["awaiting"] == "password"
        assert fresh_channel.sync_progress["details"]["pairing"] == {
            "state": PairingState.AWAITING_PASSWORD,
            "message": "The submitted password was unavailable. Enter the bridge password again.",
        }
        assert fresh_channel.sync_error == "Integration operation failed."
    assert "no submitted password" in caplog.text.lower()
    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}


@pytest.mark.django_db(transaction=True)
def test_live_session_stop_while_awaiting_password_exits_without_input(
    live_tables: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persisted stop request unwinds a vendor thread blocked on password input."""

    from angee.integrate import session as session_module

    monkeypatch.setattr(session_module, "AWAITING_PASSWORD_WAKE_SECONDS", 0.01)
    channel = _live_channel("fake-live-password-stop")
    session = PasswordInputSession(
        channel,
        stop_event=threading.Event(),
    )
    connection_thread = threading.Thread(target=session._connect, daemon=True)

    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        connection_thread.start()
        assert session._drain_once() is True
        assert session.pairing == PairingState.AWAITING_PASSWORD

        channel.merge_subscription_state(desired=Channel.LiveState.STOPPED)
        assert session._drain_once() is False
        assert session.pairing == PairingState.STOPPED

    assert session._shutdown(connection_thread) is True
    assert session.password_received.is_set()
    assert session.received_password is None
    channel.credential.refresh_from_db()
    assert "password" not in channel.credential.reveal()


@pytest.mark.django_db(transaction=True)
def test_live_session_store_wipe_requires_released_connection(live_tables: Any) -> None:
    """A void store is wiped only after the vendor connection released it."""

    from angee.integrate.live import reset_session_store, session_store_path

    channel = _live_channel()
    store = session_store_path(channel)
    store.mkdir(parents=True, exist_ok=True)
    (store / "session.db").write_bytes(b"still-open")
    session = FakeLiveSession(
        channel,
        stop_event=threading.Event(),
    )

    session.discard_store()
    assert (store / "session.db").read_bytes() == b"still-open"

    session.store_released = True
    session.discard_store()
    assert not store.exists()

    store.mkdir(parents=True, exist_ok=True)
    (store / "session.db").write_bytes(b"explicit-reset")
    reset_session_store(channel)
    assert not store.exists()


@pytest.mark.django_db(transaction=True)
def test_run_bridge_session_records_logged_out_before_releasing_account(
    live_tables: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A logged-out live session records runtime failure, then clears live desire."""

    from angee.integrate import tasks as tasks_module
    from angee.integrate.live import SessionLoggedOut, session_store_path

    events: list[str] = []

    class LoggedOutSession(FakeLiveSession):
        def run(self) -> Any:
            self.store_released = True
            events.append("recordable-error")
            raise SessionLoggedOut("The linked account removed this session.")

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", LoggedOutSession)
    channel = _live_channel()
    with system_context(reason="fixtures.load"):
        channel.merge_subscription_state(own_id="account-1")
    store = session_store_path(channel)
    store.mkdir(parents=True, exist_ok=True)
    (store / "session.db").write_bytes(b"invalid-device")

    result = tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)

    assert result == {"ok": False, "logged_out": True}
    channel.refresh_from_db()
    assert events == ["recordable-error"]
    assert channel.runtime_status == "error"
    assert channel.sync_stage == Channel.SyncStage.FAILED
    assert channel.next_sync_at is None
    assert channel.lifecycle == "connected"
    assert channel.subscription_state["desired"] == Channel.LiveState.STOPPED
    assert "own_id" not in channel.subscription_state
    assert not store.exists()


@pytest.mark.django_db(transaction=True)
def test_ensure_bridge_sessions_skips_poll_only_channels_before_desire_write(
    live_tables: Any,
) -> None:
    """A poll-only bridge may carry live desire facts but has no session queue."""

    from angee.integrate import tasks as tasks_module

    channel = make_integration(
        "manual-live-skip",
        model=Channel,
        backend_class="manual",
        lifecycle="connected",
    )
    with system_context(reason="fixtures.load"):
        channel.subscription_state["desired"] = Channel.LiveState.STOPPED
        channel.save(update_fields=["subscription_state", "updated_at"])

    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}

    channel.refresh_from_db()
    assert channel.subscription_state["desired"] == Channel.LiveState.STOPPED


@pytest.mark.django_db(transaction=True)
def test_ensure_bridge_sessions_reconciles_live_desire_and_routes_to_session_queue(
    capture_tasks: Sent, live_tables: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A healthy connected live bridge gets live desire and a queued session."""

    VcsBridge = apps.get_model("integrate_vcs", "VcsBridge")

    from angee.integrate import tasks as tasks_module
    from angee.integrate.constants import RUN_SESSION_TASK, SESSION_START_EXPIRES
    from angee.integrate.models import Bridge
    from angee.integrate.registry import models_with

    discovered = models_with(base=Bridge)
    assert VcsBridge in discovered
    assert Channel in discovered
    assert VcsBridge.live_implementation_field() is None
    assert Channel.live_implementation_field() is Channel._meta.get_field("backend_class")
    monkeypatch.setattr(tasks_module, "models_with", models_with)

    channel = make_integration(
        "fake-live-reconcile",
        model=Channel,
        backend_class="fake_live",
        lifecycle="connected",
    )
    with system_context(reason="fixtures.load"):
        channel.stop_live()

    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 1}

    channel.refresh_from_db()
    assert channel.subscription_state["desired"] == Channel.LiveState.LIVE
    assert capture_tasks == [(
        RUN_SESSION_TASK,
        {
            "kwargs": {"model_label": channel._meta.label_lower, "pk": channel.pk},
            "queue": "fake-live",
            "expires": SESSION_START_EXPIRES,
        },
    )]


@pytest.mark.django_db(transaction=True)
def test_ensure_bridge_sessions_latches_runtime_error_until_resume(
    capture_tasks: Sent, live_tables: Any,
) -> None:
    """A failed handshake stays quiet until the operator's resume clears it."""

    from angee.integrate import tasks as tasks_module

    channel = _live_channel("fake-live-runtime-error")
    with system_context(reason="fixtures.load"):
        channel.runtime_status = IntegrationRuntimeStatus.ERROR
        channel.save(update_fields=["runtime_status", "updated_at"])

    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}
    assert capture_tasks == []

    channel.resume_pairing()

    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.OK
    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 1}


@pytest.mark.django_db
def test_live_backend_holds_account_lock_key() -> None:
    """The account-scoped lock namespace follows the backend key."""

    bridge = Channel()
    assert bridge.live_account_lock_key("fake_live", "account-1").name == "angee:fake_live-account:account-1"
    with bridge.live_account_lock("fake_live", "account-1") as acquired:
        assert acquired
        assert task_lock_is_held(bridge.live_account_lock_key("fake_live", "account-1"))


@pytest.mark.django_db(transaction=True)
def test_bridge_owns_live_contracts_and_resolves_one_live_impl(live_tables: Any) -> None:
    """The bridge row exposes its vocabularies and one declared impl accessor."""

    from angee.integrate.live import session_store_path
    from angee.integrate.models import Bridge, IntegrationLifecycle

    channel = _live_channel()

    assert Channel.LiveState is Bridge.LiveState
    assert Channel.Lifecycle is IntegrationLifecycle
    assert channel.live_impl_field == "backend_class"
    assert isinstance(channel.live_impl, FakeLiveChannelBackend)
    assert session_store_path(channel).parts[-2:] == ("fake_live", str(channel.sqid))


@pytest.mark.django_db(transaction=True)
def test_live_backend_projects_neutral_pairing_fields(live_tables: Any) -> None:
    """The base projection exposes no vendor-shaped identity fields."""

    from angee.integrate.live import PairingProjection

    channel = _live_channel("fake-live-pairing")
    with system_context(reason="fixtures.load"):
        channel.merge_subscription_state(own_id="account-1")

    assert channel.live_impl.pairing() == PairingProjection(
        state=PairingState.PAIRED,
        own_id="account-1",
        account_label="account-1",
    )


@pytest.mark.django_db(transaction=True)
def test_live_session_routes_message_events_through_the_declared_handle_hook(live_tables: Any) -> None:
    """Integrate treats messaging event names as opaque worker-session input."""

    handled: list[tuple[str, Any]] = []

    class RoutedSession(FakeLiveSession):
        def _handle(self, kind: str, payload: Any) -> bool:
            handled.append((kind, payload))
            return False

    payload = object()
    channel = _live_channel()
    session = RoutedSession(
        channel,
        stop_event=threading.Event(),
    )
    session.events.put(("messages", payload))

    assert session._drain_once() is False
    assert handled == [("messages", payload)]


@pytest.mark.django_db(transaction=True)
def test_live_channel_session_owns_message_ingest(live_tables: Any) -> None:
    """The messaging worker session lands queued messages through its public impl hooks."""

    from angee.messaging.session import LiveChannelSession

    channel = _live_channel()
    session = LiveChannelSession(
        channel,
        stop_event=threading.Event(),
    )
    message = ParsedMessage(
        external_id="fake/message-1",
        platform="whatsapp",
        thread=ParsedThread(external_id="fake/thread-1"),
        body=ParsedPart(type="text/plain", role="body", text="hello"),
    )

    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        assert session._handle("messages", [(message, None)]) is True

    assert Message._base_manager.filter(external_id="fake/message-1").exists()
    assert session.landed == 1


def _chat(external_id: str) -> ParsedMessage:
    """Return one neutral live chat message in a shared fake thread."""

    return ParsedMessage(
        external_id=external_id,
        platform="whatsapp",
        thread=ParsedThread(external_id="fake/thread-1"),
        body=ParsedPart(type="text/plain", role="body", text=external_id),
    )


@pytest.mark.django_db(transaction=True)
def test_live_channel_session_skips_a_message_that_cannot_land(
    live_tables: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One refused message is logged and skipped; the rest of its batch lands and the session goes on."""

    from angee.messaging.session import LiveChannelSession
    from angee.storage.exceptions import UploadConflict

    messages = Message.objects
    ingest = messages.ingest

    def refuse_upload(parsed_messages: list[ParsedMessage], **kwargs: Any) -> Any:
        # The owner commits each message on its own, so the ones before the refused one land first.
        for index, parsed in enumerate(parsed_messages):
            if parsed.external_id == "fake/refused":
                ingest(parsed_messages[:index], **kwargs)
                raise UploadConflict("The existing bytes belong to a personal file.")
        return ingest(parsed_messages, **kwargs)

    def refuse_parse(self: Any, message: ParsedMessage) -> ParsedMessage:
        if message.external_id == "fake/unparsable":
            raise ValueError("Unknown vendor message shape.")
        return message

    monkeypatch.setattr(messages, "ingest", refuse_upload)
    monkeypatch.setattr(FakeLiveChannelBackend, "parse_live_message", refuse_parse)
    channel = _live_channel()
    session = LiveChannelSession(channel, stop_event=threading.Event())
    batch = [(_chat(external_id), None) for external_id in ("fake/1", "fake/refused", "fake/unparsable", "fake/2")]

    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        assert session._handle("messages", batch) is True

    landed = set(Message._base_manager.filter(channel=channel).values_list("external_id", flat=True))
    assert landed == {"fake/1", "fake/2"}
    assert session.landed == 2
    channel.refresh_from_db(fields=["sync_progress"])
    assert (session.skipped, channel.sync_progress["details"]["skipped"]) == (2, 2)


@pytest.mark.django_db(transaction=True)
def test_live_channel_session_propagates_a_transient_landing_failure(
    live_tables: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dropped database connection is retried by restarting the session, never skipped."""

    from django.db import OperationalError

    from angee.messaging.session import LiveChannelSession

    def drop_connection(parsed_messages: list[ParsedMessage], **kwargs: Any) -> Any:
        raise OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(Message.objects, "ingest", drop_connection)
    channel = _live_channel()
    session = LiveChannelSession(channel, stop_event=threading.Event())

    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        with pytest.raises(OperationalError):
            session._handle("messages", [(_chat("fake/1"), None)])


@pytest.mark.django_db(transaction=True)
def test_live_channel_media_resolution_downloads_once_per_fact(
    live_tables: Any,
) -> None:
    """The base passes each media fact without mutating a frozen DTO's metadata."""

    from angee.messaging import backends as messaging_backends
    from angee.messaging.session import LiveChannelSession

    assert hasattr(messaging_backends, "MediaItem")
    media_item_class = messaging_backends.MediaItem
    downloads: list[tuple[Any, Any]] = []

    class DownloadingSession(LiveChannelSession):
        def _download(self, payload: Any, fact: Any) -> bytes:
            downloads.append((payload, fact))
            return fact.name.encode()

    session = DownloadingSession(_live_channel("fake-live-media-owner"), stop_event=threading.Event())
    first = media_item_class(mime="image/jpeg", name="photo.jpg")
    second = media_item_class(mime="image/png", name="diagram.png")
    original_metadata = {"_media_facts": (first, second), "kept": "value"}
    queued = _QueuedLiveMessage(metadata=original_metadata)

    resolved = session._with_media(queued, "wire")

    assert FakeLiveChannelBackend.media_item_class is media_item_class
    assert queued.metadata is original_metadata
    assert queued.metadata == {"_media_facts": (first, second), "kept": "value"}
    assert resolved.metadata == {"kept": "value"}
    assert downloads == [("wire", first), ("wire", second)]
    assert resolved.media == (
        media_item_class(mime="image/jpeg", name="photo.jpg", content=b"photo.jpg"),
        media_item_class(mime="image/png", name="diagram.png", content=b"diagram.png"),
    )


@pytest.mark.django_db(transaction=True)
def test_vendor_manager_resolves_seeded_slug_with_load_guidance(live_tables: Any) -> None:
    """The catalogue owner centralizes seeded lookup and slug-specific guidance."""

    Vendor = apps.get_model("integrate", "Vendor")

    with system_context(reason="fixtures.load"):
        seeded = Vendor.objects.create(slug="seeded-owner", display_name="Seeded Owner")
        assert Vendor.objects.seeded("seeded-owner") == seeded
        with pytest.raises(
            ImproperlyConfigured,
            match=r"Vendor 'missing-owner'.*manage\.py resources load",
        ):
            Vendor.objects.seeded("missing-owner")


@pytest.mark.django_db(transaction=True)
def test_live_report_preserves_caller_supplied_identity(live_tables: Any) -> None:
    """A caller's transient identity value wins over the durable fallback."""

    channel = _live_channel()
    session = FakeLiveSession(
        channel,
        stop_event=threading.Event(),
    )
    session.own_id = "durable-account"

    with system_context(reason="fixtures.load"):
        session._report(PairingState.PAIRED, own_id="caller-account")

    channel.refresh_from_db()
    assert channel.sync_progress["details"]["pairing"]["own_id"] == "caller-account"


@pytest.mark.django_db(transaction=True)
def test_live_backend_requires_a_dedicated_session_queue(capture_tasks: Sent, live_tables: Any) -> None:
    """A long-lived session may never fall through to the shared prefork queue."""

    class QueueLessBackend(FakeLiveChannelBackend):
        session_queue = ""

    with pytest.raises(ImproperlyConfigured, match="shared prefork queue"):
        QueueLessBackend(_live_channel()).start_live()


@pytest.mark.django_db(transaction=True)
def test_run_bridge_session_duplicate_discards_new_store_without_moving_lifecycle(
    live_tables: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The generic duplicate outcome releases runtime state and only its new store."""

    from angee.integrate import tasks as tasks_module
    from angee.integrate.live import session_store_path

    events: list[str] = []

    class DuplicateSession(FakeLiveSession):
        def run(self) -> PairingState:
            self.created_store = True
            self.store_released = True
            self.duplicate_error = RuntimeError("duplicate fake account")
            return PairingState.DUPLICATE_ACCOUNT

        def discard_new_store(self) -> None:
            events.append("discard-new-store")
            super().discard_new_store()

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", DuplicateSession)
    channel = _live_channel("fake-live-duplicate")
    store = session_store_path(channel)
    store.mkdir(parents=True, exist_ok=True)
    (store / "session.db").write_bytes(b"new pairing")

    assert tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk) == {
        "ok": False,
        "duplicate_account": True,
    }

    channel.refresh_from_db()
    assert events == ["discard-new-store"]
    assert channel.lifecycle == Channel.Lifecycle.CONNECTED
    assert channel.runtime_status == "error"
    assert channel.subscription_state["desired"] == Channel.LiveState.STOPPED
    assert not store.exists()


@pytest.mark.django_db(transaction=True)
def test_ensure_bridge_sessions_contains_unresolvable_registered_impl(
    capture_tasks: Sent,
    live_tables: Any,
    settings: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One broken registry key is logged and excluded before any row resolves it."""

    from angee.integrate import tasks as tasks_module

    make_integration(
        "fake-live-broken",
        model=Channel,
        backend_class="manual",
        lifecycle="connected",
    )
    settings.ANGEE_CHANNEL_BACKEND_CLASSES = {
        **settings.ANGEE_CHANNEL_BACKEND_CLASSES,
        "manual": "angee.integrate.tests.test_integrate_live.MissingBackend",
    }
    _live_channel("fake-live-after-broken")

    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 1}
    assert "manual" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_ensure_bridge_sessions_does_not_write_a_settled_live_row(
    capture_tasks: Sent, live_tables: Any,
) -> None:
    """A healthy settled tick dispatches without publishing a no-op row edit."""

    from angee.integrate import tasks as tasks_module

    channel = _live_channel("fake-live-settled")
    channel.refresh_from_db()
    settled_at = channel.updated_at

    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 1}

    channel.refresh_from_db()
    assert channel.updated_at == settled_at


@pytest.mark.django_db(transaction=True)
def test_native_session_crash_is_visible_and_retried(
    capture_tasks: Sent, live_tables: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reaped child crash preserves account health and the next beat can recover."""

    from angee.integrate import session_runner
    from angee.integrate import tasks as tasks_module
    from angee.integrate.session_process import SessionProcessError

    channel = _live_channel("fake-live-native-crash")
    monkeypatch.setattr(FakeLiveChannelBackend, "session_isolation", "process")
    monkeypatch.setattr(session_runner, "task_locks_are_cross_process", lambda: True)

    def crash(_host: Any) -> Any:
        assert task_lock_is_held(channel.live_session_host_lock_key())
        assert not task_lock_is_held(channel.sync_lock_key())
        raise SessionProcessError(2)

    monkeypatch.setattr(session_runner.BridgeSessionProcess, "run", crash)
    assert tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk) == {
        "ok": False,
        "process_error": True,
        "exitcode": 2,
    }
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.OK
    assert channel.lifecycle == channel.Lifecycle.CONNECTED
    assert channel.subscription_state["desired"] == channel.LiveState.LIVE
    assert channel.sync_stage == channel.SyncStage.FAILED
    assert channel.sync_error == "Live session process exited with code 2."
    assert channel.live_retry_at is not None
    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}
    assert tasks_module.ensure_bridge_sessions(_after_live_retry(channel)) == {"ok": True, "dispatched": 1}
    assert len(capture_tasks) == 1


@pytest.mark.django_db(transaction=True)
def test_process_session_rejects_local_lock_backend(live_tables: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A process-local lock cannot protect a native store across child processes."""

    from angee.integrate import session_runner
    from angee.integrate import tasks as tasks_module

    channel = _live_channel("fake-live-local-lock")
    monkeypatch.setattr(FakeLiveChannelBackend, "session_isolation", "process")
    monkeypatch.setattr(session_runner, "task_locks_are_cross_process", lambda: False)
    with pytest.raises(ImproperlyConfigured, match="cross-process task locks"):
        tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)


@pytest.mark.django_db(transaction=True)
def test_session_host_deduplicates_startup(live_tables: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A starting host prevents a second parent and extra reconciler dispatches."""

    from angee.base.locks import task_lock
    from angee.integrate import session_runner
    from angee.integrate import tasks as tasks_module

    channel = _live_channel("fake-live-hosted")
    monkeypatch.setattr(FakeLiveChannelBackend, "session_isolation", "process")
    monkeypatch.setattr(session_runner, "task_locks_are_cross_process", lambda: True)
    monkeypatch.setattr(tasks_module, "task_locks_are_cross_process", lambda: True)
    with task_lock(channel.live_session_host_lock_key()) as acquired:
        assert acquired
        assert (
            tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)["reason"] == "session-already-hosted"
        )
        assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}


@pytest.mark.django_db(transaction=True)
def test_queued_session_revalidates_terminal_health(live_tables: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An already queued task must not reopen a session after a terminal outcome."""

    from angee.integrate import tasks as tasks_module

    channel = _live_channel("fake-live-stale-start")
    with system_context(reason="fixtures.load"):
        channel.record_sync_error(RuntimeError("terminal"), now=timezone.now())
    monkeypatch.setattr(
        FakeLiveChannelBackend, "session_class_resolved", lambda _: pytest.fail("opened terminal session")
    )
    assert tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)["reason"] == "runtime-error"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("desired", "error", "status"),
    [
        (Channel.LiveState.LIVE, ConnectionError("dropped"), IntegrationRuntimeStatus.OK),
        (Channel.LiveState.LIVE, RuntimeError("terminal"), IntegrationRuntimeStatus.ERROR),
        (Channel.LiveState.STOPPED, ConnectionError("dropped"), IntegrationRuntimeStatus.ERROR),
    ],
    ids=["live-transient", "live-permanent", "stopped-transient"],
)
def test_a_failed_sync_latches_health_unless_a_live_bridge_failed_transiently(
    live_tables: Any, desired: str, error: Exception, status: IntegrationRuntimeStatus,
) -> None:
    """``record_sync_error`` shows every failure; a live-desired bridge's transient one spares health.

    That failure is the live session runner's to classify
    (``Bridge.record_live_session_failure``), which defers a restart a latched
    ``runtime_status`` would forbid. A permanent failure, or any failure of a
    bridge that is not live-desired, latches as the scheduler's sync always has.
    """

    channel = _live_channel(f"fake-live-sync-error-{desired}-{type(error).__name__}")
    with system_context(reason="fixtures.load"):
        channel.merge_subscription_state(desired=desired)
        channel.record_sync_error(error, now=timezone.now())
    channel.refresh_from_db()
    assert channel.sync_stage == channel.SyncStage.FAILED
    assert channel.sync_error == "Integration operation failed."
    assert channel.runtime_status == status


@pytest.mark.django_db(transaction=True)
def test_pairing_clears_a_previous_runs_sync_failure(live_tables: Any) -> None:
    """A live session that reaches PAIRED drops a stale poll failure but keeps pairing."""

    channel = _live_channel("fake-live-clears-failure")
    with system_context(reason="fixtures.load"):
        channel.record_sync_error(
            ConnectionError("Connection to Telegram failed 5 time(s)"),
            now=timezone.now(),
        )
    channel.refresh_from_db()
    assert channel.sync_error == "Integration operation failed."
    assert channel.sync_stage == channel.SyncStage.FAILED
    assert "error" in channel.sync_progress

    class PairingSession(FakeLiveSession):
        """Fake vendor thread that signs in immediately and then disconnects."""

        def _connect(self) -> None:
            self.events.put(("paired", "account-1"))
            self.events.put(("disconnected", None))
            self._stopping.wait(timeout=1)

        def _shutdown(self, connection: threading.Thread) -> bool:
            connection.join(timeout=0.5)
            return not connection.is_alive()

    session = PairingSession(
        channel,
        stop_event=threading.Event(),
    )
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        outcome = session.run()

    assert outcome is PairingState.PAIRED
    with system_context(reason="fixtures.load"):
        fresh = type(channel).objects.get(pk=channel.pk)
    assert fresh.sync_error == ""
    assert fresh.sync_stage == fresh.SyncStage.IDLE
    assert "error" not in fresh.sync_progress
    assert fresh.sync_progress["details"]["pairing"]["state"] == PairingState.PAIRED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("shutdown_raises", [False, True])
def test_stalled_native_shutdown_exits_before_releasing_locks(
    live_tables: Any,
    monkeypatch: pytest.MonkeyPatch,
    shutdown_raises: bool,
) -> None:
    """The child process exit hook runs while account/store ownership is retained."""

    from angee.integrate.session_runner import run_bridge_session_job

    channel = _live_channel("fake-live-stalled-shutdown")
    closed: list[str] = []
    shutdown_started: list[bool] = []

    class ForcedExit(BaseException):
        pass

    class StalledSession(FakeLiveSession):
        def _build_client(self, store: Path) -> Any:
            self._account_locks.callback(lambda: closed.append("account"))
            return object()

        def _connect(self) -> None:
            self.events.put(("disconnected", None))

        def _shutdown(self, connection: threading.Thread) -> bool:
            assert shutdown_started == [True]
            if shutdown_raises:
                raise RuntimeError("native stop failed")
            return False

    def exit_child() -> Any:
        assert task_lock_is_held(channel.sync_lock_key())
        assert closed == []
        raise ForcedExit()

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", StalledSession)
    with pytest.raises(ForcedExit):
        run_bridge_session_job(
            channel._meta.label_lower,
            channel.pk,
            stop_event=threading.Event(),
            in_child=True,
            on_shutdown=lambda: shutdown_started.append(True),
            on_stalled_shutdown=exit_child,
        )
    assert closed == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stopped", [False, True])
def test_native_crash_report_preserves_terminal_or_stopped_row(live_tables: Any, stopped: bool) -> None:
    """A late parent observation does not replace account errors or operator intent."""

    from angee.integrate.session_process import SessionProcessError

    channel = _live_channel("fake-live-late-crash-report")
    with system_context(reason="fixtures.load"):
        if stopped:
            channel.stop_live()
        else:
            channel.record_sync_error(RuntimeError("terminal"), now=timezone.now())
    channel.refresh_from_db()
    previous = channel.sync_progress.copy()
    with channel.sync_lock() as acquired:
        assert acquired
        channel.record_live_session_failure(SessionProcessError(2), now=timezone.now())
    channel.refresh_from_db()
    assert channel.sync_progress == previous
    assert channel.live_retry_at is None


@pytest.mark.django_db(transaction=True)
def test_reconciler_warns_about_crashed_startup(
    capture_tasks: Sent,
    live_tables: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A DISCOVERING row without a session is as stale as a SYNCING row."""

    from angee.integrate import tasks as tasks_module

    channel = _live_channel("fake-live-crashed-startup")
    with system_context(reason="fixtures.load"):
        channel.sync_stage = channel.SyncStage.DISCOVERING
        channel.save(update_fields=["sync_stage"])
    monkeypatch.setattr(tasks_module, "task_locks_are_cross_process", lambda: True)
    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 1}
    assert "active stage with no running session" in caplog.text


def test_transport_only_live_session_reports_through_its_bridge() -> None:
    """Transport setup and reporting need only the bridge's progress verb, no model state."""

    reports: list[tuple[str, Any]] = []
    bridge = SimpleNamespace(
        live_impl=SimpleNamespace(state_identity_key="own_id"),
        subscription_state={},
        SyncStage=Bridge.SyncStage,
        report_progress=lambda stage, *, details: reports.append((stage, details)),
    )
    session = LiveSession(bridge, stop_event=threading.Event())
    session._report(PairingState.STARTING)
    assert reports == [(Bridge.SyncStage.DISCOVERING, {"pairing": {"state": PairingState.STARTING}})]


class _FailingSession(FakeLiveSession):
    """Fake vendor thread that reports one producer failure and disconnects."""

    failure: ClassVar[Exception] = ConnectionError("Connection to Telegram failed 5 time(s)")

    def _connect(self) -> None:
        self.events.put(("error", self.failure))
        self.events.put(("disconnected", None))


@pytest.mark.django_db(transaction=True)
def test_transient_session_failure_defers_restart_with_doubling_backoff(
    capture_tasks: Sent, live_tables: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dropped connection is shown and retried later instead of latching runtime health."""

    from angee.integrate import tasks as tasks_module

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", _FailingSession)
    channel = _live_channel("fake-live-transient-failure")

    delays = []
    for attempt in (1, 2, 3):
        before = timezone.now()
        result = tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)
        assert result["session_error"] is True
        channel.refresh_from_db()
        assert channel.runtime_status == IntegrationRuntimeStatus.OK
        assert channel.sync_stage == channel.SyncStage.FAILED
        assert channel.sync_error == "Integration operation failed."
        assert channel.live_retry_attempts == attempt
        assert channel.subscription_state["desired"] == channel.LiveState.LIVE
        delays.append(channel.live_retry_at - before)
        assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}
        assert tasks_module.ensure_bridge_sessions(_after_live_retry(channel)) == {"ok": True, "dispatched": 1}
    assert [round(delay / timedelta(minutes=1)) for delay in delays] == [1, 2, 4]
    assert len(capture_tasks) == 3


@pytest.mark.django_db(transaction=True)
def test_transient_session_failure_honours_retry_after(live_tables: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A vendor horizon lengthens the backoff; the safe message reaches the operator."""

    from angee.integrate import tasks as tasks_module
    from angee.integrate.errors import IntegrationError

    class ThrottledSession(_FailingSession):
        failure = IntegrationError("The vendor asked to wait.", retry_after=timedelta(minutes=30))

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", ThrottledSession)
    channel = _live_channel("fake-live-throttled")
    before = timezone.now()
    tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.OK
    assert channel.sync_error == "The vendor asked to wait."
    assert channel.live_retry_at - before >= timedelta(minutes=30)


@pytest.mark.django_db(transaction=True)
def test_permanent_session_failure_still_latches_runtime_health(
    capture_tasks: Sent, live_tables: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-transient outcome stays a known-broken handshake until the operator repairs it."""

    from angee.integrate import tasks as tasks_module
    from angee.integrate.errors import IntegrationError

    class RefusedSession(_FailingSession):
        failure = IntegrationError("The vendor refused this client.")

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", RefusedSession)
    channel = _live_channel("fake-live-refused")
    tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.ERROR
    assert channel.sync_error == "The vendor refused this client."
    assert channel.live_retry_at is None
    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}


@pytest.mark.django_db(transaction=True)
def test_transient_exception_from_session_run_is_deferred(live_tables: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A connection that ends without a producer event is retried, not raised from the task."""

    from angee.integrate import tasks as tasks_module

    class EndedSession(FakeLiveSession):
        def run(self) -> Any:
            self.store_released = True
            raise ConnectionError("Fake Live connection ended unexpectedly.")

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", EndedSession)
    channel = _live_channel("fake-live-ended")
    result = tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)
    assert result["session_error"] is True
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.OK
    assert channel.sync_stage == channel.SyncStage.FAILED
    assert channel.live_retry_at is not None


@pytest.mark.django_db(transaction=True)
def test_pairing_ends_a_transient_failure_streak(live_tables: Any) -> None:
    """Reaching PAIRED proves the failure untrue: deferral and attempts reset."""

    channel = _live_channel("fake-live-streak-reset")
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        channel.record_live_session_failure(ConnectionError("dropped"), now=timezone.now())
        channel.record_live_session_failure(ConnectionError("dropped"), now=timezone.now())
    channel.refresh_from_db()
    assert channel.live_retry_attempts == 2

    class PairingSession(FakeLiveSession):
        def _connect(self) -> None:
            self.events.put(("paired", "account-1"))
            self.events.put(("disconnected", None))
            self._stopping.wait(timeout=1)

        def _shutdown(self, connection: threading.Thread) -> bool:
            connection.join(timeout=0.5)
            return not connection.is_alive()

    session = PairingSession(channel, stop_event=threading.Event())
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        assert session.run() is PairingState.PAIRED
    with system_context(reason="fixtures.load"):
        fresh = type(channel).objects.get(pk=channel.pk)
    assert fresh.live_retry_at is None
    assert fresh.live_retry_attempts == 0
    assert fresh.sync_error == ""


@pytest.mark.django_db(transaction=True)
def test_a_non_transient_exception_from_the_session_latches_like_a_reported_one(
    capture_tasks: Sent, live_tables: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One policy owner: a raised broken setup latches instead of looping every tick."""

    from angee.integrate import tasks as tasks_module

    class BrokenSetupSession(FakeLiveSession):
        def run(self) -> Any:
            self.store_released = True
            raise FileNotFoundError(2, "No such file or directory", "signal-cli")

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", BrokenSetupSession)
    channel = _live_channel("fake-live-broken-setup")
    assert tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)["session_error"] is True
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.ERROR
    assert channel.sync_stage == channel.SyncStage.FAILED
    assert channel.live_retry_at is None
    assert tasks_module.ensure_bridge_sessions() == {"ok": True, "dispatched": 0}


@pytest.mark.django_db(transaction=True)
def test_a_failure_processing_a_received_event_restarts_instead_of_latching(
    capture_tasks: Sent, live_tables: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local work on a delivered event is no broken handshake: the session is retried, never parked."""

    from angee.integrate import tasks as tasks_module

    class PoisonedSession(FakeLiveSession):
        def _connect(self) -> None:
            self.events.put(("paired", "account-1"))
            self.events.put(("item", 1))
            self._stopping.wait(timeout=1)
            self.events.put(("disconnected", None))

        def _shutdown(self, connection: threading.Thread) -> bool:
            connection.join(timeout=2)
            return not connection.is_alive()

        def _handle(self, kind: str, payload: Any) -> bool:
            raise RuntimeError("landing one item failed")

    monkeypatch.setattr(FakeLiveChannelBackend, "session_class", PoisonedSession)
    channel = _live_channel("fake-live-poisoned-event")
    result = tasks_module.run_bridge_session(channel._meta.label_lower, channel.pk)
    assert result["session_error"] is True
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.OK
    assert channel.sync_stage == channel.SyncStage.FAILED
    assert channel.sync_error == "The live session could not process a received 'item' event."
    assert channel.live_retry_attempts == 1
    assert tasks_module.ensure_bridge_sessions(_after_live_retry(channel)) == {"ok": True, "dispatched": 1}


@pytest.mark.django_db(transaction=True)
def test_a_transient_failure_drops_the_dead_sessions_pairing_report(live_tables: Any) -> None:
    """A QR shown by the session that just failed is never projected during the deferral."""

    channel = _live_channel("fake-live-dead-qr")
    with system_context(reason="fixtures.load"):
        channel.sync_progress = {
            "stage": "discovering",
            "details": {"pairing": {"state": PairingState.AWAITING_SCAN, "qr": "data:image/png;base64,dead"}},
        }
        channel.save(update_fields=["sync_progress", "updated_at"])
    assert channel.live_impl.pairing().state is PairingState.AWAITING_SCAN
    with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
        assert acquired
        channel.record_live_session_failure(ConnectionError("dropped"), now=timezone.now())
    channel.refresh_from_db()
    assert "pairing" not in channel.sync_progress.get("details", {})
    # The seeded ``stage`` copy predates ``sync_stage`` owning the stage alone; the failure marker drops it.
    assert "stage" not in channel.sync_progress
    assert channel.live_impl.pairing().state is PairingState.STARTING
    assert channel.live_impl.pairing().qr == ""


@pytest.mark.django_db(transaction=True)
def test_operator_start_and_repair_end_a_retry_streak(capture_tasks: Sent, live_tables: Any) -> None:
    """An explicit start is never deferred and restarts the backoff; so does the generic connect."""

    channel = _live_channel("fake-live-operator-start")

    def fail_twice() -> None:
        with system_context(reason="fixtures.load"), channel.sync_lock() as acquired:
            assert acquired
            channel.record_live_session_failure(ConnectionError("dropped"), now=timezone.now())
            channel.record_live_session_failure(ConnectionError("dropped"), now=timezone.now())
        channel.refresh_from_db()
        assert channel.live_retry_attempts == 2 and channel.live_retry_at is not None

    fail_twice()
    channel.resume_pairing()
    channel.refresh_from_db()
    assert len(capture_tasks) == 1
    assert channel.live_retry_at is None and channel.live_retry_attempts == 0

    fail_twice()
    with system_context(reason="fixtures.load"):
        channel.set_lifecycle(channel.Lifecycle.PAUSED)
        channel.set_lifecycle(channel.Lifecycle.CONNECTED)
    channel.refresh_from_db()
    assert channel.live_retry_at is None and channel.live_retry_attempts == 0


@pytest.mark.django_db(transaction=True)
def test_clearing_a_clean_rows_failure_writes_nothing(live_tables: Any) -> None:
    """A healthy re-pair leaves the change feed quiet."""

    channel = _live_channel("fake-live-clean-repair")
    channel.refresh_from_db()
    settled_at = channel.updated_at
    channel.clear_sync_error()
    channel.refresh_from_db()
    assert channel.updated_at == settled_at


@pytest.mark.django_db(transaction=True)
def test_a_child_ended_by_its_stopping_host_is_not_a_failure(
    live_tables: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker shutdown's SIGTERM leaves health, the sync axis and the retry clock alone."""

    from angee.integrate import session_runner
    from angee.integrate.session_process import SessionProcessError

    channel = _live_channel("fake-live-host-stop")
    monkeypatch.setattr(FakeLiveChannelBackend, "session_isolation", "process")
    monkeypatch.setattr(session_runner, "task_locks_are_cross_process", lambda: True)
    stop_event = threading.Event()

    def terminated(_host: Any) -> Any:
        stop_event.set()
        raise SessionProcessError(-15)

    monkeypatch.setattr(session_runner.BridgeSessionProcess, "run", terminated)
    result = session_runner.run_bridge_session_job(channel._meta.label_lower, channel.pk, stop_event=stop_event)
    assert result == {"ok": True, "skipped": True, "reason": "host-stopping"}
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.OK
    assert channel.sync_error == "" and channel.live_retry_at is None
