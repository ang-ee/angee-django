"""Dashboard factories and authored verbs adopt the shared persistence rules."""

from unittest.mock import Mock

import pytest
from django.core.exceptions import ValidationError
from rebac import PermissionDenied, actor_context, system_context

from angee.base.models.locks import StaleRevisionError
from angee.dashboards import models as dashboard_models
from angee.dashboards.models import DashboardConflictError, canonical_dashboard_snapshot
from angee.dashboards.tests.test_dashboards import DashboardTarget
from angee.graphql.schema import GraphQLSchemas
from angee.iam.testing import create_user
from angee.provenance.context import changeset_model

pytestmark = pytest.mark.django_db


def test_personal_idempotency_replays_within_owner_scope():
    first, second = create_user("first"), create_user("second")
    with actor_context(first):
        created = DashboardTarget.objects.create_personal(first, name="Original", idempotency_key="request")
        replay = DashboardTarget.objects.create_personal(first, name="Original", idempotency_key="request")
        assert (replay.pk, replay.name, replay.revision) == (created.pk, "Original", 1)
        claim = changeset_model()._base_manager.get(key="request", created_object_id=str(created.pk))
        assert claim.created_row.pk == created.pk
    with actor_context(second):
        separate = DashboardTarget.objects.create_personal(second, name="Separate", idempotency_key="request")
        assert separate.pk != created.pk


def test_personal_creation_still_validates_key_field_length():
    owner = create_user("owner")
    with actor_context(owner):
        with pytest.raises(ValidationError) as caught:
            DashboardTarget.objects.create_personal(owner, name="Original", idempotency_key="x" * 129)
        assert "idempotency_key" in caught.value.message_dict
        assert not DashboardTarget.objects.exists()


def test_shared_trash_bumps_the_revision_once_per_change_and_refuses_a_repeat():
    """The shared trash owner moves a personal dashboard; each change counts one revision."""

    owner = create_user("owner")
    with actor_context(owner):
        row = DashboardTarget.objects.create_personal(owner, name="Original", idempotency_key="request")
        row.trash()
        assert (row.is_trashed, row.revision) == (True, 2)
        with pytest.raises(ValidationError):
            row.trash()
        assert DashboardTarget._base_manager.get(pk=row.pk).revision == 2
        row.restore()
        assert (row.is_trashed, row.revision) == (False, 3)


def test_snapshot_update_bumps_once_and_missing_or_stale_expectation_keeps_content(monkeypatch):
    # This empty snapshot names no composed GraphQL resources (the same seam
    # used by the dashboard resource-reload test under bare test settings).
    monkeypatch.setattr(GraphQLSchemas, "resources", lambda self, name: ())
    owner = create_user("owner")
    with actor_context(owner):
        row = DashboardTarget.objects.create_personal(owner, name="Original", idempotency_key="request")
        arguments = {
            "scope": "personal", "scope_key": None, "persisted_id": row.pk,
            "snapshot": {"schemaVersion": 1, "columns": 6, "widgets": []},
        }
        updated = DashboardTarget.objects.save_snapshot(owner, expected_revision=1, **arguments)
        assert (updated.columns, updated.revision) == (6, 2)
        with pytest.raises(DashboardConflictError) as missing:
            DashboardTarget.objects.save_snapshot(owner, expected_revision=None, **arguments)
        assert missing.value.current_revision == 2
        with pytest.raises(StaleRevisionError) as stale:
            DashboardTarget.objects.save_snapshot(owner, expected_revision=1, **arguments)
        assert stale.value.current == 2
        row.refresh_from_db()
        assert (row.columns, row.revision) == (6, 2)


def test_reset_rejects_stale_revision_before_deleting_the_scoped_dashboard():
    owner = create_user("owner")
    with system_context(reason="test.dashboard.scoped"):
        row = DashboardTarget.objects.create(owner=owner, scope="addon", scope_key="demo", name="Scoped")
        row.save()
    with actor_context(owner):
        with pytest.raises(StaleRevisionError) as caught:
            row.reset_snapshot(expected_revision=1)
        assert caught.value.current == 2
        assert DashboardTarget.objects.filter(pk=row.pk).exists()
        row.reset_snapshot(expected_revision=2)
        assert not DashboardTarget.objects.filter(pk=row.pk).exists()


def test_reset_refuses_a_personal_dashboard_and_another_owner():
    owner, other = create_user("owner"), create_user("other")
    with system_context(reason="test.dashboard.scoped"):
        scoped = DashboardTarget.objects.create(owner=owner, scope="addon", scope_key="demo", name="Scoped")
    with actor_context(owner):
        personal = DashboardTarget.objects.create_personal(owner, name="Mine", idempotency_key="mine")
        with pytest.raises(PermissionDenied):
            personal.reset_snapshot(expected_revision=personal.revision)
    with actor_context(other), pytest.raises(PermissionDenied):
        scoped.reset_snapshot(expected_revision=scoped.revision)
    assert DashboardTarget._base_manager.filter(pk__in=(scoped.pk, personal.pk)).count() == 2


def _widget(widget_id: str, **fields):
    return {
        "schemaVersion": 1, "id": widget_id, "kind": "panel", "kindVersion": 1, "title": "Panel",
        "data": {"shape": "none", "binding": {"dashboardKey": "demo", "widgetId": widget_id}},
        "options": {}, "x": 0, "y": 0, "w": 3, "h": 2, "isArchived": False, **fields,
    }


