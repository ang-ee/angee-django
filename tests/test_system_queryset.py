"""Tests for system-owned query elevation and row locking."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from django.core.exceptions import FieldError
from django.db import connection, models, transaction
from django.db.models import OuterRef
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rebac import MissingActorError, SubjectRef, actor_context, system_context
from rebac.managers import TrackedQuerySet

from angee.base.managers import AngeeManager, AngeeUnscopedManager
from angee.base.models.base import AngeeModel
from angee.base.permissions import reader_queryset, relation_read_queryset, require_rebac_queryset
from angee.base.querysets import AngeeQuerySet, AngeeUnscopedQuerySet, by_key, row_lock_paths, row_lock_queryset
from tests.conftest import Drive, File, Integration
from tests.mtidemo.models import MtiChild
from tests.tables import model_tables

POSTGRESQL_ONLY = pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="PostgreSQL-only: SQLite does not emit SELECT ... FOR UPDATE.",
)
SQLITE_ONLY = pytest.mark.skipif(
    connection.vendor != "sqlite",
    reason="SQLite-only: pins the supported no-row-lock floor.",
)


class SystemQueryThing(AngeeModel):
    """Concrete Angee model used to exercise the system queryset owner."""

    name = models.CharField(max_length=32)

    class Meta:
        """Django model options for the test model."""

        app_label = "tests"


class GuardedSystemQuerySet(AngeeQuerySet["GuardedSystemQueryThing"]):
    """Test-local queryset whose write rule must survive system elevation."""

    def update(self, **kwargs: object) -> int:
        """Reject the guarded field through every supported queryset ingress."""

        if "name" in kwargs:
            raise TypeError("name is guarded")
        return super().update(**kwargs)


class GuardedSystemManager(AngeeManager.from_queryset(GuardedSystemQuerySet)):  # type: ignore[misc]
    """Keep a manager-owned base predicate on elevated querysets."""

    def get_queryset(self) -> GuardedSystemQuerySet:
        """Expose only manager-selected rows without changing their queryset type."""

        return super().get_queryset().filter(selected=True)


class GuardedSystemQueryThing(AngeeModel):
    """Concrete model proving system paths preserve domain queryset ownership."""

    name = models.CharField(max_length=32)
    selected = models.BooleanField(default=True)

    objects = GuardedSystemManager()

    class Meta:
        """Django model options for the test model."""

        app_label = "tests"


@pytest.mark.parametrize("model", [Drive, File, Integration])
def test_locking_base_managers_preserve_unscoped_reads_and_default_owners(model: type[models.Model]) -> None:
    """Native base managers expose backend-gated locks without replacing actor managers."""

    manager = model._base_manager
    assert model._default_manager is model.objects
    assert callable(manager.lock_if_supported)
    queryset = manager.db_manager("default").lock_if_supported(of=("self",))
    assert queryset.model is model
    assert queryset._db == "default"
    assert queryset.query.select_for_update is True
    assert queryset.query.select_for_update_of == ("self",)
    assert isinstance(manager, AngeeUnscopedManager)
    assert isinstance(queryset, AngeeUnscopedQuerySet)


@pytest.mark.parametrize("queryset_class", [AngeeQuerySet, AngeeUnscopedQuerySet])
def test_lock_preserves_queryset_policy_and_declares_native_write_intent(queryset_class: Any) -> None:
    """Lock intent preserves the queryset and hints without mutating the original."""

    instance = SystemQueryThing(name="pending")
    original = queryset_class(model=SystemQueryThing, hints={"instance": instance}).filter(name="pending")
    locked = original.lock_if_supported(of=("self",))

    assert type(locked) is queryset_class
    assert locked is not original
    assert locked.query.where == original.query.where
    assert locked._hints == original._hints
    assert original._for_write is False
    assert original.query.select_for_update is False
    assert locked._for_write is True
    assert locked.query.select_for_update is True
    assert locked.query.select_for_update_of == ("self",)


@pytest.mark.parametrize("queryset_class", [AngeeQuerySet, AngeeUnscopedQuerySet])
def test_lock_forwards_skip_locked_and_no_key(queryset_class: Any) -> None:
    """Both Angee queryset policies preserve the requested Django lock mode."""

    original = queryset_class(model=SystemQueryThing)
    locked = original.lock_if_supported(skip_locked=True, no_key=True)

    assert locked.query.select_for_update_skip_locked is True
    assert locked.query.select_for_no_key_update is True
    assert original.query.select_for_update is False


@pytest.fixture
def system_query_tables() -> Iterator[None]:
    """Create the concrete system-query test tables."""

    with model_tables((SystemQueryThing, GuardedSystemQueryThing)):
        yield


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("empty", [False, True])
def test_key_batches_preserve_queryset_filters_and_parameter_budget(system_query_tables, monkeypatch, empty):
    """Key capture yields querysets within the remaining parameter budget, including empty captures."""

    records = [
        SystemQueryThing.system_queryset().create(name=name)
        for name in ("selected", "excluded", "selected", "selected")
    ]
    keys = () if empty else tuple(row.pk for row in records)
    monkeypatch.setattr(type(connection.features), "max_query_params", 3)
    batches = list(by_key(SystemQueryThing.system_queryset().filter(name="selected"), keys))

    assert len(batches) == (1 if empty else 2)
    assert [row.pk for batch in batches for row in batch.only("id").order_by("pk")] == (
        [] if empty else [row.pk for row in records if row.name == "selected"]
    )


@POSTGRESQL_ONLY
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("model", [SystemQueryThing])
def test_system_queryset_emits_for_update_on_postgresql(system_query_tables: None, model: type[models.Model]) -> None:
    """A requested system lock reaches PostgreSQL as ``FOR UPDATE`` SQL."""

    instance = model.system_queryset().create(name="locked")

    with transaction.atomic(), CaptureQueriesContext(connection) as captured:
        rows = list(model.system_queryset(lock=("self",)).filter(pk=instance.pk))

    assert rows == [instance]
    assert any("FOR UPDATE" in query["sql"].upper() for query in captured.captured_queries)


@pytest.mark.django_db(transaction=True)
def test_queryset_lock_facade_executes_skip_locked_no_key(system_query_tables: None) -> None:
    """The public facade executes PostgreSQL lock options and SQLite's unlocked floor."""

    instance = SystemQueryThing._base_manager.create(name="facade")
    with transaction.atomic(), CaptureQueriesContext(connection) as captured:
        rows = list(
            SystemQueryThing.system_queryset()
            .lock_if_supported(of=("self",), skip_locked=True, no_key=True)
            .filter(pk=instance.pk)
        )

    assert rows == [instance]
    statements = [query["sql"].upper() for query in captured.captured_queries]
    if connection.vendor == "postgresql":
        assert any("FOR NO KEY UPDATE OF" in sql and "SKIP LOCKED" in sql for sql in statements)
    else:
        assert all("FOR UPDATE" not in sql and "FOR NO KEY UPDATE" not in sql for sql in statements)


