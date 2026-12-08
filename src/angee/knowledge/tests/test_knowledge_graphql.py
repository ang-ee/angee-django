"""Tests for the knowledge addon's GraphQL surfaces."""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from graphql import GraphQLInputObjectType
from rebac import actor_context, system_context, to_subject_ref
from rebac.roles import grant

from angee.base.testing.permissions import grant_test_relation as _grant
from angee.graphql import records as record_schemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.retrieval import LexicalRetrievalBackend
from angee.knowledge.testing import vault_for
from angee.knowledge.tests.retrieval import ReverseRetrieval
from angee.provenance.context import changeset_model

knowledge_schema = importlib.import_module("angee.knowledge.schema")

MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")
VaultContribution = apps.get_model("knowledge", "VaultContribution")


def test_vault_contributions_are_listed_and_ended_from_either_authorized_side(db: None) -> None:
    source_owner = create_user("vault-edge-source-owner")
    destination_owner = create_user("vault-edge-destination-owner")
    destination_writer = create_user("vault-edge-destination-writer")
    source = vault_for(source_owner, name="Source vault")
    destination = vault_for(destination_owner, name="Destination vault")
    _grant(destination, "contributor", source_owner)
    _grant(destination, "editor", destination_writer)
    with actor_context(source_owner):
        contribution = VaultContribution.objects.offer_many((source,), destination)[0]

    schema = addon_schema(knowledge_schema.schemas, "console", record_schemas.schemas)
    query = """query Contributions($destination: String!) {
      vault_contributions(where: {destination: {_eq: $destination}}) {
        id source destination
      }
    }"""
    variables = {"destination": _public_id(destination)}
    expected = [{
        "id": _public_id(contribution),
        "source": _public_id(source),
        "destination": _public_id(destination),
    }]
    assert result_data(execute_schema(schema, query, variables, user=source_owner))[
        "vault_contributions"
    ] == expected
    assert result_data(execute_schema(schema, query, variables, user=destination_writer))[
        "vault_contributions"
    ] == expected

    delete = """mutation End($id: String!) {
      delete_vault_contributions_by_pk(id: $id) { id source destination }
    }"""
    ended = result_data(execute_schema(
        schema,
        delete,
        {"id": _public_id(contribution)},
        user=destination_writer,
    ))["delete_vault_contributions_by_pk"]
    assert ended == expected[0]
    assert not VaultContribution.system_queryset().filter(pk=contribution.pk).exists()

    with actor_context(source_owner):
        contribution = VaultContribution.objects.offer_many((source,), destination)[0]
    ended = result_data(execute_schema(
        schema,
        delete,
        {"id": _public_id(contribution)},
        user=source_owner,
    ))["delete_vault_contributions_by_pk"]
    assert ended["id"] == _public_id(contribution)


def test_page_copy_origin_is_projected_only_when_the_reader_can_read_the_source(db: None) -> None:
    source_owner = create_user("copy-origin-graphql-source")
    destination_owner = create_user("copy-origin-graphql-destination")
    destination_reader = create_user("copy-origin-graphql-reader")
    source_vault = vault_for(source_owner, name="Origin source")
    destination_vault = vault_for(destination_owner, name="Origin destination")
    with actor_context(source_owner):
        source = Page.objects.create_in(source_vault, title="Source page", body="Source body")
    with actor_context(destination_owner):
        destination = Page.objects.create_in(
            destination_vault,
            title="Destination folder",
            kind=Page.PageKind.FOLDER,
        )
    _grant(destination_vault, "contributor", source_owner)
    _grant(destination_vault, "viewer", destination_reader)
    with actor_context(source_owner):
        offered = Page.objects.offer_contribution(destination, (source,))
    with actor_context(destination_owner):
        copy = Page.objects.copy_contribution(destination, offered)[0]
    with actor_context(source_owner):
        VaultContribution.objects.end(source=source_vault, destination=destination_vault)

    schema = addon_schema(knowledge_schema.schemas, "console")
    query = """query Copy($id: String!) {
      pages_by_pk(id: $id) { copied_from { id title } }
    }"""
    variables = {"id": _public_id(copy)}
    assert result_data(execute_schema(schema, query, variables, user=source_owner))[
        "pages_by_pk"
    ]["copied_from"] == {"id": _public_id(source), "title": "Source page"}
    assert result_data(execute_schema(schema, query, variables, user=destination_reader))[
        "pages_by_pk"
    ]["copied_from"] is None


