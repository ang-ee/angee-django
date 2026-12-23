"""Native mailer settings and emitted MIME tree fixtures."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.mail.backends.base import BaseEmailBackend
from django.db import DatabaseError, connection
from django.template.defaultfilters import pprint
from django.test.utils import CaptureQueriesContext
from django.views.debug import ExceptionReporter
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.base.changes import mute_changes
from angee.iam.testing import create_user
from angee.provenance.context import changeset_model

MAILERS = {
    "default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"},
    "transport": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"},
    "smtp": {"BACKEND": "django.core.mail.backends.smtp.EmailBackend", "OPTIONS": {"host": "localhost"}},
}
"""The test mailer is the transport and delivers; the SMTP one is only asked for the envelope it would send."""
LOCMEM = MAILERS["default"]
SENDER = "Angee <noreply@example.test>"

NO_TRANSPORT = {"default": LOCMEM}
"""Delivery not configured: no transport mailer is stated."""


@pytest.fixture
def part_tree(db: None) -> tuple[Any, dict[str, Any]]:
    """Persist mixed, alternative, related and forwarded MIME branches."""

    del db
    message_model = apps.get_model("messaging", "Message")
    part_model = apps.get_model("messaging", "Part")
    fragment_model = apps.get_model("messaging", "Fragment")
    from angee.messaging.models import Part
    from angee.parties.models import Handle

    with system_context(reason="fixtures.load"), mute_changes():
        thread = apps.get_model("messaging", "Thread").objects.create()
        message = message_model.objects.create(thread=thread, platform=Handle.Platform.EMAIL)
        parts: dict[str, Any] = {}
        for name, parent_part, position, media, text in (
            ("mixed", None, 0, "multipart/mixed", None),
            ("alternative", "mixed", 0, "multipart/alternative", None),
            ("plain", "alternative", 0, "text/plain", "Plain body"),
            ("related", "alternative", 1, "multipart/related", None),
            ("html", "related", 0, "text/html", "<p>HTML body</p>"),
            ("image", "related", 1, "image/png", None),
            ("forwarded", "alternative", 2, "message/rfc822", None),
            ("forwarded_plain", "forwarded", 0, "text/plain", "Forwarded body"),
            ("empty_plain", "mixed", 1, "text/plain", "  "),
            ("attachment", "mixed", 2, "application/pdf", None),
            ("delivery", None, 1, "message/delivery-status", None),
            ("header", "delivery", 0, "text/plain", "Delivery detail"),
        ):
            parts[name] = part_model.objects.create(
                message=message,
                parent_part=parts[parent_part] if parent_part is not None else None,
                position=position,
                type=media,
                role=Part.PartRole.HEADER if name == "header" else Part.PartRole.BODY,
                disposition=Part.Disposition.ATTACHMENT if name == "attachment" else Part.Disposition.INLINE,
                fragment=fragment_model.objects.upsert(text=text) if text is not None else None,
            )
    return message, parts

def install_system_channel() -> Any:
    """Load the shipped vendor and system channel in dependency order."""
    resource_model = apps.get_model("resources", "Resource")
    vendor_model = apps.get_model("integrate", "Vendor")
    channel_model = apps.get_model("messaging", "Channel")
    with system_context(reason="tests.messaging.system_mail.install"):
        resource_model.objects.load_xref("messaging.email", model=vendor_model)
        return resource_model.objects.load_xref("messaging.system_channel", model=channel_model)


@contextmanager
def refused_composition(
    expected: type[Exception] = ValidationError, *, key: str | None = None, code: str | None = None,
) -> Generator[pytest.ExceptionInfo[Any]]:
    """Expect the call inside to be refused having written nothing, judged by what it executed.

    A write the refusal's rollback undoes leaves no row behind, so the statements
    the call ran are read instead: none may insert, update or delete anything but
    a permission audit row, and none may touch a changeset. ``key`` and ``code``
    name the refusal of a ``ValidationError``.
    """

    audit, changesets = "rebac_permissionauditevent", changeset_model()._meta.db_table
    with CaptureQueriesContext(connection) as queries:
        with pytest.raises(expected) as refused:
            yield refused
    writes = [
        query["sql"] for query in queries
        if changesets in query["sql"]
        or (query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) and audit not in query["sql"])
    ]
    assert writes == []
    if key is not None:
        assert isinstance(refused.value, ValidationError)
        assert key in refused.value.error_dict, refused.value
        if code is not None:
            assert refused.value.error_dict[key][0].code == code


def attachment_drive(tmp_path: Path, *, owner: Any) -> Any:
    """Create the default storage drive used by attachment tests."""

    backend_model = apps.get_model("storage", "Backend")
    mime_model = apps.get_model("storage", "MimeType")
    drive_model = apps.get_model("storage", "Drive")
    backend = backend_model._base_manager.create(
        slug="local",
        label="Local",
        backend_class="local",
        backend_config={"root": str(tmp_path), "base_url": "/media/"},
    )
    mime_model._base_manager.get_or_create(
        mime_type="text/plain",
        defaults={"category": "text", "label": "Text"},
    )
    mime_model._base_manager.get_or_create(
        mime_type="application/octet-stream",
        defaults={"category": "other", "label": "Binary file"},
    )
    return drive_model._base_manager.create(
        backend=backend,
        slug="assets",
        name="Assets",
        prefix="assets",
        created_by=owner,
    )


UNNAMED = "A recipient of this message no longer names the address it was written for."


def reported_secret(
    error: BaseException, *, below: str | None = None, needle: str = "SECRET-7f3a",
) -> list[tuple[str, str]]:
    """Each ``(function, variable)`` of an error report that shows ``needle``, as Django's reporter renders it.

    With ``below``, only the frames from that function's down.
    """

    frames = ExceptionReporter(None, type(error), error, error.__traceback__).get_traceback_frames()
    if below is not None:
        functions = [frame["function"] for frame in frames]
        assert below in functions
        frames = frames[functions.index(below):]
    return sorted({
        (frame["function"], name) for frame in frames for name, value in frame["vars"]
        if needle in pprint(value)
    })


@contextmanager
def fail_matching_statement(statement: Callable[[str, Any], bool]) -> Generator[None]:
    """Fail each statement ``statement`` matches with a database error, before the database runs it."""

    def execute(run: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if statement(sql, params):
            raise DatabaseError("The statement failed.")
        return run(sql, params, many, context)

    with connection.execute_wrapper(execute):
        yield


def message_insert_statement(sql: str, params: Any) -> bool:
    table = apps.get_model("messaging", "Message")._meta.db_table
    return sql.startswith(f'INSERT INTO "{table}" ')


class FailingTransport(BaseEmailBackend):
    """A transport that fails each send with the failure its options name."""

    def __init__(self, *, failure: BaseException, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.failure = failure

    def send_messages(self, email_messages: Any) -> int:
        raise self.failure


def delivery_messages(caplog: Any) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "angee.messaging.delivery"]


def exception_chain(error: BaseException | None) -> list[BaseException]:
    """``error`` and every exception chained to it, suppressed context included."""

    chain: list[BaseException] = []
    while error is not None:
        chain.append(error)
        error = error.__cause__ or error.__context__
    return chain


@pytest.fixture
def sourced(db: None) -> dict[str, Any]:
    """A task owner, a task reader who also reads the conversation, and the conversation."""

    del db
    project_model = apps.get_model("projects", "Project")
    task_model = apps.get_model("projects", "Task")
    thread_model = apps.get_model("messaging", "Thread")
    owner, reader, outsider = (create_user(name) for name in ("source-owner", "source-reader", "source-outsider"))
    with actor_context(owner):
        project = project_model.objects.create(title="Sourced")
        task = task_model.objects.create(project=project, title="Captured")
        project.grant_record_access("viewer", reader)
    with system_context(reason="test.source_threads.seed"):
        thread = thread_model.objects.create()
    # A thread reads its record relations through its attachments, so writing a
    # source edge also takes write on the thread: the owner edits it, the others read.
    write_relationships([
        RelationshipTuple(to_object_ref(thread), relation, to_subject_ref(actor))
        for actor, relation in ((owner, "editor"), (reader, "viewer"), (outsider, "viewer"))
    ])
    return {"owner": owner, "reader": reader, "outsider": outsider, "task": task, "thread": thread}
