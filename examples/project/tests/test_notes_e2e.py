"""End to end: a composed project serves notes over GraphQL to their owner only.

The test builds a real project the way a deployment does (compose, migrate,
load permissions) and then drives it through HTTP.
"""

from __future__ import annotations

import json
import re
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


def related_notes() -> list[Any]:
    """Test a related group which only counts notes the current reader can see."""
    from angee.graphql.related_counts import RelatedCount

    return [RelatedCount("same_title", lambda note: type(note).objects.filter(title=note.title))]


def test_owner_creates_and_reads_a_note_nobody_else_sees(project: Path) -> None:
    from django.test import override_settings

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

    with override_settings(ANGEE_GRAPHQL_RELATED_COUNTS=[f"{__name__}.related_notes"]):
        counts = """
            query Counts($id: ID!) {
                action_selection_limit
                related_counts(model: "notes.Note", id: $id, groups: ["same_title"]) { group count }
            }
        """
        result = graphql(alice, counts, id=created["id"])
        assert result == {"action_selection_limit": 100, "related_counts": [{"group": "same_title", "count": 1}]}
        assert graphql(bob, counts, id=created["id"])["related_counts"] == []

    trash = """
        mutation Trash($id: ID!, $confirmed: Boolean!) {
            trash_record(target_type: "notes/note", target_id: $id, confirm: $confirmed, reason: "old") {
                ok validation_errors
            }
        }
    """
    assert not graphql(bob, trash, id=created["id"], confirmed=True)["trash_record"]["ok"]
    assert not graphql(alice, trash, id=created["id"], confirmed=False)["trash_record"]["ok"]
    assert graphql(alice, trash, id=created["id"], confirmed=True)["trash_record"]["ok"]
    assert graphql(alice, "{ notes { id } }") == {"notes": []}
    restore = """
        mutation Restore($id: ID!) {
            restore_record(target_type: "notes/note", target_id: $id, confirm: true) { ok }
        }
    """
    assert not graphql(bob, restore, id=created["id"])["restore_record"]["ok"]
    assert graphql(alice, restore, id=created["id"])["restore_record"]["ok"]
    assert graphql(alice, "{ notes { id } }") == {"notes": [{"id": created["id"]}]}


def test_shared_record_operations_and_schema_snapshot(project: Path, tmp_path: Path) -> None:
    """Validate the actual UI documents and ensure --check only reads the snapshot."""
    import pytest
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from django.test import override_settings
    from graphql import build_schema, parse, validate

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
    assert {"trash_record", "restore_record"} <= public.mutation_type.fields.keys()
    assert {"action_selection_limit", "related_counts", "impl_choices"}.isdisjoint(public.query_type.fields)
    ui = Path(__file__).resolve().parents[3] / "packages/ui/src"
    operations = set()
    for source in ("communication/documents.ts", "views/resource/documents.ts"):
        for text in re.findall(r"gql`([^`]+)`", (ui / source).read_text()):
            document = parse(text)
            assert not validate(console, document)
            operations.update(definition.name.value for definition in document.definitions if definition.name)
    assert {"RelatedCounts", "ActionSelectionLimit", "BaseImplChoices", "TrashRecord", "RestoreRecord"} <= operations

    call_command("schema", check=True)
    with override_settings(COMPOSE_OUTPUT_DIR=tmp_path):
        stale = tmp_path / "schemas/console.graphql"
        stale.parent.mkdir()
        stale.write_text("outdated")
        with pytest.raises(CommandError, match="console.graphql.*public.graphql"):
            call_command("schema", check=True)
        assert stale.read_text() == "outdated"
        assert not (tmp_path / "schemas/public.graphql").exists()
