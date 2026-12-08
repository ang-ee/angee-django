"""Test imports targeting content types and project activity relations."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from django.apps import AppConfig, apps
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models, transaction
from django.test.utils import CaptureQueriesContext
from rebac import system_context

from angee.base.testing.fixtures import prime_content_types
from angee.base.testing.queries import statement_startswith
from angee.base.testing.tables import model_tables
from angee.resources.entries import GrantGroup, GrantRow, ResourceEntry
from angee.resources.exceptions import ResourceLoadError
from angee.resources.grants import materialize_grant_groups
from angee.resources.loader import AngeeResource, build_resource
from angee.resources.models import Resource
from angee.resources.tests.models import ContentTypeRow
from angee.resources.tests.support import addon, entry
from angee.resources.widgets import (
    ContentTypeForeignKeyWidget,
    ContentTypeManyToManyWidget,
    XrefForeignKeyWidget,
    XrefManyToManyWidget,
    XrefWidgetMixin,
)

ActivityType = apps.get_model("projects", "ActivityType")
Activity = apps.get_model("projects", "Activity")
Task = apps.get_model("projects", "Task")


def _content_type_seed(tmp_path: Path, rows: list[dict[str, Any]]) -> AppConfig:
    """Write one ``ContentTypeRow`` seed and return the addon that owns it."""

    payload = {"_meta": {"model": ContentTypeRow._meta.label}, "rows": rows}
    (tmp_path / "resources").mkdir(exist_ok=True)
    (tmp_path / "resources" / "rows.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    return addon(tmp_path, manifest={"master": ({"path": "rows.yaml"},)})


def test_only_content_type_relations_take_model_label_widgets(tmp_path: Path) -> None:
    """Relations to ContentType take label widgets; every other relation keeps a ledger-bound xref widget."""

    ledger = apps.get_model("resources", "Resource")
    source = entry(tmp_path, {"path": "rows.yaml"})
    resource = build_resource(ContentTypeRow, source, ledger_model=ledger, addon_aliases={})
    content_type, content_types, parent = (
        resource.fields[name].widget for name in ("content_type", "content_types", "parent")
    )

    assert isinstance(content_type, ContentTypeForeignKeyWidget)
    assert isinstance(content_types, ContentTypeManyToManyWidget)
    assert not isinstance(content_type, XrefWidgetMixin) and not isinstance(content_types, XrefWidgetMixin)
    assert isinstance(parent, XrefForeignKeyWidget) and parent.ledger_model is ledger
    assert isinstance(AngeeResource.get_m2m_widget(Group._meta.get_field("permissions"))(), XrefManyToManyWidget)
    with pytest.raises(ValueError, match="model labels must be strings"):
        content_type.clean(5)


@pytest.mark.django_db
def test_content_type_relations_load_from_model_labels(tmp_path: Path) -> None:
    """A FK takes one label and an M2M a list or scalar, beside an ordinary xref relation."""

    listed_row = {
        "_xref": "listed",
        "name": "Listed",
        "content_type": "auth.Group",
        "content_types": ["auth.Group", "auth.permission"],
    }
    scalar_row = {"_xref": "scalar", "name": "Scalar", "content_types": "auth.Group", "parent": "resource_addon.listed"}
    owner = _content_type_seed(tmp_path, [listed_row, scalar_row])
    ledger = apps.get_model("resources", "Resource")
    group, permission = (ContentType.objects.get_for_model(model) for model in (Group, Permission))

    with system_context(reason="content-type label seed"):
        result = ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])
        listed = ContentTypeRow._default_manager.get(name="Listed")
        scalar = ContentTypeRow._default_manager.get(name="Scalar")

        assert result.created == 2
        assert listed.content_type == group
        assert set(listed.content_types.all()) == {group, permission}
        assert scalar.content_type is None
        assert list(scalar.content_types.all()) == [group]
        assert scalar.parent == listed


@pytest.mark.django_db
@pytest.mark.parametrize("column", ["content_type", "content_types"])
def test_unknown_content_type_label_fails_its_row(tmp_path: Path, column: str) -> None:
    """An unknown label fails the load through the native row diagnostics, naming the row and value."""

    known_row = {"_xref": "known", "name": "Known", column: "auth.Group"}
    broken_row = {"_xref": "broken", "name": "Broken", column: "auth.Missing"}
    owner = _content_type_seed(tmp_path, [known_row, broken_row])
    ledger = apps.get_model("resources", "Resource")

    with system_context(reason="unknown content-type label"):
        with pytest.raises(ResourceLoadError) as raised:
            ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])

        message = str(raised.value)
        assert "Unknown model label 'auth.Missing'." in message
        assert ": 2: " in message and "'_xref': 'broken'" in message
        assert not ContentTypeRow._default_manager.exists()
        assert not ledger.objects.filter(source_addon=owner.name).exists()


@pytest.mark.django_db
def test_content_type_label_rows_hash_labels_not_ids(tmp_path: Path) -> None:
    """Replays write nothing, and the same seed hashes the same under other content-type ids."""

    label = ContentTypeRow._meta.label
    row = {"_xref": "row", "name": "Row", "content_type": label, "content_types": [label, "auth.Group"]}
    owner = _content_type_seed(tmp_path, [row])
    ledger = apps.get_model("resources", "Resource")
    tables = tuple(
        connection.ops.quote_name(model._meta.db_table)
        for model in (ContentTypeRow, ContentTypeRow.content_types.through, ledger)
    )

    try:
        with system_context(reason="content-type label hashes"):
            ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])
            seeded_hash = ledger.objects.get(source_addon=owner.name, xref="row").content_hash
            with CaptureQueriesContext(connection) as queries:
                replay = ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])

            assert (replay.loaded, replay.skipped) == (0, 1)
            assert not [
                query["sql"]
                for query in queries
                if statement_startswith(query["sql"], ("INSERT", "UPDATE", "DELETE"))
                and any(table in query["sql"] for table in tables)
            ]

            # A fresh database assigns the same label another content-type id; the
            # savepoint gives the session's ids back.
            with transaction.atomic():
                previous_id = ContentType.objects.get_for_model(ContentTypeRow).pk
                ledger.objects.filter(source_addon=owner.name).delete()
                ContentTypeRow._default_manager.all().delete()
                Permission.objects.filter(content_type_id=previous_id).delete()
                # A content-type delete through the ORM collects every registered model
                # relating to content types, including other modules' unmigrated test models.
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"DELETE FROM {connection.ops.quote_name(ContentType._meta.db_table)} WHERE id = %s",
                        [previous_id],
                    )
                ContentType.objects.clear_cache()
                ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])

                assert ContentTypeRow._default_manager.values_list("content_type", flat=True).get() != previous_id
                assert ledger.objects.get(source_addon=owner.name, xref="row").content_hash == seeded_hash
                transaction.set_rollback(True)
    finally:
        # Later tests start from the session's warm content-type cache.
        prime_content_types()


@pytest.mark.django_db
def test_to_field_foreign_key_stores_and_renders_its_target_column(tmp_path: Path) -> None:
    """An xref names a ``to_field`` foreign key's row by its target column; an ordinary one keeps the pk."""

    (tmp_path / "resources").mkdir()
    for name, model, rows in (
        ("kinds.yaml", ActivityType, [{"xref": "follow_up", "fields": {"key": "follow-up", "name": "Follow up"}}]),
        ("tasks.yaml", Task, [
            {"xref": "plan", "fields": {"title": "Plan the visit"}},
            {"xref": "ring", "fields": {
                "title": "Ring back", "parent": "resource_addon.plan",
            }},
        ]),
        ("activities.yaml", Activity, [{"xref": "call", "fields": {
            "title": "Call", "parent": "resource_addon.ring", "activity_type": "resource_addon.follow_up",
        }}]),
    ):
        payload = {"_meta": {"model": model._meta.label}, "rows": rows}
        (tmp_path / "resources" / name).write_text(yaml.safe_dump(payload), encoding="utf-8")
    owner = addon(tmp_path, manifest={"master": (
        {"path": "kinds.yaml"}, {"path": "tasks.yaml"}, {"path": "activities.yaml"},
    )})
    ledger = apps.get_model("resources", "Resource")

    with system_context(reason="test.resources.to_field_load"):
        result = ledger.objects.load_addons((owner,), tiers=[Resource.Tier.MASTER])
        kind = ActivityType.objects.get(key="follow-up")
        plan, ring = (Task.objects.get(title=title) for title in ("Plan the visit", "Ring back"))
        activity = Activity.objects.get(title="Call")

    assert result.created == 4
    assert (activity.activity_type_id, ring.parent_id) == ("follow-up", plan.pk)
    aliases = {"resource_addon": owner.name, owner.name: owner.name}
    source = entry(tmp_path, {"path": "activities.yaml"}, owner=owner)
    resource = build_resource(Activity, source, ledger_model=ledger, addon_aliases=aliases)
    task_resource = build_resource(Task, entry(tmp_path, {"path": "tasks.yaml"}, owner=owner),
                                   ledger_model=ledger, addon_aliases=aliases)
    # Export renders the stored columns, so the row round-trips to what the xref resolved.
    assert resource.fields["activity_type"].export(activity) == "follow-up"
    assert task_resource.fields["parent"].export(ring) == plan.pk
    # A widget bound to the relation itself (no ``_id`` attribute) returns the row and renders its key.
    widget = AngeeResource.get_fk_widget(Activity._meta.get_field("activity_type"))()
    widget.ledger_model, widget.addon_aliases = ledger, aliases
    xref_row = {"activity_type": "resource_addon.follow_up"}
    with system_context(reason="test.resources.to_field_widget"):
        assert widget.clean(xref_row["activity_type"]) == kind
        assert resource._row_matches_condition(xref_row, models.Q(activity_type=kind))
    assert widget.render(kind) == "follow-up"