@override_settings(REBAC_ALLOW_SUDO=False)
@pytest.mark.django_db(transaction=True)
def test_system_querysets_ignore_the_user_sudo_toggle(system_query_tables: None) -> None:
    """The model-owned system path remains elevated when user sudo is disabled."""

    assert SystemQueryThing.system_queryset().count() == 0


@pytest.mark.django_db(transaction=True)
def test_system_querysets_preserve_domain_queryset_and_manager_policy(system_query_tables: None) -> None:
    """Elevation bypasses REBAC without discarding the model's collection owner."""

    selected = GuardedSystemQueryThing._base_manager.create(name="selected", selected=True)
    GuardedSystemQueryThing._base_manager.create(name="excluded", selected=False)

    owned = GuardedSystemQueryThing.system_queryset()
    assert isinstance(owned, GuardedSystemQuerySet)
    assert list(owned) == [selected]
    with pytest.raises(TypeError, match="name is guarded"):
        owned.update(name="bypassed")


@pytest.mark.django_db(transaction=True)
def test_unscoped_locks_keep_native_base_manager_visibility(system_query_tables: None) -> None:
    """Adding locks must not hide rows excluded by the default manager's policy."""

    selected = GuardedSystemQueryThing._base_manager.create(name="selected", selected=True)
    excluded = GuardedSystemQueryThing._base_manager.create(name="excluded", selected=False)
    manager = AngeeUnscopedManager()
    manager.model = GuardedSystemQueryThing

    with transaction.atomic():
        queryset = manager.db_manager("default").lock_if_supported()
        assert set(queryset.values_list("pk", flat=True)) == {selected.pk, excluded.pk}
        assert manager.db_manager("default").locked_get(pk=excluded.pk) == excluded

    assert isinstance(GuardedSystemQueryThing._base_manager.all(), TrackedQuerySet)
    assert list(GuardedSystemQueryThing.system_queryset()) == [selected]


