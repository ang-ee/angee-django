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
        'mutation { insert_notes_one(object: {title: "Hello", body: "two words"}) { id title wordCount status } }',
    )["insert_notes_one"]

    assert created["id"].startswith("nte_")
    assert created | {"id": ""} == {"id": "", "title": "Hello", "wordCount": 2, "status": "DRAFT"}
    assert graphql(alice, "{ notes { id title } }") == {"notes": [{"id": created["id"], "title": "Hello"}]}
    assert graphql(bob, "{ notes { id title } }") == {"notes": []}
