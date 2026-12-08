"""Local source reconciliation through the native Knowledge write and link owners."""

from __future__ import annotations

import json
import os
from io import StringIO
from pathlib import Path
from typing import NotRequired, TypedDict

import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context

from angee.iam.testing import create_user
from angee.knowledge.import_markdown import (
    ImportReport,
    _apply_body,
    _DirectoryLinks,
    _read_markdown,
    import_markdown_directory,
)
from angee.knowledge.markdown import parse_wikilink_url, parse_wikilinks, source_link_spans, wikilink_url
from angee.knowledge.testing import vault_for

Entry = apps.get_model("knowledge", "MarkdownImportEntry")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
Link = apps.get_model("knowledge", "Link")

class WikilinkFixture(TypedDict):
    markdown: str
    links: list[dict[str, str]]
    nativeLinks: NotRequired[list[dict[str, str]]]


WIKILINK_FIXTURES = Path(__file__).resolve().parents[4] / "packages/ui/src/widgets/fixtures/wikilinks.json"


@pytest.mark.parametrize("fixture", json.loads(WIKILINK_FIXTURES.read_text()), ids=lambda case: case["markdown"])
def test_wikilink_backlinks_match_the_shared_markdown_contract(fixture: WikilinkFixture) -> None:
    assert parse_wikilinks(fixture["markdown"]) == {
        link["title"]: link["display"] for link in fixture["links"]
    }
    native_links = fixture.get("nativeLinks")
    if native_links:
        assert [span.target for span in source_link_spans(fixture["markdown"]) if not span.wiki] == [
            link["href"] for link in native_links
        ]


def test_rewrites_only_matched_markdown_destinations_and_keeps_original_source() -> None:
    text = (
        "# [**Read**](<../Docs%20%231.md#chapter-two> 'hover')\r\n"
        "\r\n"
        "> - [[Guide#Welcome|Local Guide]] and [[Unique]] and [[Clash]]\r\n"
        "> - [Ref *label*][ref] and ![image][ref]\r\n"
        "> - [Outside](../../outside.md) and [Online](https://example.org/Guide.md)\r\n"
        "> - [Asset](../image.png) and [On this page](#spot)\r\n"
        "> - \x60[[Guide]]\x60 and \\[[Guide]]\r\n"
        "\r\n"
        "\x60\x60\x60md\r\n[Code](Guide.md) and [[Guide]]\r\n\x60\x60\x60\r\n"
        "\r\n"
        '[ref]: <Guide.md#Ref> "reference title"\r\n'
    )
    targets = {
        "nested/Guide.md": "Current title",
        "Docs #1.md": "Docs #1",
        "elsewhere/Unique.md": "Unique",
        "other/Clash.md": "First clash",
        "elsewhere/Clash.md": "Second clash",
        "other/Guide.md": "Other Guide",
    }
    report = ImportReport()
    result = _DirectoryLinks(sorted(targets), targets).rewrite("nested/source.md", text, report)
    assert result == (
        text.replace("<../Docs%20%231.md#chapter-two>", "<wikilink:Docs%20%231#chapter-two>")
        .replace("[[Guide#Welcome|Local Guide]]", "[Local Guide](<wikilink:Current%20title#Welcome>)")
        .replace("[[Unique]]", "[Unique](<wikilink:Unique>)")
        .replace("[[Clash]]", r"\[\[Clash]]")
        .replace("[Ref *label*][ref]", '[Ref *label*](<wikilink:Current%20title#Ref> "reference title")')
    )
    assert report.unresolved == 2
    assert parse_wikilink_url(wikilink_url("Docs #1", "Chapter #2")) == ("Docs #1", "Chapter #2")
    assert parse_wikilinks(result)["Docs #1"] == "Read"