def test_navigation_roots_ancestors_and_wikilinks_follow_page_access(db: None) -> None:
    owner, reader = create_user("navigation-owner"), create_user("navigation-reader")
    vault = vault_for(owner)
    with actor_context(owner):
        parent = Page.objects.create_in(vault, title="Private parent", kind="folder")
        child = Page.objects.create_in(vault, title="Shared child", parent=parent, body="[[Private target]]")
        Page.objects.create_in(vault, title="Private target")
    _grant(child, "viewer", reader)
    query = """query {
      pages(where: {navigation_root: {_eq: true}, is_trashed: {_eq: false}}, order_by: [{title: asc}]) {
        id title vault_label has_children ancestors { id title has_children }
        wikilinks { title page }
      }
    }"""
    data = result_data(execute_schema(_schema("public"), query, user=reader))["pages"]
    assert data == [{
        "id": str(child.sqid), "title": "Shared child", "vault_label": vault.name,
        "has_children": False, "ancestors": [], "wikilinks": [{"title": "Private target", "page": None}],
    }]
    detail = result_data(execute_schema(_schema("public"), """query ($id: String!) {
      pages_by_pk(id: $id) { ancestors { id title has_children } }
    }""", {"id": str(child.sqid)}, user=owner))["pages_by_pk"]
    assert detail["ancestors"] == [{"id": str(parent.sqid), "title": "Private parent", "has_children": True}]


def test_navigation_relations_batch_narrow_lists_without_disclosing_hidden_pages(db: None) -> None:
    """Ancestor selections and link targets stay scoped at constant query count."""

    owner, reader = create_user("batch-navigation-owner"), create_user("batch-navigation-reader")
    vault = vault_for(owner)
    with actor_context(owner):
        hidden_root = Page.objects.create_in(vault, title="Hidden root", kind="folder")
        visible_target = Page.objects.create_in(vault, title="Visible target")
        Page.objects.create_in(vault, title="Hidden target")
        sources = []
        parents = []
        for index in range(4):
            parent = Page.objects.create_in(vault, title=f"Parent {index}", kind="folder", parent=hidden_root)
            parents.append(parent)
            sources.append(Page.objects.create_in(
                vault, title=f"Source {index}", parent=parent,
                body="[[Visible target]] [[Hidden target]] [[Missing target]]",
            ))
    _grant(visible_target, "viewer", reader)
    for index, (parent, source) in enumerate(zip(parents, sources, strict=True)):
        _grant(parent if index % 2 == 0 else source, "viewer", reader)
    schema = _schema("public")
    query = """query ($ids: [String!]!) {
      pages(where: {id: {_in: $ids}}, order_by: [{title: asc}]) {
        id ancestors { id title has_children ancestors { id title } }
        wikilinks { title page }
      }
    }"""
    variables = {"ids": [str(source.sqid) for source in sources]}
    result_data(execute_schema(schema, query, variables, user=reader))
    counts = []
    for size in (1, len(sources)):
        with CaptureQueriesContext(connection) as captured:
            data = result_data(execute_schema(schema, query, {"ids": variables["ids"][:size]}, user=reader))["pages"]
        counts.append(len(captured))
        assert len(data) == size
        for index, row in enumerate(data):
            assert row["ancestors"] == ([{
                "id": str(parents[index].sqid), "title": f"Parent {index}", "has_children": True, "ancestors": [],
            }] if index % 2 == 0 else [])
            assert row["wikilinks"] == [
                {"title": "Hidden target", "page": None},
                {"title": "Missing target", "page": None},
                {"title": "Visible target", "page": str(visible_target.sqid)},
            ]
    assert counts[1] == counts[0], counts


def test_ancestor_prefetch_preserves_the_supplied_actor_and_deferred_model_fields(db: None) -> None:
    """Sharing one ancestor must retain its queryset authority on each result."""

    owner, reader = create_user("ancestor-owner"), create_user("ancestor-reader")
    vault = vault_for(owner)
    with actor_context(owner):
        parent = Page.objects.create_in(vault, title="Shared folder", kind="folder")
        children = [Page.objects.create_in(vault, title=f"Child {index}", parent=parent) for index in range(2)]
    _grant(parent, "viewer", reader)
    with actor_context(owner):
        rows = list(Page.objects.with_actor(reader).filter(pk__in=[child.pk for child in children])
            .only("id", "path").prefetch_related(Page.ancestors_prefetch(
                Page.objects.with_actor(reader).untrashed().only("title"), to_attr="prefetched_ancestors",
            )))
        assert len(rows) == len(children)
        assert rows[0].prefetched_ancestors[0] is not rows[1].prefetched_ancestors[0]
        for row in rows:
            assert len(row.prefetched_ancestors) == 1
            ancestor = row.prefetched_ancestors[0]
            assert type(ancestor) is Page
            assert ancestor.title == "Shared folder"
            assert "vault_id" in ancestor.get_deferred_fields()
            assert ancestor.actor() == to_subject_ref(reader)


