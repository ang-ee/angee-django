"""Local source reconciliation through the native Knowledge write and link owners."""

from __future__ import annotations

import json
from io import StringIO
from typing import TYPE_CHECKING

import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context

from angee.iam.testing import create_user
from angee.knowledge.import_markdown import ImportReport, _apply_body, _DirectoryLinks, import_markdown_directory
from angee.knowledge.markdown import parse_wikilink_url, parse_wikilinks, wikilink_url
from angee.knowledge.testing import vault_for

if TYPE_CHECKING:
    from pathlib import Path

Entry = apps.get_model("knowledge", "MarkdownImportEntry")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
Link = apps.get_model("knowledge", "Link")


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
        "updated": 3, "unchanged": 0, "missing": 0, "unresolved": 0, "conflicts": [],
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
