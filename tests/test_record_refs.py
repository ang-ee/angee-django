"""Tests for generic contenttypes record references."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection, models
from django.db.models import prefetch_related_objects
from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils.module_loading import import_string
from rebac import MissingActorError, ObjectRef, generic_target, system_context
from rebac.resources import model_resource_type

from angee.base.fields.relations import RetainedGenericRelation
from angee.base.lineage import concrete_child, concrete_child_accessor, concrete_child_models
from angee.base.models import refs as record_refs
from angee.base.models.base import record_display_label, record_display_label_relations
from angee.base.models.refs import RecordRefMixin, delete_record_refs, record_edges_by_target, record_refs_for_delete
from angee.base.refs import RecordRef, ancestor_object_refs, generic_pointer_model, generic_pointer_target
from angee.integrate.models import RecordLink
from angee.knowledge import schema as knowledge_schema
from angee.money.models import CurrencyRate
from angee.projects.testing.models import Link, Task
from angee.storage import schema as storage_schema
from angee.workflows.models import WorkflowRun
from tests.conftest import File, RecordBinding, addon_schema
from tests.mtidemo.models import (
    MtiChild,
    MtiChildProxy,
    MtiParent,
    MtiParentProxy,
)
from tests.recordrefdemo.models import (
    CustomColumnEdge,
    RecordRefCustomEdge,
    RecordRefNullableEdge,
    RecordRefPlainTarget,
    RecordRefSubjectEdge,
    RecordRefTargetEdge,
    RecordRefTypedTarget,
)


@pytest.fixture()
def record_ref_tables(db: Any) -> Any:
    """Use the probe tables Django creates for the installed ``tests.recordrefdemo`` app."""

    del db
    yield


@pytest.fixture()
def record_ref_delete_receiver(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Bind the core receiver to the probe target with its three declared edges."""

    monkeypatch.setattr(
        record_refs,
        "record_edges_by_target",
        lambda: {
            RecordRefTypedTarget: (
                RecordRefNullableEdge,
                RecordRefSubjectEdge,
                RecordRefTargetEdge,
            ),
        },
    )
    dispatch_uid = "tests.record_refs.target_delete"
    pre_delete.connect(delete_record_refs, sender=RecordRefTypedTarget, dispatch_uid=dispatch_uid)
    try:
        yield
    finally:
        pre_delete.disconnect(sender=RecordRefTypedTarget, dispatch_uid=dispatch_uid)


@pytest.mark.django_db
def test_retained_relation_returns_an_empty_native_queryset_without_queries(django_assert_num_queries):
    relation = RetainedGenericRelation(RecordRefTargetEdge)
    with django_assert_num_queries(0):
        rows = relation.bulk_related_objects([RecordRefTypedTarget(pk=42)])
        assert isinstance(rows, models.QuerySet)
        assert rows.model is RecordRefTargetEdge
        assert rows.db == "default"
        assert list(rows) == []


def test_record_ref_for_instance_projects_identity_and_rebac_type(record_ref_tables: None) -> None:
    """A direct instance reference delegates ID and REBAC facts to their owners."""

    del record_ref_tables
    with system_context(reason="record-ref typed target"):
        typed = RecordRefTypedTarget.objects.create(name="typed")
    plain = RecordRefPlainTarget.objects.create(name="plain")

    assert RecordRef.from_instance(typed) == RecordRef(
        model_label="recordrefdemo.RecordRefTypedTarget",
        object_id=typed.pk,
        public_id=typed.public_id,
        resource_type="tests/record-ref-target",
    )
    assert RecordRef.from_instance(plain) == RecordRef(
        model_label="recordrefdemo.RecordRefPlainTarget",
        object_id=plain.pk,
        public_id=plain.sqid,
        resource_type="",
    )