def test_nested_ancestor_selections_batch_shared_paths_and_aliases(db: None) -> None:
    """Every selected ancestor depth retains its optimizer hints across aliases."""

    owner, reader = create_user("nested-ancestor-owner"), create_user("nested-ancestor-reader")
    vault = vault_for(owner)
    with actor_context(owner):
        root = Page.objects.create_in(vault, title="Root", kind="folder")
        parent = Page.objects.create_in(vault, title="Parent", kind="folder", parent=root)
        children = [Page.objects.create_in(vault, title=f"Child {index}", parent=parent) for index in range(4)]
    _grant(root, "viewer", reader)
    schema = _schema("public")
    query = """query ($ids: [String!]!) {
      pages(where: {id: {_in: $ids}}) {
        labels: ancestors { title }
        ancestors { id has_children ancestors { id title has_children } }
      }
    }"""
    ids = [str(child.sqid) for child in children]
    result_data(execute_schema(schema, query, {"ids": ids}, user=reader))
    counts = []
    for size in (1, len(children)):
        with CaptureQueriesContext(connection) as captured:
            rows = result_data(execute_schema(schema, query, {"ids": ids[:size]}, user=reader))["pages"]
        counts.append(len(captured))
        assert len(rows) == size
        for row in rows:
            assert row == {
                "labels": [{"title": "Root"}, {"title": "Parent"}],
                "ancestors": [
                    {"id": str(root.sqid), "has_children": True, "ancestors": []},
                    {"id": str(parent.sqid), "has_children": True, "ancestors": [
                        {"id": str(root.sqid), "title": "Root", "has_children": True},
                    ]},
                ],
            }
    assert counts[1] == counts[0], counts


@pytest.mark.django_db
def test_importing_knowledge_schema_does_not_query_database() -> None:
    """Schema import stays declaration-only; revision visibility checks are lazy."""

    with CaptureQueriesContext(connection) as captured:
        importlib.reload(knowledge_schema)

    assert len(captured) == 0


def test_page_resource_emits_nested_word_count_subtitle_fact() -> None:
    """Knowledge owns the nested word-count path consumed by record subtitles."""

    schema = _schema("public")
    metadata = next(
        resource
        for resource in schema.angee_resources
        if resource.model_label == "knowledge.Page"
    )
    wire = next(
        resource
        for resource in schema._schema.extensions["angee"]["resources"]
        if resource["modelLabel"] == "knowledge.Page"
    )

    assert metadata.subtitle is not None
    assert metadata.subtitle.word_count == "markdown.word_count"
    assert wire["subtitle"]["wordCount"] == "markdown.word_count"


@pytest.mark.parametrize(("name", "extension_fields"), [("public", set()), ("console", {"tags"})])
def test_page_insert_input_exposes_only_author_fields(name: str, extension_fields: set[str]) -> None:
    """Only user-supplied fields and declared input extensions can create a page."""

    insert_input = _schema(name)._schema.get_type("pages_insert_input")
    assert isinstance(insert_input, GraphQLInputObjectType)
    assert set(insert_input.fields) == {"vault", "parent", "title", "icon"} | extension_fields