def test_directory_command_preserves_metadata_edits_trash_and_missing_paths(db: None, tmp_path: Path) -> None:
    owner, outsider = create_user("directory-owner"), create_user("directory-outsider")
    vault = vault_for(owner)
    (tmp_path / "docs").mkdir()
    (tmp_path / ".jj").mkdir()
    (tmp_path / ".jj" / "ignore.md").write_text("ignored")
    (tmp_path / "docs.md").write_text("[Read nested](docs/guide%23one.md#details)")
    (tmp_path / "docs" / "guide#one.md").write_text("# Details\n\nOriginal guide")
    (tmp_path / "missing.MD").write_text("Retained when it disappears")
    (tmp_path / "binary.md").write_bytes(b"\xff\x00")
    (tmp_path / "symlink.md").symlink_to(tmp_path / "docs.md")
    (tmp_path / "asset.jpg").write_bytes(b"binary asset")

    with pytest.raises(CommandError), actor_context(outsider):
        call_command("knowledge_import_markdown", tmp_path, vault=vault.public_id, source="runbooks",
                     actor=outsider.username)

    def run() -> dict[str, object]:
        stdout = StringIO()
        call_command("knowledge_import_markdown", tmp_path, vault=vault.public_id, source="runbooks",
                     actor=owner.username, stdout=stdout)
        return json.loads(stdout.getvalue())

    first = run()
    assert first == {
        "included": 3, "skipped": 4, "created_folders": 1, "created_notes": 3,
        "updated": 3, "unchanged": 0, "missing": 0, "unresolved": 0, "unsupported_links": 0, "conflicts": [],
    }

    with actor_context(owner):
        entry = Entry.objects.get(source__vault=vault, path="docs.md")
        folder = Entry.objects.get(source__vault=vault, path="docs").page
        guide = Page.objects.get(pk=Entry.objects.get(source__vault=vault, path="docs/guide#one.md").page_id)
        note = MarkdownPage.objects.get(pk=entry.page_id)
        assert guide.parent_id == folder.pk
        assert folder.pk != note.pk and folder.title != note.title
        assert Link.objects.backlinks_to(guide).get().source_page_id == note.pk
        assert "#details" in note.body
        assert run()["unchanged"] == 3

        MarkdownPage.objects.write_body(guide, "My own text", title="Renamed # Guide")
        missing = Entry.objects.get(source__vault=vault, path="missing.MD")
        (tmp_path / "missing.MD").unlink()
        (tmp_path / "docs" / "guide#one.md").write_text("Changed directory text")
        second = run()
        assert second["missing"] == 1
        assert second["updated"] == 1
        assert second["conflicts"] == ["docs/guide#one.md"]
        assert Page.objects.get(pk=missing.page_id)
        guide_markdown = MarkdownPage.objects.get(pk=guide.pk)
        assert (guide_markdown.title, guide_markdown.body) == ("Renamed # Guide", "My own text")
        note.refresh_from_db()
        assert parse_wikilinks(note.body) == {"Renamed # Guide": "Read nested"}
        assert Link.objects.backlinks_to(guide).get().source_page_id == note.pk

        guide.trash()
        assert run()["conflicts"] == ["docs/guide#one.md"]
        assert Entry.objects.get(source__vault=vault, path="docs/guide#one.md").page_id == guide.pk


def test_interleaved_import_saves_cannot_overwrite_a_newer_baseline(db: None, tmp_path: Path) -> None:
    owner = create_user("directory-race")
    vault = vault_for(owner)
    file = tmp_path / "guide.md"
    file.write_text("Original")
    with actor_context(owner):
        import_markdown_directory(vault, "stable", tmp_path)
        earlier = Entry.objects.get(source__vault=vault, path="guide.md")
        file.write_text("Committed by a different import")
        assert import_markdown_directory(vault, "stable", tmp_path).updated == 1
        assert _apply_body(earlier, "From the older inventory") == "conflict"
        assert _apply_body(earlier, "Committed by a different import") == "unchanged"
        latest = Entry.objects.get(pk=earlier.pk)
        markdown = MarkdownPage.objects.get(pk=earlier.page_id)
        assert markdown.body == "Committed by a different import"
        assert latest.body_hash == markdown.body_hash


