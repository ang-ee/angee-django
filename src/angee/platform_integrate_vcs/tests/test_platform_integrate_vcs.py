"""Built artifacts reconcile through native metadata; source never executes."""

from __future__ import annotations

import sys
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from pydantic import BaseModel
from rebac import system_context

from angee.base.testing.packages import make_addon
from angee.base.testing.queries import statement_startswith
from angee.integrate.testing.records import make_integration
from angee.integrate_vcs.backend import RepoDescriptor, VCSBackend, source_path, tree_entries
from angee.platform import models as platform_models
from angee.platform.discovery import facts_from_distribution, installed_entry_points
from angee.platform.testing import catalogue_package
from angee.platform_integrate_vcs import catalog
from angee.platform_integrate_vcs.tests.wheel_fixtures import write_wheel

Addon = apps.get_model("platform", "Addon")
Repository = apps.get_model("integrate_vcs", "Repository")
Source = apps.get_model("integrate_vcs", "Source")
VcsBridge = apps.get_model("integrate_vcs", "VcsBridge")

pytestmark = pytest.mark.django_db(transaction=True)


class CatalogueBackend(VCSBackend):
    """Binary remote transport over test-authored, already built artifacts."""

    key = "local"

    class Config(BaseModel):
        fixture_root: str

    config_model = Config

    def ls_repos(self, *, org=""):
        return [RepoDescriptor(name="catalogue", org="tests", remote="https://example.com/catalogue.git")]

    def rev_parse(self, repository, ref):
        return "a" * 40

    def ls_tree(self, repository, *, ref, path, recursive=False):
        assert ref == "a" * 40
        return tree_entries(Path(self.bridge.config["fixture_root"]), path=path, recursive=recursive)

    def cat_file(self, repository, *, ref, path):
        assert ref == "a" * 40
        assert not connection.in_atomic_block
        return source_path(Path(self.bridge.config["fixture_root"]), path).read_bytes()

    def materialize(self, *args, **kwargs):
        raise AssertionError("Catalogue may not materialize source")


@pytest.fixture
def catalog_source(db, tmp_path, settings):
    settings.ANGEE_VCS_BACKEND_CLASSES = {
        **settings.ANGEE_VCS_BACKEND_CLASSES, "local": f"{__name__}.CatalogueBackend",
    }
    artifact = write_wheel(
        tmp_path / "addons/base/base.whl", requirements=("angee-iam", "catalog-remote-dependency"),
        description="Remote declaration", keywords=("catalogue",), category="Integration",
    )
    write_wheel(tmp_path / "addons/dependency/dependency.whl", "catalog_remote.dependency", "catalog-remote-dependency")
    bridge = make_integration(
        "addon-catalog", model=VcsBridge, backend_class="local", config={"fixture_root": str(tmp_path)},
    )
    bridge.discover_repositories()
    with system_context(reason="tests.catalogue.source"):
        source = Source.objects.create(repository=Repository.objects.get(name="catalogue"), kind="addon", path="addons")
    return source, artifact


def snapshot():
    with system_context(reason="tests.catalogue.snapshot"):
        return list(Addon.objects.order_by("pk").values())


def test_remote_catalogue_reconciles_native_metadata_and_retains_removed_artifacts(catalog_source, monkeypatch):
    source, artifact = catalog_source
    monkeypatch.setattr("angee.platform_integrate_vcs.models.available_addons", lambda: {})
    assert source.refresh() == 2
    with system_context(reason="tests.catalogue.read"):
        row = Addon.objects.get(name="catalog_remote.base")
        assert row.distribution == "catalog-remote-base" and row.namespace == "catalog_remote"
        assert row.description == "Remote declaration" and row.keywords == ["catalogue"]
        assert row.category == "Integration" and row.depends_on == ["angee.iam", "catalog_remote.dependency"]
        assert row.vcs_path == "addons/base/base.whl" and row.source == Addon.AddonSource.REMOTE
        assert row.state == Addon.AddonState.DISABLED
    artifact.unlink()
    assert source.refresh() == 1
    with system_context(reason="tests.catalogue.removed"):
        row.refresh_from_db()
        assert row.state == Addon.AddonState.REMOVED and row.description == "Remote declaration"


