"""Reconcile a local Markdown directory with native Knowledge pages."""

from __future__ import annotations

import hashlib
import os
import posixpath
import stat
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from string import punctuation
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit

from django.apps import apps
from django.db import transaction
from rebac import current_actor

from angee.knowledge.markdown import source_link_spans, wikilink_url
from angee.knowledge.models import MarkdownImportSource, MarkdownPage, Page, StaleBodyError
from angee.provenance.context import changeset

if TYPE_CHECKING:
    from angee.knowledge.models import MarkdownImportEntry, Vault

_VCS_DIRECTORIES = {".bzr", ".git", ".hg", ".jj", ".svn"}
_MARKDOWN_SUFFIX = ".md"


@dataclass
class ImportReport:
    """Directory reconciliation counts and root-relative conflict locations."""

    included: int = 0
    skipped: int = 0
    created_folders: int = 0
    created_notes: int = 0
    updated: int = 0
    unchanged: int = 0
    missing: int = 0
    unresolved: int = 0
    unsupported_links: int = 0
    conflicts: list[str] = field(default_factory=list)


def _read_markdown(root_fd: int, relative: str) -> str | None:
    parts = PurePosixPath(relative).parts
    if not parts or parts[0] == "/" or ".." in parts:
        return None
    try:
        with ExitStack() as opened:
            directory_fd = root_fd
            for part in parts[:-1]:
                directory_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
                opened.callback(os.close, directory_fd)
            leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            opened.callback(os.close, leaf)
            if not stat.S_ISREG(os.fstat(leaf).st_mode):
                return None
            with os.fdopen(leaf, "rb", closefd=False) as stream:
                body = stream.read().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    return None if "\0" in body else body


def _inventory(root_fd: int, report: ImportReport) -> list[str]:
    paths = []

    def skip_directory(_error: OSError) -> None:
        report.skipped += 1

    def real_directory(name: str, directory_fd: int) -> bool:
        try:
            return stat.S_ISDIR(os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode)
        except OSError:
            return False

    for directory, subdirectories, files, directory_fd in os.fwalk(
        ".", onerror=skip_directory, follow_symlinks=False, dir_fd=root_fd,
    ):
        descend = [
            name for name in sorted(subdirectories)
            if name not in _VCS_DIRECTORIES and real_directory(name, directory_fd)
        ]
        report.skipped += len(subdirectories) - len(descend)
        subdirectories[:] = descend
        for name in sorted(files):
            file = PurePosixPath(name)
            relative = (PurePosixPath(directory) / file).as_posix()
            if file.suffix.lower() == _MARKDOWN_SUFFIX and _read_markdown(directory_fd, name) is not None:
                paths.append(relative)
            else:
                report.skipped += 1
    report.included = len(paths)
    return sorted(paths)


def _folders(paths: list[str]) -> list[str]:
    parents = {
        parent.as_posix() for path in paths for parent in PurePosixPath(path).parents if parent.parts
    }
    return sorted(parents, key=lambda path: (path.count("/"), path))