def test_record_ref_mixin_projects_default_target_fields_with_cached_contenttype(
    record_ref_tables: None,
) -> None:
    """A loaded edge projects reference facts from the cached content type, without a query."""

    del record_ref_tables
    with system_context(reason="record-ref typed target"):
        target = RecordRefTypedTarget.objects.create(name="typed")
    edge = RecordRefTargetEdge.objects.create(
        content_type=ContentType.objects.get_for_model(RecordRefTypedTarget),
        object_id=target.pk,
    )
    edge = RecordRefTargetEdge.objects.get(pk=edge.pk)

    with CaptureQueriesContext(connection) as access:
        record_ref = edge.record_ref

    assert len(access) == 0
    assert record_ref == RecordRef(
        model_label="recordrefdemo.RecordRefTypedTarget",
        object_id=target.pk,
        public_id=target.public_id,
        resource_type="tests/record-ref-target",
    )
    assert edge.record_model_label == "recordrefdemo.RecordRefTypedTarget"
    assert edge.record_public_id == target.public_id


def test_record_ref_mixin_keeps_resource_type_empty_for_untyped_targets(record_ref_tables: None) -> None:
    """Targets without a REBAC type expose an empty resource type."""

    del record_ref_tables
    target = RecordRefPlainTarget.objects.create(name="plain")
    edge = RecordRefTargetEdge.objects.create(
        content_type=ContentType.objects.get_for_model(RecordRefPlainTarget),
        object_id=target.pk,
    )

    assert edge.record_ref.resource_type == ""


def test_record_ref_mixin_returns_empty_ref_for_unset_pointer(record_ref_tables: None) -> None:
    """An unset content type returns an empty reference while preserving object id."""

    del record_ref_tables
    edge = RecordRefNullableEdge.objects.create(content_type=None, object_id=42)

    assert edge.record_ref == RecordRef(model_label="", object_id=42, public_id="", resource_type="")


def test_record_ref_mixin_returns_empty_ref_for_stale_contenttype(record_ref_tables: None) -> None:
    """A content type whose model no longer exists returns the empty reference."""

    del record_ref_tables
    stale_content_type = ContentType.objects.create(app_label="missing", model="recordrefghost")
    edge = RecordRefTargetEdge.objects.create(content_type=stale_content_type, object_id=43)

    assert edge.record_ref == RecordRef(model_label="", object_id=43, public_id="", resource_type="")


def test_record_ref_mixin_uses_the_declared_subject_relation(record_ref_tables: None) -> None:
    """The generic foreign key owns the subject pointer's field names."""

    del record_ref_tables
    with system_context(reason="record-ref typed target"):
        target = RecordRefTypedTarget.objects.create(name="typed")
    edge = RecordRefSubjectEdge.objects.create(
        subject_content_type=ContentType.objects.get_for_model(RecordRefTypedTarget),
        subject_object_id=target.pk,
    )

    assert edge.record_ref == RecordRef(
        model_label="recordrefdemo.RecordRefTypedTarget",
        object_id=target.pk,
        public_id=target.public_id,
        resource_type="tests/record-ref-target",
    )
    assert edge.record_model_label == "recordrefdemo.RecordRefTypedTarget"
    assert edge.record_public_id == target.public_id
    assert not hasattr(edge, "subject_model_label")
    assert not hasattr(edge, "subject_public_id")


def test_record_ref_mixin_uses_arbitrary_field_and_column_names(record_ref_tables: None) -> None:
    """Neither the relation name nor SQL columns dictate the pointer's attributes."""

    del record_ref_tables
    with system_context(reason="record-ref custom target"):
        target = RecordRefTypedTarget.objects.create(name="typed")
    edge = RecordRefCustomEdge.objects.create(linked=target)
    edge = RecordRefCustomEdge.objects.get(pk=edge.pk)

    with CaptureQueriesContext(connection) as queries:
        assert edge.record_ref == RecordRef.from_instance(target)

    assert len(queries) == 0