@pytest.mark.parametrize("origin", [Addon.AddonSource.LOCAL, Addon.AddonSource.INSTALLED])
def test_installed_metadata_precedes_artifacts_until_the_distribution_disappears(catalog_source, monkeypatch, origin):
    source, _artifact = catalog_source
    manifest = catalogue_package("catalog_remote.base", description="Installed metadata", depends_on=("local.dep",))
    with system_context(reason="tests.catalogue.installed_fixture"):
        row = Addon.objects.create(
            name=manifest["name"], distribution=manifest["distribution"], description="Installed metadata",
            source=origin, state=Addon.AddonState.ENABLED, forced=True, model_count=2,
        )
    monkeypatch.setattr("angee.platform_integrate_vcs.models.available_addons", lambda: {row.name: (manifest, None)})
    source.refresh()
    with system_context(reason="tests.catalogue.precedence"):
        row.refresh_from_db()
        assert (row.description, row.source, row.state) == ("Installed metadata", origin, Addon.AddonState.ENABLED)
        assert row.vcs_source_id == source.pk and row.model_count == 2
    monkeypatch.setattr("angee.platform_integrate_vcs.models.available_addons", lambda: {})
    source.refresh()
    with system_context(reason="tests.catalogue.became_remote"):
        row.refresh_from_db()
        assert row.description == "Remote declaration" and row.model_count == 0 and not row.forced
        assert row.source == Addon.AddonSource.REMOTE and row.state == Addon.AddonState.DISABLED


def test_built_dynamic_identity_and_packaged_capabilities_are_authoritative(catalog_source):
    source, artifact = catalog_source
    write_wheel(
        artifact.parent / "notes.whl", "catalogue.integrate_notes", "catalogue-integrate-notes",
        description="Native dynamic metadata", keywords=("native", "notes"), code=True,
        document='[project]\nname="not-the-distribution-identity"\ndynamic=["entry-points"]\n'
                 '[tool.angee.platform]\ncategory="Data"\n',
    )
    write_wheel(artifact.parent / "ordinary.whl", None, "ordinary-library")
    assert source.refresh() == 3
    with system_context(reason="tests.catalogue.dynamic"):
        row = Addon.objects.get(name="catalogue.integrate_notes")
        assert row.distribution == "catalogue-integrate-notes" and row.category == "Data"
        assert row.description == "Native dynamic metadata" and row.keywords == ["native", "notes"]
        assert not Addon.objects.filter(distribution="ordinary-library").exists()
    assert "catalogue.integrate_notes" not in sys.modules


@pytest.mark.parametrize("dependency_first", [False, True])
def test_retained_requirements_reproject_across_sources(catalog_source, dependency_first):
    source, artifact = catalog_source
    write_wheel(artifact, "example.root", "example-root", requirements=("example-foo-bar>=1",))
    (artifact.parents[1] / "dependency/dependency.whl").unlink()
    root = artifact.parents[2]
    dependency = write_wheel(root / "second/dependency.whl", "example.foo_bar", "example-foo-bar")
    with system_context(reason="tests.catalogue.second_source"):
        second = Source.objects.create(repository=source.repository, kind="addon", path="second")
    first, last = (second, source) if dependency_first else (source, second)
    assert first.refresh() == last.refresh() == 1
    with system_context(reason="tests.catalogue.dependency"):
        row = Addon.objects.get(name="example.root")
        assert row.depends_on == ["example.foo_bar"]
        assert Addon.objects.get(name="example.foo_bar").depended_by == ["example.root"]
    write_wheel(dependency, "example.foo_bar", "example-foo-bar", requirements=("unavailable-package",))
    assert second.refresh() == 1


@pytest.mark.parametrize("collision", ["distribution", "app"])
def test_native_identity_collisions_write_neither_catalogue_nor_timestamp(catalog_source, collision):
    source, artifact = catalog_source
    write_wheel(artifact, "example.one", "example-one")
    write_wheel(artifact.parents[1] / "dependency/dependency.whl",
                "example.two" if collision == "distribution" else "example.one",
                "example-one" if collision == "distribution" else "example-two")
    before = snapshot()
    with CaptureQueriesContext(connection) as queries, pytest.raises(ImproperlyConfigured):
        source.refresh()
    assert not [query for query in queries
                if statement_startswith(query["sql"].lstrip().upper(), ("INSERT", "UPDATE", "DELETE"))
                and any(f'"{model._meta.db_table}"' in query["sql"] for model in (Addon, Source))]
    assert snapshot() == before


@pytest.mark.parametrize("same_identity", [False, True])
def test_another_source_cannot_take_live_catalogue_ownership(catalog_source, same_identity):
    source, artifact = catalog_source
    assert source.refresh() == 2
    with system_context(reason="tests.catalogue.competing_source"):
        second = Source.objects.create(repository=source.repository, kind="addon", path="other")
    write_wheel(artifact.parents[2] / "other/competing.whl", "catalog_remote.base",
                "catalog-remote-base" if same_identity else "different-provider")
    before = snapshot()
    with pytest.raises(ImproperlyConfigured, match="already owned|Conflicting catalogue identity"):
        second.refresh()
    assert snapshot() == before


