"""Adversarial writes exercise the same declarations through every ORM entrypoint."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event

import pytest
from asgiref.sync import async_to_sync
from django.core.exceptions import ValidationError
from django.db import OperationalError, close_old_connections, models, transaction
from django.db.models.deletion import Collector
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.schema import parse_zed
from rebac.testing import install_schema

from angee.base.managers import AngeeManager, AngeeUnscopedManager
from angee.base.models.base import AngeeDataModel
from angee.base.models.hierarchy import HierarchyMixin, HierarchyQuerySet
from angee.base.models.rules import PersistenceRulesMixin, lock_binding_targets
from angee.base.querysets import AngeeQuerySet
from tests.conftest import create_user
from tests.hierdemo.models import HierNode


class RuleRow(PersistenceRulesMixin):
    """A declaration-only probe independent of any product's row permissions."""

    key = models.CharField(max_length=30, unique=True)
    value = models.CharField(max_length=30, default="")
    runtime = models.JSONField(default=dict)
    binding = models.CharField(max_length=30, default="root")
    home = models.CharField(max_length=30, null=True)
    other_home = models.CharField(max_length=30, null=True)
    system_fields = ("runtime",)
    system_write_reasons = ("test.runtime",)
    binding_fields = ("binding",)
    binding_move_reasons = {"binding": ("test.move",)}
    initialized_fields = ("home", "other_home")
    objects = AngeeUnscopedManager()

    class Meta:
        app_label = "scopedemo"
        base_manager_name = "objects"


class NativeCascadeParent(models.Model):
    parent = models.ForeignKey("self", null=True, on_delete=models.CASCADE)

    class Meta:
        app_label = "scopedemo"


class SystemRow(PersistenceRulesMixin):
    key = models.CharField(max_length=30, unique=True)
    value = models.CharField(max_length=30, default="")
    root = models.ForeignKey(RuleRow, null=True, on_delete=models.CASCADE)
    native_parent = models.ForeignKey(NativeCascadeParent, null=True, on_delete=models.CASCADE)
    system_written = ("create", "update", "delete")
    system_write_reasons = ("test.runtime",)
    objects = AngeeUnscopedManager()

    class Meta:
        app_label = "scopedemo"
        base_manager_name = "objects"


pytestmark = pytest.mark.django_db(transaction=True)
WRITES = ("save", "save_base", "async", "bulk_update", "conflict_update", "update")


def write(row, field, value, path):
    setattr(row, field, value)
    rows = type(row).objects.filter(pk=row.pk)
    if path == "save":
        row.save(update_fields=[field])
    elif path == "save_base":
        row.save_base(update_fields=[field])
    elif path == "async":
        async_to_sync(row.asave)(update_fields=[field])
    elif path == "bulk_update":
        rows.bulk_update([row], [field])
    elif path == "conflict_update":
        rows.bulk_create([row], update_conflicts=True, update_fields=[field], unique_fields=["pk"])
    else:
        rows.update(**{field: value})


@pytest.mark.parametrize("path", WRITES)
@pytest.mark.parametrize(
    "field,value", [("runtime", {"forged": True}), ("binding", "elsewhere"), ("home", "elsewhere")]
)
def test_protected_fields_refuse_every_update_path(path, field, value):
    row = RuleRow.objects.create(key="row", home="initial")
    before = RuleRow.objects.values().get(pk=row.pk)
    with actor_context(SubjectRef.of("auth/user", "writer")), pytest.raises((ValidationError, PermissionDenied)):
        write(row, field, value, path)
    assert RuleRow.objects.values().get(pk=row.pk) == before


@pytest.mark.parametrize("path", ("save", "save_base", "async", "bulk_create", "conflict_update"))
@pytest.mark.parametrize("model,values", [(SystemRow, {}), (RuleRow, {"runtime": {"forged": True}})])
def test_system_types_and_nondefault_fields_refuse_create_paths(path, model, values):
    row = model(key="forged", **values)
    with actor_context(SubjectRef.of("auth/user", "writer")), pytest.raises((ValidationError, PermissionDenied)):
        if path == "save":
            row.save()
        elif path == "save_base":
            row.save_base()
        elif path == "async":
            async_to_sync(row.asave)()
        else:
            model.objects.bulk_create(
                [row],
                **(
                    {"update_conflicts": True, "update_fields": ["value"], "unique_fields": ["key"]}
                    if path == "conflict_update"
                    else {}
                ),
            )
    assert not model.objects.exists()


@pytest.mark.parametrize("path", WRITES)
def test_system_type_update_refusal_and_audited_writer(path):
    with system_context(reason="fixtures.load"):
        row = SystemRow.objects.create(key="row")
    with actor_context(SubjectRef.of("auth/user", "writer")), pytest.raises((ValidationError, PermissionDenied)):
        write(row, "value", "forged", path)
    row.refresh_from_db()
    assert row.value == ""
    with system_context(reason="test.runtime"):
        write(row, "value", "legitimate", path)
    row.refresh_from_db()
    assert row.value == "legitimate"