@pytest.mark.parametrize(
    ("source_path", "reference_name"),
    [
        ("angee.integrate.models.RecordLink", "target"),
        ("angee.knowledge.models.RecordBinding", "target"),
        ("angee.messaging.models.ThreadAttachment", "target"),
        ("angee.money.models.CurrencyRate", "context"),
        ("angee.portfolio.models.Update", "parent"),
        ("angee.projects.models.ProjectBinding", "target"),
        ("angee.projects.models.Link", "parent"),
        ("angee.storage.models.File", "parent"),
        ("angee.tags.models.TagAssignment", "target"),
        ("angee.workflows.models.WorkflowRun", "subject"),
    ],
)
@isolate_apps()
def test_record_ref_mixin_projects_each_source_addon_reference(
    record_ref_tables: None, source_path: str, reference_name: str,
) -> None:
    """Each source relation projects correctly after Django clones its abstract fields."""

    del record_ref_tables
    source_model = import_string(source_path)

    class ConcreteReference(source_model):
        """Materialize the source's native reference fields for this projection probe."""

        class Meta:
            """Keep each probe in its own isolated app registry."""

            app_label = "auth"

    target = RecordRefPlainTarget.objects.create(name="plain")
    # Unrelated FKs need no composed targets for this unsaved reference probe.
    unrelated_relations = {field.attname: None for field in ConcreteReference._meta.fields if field.is_relation}
    edge = ConcreteReference(**unrelated_relations, **{reference_name: target})

    assert edge.record_ref == RecordRef.from_instance(target)


@isolate_apps()
def test_record_ref_mixin_rejects_a_missing_generic_foreign_key() -> None:
    """A missing relation is an invalid declaration, not an empty record pointer."""

    class MissingReference(RecordRefMixin):
        """Invalid reference model without a generic relation."""

        class Meta:
            """Keep this declaration in the isolated app registry."""

            app_label = "auth"

    errors = MissingReference.check()
    assert [(error.id, error.msg) for error in errors if error.id == "angee.E029"] == [
        ("angee.E029", "auth.MissingReference must declare exactly one GenericForeignKey for RecordRefMixin; found 0.")
    ]


@isolate_apps()
def test_record_ref_mixin_rejects_ambiguous_generic_foreign_keys() -> None:
    """Two generic relations cannot silently choose which record to project."""

    class AmbiguousReference(RecordRefMixin):
        """Invalid reference model with two otherwise valid generic relations."""

        content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
        object_id = models.PositiveBigIntegerField()
        first = GenericForeignKey()
        second = GenericForeignKey()

        class Meta:
            """Keep this declaration in the isolated app registry."""

            app_label = "auth"

    errors = AmbiguousReference.check()
    assert [(error.id, error.msg) for error in errors if error.id == "angee.E029"] == [
        (
            "angee.E029",
            "auth.AmbiguousReference must declare exactly one GenericForeignKey for RecordRefMixin; found 2.",
        )
    ]


def test_record_ref_mixin_accepts_its_declared_generic_pointer() -> None:
    """Valid relation declarations have no reference-specific startup error."""

    assert not [error for error in RecordRefCustomEdge.check() if error.id.startswith("angee.")]


@pytest.mark.parametrize("name", ["target", "missing", "object_id"])
@isolate_apps()
def test_record_ref_mixin_selects_an_explicit_edge(name: str) -> None:
    class TwoPointers(RecordRefMixin):
        record_ref_name = name
        content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
        object_id = models.PositiveBigIntegerField()
        target = GenericForeignKey()
        parent_content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, related_name="+")
        parent_object_id = models.PositiveBigIntegerField()
        parent = GenericForeignKey("parent_content_type", "parent_object_id")

        class Meta:
            app_label = "auth"

    errors = [error for error in TwoPointers.check() if error.id == "angee.E029"]
    if name == "target":
        assert errors == []
        assert TwoPointers.record_ref_field() is TwoPointers._meta.get_field("target")
    else:
        assert len(errors) == 1
        assert "must name a GenericForeignKey" in errors[0].msg


@isolate_apps()
def test_record_ref_mixin_rejects_unknown_target_delete_policy() -> None:
    """An edge must use one of Django's three supported target-delete policies."""

    class InvalidPolicy(RecordRefMixin):
        on_target_delete = models.DO_NOTHING
        content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
        object_id = models.PositiveBigIntegerField()
        target = GenericForeignKey()

        class Meta:
            app_label = "auth"

    assert [(error.id, error.msg) for error in InvalidPolicy.check() if error.id == "angee.E039"] == [
        ("angee.E039", "auth.InvalidPolicy.on_target_delete must be CASCADE, PROTECT, or SET_NULL."),
    ]