def test_installed_and_artifact_identity_share_one_row(catalog_source):
    source, artifact = catalog_source
    facts = facts_from_distribution(installed_entry_points()["angee.iam"].dist)
    write_wheel(artifact, facts["name"], facts["distribution"])
    assert source.refresh() == 2
    with system_context(reason="tests.catalogue.native_installed"):
        row = Addon.objects.get(name="angee.iam")
        assert row.vcs_source_id == source.pk and row.distribution == facts["distribution"]
        assert Addon.objects.filter(name="angee.iam").count() == 1


@pytest.mark.parametrize("failure", ["invalid", "unavailable", "oversized", "source_only"])
def test_bad_or_unavailable_artifacts_preserve_rows_and_timestamp(catalog_source, monkeypatch, failure):
    source, artifact = catalog_source
    source.refresh()
    before, timestamp = snapshot(), source.last_synced_at
    if failure == "invalid":
        artifact.write_bytes(b"not a wheel")
    elif failure == "unavailable":
        def unavailable(*args, **kwargs):
            raise OSError("offline")
        monkeypatch.setattr(CatalogueBackend, "cat_file", unavailable)
    elif failure == "oversized":
        monkeypatch.setattr(catalog, "MAX_CATALOGUE_BYTES", 1)
    else:
        artifact.unlink()
        (artifact.parents[1] / "dependency/dependency.whl").unlink()
        (artifact.parent / "pyproject.toml").write_text('[build-system]\nrequires=[]\nbuild-backend="must-not-run"\n')
    with pytest.raises(ImproperlyConfigured):
        source.refresh()
    assert snapshot() == before
    with system_context(reason="tests.catalogue.failure_timestamp"):
        source.refresh_from_db()
        assert source.last_synced_at == timestamp


@pytest.mark.parametrize("field,value", [("ref", "changed"), ("path", "changed"), ("repository_id", None)])
def test_source_coordinate_change_during_metadata_read_cannot_publish(catalog_source, monkeypatch, field, value):
    source, artifact = catalog_source
    source.refresh()
    before, timestamp = snapshot(), source.last_synced_at
    if field == "repository_id":
        with system_context(reason="tests.catalogue.replace_repository"):
            value = Repository.objects.add(source.repository.vcs_bridge, RepoDescriptor(name="other", org="tests",
                                               remote=source.repository.remote)).pk
    original, changed = catalog.wheel_metadata, False
    def read(*args, **kwargs):
        nonlocal changed
        assert not connection.in_atomic_block
        result = original(*args, **kwargs)
        if not changed:
            changed = True
            with system_context(reason="tests.catalogue.concurrent_edit"):
                Source.objects.filter(pk=source.pk).update(**{field: value})
        return result
    monkeypatch.setattr(catalog, "wheel_metadata", read)
    with pytest.raises(ImproperlyConfigured, match="Source changed"):
        source.refresh()
    assert snapshot() == before
    with system_context(reason="tests.catalogue.stale_timestamp"):
        source.refresh_from_db()
        assert source.last_synced_at == timestamp


def test_catalogue_never_imports_build_or_addon_code(catalog_source, monkeypatch):
    source, artifact = catalog_source
    write_wheel(artifact, code=True)
    monkeypatch.setitem(sys.modules, "build", None)
    assert source.refresh() == 2
    assert "catalog_remote.base" not in sys.modules


def test_catalogue_distribution_uniqueness_remains_database_enforced():
    with system_context(reason="tests.catalogue.uniqueness"):
        Addon.objects.create(name="example.foo_bar", distribution="example-foo-bar")
        with pytest.raises(IntegrityError), transaction.atomic():
            Addon.objects.create(name="example.foo.bar", distribution="example-foo-bar")