@pytest.mark.django_db(transaction=True)
def test_a_row_lock_finds_a_row_the_default_manager_hides_and_locks_its_parent_tables(
    system_query_tables: None,
) -> None:
    """``row_lock_queryset`` is the one base-manager row lock: the row and its MTI tables, in either mode."""

    excluded = GuardedSystemQueryThing._base_manager.create(name="excluded", selected=False)
    with transaction.atomic():
        assert row_lock_queryset(GuardedSystemQueryThing).get(pk=excluded.pk) == excluded
        assert not row_lock_queryset(GuardedSystemQueryThing).filter(pk=excluded.pk + 1).exists()

    for no_key in (False, True):
        query = row_lock_queryset(MtiChild, no_key=no_key).query
        assert (query.select_for_update, query.select_for_no_key_update, query.select_for_update_of) == (
            True, no_key, row_lock_paths(MtiChild)
        )
    assert len(row_lock_paths(MtiChild)) == 2


@pytest.mark.django_db(transaction=True)
def test_readable_scalar_subquery_infers_fallback_type(system_query_tables: None) -> None:
    """A fallback keeps the selected field type even when its Python value differs."""

    expression = SystemQueryThing.objects.filter(pk=OuterRef("pk")).readable_scalar_subquery("pk", default=0)

    assert expression.output_field is SystemQueryThing._meta.pk
    try:
        expression.resolve_expression(SystemQueryThing.objects.all().query)
    except FieldError as error:  # pragma: no cover - assertion gives the useful failure
        pytest.fail(f"fallback produced incompatible Django expression types: {error}")


@pytest.mark.django_db(transaction=True)
def test_readable_scalar_subquery_keeps_denied_empty_string(system_query_tables: None) -> None:
    """With no actor, an explicitly requested text fallback remains observable."""

    row = SystemQueryThing._base_manager.create(name="private")
    projected = SystemQueryThing._base_manager.annotate(
        readable_name=SystemQueryThing.objects.filter(pk=OuterRef("pk")).readable_scalar_subquery(
            "name",
            default="",
        )
    ).get(pk=row.pk)

    assert projected.readable_name == ""


@SQLITE_ONLY
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("model", [SystemQueryThing])
def test_system_queryset_keeps_sqlite_unlocked(system_query_tables: None, model: type[models.Model]) -> None:
    """SQLite evaluates a requested system lock without emitting lock SQL."""

    instance = model.system_queryset().create(name="unlocked")

    with CaptureQueriesContext(connection) as captured:
        rows = list(model.system_queryset(lock=("self",)).filter(pk=instance.pk))

    assert rows == [instance]
    assert all("FOR UPDATE" not in query["sql"].upper() for query in captured.captured_queries)


@pytest.mark.django_db(transaction=True)
def test_readable_count_subquery_without_actor_is_zero(system_query_tables: None) -> None:
    row = SystemQueryThing._base_manager.create(name="private")
    projected = SystemQueryThing._base_manager.annotate(
        visible_count=SystemQueryThing.objects.filter(pk=OuterRef("pk")).readable_count_subquery(),
    ).get(pk=row.pk)
    assert projected.visible_count == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("system_query_tables")