class _DirectoryLinks:
    """Resolve imported file links against the observed source inventory."""

    def __init__(self, paths: list[str], pages: dict[str, str]) -> None:
        self.pages = pages
        self.paths = set(paths)
        self.stems: dict[str, list[str]] = defaultdict(list)
        self.basenames: dict[str, list[str]] = defaultdict(list)
        for path in paths:
            stem = path.removesuffix(PurePosixPath(path).suffix)
            self.stems[stem].append(path)
            self.basenames[posixpath.basename(stem)].append(path)

    def resolve(self, source: str, raw: str, *, wiki: bool) -> tuple[str | None, bool]:
        """Return a native URL and whether the input is a directory link."""

        if wiki:
            path, _, fragment = raw.partition("#")
            if not path and fragment:
                return f"#{quote(fragment, safe='')}", True
        else:
            try:
                destination = urlsplit(raw)
            except ValueError:
                return None, False
            if destination.scheme or destination.netloc or destination.query or not destination.path:
                return None, False
            path, fragment = unquote(destination.path), unquote(destination.fragment)
        if not path or path.startswith("/") or "\0" in path:
            return None, wiki

        parent = posixpath.dirname(source)
        relative = posixpath.normpath(posixpath.join(parent, path))
        if relative == ".." or relative.startswith("../"):
            return None, True
        suffix = PurePosixPath(path).suffix
        explicit_markdown = suffix.lower() == _MARKDOWN_SUFFIX
        if explicit_markdown:
            candidates = [relative] if relative in self.paths else []
        else:
            candidates = self.stems.get(relative, [])
        if not candidates and wiki and "/" not in path:
            stem = path.removesuffix(suffix) if explicit_markdown else path
            candidates = self.basenames.get(stem, [])
        is_directory_link = bool(candidates) or wiki or explicit_markdown
        if len(candidates) != 1 or (title := self.pages.get(candidates[0])) is None:
            return None, is_directory_link
        if candidates[0] == source:
            return f"#{quote(fragment, safe='')}", True
        return wikilink_url(title, fragment), True

    def rewrite(self, source: str, body: str, report: ImportReport) -> str:
        edits = []
        for span in source_link_spans(body):
            url, is_directory_link = self.resolve(source, span.target, wiki=span.wiki)
            if url is None:
                report.unresolved += int(is_directory_link)
                if not span.wiki:
                    continue
            if span.start is None or span.end is None:
                report.unsupported_links += 1
                continue
            if url is None:
                # A literal escape keeps unresolved directory intent from falling
                # through to the vault's independently authored title namespace.
                replacement = r"\[\[" + body[span.start + 2:span.end]
            elif span.wiki:
                label = span.display or span.target
                escaped = "".join("\\" + char if char in punctuation else char for char in label)
                replacement = f"[{escaped}](<{url}>)"
            elif span.reference_title is not None:
                title = span.reference_title.replace("\\", "\\\\").replace("&", "&amp;").replace('"', "&quot;")
                replacement = f'(<{url}> "{title}")' if title else f"(<{url}>)"
            else:
                replacement = f"<{url}>"
            edits.append((span.start, span.end, replacement))

        pieces: list[str] = []
        cursor = 0
        for start, end, replacement in sorted(edits):
            pieces.extend((body[cursor:start], replacement))
            cursor = end
        return "".join([*pieces, body[cursor:]])


def _new_title(
    name: str, path: str, titles: set[str], *, folder: bool, limit: int,
) -> str:
    relative = path + "/" if folder else path.removesuffix(PurePosixPath(path).suffix)
    title = f"[{name}] {relative}"
    if len(title) <= limit and title not in titles:
        return title
    fingerprint = hashlib.sha256(f"{name}\0{path}".encode()).hexdigest()[:16]
    attempt = 1
    while True:
        marker = f" ({fingerprint})" if attempt == 1 else f" ({fingerprint}-{attempt})"
        candidate = title[:limit - len(marker)] + marker
        if candidate not in titles:
            return candidate
        attempt += 1