@pytest.mark.parametrize("path", WRITES)
def test_unlisted_system_reason_cannot_write_system_types_or_fields(path):
    with system_context(reason="fixtures.load"):
        system = SystemRow.objects.create(key="system")
        field = RuleRow.objects.create(key="field")
    with system_context(reason="unrelated"):
        for row, name, value in ((system, "value", "forged"), (field, "runtime", {"forged": True})):
            with pytest.raises((PermissionDenied, ValidationError)):
                write(row, name, value, path)
    system.refresh_from_db()
    field.refresh_from_db()
    assert system.value == "" and field.runtime == {}


@pytest.mark.parametrize("path", ("instance", "queryset", "collector"))
def test_system_delete_refusal_and_root_cascade(path):
    root = RuleRow.objects.create(key="root")
    with system_context(reason="fixtures.load"):
        row = SystemRow.objects.create(key="row", root=root)
    with actor_context(SubjectRef.of("auth/user", "writer")), pytest.raises((ValidationError, PermissionDenied)):
        if path == "instance":
            row.delete()
        elif path == "queryset":
            SystemRow.objects.filter(pk=row.pk).delete()
        else:
            collector = Collector(using="default", origin=row)
            collector.collect([row])
            collector.delete()
    assert SystemRow.objects.filter(pk=row.pk).exists()
    root.delete()
    assert not SystemRow.objects.exists()


@pytest.mark.parametrize("path", ("instance", "queryset", "collector"))
def test_root_cascade_follows_djangos_edges_through_plain_models(path):
    root = NativeCascadeParent.objects.create()
    middle = NativeCascadeParent.objects.create(parent=root)
    with system_context(reason="fixtures.load"):
        SystemRow.objects.create(key="native-child", native_parent=middle)
    with actor_context(SubjectRef.of("auth/user", "writer")):
        if path == "instance":
            root.delete()
        elif path == "queryset":
            NativeCascadeParent.objects.filter(pk=root.pk).delete()
        else:
            collector = Collector(using="default", origin=root)
            collector.collect([root])
            collector.delete()
    assert not SystemRow.objects.exists()


def test_collector_cannot_claim_an_unrelated_root():
    root, unrelated = NativeCascadeParent.objects.create(), NativeCascadeParent.objects.create()
    with system_context(reason="fixtures.load"):
        row = SystemRow.objects.create(key="unrelated", native_parent=root)
    with actor_context(SubjectRef.of("auth/user", "writer")), pytest.raises(PermissionDenied):
        collector = Collector(using="default", origin=unrelated)
        collector.collect([row])
        collector.delete()
    assert SystemRow.objects.filter(pk=row.pk).exists()


@pytest.mark.parametrize("actor", (None, SubjectRef.of("auth/user", "writer")))
@pytest.mark.parametrize("creating", (True, False))
@pytest.mark.parametrize("native_deserializer", (True, False))
def test_raw_requires_an_allowlisted_loader(actor, creating, native_deserializer):
    row = RuleRow(key="raw") if creating else RuleRow.objects.create(key="raw")
    row.runtime = {"forged": True}
    save = (lambda: models.Model.save_base(row, raw=True)) if native_deserializer else (lambda: row.save_base(raw=True))
    with actor_context(actor) if actor else nullcontext():
        with pytest.raises(ValidationError, match="Raw persistence"):
            save()
        with system_context(reason="ordinary.runtime"), pytest.raises(ValidationError, match="Raw persistence"):
            save()
    with transaction.atomic(), system_context(reason="fixtures.load"):
        save()
    row.refresh_from_db()
    assert row.runtime == {"forged": True}


def test_native_raw_deserialization_keeps_validation_inside_the_loader_transaction():
    row = RuleRow.objects.create(key="raw-transaction", home="original")
    with system_context(reason="fixtures.load"):
        with pytest.raises(ValidationError, match="loader's transaction"):
            models.Model.save_base(row, raw=True)
        row.home = "forged"
        with transaction.atomic(), pytest.raises(ValidationError, match="immutable after initialization"):
            models.Model.save_base(row, raw=True)
    row.refresh_from_db()
    assert row.home == "original"


@pytest.mark.parametrize("path", ("save", "save_base", "async", "bulk_update", "conflict_update", "update"))
def test_independent_lineage_path_is_refused_even_in_system_scope(path):
    with system_context(reason="fixtures.load"):
        a = HierNode.objects.create(name="A")
        b = HierNode.objects.create(name="B")
        old = b.path
        with pytest.raises((ValidationError, PermissionDenied)):
            write(b, "path", a.path + old.lstrip("/"), path)
        b.refresh_from_db()
        assert b.parent_id is None
        assert b.path == old