def test_create_vault_and_page_flow(db: None) -> None:
    """Vault insertion and concrete page creation use Knowledge-owned factories."""

    alice = create_user("alice")
    schema = _schema("public")

    vault = result_data(
        execute_schema(
            schema,
            """
            mutation {
              insert_vaults_one(object: {name: "Research", icon: "book"}) {
                id name icon owner owner_label
              }
            }
            """,
            user=alice,
        )
    )["insert_vaults_one"]
    assert vault["name"] == "Research"
    assert vault["owner_label"] == "alice"

    page = result_data(
        execute_schema(
            schema,
            """
            mutation CreatePage($vault: ID!) {
              create_page(vault: $vault, title: "Reading list", kind: "folder") {
                id title kind vault vault_label parent created_by_label
              }
            }
            """,
            {"vault": vault["id"]},
            user=alice,
        )
    )["create_page"]
    assert page["title"] == "Reading list"
    assert page["kind"] == "folder"
    assert page["vault_label"] == "Research"
    assert page["parent"] is None

    written = result_data(execute_schema(
        schema,
        """
        mutation CreateWritten($vault: ID!) {
          create_page(vault: $vault, title: "Morning notes", body: "# Today\\n\\nOne line.") {
            title markdown { body }
          }
        }
        """,
        {"vault": vault["id"]},
        user=alice,
    ))["create_page"]
    assert written["markdown"]["body"] == "# Today\n\nOne line."

    child = result_data(execute_schema(
        schema,
        """
        mutation InsertPage($vault: ID!, $parent: ID!) {
          insert_pages_one(object: {vault: $vault, parent: $parent, title: "Reading notes", icon: "book"}) {
            id title icon kind parent created_by_label
          }
        }
        """,
        {"vault": vault["id"], "parent": page["id"]},
        user=alice,
    ))["insert_pages_one"]
    child_id = child.pop("id")
    assert child == {
        "title": "Reading notes", "icon": "book", "kind": "note",
        "parent": page["id"], "created_by_label": "alice",
    }
    with actor_context(alice):
        assert Page.objects.get(sqid=child_id).updated_by_id == alice.pk


def test_anonymous_create_vault_is_denied_with_a_code(db: None) -> None:
    """Anonymous mutation calls surface the standard permission code."""

    result = execute_schema(
        _schema("public"),
        'mutation { insert_vaults_one(object: {name: "x"}) { id } }',
    )

    assert result.errors is not None
    assert result.errors[0].extensions["code"] == "PERMISSION_DENIED"


def test_generated_vault_idempotency_replays_through_its_factory(db: None) -> None:
    """The custom factory retains shared replay and typed conflict projection."""

    actor = create_user("vault-replay")
    schema = _schema("public")
    mutation = """
        mutation Create($name: String!) {
          insert_vaults_one(object: {name: $name}, idempotency_key: "vault-request") { id name }
        }
    """
    blank = execute_schema(schema, mutation.replace('"vault-request"', '""'), {"name": "Blank"}, user=actor)
    assert blank.errors is not None
    assert blank.errors[0].extensions["code"] == "VALIDATION"
    first = result_data(execute_schema(schema, mutation, {"name": "Reading"}, user=actor))
    assert result_data(execute_schema(schema, mutation, {"name": "Reading"}, user=actor)) == first
    conflict = execute_schema(schema, mutation, {"name": "Changed"}, user=actor)
    assert conflict.errors is not None
    assert conflict.errors[0].extensions == {"code": "CREATION_KEY_CONFLICT"}
    with actor_context(actor):
        claim = changeset_model()._base_manager.get(key="vault-request")
        vault = claim.created_row
        assert isinstance(vault, Vault)
        assert vault.owner_id == vault.created_by_id == actor.pk


def test_pages_query_is_actor_scoped_and_vault_filtered(db: None) -> None:
    """The pages connection narrows to the actor's scope and one vault."""

    alice = create_user("alice")
    bob = create_user("bob")
    research = vault_for(alice, name="Research")
    journal = vault_for(alice, name="Journal")
    with actor_context(alice):
        Page.objects.create_in(research, title="Reading list")
        Page.objects.create_in(journal, title="Monday")
    schema = _schema("public")

    titles = _page_titles(schema, alice)
    assert titles == ["Monday", "Reading list"]
    assert _page_titles(schema, bob) == []

    filtered = result_data(
        execute_schema(
            schema,
            """
            query PagesIn($vault: String!) {
              pages(where: {vault: {_eq: $vault}}) { title }
            }
            """,
            {"vault": _public_id(research)},
            user=alice,
        )
    )["pages"]
    assert [row["title"] for row in filtered] == ["Reading list"]


def test_detail_query_resolves_raw_sqid(db: None) -> None:
    """Typed detail fields refetch a public object by raw sqid."""

    alice = create_user("alice")
    vault = vault_for(alice, name="Node vault")

    data = result_data(
        execute_schema(
            _schema("public"),
            """
            query Vault($id: String!) {
              vaults_by_pk(id: $id) {
                id
                name
                permissions
              }
            }
            """,
            {"id": str(vault.sqid)},
            user=alice,
        )
    )

    # The owner removes their own vault (trash), so the projection names delete beside write.
    assert data["vaults_by_pk"] == {"id": str(vault.sqid), "name": "Node vault", "permissions": ["delete", "write"]}