@isolate_apps()
def test_record_ref_mixin_requires_nullable_columns_for_set_null() -> None:
    """SET_NULL cannot leave half of a generic pointer behind."""

    class NonNullableSetNull(RecordRefMixin):
        on_target_delete = models.SET_NULL
        content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
        object_id = models.PositiveBigIntegerField()
        target = GenericForeignKey()

        class Meta:
            app_label = "auth"

    assert [(error.id, error.msg) for error in NonNullableSetNull.check() if error.id == "angee.E039"] == [
        (
            "angee.E039",
            "auth.NonNullableSetNull.on_target_delete = SET_NULL requires nullable pointer fields.",
        ),
    ]


def test_target_delete_cascades_declared_record_edges(
    record_ref_tables: None,
    record_ref_delete_receiver: None,
) -> None:
    """The instance-delete path removes edges whose owner declares CASCADE."""

    del record_ref_tables, record_ref_delete_receiver
    with system_context(reason="record-ref cascade"):
        target = RecordRefTypedTarget.objects.create(name="cascade")
        edge = RecordRefTargetEdge.objects.create(target=target)
        target.delete()

    assert not RecordRefTargetEdge.objects.filter(pk=edge.pk).exists()


def test_target_delete_protects_declared_record_edges(
    record_ref_tables: None,
    record_ref_delete_receiver: None,
) -> None:
    """A PROTECT declaration aborts deletion and retains both rows."""

    del record_ref_tables, record_ref_delete_receiver
    with system_context(reason="record-ref protect"):
        target = RecordRefTypedTarget.objects.create(name="protect")
        edge = RecordRefSubjectEdge.objects.create(subject=target)
        with pytest.raises(ProtectedError):
            target.delete()

    assert RecordRefTypedTarget._base_manager.filter(pk=target.pk).exists()
    assert RecordRefSubjectEdge.objects.filter(pk=edge.pk).exists()


