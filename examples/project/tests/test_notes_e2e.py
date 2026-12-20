"""End to end: a composed project serves notes over GraphQL to their owner only.

The test builds a real project the way a deployment does (compose, migrate,
load permissions) and then drives it through HTTP.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def signed_in(username: str) -> Any:
    """Create a user and return a browser session signed in through the API."""

    from django.contrib.auth import get_user_model
    from django.test import Client
    from rebac import system_context

    with system_context(reason="notes.test.create_user"):
        get_user_model().objects.create_user(username, password=f"pw-{username}")
    client = Client()
    login = graphql(
        client,
        "mutation ($u: String!, $p: String!) { login(username: $u, password: $p) { ok } }",
        u=username,
        p=f"pw-{username}",
    )
    assert login == {"login": {"ok": True}}
    return client


def graphql(client: Any, query: str, **variables: Any) -> dict[str, Any]:
    """Run one operation and return its data, failing on any GraphQL error."""

    response = client.post(
        "/graphql/console/",
        data=json.dumps({"query": query, "variables": variables}),
        content_type="application/json",
    )
    payload = response.json()
    assert response.status_code == 200 and "errors" not in payload, payload
    return payload["data"]


def test_owner_creates_and_reads_a_note_nobody_else_sees(project: Path) -> None:
    alice = signed_in("alice")
    bob = signed_in("bob")

    created = graphql(
        alice,
        'mutation { insert_notes_one(object: {title: "Hello", body: "two words"}) { id title word_count status } }',
    )["insert_notes_one"]

    assert created["id"].startswith("nte_")
    assert created | {"id": ""} == {"id": "", "title": "Hello", "word_count": 2, "status": "DRAFT"}
    assert graphql(alice, "{ notes { id title } }") == {"notes": [{"id": created["id"], "title": "Hello"}]}
    assert graphql(bob, "{ notes { id title } }") == {"notes": []}


def test_schema_snapshot(project: Path, tmp_path: Path) -> None:
    """Check generated resource metadata and verify that --check only reads the snapshot."""
    import pytest
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from django.test import override_settings
    from graphql import build_schema

    directory = project / "runtime" / "schemas"
    resources = json.loads((directory / "console.metadata.json").read_text())["angee"]["resources"]
    by_model = {resource["modelLabel"]: resource for resource in resources}
    note = by_model["notes.Note"]
    assert note["roots"]["list"] == "notes"
    assert note["requiredCreateFields"] == ["title"]
    assert "word_count" not in note["updateFields"]
    assert "exact" in note["query"]["fields"]["title"]["filter"]["operators"]
    assert by_model["iam.Group"]["query"]["axes"]["name"]["server"]["input"] == "NAME"
    assert "delete" not in by_model["iam.User"]["capabilities"]
    console = build_schema((directory / "console.graphql").read_text())
    public = build_schema((directory / "public.graphql").read_text())
    assert console.query_type and public.query_type and public.mutation_type
    assert "notes" in console.query_type.fields and "notes" in public.query_type.fields

    call_command("schema", check=True)
    with override_settings(COMPOSE_OUTPUT_DIR=tmp_path):
        stale = tmp_path / "schemas/console.graphql"
        stale.parent.mkdir()
        stale.write_text("outdated")
        with pytest.raises(CommandError, match="console.graphql.*public.graphql"):
            call_command("schema", check=True)
        assert stale.read_text() == "outdated"
        assert not (tmp_path / "schemas/public.graphql").exists()