def test_update_page_body_round_trip_and_stale_guard(db: None) -> None:
    """Body writes return the sidecar facts and reject stale hashes."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Draft")
    schema = _schema("public")
    page_id = _public_id(page)

    written = result_data(
        execute_schema(
            schema,
            """
            mutation Write($page: ID!) {
              update_page_body(page: $page, body: "one two three", title: "Saved together") {
                ok error_code
                markdown { body_hash word_count excerpt page }
              }
            }
            """,
            {"page": page_id},
            user=alice,
        )
    )["update_page_body"]
    assert written["ok"] is True
    assert written["markdown"]["word_count"] == 3
    assert written["markdown"]["excerpt"] == "one two three"

    stale = result_data(
        execute_schema(
            schema,
            """
            mutation Stale($page: ID!) {
              update_page_body(page: $page, body: "other", title: "Must not save", expected_hash: "stale") {
                ok error_code markdown { id }
              }
            }
            """,
            {"page": page_id},
            user=alice,
        )
    )["update_page_body"]
    assert stale["ok"] is False
    assert stale["error_code"] == "STALE_BODY"

    detail = result_data(
        execute_schema(
            schema,
            """
            query Detail($id: String!) {
              pages_by_pk(id: $id) { title markdown { word_count } }
            }
            """,
            {"id": page_id},
            user=alice,
        )
    )["pages_by_pk"]
    assert detail["markdown"]["word_count"] == 3
    assert detail["title"] == "Saved together"



@pytest.mark.parametrize("failure", ["stale_title", "invalid_title"])
def test_update_page_body_keeps_title_conflicts_and_validation_in_band(db: None, failure: str) -> None:
    alice = create_user("knowledge-title-guard")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Original", body="Original body")
        expected = page.revision
        if failure == "stale_title":
            page.title = "Concurrent title"
            page.save(update_fields={"title"})
    result = result_data(execute_schema(
        _schema("public"),
        """mutation Save($page: ID!, $title: String!, $revision: Int!) {
          update_page_body(page: $page, body: "Rejected body", title: $title, expected_revision: $revision) {
            ok error_code markdown { revision }
          }
        }""",
        {"page": _public_id(page), "title": "Stale title" if failure == "stale_title" else "x" * 513,
         "revision": expected},
        user=alice,
    ))["update_page_body"]
    assert result == {"ok": False, "error_code": "STALE_REVISION" if failure == "stale_title" else "VALIDATION_ERROR",
                      "markdown": None}
    with actor_context(alice):
        stored = MarkdownPage.objects.get(pk=page.pk)
        assert stored.body == "Original body"
        assert stored.title == ("Concurrent title" if failure == "stale_title" else "Original")


def test_update_page_body_reports_unsupported_kind(db: None) -> None:
    """Bodyless kinds surface a typed error code, not a server fault."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        folder = Page.objects.create_in(vault, title="Projects", kind=Page.PageKind.FOLDER)

    payload = result_data(
        execute_schema(
            _schema("public"),
            """
            mutation Write($page: ID!) {
              update_page_body(page: $page, body: "nope") { ok error_code }
            }
            """,
            {"page": _public_id(folder)},
            user=alice,
        )
    )["update_page_body"]
    assert payload["ok"] is False
    assert payload["error_code"] == "UNSUPPORTED_KIND"


