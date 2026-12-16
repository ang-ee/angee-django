"""Tests for the VCS inventory flow — discover/import/search/refresh/sync.

Uses the in-memory ``StubVCSBackend`` (registered as ``stub`` in the test
``ANGEE_VCS_BACKEND_CLASSES``); canned host data rides on the VCS bridge config.
REBAC-guarded reads run under ``system_context`` (writes already elevate
themselves).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.utils import timezone
from rebac import system_context

from angee.integrate_vcs.backend import LocalVCSBackend, VCSBackend, source_path, tree_entries
from angee.integrate_vcs.testing import REPOS, StubVCSBackend
from angee.integrate_vcs.testing import make_vcs_bridge as _vcs_bridge

Repository = apps.get_model("integrate_vcs", "Repository")
Source = apps.get_model("integrate_vcs", "Source")
Template = apps.get_model("integrate_vcs", "Template")
VcsBridge = apps.get_model("integrate_vcs", "VcsBridge")

TREE = [
    {"path": "templates/dev/copier.yml", "type": "blob", "oid": "a"},
    {"path": "templates/dev/README.md", "type": "blob", "oid": "b"},
]
BLOBS = {"templates/dev/copier.yml": "_angee:\n  kind: workspace\n  name: Dev\n"}


def _repo_names() -> set[str]:
    """Return the inventoried repository names (read elevated)."""

    with system_context(reason="fixtures.load"):
        return set(Repository.objects.values_list("name", flat=True))


def test_discover_repositories_reconciles_and_prunes(db: None) -> None:
    """discoverRepositories inventories every repo and prunes ones that vanished."""

    del db
    vcs = _vcs_bridge("disco", config={"stub_repos": REPOS})

    assert vcs.discover_repositories() == 2
    assert _repo_names() == {"acme/widgets", "acme/gadgets"}

    with system_context(reason="fixtures.load"):
        vcs.config = {"stub_repos": REPOS[:1]}
        vcs.save(update_fields=["config", "updated_at"])
    vcs.discover_repositories()
    assert _repo_names() == {"acme/widgets"}


def test_import_repository_adds_one_without_pruning(db: None) -> None:
    """addRepository inventories the picked repo and leaves the others in place."""

    del db
    vcs = _vcs_bridge("imp", config={"stub_repos": REPOS})
    vcs.discover_repositories()

    repository = vcs.import_repository("acme/widgets")
    assert repository.name == "acme/widgets"
    assert _repo_names() == {"acme/widgets", "acme/gadgets"}


def test_search_repositories_is_the_typeahead(db: None) -> None:
    """searchRepositories returns name-matching host candidates for the typeahead."""

    del db
    vcs = _vcs_bridge("search", config={"stub_repos": REPOS})
    assert [candidate.name for candidate in vcs.search_repositories("widget")] == ["acme/widgets"]


def test_search_repositories_uses_backend_declared_scope_key(db: None) -> None:
    """The VCS bridge asks its backend which config key scopes repository search."""

    del db
    repos = [
        *REPOS,
        {
            "name": "other/widgets",
            "org": "other",
            "remote": "https://github.com/other/widgets.git",
            "default_branch": "main",
            "visibility": "private",
        },
    ]
    vcs = _vcs_bridge("search-scope", config={"stub_repos": repos, "stub_org": "other"})

    assert [candidate.name for candidate in vcs.search_repositories("widget")] == ["other/widgets"]


def test_source_refresh_materializes_templates(db: None) -> None:
    """A template source refresh walks the tree and upserts Template rows."""

    del db
    vcs = _vcs_bridge("tpl", config={"stub_repos": REPOS, "stub_tree": TREE, "stub_blobs": BLOBS})
    vcs.discover_repositories()
    with system_context(reason="fixtures.load"):
        repository = Repository.objects.get(name="acme/widgets")
        source = Source.objects.create(repository=repository, kind="template", path="templates")

    assert source.refresh() == 1
    with system_context(reason="fixtures.load"):
        template = Template.objects.get(source=source)
    assert (template.kind, template.name, template.path) == ("workspace", "Dev", "templates/dev")


def test_failed_source_completion_rolls_back_template_reconciliation(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused completion stamp leaves the previous inventory and stamp in place."""

    del db
    vcs = _vcs_bridge("tpl-rollback", config={"stub_repos": REPOS, "stub_tree": TREE, "stub_blobs": BLOBS})
    vcs.discover_repositories()
    with system_context(reason="fixtures.load"):
        repository = Repository.objects.get(name="acme/widgets")
        source = Source.objects.create(repository=repository, kind="template", path="templates")
        Template.objects.create(source=source, path="templates/old", name="Old", kind="workspace")
    complete_sync = Source.complete_sync

    def refuse(row: Any, *, now: Any = None) -> None:
        complete_sync(row, now=now)
        raise ValueError("completion refused")

    monkeypatch.setattr(Source, "complete_sync", refuse)
    with pytest.raises(ValueError, match="completion refused"):
        source.refresh()
    with system_context(reason="fixtures.load"):
        assert list(Template.objects.filter(source=source).values_list("path", flat=True)) == ["templates/old"]
        assert Source.objects.get(pk=source.pk).last_synced_at is None


