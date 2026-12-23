"""The host-agnostic git implementation contract.

A :class:`VCSBackend` is a ``VcsBridge`` backend that reads a repository
through the bridge child model — either a host's remote over its REST API
(``integrate_github.GitHubBackend``) or a local working tree
(:class:`LocalVCSBackend`) — listing repositories, walking trees, reading blobs,
and resolving refs. A host backend never clones (git transport belongs to the
operator); the local backend reads files directly for dev/offline inventory.
``VcsBridge`` owns the shared enumeration walk over the primitives. This module
imports no models, so it breaks no import cycle.
"""

from __future__ import annotations

import pathlib
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from django.conf import settings
from pydantic import BaseModel, ConfigDict, Field

from angee.integrate.http import HttpClientMixin
from angee.integrate.impl import BridgeImpl

if TYPE_CHECKING:
    from angee.integrate_vcs.models import VcsBridge

# Directories the local backend never treats as source — a broad ``Source.path`` on a
# working tree would otherwise walk (and ingest stray ``copier.yml`` from) these.
_LOCAL_SKIP_DIRS = frozenset({".git", ".jj", ".venv", "node_modules", "__pycache__", ".angee"})


Checkout = Callable[[str, str], AbstractContextManager[tuple[pathlib.Path, str]]]
"""A transport-owned complete checkout scoped to the caller's context."""


def source_path(root: pathlib.Path, path: str) -> pathlib.Path:
    """Resolve one source-relative path without escaping its materialized root."""

    target = (root / path.strip("/")).resolve()
    if target != root and root not in target.parents:
        raise FileNotFoundError(path)
    return target


def tree_entries(root: pathlib.Path, *, path: str, recursive: bool) -> list[TreeEntry]:
    """Enumerate a materialized source tree using the local backend's file policy."""

    base = source_path(root, path)
    if not base.is_dir():
        return []
    if _LOCAL_SKIP_DIRS.intersection(base.relative_to(root).parts):
        return []
    directories = (
        base.walk(top_down=True, follow_symlinks=False)
        if recursive else ((base, [], [child.name for child in base.iterdir()]),)
    )
    entries = []
    for directory, subdirectories, files in directories:
        subdirectories[:] = sorted(name for name in subdirectories if name not in _LOCAL_SKIP_DIRS)
        for name in sorted([*subdirectories, *files]):
            if name in _LOCAL_SKIP_DIRS:
                continue
            child = directory / name
            relative = child.relative_to(root)
            entries.append(TreeEntry(path=relative.as_posix(), type="tree" if child.is_dir() else "blob"))
    return sorted(entries, key=lambda entry: pathlib.Path(entry.path))


@dataclass(frozen=True)
class TreeEntry:
    """One entry in a repository tree at a ref."""

    path: str
    """Full path of the entry relative to the repository root."""
    type: str
    """``"tree"`` for a directory, ``"blob"`` for a file."""
    oid: str = ""

    @property
    def name(self) -> str:
        """Return the entry's basename."""

        return self.path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class RepoDescriptor:
    """A repository as reported by a host's repo listing.

    The shape :meth:`VCSBackend.ls_repos` returns and ``Repository`` reconcile
    upserts into rows.
    """

    name: str
    """The ``owner/repo`` path on the host."""
    org: str
    """The owning org/account login (used to group/sort the listing)."""
    remote: str
    """The HTTPS remote URL the operator clones."""
    ssh_remote: str = ""
    remote_id: str = ""
    default_branch: str = "main"
    visibility: str = "private"
    web_url: str = ""
    archived: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


class VCSBackend(BridgeImpl, HttpClientMixin):
    """Abstract REST backend for a git host, bound to one ``VcsBridge``.

    Concrete hosts implement the primitives below; ``VcsBridge`` calls into
    them. The constructor receives the VCS bridge child so the backend can
    read its credential and bridge-owned config, and reach the shared
    SSRF-pinned client as ``self.http``.
    """
    registry_setting = "ANGEE_VCS_BACKEND_CLASSES"

    category = "vcs"
    label = "VCS"
    icon = "git-branch"
    max_file_bytes = 64 * 1024 * 1024
    """Maximum decoded binary file returned by a native VCS transport."""

    repository_search_scope_config_key = ""
    """Optional ``VcsBridge.config`` key whose value scopes repository search/listing."""

    def ls_repos(self, *, org: str = "") -> list[RepoDescriptor]:
        """List repositories visible to this bridge, optionally within ``org``."""

        raise NotImplementedError("VCSBackend subclasses must implement ls_repos().")

    def ls_tree(self, repository: Any, *, ref: str, path: str, recursive: bool = False) -> list[TreeEntry]:
        """List the tree under ``path`` at ``ref`` (recursively when asked)."""

        raise NotImplementedError("VCSBackend subclasses must implement ls_tree().")

    def cat_file(self, repository: Any, *, ref: str, path: str) -> bytes:
        """Return the bytes of one blob at ``ref``; raise ``FileNotFoundError`` if absent."""

        raise NotImplementedError("VCSBackend subclasses must implement cat_file().")

    def rev_parse(self, repository: Any, ref: str) -> str:
        """Resolve ``ref`` to a commit oid."""

        raise NotImplementedError("VCSBackend subclasses must implement rev_parse().")

    @contextmanager
    def materialize(self, repository: Any, *, ref: str, checkout: Checkout) -> Generator[tuple[pathlib.Path, str]]:
        """Resolve once and ask the supplied transport for a complete pinned checkout."""

        revision = self.rev_parse(repository, ref)
        if not revision:
            raise ValueError("The VCS backend returned no source revision")
        with checkout(str(repository.remote), revision) as (root, resolved):
            if resolved != revision:
                raise ValueError("Materialized source revision differs from the indexed VCS revision")
            yield root, resolved

    def verify_webhook(self, vcs_bridge: VcsBridge, request: Any) -> bool:
        """Return whether an inbound webhook request is authentic for this bridge."""

        raise NotImplementedError("VCSBackend subclasses must implement verify_webhook().")

    def search_repos(self, query: str, *, org: str = "") -> list[RepoDescriptor]:
        """Return repositories whose name matches ``query`` — the typeahead source."""

        raise NotImplementedError("VCSBackend subclasses must implement search_repos().")

    def repository_search_scope(self) -> str:
        """Return the backend-owned repository search scope for this bridge row."""

        key = str(self.repository_search_scope_config_key or "")
        return str(self.bridge.config.get(key) or "") if key else ""

    def get_repo(self, name: str) -> RepoDescriptor:
        """Return one repository by its ``owner/repo`` name; raise ``FileNotFoundError`` if absent."""

        raise NotImplementedError("VCSBackend subclasses must implement get_repo().")