def test_markdown_outline_field_lists_headings(db: None) -> None:
    """The markdown sidecar exposes its body's ATX heading outline."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Doc")
        MarkdownPage.objects.write_body(page, "# Intro\n\nhi\n\n## Usage\n\nrun it\n")

    detail = result_data(
        execute_schema(
            _schema("public"),
            """
            query Outline($id: String!) {
              pages_by_pk(id: $id) {
                markdown { outline { level text slug } }
              }
            }
            """,
            {"id": _public_id(page)},
            user=alice,
        )
    )["pages_by_pk"]
    assert detail["markdown"]["outline"] == [
        {"level": 1, "text": "Intro", "slug": "intro"},
        {"level": 2, "text": "Usage", "slug": "usage"},
    ]


def test_patch_page_section_round_trip_and_guards(db: None) -> None:
    """Section patch splices the body, honours CAS, and fails fast on a miss."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        page = Page.objects.create_in(vault, title="Doc")
        markdown = MarkdownPage.objects.write_body(page, "# Intro\n\nold body\n")
    schema = _schema("public")
    page_id = _public_id(page)

    patched = result_data(
        execute_schema(
            schema,
            """
            mutation Patch($page: ID!, $hash: String) {
              patch_page_section(
                page: $page, heading_path: ["Intro"], op: REPLACE,
                content: "new body", expected_hash: $hash
              ) {
                ok error_code markdown { body }
              }
            }
            """,
            {"page": page_id, "hash": markdown.body_hash},
            user=alice,
        )
    )["patch_page_section"]
    assert patched["ok"] is True
    assert "new body" in patched["markdown"]["body"]
    assert "old body" not in patched["markdown"]["body"]

    stale = result_data(
        execute_schema(
            schema,
            """
            mutation Stale($page: ID!) {
              patch_page_section(
                page: $page, heading_path: ["Intro"], op: APPEND,
                content: "x", expected_hash: "stale"
              ) { ok error_code }
            }
            """,
            {"page": page_id},
            user=alice,
        )
    )["patch_page_section"]
    assert stale["ok"] is False
    assert stale["error_code"] == "STALE_BODY"

    missing = result_data(
        execute_schema(
            schema,
            """
            mutation Missing($page: ID!) {
              patch_page_section(
                page: $page, heading_path: ["Nope"], op: REPLACE, content: "x"
              ) { ok error_code }
            }
            """,
            {"page": page_id},
            user=alice,
        )
    )["patch_page_section"]
    assert missing["ok"] is False
    assert missing["error_code"] == "SECTION_NOT_FOUND"


def test_search_pages_matches_title_and_body_actor_scoped(db: None) -> None:
    """search_pages spans title + body and only returns actor-visible pages."""

    alice = create_user("alice")
    bob = create_user("bob")
    vault = vault_for(alice, name="Research")
    with actor_context(alice):
        Page.objects.create_in(vault, title="Octopus facts")
        by_body = Page.objects.create_in(vault, title="Notes")
        MarkdownPage.objects.write_body(by_body, "the octopus has three hearts")
        Page.objects.create_in(vault, title="Unrelated")
    schema = _schema("public")
    vault_id = _public_id(vault)

    rows = result_data(
        execute_schema(
            schema,
            """
            query Search($vault: ID!) {
              search_pages(vault: $vault, query: "octopus") { title }
            }
            """,
            {"vault": vault_id},
            user=alice,
        )
    )["search_pages"]
    assert {row["title"] for row in rows} == {"Octopus facts", "Notes"}

    denied = execute_schema(
        schema,
        """
        query Search($vault: ID!) {
          search_pages(vault: $vault, query: "octopus") { title }
        }
        """,
        {"vault": vault_id},
        user=bob,
    )
    assert denied.errors is not None


@pytest.mark.parametrize("passages", [False, True])
def test_search_projection_batches_relations_and_preserves_backend_rank_and_access(
    db: None, monkeypatch: pytest.MonkeyPatch, passages: bool,
) -> None:
    """Ranked materialized search results receive every selected Page hint in bulk."""

    monkeypatch.setattr(LexicalRetrievalBackend, "search_many", classmethod(ReverseRetrieval.search_many.__func__))
    owner, reader = create_user("projection-owner"), create_user("projection-reader")
    vault = vault_for(owner, name="Searchable")
    hidden_vault = vault_for(owner, name="Private")
    with actor_context(owner):
        root = Page.objects.create_in(vault, title="Folder", kind="folder")
        target = Page.objects.create_in(vault, title="Target")
        pages = [Page.objects.create_in(vault, title=f"Needle {index}", parent=root, body="[[Target]]")
                 for index in range(4)]
        Page.objects.create_in(hidden_vault, title="Needle private")
    _grant(vault, "viewer", reader)
    schema = _schema("public")
    query = """query ($first: Int!) {
      search_pages(query: "Needle", first: $first) {
        id title has_children ancestors { title has_children } wikilinks { title page }
      }
    }"""
    if passages:
        query = query.replace('search_pages(query: "Needle", first: $first) {',
                              'search_passages(query: "Needle", first: $first) { hits { page {')
        query = query.rsplit("}", 1)[0] + "} } }"
    result_data(execute_schema(schema, query, {"first": len(pages)}, user=reader))
    counts = []
    for size in (1, len(pages)):
        with CaptureQueriesContext(connection) as captured:
            data = result_data(execute_schema(schema, query, {"first": size}, user=reader))
            rows = [hit["page"] for hit in data["search_passages"]["hits"]] if passages else data["search_pages"]
        counts.append(len(captured))
        expected = list(reversed(pages))[:size]
        assert rows == [{
            "id": str(page.sqid), "title": page.title, "has_children": False,
            "ancestors": [{"title": "Folder", "has_children": True}],
            "wikilinks": [{"title": "Target", "page": str(target.sqid)}],
        } for page in expected]
    assert counts[1] == counts[0], counts