def test_reconciliation_projects_native_facts_and_preserves_catalogue_history(
    db, tmp_path, monkeypatch
) -> None:
    """Direct dependencies survive every state; live counts and admission follow Django; a rerun writes only changes."""

    with monkeypatch.context() as patch:
        del db
        addon = apps.get_model("platform", "Addon")
        repository_model = apps.get_model("integrate_vcs", "Repository")
        loaded = make_addon(name="fakeaddon.loaded", path=tmp_path / "loaded", depends_on=("django.contrib.auth",))
        loaded.apps = apps
        loaded.models = {"repository": repository_model}
        installed_manifest = catalogue_package("fakeaddon.base", depends_on=(loaded.name,))
        local_manifest = catalogue_package(name="example.unavailable", depends_on=("fakeaddon.base",))
        available = {
            loaded.name: (catalogue_package(loaded.name), Path(loaded.path)),
            "fakeaddon.base": (
                installed_manifest,
                EntryPoint(name="fakeaddon.base", value="fakeaddon.base", group="angee.addons"),
            ),
            local_manifest["name"]: (local_manifest, tmp_path / "unavailable"),
        }
        def resource_counts():
            return {loaded.name: 7, "fakeaddon.base": 99}

        patch.setattr(platform_models, "available_addons", lambda **kwargs: available)
        patch.setattr(platform_models.composed, "addons", lambda: [loaded])
        patch.setattr(platform_models.composed, "root_app_aliases", lambda: {loaded.name: loaded.name})
        patch.setattr(platform_models.composed, "resource_counts", resource_counts)
        with system_context(reason="test.platform.reconcile-native-facts"):
            addon.objects.create(
                name="fakeaddon.base",
                state=addon.AddonState.ENABLED,
                forced=True,
                pending=True,
                model_count=9,
                field_count=9,
                resource_count=9,
                model_labels=["stale.Model"],
            )
            historical = addon.objects.create(
                name="example.gone",
                source=addon.AddonSource.LOCAL,
                state=addon.AddonState.ENABLED,
                depends_on=["example.historical_dependency"],
                forced=True,
                pending=True,
                model_count=9,
            )
            remote = addon.objects.create(
                name="example.remote",
                source=addon.AddonSource.REMOTE,
                depends_on=["example.remote_dependency"],
                vcs_path="addons/remote",
            )
            materialised = addon.objects.create(
                name=local_manifest["name"],
                source=addon.AddonSource.REMOTE,
                vcs_path="addons/unavailable",
            )

            addon.objects.reconcile_from_registry(desired=frozenset({loaded.name}))

            enabled = addon.objects.get(name=loaded.name)
            disabled = addon.objects.get(name="fakeaddon.base")
            historical.refresh_from_db()
            remote.refresh_from_db()
            materialised.refresh_from_db()
        assert (enabled.state, enabled.source, enabled.kind) == (
            addon.AddonState.ENABLED,
            addon.AddonSource.INSTALLED,
            addon.AddonKind.CONSUMER,
        )
        assert enabled.distribution == "fakeaddon-loaded"
        assert enabled.requirements == []
        assert enabled.depends_on == []
        assert enabled.depended_by == ["fakeaddon.base"]
        assert enabled.forced is False
        assert enabled.pending is False
        assert (enabled.model_count, enabled.resource_count) == (1, 7)
        assert enabled.field_count == len(repository_model._meta.fields) + len(repository_model._meta.many_to_many)
        assert enabled.model_labels == [repository_model._meta.label_lower]
        assert (disabled.state, disabled.source, disabled.label) == (
            addon.AddonState.DISABLED, addon.AddonSource.INSTALLED, ""
        )
        assert disabled.depends_on == [loaded.name]
        assert disabled.depended_by == [local_manifest["name"]]
        assert (disabled.model_count, disabled.field_count, disabled.resource_count) == (0, 0, 0)
        assert disabled.model_labels == []
        assert (disabled.forced, disabled.pending) == (False, False)
        assert historical.state == addon.AddonState.REMOVED
        assert historical.depends_on == ["example.historical_dependency"]
        assert (historical.forced, historical.pending, historical.model_count) == (False, False, 0)
        assert (remote.source, remote.state, remote.depends_on, remote.vcs_path) == (
            addon.AddonSource.REMOTE,
            addon.AddonState.DISABLED,
            ["example.remote_dependency"],
            "addons/remote",
        )
        assert (materialised.source, materialised.state, materialised.label) == (
            addon.AddonSource.INSTALLED,
            addon.AddonState.DISABLED,
            "",
        )
        assert materialised.depends_on == ["fakeaddon.base"]
        assert materialised.vcs_path == "addons/unavailable"
        assert str(materialised) == local_manifest["name"]

        table = connection.ops.quote_name(addon._meta.db_table)
        installed_manifest["description"] = "Changed upstream"
        for written in (1, 0):
            with system_context(reason="test.platform.reconcile-diff"), CaptureQueriesContext(connection) as queries:
                addon.objects.reconcile_from_registry(desired=frozenset({loaded.name}))
                assert addon.objects.get(name="fakeaddon.base").description == "Changed upstream"
            writes = [
                query["sql"] for query in queries
                if table in query["sql"] and statement_startswith(query["sql"], ("INSERT", "UPDATE", "DELETE"))
            ]
            assert len(writes) == written, writes
