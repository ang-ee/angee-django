"""Generic provenance runs as a native Django app without Angee or REBAC models."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "operation",
    [
        "explicit-source",
        "separate-history",
        "bound-history",
        "failed-bulk",
        "protected-delete",
        "post-save-update",
        "batched-update",
    ],
)
def test_native_capture_preserves_history_without_host_imports(tmp_path: Path, operation: str) -> None:
    _capture_database_owner_contract(tmp_path, operation)


def test_angee_retained_references_follow_history_when_capture_is_disabled(tmp_path: Path) -> None:
    """Angee's merge contract reads retained versions from history storage."""

    _capture_database_owner_contract(tmp_path, "retained-reference", angee_adapter=True)


def _capture_database_owner_contract(tmp_path: Path, operation: str, *, angee_adapter: bool = False) -> None:
    package = tmp_path / "native_capture"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "models.py").write_text("""
from django.db import models
from angee.provenance.context import ChangesetRequired
from angee.provenance.history import HistoryMixin, ModelHistory

class Changeset(models.Model):
    actor_ref = models.TextField(blank=True)
    change_reason = models.TextField(blank=True)
    touched = models.JSONField(default=list)
    counts = models.JSONField(default=dict)
    occurred_at = models.DateTimeField()
    required_context_error = ChangesetRequired

    @classmethod
    def ambient_attribution(cls):
        return "", ""

    @classmethod
    def context_required(cls):
        return True

    def history_user(self):
        return None

    def close(self, outcome):
        pass

class Container(models.Model):
    pass

class CaptureDetails(models.Model):
    capture_note = models.TextField(blank=True)

    class Meta:
        abstract = True

class Row(HistoryMixin):
    value = models.CharField(max_length=40, unique=True)
    container = models.ForeignKey(Container, null=True, on_delete=models.CASCADE)
    history = ModelHistory(inherit=True, use_base_model_db=False, bases=(CaptureDetails,))

class RetainedRow(models.Model):
    row = models.ForeignKey(Row, on_delete=models.PROTECT)
""")
    if angee_adapter:
        models_path = package / "models.py"
        models_path.write_text(
            models_path.read_text()
            .replace(
                "from angee.provenance.history import HistoryMixin, ModelHistory",
                "from angee.provenance.contrib.angee.history import HistoryMixin, ModelHistory",
            )
            .replace("use_base_model_db=False", "use_base_model_db=True")
        )
    script = """
import os
import sqlite3
import sys
from contextlib import nullcontext
from unittest.mock import patch
os.environ.pop("DJANGO_SETTINGS_MODULE", None)
from django.conf import settings

settings.configure(
    INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth", "simple_history",
                    *(["rebac", "angee.base"] if sys.argv[2] == "angee" else []), "native_capture"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    ANGEE_CHANGESET_MODEL="native_capture.Changeset",
    SECRET_KEY="native-capture-test",
    USE_TZ=True,
)
import django
django.setup()
from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, connection
from django.db.models.deletion import ProtectedError
from django.db.models.functions import Lower
from django.db.models.signals import post_save
from django.test.utils import CaptureQueriesContext
from angee.provenance.context import changeset
from native_capture.models import Changeset, Container, RetainedRow, Row

system_scope = nullcontext()
if sys.argv[2] == "native":
    assert "angee.base.models" not in sys.modules
    assert "angee.autoconfig" not in sys.modules
    assert "angee.provenance.models" not in sys.modules
    assert not any(name == "rebac" or name.startswith("rebac.") for name in sys.modules)
else:
    from rebac import system_context
    from angee.provenance.contrib.angee.history import HistoryMixin as AngeeHistoryMixin
    assert issubclass(Row, AngeeHistoryMixin)
    # These are explicit system-owned retention operations in the Angee host.
    system_scope = system_context(reason="test retained-reference history routing")
adapter_tables = ()
if sys.argv[2] == "angee":
    from rebac.models import PermissionAuditEvent
    adapter_tables = (PermissionAuditEvent,)
with connection.schema_editor() as editor:
    for model in (ContentType, Permission, Group, User, Changeset, Container, Row, RetainedRow,
                  Row.history.model, *adapter_tables):
        editor.create_model(model)

with system_scope, changeset(fresh=True):
    if sys.argv[1] == "post-save-update":
        row = Row.objects.create(value="A")

        def receiver(sender, instance, **kwargs):
            Row.objects.filter(pk=instance.pk).update(value="from receiver")

        post_save.connect(receiver, sender=Row, weak=False)
        try:
            row.value = "B"
            row.save()
        finally:
            post_save.disconnect(receiver, sender=Row)
        row.refresh_from_db()
        assert row.value == "from receiver"
        assert list(row.history.order_by("history_id").values_list("value", flat=True)) == [
            "A", "B", "from receiver",
        ]
    elif sys.argv[1] == "batched-update":
        Row.objects.bulk_create([Row(value=f"ROW {index}") for index in range(70)])
        limit = connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 64)
        try:
            with patch.object(type(connection.features), "max_query_params", 64):
                with CaptureQueriesContext(connection) as queries:
                    assert Row.objects.update(value=Lower("value")) == 70
        finally:
            connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
        table = connection.ops.quote_name(Row._meta.db_table)
        assert len([query for query in queries if query["sql"].startswith(f"UPDATE {table} SET ")]) == 2
        expected = {f"row {index}" for index in range(70)}
        assert set(Row.objects.values_list("value", flat=True)) == expected
        assert set(Row.history.filter(history_type="~").values_list("value", flat=True)) == expected
        assert Row.history.count() == 140
    elif sys.argv[1] in {"failed-bulk", "protected-delete"}:
        row = Row.objects.create(value="retained")
        RetainedRow.objects.create(row=row)
        before = Changeset.objects.count()
        assert connection.get_autocommit()
        with changeset(fresh=True):
            try:
                if sys.argv[1] == "failed-bulk":
                    Row.objects.bulk_create([Row(value="retained")])
                else:
                    row.delete()
            except (IntegrityError, ProtectedError):
                pass
            else:
                raise AssertionError("The captured write must fail.")
        assert Changeset.objects.count() == before
        assert Row.objects.get(pk=row.pk).value == "retained"
        assert Row.history.filter(id=row.pk).count() == 1
    elif sys.argv[1] == "explicit-source":
        row = Row(value="explicit source")
        row.save(using="default")
        assert row._state.db == "default"
        snapshot = Row.history.get(id=row.pk)
        assert snapshot.value == "explicit source"
        assert snapshot.changeset_id is not None
        assert snapshot.capture_note == ""
        Row.objects.filter(pk=row.pk).update(value="captured update")
        assert Row.history.filter(id=row.pk).count() == 2
    elif sys.argv[1] == "retained-reference":
        from angee.base.models.merge_references import ForeignKeyReference, MergePolicy

        container = Container.objects.create()
        row = Row.objects.create(container=container, value="retained pointer")
        row.delete()
        reference = ForeignKeyReference(Row, MergePolicy.MOVE, Row._meta.get_field("container"))
        assert not Row.objects.exists()
        assert Row.history.filter(container_id=container.pk).exists()
        assert reference.retains(container)
        settings.SIMPLE_HISTORY_ENABLED = False
        assert reference.retains(container)
    else:
        row = Row(value="independent source")
        row.save()
        before = Row.history.count()
        if sys.argv[1] == "bound-history":
            snapshots = Row.history.db_manager("default").bulk_history_create([row], update=True)
        else:
            snapshots = Row.history.bulk_history_create([row], update=True)
        assert len(snapshots) == 1
        assert snapshots[0]._state.db == "default"
        assert snapshots[0].value == "independent source"
        assert snapshots[0].history_type == "~"
        assert Row.history.count() == before + 1
"""
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join((str(root), str(root / "src"), str(tmp_path)))}
    result = subprocess.run(
        [sys.executable, "-c", script, operation, "angee" if angee_adapter else "native"],
        cwd=root,
        env=environment,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