class LocalVCSBackend(VCSBackend):
    """Reads a repository straight from a local working tree — for dev/offline inventory.

    Where a host backend reads a remote over REST, this walks the filesystem under
    ``VcsBridge.config["local_root"]``, so templates (or skills) committed in the
    local checkout are inventoried through the same ``VcsBridge → Source →
    Template`` flow as a hosted remote, with no network. It reads the *working tree*;
    ``ref`` is informational — there is one repo and no commit to resolve.
    """

    key = "local"
    label = "Local checkout"

    class Config(BaseModel):
        """Supported non-secret local checkout configuration."""

        model_config = ConfigDict(extra="forbid")

        local_root: str = Field(default="../..", description="Path to the checkout root.")
        local_name: str = Field(default="", description="Repository name override.")
        local_org: str = Field(default="local", description="Repository organization label.")
        local_default_branch: str = Field(default="main", description="Default branch label.")

    config_model = Config

    def ls_repos(self, *, org: str = "") -> list[RepoDescriptor]:
        """Return the single configured local repository."""

        del org
        return [self._descriptor()]

    def ls_tree(self, repository: Any, *, ref: str, path: str, recursive: bool = False) -> list[TreeEntry]:
        """Walk the working tree under ``path``; entry paths are relative to the repo root.

        Prunes ``_LOCAL_SKIP_DIRS`` — a working-tree-only concern (a REST host returns
        committed tree entries and has no such noise), so the filter lives here, not in
        the host-agnostic ``VcsBridge.discover`` walk.
        """

        del repository, ref
        return tree_entries(self._root, path=path, recursive=recursive)

    def cat_file(self, repository: Any, *, ref: str, path: str) -> bytes:
        """Return one working-tree file's bytes; raise if absent or a directory."""

        del repository, ref
        target = source_path(self._root, path)
        if target.is_dir():
            raise IsADirectoryError(path)
        try:
            with target.open("rb") as stream:
                content = stream.read(self.max_file_bytes + 1)
            if len(content) > self.max_file_bytes:
                raise ValueError("VCS file exceeds its byte limit")
            return content
        except FileNotFoundError:
            raise FileNotFoundError(path) from None

    @contextmanager
    def materialize(self, repository: Any, *, ref: str, checkout: Checkout) -> Generator[tuple[pathlib.Path, str]]:
        """Use current local files directly; a working tree has no immutable commit."""

        del repository, ref, checkout
        yield self._root, ""

    def rev_parse(self, repository: Any, ref: str) -> str:
        """Return ``ref`` unchanged — a local working tree resolves no commit oid."""

        del repository
        return ref

    def search_repos(self, query: str, *, org: str = "") -> list[RepoDescriptor]:
        """Return the local repository when ``query`` matches its name (typeahead)."""

        del org
        descriptor = self._descriptor()
        return [descriptor] if query.lower() in descriptor.name.lower() else []

    def get_repo(self, name: str) -> RepoDescriptor:
        """Return the local repository; raise ``FileNotFoundError`` on a name mismatch."""

        descriptor = self._descriptor()
        if name and name != descriptor.name:
            raise FileNotFoundError(name)
        return descriptor

    def verify_webhook(self, vcs_bridge: VcsBridge, request: Any) -> bool:
        """Reject inbound webhooks: a local working tree has no host to authenticate."""

        del vcs_bridge, request
        return False

    @property
    def _root(self) -> pathlib.Path:
        """Return the configured working-tree root (resolved), or raise when unset.

        A relative ``local_root`` resolves against ``settings.BASE_DIR`` (the project
        dir), so a fixture can point at the checkout portably (e.g. ``"../.."``) rather
        than hardcoding an absolute path; an absolute ``local_root`` is used as-is.
        """

        root = str(self.bridge.config.get("local_root") or "").strip()
        if not root:
            raise FileNotFoundError("LocalVCSBackend requires VcsBridge.config['local_root'].")
        path = pathlib.Path(root)
        if not path.is_absolute():
            path = pathlib.Path(settings.BASE_DIR) / path
        return path.resolve()

    def _descriptor(self) -> RepoDescriptor:
        """Project the configured local checkout into a :class:`RepoDescriptor`."""

        root = self._root
        config = self.bridge.config
        return RepoDescriptor(
            name=str(config.get("local_name") or root.name),
            org=str(config.get("local_org") or "local"),
            remote=root.as_uri(),
            default_branch=str(config.get("local_default_branch") or "main"),
            visibility="private",
        )
