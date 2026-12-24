"""Recorded conversations: storage rules, access and the paths that must refuse them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from rebac import PermissionDenied, actor_context, system_context

from angee.agents.grants import session_tool_catalogue
from angee.agents.models import RECORDED_SESSION_MESSAGE, SessionStatus
from angee.agents.protocol import TURN_JOURNAL_MAX_BYTES
from angee.agents.recordings import (
    RecordedSession,
    RecordedTurn,
    TurnBuilder,
    TurnKind,
    cut_text,
    redact_credentials,
)
from angee.agents.testing.drivers import ready_agent
from angee.agents.testing.recordings import make_recorder
from angee.agents.testing.schemas import console_schema
from angee.base.serialization import jsonb_text_size
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin, create_user
from angee.integrate.streams import SemanticError
from angee.storage.testing import drive as drive  # noqa: F401

START = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.fixture
def recorder(drive: Any) -> Any:  # noqa: F811
    return make_recorder(drive)


def turn(key: str, prompt: str = "Hello", *answers: str, at: datetime = START, **values: Any) -> RecordedTurn:
    builder = TurnBuilder(external_id=key, prompt=prompt, started_at=at, **values)
    for answer in answers:
        builder.message(answer)
    builder.add_usage({"tokens": 10 * len(answers), "requests": len(answers)})
    return builder.build()


def recording(*turns: RecordedTurn, key: str = "one", **values: Any) -> RecordedSession:
    return RecordedSession(external_id=key, turns=turns, **values)


def sessions() -> Any:
    return apps.get_model("agents", "AgentSession").objects.system_context(reason="tests.recordings.read")


def ingest(recorder: Any, *items: RecordedSession, generation: int = 0) -> int:
    return apps.get_model("agents", "AgentSession").objects.ingest(recorder, items, generation=generation)


def prompts(session: Any) -> list[str]:
    with system_context(reason="tests.recordings.read"):
        return list(session.turns.order_by("index").values_list("prompt", flat=True))


def test_an_unchanged_recording_writes_nothing(recorder: Any, django_assert_max_num_queries: Any) -> None:
    source = recording(turn("a", "Hello", "Hi"), title="Greeting", workspace_path="/work", vcs_ref="main")
    assert ingest(recorder, source) == 1
    stored = sessions().get()
    assert (stored.title, stored.workspace_path, stored.vcs_ref) == ("Greeting", "/work", "main")
    assert stored.status == SessionStatus.CLOSED and stored.user == recorder.owner
    assert stored.usage == {"tokens": 10, "requests": 1}
    with django_assert_max_num_queries(12) as queries:
        assert ingest(recorder, source) == 0
    writes = [query["sql"] for query in queries if query["sql"].startswith(("INSERT", "UPDATE", "DELETE"))]
    assert all("rebac_permissionauditevent" in sql for sql in writes)
    assert sessions().get().updated_at == stored.updated_at


def test_growth_extends_a_turn_and_appends_the_next(recorder: Any) -> None:
    ingest(recorder, recording(turn("a", "Hello", "Hi")))
    grown = recording(turn("a", "Hello", "Hi", "More"), turn("b", "Next", "Done"))
    assert ingest(recorder, grown) == 1
    stored = sessions().get()
    with system_context(reason="tests.recordings.read"):
        first, second = stored.turns.order_by("index")
    assert [update["content"]["text"] for update in first.updates] == ["Hi", "More"]
    assert (first.text, second.text, second.index) == ("More", "Done", 2)
    assert stored.usage == {"tokens": 30, "requests": 3}


def test_a_truncated_or_rewritten_source_deletes_nothing(recorder: Any) -> None:
    ingest(recorder, recording(turn("a", "Hello", "Hi", "More"), turn("b", "Next", "Done")))
    assert ingest(recorder, recording(turn("a", "Hello", "Hi"))) == 0
    assert ingest(recorder, recording(turn("a", "Hello", "Changed", "Again"))) == 0
    stored = sessions().get()
    with system_context(reason="tests.recordings.read"):
        assert [row.text for row in stored.turns.order_by("index")] == ["More", "Done"]


def test_a_subagent_waits_under_its_parents_place(recorder: Any) -> None:
    child = recording(turn("c", "Look", "Found"), key="one/agent", parent_external_id="one", workspace_path="/work")
    assert ingest(recorder, child) == 1
    parent, stored = sessions().get(external_id="one"), sessions().get(external_id="one/agent")
    assert stored.parent_id == parent.pk and prompts(parent) == []
    assert ingest(recorder, recording(turn("a", "Hello", "Hi"), title="Main")) == 1
    parent.refresh_from_db()
    assert parent.title == "Main" and prompts(parent) == ["Hello"]


def test_a_transcript_replaces_the_prompts_it_contains(recorder: Any) -> None:
    def known(name: str, minutes: int) -> RecordedTurn:
        return RecordedTurn(name, name, TurnKind.PROMPT, START + timedelta(minutes=minutes))

    history = recording(known("first", 0), known("pasted [text]", 5), known("lost", 10))
    assert ingest(recorder, history) == 1 and ingest(recorder, history) == 0
    transcript = recording(
        turn("a", "first", "one", at=START + timedelta(minutes=1)),
        turn("b", "pasted whole text", "two", at=START + timedelta(minutes=5, seconds=1)),
        turn("c", "after", "three", at=START + timedelta(minutes=20)),
    )
    assert ingest(recorder, transcript) == 1
    assert prompts(sessions().get()) == ["first", "pasted whole text", "lost", "after"]
    assert ingest(recorder, history) == 0 and ingest(recorder, transcript) == 0


def test_a_history_fills_a_parent_known_only_from_its_subagent(recorder: Any) -> None:
    late = START + timedelta(hours=1)
    child = recording(turn("c", "Look"), key="one/agent", parent_external_id="one", last_activity_at=late)
    asked = RecordedTurn("history:1", "Hello", TurnKind.PROMPT, START)
    ingest(recorder, child)
    assert ingest(recorder, recording(asked, last_activity_at=START)) == 1
    assert prompts(sessions().get(external_id="one")) == ["Hello"]


def test_a_repeated_prompt_replaces_only_its_own_history_entry(recorder: Any) -> None:
    times = [START + timedelta(minutes=minutes) for minutes in (0, 5, 10)]
    ingest(recorder, recording(*(
        RecordedTurn(f"history:{index}", "continue", TurnKind.PROMPT, at) for index, at in enumerate(times)
    )))
    ingest(recorder, recording(turn("c", "continue", "Done", at=times[2])))
    with system_context(reason="tests.recordings.read"):
        stored = list(sessions().get().turns.order_by("index").values_list("external_id", flat=True))
    assert stored == ["history:0", "history:1", "c"]


def test_a_later_pass_rebuilds_what_an_earlier_one_misread(recorder: Any) -> None:
    def at(minutes: int) -> datetime:
        return START + timedelta(minutes=minutes)

    early, late = turn("early", "Early", at=at(0)), turn("late", "Late", at=at(30))
    ingest(recorder, recording(
        early, turn("a", "Wrong", "Bad", at=at(10)), turn("notice", "Not a prompt", at=at(11)),
        turn("b", "Next", "Done", at=at(20)), late,
    ), generation=1)
    # The files now start later and end sooner, and the parser reads what they hold differently.
    fixed = recording(
        turn("a", "Right", "Good", at=at(10)), turn("found", "Missed", at=at(15)), turn("b", "Next", "Done", at=at(20)),
    )
    assert ingest(recorder, fixed, generation=2) == 1
    assert prompts(sessions().get()) == ["Early", "Right", "Missed", "Next", "Late"]
    assert ingest(recorder, fixed, generation=2) == 0
    # Another, older copy read in the same pass does not undo the first.
    assert ingest(recorder, recording(turn("a", "Right", at=at(10))), generation=2) == 0
    with system_context(reason="tests.recordings.read"):
        assert sessions().get().turns.get(external_id="a").text == "Good"


def test_a_deleted_recording_stays_deleted(recorder: Any) -> None:
    child = recording(turn("c", "Look"), key="one/agent", parent_external_id="one")
    ingest(recorder, recording(turn("a")), child)
    with actor_context(recorder.owner):
        apps.get_model("agents", "AgentSession").objects.get(external_id="one").delete()
    assert not sessions().exists()
    assert ingest(recorder, recording(turn("a"), turn("b")), child) == 0
    assert not sessions().exists()


def test_a_former_owners_recording_is_not_extended(recorder: Any) -> None:
    ingest(recorder, recording(turn("a")))
    with system_context(reason="tests.recordings.transfer"):
        recorder.owner = create_user("next-owner")
        recorder.save(update_fields=["owner", "updated_at"])
    with pytest.raises(SemanticError, match="session_owner_changed"):
        ingest(recorder, recording(turn("a"), turn("b")))


def test_a_session_has_exactly_one_origin(recorder: Any, session: Any) -> None:
    model = type(session)
    invalid: list[dict[str, Any]] = [
        {},
        {"agent": session.agent, "recorder": recorder, "external_id": "x", "status": SessionStatus.CLOSED},
        {"recorder": recorder, "status": SessionStatus.CLOSED},
        {"recorder": recorder, "external_id": "x"},
        {"agent": session.agent, "external_id": "x"},
    ]
    ingest(recorder, recording(turn("a")))
    invalid.append({"recorder": recorder, "external_id": "one", "status": SessionStatus.CLOSED})
    for values in invalid:
        with system_context(reason="tests.recordings.invalid"), pytest.raises(IntegrityError), transaction.atomic():
            model(**values).save(force_insert=True)


def test_only_the_owner_and_administrators_reach_a_recording(recorder: Any, session: Any) -> None:
    ingest(recorder, recording(turn("a", "Hello", "Hi")))
    stored = sessions().get(external_id="one")
    with system_context(reason="tests.recordings.read"):
        entry = stored.turns.get()
        ordinary_user, agent = session.user, session.agent
    admin, other = create_platform_admin("recordings-admin"), create_user("recordings-other")
    expected = [(recorder.owner, True), (admin, True), (other, False), (ordinary_user, False)]
    for reader, allowed in [*expected, (agent.principal_subject(), False)]:
        for row in (stored, entry):
            assert row.with_actor(reader).has_access("read") is allowed
            assert row.with_actor(reader).has_access("delete") is allowed
        assert entry.with_actor(reader).has_access("read__updates") is allowed
        assert type(stored).objects.with_actor(reader).filter(pk=stored.pk).exists() is allowed
    with actor_context(other), pytest.raises(PermissionDenied):
        stored.with_actor(other).delete()


def test_ordinary_session_access_is_unchanged(recorder: Any, session: Any) -> None:
    """The recorder edge authorizes nothing on a conversation without one."""

    own, other = session.user, create_user("ordinary-other")
    admin = create_platform_admin("ordinary-admin")
    table = {
        action: [session.with_actor(user).has_access(action) for user in (own, admin, other, recorder.owner)]
        for action in ("read", "comment", "write", "share", "delete")
    }
    assert table == {
        "read": [True, True, False, False], "comment": [True, True, False, False],
        "write": [True, True, False, False], "share": [True, True, False, False],
        "delete": [True, True, False, False],
    }


def test_a_recording_cannot_be_continued_or_shared(recorder: Any, session: Any) -> None:
    ingest(recorder, recording(turn("a", "Hello", "Hi")))
    owner = recorder.owner
    with actor_context(owner):
        manager = apps.get_model("agents", "AgentSession").objects
        stored = manager.get(external_id="one")
        with pytest.raises(ValidationError):
            stored.post("Go on")
        with pytest.raises(ValidationError):
            stored.select_model(None, actor=owner)
        with pytest.raises(ValidationError):
            stored.grant_record_access("viewer", create_user("recording-guest"))
        assert not stored.may_configure(owner) and not stored.may_select_model(owner)
        assert stored.tool_choices(owner) == [] and list(stored.selectable_models(owner)) == []
        assert stored.effective_model is None and stored.readable_model(owner) is None
        assert stored.chat_blocker() == RECORDED_SESSION_MESSAGE
        with pytest.raises(ValidationError):
            stored.require_inference_deployment()
        assert not stored.matches_context(agent=session.agent, context={}, actor=owner)
        assert manager.current_id_for_agent(session.agent) is None
    assert stored.claim_turn() is None and not session_tool_catalogue(stored).exists()
    assert apps.get_model("agents", "AgentSession").objects.sweep_turns() == {"expired": 0, "sent": 0}
    assert str(stored) == "Hello"


def test_only_ingest_may_write_a_recorded_turn(recorder: Any) -> None:
    ingest(recorder, recording(turn("a")))
    with actor_context(recorder.owner):
        entry = sessions().get().turns.with_actor(recorder.owner).get()
        entry.text = "Changed"
        with pytest.raises(PermissionDenied):
            entry.save(update_fields=["text"])


def test_a_person_gets_one_private_upload_target(drive: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    from angee.agents.recorders import RecorderBackend

    model = apps.get_model("agents", "SessionRecorder")
    owner = create_user("uploader")
    with pytest.raises(ValidationError):
        model.objects.ensure_own(owner, "none")
    with pytest.raises(ValidationError):
        model.objects.ensure_own(owner, "missing")
    monkeypatch.setattr(RecorderBackend, "suffixes", (".jsonl",))
    vendor = apps.get_model("integrate", "Vendor")
    with system_context(reason="tests.recordings.vendor"):
        vendor.objects.create(slug="stub", display_name="Stub")
    monkeypatch.setattr(RecorderBackend, "defaults", {"vendor": "stub"}, raising=False)
    first = model.objects.ensure_own(owner, "none")
    assert model.objects.ensure_own(owner, "none").pk == first.pk
    with system_context(reason="tests.recordings.read"):
        target = first.drive
        assert target.owner == owner and first.owner == owner and first.lifecycle == "connected"
    other = create_user("uploader-other")
    assert target.with_actor(owner).has_access("write") and not target.with_actor(other).has_access("read")
    assert model.objects.ensure_own(other, "none").pk != first.pk
    assert not first.with_actor(owner).has_access("write__drive")
    service = ready_agent(owner, "Importer")
    with system_context(reason="tests.recordings.read"), pytest.raises(DjangoPermissionDenied):
        model.objects.ensure_own(service.user, "none")


@pytest.mark.parametrize(
    ("secret", "label"),
    [
        ("sk-" + "ant-api03-" + "a1B2" * 8, "anthropic key"),
        ("sk-" + "proj-" + "a1B2" * 8, "api key"),
        ("gh" + "p_" + "a1B2" * 9, "github token"),
        ("xox" + "b-" + "1234567890-abcdef", "slack token"),
        ("AK" + "IA" + "ABCD1234" * 2, "aws key id"),
        ("ey" + "JhbGciOiJI." + "ey" + "JzdWIiOiIx." + "c2lnbmF0dXJl", "jwt"),
        ("-----BEGIN RSA " + "PRIVATE KEY-----\nabc\n-----END RSA " + "PRIVATE KEY-----", "private key"),
    ],
)
def test_well_known_credentials_never_reach_a_row(recorder: Any, secret: str, label: str) -> None:
    builder = TurnBuilder(external_id="a", prompt=f"use {secret} now")
    builder.message(f"with {secret}.")
    builder.tool_call("call", "Bash", {"command": f"login {secret}", secret: 1})
    builder.tool_result("call", "x" * 8180 + f" {secret} " + "y" * 20_000)
    ingest(recorder, recording(builder.build(), title=secret, workspace_path=f"/{secret}"))
    stored = sessions().get()
    with system_context(reason="tests.recordings.read"):
        entry = stored.turns.get()
    held = repr((stored.title, stored.workspace_path, entry.prompt, entry.text, entry.updates))
    assert secret not in held and secret[-12:] not in held
    assert entry.prompt == f"use [redacted {label}] now"


def test_redaction_keeps_ordinary_text() -> None:
    text = "task-force sk-learn https://example.com/a:b skip AKIAN risk-assessment-for-the-next-quarter"
    assert redact_credentials(text) == text
    url = "https://user:" + "hunter2@example.com/x"
    assert redact_credentials(url) == "https://[redacted url password]@example.com/x"


def test_a_long_tool_result_keeps_both_ends_and_names_the_cut() -> None:
    builder = TurnBuilder(external_id="a", prompt="p")
    builder.tool_call("call", "Read", {"path": "x"})
    builder.tool_result("call", "START" + "x" * 50_000 + "END")
    output = builder.build().updates[-1]["rawOutput"]
    assert output.startswith("START") and output.endswith("END")
    assert "[... 33624 characters omitted ...]" in output and len(output) < 17_000
    assert cut_text("short") == "short"


def test_a_long_turn_stays_inside_the_journal_and_grows_as_a_prefix() -> None:
    def journal(calls: int) -> list[dict[str, Any]]:
        builder = TurnBuilder(external_id="a", prompt="p")
        for index in range(calls):
            builder.tool_call(f"call-{index}", "Read", {"index": index})
            builder.tool_result(f"call-{index}", "x" * 16_000)
        for _ in range(calls // 20):
            builder.message("y" * 200_000)
        return builder.build().updates

    updates = journal(600)
    assert jsonb_text_size(updates) <= TURN_JOURNAL_MAX_BYTES
    assert updates[-1]["content"]["text"].startswith("[Omitted")
    tools = [update for update in updates if "toolCallId" in update]
    assert len(tools) == 1200 and tools[-1]["status"] == "completed" and len(tools[-1]["rawOutput"]) < 100
    shorter = journal(10)
    assert updates[:len(shorter)] == shorter


_SESSIONS = """query Recorded($where: agent_sessions_bool_exp) {
  agent_sessions(where: $where, order_by: [{ title: asc }]) { title agent_id recorded workspace_path recorder { id } }
}"""


def test_the_console_lists_and_filters_recordings(recorder: Any, session: Any) -> None:
    ingest(
        recorder, recording(turn("a"), title="Main", workspace_path="/work/demo", last_activity_at=START),
        recording(turn("c"), key="one/agent", parent_external_id="one", title="Sub"),
    )
    console = console_schema()

    def titles(where: dict[str, Any], user: Any = recorder.owner) -> list[str]:
        rows = result_data(execute_schema(console, _SESSIONS, {"where": where}, user=user))["agent_sessions"]
        return [row["title"] for row in rows]

    row = result_data(execute_schema(console, _SESSIONS, {"where": {"title": {"_eq": "Main"}}}, user=recorder.owner))
    assert row["agent_sessions"] == [
        {"title": "Main", "agent_id": None, "recorded": True, "workspace_path": "/work/demo",
         "recorder": {"id": recorder.public_id}},
    ]
    assert titles({"recorded": {"_eq": True}, "parent": {"_is_null": True}}) == ["Main"]
    assert titles({"tool": {"_eq": "none"}}) == ["Main", "Sub"] and titles({"tool": {"_eq": "other"}}) == []
    assert titles({"last_activity_at": {"_gte": START.isoformat()}}) == ["Main"]
    assert titles({"recorded": {"_eq": True}}, user=session.user) == []
    assert len(titles({"recorded": {"_eq": False}}, user=session.user)) == 1
    query = "{ agent_turns { prompt kind updates } }"
    assert len(result_data(execute_schema(console, query, user=recorder.owner))["agent_turns"]) == 2
    assert result_data(execute_schema(console, query, user=create_user("console-other")))["agent_turns"] == []


@pytest.mark.parametrize(("verb", "message"), [
    ("import_recorded_sessions", "Import started."),
    ("reimport_recorded_sessions", "Reading every file again."),
])
def test_only_a_recorders_writer_may_start_its_import(recorder: Any, verb: str, message: str) -> None:
    mutation = f"mutation Import($id: ID!) {{ {verb}(id: $id) {{ ok message }} }}"
    console, variables = console_schema(), {"id": recorder.public_id}
    refused = execute_schema(console, mutation, variables, user=create_user("import-other"))
    assert refused.errors or not refused.data[verb]["ok"]
    started = result_data(execute_schema(console, mutation, variables, user=recorder.owner))
    assert started[verb] == {"ok": True, "message": message}


def test_only_administrators_configure_recorders(recorder: Any) -> None:
    mutation = """mutation Update($id: String!, $set: session_recorders_set_input!) {
      update_session_recorders_by_pk(pk_columns: { id: $id }, _set: $set) { id }
    }"""
    console = console_schema()
    variables = {"id": recorder.public_id, "set": {"display_name": "Renamed"}}
    assert execute_schema(console, mutation, variables, user=recorder.owner).errors
    admin = create_platform_admin("recorders-admin")
    assert result_data(execute_schema(console, mutation, variables, user=admin))["update_session_recorders_by_pk"]


def test_an_administrator_points_a_persons_recorder_at_a_drive(drive: Any) -> None:  # noqa: F811
    """The mounted-folder path: the drive its mount fills, read as a named owner."""

    with system_context(reason="tests.recordings.vendor"):
        vendor = apps.get_model("integrate", "Vendor").objects.create(slug="mounted", display_name="Mounted")
    owner, admin = create_user("mount-owner"), create_platform_admin("mount-admin")
    mutation = """mutation Create($object: session_recorders_insert_input!) {
      insert_session_recorders_one(object: $object) { id drive { id } }
    }"""
    values = {
        "display_name": "Laptop", "backend_class": "none", "vendor": vendor.public_id, "drive": drive.public_id,
        "owner": owner.public_id, "lifecycle": "connected",
    }
    console = console_schema()
    assert execute_schema(console, mutation, {"object": values}, user=owner).errors
    created = result_data(execute_schema(console, mutation, {"object": values}, user=admin))
    assert created["insert_session_recorders_one"]["drive"] == {"id": drive.public_id}
    with system_context(reason="tests.recordings.read"):
        assert apps.get_model("agents", "SessionRecorder").objects.get().owner == owner


def test_deleting_a_recorder_deletes_what_it_recorded(recorder: Any) -> None:
    child = recording(turn("c"), key="one/agent", parent_external_id="one")
    ingest(recorder, recording(turn("a")), child)
    admin = create_platform_admin("recorder-deleter")
    with actor_context(admin):
        apps.get_model("agents", "SessionRecorder").objects.get(pk=recorder.pk).delete()
    assert not sessions().exists()