def test_backlink_lookup_reads_only_referenced_live_titles(db: None) -> None:
    owner = create_user("directory-links")
    with actor_context(owner):
        vault = vault_for(owner)
        first = Page.objects.create_in(vault, title="First")
        Page.objects.create_in(vault, title="Unreferenced")
        sample = Page.objects.create_in(vault, title="Sample", body="[[First]]")
        markdown = MarkdownPage.objects.get(pk=sample.pk)
        with CaptureQueriesContext(connection) as queries:
            Link.objects.rebuild_for(markdown)
        title_selects = [query["sql"] for query in queries if "SELECT" in query["sql"] and '"title"' in query["sql"]]
        assert len(title_selects) == 1
        assert " IN " in title_selects[0]
        assert "'First'" in title_selects[0]
        assert Link.objects.backlinks_to(first).get().source_page_id == sample.pk


@pytest.mark.parametrize("swap_parent", [False, True])
def test_markdown_read_cannot_follow_a_symlink_swapped_at_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap_parent: bool,
) -> None:
    root = tmp_path / "root"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "page.md").write_text("inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "page.md").write_text("outside")
    real_open = os.open
    root_fd = real_open(root, os.O_RDONLY | os.O_DIRECTORY)
    swapped = False

    def raced_open(path: str, flags: int, *, dir_fd: int | None = None) -> int:
        nonlocal swapped
        if swap_parent and path == "nested":
            nested.rename(root / "old-nested")
            nested.symlink_to(outside, target_is_directory=True)
            swapped = True
        elif not swap_parent and path == "page.md":
            page = nested / path
            page.unlink()
            page.symlink_to(outside / path)
            swapped = True
        return real_open(path, flags, dir_fd=dir_fd)

    try:
        monkeypatch.setattr(os, "open", raced_open)
        assert _read_markdown(root_fd, "nested/page.md") is None
        assert swapped
    finally:
        os.close(root_fd)


def test_same_source_links_and_multiline_reference_suffixes() -> None:
    targets = {"README.md": "Readme", "Guide.md": "Guide"}
    report = ImportReport()
    body = (
        "[Intro](README.md#intro) and [[README#intro|Intro]] and [Top](README.md)\n\n"
        "> [Quoted][multi\n> word] and *kept*.\n\n"
        "- [Listed][multi\n  word] and kept.\n\n"
        "[multi word]: Guide.md\n"
    )
    result = _DirectoryLinks(sorted(targets), targets).rewrite("README.md", body, report)
    assert result == (
        "[Intro](<#intro>) and [Intro](<#intro>) and [Top](<#>)\n\n"
        "> [Quoted](<wikilink:Guide>) and *kept*.\n\n"
        "- [Listed](<wikilink:Guide>) and kept.\n\n"
        "[multi word]: Guide.md\n"
    )
    assert report.unresolved == report.unsupported_links == 0
    assert parse_wikilinks(result) == {"Guide": "Quoted"}


def test_directory_rewrite_does_not_bind_ambiguous_wiki_to_authored_title(db: None, tmp_path: Path) -> None:
    owner = create_user("directory-ambiguity")
    vault = vault_for(owner)
    for directory in ("a", "b"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "Clash.md").write_text(directory)
    (tmp_path / "source.md").write_text("[[Clash#Fragment|Keep this label]]")
    with actor_context(owner):
        authored = Page.objects.create_in(vault, title="Clash")
        report = import_markdown_directory(vault, "stable", tmp_path)
        assert report.unresolved == 1
        source = Entry.objects.get(source__vault=vault, path="source.md")
        assert MarkdownPage.objects.get(pk=source.page_id).body == r"\[\[Clash#Fragment|Keep this label]]"
        assert not Link.objects.backlinks_to(authored).exists()


@pytest.mark.parametrize("starts_as_folder", [False, True])
def test_kind_change_preserves_binding_and_blocks_incompatible_descendants(
    db: None, tmp_path: Path, starts_as_folder: bool,
) -> None:
    owner = create_user("directory-kind")
    vault = vault_for(owner)
    path = tmp_path / "switch.md"
    child = path / "child.md"
    if starts_as_folder:
        path.mkdir()
        child.write_text("a child")
    else:
        path.write_text("a note")
    with actor_context(owner):
        import_markdown_directory(vault, "stable", tmp_path)
        original = Entry.objects.get(source__vault=vault, path=path.name)
        if starts_as_folder:
            child.unlink()
            path.rmdir()
            path.write_text("now a note")
            expected_conflicts = ["switch.md"]
        else:
            path.unlink()
            path.mkdir()
            child.write_text("now a child")
            expected_conflicts = ["switch.md", "switch.md/child.md"]
        report = import_markdown_directory(vault, "stable", tmp_path)
        assert report.conflicts == expected_conflicts
        assert report.created_notes == report.created_folders == 0
        assert Entry.objects.get(pk=original.pk).page_id == original.page_id
        kind = Page.PageKind.FOLDER if starts_as_folder else Page.PageKind.NOTE
        assert Page.objects.get(pk=original.page_id).kind == kind


def test_body_apply_rechecks_trash_at_the_page_lock(
    db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = create_user("directory-trash-race")
    vault = vault_for(owner)
    (tmp_path / "guide.md").write_text("Original")
    with actor_context(owner):
        import_markdown_directory(vault, "stable", tmp_path)
        entry = Entry.objects.get(source__vault=vault, path="guide.md")
        page = Page.objects.get(pk=entry.page_id)
        system_queryset = Page.system_queryset
        trashed = False

        def lock_after_trash(cls, *, lock: tuple[str, ...] | None = None):
            nonlocal trashed
            if lock == ("self",) and not trashed:
                trashed = True
                page.trash()
            return system_queryset(lock=lock)

        monkeypatch.setattr(Page, "system_queryset", classmethod(lock_after_trash))
        assert _apply_body(entry, "Pending directory text") == "conflict"
        assert MarkdownPage.objects.including_trashed().get(pk=page.pk).body == "Original"


def test_native_wiki_backlinks_decode_markdown_escapes_and_entities_once(db: None) -> None:
    owner = create_user("directory-escaped-links")
    with actor_context(owner):
        vault = vault_for(owner)
        target = Page.objects.create_in(vault, title="R&D")
        escaped_target = Page.objects.create_in(vault, title="R&amp;D")
        body = r"[[R&amp;D|Plan &amp; review]] and [[R\&amp;D|Plan \&amp; review]] and \[[R&D]]"
        source = Page.objects.create_in(vault, title="Source", body=body)
        assert parse_wikilinks(body) == {"R&D": "Plan & review", "R&amp;D": "Plan &amp; review"}
        assert Link.objects.backlinks_to(target).get().source_page_id == source.pk
        assert Link.objects.backlinks_to(escaped_target).get().source_page_id == source.pk


def test_directory_brackets_treat_query_punctuation_as_literal_filename(db: None, tmp_path: Path) -> None:
    owner = create_user("directory-question")
    vault = vault_for(owner)
    (tmp_path / "Guide?draft.md").write_text("Directory draft")
    (tmp_path / "source.md").write_text(
        "[[Guide?draft|Draft]] and [[Missing?draft#Details]] and [External](https://example.org/?draft)",
    )
    with actor_context(owner):
        foreign = Page.objects.create_in(vault, title="Missing?draft")
        report = import_markdown_directory(vault, "stable", tmp_path)
        guide = Entry.objects.get(source__vault=vault, path="Guide?draft.md").page
        source = Entry.objects.get(source__vault=vault, path="source.md")
        markdown = MarkdownPage.objects.get(pk=source.page_id)
        assert report.unresolved == 1
        assert parse_wikilinks(markdown.body) == {guide.title: "Draft"}
        assert r"\[\[Missing?draft#Details]]" in markdown.body
        assert "[External](https://example.org/?draft)" in markdown.body
        assert Link.objects.backlinks_to(guide).get().source_page_id == source.page_id
        assert not Link.objects.backlinks_to(foreign).exists()