def test_worker_drain_stops_between_source_refreshes(db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    vcs = _vcs_bridge("shutdown", config={"stub_repos": REPOS, "stub_tree": TREE, "stub_blobs": BLOBS})
    vcs.discover_repositories()
    refresh = Source.refresh

    def drain_after_source(source):
        count = refresh(source)
        monkeypatch.setattr("angee.jobs.drain.draining", lambda: True)
        return count

    monkeypatch.setattr(Source, "refresh", drain_after_source)
    with system_context(reason="fixtures.load"):
        for repository in Repository.objects.all():
            Source.objects.create(repository=repository, kind="template", path="templates")
        assert vcs.run_sync(now=timezone.now()) == 1
        assert Source.objects.filter(last_synced_at__isnull=True).count() == 1
        assert vcs.sync_budget_exhausted and "shutdown" in vcs.sync_progress["message"]
        assert not vcs.sync_error and vcs.next_sync_at is not None


def test_run_sync_refreshes_sources_and_records_lifecycle(db: None) -> None:
    """The Bridge sync owner refreshes sources and records lifecycle telemetry."""

    del db
    vcs = _vcs_bridge("sync", config={"stub_repos": REPOS, "stub_tree": TREE, "stub_blobs": BLOBS})
    vcs.discover_repositories()
    with system_context(reason="fixtures.load"):
        repository = Repository.objects.get(name="acme/widgets")
        Source.objects.create(repository=repository, kind="template", path="templates")

    now = timezone.now()
    with system_context(reason="fixtures.load"):  # the scheduler / GraphQL action wrap sync() likewise
        assert vcs.run_sync(now=now) == 1
        assert Template.objects.count() == 1
    vcs.refresh_from_db()
    assert vcs.last_sync_started_at == now
    assert vcs.last_sync_completed_at is not None
    assert vcs.last_sync_completed_at >= now
    assert vcs.sync_stage == vcs.SyncStage.COMPLETED
    assert vcs.last_sync_items == 1
    assert vcs.next_sync_at == vcs.last_sync_completed_at + timedelta(seconds=vcs.poll_interval)


def test_local_backend_materializes_templates_through_the_source_flow(db: None, tmp_path: Any) -> None:
    """A `local`-backed integration inventories a working tree into Template rows.

    Drives the same ``discover → Source.refresh`` path the resource-seeded console
    uses, proving the local backend wires through ``VcsBridge → Source →
    Template`` and that skip-dirs keep a stray ``copier.yml`` out of the inventory.
    """

    del db
    template_dir = tmp_path / "templates" / "workspaces" / "dev"
    template_dir.mkdir(parents=True)
    (template_dir / "copier.yml").write_text("_angee:\n  kind: workspace\n  name: Dev\n")
    # A stray copier.yml inside a skip-dir under the source path must not be ingested.
    stray = tmp_path / "templates" / "node_modules" / "pkg"
    stray.mkdir(parents=True)
    (stray / "copier.yml").write_text("_angee:\n  kind: workspace\n  name: Stray\n")

    vcs = _vcs_bridge(
        "local",
        config={"local_root": str(tmp_path), "local_name": "checkout"},
        backend_class="local",
    )

    assert vcs.discover_repositories() == 1
    assert _repo_names() == {"checkout"}
    with system_context(reason="fixtures.load"):
        repository = Repository.objects.get(name="checkout")
        source = Source.objects.create(repository=repository, kind="template", path="templates")

    assert source.refresh() == 1
    with system_context(reason="fixtures.load"):
        template = Template.objects.get(source=source)
        names = set(Template.objects.values_list("name", flat=True))
    assert (template.kind, template.name, template.path) == ("workspace", "Dev", "templates/workspaces/dev")
    assert "Stray" not in names


def test_local_vcs_backend_walks_the_working_tree(tmp_path: Any) -> None:
    """The local backend inventories a working tree — paths relative to root, `.git` skipped."""

    template_dir = tmp_path / "templates" / "services" / "demo"
    template_dir.mkdir(parents=True)
    (template_dir / "copier.yml").write_text("_angee:\n  kind: service\n  name: demo\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("ignored")

    backend = LocalVCSBackend(SimpleNamespace(config={"local_root": str(tmp_path), "local_name": "repo"}))

    assert [repo.name for repo in backend.ls_repos()] == ["repo"]
    entries = backend.ls_tree(None, ref="main", path="templates", recursive=True)
    assert "templates/services/demo/copier.yml" in {e.path for e in entries if e.type == "blob"}
    assert all(".git" not in entry.path for entry in entries)
    assert backend.cat_file(None, ref="main", path="templates/services/demo/copier.yml").startswith(b"_angee")
    with pytest.raises(FileNotFoundError):
        backend.cat_file(None, ref="main", path="../escape")


def test_remote_materialization_pins_the_backend_revision_and_scopes_cleanup(tmp_path):
    events = []

    class Backend(VCSBackend):
        def rev_parse(self, repository, ref):
            assert ref == "main"
            return "a" * 40

    @contextmanager
    def checkout(remote, revision):
        assert remote == "https://example.com/repo.git" and revision == "a" * 40
        events.append("open")
        try:
            yield tmp_path, revision
        finally:
            events.append("closed")

    backend = Backend(SimpleNamespace(config={}))
    repository = SimpleNamespace(remote="https://example.com/repo.git")
    with backend.materialize(repository, ref="main", checkout=checkout) as source:
        assert source == (tmp_path, "a" * 40) and events == ["open"]
    assert events == ["open", "closed"]


def test_local_materialization_retains_unsaved_working_tree_files(tmp_path):
    (tmp_path / "uncommitted").write_text("current")
    backend = LocalVCSBackend(SimpleNamespace(config={"local_root": str(tmp_path)}))

    def no_remote(*args):
        raise AssertionError("Local working trees must not ask the operator to clone")

    with backend.materialize(None, ref="main", checkout=no_remote) as (root, revision):
        assert (root / "uncommitted").read_text() == "current" and revision == ""


def test_materialized_marker_policy_preserves_path_boundaries_and_ignores_jj(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "pyproject.toml").write_text("[project]")
    (tmp_path / ".jj").mkdir()
    (tmp_path / ".jj" / "pyproject.toml").write_text("ignored")
    visited = []
    original_walk = Path.walk

    def walk(path, **options):
        for directory, subdirectories, files in original_walk(path, **options):
            visited.append(directory.relative_to(tmp_path).as_posix())
            yield directory, subdirectories, files

    monkeypatch.setattr(Path, "walk", walk)
    entries = tree_entries(tmp_path, path="", recursive=True)
    assert visited == [".", "src"]
    assert [entry.path for entry in entries if entry.name == "pyproject.toml"] == ["src/pyproject.toml"]
    with pytest.raises(FileNotFoundError):
        source_path(tmp_path, "../outside")


def test_discovery_uses_one_resolved_revision_for_tree_and_blobs(db, monkeypatch):
    del db
    observed = []
    original_tree = StubVCSBackend.ls_tree
    original_blob = StubVCSBackend.cat_file

    def tree(self, repository, *, ref, path, recursive=False):
        observed.append(ref)
        return original_tree(self, repository, ref=ref, path=path, recursive=recursive)

    def blob(self, repository, *, ref, path):
        observed.append(ref)
        return original_blob(self, repository, ref=ref, path=path)

    monkeypatch.setattr(StubVCSBackend, "ls_tree", tree)
    monkeypatch.setattr(StubVCSBackend, "cat_file", blob)
    vcs = _vcs_bridge("immutable", config={"stub_repos": REPOS, "stub_tree": TREE, "stub_blobs": BLOBS})
    vcs.discover_repositories()
    with system_context(reason="fixtures.load"):
        repository = Repository.objects.get(name="acme/widgets")
        source = Source.objects.create(repository=repository, kind="template", path="templates")
    assert source.refresh() == 1
    assert observed == ["stubsha", "stubsha"]
