"""Marketplace source console mutations — ``addSource`` + ``scan``.

The VCS marketplace tier contributes two admin-gated source controls onto the
platform console, composing integrate's existing owners (it never re-implements
bridge/repo creation or metadata projection):

- ``addSource`` inventories a repository on an existing ``VcsBridge``
  (``import_repository``) and points an addon ``Source`` at it;
- ``scan`` runs ``Source.refresh()`` (→ ``AddonCatalog.sync_from_source``), which
  projects built wheel metadata into the one ``platform.Addon`` marketplace registry.

Driven over the native local VCS backend with already-built wheel fixtures, the
same path the ``marketplace sync`` command and integrate's ``refresh_source`` use.
"""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context

from angee.base.testing.tables import store_column
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.documents import result_data as _data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_platform_admin as _platform_admin
from angee.integrate.testing.records import make_integration
from angee.integrate_vcs.backend import RepoDescriptor
from angee.platform_integrate_vcs.tests.wheel_fixtures import write_wheel

Repository = apps.get_model("integrate_vcs", "Repository")
Source = apps.get_model("integrate_vcs", "Source")

User = get_user_model()
platform_schema = importlib.import_module("angee.platform.schema")
vcs_schema = importlib.import_module("angee.platform_integrate_vcs.schema")
Addon = apps.get_model("platform", "Addon")
VcsBridge = apps.get_model("integrate_vcs", "VcsBridge")

_ADD_SOURCE = """
mutation AddSource($data: AddonSourceInput!) {
  add_source(data: $data) { ok message }
}
"""
_SCAN = "mutation($id: ID!){ scan(source_id: $id){ ok message } }"


def _bridge(root: Path) -> Any:
    """Create a native local VCS bridge for the fixture repository."""

    return make_integration(
        "mkt",
        model=VcsBridge,
        backend_class="local",
        config={"local_root": str(root), "local_name": "acme/addons", "local_org": "acme"},
    )


def test_add_source_inventories_the_repo_and_points_an_addon_source_at_it(
    db: None, tmp_path: Path,
) -> None:
    """``addSource`` imports the repo and creates one ``Source(kind="addon")``."""

    del db
    bridge = _bridge(tmp_path)
    admin = _platform_admin("add-source-admin")

    result = _data(
        execute_schema(
            _schema(),
            _ADD_SOURCE,
            {"data": {"vcs_bridge_id": _public_id(bridge), "name": "acme/addons", "path": "src"}},
            user=admin
        )
    )["add_source"]

    assert result["ok"] is True
    assert "acme/addons" in result["message"]
    with system_context(reason="test.marketplace.add_source.verify"):
        repository = Repository.objects.get(name="acme/addons")
        source = Source.objects.get(repository=repository)
    assert (source.kind, source.path) == ("addon", "src")


def test_scan_prepares_native_package_metadata_into_the_registry(
    db: None, tmp_path: Path,
) -> None:
    """``scan`` projects an already-built wheel into a REMOTE ``platform.Addon`` row."""

    del db
    write_wheel(
        tmp_path / "src/angee_demo.whl", "angee.demo", "angee-demo",
        requirements=("angee-platform",), description="A demo addon.",
    )
    bridge = _bridge(tmp_path)
    admin = _platform_admin("scan-admin")
    _data(
        execute_schema(
            _schema(),
            _ADD_SOURCE,
            {"data": {"vcs_bridge_id": _public_id(bridge), "name": "acme/addons", "path": "src"}},
            user=admin
        )
    )
    with system_context(reason="test.marketplace.scan.lookup"):
        source = Source.objects.get(kind="addon")

    result = _data(execute_schema(_schema(), _SCAN, {"id": _public_id(source)}, user=admin))["scan"]

    assert result["ok"] is True
    assert "1 addon" in result["message"]
    with system_context(reason="test.marketplace.scan.verify"):
        row = Addon.objects.get(name="angee.demo")
    assert str(row.source) == Addon.AddonSource.REMOTE
    assert row.vcs_path == "src/angee_demo.whl"
    assert row.distribution == "angee-demo"
    assert row.description == "A demo addon."
    assert row.depends_on == ["angee.platform"]


def test_scan_refuses_a_non_addon_source(
    db: None, tmp_path: Path,
) -> None:
    """``scan`` of a non-addon source kind is reported, never dispatched."""

    del db
    bridge = _bridge(tmp_path)
    admin = _platform_admin("scan-wrong-kind-admin")
    with system_context(reason="test.marketplace.scan.template_seed"):
        repository = Repository.objects.add(bridge, RepoDescriptor(org="acme", name="acme/addons", remote="r"))
        source = Source.objects.create(repository=repository, kind="template", path="templates")

    result = _data(execute_schema(_schema(), _SCAN, {"id": _public_id(source)}, user=admin))["scan"]

    assert result["ok"] is False
    assert "not an addon source" in result["message"].lower()


def test_add_source_denies_a_non_admin(
    db: None, tmp_path: Path,
) -> None:
    """The REBAC admin gate denies a non-admin actor."""

    del db
    bridge = _bridge(tmp_path)
    plain = User.objects.create_user(username="mkt-plain", password="mkt-plain")

    result = execute_schema(
        _schema(),
        _ADD_SOURCE,
        {"data": {"vcs_bridge_id": _public_id(bridge), "name": "acme/addons", "path": "src"}},
        user=plain
    )

    assert result.errors is not None
    with system_context(reason="test.marketplace.deny.verify"):
        assert not Source.objects.filter(kind="addon").exists()


def test_grouping_addons_by_a_category_no_longer_offered_is_refused_publicly_in_words(
    db: None, caplog: pytest.LogCaptureFixture,
) -> None:
    """An ordinary choices column answers as an implementation key does: public words naming the column.

    It is a refusal, so it leaves no log record: the library's message, which names the stored value, and the
    request's variables read to name the column reach no record.
    """

    del db
    admin = _platform_admin("vanished-category-grouper")
    with system_context(reason="test.marketplace.groups.category"):
        addon = Addon.objects.create(name="example.vanished", distribution="example-vanished")
    store_column(Addon, addon.pk, "category", "vanished")

    with caplog.at_level(logging.DEBUG):
        caplog.clear()
        result = execute_schema(
            _schema(), "query($by: [platformAddonsgroupbyspec!]!) { platform_addons_groups(group_by: $by) "
            "{ aggregate { count } } }", {"by": [{"field": "CATEGORY"}]}, user=admin,
        )

    assert [record for record in caplog.records if record.name.startswith(("angee", "strawberry"))] == []
    assert "vanished" not in caplog.text
    assert result.data is None
    assert [(error.message, error.extensions) for error in result.errors or []] == [(
        "A record holds a category that is no longer offered, "
        "so this list cannot be grouped by it until that is resolved.",
        {"code": "BAD_USER_INPUT", "kind": "refusal"},
    )]


def _schema() -> Any:
    """Build the merged platform + VCS-marketplace ``console`` schema for these tests."""

    addons = [
        SchemaAddon({"console": {key: tuple(module.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS}})
        for module in (platform_schema, vcs_schema)
    ]
    return GraphQLSchemas(addons).build("console")


def _public_id(value: Any) -> str:
    """Return the public id mutations resolve for ``value``."""

    return str(getattr(value, "sqid", value))
