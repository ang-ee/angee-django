"""Passage-level retrieval preserves Knowledge's page-only callers and access."""

import importlib

import pytest
from django.apps import apps
from rebac import actor_context

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.retrieval import LexicalRetrievalBackend, RetrievalHit, RetrievalResult
from angee.knowledge.testing import vault_for

Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")


def test_lexical_hits_keep_page_search_and_actor_scope(db):
    owner, outsider = create_user("hit-owner"), create_user("hit-outsider")
    vault = vault_for(owner)
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Needle", body="A canonical body.")
        hits = Vault.objects.search_passages("Needle").hits
        assert hits == [RetrievalHit(page=page, rank=1)]
        assert Vault.objects.search_pages("Needle") == [page]
        assert vault.retrieval.search("Needle").hits == hits
    with actor_context(outsider):
        assert Vault.objects.search_passages("Needle").hits == []


def test_search_passages_projects_evidence_and_page_search_keeps_its_shape(db, monkeypatch):
    owner = create_user("hit-projection")
    vault = vault_for(owner)
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Needle", body="# Section\nEvidence")
    hit = RetrievalHit(page=page, rank=1, heading_path=("Section",), start=10, end=18, text="Evidence", score=0.5)
    monkeypatch.setattr(
        LexicalRetrievalBackend, "search_many", classmethod(lambda cls, *args, **kwargs: RetrievalResult(hits=[hit])),
    )
    schema = addon_schema(importlib.import_module("angee.knowledge.schema").schemas, "public")
    data = result_data(
        execute_schema(
            schema,
            """query {
      search_passages(query: "Needle") {
        hits { page { id title } heading_path start end text rank score }
        failures { message }
      }
      search_pages(query: "Needle") { id title }
    }""",
            user=owner,
        )
    )
    assert data["search_passages"]["hits"] == [
        {
            "page": {"id": str(page.sqid), "title": "Needle"},
            "heading_path": ["Section"],
            "start": 10,
            "end": 18,
            "text": "Evidence",
            "rank": 1,
            "score": 0.5,
        }
    ]
    assert data["search_pages"] == [{"id": str(page.sqid), "title": "Needle"}]


def test_vault_backend_is_writable_only_by_its_writer(db):
    owner, outsider = create_user("selection-owner"), create_user("selection-outsider")
    vault = vault_for(owner)
    schema = addon_schema(importlib.import_module("angee.knowledge.schema").schemas, "public")
    document = """mutation ($id: String!) {
      update_vaults_by_pk(pk_columns: {id: $id}, _set: {retrieval_class: "lexical"}) { id retrieval_class }
    }"""
    assert execute_schema(schema, document, {"id": str(vault.sqid)}, user=outsider).errors
    data = result_data(execute_schema(schema, document, {"id": str(vault.sqid)}, user=owner))
    assert data["update_vaults_by_pk"]["retrieval_class"] == "LEXICAL"


@pytest.mark.parametrize("selection", ["page { id title } text rank", "text rank"])
def test_search_drops_hits_that_are_unreadable_at_projection(db, monkeypatch, selection):
    owner, outsider = create_user("stale-hit-owner"), create_user("stale-hit-outsider")
    vault, hidden_vault = vault_for(owner), vault_for(outsider)
    with actor_context(owner):
        visible = Page.objects.create_in(vault, title="Visible needle")
    with actor_context(outsider):
        hidden = Page.objects.create_in(hidden_vault, title="Secret needle")
    monkeypatch.setattr(
        LexicalRetrievalBackend, "search_many", classmethod(lambda cls, *args, **kwargs: RetrievalResult(hits=[
            RetrievalHit(page=hidden, rank=1, text="Secret evidence"), RetrievalHit(page=visible, rank=2),
        ])),
    )
    schema = addon_schema(importlib.import_module("angee.knowledge.schema").schemas, "public")
    data = result_data(execute_schema(schema, f'''query {{
      search_passages(query: "needle") {{ hits {{ {selection} }} }}
      search_pages(query: "needle") {{ id title }}
    }}''', user=owner))
    assert len(data["search_passages"]["hits"]) == 1
    assert data["search_passages"]["hits"][0]["rank"] == 2
    assert data["search_pages"] == [{"id": str(visible.sqid), "title": "Visible needle"}]