def test_page_backlinks_list_resolved_sources(db: None) -> None:
    """The page detail surface exposes resolved incoming wikilinks."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        target = Page.objects.create_in(vault, title="Target")
        linker = Page.objects.create_in(vault, title="Linker")
        MarkdownPage.objects.write_body(linker, "ref [[Target|see target]]")

    detail = result_data(
        execute_schema(
            _schema("public"),
            """
            query Backlinks($id: String!) {
              pages_by_pk(id: $id) { backlinks { title display_text } }
            }
            """,
            {"id": _public_id(target)},
            user=alice,
        )
    )["pages_by_pk"]
    assert detail["backlinks"] == [{"title": "Linker", "display_text": "see target"}]
    links = apps.get_model("knowledge", "Link").objects.with_actor(alice)
    chained = links.filter(display_text="see target").backlinks_to(target)
    assert list(chained.values_list("source_page_id", flat=True)) == [linker.pk]
    assert not links.filter(display_text="elsewhere").backlinks_to(target).exists()


def test_crud_update_is_row_scoped(db: None) -> None:
    """The generated update mutation denies actors outside the row scope."""

    alice = create_user("alice")
    bob = create_user("bob")
    vault = vault_for(alice)
    schema = _schema("public")

    denied = execute_schema(
        schema,
        """
        mutation Rename($id: String!) {
          update_vaults_by_pk(pk_columns: {id: $id}, _set: {name: "Taken over"}) { id }
        }
        """,
        {"id": _public_id(vault)},
        user=bob,
    )
    assert denied.errors is not None

    renamed = result_data(
        execute_schema(
            schema,
            """
            mutation Rename($id: String!) {
              update_vaults_by_pk(pk_columns: {id: $id}, _set: {name: "Lab notes"}) { name }
            }
            """,
            {"id": _public_id(vault)},
            user=alice,
        )
    )["update_vaults_by_pk"]
    assert renamed["name"] == "Lab notes"


def test_delete_vault_previews_blast_radius(db: None) -> None:
    """Vault deletion previews the cascade before a confirmed delete."""

    alice = create_user("alice")
    vault = vault_for(alice)
    with actor_context(alice):
        Page.objects.create_in(vault, title="Reading list")
    schema = _schema("public")
    vault_id = _public_id(vault)

    preview = result_data(
        execute_schema(
            schema,
            """
            mutation Preview($id: ID!) {
              vaults_delete(id: $id) {
                total_deleted_count has_blockers deleted { label count }
              }
            }
            """,
            {"id": vault_id},
            user=alice,
        )
    )["vaults_delete"]
    assert preview["total_deleted_count"] >= 2
    assert preview["has_blockers"] is False
    assert {group["label"] for group in preview["deleted"]} >= {"vaults", "pages"}
    assert Vault.objects.as_user(alice).exists()

    result_data(
        execute_schema(
            schema,
            """
            mutation Confirm($id: ID!) {
              vaults_delete(id: $id, confirm: true) { total_deleted_count }
            }
            """,
            {"id": vault_id},
            user=alice,
        )
    )
    assert not Vault.objects.as_user(alice).exists()


@pytest.mark.parametrize("resource", ["vault", "page"])
@pytest.mark.parametrize("confirm", [False, True])
def test_knowledge_delete_preview_requires_delete_permission(
    db: None, resource: str, confirm: bool,
) -> None:
    """Readers cannot inspect deletion counts through either generated endpoint."""

    owner = create_user("knowledge-delete-owner")
    reader = create_user("knowledge-delete-reader")
    vault = vault_for(owner)
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Reading list")
    with system_context(reason="test.knowledge.delete_permission"):
        grant(actor=reader, role="knowledge/role:vault_viewer")
    target = vault if resource == "vault" else page
    with actor_context(reader):
        readable = type(target).objects.get(pk=target.pk)
        assert readable.has_access("read")
        assert not readable.has_access("delete")
    result = execute_schema(
        _schema("public"),
        f"""mutation Delete($id: ID!, $confirm: Boolean!) {{
          {resource}s_delete(id: $id, confirm: $confirm) {{ total_deleted_count blocked {{ label count }} }}
        }}""",
        {"id": _public_id(target), "confirm": confirm},
        user=reader,
    )
    assert result.errors is not None
    assert result.errors[0].extensions == {"code": "PERMISSION_DENIED"}
    assert result.data is None
    assert type(target).objects.as_user(owner).filter(pk=target.pk).exists()


def test_schema_exposes_subscriptions(db: None) -> None:
    """The SDL carries console change subscriptions."""

    public_sdl = _schema("public").as_str()
    console_sdl = _schema("console").as_str()

    assert "pageChanged" not in public_sdl
    assert "pageChanged" in console_sdl
    assert "markdownPageChanged" in console_sdl


def _schema(name: str) -> Any:
    """Build one knowledge-only GraphQL schema bucket."""

    return addon_schema(knowledge_schema.schemas, name)


def _page_titles(schema: Any, user: Any) -> list[str]:
    """Return the page titles visible to ``user`` through the connection."""

    rows = result_data(
        execute_schema(
            schema,
            "query { pages { title } }",
            user=user,
        )
    )["pages"]
    return [row["title"] for row in rows]


def _public_id(instance: Any) -> str:
    """Return the public id for one node instance."""

    return str(instance.sqid)


def test_markdown_sidecar_preserves_its_native_relation() -> None:
    """The same-named reverse OneToOne, not the resolver result, owns this relation."""

    resource = next(item for item in _schema("console").angee_resources if item.model_label == "knowledge.Page")
    field = next(field for field in resource.fields if field.name == "markdown")
    assert resource.model._meta.get_field("markdown").one_to_one
    assert field.kind == "relation"
    assert field.relation_object
    assert resource.query.fields["markdown"].relation.model == "knowledge.MarkdownPage"


def test_declared_vault_identity_ignores_same_named_vaults_and_rechecks_access(db: None) -> None:
    alice, bob, outsider = create_user("xref-alice"), create_user("xref-bob"), create_user("xref-outsider")
    intended = vault_for(alice, name="Shared label")
    other = vault_for(bob, name="Shared label")
    _grant(other, "viewer", alice)
    ledger = apps.get_model("resources", "Resource")
    with system_context(reason="knowledge declared destination test"):
        ledger.objects.create(source_addon="angee.knowledge", source_path="notes.yaml", tier="install",
                              xref="destination", content_hash="test", target_model="knowledge.Vault",
                              target_id=str(intended.sqid))
    query = 'query { knowledge_vault_for_resource(reference: "angee.knowledge.destination") { id } }'
    assert result_data(execute_schema(_schema("console"), query, user=alice)) == {
        "knowledge_vault_for_resource": {"id": str(intended.sqid)},
    }
    assert execute_schema(_schema("console"), query, user=outsider).errors
    assert execute_schema(_schema("console"), query.replace("destination", "missing"), user=alice).errors
    with system_context(reason="knowledge wrong-model resource test"):
        ledger.objects.filter(xref="destination").update(target_model="iam.User", target_id=str(alice.sqid))
    assert execute_schema(_schema("console"), query, user=alice).errors


def test_markdown_relations_batch_selected_bodies_for_a_non_admin_reader(db: None) -> None:
    owner, reader = create_user("body-batch-owner"), create_user("body-batch-reader")
    vault = vault_for(owner)
    with actor_context(owner):
        pages = [Page.objects.create_in(vault, title=f"Batch {index}", body=f"Body {index}") for index in range(4)]
    for page in pages:
        _grant(page, "viewer", reader)
    schema = _schema("console")
    query = """query ($ids: [String!]!) {
      pages(where: {id: {_in: $ids}}, order_by: [{title: asc}]) { id kind markdown { body body_hash } }
    }"""
    counts = []
    for size in (1, 4):
        variables = {"ids": [str(page.sqid) for page in pages[:size]]}
        result_data(execute_schema(schema, query, variables, user=reader))
        with CaptureQueriesContext(connection) as captured:
            data = result_data(execute_schema(schema, query, variables, user=reader))["pages"]
        counts.append(len(captured))
        assert [row["markdown"]["body"] for row in data] == [f"Body {index}" for index in range(size)]
    assert counts[0] == counts[1]