def test_copy_keeps_the_displayed_widgets_and_replays_the_persisted_copy(monkeypatch):
    monkeypatch.setattr(GraphQLSchemas, "resources", lambda self, name: ())
    owner = create_user("copy-owner")
    shown = [
        _widget("declared", definitionRef="demo/newer", data={"shape": "none"}),
        _widget("authored", kind="authored", x=3),
        _widget("legacy-panel", y=2),
    ]
    displayed = {"schemaVersion": 1, "columns": 6, "widgets": [*shown, _widget("removed", isArchived=True)]}
    with actor_context(owner):
        source = DashboardTarget.objects.create_personal(owner, name="Source", idempotency_key="source")
        copied = DashboardTarget.objects.duplicate_personal(
            owner, source=source, name="Copy", idempotency_key="copy", snapshot=displayed
        )
        assert source.snapshot()["widgets"] == []
        expected = [
            {key: value for key, value in {**widget, "id": f"copy-{index}"}.items() if key != "definitionRef"}
            for index, widget in enumerate(shown, start=1)
        ]
        assert copied.snapshot()["widgets"] == expected
        replay = DashboardTarget.objects.duplicate_personal(
            owner, source=source, name="Copy", idempotency_key="copy",
            snapshot={"schemaVersion": 1, "columns": 12, "widgets": []},
        )
        assert (replay.pk, replay.revision, replay.snapshot()) == (copied.pk, copied.revision, copied.snapshot())


@pytest.mark.parametrize(
    ("kind", "data", "message"),
    [
        ("authored", {"shape": "none"}, "requires a binding"),
        ("authored", {"shape": "value", "source": {"resource": "iam.User"}}, "requires a binding"),
        ("panel", {"shape": "none", "source": {"resource": "iam.User"}}, "accepts only shape"),
        ("panel", {"shape": "none", "binding": {"dashboardKey": "demo", "widgetId": ""}}, "requires a binding"),
    ],
)
def test_snapshot_rejects_malformed_source_free_widget(kind: str, data: dict[str, object], message: str) -> None:
    snapshot = {
        "schemaVersion": 1, "columns": 6, "widgets": [_widget("panel", kind=kind, data=data)],
    }
    with pytest.raises(ValidationError, match=message):
        canonical_dashboard_snapshot(snapshot)


def test_copy_requires_a_readable_source_and_rolls_back_an_invalid_snapshot(monkeypatch):
    monkeypatch.setattr(GraphQLSchemas, "resources", lambda self, name: ())
    owner, outsider = create_user("copy-owner"), create_user("copy-outsider")
    empty = {"schemaVersion": 1, "columns": 6, "widgets": []}
    with actor_context(owner):
        source = DashboardTarget.objects.create_personal(owner, name="Source", idempotency_key="source")
    with actor_context(outsider), pytest.raises(PermissionDenied):
        DashboardTarget.objects.duplicate_personal(
            outsider, source=source, name="Unreadable", idempotency_key="unreadable", snapshot=empty
        )
    unavailable = {"shape": "value", "source": {"resource": "unavailable.Model"}}
    invalid = {**empty, "widgets": [{**_widget("bad-query"), "kind": "number", "data": unavailable}]}
    with actor_context(owner):
        with pytest.raises(ValidationError, match="unknown console resource"):
            DashboardTarget.objects.duplicate_personal(
                owner, source=source, name="Invalid", idempotency_key="invalid", snapshot=invalid
            )
        assert list(DashboardTarget.objects.values_list("name", flat=True)) == ["Source"]
        assert not changeset_model()._base_manager.filter(key="invalid").exists()


def test_catalogue_lists_personal_owned_and_installed_dashboards():
    owner, other = create_user("catalogue-owner"), create_user("catalogue-other")
    with system_context(reason="test.dashboard.catalogue"):
        owned = DashboardTarget.objects.create(owner=owner, scope="addon", scope_key="owned", name="Owned")
        baseline = DashboardTarget.objects.create(
            owner=None, is_baseline=True, scope="addon", scope_key="base", name="Base"
        )
        DashboardTarget.objects.create(owner=other, scope="addon", scope_key="foreign", name="Foreign")
    with actor_context(owner):
        personal = DashboardTarget.objects.create_personal(owner, name="Mine", idempotency_key="mine")
        listed = list(DashboardTarget.objects.catalogue(owner).values_list("pk", flat=True))
    # The public id encodes the primary key, so its ordering is the key's.
    assert listed == sorted((owned.pk, baseline.pk, personal.pk))


def test_snapshot_validates_widget_queries_only_once_the_write_is_decided(monkeypatch):
    """A caller who may not edit the dashboard is refused before any of its widget queries is compiled."""

    monkeypatch.setattr(GraphQLSchemas, "resources", lambda self, name: ())
    owner, other = create_user("snapshot-owner"), create_user("snapshot-other")
    with actor_context(owner):
        row = DashboardTarget.objects.create_personal(owner, name="Mine", idempotency_key="mine")
    spy = Mock()
    monkeypatch.setattr(dashboard_models, "validate_dashboard_queries", spy)

    with actor_context(other), pytest.raises(PermissionDenied):
        DashboardTarget.objects.save_snapshot(
            other, scope="personal", scope_key=None, persisted_id=row.pk, expected_revision=row.revision,
            snapshot={"schemaVersion": 1, "columns": 6, "widgets": []},
        )

    spy.assert_not_called()