def test_an_explicit_none_reader_fails_closed_where_an_omitted_one_reads_ambient() -> None:
    """``require_rebac_queryset``: no actor argument defers to REBAC's ambient scope, ``actor=None`` reads nothing."""

    actor = SubjectRef.of("auth/user", "1")
    SystemQueryThing.system_queryset().create(name="row")
    with system_context(reason="test.require_rebac_queryset"):
        assert require_rebac_queryset(SystemQueryThing).count() == 1
        assert require_rebac_queryset(SystemQueryThing, actor=None).count() == 0
    assert require_rebac_queryset(SystemQueryThing).actor() is None
    assert require_rebac_queryset(SystemQueryThing, actor=actor).actor() == actor


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("system_query_tables")
def test_optional_reader_pins_an_actor_and_otherwise_uses_ambient_scope() -> None:
    actor = SubjectRef.of("auth/user", "1")
    other = SubjectRef.of("auth/user", "2")
    SystemQueryThing.system_queryset().create(name="private")
    with system_context(reason="test.reader_queryset"):
        assert reader_queryset(SystemQueryThing, None).count() == 1
        assert reader_queryset(SystemQueryThing, actor).actor() == actor
    with actor_context(other):
        assert reader_queryset(SystemQueryThing, actor).actor() == actor
        assert reader_queryset(SystemQueryThing, None).count() == 1
    with pytest.raises(MissingActorError):
        reader_queryset(SystemQueryThing, None).count()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("system_query_tables")
def test_a_relation_read_reads_as_its_source_reads() -> None:
    """``relation_read_queryset``: the source's actor, else the ambient scope; an emptied source reads nothing."""

    actor = SubjectRef.of("auth/user", "1")
    SystemQueryThing.system_queryset().create(name="row")
    source = SystemQueryThing.objects.all()

    assert relation_read_queryset(SystemQueryThing, source.with_actor(actor)).actor() == actor
    with system_context(reason="test.relation_read_queryset"):
        assert relation_read_queryset(SystemQueryThing, source).count() == 1
        assert relation_read_queryset(SystemQueryThing, source.none()).count() == 0
    with pytest.raises(MissingActorError):
        relation_read_queryset(SystemQueryThing, source).count()


@pytest.mark.parametrize("reference", ["object", "id"])
def test_lock_subject_preparation_keeps_foreign_key_values_and_caches_separate(reference):
    field = Integration._meta.get_field("vendor")
    vendor_model = field.remote_field.model
    original = vendor_model(pk=1)
    proposed = vendor_model(pk=2)
    row = Integration(pk=3, vendor=original)
    row._state.adding = False
    values = {"vendor": proposed} if reference == "object" else {"vendor_id": proposed.pk}

    candidate = row.prepare_lock_subject(values)

    assert candidate.vendor_id == proposed.pk
    assert not candidate._state.adding
    assert field.is_cached(candidate) is (reference == "object")
    if reference == "object":
        assert candidate.vendor is proposed
    assert row.vendor is original
    assert candidate._state.fields_cache is not row._state.fields_cache
    untouched = row.prepare_lock_subject({})
    assert untouched.vendor_id == original.pk
    assert not field.is_cached(untouched)


def test_reader_queryset_preserves_custom_queryset_and_filters():
    actor = SubjectRef.of("auth/user", "1")
    source = GuardedSystemQueryThing.objects.filter(name="retained")
    scoped = reader_queryset(source, actor)
    assert isinstance(scoped, GuardedSystemQuerySet)
    assert scoped.actor() == actor
    assert scoped.query.where == source.query.where
    with pytest.raises(TypeError, match="name is guarded"):
        scoped.update(name="refused")


@pytest.mark.django_db(transaction=True)
def test_lock_target_finds_a_row_its_default_manager_hides(system_query_tables: None) -> None:
    """A push judges whether its written row is still there through the base manager: a hidden row is not gone."""

    from angee.integrate.testing.models import RecordLink

    hidden = GuardedSystemQueryThing._base_manager.create(name="hidden", selected=False)
    with transaction.atomic(), system_context(reason="tests.integrate.lock_target"):
        assert RecordLink.objects.lock_target(hidden)
        assert not RecordLink.objects.lock_target(GuardedSystemQueryThing(pk=hidden.pk + 1))
