"""Tests for knowledge models, manager factories, and REBAC scoping."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any
from unittest.mock import Mock

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from rebac import (
    MissingActorError,
    PermissionDenied,
    actor_context,
    system_context,
)

from angee.base.models.locks import StaleRevisionError
from angee.base.permissions import require_save_allowed
from angee.base.testing.permissions import grant_test_relation as _grant
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user
from angee.knowledge import models as knowledge_models
from angee.knowledge import schema as knowledge_schema
from angee.knowledge.models import (
    SectionNotFoundError,
    StaleBodyError,
    UnsupportedPageKindError,
    parse_wikilinks,
)
from angee.knowledge.testing import vault_for
from angee.mcp.graphql import execute_under_actor

Link = apps.get_model("knowledge", "Link")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")
VaultContribution = apps.get_model("knowledge", "VaultContribution")


@pytest.mark.parametrize("worker", [False, True])
def test_create_for_sets_owner_and_audit_stamps(db: None, worker: bool) -> None:
    """The vault factory persists ownership and stamps the creating actor."""

    alice = create_user("alice")

    with system_context(reason="test.knowledge.worker") if worker else nullcontext(), actor_context(alice):
        vault = Vault.objects.create_for(alice, name="Research")

    assert vault.owner == alice
    assert vault.created_by == alice
    assert str(vault.sqid).startswith("vlt_")


def test_factory_rows_stay_gated_after_creation(db: None) -> None:
    """The create-time elevation must not survive on the returned instance."""

    alice = create_user("alice")
    bob = create_user("bob")
    vault = vault_for(alice)

    assert getattr(vault, "_rebac_sudo_reason", None) is None
    with actor_context(bob), pytest.raises(PermissionDenied):
        vault.as_user(bob).save(update_fields=("name",))



def test_page_tree_expressions_read_through_the_reader_or_the_ambient_scope(db: None) -> None:
    """Roots and expandability read the actor's pages; system context reads all; no actor fails closed."""

    owner, outsider = create_user("tree-owner"), create_user("tree-outsider")
    with actor_context(owner):
        vault = vault_for(owner)
        folder = Page.objects.create_in(vault, title="Folder", kind=Page.PageKind.FOLDER)
        Page.objects.create_in(vault, title="Child", parent=folder)

    def tree() -> list[tuple[str, bool, bool]]:
        rows = Page._base_manager.filter(vault=vault).annotate(
            root=Page.objects.navigation_root_expression(), expandable=Page.objects.has_children_expression(),
        )
        return list(rows.order_by("title").values_list("title", "root", "expandable"))

    readable = [("Child", False, False), ("Folder", True, True)]
    with system_context(reason="test.knowledge.page_tree"):
        assert tree() == readable
    with actor_context(owner):
        assert tree() == readable
    with actor_context(outsider):
        assert tree() == [("Child", True, False), ("Folder", True, False)]
    with pytest.raises(MissingActorError):
        Page.objects.has_children_expression()
    with pytest.raises(MissingActorError):
        Page.objects.navigation_root_expression()
    # Schema composition reads an expression's output field from emptied rows.
    assert Page.objects.none().navigation_root_expression().output_field is not None

def test_create_for_refuses_foreign_owner(db: None) -> None:
    """A vault may only be created for the acting user."""

    alice = create_user("alice")
    bob = create_user("bob")

    with actor_context(alice), pytest.raises(PermissionDenied):
        Vault.objects.create_for(bob, name="Gift")


def test_create_vault_requires_an_authenticated_actor(db: None) -> None:
    """Anonymous and actor-less calls cannot create vaults."""

    anonymous = AnonymousUser()

    with actor_context(anonymous), pytest.raises(PermissionDenied):
        Vault.objects.create_for(anonymous, name="Nope")
    with pytest.raises(MissingActorError):
        Vault.objects.create_for(None, name="Nope")


def test_create_in_requires_vault_write(db: None) -> None:
    """Only actors who can write the vault may add pages to it."""

    alice = create_user("alice")
    bob = create_user("bob")
    vault = vault_for(alice)

    with actor_context(bob), pytest.raises(PermissionDenied):
        Page.objects.create_in(vault, title="Intruder")

    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Reading list")

    assert page.kind == Page.PageKind.NOTE
    assert page.created_by == alice
    assert [row.title for row in Page.objects.as_user(alice)] == ["Reading list"]
    assert list(Page.objects.as_user(bob)) == []