@pytest.mark.parametrize("path", ("save", "save_base", "async", "bulk_create", "conflict_update"))
def test_lineage_inserts_cannot_supply_a_path(path):
    row = HierNode(name="Forged", path="/unauthorized/")
    with system_context(reason="fixtures.load"), pytest.raises(ValidationError):
        if path == "save":
            row.save()
        elif path == "save_base":
            row.save_base()
        elif path == "async":
            async_to_sync(row.asave)()
        else:
            HierNode._base_manager.bulk_create([row], **(
                {"update_conflicts": True, "update_fields": ["path"], "unique_fields": ["pk"]}
                if path == "conflict_update" else {}
            ))
    assert not HierNode._base_manager.filter(name="Forged").exists()


def test_initialized_home_and_binding_moves_keep_structural_rules_in_system_scope():
    row = RuleRow.objects.create(key="row")
    with lock_binding_targets([row]) as locked:
        assert locked[0].home is None
        row.home = "first"
        row.save(update_fields=["home"])
    with system_context(reason="unrelated"), pytest.raises((ValidationError, PermissionDenied)):
        write(row, "binding", "new", "save_base")
    with system_context(reason="test.move"):
        write(row, "binding", "new", "save_base")
        with pytest.raises((ValidationError, PermissionDenied)):
            write(row, "home", "second", "update")
    row.refresh_from_db()
    assert (row.binding, row.home) == ("new", "first")


def test_independent_initialized_fields_can_be_filled_separately():
    row = RuleRow.objects.create(key="separate-homes", home="first")
    write(row, "other_home", "second", "update")
    with pytest.raises(ValidationError, match="immutable after initialization"):
        write(row, "other_home", "replacement", "update")
    row.refresh_from_db()
    assert (row.home, row.other_home) == ("first", "second")


def test_system_field_defaults_and_structural_bindings_are_valid_on_bulk_insert():
    RuleRow.objects.bulk_create([RuleRow(key="normal", binding="chosen", home="chosen")])
    with system_context(reason="test.runtime"):
        RuleRow.objects.bulk_create([RuleRow(key="system", runtime={"progress": 1})])
    assert RuleRow.objects.count() == 2


class ForgeryTreeQuerySet(HierarchyQuerySet["ForgeryTree"], AngeeQuerySet["ForgeryTree"]):
    """The witness composes the same scoped hierarchy contract as a real addon."""


class ForgeryTree(HierarchyMixin, AngeeDataModel):
    """The B3 witness: editing a row does not admit moving its lineage."""

    objects = AngeeManager.from_queryset(ForgeryTreeQuerySet)()

    def validate_hierarchy_move(self):
        self.require_access("manage")

    class Meta(HierarchyMixin.Meta):
        abstract = False
        app_label = "scopedemo"
        rebac_resource_type = "scopedemo/forgery_tree"


@pytest.mark.parametrize("path", ("save", "save_base"))
def test_editor_without_manage_cannot_forge_lineage(path):
    editor_user = create_user("lineage-editor")
    install_schema(
        parse_zed("""
        definition auth/user {}
        definition scopedemo/forgery_tree {
            relation editor: auth/user
            relation manager: auth/user
            permission read = editor + manager
            permission write = editor + manager
            permission manage = manager
            permission create = authenticated
            permission delete = manager
        }
    """)
    )
    try:
        editor = to_subject_ref(editor_user)
        with system_context(reason="test.lineage.setup"):
            source = ForgeryTree.objects.create()
            target = ForgeryTree.objects.create()
            write_relationships(
                [
                    RelationshipTuple(resource=to_object_ref(source), relation="editor", subject=editor),
                ]
            )
        old_path = source.path
        with actor_context(editor):
            assert source.has_access("write") and not source.has_access("manage")
            with pytest.raises(ValidationError, match="persistence-owned"):
                write(source, "path", target.path + old_path, path)
        source.refresh_from_db()
        assert source.parent_id is None and source.path == old_path
    finally:
        reset_backend()


@pytest.mark.parametrize("first", ["root", "home"])
def test_both_sides_of_no_home_binding_use_one_lock(first):
    """A competing SQLite writer sees committed facts or is refused by its lock."""
    target = RuleRow.objects.create(key="shared-target")
    held, attempted = Event(), Event()

    def bind(kind, wait_for_holder):
        close_old_connections()
        try:
            if wait_for_holder:
                assert held.wait(5)
                attempted.set()
            with lock_binding_targets([RuleRow(pk=target.pk)]) as locked:
                row = locked[0]
                if not wait_for_holder:
                    held.set()
                    assert attempted.wait(5)
                if kind == "root":
                    if row.home is not None:
                        raise ValidationError("A record root must have no home.")
                    row.value = "root"
                    row.save(update_fields=["value"])
                else:
                    if row.value == "root":
                        raise ValidationError("A root cannot acquire a home.")
                    row.home = "home"
                    row.save(update_fields=["home"])
            return True
        except OperationalError, ValidationError:
            return False
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as workers:
        winner = workers.submit(bind, first, False)
        contender = workers.submit(bind, "home" if first == "root" else "root", True)
        assert winner.result(timeout=10)
        assert not contender.result(timeout=10)
    target.refresh_from_db()
    assert (target.value, target.home) == (("root", None) if first == "root" else ("", "home"))
