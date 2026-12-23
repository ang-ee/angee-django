"""Registry-backed VCS rows and an in-memory repository backend for tests."""

import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from django.apps import apps

from angee.integrate.testing.records import make_integration
from angee.integrate_vcs.backend import Checkout, RepoDescriptor, TreeEntry, VCSBackend


class StubVCSBackend(VCSBackend):
    """In-memory VCS backend for tests; canned data rides on ``VcsBridge.config``.

    Registered as the ``stub`` key in the test ``ANGEE_VCS_BACKEND_CLASSES`` so a
    ``VcsBridge(backend_class="stub")`` resolves to it. Each test injects
    ``stub_repos``/``stub_tree``/``stub_blobs`` through the bridge config.
    """

    key = "stub"
    repository_search_scope_config_key = "stub_org"

    def ls_repos(self, *, org: str = "") -> list[RepoDescriptor]:
        """Return the configured repositories (filtered to ``org`` when given)."""

        repos = [RepoDescriptor(**spec) for spec in self.bridge.config.get("stub_repos", [])]
        return [repo for repo in repos if not org or repo.org == org]

    def get_repo(self, name: str) -> RepoDescriptor:
        """Return one configured repository by name or raise."""

        for spec in self.bridge.config.get("stub_repos", []):
            if spec["name"] == name:
                return RepoDescriptor(**spec)
        raise FileNotFoundError(name)

    def search_repos(self, query: str, *, org: str = "") -> list[RepoDescriptor]:
        """Return configured repositories whose name contains ``query``."""

        return [repo for repo in self.ls_repos(org=org) if query in repo.name]

    def ls_tree(self, repository: Any, *, ref: str, path: str, recursive: bool = False) -> list[TreeEntry]:
        """Return the configured tree entries under ``path``."""

        del repository, ref, recursive
        prefix = path.strip("/")
        entries = [TreeEntry(**spec) for spec in self.bridge.config.get("stub_tree", [])]
        return [entry for entry in entries if not prefix or entry.path == prefix or entry.path.startswith(f"{prefix}/")]

    def cat_file(self, repository: Any, *, ref: str, path: str) -> bytes:
        """Return the configured blob bytes for ``path`` or raise."""

        del repository, ref
        blobs = self.bridge.config.get("stub_blobs", {})
        if path in blobs:
            return str(blobs[path]).encode("utf-8")
        raise FileNotFoundError(path)

    def rev_parse(self, repository: Any, ref: str) -> str:
        """Return a fixed stub commit oid."""

        del repository, ref
        return "stubsha"

    @contextmanager
    def materialize(self, repository: Any, *, ref: str, checkout: Checkout) -> Generator[tuple[Path, str]]:
        """Provide the configured source files through the native ingestion seam."""

        del repository, ref, checkout
        with tempfile.TemporaryDirectory(prefix="angee-stub-source-") as temporary:
            root = Path(temporary).resolve()
            for name, content in self.bridge.config.get("stub_blobs", {}).items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(str(content), encoding="utf-8")
            yield root, "stubsha"

    def verify_webhook(self, vcs_bridge: Any, request: Any) -> bool:
        """Accept every webhook in tests."""

        del vcs_bridge, request
        return True


REPOS = [
    {
        "name": "acme/widgets",
        "org": "acme",
        "remote": "https://github.com/acme/widgets.git",
        "ssh_remote": "git@github.com:acme/widgets.git",
        "default_branch": "main",
        "visibility": "private",
    },
    {
        "name": "acme/gadgets",
        "org": "acme",
        "remote": "https://github.com/acme/gadgets.git",
        "default_branch": "main",
        "visibility": "public",
    },
]


def make_vcs_bridge(slug: str, *, config: dict[str, Any], backend_class: str = "stub") -> Any:
    """Create a VCS bridge child whose host/local data rides on config."""

    return make_integration(
        slug, backend_class=backend_class, model=apps.get_model("integrate_vcs", "VcsBridge"), config=config,
    )