def test_create_in_refuses_cross_vault_parent(db: None) -> None:
    """A parent from another vault would leak access across the boundary."""

    alice = create_user("alice")
    research = vault_for(alice, name="Research")
    journal = vault_for(alice, name="Journal")
    with actor_context(alice):
        folder = Page.objects.create_in(journal, title="Projects", kind=Page.PageKind.FOLDER)
        with pytest.raises(ValueError, match="same vault"):
            Page.objects.create_in(research, parent=folder, title="Escapee")


@pytest.mark.parametrize("kind", ["folder", "note"])
def test_create_in_reports_duplicate_title_as_validation(db: None, kind: str) -> None:
    alice = create_user("duplicate-title")
    vault = vault_for(alice)
    with actor_context(alice):
        Page.objects.create_in(vault, title="Existing", kind=kind)
        with pytest.raises(ValidationError, match="A page with this title already exists in this vault"):
            Page.objects.create_in(vault, title="Existing", kind=kind)


def test_create_in_translates_the_database_title_constraint_after_its_savepoint(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = create_user("database-duplicate-title")
    vault = vault_for(alice)
    with actor_context(alice):
        Page.objects.create_in(vault, title="Existing")
    monkeypatch.setattr(MarkdownPage, "full_clean", lambda _self: None)

    with actor_context(alice), pytest.raises(
        ValidationError,
        match="A page with this title already exists in this vault",
    ):
        Page.objects.create_in(vault, title="Existing")


def test_vault_sharing_manages_viewers_and_contributors(db: None) -> None:
    """The share holder manages both direct vault-sharing relations and editors do not."""

    alice = create_user("alice")
    editor = create_user("editor")
    viewer = create_user("viewer")
    contributor = create_user("contributor")
    vault = vault_for(alice)
    _grant(vault, "editor", editor)

    for relation, subject in (
        ("viewer", viewer),
        ("contributor", contributor),
    ):
        with actor_context(editor), pytest.raises(PermissionDenied):
            vault.with_actor(editor).grant_record_access(relation, subject)
    assert Vault.get_rebac_grantable() == {
        "viewer": "share",
        "contributor": "share",
    }

    with actor_context(alice):
        vault.with_actor(alice).grant_record_access("viewer", viewer)
        vault.with_actor(alice).grant_record_access("contributor", contributor)
        assert [row.name for row in Vault.objects.as_user(viewer)] == ["Research"]
        assert vault.with_actor(contributor).has_access("contribute")
        vault.with_actor(alice).revoke_record_access("viewer", viewer)
        vault.with_actor(alice).revoke_record_access("contributor", contributor)
        assert list(Vault.objects.as_user(viewer)) == []
        assert not vault.with_actor(contributor).has_access("read")
        with pytest.raises(ValueError):
            vault.grant_record_access("editor", viewer)


def test_vault_contribution_requires_both_ends_and_each_end_can_remove_it(db: None) -> None:
    source_owner = create_user("vault-contribution-source-owner")
    destination_owner = create_user("vault-contribution-destination-owner")
    destination_writer = create_user("vault-contribution-destination-writer")
    destination_service = apps.get_model("iam", "User").objects.create_user(
        username="vault-contribution-destination-service",
        kind="service",
    )
    source = vault_for(source_owner, name="Source")
    destination = vault_for(destination_owner, name="Destination")
    _grant(destination, "viewer", source_owner)

    with actor_context(source_owner), pytest.raises(
        ValidationError,
        match="Choose a destination folder you may contribute to",
    ):
        VaultContribution.objects.offer_many((source,), destination)

    _grant(destination, "contributor", source_owner)
    _grant(destination, "editor", destination_writer)
    _grant(destination, "editor", destination_service)
    with actor_context(source_owner):
        contribution = VaultContribution.objects.offer_many((source,), destination)[0]
        assert VaultContribution.objects.offer_many((source,), destination)[0].pk == contribution.pk
    assert source.with_actor(destination_writer).has_access("read")
    assert not source.with_actor(destination_service).has_access("read")

    with actor_context(destination_writer):
        assert VaultContribution.objects.end(source=source, destination=destination) == 1
    assert not source.with_actor(destination_writer).has_access("read")

    with actor_context(source_owner):
        VaultContribution.objects.offer_many((source,), destination)
        assert VaultContribution.objects.end(source=source, destination=destination) == 1

    with system_context(reason="test.knowledge.vault-contribution.trash"):
        destination.trash(reason="Closed")
    with actor_context(source_owner), pytest.raises(
        ValidationError,
        match="source or destination vault is unavailable",
    ):
        VaultContribution.objects.offer_many((source,), destination)


def test_copy_origin_does_not_join_the_copy_and_source_permissions(db: None) -> None:
    source_owner = create_user("copy-origin-source-owner")
    destination_owner = create_user("copy-origin-destination-owner")
    copy_writer = create_user("copy-origin-copy-writer")
    source_reader = create_user("copy-origin-source-reader")
    source_vault = vault_for(source_owner, name="Copy source")
    destination_vault = vault_for(destination_owner, name="Copy destination")
    with actor_context(source_owner):
        source = Page.objects.create_in(source_vault, title="Source", body="Source body")
    with actor_context(destination_owner):
        destination = Page.objects.create_in(
            destination_vault,
            title="Destination",
            kind=Page.PageKind.FOLDER,
        )
    _grant(destination_vault, "contributor", source_owner)
    _grant(destination_vault, "editor", copy_writer)
    _grant(source_vault, "viewer", source_reader)
    with actor_context(source_owner):
        expected = Page.objects.offer_contribution(destination, (source,))
    with actor_context(destination_owner):
        copy = Page.objects.copy_contribution(destination, expected)[0]
    with actor_context(source_owner):
        VaultContribution.objects.end(source=source_vault, destination=destination_vault)

    assert copy.copied_from_id == source.pk
    assert copy.with_actor(copy_writer).has_access("write")
    assert not source.with_actor(copy_writer).has_access("read")
    assert source.with_actor(source_reader).has_access("read")
    assert not copy.with_actor(source_reader).has_access("read")
    assert Page.objects.with_actor(copy_writer).filter(pk=copy.pk).exists()
    assert not Page.objects.with_actor(copy_writer).filter(pk=source.pk).exists()
    assert Page.objects.with_actor(source_reader).filter(pk=source.pk).exists()
    assert not Page.objects.with_actor(source_reader).filter(pk=copy.pk).exists()


def test_copy_contribution_refuses_one_unreadable_source_and_creates_nothing(db: None) -> None:
    contributor = create_user("copy-atomic-contributor")
    accepter = create_user("copy-atomic-accepter")
    first_vault = vault_for(contributor, name="First source")
    second_vault = vault_for(contributor, name="Second source")
    destination_vault = vault_for(accepter, name="Atomic destination")
    with actor_context(contributor):
        first = Page.objects.create_in(first_vault, title="First", body="First body")
        second = Page.objects.create_in(second_vault, title="Second", body="Second body")
    with actor_context(accepter):
        destination = Page.objects.create_in(
            destination_vault,
            title="Destination",
            kind=Page.PageKind.FOLDER,
        )
    _grant(destination_vault, "contributor", contributor)
    with actor_context(contributor):
        expected = Page.objects.offer_contribution(destination, (first, second))
        VaultContribution.objects.end(source=second_vault, destination=destination_vault)

    with actor_context(accepter), pytest.raises(
        PermissionDenied,
        match="Second.*absent or inaccessible",
    ):
        Page.objects.copy_contribution(
            destination.public_id,
            (item.as_state() for item in expected),
        )

    assert not Page.system_queryset().filter(
        vault=destination_vault,
        title__in=("First", "Second"),
    ).exists()


def test_copy_origin_never_blocks_actor_owned_source_or_destination_deletion(db: None) -> None:
    contributor = create_user("copy-delete-contributor")
    destination_owner = create_user("copy-delete-destination-owner")
    page_vault = vault_for(contributor, name="Page deletion source")
    folder_vault = vault_for(contributor, name="Folder deletion source")
    vault_vault = vault_for(contributor, name="Vault deletion source")
    destination_vault = vault_for(destination_owner, name="Deletable destination")
    with actor_context(contributor):
        page_folder = Page.objects.create_in(
            page_vault,
            title="Page source folder",
            kind=Page.PageKind.FOLDER,
        )
        page_source = Page.objects.create_in(page_vault, parent=page_folder, title="Page source", body="Body")
        folder = Page.objects.create_in(
            folder_vault,
            title="Folder source folder",
            kind=Page.PageKind.FOLDER,
        )
        folder_source = Page.objects.create_in(
            folder_vault,
            parent=folder,
            title="Folder source",
            body="Body",
        )
        vault_folder = Page.objects.create_in(
            vault_vault,
            title="Vault source folder",
            kind=Page.PageKind.FOLDER,
        )
        vault_source = Page.objects.create_in(
            vault_vault,
            parent=vault_folder,
            title="Vault source",
            body="Body",
        )
    with actor_context(destination_owner):
        destination = Page.objects.create_in(
            destination_vault,
            title="Destination folder",
            kind=Page.PageKind.FOLDER,
        )
    _grant(destination_vault, "contributor", contributor)
    with actor_context(contributor):
        expected = Page.objects.offer_contribution(
            destination,
            (page_source, folder_source, vault_source),
        )
    with actor_context(destination_owner):
        copies = Page.objects.copy_contribution(destination, expected)

    with actor_context(contributor):
        Page.objects.get(pk=page_source.pk).delete()
        Page.objects.get(pk=page_folder.pk).delete()
        Vault.objects.get(pk=page_vault.pk).delete()
        Page.objects.get(pk=folder.pk).delete()
        Vault.objects.get(pk=folder_vault.pk).delete()
        Vault.objects.get(pk=vault_vault.pk).delete()
    for copy in copies:
        copy.refresh_from_db()
        assert copy.copied_from_id is None
    assert Page.system_queryset().filter(pk__in=[copy.pk for copy in copies]).count() == 3

    with actor_context(destination_owner):
        Page.objects.filter(pk__in=[copy.pk for copy in copies]).delete()
        Page.objects.get(pk=destination.pk).delete()
    assert not Page.system_queryset().filter(
        pk__in=(*[copy.pk for copy in copies], destination.pk)
    ).exists()


def test_folder_delete_cascades_past_foreign_children(db: None) -> None:
    """Deleting a folder passes the gate on children other users created."""

    alice = create_user("alice")
    editor = create_user("editor")
    vault = vault_for(alice)
    _grant(vault, "editor", editor)
    with actor_context(alice):
        folder = Page.objects.create_in(vault, title="Projects", kind=Page.PageKind.FOLDER)
    with actor_context(editor):
        Page.objects.create_in(vault, parent=folder, title="Editor child")

    with actor_context(alice):
        Page.objects.as_user(alice).get(title="Projects").delete()

    with actor_context(alice):
        assert not Page.objects.as_user(alice).exists()


@pytest.mark.parametrize("worker", [False, True])
def test_write_body_creates_updates_and_guards(db: None, worker: bool) -> None:
    """Body writes upsert the sidecar, derive hash facts, and reject stale tokens."""

    alice = create_user("alice")
    bob = create_user("bob")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Draft")
        markdown = MarkdownPage.objects.write_body(page, "one two three")

    assert markdown.word_count == 3
    assert markdown.body_hash == MarkdownPage.hash_body("one two three")
    assert markdown.created_by == alice

    with actor_context(alice):
        with pytest.raises(StaleBodyError):
            MarkdownPage.objects.write_body(page, "other", expected_hash="stale")
        updated = MarkdownPage.objects.write_body(
            page,
            "rewritten",
            expected_hash=markdown.body_hash,
        )
    assert updated.body == "rewritten"
    assert updated.word_count == 1

    _grant(vault, "viewer", bob)
    with (
        system_context(reason="test.knowledge.worker") if worker else nullcontext(),
        actor_context(bob),
        pytest.raises(PermissionDenied),
    ):
        MarkdownPage.objects.write_body(page, "vandalised")


def test_write_body_saves_title_atomically_and_validates_it(db: None) -> None:
    """A form save cannot persist its title or body without the other half."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Draft")
        Page.objects.create_in(vault, title="Taken")
        saved = MarkdownPage.objects.write_body(page, "Original", title="Saved")
        assert saved.title == "Saved"
        for title in ("", "Taken", "x" * 513):
            with pytest.raises(ValidationError):
                MarkdownPage.objects.write_body(page, "Must not persist", title=title, expected_hash=saved.body_hash)
        with pytest.raises(StaleBodyError):
            MarkdownPage.objects.write_body(page, "Stale body", title="Stale title", expected_hash="stale")
        stored = MarkdownPage.objects.get(pk=page.pk)
        assert (stored.title, stored.body, stored.body_hash) == ("Saved", "Original", saved.body_hash)


def test_write_body_rejects_bodyless_kinds(db: None) -> None:
    """Folder pages carry no markdown body sidecar."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        folder = Page.objects.create_in(vault, title="Projects", kind=Page.PageKind.FOLDER)
        with pytest.raises(UnsupportedPageKindError):
            MarkdownPage.objects.write_body(folder, "nope")


def test_page_requires_its_structural_markdown_child(db: None) -> None:
    """A canonical Page resolves Markdown once and refuses every other content shape."""

    alice = create_user("markdown-child-owner")
    vault = vault_for(alice)
    with actor_context(alice):
        note = Page.objects.create_in(vault, title="Note", body="Body")
        folder = Page.objects.create_in(vault, title="Folder", kind=Page.PageKind.FOLDER)
        note = Page.objects.get(pk=note.pk)
        folder = Page.objects.get(pk=folder.pk)

        assert note.require_markdown().body == "Body"
        with pytest.raises(UnsupportedPageKindError, match="This page is not a Markdown page"):
            folder.require_markdown()


def test_excerpt_truncates_long_bodies(db: None) -> None:
    """The excerpt keeps short bodies intact and ellipsizes long ones."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Long read")
        markdown = MarkdownPage.objects.write_body(page, "word " * 100)

    assert markdown.excerpt.endswith("…")
    assert len(markdown.excerpt) <= MarkdownPage.excerpt_chars + 1
    assert MarkdownPage(body="short").excerpt == "short"


def test_parse_wikilinks_extracts_target_and_display() -> None:
    """Wikilinks split on ``|`` for display and drop ``#fragment`` from targets."""

    assert parse_wikilinks("see [[Target|the target]] and [[Other#heading]]") == {
        "Target": "the target",
        "Other": "",
    }


def test_native_markdown_wikilinks_index_encoded_titles_and_ignore_code(db: None) -> None:
    alice = create_user("markdown-links")
    vault = vault_for(alice)
    with actor_context(alice):
        target = Page.objects.create_in(vault, title="Guide # [one]")
        source = Page.objects.create_in(vault, title="Source", body=(
            f"[A **bold** guide](<{target.wikilink_url}>)\n\n"
            "`[[Inline code]]`\n\n```md\n[[Code block]]\n```"
        ))
    link = Link._base_manager.get(source_page=source)
    assert (link.target_text, link.display_text, link.target_page_id) == (target.title, "A bold guide", target.pk)


def test_body_save_builds_resolved_and_dangling_links(db: None) -> None:
    """Saving a body indexes its wikilinks, resolved against same-vault titles."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        target = Page.objects.create_in(vault, title="Target")
        source = Page.objects.create_in(vault, title="Source")
        MarkdownPage.objects.write_body(source, "see [[Target]] and [[Ghost]]")

    links = {link.target_text: link for link in Link._base_manager.filter(source_page=source)}
    assert links["Target"].is_resolved
    assert links["Target"].target_page_id == target.pk
    assert not links["Ghost"].is_resolved
    assert links["Ghost"].target_page_id is None


def test_editing_body_replaces_stale_links(db: None) -> None:
    """A re-saved body fully replaces the page's previous link set."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Source")
        MarkdownPage.objects.write_body(page, "[[Alpha]]")
        MarkdownPage.objects.write_body(page, "[[Beta]]")

    assert [link.target_text for link in Link._base_manager.filter(source_page=page)] == ["Beta"]


def test_target_lifecycle_refreshes_exact_title_links_including_bulk_trash(db: None) -> None:
    owner = create_user("link-lifecycle")
    vault = vault_for(owner)
    with actor_context(owner):
        source = Page.objects.create_in(vault, title="Source", body="[[Target]] [[target]] [[Renamed]]")
        target = Page.objects.create_in(vault, title="Target")

        def resolved() -> dict[str, int | None]:
            return dict(Link.objects.filter(source_page=source).values_list("target_text", "target_page_id"))

        assert resolved() == {"Target": target.pk, "target": None, "Renamed": None}
        target.title = "Renamed"
        target.save(update_fields=["title"])
        assert resolved() == {"Target": None, "target": None, "Renamed": target.pk}
        Page.objects.filter(pk=target.pk).trash()
        assert set(resolved().values()) == {None}
        Page.objects.filter(pk=target.pk).restore()
        assert resolved()["Renamed"] == target.pk


def test_backlinks_respect_source_page_read(db: None) -> None:
    """A backlink is visible only to actors who can read its source page."""

    alice = create_user("alice")
    bob = create_user("bob")
    vault = vault_for(alice)
    with actor_context(alice):
        target = Page.objects.create_in(vault, title="Target")
        linker = Page.objects.create_in(vault, title="Linker")
        MarkdownPage.objects.write_body(linker, "ref [[Target]]")

    assert Link.objects.as_user(alice).filter(target_page=target).count() == 1

    _grant(target, "viewer", bob)  # bob reads the target, not the linking source
    assert list(Link.objects.as_user(bob).filter(target_page=target)) == []


def test_patch_section_splices_guards_and_reindexes(db: None) -> None:
    """A section patch CAS-guards and rebuilds backlinks."""

    alice = create_user("alice")
    vault = vault_for(alice)
    body = "# Doc\n\nintro\n\n## Usage\n\nold usage\n\n## Notes\n\nkeep me\n"
    with actor_context(alice):
        target = Page.objects.create_in(vault, title="Target")
        page = Page.objects.create_in(vault, title="Guide")
        markdown = MarkdownPage.objects.write_body(page, body)

        with pytest.raises(StaleBodyError):
            MarkdownPage.objects.patch_section(page, ["Usage"], "replace", "blocked", expected_hash="stale")
        with pytest.raises(SectionNotFoundError):
            MarkdownPage.objects.patch_section(page, ["Missing"], "replace", "nope")

        patched = MarkdownPage.objects.patch_section(
            page,
            ["Usage"],
            "replace",
            "see [[Target]]",
            expected_hash=markdown.body_hash,
        )

    assert "see [[Target]]" in patched.body
    assert "old usage" not in patched.body
    assert "keep me" in patched.body  # sibling section untouched

    links = {link.target_text: link for link in Link._base_manager.filter(source_page=page)}
    assert links["Target"].is_resolved
    assert links["Target"].target_page_id == target.pk


def test_replace_unique_swaps_exact_text_with_guard(db: None) -> None:
    """An exact-string replace CAS-guards and swaps the single occurrence."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Doc")
        markdown = MarkdownPage.objects.write_body(page, "alpha beta gamma")

        with pytest.raises(StaleBodyError):
            MarkdownPage.objects.replace_unique(page, "beta", "BETA", expected_hash="stale")
        updated = MarkdownPage.objects.replace_unique(page, "beta", "BETA", expected_hash=markdown.body_hash)

    assert updated.body == "alpha BETA gamma"


def test_append_and_prepend_grow_body(db: None) -> None:
    """Whole-page append/prepend join one blank apart and CAS-guard."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Log")
        first = MarkdownPage.objects.write_body(page, "first line")

        with pytest.raises(StaleBodyError):
            MarkdownPage.objects.append(page, "blocked", expected_hash="stale")

        appended = MarkdownPage.objects.append(page, "second line", expected_hash=first.body_hash)
        prepended = MarkdownPage.objects.prepend(page, "header", expected_hash=appended.body_hash)

    assert appended.body == "first line\n\nsecond line"
    assert prepended.body == "header\n\nfirst line\n\nsecond line"