@pytest.mark.django_db(transaction=True)
def test_grant_on_mti_child_lands_on_every_identity(tmp_path: Path) -> None:
    """A grant on an MTI child row lands on every REBAC identity it IS-A.

    ``MtiChild`` IS-A ``MtiParent`` (shared primary key), so a ``reader`` grant on
    the child materializes a tuple on both the child type and each REBAC-registered
    parent type — and a ``read`` passes whether the row is reached as the child or
    through a foreign key typed to the parent (the edge the parent-typed FK scopes).
    A plain (non-MTI) grant still writes exactly one tuple.
    """

    from django.contrib.auth import get_user_model
    from rebac import ObjectRef, to_object_ref, to_subject_ref
    from rebac.backends import backend
    from rebac.models import active_relationship_model
    from rebac.resources import model_resource_type
    from tests.mtidemo.models import MtiChild, MtiParent

    class MtiGrantLedger(Resource):
        """Concrete resource ledger for the MTI grant test."""

        class Meta(Resource.Meta):
            """Django model options for the test ledger."""

            app_label = "base"
            abstract = False

    aliases = {"tests.resource_addon": "tests.resource_addon", "resource_addon": "tests.resource_addon"}
    user_model = get_user_model()
    with model_tables((MtiGrantLedger,)):
        # Grants are checked on read against the session's composed REBAC schema.
        with system_context(reason="mti grant setup"):
            child = MtiChild.objects.create(title="Acme", detail="org")
            plain = MtiParent.objects.create(title="Plain")
            reader = user_model.objects.create(username="mti-reader")
            outsider = user_model.objects.create(username="mti-outsider")
        for row, xref in ((child, "child"), (plain, "plain"), (reader, "reader")):
            with system_context(reason="test.resources.ledger_seed"):
                MtiGrantLedger.objects.create(
                    source_addon="tests.resource_addon",
                    source_path="grants/010_demo.yaml",
                    tier=Resource.Tier.DEMO,
                    xref=xref,
                    content_hash="sha256:x",
                    target_model=type(row)._meta.label,
                    target_id=row.public_id,
                )
        entry = ResourceEntry.from_declaration(
            addon(tmp_path), "demo", {"path": "grants/010_demo.yaml", "kind": "grants"}
        )

        def _grant_row(xref: str, index: int) -> GrantRow:
            return GrantRow(
                entry=entry,
                resource=f"resource_addon.{xref}",
                relation="reader",
                subject="resource_addon.reader",
                index=index,
            )

        rows = (_grant_row("child", 1), _grant_row("plain", 2))
        with system_context(reason="mti grant materialize"):
            created, skipped = materialize_grant_groups(
                (GrantGroup(entry=entry, rows=rows),),
                ledger_model=MtiGrantLedger,
                addon_aliases=aliases,
            )

        # The child grant expands to two identities (child + parent); the plain grant
        # to one — three tuples materialize for the two grant rows.
        assert (created, skipped) == (3, 0)

        relationships = active_relationship_model()
        subject = to_subject_ref(reader)
        child_as_child = to_object_ref(child)
        parent_type = model_resource_type(MtiParent)
        assert parent_type is not None
        child_as_parent = ObjectRef(parent_type, child_as_child.resource_id)
        plain_ref = to_object_ref(plain)

        def _reader_tuple(resource: ObjectRef) -> bool:
            return relationships._default_manager.filter(
                resource_type=resource.resource_type,
                resource_id=resource.resource_id,
                relation="reader",
                subject_type=subject.subject_type,
                subject_id=subject.subject_id,
            ).exists()

        with system_context(reason="mti grant tuple assertions"):
            # The child grant lands on both identities the child row carries.
            assert _reader_tuple(child_as_child)
            assert _reader_tuple(child_as_parent)
            # The plain (non-MTI) grant writes exactly its one identity — no change.
            assert _reader_tuple(plain_ref)
            assert (
                relationships._default_manager.filter(resource_id=plain_ref.resource_id, relation="reader").count() == 1
            )

        # The subject reads the child row both as the child and through the parent
        # type a foreign key would scope on; the plain row reads through its type.
        for resource in (child_as_child, child_as_parent, plain_ref):
            assert backend().has_access(subject=subject, action="read", resource=resource)
        # No grant, no parent-typed read — the materialized tuple is what opens the edge.
        assert not backend().has_access(subject=to_subject_ref(outsider), action="read", resource=child_as_parent)