def test_a_blocking_teardown_edge_refuses_on_its_live_rows_first_and_its_teardown_never_blocks(
    record_ref_tables: None,
    record_ref_delete_receiver: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live rows refuse before the teardown runs; other rows are torn down; a target none names runs no teardown."""

    del record_ref_tables, record_ref_delete_receiver
    torn: list[Any] = []
    live: list[Any] = []
    monkeypatch.setattr(
        RecordRefTargetEdge, "teardown_for_target", classmethod(lambda cls, target: torn.append(target.pk))
    )
    monkeypatch.setattr(RecordRefTargetEdge, "blocks_target_delete", classmethod(lambda cls, target: True))
    monkeypatch.setattr(
        RecordRefTargetEdge, "live_reference_filter", classmethod(lambda cls, *, principal: models.Q(pk__in=live))
    )
    with system_context(reason="record-ref live teardown"):
        held = RecordRefTypedTarget.objects.create(name="held")
        held_pk = held.pk
        kept = RecordRefTargetEdge.objects.create(target=held)
        RecordRefTargetEdge.objects.create(target=held)
        live.append(kept.pk)
        with pytest.raises(ProtectedError) as forecast:
            record_refs_for_delete([held], using="default")
        assert set(forecast.value.protected_objects) == {kept}
        assert torn == []
        with pytest.raises(ProtectedError, match=f"{RecordRefTargetEdge._meta.label} rows still refer to ") as refused:
            held.delete()
        assert (set(refused.value.protected_objects), torn) == ({kept}, [])

        live.clear()
        assert any(edge is RecordRefTargetEdge for edge, rows in record_refs_for_delete([held], using="default"))
        assert torn == []
        held.delete()
        unnamed = RecordRefTypedTarget.objects.create(name="unnamed")
        unnamed.delete()

    # The receiver runs per collected instance and per connected receiver; a teardown is idempotent.
    assert set(torn) == {held_pk}
    assert not RecordRefTypedTarget._base_manager.filter(name__in=["held", "unnamed"]).exists()


def test_record_delete_holds_batch_within_the_database_parameter_budget(
    record_ref_tables, record_ref_delete_receiver,
):
    """A large group uses bounded edge reads and retains every blocking row."""

    if connection.vendor != "sqlite":
        pytest.skip("SQLite exposes a runtime parameter limit for this boundary test.")
    with system_context(reason="record-ref bounded batch"):
        targets = RecordRefTypedTarget.objects.bulk_create([
            RecordRefTypedTarget(name=f"Target {index}") for index in range(80)
        ])
        edges = RecordRefSubjectEdge.objects.bulk_create([RecordRefSubjectEdge(subject=row) for row in targets])
    reads = []

    def count_parameters(execute, sql, params, many, context):
        if "_angee_holds_deleted_target" in sql:
            reads.append(len(params))
        return execute(sql, params, many, context)

    old_limit = connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 25)
    try:
        with connection.execute_wrapper(count_parameters), pytest.raises(ProtectedError) as refused:
            record_refs_for_delete(targets, using="default")
    finally:
        connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old_limit)
    assert set(refused.value.protected_objects) == set(edges)
    assert len(reads) == 4 and max(reads) <= 25


def test_target_delete_nulls_declared_record_edges_from_a_queryset(
    record_ref_tables: None,
    record_ref_delete_receiver: None,
) -> None:
    """The queryset-delete path clears both columns for a SET_NULL pointer."""

    del record_ref_tables, record_ref_delete_receiver
    with system_context(reason="record-ref set null"):
        target = RecordRefTypedTarget.objects.create(name="set-null")
        edge = RecordRefNullableEdge.objects.create(target=target)
        RecordRefTypedTarget._base_manager.filter(pk=target.pk).delete()

    edge.refresh_from_db()
    assert (edge.content_type_id, edge.object_id) == (None, None)


def test_declared_target_models_read_the_schema_target_relations(db: None) -> None:
    """An edge's accepted target types are the schema's `target`-backed relations, by label."""

    del db
    assert set(Link.declared_target_models()) == {"projects.project", "projects.task"}
    assert Link.declared_target_model("projects.Task") is Link._meta.apps.get_model("projects", "Task")
    with pytest.raises(ValidationError, match="Link may target only: project, task"):
        Link.declared_target_model("knowledge.vault")
    assert {"projects.task", "storage.drive", "mtidemo.mtiparent"} <= set(File.declared_target_models())


def test_the_effective_edge_index_is_read_once_per_schema_revision(db: None) -> None:
    """A deletion reads the policy once, not once per edge of every collected instance."""

    del db
    first = record_edges_by_target()
    assert record_edges_by_target() is first
    with pytest.raises(TypeError):
        first[Task] = ()  # type: ignore[index]
    with CaptureQueriesContext(connection) as captured:
        record_edges_by_target()
    assert len(captured) <= 1


def test_record_edges_invert_the_declared_targets_into_resource_metadata(db: None) -> None:
    """A type carries every edge accepting its canonical type; its resource lists them."""

    del db
    index = record_edges_by_target()
    assert [edge._meta.label for edge in index[Task]] == [
        "integrate.RecordLink",
        "knowledge.RecordBinding",
        "messaging.Thread",
        "projects.Activity",
        "projects.Link",
        "storage.File", "tags.TagAssignment",
    ]
    assert File.declares_target(MtiChild) and File.declares_target(MtiChildProxy)
    assert not File.declares_target(File) and not RecordBinding.declares_target(RecordRefPlainTarget)
    schema = addon_schema(storage_schema.schemas, "public")
    resources = {item.model_label: item for item in schema.angee_resources}
    assert resources["storage.Drive"].record_edges == (
        "integrate.RecordLink", "knowledge.RecordBinding", "storage.File",
    )
    # Files accept knowledge bindings and tags; chatter stays on its owning record.
    assert resources["storage.File"].record_edges == (
        "integrate.RecordLink", "knowledge.RecordBinding", "tags.TagAssignment",
    )
    wire = {item["modelLabel"]: item for item in schema._schema.extensions["angee"]["resources"]}
    assert wire["storage.File"]["recordEdges"] == list(resources["storage.File"].record_edges)
    # Chatter follows access to a page; it no longer depends on a typed attachment edge.
    pages = {item.model_label: item for item in addon_schema(knowledge_schema.schemas, "public").angee_resources}
    assert "messaging.ThreadAttachment" not in pages["knowledge.Page"].record_edges
    assert "messaging.Thread:chatter" in pages["knowledge.Page"].record_edges



def test_concrete_child_uses_parent_link_and_prefetched_child(record_ref_tables: None) -> None:
    """One owner resolves MTI children from a parent row and honors Django's relation cache."""

    del record_ref_tables
    with system_context(reason="concrete child lookup"):
        child = MtiChild.objects.create(title="Parent", detail="Child")
        parent = MtiParent.objects.get(pk=child.pk)
        with CaptureQueriesContext(connection) as uncached:
            found = concrete_child(parent, MtiChild)
        assert found is not None and found.detail == "Child"
        assert len(uncached) == 1
        prefetched = MtiParent.objects.select_related("mtichild").get(pk=child.pk)
        with CaptureQueriesContext(connection) as cached:
            assert concrete_child(prefetched, MtiChild) is prefetched.mtichild
        assert len(cached) == 0
        assert concrete_child(prefetched, MtiChild, queryset=MtiChild.objects.none()) is None
    assert concrete_child_models(MtiParent) == (MtiChild,)
    assert concrete_child_accessor(MtiParent, MtiChild) == "mtichild"


def test_generic_target_keys_every_edge_on_the_typed_canonical_row(record_ref_tables: None) -> None:
    """The library's identity names a child, a proxy and a typed leaf by one canonical model.

    A proxy resolves to its concrete model first, then the MTI walk runs: an untyped
    proxy over a typed concrete row keys on the typed ancestor, never the proxy's own
    content type. An untyped row is refused.
    """

    del record_ref_tables
    with system_context(reason="generic target identity"):
        child = MtiChild.objects.create(title="Acme", detail="org")
        parent = MtiParent.objects.create(title="Plain")
        child_proxy = MtiChildProxy.objects.create(title="Proxy child", detail="org")
        parent_proxy = MtiParentProxy.objects.create(title="Proxy parent")
        typed = RecordRefTypedTarget.objects.create(name="typed")
    parent_content_type = ContentType.objects.get_for_model(MtiParent)
    for row in (child, parent, child_proxy, parent_proxy):
        assert (generic_target(row).content_type, generic_target(row).object_id) == (parent_content_type, row.pk)
    assert generic_target(child_proxy).content_type != ContentType.objects.get_for_model(
        MtiChildProxy, for_concrete_model=False
    )
    assert generic_target(typed).content_type == ContentType.objects.get_for_model(RecordRefTypedTarget)
    plain = RecordRefPlainTarget.objects.create(name="plain")
    with pytest.raises(ValueError, match="no resource type"):
        generic_target(plain)
    # An edge that admits ungated rows shares the gated identity and keeps Django's own for the rest.
    for row in (child, parent, child_proxy, parent_proxy, typed):
        assert generic_pointer_target(row) == (generic_target(row).content_type, row.pk)
    assert generic_pointer_target(plain) == (ContentType.objects.get_for_model(RecordRefPlainTarget), plain.pk)
    assert generic_pointer_model(MtiChildProxy) is MtiParent
    assert generic_pointer_model(RecordRefPlainTarget) is RecordRefPlainTarget


def test_ancestor_object_refs_fans_out_every_rebac_ancestor(record_ref_tables: None) -> None:
    """The read/grant fan-out yields the row's own identity then each typed ancestor."""

    del record_ref_tables
    with system_context(reason="ancestor object refs mti"):
        child = MtiChild.objects.create(title="Acme", detail="org")
        parent = MtiParent.objects.create(title="Plain")

    # Every identity shares the row's REBAC id; only the type varies down the chain.
    assert ancestor_object_refs(child) == (
        ObjectRef(model_resource_type(MtiChild), str(child.pk)),
        ObjectRef(model_resource_type(MtiParent), str(child.pk)),
    )
    # A row with no typed ancestor yields exactly its own identity.
    assert ancestor_object_refs(parent) == (ObjectRef(model_resource_type(MtiParent), str(parent.pk)),)


def test_ancestor_object_refs_fails_fast_at_the_call_on_an_untyped_row(record_ref_tables: None) -> None:
    """A row whose model declares no REBAC type has no identity to fan out — the tuple call raises."""

    del record_ref_tables
    plain = RecordRefPlainTarget.objects.create(name="plain")

    with pytest.raises(TypeError):
        ancestor_object_refs(plain)


def test_concrete_child_of_a_loaded_parent_costs_one_query(record_ref_tables):
    """An uncached child lookup from a loaded parent reads the child row once."""

    with system_context(reason="test.lineage.child"):
        child = MtiChild.objects.create(title="Parent", detail="Child detail")
        parent = MtiParent._base_manager.get(pk=child.pk)
        with CaptureQueriesContext(connection) as queries:
            found = concrete_child(parent, MtiChild)
        assert found is not None and found.detail == "Child detail"
        assert found._state.db == parent._state.db
        assert len(queries) == 1


def test_record_targets_without_an_actor_read_through_the_ambient_scope(record_ref_tables: None) -> None:
    """An actorless hint reads its targets unscoped under system context and fails closed outside it."""

    del record_ref_tables
    with system_context(reason="test.record_targets.ambient"):
        target = RecordRefTypedTarget.objects.create(name="typed")
    edge = RecordBinding(content_type=ContentType.objects.get_for_model(RecordRefTypedTarget), object_id=target.pk)

    with system_context(reason="test.record_targets.ambient"):
        prefetch_related_objects([edge], RecordBinding.record_targets_prefetch(None, to_attr="system_target"))
    assert edge.system_target == target
    with pytest.raises(MissingActorError):
        prefetch_related_objects([edge], RecordBinding.record_targets_prefetch(None, to_attr="actorless_target"))


def test_record_target_labels_read_the_relations_their_label_reads_with_the_targets(db: None) -> None:
    """A titled thread's label reads its title with the thread: a list of labels costs the same reads at any length."""

    del db
    thread_model = apps.get_model("messaging", "Thread")
    fragment_model = apps.get_model("messaging", "Fragment")
    thread_type = ContentType.objects.get_for_model(thread_model)

    def read_labels(count: int) -> tuple[list[str], int]:
        with system_context(reason="test.record_targets.labels"):
            titles = [fragment_model.objects.upsert(text=f"Title {count}.{index}") for index in range(count)]
            edges = [
                RecordBinding(content_type=thread_type, object_id=thread_model.objects.create(title=title).pk)
                for title in titles
            ]
            with CaptureQueriesContext(connection) as queries:
                prefetch_related_objects(edges, RecordBinding.record_targets_prefetch(None, to_attr="label_target"))
                labels = [record_display_label(edge.label_target) for edge in edges]
        return labels, len(queries)

    assert record_display_label_relations(thread_model) == ("title",)
    two, two_reads = read_labels(2)
    five, five_reads = read_labels(5)
    assert (two, five) == (
        ["Title 2.0", "Title 2.1"], [f"Title 5.{index}" for index in range(5)],
    )
    assert two_reads == five_reads


def test_record_display_label_relations_walk_to_one_paths_and_stop_where_a_join_cannot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path selects each to-one relation it walks once, and stops at a column, a to-many or a generic pointer."""

    thread_model = apps.get_model("messaging", "Thread")
    paths = ("title__text", "channel__display_name", "messages__sent_at", "parent", "modality", "title")
    monkeypatch.setattr(thread_model, "record_display_label_fields", classmethod(lambda cls: paths))

    assert record_display_label_relations(thread_model) == ("title", "channel")
    assert record_display_label_relations(MtiParent) == ()
    assert record_display_label_relations(get_user_model()) == ()


def test_record_targets_read_pointer_ids_in_the_target_key_type() -> None:
    """A pointer id is coerced to the target's primary key; one the key cannot hold names no row."""

    user = get_user_model()
    assert record_refs._target_pks(user, {"42", "7", "not-a-key", ""}) == {42, 7}
    assert record_refs._target_pks(user, {"not-a-key"}) == set()


@pytest.mark.parametrize(
    "model,columns",
    [
        (RecordBinding, ("content_type", "object_id")),
        (RecordRefTargetEdge, ("content_type", "object_id")),
        (RecordRefNullableEdge, ("content_type", "object_id")),
        (RecordRefSubjectEdge, ("subject_content_type", "subject_object_id")),
        (WorkflowRun, ("subject_content_type", "subject_object_id")),
        (CurrencyRate, ("context_content_type", "context_object_id")),
        (RecordLink, ("target_content_type", "target_object_id")),
        (CustomColumnEdge, ("target_ct", "target_id")),
    ],
)
def test_record_ref_field_describes_each_adopter_shape(model, columns):
    reference = model.record_ref_field()
    assert (reference.ct_field, reference.fk_field) == columns
    for name in columns:
        assert model._meta.get_field(name).name == name