def _claim_pages(
    vault: Vault, name: str, paths: list[str], folders: list[str], report: ImportReport,
) -> tuple[dict[str, MarkdownImportEntry], dict[str, str]]:
    sources = apps.get_model("knowledge", "MarkdownImportSource").objects
    page_model = apps.get_model("knowledge", "Page")
    pages = page_model.objects
    title_limit = Page._meta.get_field("title").max_length
    assert title_limit is not None
    with transaction.atomic():
        # Different sources can compete for titles in the same vault.
        vault = type(vault).system_queryset(lock=("self",)).untrashed().get(pk=vault.pk)
        vault.require_access("write")
        source, _ = sources.get_or_create(vault=vault, name=name)
        entries = {entry.path: entry for entry in source.entries.all()}
        report.missing = len(entries.keys() - set(folders) - set(paths))
        readable = {
            page.pk: page
            for page in pages.filter(
                vault=vault, pk__in=source.entries.values("page_id"),
            ).untrashed().select_related("markdown").defer("markdown__body")
        }
        titles = set(page_model.system_queryset().filter(
            vault=vault, is_trashed=False,
        ).values_list("title", flat=True))

        live: dict[str, Page] = {}
        folder_paths = set(folders)
        for path in [*folders, *paths]:
            entry = entries.get(path)
            folder = path in folder_paths
            kind = Page.PageKind.FOLDER if folder else Page.PageKind.NOTE
            parent_path = posixpath.dirname(path)
            parent = live.get(parent_path)
            if parent_path and parent is None:
                report.conflicts.append(path)
                continue
            if entry is not None:
                page = readable.get(entry.page_id) if entry.page_id is not None else None
                if page is not None and page.kind == kind:
                    live[path] = page
                else:
                    report.conflicts.append(path)
                continue
            title = _new_title(name, path, titles, folder=folder, limit=title_limit)
            page = pages.create_in(vault, parent=parent, title=title, kind=kind)
            entries[path] = source.entries.create(
                path=path, page=page, body_hash="" if folder else MarkdownPage.hash_body(""),
            )
            titles.add(title)
            live[path] = page
            if folder:
                report.created_folders += 1
            else:
                report.created_notes += 1

        entries = {path: entries[path] for path in paths if path in live}
        return entries, {path: live[path].title for path in entries}


def _apply_body(entry: MarkdownImportEntry, body: str) -> str:
    markdowns = apps.get_model("knowledge", "MarkdownPage").objects
    pages = apps.get_model("knowledge", "Page")
    with transaction.atomic():
        locked = type(entry).objects.select_for_update().get(pk=entry.pk)
        if locked.page_id is None:
            return "conflict"
        page = pages.system_queryset(lock=("self",)).filter(
            pk=locked.page_id, vault_id=locked.source.vault_id, vault__is_trashed=False,
        ).untrashed().first()
        if page is None:
            return "conflict"
        markdown = markdowns.filter(pk=page.pk).first()
        if markdown is None or markdown.kind != Page.PageKind.NOTE or markdown.body_hash != locked.body_hash:
            return "conflict"
        if MarkdownPage.hash_body(body) == locked.body_hash:
            return "unchanged"
        if entry.body_hash != locked.body_hash:
            return "conflict"
        try:
            saved = markdowns.write_body(markdown, body, expected_hash=locked.body_hash)
        except StaleBodyError:
            return "conflict"
        locked.body_hash = saved.body_hash
        locked.save(update_fields=["body_hash"])
        return "updated"


def import_markdown_directory(vault: Vault, name: str, root: Path) -> ImportReport:
    """Apply a complete source inventory as the current actor, preserving authored changes."""

    actor = current_actor()
    if actor is None:
        raise ValueError("Markdown import requires an active actor.")
    name = name.strip()
    limit = MarkdownImportSource._meta.get_field("name").max_length
    assert limit is not None
    if not name or len(name) > limit or "\0" in name:
        raise ValueError(f"The source name must contain 1–{limit} valid characters.")
    vault.require_access("write", actor=actor)
    report = ImportReport()
    with ExitStack() as opened:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.callback(os.close, root_fd)
        paths = _inventory(root_fd, report)
        with changeset(activity="import", change_reason=name, fresh=True):
            entries, targets = _claim_pages(vault, name, paths, _folders(paths), report)
            links = _DirectoryLinks(paths, targets)
            for path, entry in entries.items():
                text = _read_markdown(root_fd, path)
                if text is None:
                    report.conflicts.append(path)
                    continue
                body = links.rewrite(path, text, report)
                outcome = _apply_body(entry, body)
                if outcome == "updated":
                    report.updated += 1
                elif outcome == "unchanged":
                    report.unchanged += 1
                else:
                    report.conflicts.append(path)
    report.conflicts.sort()
    return report