@pytest.mark.django_db(transaction=True)
def test_mcp_body_write_updates_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """A section patch driven through the MCP engine updates the body."""

    parts = {key: tuple(knowledge_schema.schemas["public"].get(key, ())) for key in SCHEMA_PART_KEYS}
    schemas = GraphQLSchemas([SchemaAddon({"public": parts})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Guide")
        markdown = MarkdownPage.objects.write_body(page, "# Doc\n\nintro\n\n## Usage\n\nold usage\n")

    document = (
        "mutation ($page: ID!, $heading_path: [String!]!, $op: SectionOp!, $content: String!) "
        "{ patch_page_section(page: $page, heading_path: $heading_path, op: $op, content: $content) "
        "{ ok error_code markdown { body_hash } } }"
    )
    variables = {
        "page": str(page.sqid),
        "heading_path": ["Usage"],
        "op": "REPLACE",
        "content": "new usage through mcp",
    }
    with actor_context(alice):
        data = async_to_sync(execute_under_actor)("public", document, variables)

    assert data["patch_page_section"]["ok"] is True
    markdown.refresh_from_db()
    assert "new usage through mcp" in markdown.body


def test_lexical_retrieval_matches_title_and_body_scoped_to_actor(db: None) -> None:
    """The lexical provider matches title or body and row-scopes to the actor."""

    alice = create_user("alice")
    bob = create_user("bob")
    vault = vault_for(alice)
    with actor_context(alice):
        recipes = Page.objects.create_in(vault, title="Recipes")
        MarkdownPage.objects.write_body(recipes, "uses paprika and cumin")
        shopping = Page.objects.create_in(vault, title="Shopping")
        MarkdownPage.objects.write_body(shopping, "milk eggs bread")

    with actor_context(alice):
        assert [hit.page.title for hit in vault.retrieval.search("paprika").hits] == ["Recipes"]  # body match
        assert [hit.page.title for hit in vault.retrieval.search("shopping").hits] == ["Shopping"]  # title match

    with actor_context(bob):
        assert list(vault.retrieval.search("paprika").hits) == []  # bob reads nothing here


def _rename(vault: Any, name: str) -> None:
    """Rename ``vault`` through the ordinary gated save path."""

    vault.name = name
    vault.save(update_fields=("name",))


def test_markdown_save_rejects_a_concurrent_title_edit_with_native_page_revision(db) -> None:
    owner = create_user("knowledge-title-concurrency")
    vault = vault_for(owner)
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Draft")
        body = MarkdownPage.objects.write_body(page, "Original body")
        baseline_revision, baseline_hash = body.revision, body.body_hash
        changed = Page.objects.get(pk=page.pk)
        changed.title = "Concurrent title"
        changed.save(update_fields={"title"})
        with pytest.raises(StaleRevisionError):
            MarkdownPage.objects.write_body(
                page, "Must not replace body", title="Stale title", expected_hash=baseline_hash,
                expected_revision=baseline_revision,
            )
        stored = MarkdownPage.objects.get(pk=page.pk)
        assert (stored.title, stored.body) == ("Concurrent title", "Original body")
        saved = MarkdownPage.objects.write_body(
            stored, "Accepted body", title="Accepted title", expected_hash=stored.body_hash,
            expected_revision=stored.revision,
        )
        assert saved.revision == stored.revision + 1
        assert (saved.title, saved.body) == ("Accepted title", "Accepted body")


def test_write_body_refuses_a_reader_before_the_title_is_validated(db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller who may not write the page gets the save's own refusal, and the title's validators never run."""

    alice = create_user("alice")
    bob = create_user("bob")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Draft")
        MarkdownPage.objects.write_body(page, "Original")
    _grant(vault, "viewer", bob)
    spy = Mock(side_effect=ValidationError("Not a title.", code="invalid"))
    monkeypatch.setattr(MarkdownPage._meta.get_field("title"), "validators", [spy])

    with actor_context(bob):
        with pytest.raises(PermissionDenied) as refused:
            MarkdownPage.objects.write_body(page, "Vandalised", title="Renamed")
        row = MarkdownPage.objects.get(pk=page.pk)
        row.body, row.title = "Vandalised", "Renamed"
        with pytest.raises(PermissionDenied) as saved:
            row.save(update_fields={"body", "title"})

    assert str(refused.value) == str(saved.value)
    spy.assert_not_called()
    stored = MarkdownPage._base_manager.get(pk=page.pk)
    assert (stored.title, stored.body) == ("Draft", "Original")


def test_write_body_decides_the_title_save_on_the_fields_it_writes(db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The decision is asked for the partial save ``write_body`` makes, the body and the title, not a full one."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Draft")
    decided: list[Any] = []

    def recording(instance: Any, *, update_fields: Any = None) -> None:
        decided.append(update_fields)
        require_save_allowed(instance, update_fields=update_fields)

    monkeypatch.setattr(knowledge_models, "require_save_allowed", recording)

    with actor_context(alice):
        MarkdownPage.objects.write_body(page, "Body", title="Titled")

    assert decided == [{"body", "title"}]
