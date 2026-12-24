"""Checklists: declared items, recorded results, the read rule and the one status rule.

``tests.checklistdemo`` declares a checklist type (an inspection whose name and
notes the checklist reads), its root-backed permission arms, and a source
evidence type (a report), as a consumer addon does. Results are recorded
under the actor that holds the inspection's write and reads the report.
"""

from __future__ import annotations

import json
from dataclasses import replace
from time import monotonic
from typing import Any, cast
from unittest.mock import patch

import pytest
import strawberry
import strawberry_django
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, models
from django.db.models import Value
from django.db.models.functions import JSONObject
from django.db.models.lookups import Exact
from django.test import override_settings
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils import timezone
from rebac import (
    RelationshipTuple,
    actor_context,
    evaluator_scope,
    generic_target,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.actors import current_sudo_reason
from rebac.models import SchemaOverride, SchemaPermission
from rebac.relationships import delete_relationships
from rebac.types import RelationshipFilter
from strawberry import auto
from tests.checklistdemo.models import CraneInspection, Inspection, Notice, Report, Shipment
from tests.mtidemo.models import MtiParent

from angee.base.permissions import bind_rebac_schema
from angee.base.signals import change_published
from angee.checklists import contracts as checklist_contracts
from angee.checklists import managers as checklist_managers
from angee.checklists.contracts import Checklist, ChecklistCategory, ChecklistFinding, ChecklistItem, ChecklistStatus
from angee.checklists.managers import (
    ChecklistStatuses,
    StaleChecklistRevision,
    StaleChecklistSelection,
    SwitchedOffChecklistItem,
    checklist_category_status,
    checklist_completion,
    checklist_next_blocking,
    checklist_status,
)
from angee.checklists.models import ChecklistMixin
from angee.checklists.schema import (
    ChecklistDeclaredItemType,
    ChecklistNode,
    ChecklistResultChangeGate,
    resource_filters,
)
from angee.checklists.signals import checklist_completed
from angee.checklists.timeline import KIND, ChecklistResultKind
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.graphql.node import AngeeNode
from angee.graphql.testing.documents import execute_schema, measure_graphql_document, result_data
from angee.graphql.testing.publishing import capture_broadcasts
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_platform_admin, create_user
from angee.timeline.reading import Timeline

ChecklistEvidence = apps.get_model("checklists", "ChecklistEvidence")
ChecklistResult = apps.get_model("checklists", "ChecklistResult")
ChecklistState = apps.get_model("checklists", "ChecklistState")
Decision = apps.get_model("decisions", "Decision")

CATEGORIES = ("identity", "content", "archive")
LABELS = {"identity": "Identity", "content": "Content", "archive": "Archive"}


def _grant(record: Any, relation: str, *users: Any) -> None:
    write_relationships([RelationshipTuple(to_object_ref(record), relation, to_subject_ref(user)) for user in users])


@pytest.fixture
def world(db: None) -> Any:
    """A writer who records with the report, a reader without it, a reader with it, and an outsider."""

    del db
    writer, reader, auditor, outsider = (create_user(name) for name in ("writer", "reader", "auditor", "outsider"))
    with system_context(reason="tests.checklists.world"):
        inspection = Inspection.objects.create(name="Harbour crane", notes="Annual survey")
        report = Report.objects.create(name="Load test")
        hidden = Report.objects.create(name="Private survey")
    _grant(inspection, "writer", writer)
    _grant(inspection, "reader", reader, auditor)
    _grant(report, "reader", writer, auditor)
    _grant(hidden, "reader", writer)

    class World:
        pass

    world = World()
    world.__dict__.update(
        writer=writer,
        reader=reader,
        auditor=auditor,
        outsider=outsider,
        inspection=inspection,
        report=report,
        hidden=hidden,
    )
    return world


def _record(
    world: Any, key: str, status: str, detail: str = "", *, evidence: tuple[Any, ...] = (), actor=None,
    codes: tuple[str, ...] = (),
):
    with actor_context(actor or world.writer):
        return world.inspection.checklist_record(
            key, status, detail or f"{key} {status}", evidence=evidence, codes=codes,
        )


def _assess(world: Any, actor: Any) -> Any:
    with actor_context(actor):
        return world.inspection.checklist_assessment()


def _filters(world: Any, actor: Any) -> dict[str, Any]:
    rows = Inspection.objects.with_actor(actor).filter(pk=world.inspection.pk)
    expressions = {"status": checklist_status(rows)}
    expressions.update({key: checklist_category_status(rows, category=key) for key in CATEGORIES})
    return rows.annotate(**expressions).values(*expressions).get()


def _assert_parity(world: Any, actor: Any) -> Any:
    """The record projection, the filters and the counts read the same statuses."""

    assessed = _assess(world, actor)
    rows = Inspection.objects.with_actor(actor).filter(pk=world.inspection.pk)
    if not rows.exists():
        assert ChecklistResult.objects.counts(rows)[0] == []
        return assessed
    filters = _filters(world, actor)
    assert filters == {"status": assessed.status, **{group.key: group.status for group in assessed.groups}}
    summary, attention = ChecklistResult.objects.counts(rows)
    assert summary == [(assessed.status, 1)]
    assert attention == [
        (key, LABELS[key], status, int(filters[key] == status))
        for key in CATEGORIES
        for status in ("conflict", "risk", "unresolved")
    ]
    return assessed


def _statuses(assessed: Any) -> dict[str, str]:
    return {item.key: item.status for item in assessed.items}


# Declarations and their checks.


def test_a_checklist_keeps_declared_order_through_extension() -> None:
    base = Checklist(categories=(ChecklistCategory("a", "A"),), items=(ChecklistItem("one", "One", category="a"),))
    extended = base.extend(
        categories=(ChecklistCategory("b", "B"),),
        items=(ChecklistItem("two", "Two", category="b", blocking=True),),
    )
    assert extended.keys == ("one", "two")
    assert [category.key for category in extended.categories] == ["a", "b"]
    assert extended.item("two") == ChecklistItem("two", "Two", category="b", blocking=True)
    assert extended.item("retired") is None
    assert extended.category_items("b") == (extended.item("two"),)
    assert extended.problems() == []


def test_declaration_problems_name_duplicates_unknown_and_reserved_categories() -> None:
    checklist = Checklist(
        categories=(ChecklistCategory("a", "A"), ChecklistCategory("a", "Again"), ChecklistCategory("status", "S")),
        items=(
            ChecklistItem("one", "One", category="a"),
            ChecklistItem("one", "Twice"),
            ChecklistItem("two", "Two", category="missing"),
        ),
    )
    assert checklist.problems() == [
        "category 'a' is declared more than once",
        "category 'status' is reserved",
        "item 'one' is declared more than once",
        "item 'two' names the undeclared category 'missing'",
    ]


def test_donors_extend_each_items_codes_and_codes_leave_the_digest_alone() -> None:
    base = Checklist(items=(ChecklistItem("one", "One"), ChecklistItem("two", "Two")))
    first = base.extend(codes={None: ("not_set_up",), "one": ("missing",)})
    extended = first.extend(items=(ChecklistItem("three", "Three"),), codes={"one": ("late",), "three": ("over",)})
    assert extended.item_codes("one") == ("not_set_up", "missing", "late")
    assert extended.item_codes("two") == ("not_set_up",)
    assert extended.item_codes("three") == ("not_set_up", "over")
    assert extended.problems() == []
    assert first.digest == base.digest
    assert extended.digest == base.extend(items=(ChecklistItem("three", "Three"),)).digest


def test_declaration_problems_name_malformed_duplicate_and_misplaced_codes() -> None:
    checklist = Checklist(items=(ChecklistItem("one", "One"),)).extend(codes={
        None: ("shared", "shared"),
        "one": ("Bad-Code", "shared", "own", "own"),
        "gone": ("left",),
    })
    assert checklist.problems() == [
        "code 'shared' is declared more than once for every item",
        "codes name the undeclared item 'gone'",
        "code 'Bad-Code' of item 'one' is not a lowercase identifier",
        "code 'shared' is declared more than once for item 'one'",
        "code 'own' is declared more than once for item 'one'",
    ]


def test_items_and_codes_carry_their_words_and_words_leave_the_digest_alone() -> None:
    base = Checklist(
        categories=(ChecklistCategory("money", "Money"),),
        items=(ChecklistItem("one", "One", category="money", description="Compares the total."),
               ChecklistItem("two", "Two")),
    )
    worded = base.extend(codes={None: {"not_set_up": "No rule is set."}, "one": {"over": "Above the total."}})
    extended = worded.extend(codes={"one": ("late",), "two": {"over": "Above the second total."}})
    assert extended.item_codes("one") == ("not_set_up", "over", "late")
    assert [extended.code_meaning("one", code) for code in extended.item_codes("one")] == [
        "No rule is set.", "Above the total.", "",
    ]
    # An item's own meaning wins over every item's; another item's meaning stays its own.
    assert extended.code_meaning("two", "over") == "Above the second total."
    assert extended.code_meaning("two", "not_set_up") == "No rule is set."
    assert extended.problems() == []
    assert extended.digest == base.digest == replace(base, items=(
        ChecklistItem("one", "One", category="money"), ChecklistItem("two", "Two"),
    )).digest
    assert Checklist(items=(ChecklistItem("one", "One"),)).extend(codes={"one": {"blank": " "}}).problems() == [
        "code 'blank' of item 'one' has an empty meaning",
    ]
    projected = ChecklistDeclaredItemType.declared(extended)
    assert [(item.key, item.category_label, item.description) for item in projected] == [
        ("one", "Money", "Compares the total."), ("two", None, ""),
    ]
    assert [(code.code, code.meaning) for code in projected[1].codes] == [
        ("not_set_up", "No rule is set."), ("over", "Above the second total."),
    ]


def test_each_donor_declares_its_logic_version_once_and_only_versions_move_the_logic_digest() -> None:
    base = Checklist(items=(ChecklistItem("one", "One"),))
    first = base.extend(logic_versions={"inspections": 1})
    both = first.extend(items=(ChecklistItem("two", "Two"),), codes={"two": ("late",)}, logic_versions={"audits": 1})
    assert both.logic_versions == {"inspections": 1, "audits": 1}
    assert both.problems() == []
    # The versions alone, in any order of declaration; the status rule's digest leaves them out.
    assert both.logic_digest == Checklist().extend(logic_versions={"audits": 1, "inspections": 1}).logic_digest
    assert len({base.logic_digest, first.logic_digest, both.logic_digest}) == 3
    assert first.extend(logic_versions={"audits": 2}).logic_digest != both.logic_digest
    assert (first.digest, both.digest) == (base.digest, base.extend(items=(ChecklistItem("two", "Two"),)).digest)
    with pytest.raises(ValueError, match="more than once"):
        both.extend(logic_versions={"audits": 2})
    malformed = Checklist().extend(logic_versions={"Bad-Name": 1, "text": cast(Any, "2"), "zero": 0})
    assert malformed.problems() == [
        "logic version name 'Bad-Name' is not an app label",
        "logic version '2' of 'text' is not a positive integer",
        "logic version 0 of 'zero' is not a positive integer",
    ]


def _checklist_errors(errors: list[Any], *models_: Any) -> list[Any]:
    return [error for error in errors if error.id.startswith("checklists.") and error.obj in models_]


def test_the_check_accepts_the_declared_checklist_type(db: None) -> None:
    del db
    assert set(ChecklistResult.declared_target_models().values()) == {
        Inspection, Notice, Shipment, apps.get_model("referencepermissions", "Selection"),
    }
    assert [error for error in ChecklistResult.check() if error.id.startswith("checklists.")] == []


def test_the_check_reports_a_checklist_type_without_a_relation() -> None:
    bind_rebac_schema(apps.get_app_config("checklists"), None)
    errors = [error for error in ChecklistResult.check() if error.id.startswith("checklists.")]
    assert sorted((error.id, error.obj.__name__) for error in errors) == [
        ("checklists.E002", "Inspection"),
        ("checklists.E002", "Notice"),
        ("checklists.E002", "Selection"),
        ("checklists.E002", "Shipment"),
    ]


def test_the_check_reports_placement_bad_declarations_and_a_missing_token(monkeypatch: pytest.MonkeyPatch) -> None:
    with isolate_apps():

        class MisplacedChild(ChecklistMixin, MtiParent):
            """An MTI child whose results its untyped-for-checklists parent would key."""

            class Meta:
                app_label = "mtidemo"

        class Tokenless(ChecklistMixin, models.Model):
            """A checklist without a content token and with a duplicated item."""

            class Meta:
                app_label = "mtidemo"

            @classmethod
            def checklist(cls) -> Checklist:
                return Checklist(items=(ChecklistItem("one", "One"), ChecklistItem("one", "Again")))

    strays = (MisplacedChild, Tokenless)
    installed = apps.get_models
    monkeypatch.setattr(apps, "get_models", lambda *args, **kwargs: [*installed(*args, **kwargs), *strays])
    errors = _checklist_errors(ChecklistResult.check(), *strays)
    assert sorted((error.id, error.obj.__name__) for error in errors) == [
        ("checklists.E001", "MisplacedChild"),
        ("checklists.E001", "Tokenless"),
        ("checklists.E004", "Tokenless"),
        ("checklists.E005", "Tokenless"),
    ]


# Recording.


def test_recording_stores_the_content_token_and_one_link_per_evidence_record(world: Any) -> None:
    result = _record(world, "owner", "passed", "Owner confirmed.", evidence=(world.report, world.report))
    token = (
        Inspection._base_manager.filter(pk=world.inspection.pk)
        .annotate(
            token=Inspection.checklist_revision_expression(),
        )
        .values_list("token", flat=True)
        .get()
    )
    assert (result.key, result.status, result.detail, result.revision) == ("owner", "passed", "Owner confirmed.", token)
    assert result.created_by_id == world.writer.pk
    links = list(ChecklistEvidence._base_manager.filter(result=result))
    assert [(link.content_type.model_class(), link.object_id) for link in links] == [(Report, world.report.pk)]
    with pytest.raises(ValidationError):
        result.delete()


@pytest.mark.parametrize(
    ("key", "status", "field"),
    [
        pytest.param("retired", "passed", "key", id="undeclared-key"),
        pytest.param("owner", "maybe", "status", id="unknown-status"),
        pytest.param("owner", "not_checked", "status", id="not-checked-is-no-outcome"),
    ],
)
def test_recording_refuses_an_undeclared_key_or_status(world: Any, key: str, status: str, field: str) -> None:
    with pytest.raises(ValidationError) as raised:
        _record(world, key, status)
    assert field in raised.value.message_dict
    assert not ChecklistResult._base_manager.exists()


def test_recording_stores_codes_and_every_reader_reads_them_back(world: Any) -> None:
    single = _record(world, "totals", "conflict", "Totals differ.", codes=("sum_differs", "not_set_up", "sum_differs"))
    assert ChecklistResult._base_manager.get(pk=single.pk).codes == ["sum_differs", "not_set_up"]
    with actor_context(world.writer):
        world.inspection.checklist_record_batch(
            revision=world.inspection.checklist_revision(),
            results=[
                ChecklistFinding(key, "risk", "A line is missing.", codes=("line_missing",)) if key == "totals"
                else ChecklistFinding(key, "not_applicable", "Not set up.", codes=("not_set_up",)) if key == "marker"
                else ChecklistFinding(key, "passed")
                for key in world.inspection.checklist().keys
            ],
        )
    stored = ChecklistResult._base_manager.exclude(pk=single.pk)
    assert dict(stored.values_list("key", "codes")) == {
        "owner": [], "signature": [], "totals": ["line_missing"], "marker": ["not_set_up"],
    }
    expected = {"owner": (), "signature": (), "totals": ("line_missing",), "marker": ("not_set_up",)}
    assert {item.key: item.codes for item in _assess(world, world.reader).items} == expected
    page = ChecklistResult.objects.assess_page(Inspection, [world.inspection.pk], actor=world.reader)
    assert {item.key: item.codes for item in page[world.inspection.pk].items} == expected


@pytest.mark.parametrize(
    ("key", "codes"),
    [
        pytest.param("owner", ("sum_differs",), id="another-items-code"),
        pytest.param("totals", ("load_excluded",), id="a-child-models-code"),
        pytest.param("totals", ("sum_differs", "Sum_Differs"), id="misspelt"),
    ],
)
def test_recording_refuses_a_code_the_checklist_does_not_declare_for_the_item(
    world: Any, key: str, codes: tuple[str, ...],
) -> None:
    with pytest.raises(ValidationError) as raised:
        _record(world, key, "risk", codes=codes)
    assert "codes" in raised.value.message_dict
    with actor_context(world.writer), pytest.raises(ValidationError) as raised:
        world.inspection.checklist_record_batch(
            revision=world.inspection.checklist_revision(),
            results=[
                ChecklistFinding(item, "risk", codes=codes if item == key else ())
                for item in world.inspection.checklist().keys
            ],
        )
    assert "codes" in raised.value.message_dict
    assert not ChecklistResult._base_manager.exists()


def test_codes_change_neither_a_status_nor_the_digest(world: Any, kept: None) -> None:
    declaration = Inspection.checklist()
    assert declaration.codes and declaration.digest == replace(declaration, codes={}).digest
    with system_context(reason="tests.checklists.codes"):
        coded = Inspection.objects.create(name=world.inspection.name, notes=world.inspection.notes)
    _grant(coded, "writer", world.writer)
    _grant(coded, "reader", world.reader)
    outcomes = {
        "owner": ("passed", ()),
        "signature": ("not_applicable", ("not_set_up",)),
        "totals": ("conflict", ("sum_differs", "line_missing")),
    }
    with actor_context(world.writer):
        for key, (status, codes) in outcomes.items():
            world.inspection.checklist_record(key, status, "Recorded.")
            coded.checklist_record(key, status, "Recorded.", codes=codes)

    def read(record: Any) -> Any:
        with actor_context(world.reader):
            assessed = record.checklist_assessment()
        return (
            assessed.status, assessed.detail, [(group.key, group.status, group.detail) for group in assessed.groups],
            [(item.key, item.status, item.detail, item.stale) for item in assessed.items],
        )

    assert read(coded) == read(world.inspection)
    assert read(coded)[0] == "conflict"
    states = _states()
    assert states[coded.pk] == states[world.inspection.pk]
    assert states[coded.pk]["digest"] == declaration.digest


def test_recording_requires_the_records_write_and_readable_canonical_evidence(world: Any) -> None:
    with pytest.raises(PermissionDenied):
        _record(world, "owner", "passed", actor=world.reader)
    with pytest.raises(PermissionDenied):
        _record(world, "owner", "passed", evidence=(world.report,), actor=world.outsider)
    other = create_user("other-writer")
    _grant(world.inspection, "writer", other)
    with pytest.raises(PermissionDenied):
        _record(world, "owner", "passed", evidence=(world.report,), actor=other)
    with pytest.raises(ValidationError):
        _record(world, "owner", "passed", evidence=(ContentType.objects.get_for_model(Inspection),))
    with pytest.raises(PermissionDenied):
        world.inspection.checklist_record("owner", "passed")
    assert not ChecklistResult._base_manager.exists()


def test_an_actor_can_record_with_the_records_read_and_write_and_is_told_without_being_refused(world: Any) -> None:
    def asked(actor: Any) -> bool:
        with actor_context(actor):
            return bool(ChecklistResult.objects.can_record(world.inspection))

    assert [asked(actor) for actor in (world.writer, world.reader, world.outsider)] == [True, False, False]
    assert not ChecklistResult.objects.can_record(world.inspection)
    with system_context(reason="tests.checklists.can_record"):
        assert ChecklistResult.objects.can_record(world.inspection)
    assert not ChecklistResult._base_manager.exists()


# The read rule.


def test_a_result_follows_its_checked_parent_while_citations_require_source_read(world: Any) -> None:
    _record(world, "owner", "passed", evidence=(world.report,))
    _record(world, "signature", "risk", "Signature smudged.", evidence=(world.report, world.hidden))
    _record(world, "totals", "conflict", "Totals differ.")
    by_actor = {
        actor.username: _statuses(_assert_parity(world, actor))
        for actor in (world.writer, world.auditor, world.reader, world.outsider)
    }
    assert by_actor == {
        "writer": {"owner": "passed", "signature": "risk", "totals": "conflict", "marker": "not_checked"},
        "auditor": {"owner": "passed", "signature": "risk", "totals": "conflict", "marker": "not_checked"},
        "reader": {"owner": "passed", "signature": "risk", "totals": "conflict", "marker": "not_checked"},
        "outsider": {
            "owner": "not_checked",
            "signature": "not_checked",
            "totals": "not_checked",
            "marker": "not_checked",
        },
    }
    owner = next(item for item in _assess(world, world.auditor).items if item.key == "owner")
    assert [(ref.model, ref.id) for ref in owner.evidence] == [
        ("checklistdemo.Report", world.report.sqid),
    ]


def test_the_latest_result_wins_even_when_its_source_is_unreadable(world: Any) -> None:
    _record(world, "owner", "passed", evidence=(world.report,))
    assert _statuses(_assess(world, world.auditor))["owner"] == "passed"
    latest = _record(world, "owner", "risk", "Rechecked with private evidence.", evidence=(world.hidden,))
    assessed = _assert_parity(world, world.auditor)
    owner = next(item for item in assessed.items if item.key == "owner")
    assert (owner.status, owner.result, owner.detail) == ("risk", latest, "Rechecked with private evidence.")
    assert _statuses(_assess(world, world.outsider))["owner"] == "not_checked"
    assert owner.evidence == ()
    assert owner.recorded_at == latest.created_at
    assert assessed.revision == latest.revision


@pytest.mark.parametrize("page", [False, True], ids=["scalar", "page"])
def test_citation_revocation_keeps_findings_and_batches_mixed_sources(world: Any, page: bool) -> None:
    with system_context(reason="tests.checklists.citations"):
        public = Notice.objects.create(text="Public source")
    results = [
        _record(world, key, "risk", "A readable finding.", evidence=(public, world.report, world.hidden))
        for key in ("owner", "signature")
    ]

    def read():
        with actor_context(world.auditor), CaptureQueriesContext(connection) as queries:
            value = (
                ChecklistResult.objects.assess_page(Inspection, [world.inspection.pk], actor=world.auditor)[
                    world.inspection.pk
                ] if page else world.inspection.checklist_assessment()
            )
        # Each cited model is fetched once, regardless of the number of items or links.
        for model in (Report, Notice):
            assert sum(f'FROM "{model._meta.db_table}"' in query["sql"] for query in queries) == 1
        return [item for item in value.items if item.key in {"owner", "signature"}]

    before = read()
    assert all([ref.id for ref in item.evidence] == [public.sqid, world.report.sqid] for item in before)
    target, subject = to_object_ref(world.report), to_subject_ref(world.auditor).object
    delete_relationships(RelationshipFilter(
        resource_type=target.resource_type, resource_id=target.resource_id, relation="reader",
        subject_type=subject.resource_type, subject_id=subject.resource_id,
    ))
    after = read()
    assert all([ref.id for ref in item.evidence] == [public.sqid] for item in after)
    assert [(item.status, item.detail, item.result, item.recorded_at) for item in after] == [
        ("risk", "A readable finding.", result, result.created_at) for result in results
    ]


@pytest.mark.parametrize("path", ["latest", "older", "direct", "iterator", "prefetch", "deferred"])
def test_evidence_identities_require_source_read_on_every_row_path(world, path):
    older = _record(world, "owner", "passed", evidence=(world.report, world.hidden))
    latest = _record(world, "owner", "risk", "Readable finding.", evidence=(world.report, world.hidden))
    with actor_context(world.auditor):
        item = next(item for item in world.inspection.checklist_assessment().items if item.key == "owner")
        assert (item.result.pk, item.status, item.detail) == (latest.pk, "risk", "Readable finding.")
        result = ChecklistResult.objects.get(pk=older.pk) if path == "older" else item.result
        rows = result.evidence.with_actor(world.auditor).order_by("pk")
        if path == "direct":
            rows = ChecklistEvidence.objects.with_actor(world.auditor).filter(result=latest).order_by("pk")
        if path == "iterator":
            links = list(rows.iterator(chunk_size=100))
        elif path == "prefetch":
            result = ChecklistResult.objects.with_actor(world.auditor).prefetch_related("evidence").get(pk=latest.pk)
            links = list(result.evidence.all())
        elif path == "deferred":
            links = list(rows.only("pk", "result"))
        else:
            links = list(rows)
        assert len(links) == 2  # The link's parent policy still admits its row.
        readable, hidden = links
        assert readable.object_id == world.report.pk
        assert readable.record_public_id == world.report.sqid
        assert hidden.object_id is None
        assert hidden.content_type_id is None
        assert hidden.record_ref.object_id is None
        assert hidden.record_ref.model_label == hidden.record_public_id == ""


@pytest.mark.parametrize("path", ["values", "values_list", "related-values"])
def test_evidence_identity_projections_refuse_raw_source_columns(world, path):
    result = _record(world, "owner", "risk", evidence=(world.hidden,))
    with actor_context(world.auditor):
        if path == "related-values":
            rows = ChecklistResult.objects.filter(pk=result.pk).values("evidence__object_id")
        else:
            rows = result.evidence.with_actor(world.auditor)
            rows = rows.values("object_id", "content_type_id") if path == "values" else rows.values_list("object_id")
        # Native gated-field projection refuses raw identity columns; callers use readable().
        with pytest.raises(PermissionDenied):
            list(rows)


def test_evidence_identity_redaction_is_batched_and_rechecks_revocation(world):
    with system_context(reason="tests.checklists.citations"):
        public = Notice.objects.create(text="Public evidence")
    results = [
        _record(world, key, "risk", evidence=(public, world.report, world.hidden))
        for key in ("owner", "signature", "totals", "marker")
    ]
    rows = ChecklistEvidence.objects.filter(result__in=results).order_by("pk")

    def read(actor):
        with actor_context(actor), CaptureQueriesContext(connection) as queries:
            links = list(rows.all())
            identities = [link.record_public_id for link in links]
        # One evidence fetch plus native batched field checks, independent of link count.
        selects = [query["sql"] for query in queries if query["sql"].lstrip().upper().startswith(("SELECT", "WITH"))]
        assert len(selects) <= 5, selects
        return identities

    assert read(world.auditor) == [public.sqid, world.report.sqid, ""] * len(results)
    target, subject = to_object_ref(world.report), to_subject_ref(world.auditor).object
    delete_relationships(RelationshipFilter(
        resource_type=target.resource_type, resource_id=target.resource_id, relation="reader",
        subject_type=subject.resource_type, subject_id=subject.resource_id,
    ))
    assert read(world.auditor) == [public.sqid, "", ""] * len(results)
    assert read(world.writer) == [public.sqid, world.report.sqid, world.hidden.sqid] * len(results)


def test_anonymous_evidence_identity_requires_the_public_sources_read(world):
    with system_context(reason="tests.checklists.public-finding"):
        notice = Notice.objects.create(text="Public finding")
        result = notice.checklist_record("wording", "risk", evidence=(world.hidden,))
    with actor_context(AnonymousUser()):
        link = ChecklistResult.objects.get(pk=result.pk).evidence.get()
        assert link.object_id is None
        assert link.record_public_id == ""


# The status rule.


def test_the_latest_result_per_item_wins(world: Any) -> None:
    _record(world, "owner", "conflict", "Earlier finding.")
    for key in ("owner", "signature", "totals", "marker"):
        _record(world, key, "passed")
    assessed = _assert_parity(world, world.writer)
    assert assessed.status == "passed" and assessed.complete and not assessed.stale
    assert assessed.detail == "4 applicable checks passed."


def test_partial_results_stay_unresolved_and_unrun_categories_not_checked(world: Any) -> None:
    assessed = _assert_parity(world, world.writer)
    assert (assessed.status, assessed.complete) == ("not_checked", False)
    assert assessed.detail == "One or more check results are unavailable."
    assert {group.key: group.status for group in assessed.groups} == {
        "identity": "not_checked",
        "content": "not_checked",
        "archive": "not_applicable",
    }
    _record(world, "owner", "unresolved", "The owner needs a reviewer.")
    assessed = _assert_parity(world, world.writer)
    assert assessed.status == "unresolved" and assessed.detail == "The owner needs a reviewer."
    assert {group.key: group.status for group in assessed.groups}["identity"] == "unresolved"
    _record(world, "owner", "passed")
    assessed = _assert_parity(world, world.writer)
    assert assessed.status == "unresolved" and not assessed.complete
    assert assessed.detail == "The complete current checklist has not been recorded."
    assert {group.key: group.status for group in assessed.groups} == {
        "identity": "not_checked",
        "content": "not_checked",
        "archive": "not_applicable",
    }


def test_a_content_change_makes_passes_unresolved_and_keeps_risks(world: Any) -> None:
    _record(world, "owner", "passed", "Owner confirmed.")
    _record(world, "signature", "not_applicable")
    _record(world, "totals", "risk", "Rounding differs.")
    _record(world, "marker", "passed")
    with system_context(reason="tests.checklists.lifecycle"):
        Inspection.objects.filter(pk=world.inspection.pk).update(state="closed")
    assessed = _assert_parity(world, world.writer)
    assert not assessed.stale and assessed.status == "risk"
    with system_context(reason="tests.checklists.content"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Revised survey")
    assessed = _assert_parity(world, world.writer)
    assert assessed.stale and assessed.status == "risk"
    items = {item.key: item for item in assessed.items}
    assert {key: item.status for key, item in items.items()} == {
        "owner": "unresolved",
        "signature": "unresolved",
        "totals": "risk",
        "marker": "unresolved",
    }
    assert items["owner"].detail == "The record changed since this check. Before the change: Owner confirmed."
    assert items["totals"].stale and items["totals"].detail == "Rounding differs."
    _record(world, "totals", "passed")
    assert _assert_parity(world, world.writer).status == "unresolved"


def test_completion_reads_the_token_and_whether_every_declared_item_has_a_result_at_it(world: Any) -> None:
    def completion(rows: Any) -> tuple[str | None, bool]:
        rows = rows.filter(pk=world.inspection.pk)
        read = rows.annotate(completion=checklist_completion(rows)).values_list("completion", flat=True).get()
        return read["revision"], bool(read["complete"])

    def as_system() -> tuple[str | None, bool]:
        with system_context(reason="tests.checklists.completion"):
            return completion(Inspection._base_manager.all())

    with actor_context(world.writer):
        first = world.inspection.checklist_revision()
    assert as_system() == (first, False)
    for key in ("owner", "signature", "marker"):
        _record(world, key, "passed")
    assert as_system() == (first, False)
    # A finding that needs attention is a result too: the item was checked at this token.
    _record(world, "totals", "risk", "Rounding differs.", evidence=(world.hidden,))
    assert as_system() == (first, True)
    # Root readers count the results even when a cited source has a narrower audience.
    assert completion(Inspection.objects.with_actor(world.auditor)) == (first, True)

    with system_context(reason="tests.checklists.content"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Revised survey")
    with actor_context(world.writer):
        second = world.inspection.checklist_revision()
    assert second != first and as_system() == (second, False)
    for key in ("owner", "signature", "totals", "marker"):
        _record(world, key, "passed")
    assert as_system() == (second, True)


def test_completion_of_a_model_without_items_or_token_is_vacuous(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Inspection, "checklist", classmethod(lambda cls: Checklist()))
    monkeypatch.setattr(Inspection, "checklist_revision_expression", classmethod(lambda cls: None))
    rows = Inspection._base_manager.filter(pk=world.inspection.pk)
    with system_context(reason="tests.checklists.completion"):
        read = rows.annotate(completion=checklist_completion(rows)).values_list("completion", flat=True).get()
    assert (read["revision"], bool(read["complete"])) == ("", True)


def test_categories_take_the_strongest_status_and_all_not_applicable_reads_not_applicable(world: Any) -> None:
    _record(world, "owner", "risk")
    _record(world, "signature", "conflict", "Signature forged.")
    _record(world, "totals", "not_applicable")
    _record(world, "marker", "not_applicable")
    assessed = _assert_parity(world, world.writer)
    groups = {group.key: group for group in assessed.groups}
    assert (groups["identity"].status, groups["identity"].detail) == ("conflict", "Signature forged.")
    assert groups["content"].status == "not_applicable" and groups["content"].detail == "No applicable checks."
    assert groups["identity"].item_keys == ("owner", "signature")
    assert assessed.status == "conflict"


def _record_retired(world: Any, key: str, status: str) -> None:
    """Record a result of an item the checklist then stops declaring, as a removed donor leaves one."""

    declared = Inspection.checklist()
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Inspection, "checklist", classmethod(
            lambda cls: declared.extend(items=(ChecklistItem(key, "Retired check"),)),
        ))
        _record(world, key, status, "Historical finding.")


@pytest.mark.parametrize(
    ("status", "summary"),
    [
        pytest.param("risk", "risk", id="risk"),
        pytest.param("conflict", "conflict", id="conflict"),
        pytest.param("unresolved", "unresolved", id="unresolved"),
        pytest.param("passed", "passed", id="retired-pass-ignored"),
        pytest.param("not_applicable", "passed", id="retired-not-applicable-ignored"),
    ],
)
def test_a_retired_key_counts_only_while_it_needs_attention(world: Any, status: str, summary: str) -> None:
    for key in ("owner", "signature", "totals", "marker"):
        _record(world, key, "passed")
    _record_retired(world, "retired", status)
    assessed = _assert_parity(world, world.writer)
    assert assessed.status == summary
    listed = [item.key for item in assessed.items]
    assert ("retired" in listed) == (status in ("risk", "conflict", "unresolved"))
    assert {group.key: group.status for group in assessed.groups} == {
        "identity": "passed",
        "content": "passed",
        "archive": "not_applicable",
    }


@pytest.mark.parametrize("keeps", [False, True], ids=["by-rule", "stored"])
def test_counts_group_every_record_in_one_actor_scoped_aggregate(
    world: Any, monkeypatch: pytest.MonkeyPatch, keeps: bool,
) -> None:
    monkeypatch.setattr(Inspection, "checklist_state_kept", keeps)
    with system_context(reason="tests.checklists.counts"):
        second = Inspection.objects.create(name="Gantry", notes="")
    _grant(second, "reader", world.writer)
    _record(world, "owner", "conflict")
    rows = Inspection.objects.with_actor(world.writer)
    ChecklistResult.objects.counts(rows)
    with CaptureQueriesContext(connection) as captured:
        summary, attention = ChecklistResult.objects.counts(rows)
    assert summary == [("conflict", 1), ("not_checked", 1)]
    assert ("identity", "Identity", "conflict", 1) in attention and len(attention) == len(CATEGORIES) * 3
    # One count is one schema operation: the existence probe, the decision to read stored states and the
    # grouped fetch share one validated policy snapshot, so the revision is read once, outside a request too.
    revisions = [query for query in captured if query["sql"].startswith('SELECT "rebac_schemageneration"')]
    assert len(revisions) <= 1 and len(captured) <= 4, [query["sql"][:80] for query in captured]
    # The grouped read projects the status vector; a row scope's candidate probe may count too.
    assert len([query for query in captured if '"_checklist_vector"' in query["sql"]]) == 1


@pytest.mark.parametrize("scope", ["none", "filtered", "invisible"])
def test_empty_counts_skip_constructing_status_vector(world: Any, scope: str) -> None:
    rows = Inspection.objects.with_actor(world.writer)
    if scope == "none":
        rows = rows.none()
    elif scope == "filtered":
        rows = rows.filter(name="A missing inspection")
    else:
        rows = Inspection.objects.with_actor(world.outsider).filter(pk=world.inspection.pk)

    with patch.object(ChecklistStatuses, "for_rows") as status_vector:
        assert ChecklistResult.objects.counts(rows) == (
            [],
            [(key, LABELS[key], status, 0) for key in CATEGORIES for status in ("conflict", "risk", "unresolved")],
        )
    status_vector.assert_not_called()


def test_counts_group_under_primary_key_functional_dependence(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """PostgreSQL reduces GROUP BY to selected primary keys; the status expression survives that reduction.

    Every backend compiles the reduction here, so it is not left to the PostgreSQL lane.
    """

    monkeypatch.setattr(connection.features, "allows_group_by_selected_pks", True)
    _record(world, "owner", "conflict")
    rows = Inspection.objects.with_actor(world.writer)
    summary, attention = ChecklistResult.objects.counts(rows)
    assert summary == [("conflict", 1)]
    assert ("identity", "Identity", "conflict", 1) in attention
    grouped = rows.values("name").annotate(status=checklist_status(rows), total=models.Count("pk"))
    assert list(grouped.values_list("status", "total")) == [("conflict", 1)]


# Consumers of the rule.


def test_records_still_blocked_are_one_actor_scoped_query(world: Any) -> None:
    with system_context(reason="tests.checklists.blocked"):
        cleared = Inspection.objects.create(name="Gantry", notes="")
        unseen = Inspection.objects.create(name="Unseen", notes="")
    _grant(cleared, "writer", world.writer)
    with actor_context(world.writer):
        cleared.checklist_record("owner", "passed")
        cleared.checklist_record("totals", "not_applicable")
    _record(world, "owner", "passed")
    rows = Inspection.objects.with_actor(world.writer)
    with CaptureQueriesContext(connection) as captured:
        blocked = list(
            rows.annotate(next_blocking=checklist_next_blocking(rows))
            .filter(
                next_blocking__isnull=False,
            )
            .values_list("name", "next_blocking")
        )
    assert blocked == [("Harbour crane", "totals")]
    # REBAC 0.34: the fetch's one revision guard (above) and the one data statement.
    assert len(captured) <= 2
    assert len([query for query in captured if "test_checklistdemo_inspection" in query["sql"]]) == 1
    assert unseen.pk not in rows.values_list("pk", flat=True)


def test_blocking_items_gate_a_decision_through_a_composed_verdict_policy(
    world: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test-only verdict policy refuses an approval while a blocking item has not passed."""

    def require_blocking_items(self: Any, chosen: tuple[Any, ...], *, actor: Any) -> None:
        if any(alternative.key == "approve" for alternative in chosen):
            for link in self.records.model.system_queryset().filter(decision_id=self.pk):
                record = link.record
                with actor_context(actor):
                    unmet = record.checklist_assessment().blocking_unmet
                if unmet:
                    raise ValidationError(f"Blocking checks have not passed: {', '.join(i.key for i in unmet)}.")

    monkeypatch.setattr(Decision, "validate_verdict", require_blocking_items)
    request = DecisionRequest(
        kind="inspection_approval",
        records=(world.inspection,),
        assignees=(world.writer,),
        requester=None,
        proposal=DecisionProposal(alternatives=[{"key": "approve", "label": "Approve", "outcome": "approved"}]),
    )
    with system_context(reason="tests.checklists.ask"):
        question = Decision.objects.ask(request, actor=None)
    _record(world, "owner", "passed")
    with pytest.raises(ValidationError, match="totals"):
        question.decide(actor=world.writer, chosen=["approve"])
    _record(world, "totals", "passed")
    assert question.decide(actor=world.writer, chosen=["approve"]).verdict == ["approve"]


def test_deleting_a_record_deletes_its_results_and_their_evidence(world: Any) -> None:
    _record(world, "owner", "passed", evidence=(world.report,))
    with system_context(reason="tests.checklists.delete"):
        Inspection.objects.filter(pk=world.inspection.pk).delete()
    assert not ChecklistResult._base_manager.exists()
    assert not ChecklistEvidence._base_manager.exists()
    assert Report.system_queryset().filter(pk=world.report.pk).exists()


def test_resource_filters_name_the_status_each_category_and_blocking() -> None:
    filters = resource_filters(Inspection)
    assert sorted(filters) == [
        "checklist_archive",
        "checklist_content",
        "checklist_identity",
        "checklist_next_blocking",
        "checklist_status",
    ]
    assert resource_filters(Report) == {}


def test_statuses_build_without_reading_rows() -> None:
    def forbid_query(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("A filter provider must read no rows while it is built.")

    with connection.execute_wrapper(forbid_query):
        expression = ChecklistStatuses(Inspection, actor=None, output="status")
    assert isinstance(Exact(expression, Value(ChecklistStatus.PASSED)), Exact)


# The GraphQL projection.


@strawberry_django.type(Inspection)
class InspectionType(ChecklistNode, AngeeNode):
    """A test node composing the checklist projection."""

    name: auto


@strawberry.type
class InspectionQuery:
    """Actor-scoped inspections for the projection tests."""

    @strawberry_django.field
    def inspections(self) -> list[InspectionType]:
        return cast(list[InspectionType], Inspection.objects.order_by("pk"))


_DOCUMENT = """
    query {
      inspections {
        name
        checklist {
          status detail complete stale
          groups { key status detail item_keys }
          items {
            key label status detail codes stale evidence { model id label } waiting { model id label people mine }
          }
        }
      }
    }
"""


def _schema() -> Any:
    return addon_schema({"console": {"query": [InspectionQuery], "types": [InspectionType]}}, "console")


def test_the_node_projection_reads_the_rule_with_readable_evidence(world: Any) -> None:
    _record(world, "owner", "passed", "Owner confirmed.", evidence=(world.report,))
    _record(world, "signature", "risk", "Signature smudged.", evidence=(world.hidden,))
    _record(world, "totals", "conflict", "Totals differ.", codes=("sum_differs",))
    data = result_data(execute_schema(_schema(), _DOCUMENT, user=world.auditor))
    [row] = data["inspections"]
    assessed = _assess(world, world.auditor)
    checklist = row["checklist"]
    assert (checklist["status"], checklist["detail"]) == (assessed.status, assessed.detail)
    assert [group["status"] for group in checklist["groups"]] == [group.status for group in assessed.groups]
    items = {item["key"]: item for item in checklist["items"]}
    assert (items["totals"]["codes"], items["owner"]["codes"]) == (["sum_differs"], [])
    assert items["owner"]["evidence"] == [
        {"model": "checklistdemo.Report", "id": world.report.sqid, "label": str(world.report)},
    ]
    assert items["owner"]["waiting"] is None, "an inspection's items wait on nobody"
    assert (items["signature"]["status"], items["signature"]["evidence"]) == (
        "risk", [],
    )


def test_prefetched_assessment_rechecks_when_a_reused_row_changes_reader(world: Any) -> None:
    _record(world, "owner", "passed", "Visible to the auditor.", evidence=(world.report,))
    _record(world, "signature", "risk", "Private result.", evidence=(world.hidden,))

    @strawberry.type
    class HandResolvedQuery:
        @strawberry.field
        def inspections(self) -> list[InspectionType]:
            return [cast(InspectionType, row)]

    schema = addon_schema({"console": {"query": [HandResolvedQuery], "types": [InspectionType]}}, "console")

    def items(actor):
        [returned] = result_data(execute_schema(schema, _DOCUMENT, user=actor))["inspections"]
        return {item["key"]: item for item in returned["checklist"]["items"]}

    with actor_context(world.auditor), evaluator_scope():
        [row] = Inspection.objects.with_actor(world.auditor).filter(pk=world.inspection.pk).prefetch_related(
            models.Prefetch(
                "_checklist_page", queryset=ChecklistResult.objects.with_actor(world.auditor), to_attr="page_read",
            ),
        )
        with CaptureQueriesContext(connection) as captured:
            loaded = row._checklist_projection()
        assert not captured
    assert {item.key: item.status for item in loaded.items}["owner"] == "passed"
    auditor = items(world.auditor)
    assert auditor["owner"]["status"] == "passed" and auditor["owner"]["evidence"]
    assert auditor["signature"]["status"] == "risk"
    assert auditor["signature"]["evidence"] == []
    reader = items(world.reader)
    assert reader["owner"]["status"] == "passed"
    assert reader["owner"]["evidence"] == []
    assert reader["owner"]["detail"] == "Visible to the auditor."
    assert auditor["owner"]["evidence"][0]["label"] == str(world.report)

    with system_context(reason="tests.checklists.reused_elevated"):
        elevated = {item.key: item for item in row._checklist_projection().items}
    assert (elevated["signature"].status, elevated["signature"].detail) == ("risk", "Private result.")
    assert items(world.auditor) == auditor

    _record(world, "owner", "risk", "New finding.", evidence=(world.report,))
    with actor_context(world.auditor):
        fresh = {item.key: item for item in row.checklist_assessment().items}
    assert (fresh["owner"].status, fresh["owner"].detail) == ("risk", "New finding.")


def test_empty_checklist_page_executes_only_the_root_read(world: Any) -> None:
    _record(world, "owner", "passed")
    schema = _schema()
    bare = measure_graphql_document(schema, "query { inspections { name } }", {}, actor=world.outsider)
    with CaptureQueriesContext(connection) as captured:
        projected = measure_graphql_document(schema, _DOCUMENT, {}, actor=world.outsider)

    assert projected.data == bare.data == {"inspections": []}
    assert projected.statements == bare.statements
    assert projected.sql_bytes == bare.sql_bytes
    assert all("checklist_input" not in query["sql"] for query in captured)


def test_page_assessment_is_shared_by_reader_on_the_listed_instances(world: Any) -> None:
    _record(world, "owner", "risk", "Inspect the owner.")
    rows = list(Inspection.objects.with_actor(world.reader).filter(pk=world.inspection.pk))
    with actor_context(world.reader), evaluator_scope():
        Inspection._remember_checklist_page(rows, world.reader)
        with CaptureQueriesContext(connection) as repeated:
            Inspection._remember_checklist_page(rows, world.reader)
            assert rows[0]._checklist_projection().status == "risk"
    assert not repeated
    _record(world, "owner", "conflict", "A new request sees the new result.")
    with actor_context(world.reader), evaluator_scope():
        Inspection._remember_checklist_page(rows, world.reader)
        assert rows[0]._checklist_projection().status == "conflict"
    with actor_context(world.outsider):
        Inspection._remember_checklist_page(rows, world.outsider)
        assert rows[0]._checklist_projection().status == "not_checked"



def test_a_page_without_an_evaluator_is_not_a_cross_request_cache(world: Any) -> None:
    _record(world, "owner", "risk")
    rows = list(Inspection.objects.with_actor(world.reader).filter(pk=world.inspection.pk))
    with actor_context(world.reader):
        Inspection._remember_checklist_page(rows, world.reader)
    _record(world, "owner", "conflict")
    with actor_context(world.reader):
        assert rows[0]._checklist_projection().status == "conflict"

def test_page_assessment_bounds_the_result_read_to_its_canonical_parents(world: Any) -> None:
    _record(world, "owner", "risk", "Inspect the owner.")
    with system_context(reason="tests.checklists.other_parents"):
        notice = Notice.objects.create(text="Other parent type")
        notice.checklist_record("wording", "conflict")
    with CaptureQueriesContext(connection) as queries:
        assessed = ChecklistResult.objects.assess_page(Inspection, [world.inspection.pk], actor=world.reader)
    assert assessed[world.inspection.pk].status == "risk"
    statements = [query["sql"] for query in queries if 'AS "_statuses"' in query["sql"]]
    assert len(statements) == 1
    assert Notice._meta.db_table not in statements[0]
    assert Shipment._meta.db_table not in statements[0]


def test_bounded_results_admit_only_requested_readable_parents(world: Any) -> None:
    result = _record(world, "owner", "risk")
    with system_context(reason="tests.checklists.bounded_parents"):
        hidden = Inspection.objects.create(name="Hidden")
        omitted = Inspection.objects.create(name="Omitted")
        for parent in (hidden, omitted):
            parent.checklist_record("owner", "conflict")
        Notice.objects.create(text="Other type").checklist_record("wording", "conflict")
    _grant(omitted, "reader", world.reader)
    ids = [world.inspection.pk, hidden.pk]

    def shown(actor):
        return set(ChecklistResult.objects.for_parents(Inspection, ids, actor=actor).values_list("pk", flat=True))

    assert shown(world.reader) == {result.pk}
    assert shown(world.outsider) == set()
    override = _override("read", SchemaOverride.KIND_TIGHTEN, "parent__checklistdemo_inspection->manage")
    try:
        assert shown(world.reader) == set()
        assert shown(world.writer) == {result.pk}
    finally:
        override.delete()


@pytest.mark.parametrize(
    "expression",
    (
        "parent__checklistdemo_inspection->manage",
        "parent__checklistdemo_inspection->read - parent__checklistdemo_inspection->read",
    ),
)
def test_bounded_results_keep_a_stricter_authored_policy(world: Any, expression: str) -> None:
    from angee.base.permissions import effective_rebac_definition

    _record(world, "owner", "risk")
    override = _override("read", SchemaOverride.KIND_TIGHTEN, expression)
    try:
        # Treat the real effective rule as the authored declaration: equality
        # alone is insufficient proof that a parent reader can read the result.
        definition = effective_rebac_definition(ChecklistResult)
        with patch("angee.base.permissions.declared_rebac_definition", return_value=definition):
            assert not ChecklistResult.objects.for_parents(
                Inspection,
                [world.inspection.pk],
                actor=world.reader,
            ).exists()
    finally:
        override.delete()


# On committed grants, as a request reads them. While a transaction holds grant writes it
# has not committed, django-zed-rebac 0.35 reads the actor's grant profile at each compile
# (those rows may roll back), so inside the test's own transaction this page cost 15
# statements where a reading request costs 5.
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("keeps", [False, True], ids=["by-rule", "stored"])
def test_the_node_projection_reads_a_page_in_a_flat_statement_budget(
    world: Any, monkeypatch: pytest.MonkeyPatch, keeps: bool,
) -> None:
    waits: list[int] = []
    waiting_page = Inspection.checklist_waiting_page.__func__

    def counted(cls: Any, records: Any, *, actor: Any) -> Any:
        waits.append(len(records))
        return waiting_page(cls, records, actor=actor)

    monkeypatch.setattr(Inspection, "checklist_waiting_page", classmethod(counted))
    monkeypatch.setattr(Inspection, "checklist_state_kept", keeps)
    # A kept state spares the page its token read; both read the projection through the one dispatch.
    reads = 2 if keeps else 3
    projection = 'AS "_statuses"'

    def page(size: int, document: str = _DOCUMENT):
        with system_context(reason="tests.checklists.page"):
            for index in range(size - Inspection.objects.count()):
                extra = Inspection.objects.create(name=f"Crane {index}", notes="")
                _grant(extra, "writer", world.writer)
                with actor_context(world.writer):
                    extra.checklist_record("owner", "passed", evidence=(world.report,))
        read = measure_graphql_document(_schema(), document, {}, actor=world.writer)
        assert len(read.data["inspections"]) == size
        return read

    _record(world, "owner", "passed", evidence=(world.report,))
    measure_graphql_document(_schema(), _DOCUMENT, {}, actor=world.writer)
    bare = measure_graphql_document(_schema(), "query { inspections { name } }", {}, actor=world.writer)
    waits.clear()
    # One assessment statement carries the page's statuses; the records its results cite are read once for the
    # page, and what its items wait on is asked once for the page, not once per row.
    one, many = page(1), page(25)
    assert one.statements == many.statements == bare.statements + reads
    assert waits == [1, 25]
    # Citation identifiers need the same source-read proof as labels. Status projections reuse that
    # single batch and do not load waits.
    statuses = """
        query { inspections { name checklist {
          status groups { key status } items { status evidence { model id } }
        } } }
    """
    projected = page(25, statuses)
    # One page token read (unless the state is kept), one assessment, and one source-read batch; structural
    # reads write no audit.
    assert projected.statements == bare.statements + reads
    assert sum(projection in sql for sql in projected.sql) == 1
    # A kept page reads each row's state through one probe, not one per column.
    assert sum(sql.count('FROM "checklists_checkliststate"') for sql in projected.sql) == (1 if keeps else 0)
    assert sum('INSERT INTO "rebac_permissionauditevent"' in sql for sql in projected.sql) == 0
    assert waits == [1, 25]


def test_the_timeline_lists_results_as_their_reader_reads_them(world: Any) -> None:
    _record(world, "owner", "passed", "Owner confirmed.", evidence=(world.report,))
    kind = ChecklistResultKind()
    assert kind.eligible(Inspection) and not kind.eligible(Report)
    assert kind.occurs(world.inspection)
    rows = list(kind.queryset(world.inspection, world.auditor))
    assert [row.key for row in rows] == ["owner"]
    assert [row.key for row in kind.queryset(world.inspection, world.reader)] == ["owner"]
    assert list(kind.queryset(world.inspection, world.outsider)) == []
    [presentation] = kind.present(rows).values()
    assert (presentation.title, presentation.detail) == ("Owner known: Passed", "Owner confirmed.")
    assert list(kind.records(rows[0])) == [(Inspection, world.inspection.pk)]


def test_a_child_declares_items_on_the_rows_its_canonical_parent_carries(world: Any) -> None:
    with system_context(reason="tests.checklists.child"):
        crane = CraneInspection.objects.create(name="Tower crane", notes="")
    _grant(crane.inspection_ptr, "writer", world.writer)
    with actor_context(world.writer):
        result = crane.checklist_record("load", "risk", "Rated below the load.", evidence=(world.report,))
        assessed = crane.checklist_assessment()
    assert (result.parent_content_type.model_class(), result.parent_object_id) == (Inspection, crane.pk)
    assert [item.key for item in assessed.items][-1] == "load"
    assert assessed.status == "risk"
    rows = CraneInspection.objects.with_actor(world.writer)
    assert rows.annotate(status=checklist_status(rows)).values_list("status", flat=True).get() == "risk"
    rows = CraneInspection.objects.with_actor(world.writer).filter(pk=crane.pk)
    with actor_context(world.writer), evaluator_scope():
        [row] = rows.prefetch_related(
            models.Prefetch(
                "_checklist_page", queryset=ChecklistResult.objects.with_actor(world.writer), to_attr="page_assessment"
            ),
        )
        with CaptureQueriesContext(connection) as captured:
            assert row._checklist_projection() == assessed
        assert not captured
    with pytest.raises(ValidationError):
        with actor_context(world.writer):
            world.inspection.checklist_record("load", "passed")


def test_a_donors_codes_extend_its_own_items_and_those_it_inherits(world: Any) -> None:
    with system_context(reason="tests.checklists.child.codes"):
        crane = CraneInspection.objects.create(name="Tower crane", notes="")
    _grant(crane.inspection_ptr, "writer", world.writer)
    with actor_context(world.writer):
        crane.checklist_record("totals", "risk", "A load is left out.", codes=("load_excluded", "sum_differs"))
        crane.checklist_record("load", "risk", "Rated below the load.", codes=("over_rating",))
        crane.checklist_record("owner", "not_applicable", "No owner rule.", codes=("not_set_up",))
        assessed = crane.checklist_assessment()
    assert {item.key: item.codes for item in assessed.items if item.codes} == {
        "owner": ("not_set_up",), "totals": ("load_excluded", "sum_differs"), "load": ("over_rating",),
    }
    with actor_context(world.writer), pytest.raises(ValidationError, match="load_excluded"):
        world.inspection.checklist_record("totals", "risk", codes=("load_excluded",))


def test_recording_a_result_publishes_a_change_its_record_reads_observe(
    world: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    with capture_broadcasts() as events, django_capture_on_commit_callbacks(execute=True):
        result = _record(world, "owner", "passed", evidence=(world.report,))
    [event] = [event for event in events if event["model"] == "checklists.ChecklistResult"]
    assert event["id"] == result.sqid and event["action"] == "create"
    assert ("checklistdemo.Inspection", world.inspection.sqid) in {
        (ref["model"], ref["id"]) for ref in event["related_records"]
    }


def test_deleting_an_evidence_record_deletes_every_result_it_supports(world: Any) -> None:
    """A result that loses any evidence link goes: its read depended on all of them."""

    supported = _record(world, "owner", "passed", evidence=(world.report,))
    shared = _record(world, "signature", "risk", "Two sources.", evidence=(world.report, world.hidden))
    kept = _record(world, "totals", "conflict", "Other source.", evidence=(world.hidden,))
    with system_context(reason="tests.checklists.other"):
        other = Inspection.objects.create(name="Gantry", notes="")
    _grant(other, "writer", world.writer)
    with actor_context(world.writer):
        untouched = other.checklist_record("owner", "passed", evidence=(world.hidden,))
    with system_context(reason="tests.checklists.delete_evidence"):
        Report.objects.filter(pk=world.report.pk).delete()
    remaining = set(ChecklistResult._base_manager.values_list("pk", flat=True))
    assert remaining == {kept.pk, untouched.pk}
    assert supported.pk not in remaining and shared.pk not in remaining
    assert set(ChecklistEvidence._base_manager.values_list("result_id", flat=True)) == {kept.pk, untouched.pk}
    assert _statuses(_assess(world, world.writer)) == {
        "owner": "not_checked",
        "signature": "not_checked",
        "totals": "conflict",
        "marker": "not_checked",
    }


def test_an_anonymous_reader_follows_the_public_checked_root(world: Any) -> None:
    with system_context(reason="tests.checklists.notice"):
        notice = Notice.objects.create(text="Opening hours")
    _grant(notice, "writer", world.writer)
    anonymous = AnonymousUser()
    with actor_context(world.writer):
        notice.checklist_record("wording", "passed", "Reviewed.", evidence=(world.report,))
    with actor_context(anonymous):
        [item] = notice.checklist_assessment().items
        assert item.status == "passed"
        assert item.evidence == ()
        assert not Report.objects.filter(pk=world.report.pk).exists()
    with actor_context(world.writer):
        notice.checklist_record("wording", "risk", "Recorded without evidence.")
    with actor_context(anonymous):
        assert [item.status for item in notice.checklist_assessment().items] == ["risk"]
        rows = Notice.objects.with_actor(anonymous)
        assert rows.annotate(status=checklist_status(rows)).values_list("status", flat=True).get() == "risk"


def test_with_rebac_disabled_every_recorded_result_is_shown(world: Any) -> None:
    _record(world, "owner", "passed", evidence=(world.report,))
    _record(world, "totals", "risk")
    with override_settings(REBAC_ENABLED=False):
        statuses = _statuses(_assess(world, world.outsider))
    assert (statuses["owner"], statuses["totals"]) == ("passed", "risk")


def test_a_null_content_token_reads_every_pass_stale(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _record(world, "owner", "passed")
    _record(world, "totals", "risk")
    monkeypatch.setattr(
        Inspection,
        "checklist_revision_expression",
        classmethod(lambda cls: models.Value(None, output_field=models.CharField())),
    )
    statuses = _statuses(_assess(world, world.writer))
    assert (statuses["owner"], statuses["totals"]) == ("unresolved", "risk")
    assert _assess(world, world.writer).stale


def test_a_result_change_reaches_its_records_readers_without_the_result(
    world: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    with capture_broadcasts() as events, django_capture_on_commit_callbacks(execute=True):
        _record(world, "owner", "conflict", "Private finding.", evidence=(world.hidden,))
    [payload] = [event for event in events if event["model"] == "checklists.ChecklistResult"]
    inspection = {"model": "checklistdemo.Inspection", "id": world.inspection.sqid}
    for actor, delivered in ((world.auditor, True), (world.writer, True), (world.outsider, False)):
        event = ChecklistResultChangeGate(ChecklistResult, to_subject_ref(actor)).filter(payload)
        if not delivered:
            assert event is None
            continue
        assert event is not None and event.id == "" and event.changed_values is None
        assert [{"model": ref.model, "id": ref.id} for ref in event.related_records] == [inspection]


def test_the_timeline_shows_a_records_checks_as_one_line_for_its_newest_round(world: Any) -> None:
    def checks(actor: Any) -> tuple[Any, int]:
        page = Timeline(world.inspection, actor).page()
        (line,) = [entry for entry in page.entries if entry.kind == KIND]
        (total,) = [kind.count for kind in page.kinds if kind.id == KIND]
        assert total == 1
        return line, sum(child.count for child in line.children if child.kind == KIND)

    _record(world, "owner", "passed")
    _record(world, "signature", "risk", "Signature smudged.")
    _record(world, "totals", "conflict", "Totals differ.", evidence=(world.hidden,))
    _record(world, "marker", "unresolved", "Marker unreadable.")
    line, folded = checks(world.writer)
    assert line.title == "1 passed, 1 doesn't match, 1 worth a look, 1 not settled"
    assert line.detail == "Doesn't match: Totals agree · Worth a look: Signature present · Not settled: Printed marker"
    assert folded == 3

    # The checked root owns both readers' chronology; source readability is independent.
    auditor_line, auditor_folded = checks(world.auditor)
    assert (auditor_line.title, auditor_line.detail, auditor_folded) == (line.title, line.detail, folded)

    # A later round is the line; the earlier one folds under it. A round of one result reads as that result.
    with system_context(reason="tests.checklists.content"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Revised survey")
    _record(world, "owner", "passed", "Owner confirmed.")
    line, folded = checks(world.writer)
    assert (line.title, line.detail, folded) == ("Owner known: Passed", "Owner confirmed.", 4)
    _record(world, "totals", "passed")
    line, folded = checks(world.writer)
    assert (line.title, line.detail, folded) == ("2 passed", "", 5)


def test_the_timeline_is_a_chronology_of_each_readable_result(world: Any) -> None:
    """The chronology retains older results; the status rule selects only the newest."""

    _record(world, "owner", "passed", "Older green.", evidence=(world.report,))
    _record(world, "owner", "conflict", "Private conflict.", evidence=(world.hidden,))
    assert _statuses(_assess(world, world.auditor))["owner"] == "conflict"
    rows = list(ChecklistResultKind().queryset(world.inspection, world.auditor))
    assert [(row.key, row.status, row.detail) for row in rows] == [
        ("owner", "conflict", "Private conflict."), ("owner", "passed", "Older green."),
    ]
    assert not ChecklistResultKind().queryset(world.inspection, world.outsider).exists()


@pytest.mark.parametrize("path", ["instance", "queryset"])
def test_an_actor_deleting_evidence_deletes_the_results_it_supports(
    world: Any, path: str, django_capture_on_commit_callbacks: Any
) -> None:
    """The owner deletes the results; the actor needs no authority on them, and the record's timeline refreshes."""

    admin = create_platform_admin(f"evidence-admin-{path}")
    supported = _record(world, "owner", "passed", evidence=(world.report,))
    kept = _record(world, "totals", "conflict", "Other source.", evidence=(world.hidden,))
    groups: list[str] = []
    with (
        patch("angee.timeline.events.broadcast_group", side_effect=lambda group, payload: groups.append(group)),
        django_capture_on_commit_callbacks(execute=True),
        actor_context(admin),
    ):
        if path == "instance":
            Report.objects.get(pk=world.report.pk).delete()
        else:
            Report.objects.filter(pk=world.report.pk).delete()
    assert set(ChecklistResult._base_manager.values_list("pk", flat=True)) == {kept.pk}
    assert not ChecklistEvidence._base_manager.filter(result_id=supported.pk).exists()
    assert f"angee.timeline.checklistdemo.inspection.{world.inspection.sqid}" in groups


@pytest.mark.parametrize("path", ["instance", "queryset"])
def test_an_actor_deleting_a_checked_record_deletes_its_results_and_no_others(world: Any, path: str) -> None:
    admin = create_platform_admin(f"record-admin-{path}")
    _record(world, "owner", "passed", evidence=(world.report,))
    _record(world, "signature", "risk")
    with system_context(reason="tests.checklists.unrelated"):
        other = Inspection.objects.create(name="Gantry", notes="")
    _grant(other, "writer", world.writer)
    with actor_context(world.writer):
        untouched = other.checklist_record("owner", "passed", evidence=(world.report,))
    with actor_context(admin):
        if path == "instance":
            Inspection.objects.get(pk=world.inspection.pk).delete()
        else:
            Inspection.objects.filter(pk=world.inspection.pk).delete()
    assert set(ChecklistResult._base_manager.values_list("pk", flat=True)) == {untouched.pk}
    assert set(ChecklistEvidence._base_manager.values_list("result_id", flat=True)) == {untouched.pk}


def test_the_owner_deletes_one_records_results_or_those_one_record_supports(world: Any) -> None:
    """Each delete verb names its scope; neither takes an arbitrary selection, and neither needs an actor."""

    with system_context(reason="tests.checklists.delete_verbs"):
        other = Inspection.objects.create(name="Gantry", notes="")
    _grant(other, "writer", world.writer)
    _record(world, "owner", "passed", evidence=(world.report,))
    _record(world, "signature", "risk")
    with actor_context(world.writer):
        supported = other.checklist_record("owner", "passed", evidence=(world.report,))
        kept = other.checklist_record("totals", "conflict", evidence=(world.hidden,))
    assert ChecklistResult.objects.delete_for_record(world.inspection) == 2
    assert set(ChecklistResult._base_manager.values_list("pk", flat=True)) == {supported.pk, kept.pk}
    assert ChecklistResult.objects.delete_supported_by(world.report) == 1
    assert set(ChecklistResult._base_manager.values_list("pk", flat=True)) == {kept.pk}
    assert set(ChecklistEvidence._base_manager.values_list("result_id", flat=True)) == {kept.pk}
    with actor_context(world.outsider):
        # The verbs read no ambient reader: an actor who cannot read the results still deletes them.
        assert ChecklistResult.objects.delete_for_record(other) == 1
    assert not ChecklistResult._base_manager.exists()


def test_owner_delete_keeps_the_readers_scope_and_needs_an_actor(world: Any) -> None:
    """A receipt can be deleted only by an audited owner, even for an empty selection."""

    result = _record(world, "owner", "passed", evidence=(world.report,))
    with actor_context(world.outsider), pytest.raises(PermissionDenied):
        ChecklistResult.objects.filter(pk=result.pk).owner_delete()
    with pytest.raises(PermissionDenied):
        ChecklistResult.objects.filter(pk=result.pk).owner_delete()
    assert ChecklistResult._base_manager.filter(pk=result.pk).exists()
    assert ChecklistEvidence._base_manager.filter(result_id=result.pk).exists()


def test_a_deleted_results_event_reaches_its_records_readers_without_the_result(
    world: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    _record(world, "owner", "conflict", "Private finding.", evidence=(world.hidden,))
    with capture_broadcasts() as events, django_capture_on_commit_callbacks(execute=True):
        with system_context(reason="tests.checklists.delete_event"):
            Report.objects.filter(pk=world.hidden.pk).delete()
    [payload] = [event for event in events if event["model"] == "checklists.ChecklistResult"]
    assert payload["action"] == "delete"
    inspection = {"model": "checklistdemo.Inspection", "id": world.inspection.sqid}
    for actor, delivered in ((world.auditor, True), (world.outsider, False)):
        event = ChecklistResultChangeGate(ChecklistResult, to_subject_ref(actor)).filter(payload)
        if not delivered:
            assert event is None
            continue
        assert event is not None and event.id == "" and event.action == "delete"
        assert [{"model": ref.model, "id": ref.id} for ref in event.related_records] == [inspection]


def _override(permission: str, kind: str, expression: str) -> SchemaOverride:
    target = SchemaPermission.objects.get(definition__resource_type="checklists/result", name=permission)
    return SchemaOverride.objects.create(kind=kind, target=target, expression=expression, reason="tests.checklists")


@pytest.mark.parametrize(
    ("kind", "expression", "shown"),
    [
        pytest.param(SchemaOverride.KIND_TIGHTEN, "nil", {"writer": set(), "reader": set()}, id="tightened"),
        pytest.param(
            SchemaOverride.KIND_TIGHTEN,
            "parent__checklistdemo_inspection->manage",
            {"writer": {"owner", "signature"}, "reader": set()},
            id="restricted-to-root-managers",
        ),
        pytest.param(
            SchemaOverride.KIND_EXTEND,
            "parent__checklistdemo_inspection->read",
            {"writer": {"owner", "signature"}, "reader": {"owner", "signature"}},
            id="extended-record-read",
        ),
    ],
)
def test_statuses_show_what_the_effective_read_admits_under_an_override(
    world: Any,
    kind: str,
    expression: str,
    shown: dict[str, set[str]],
) -> None:
    """The rule checks each result's ``read`` and states no part of it itself, so an override is simply followed."""

    _record(world, "owner", "passed", evidence=(world.report,))
    _record(world, "signature", "risk", "Recorded without evidence.")
    readers = {"writer": world.writer, "reader": world.reader}

    def statuses() -> dict[str, set[str]]:
        return {
            name: {key for key, status in _statuses(_assess(world, actor)).items() if status != "not_checked"}
            for name, actor in readers.items()
        }

    assert statuses() == {"writer": {"owner", "signature"}, "reader": {"owner", "signature"}}
    override = _override("read", kind, expression)
    try:
        assert statuses() == shown
        for name, actor in readers.items():
            readable = ChecklistResult.objects.with_actor(actor).with_action("read").values_list("key", flat=True)
            assert set(readable) == shown[name], name
            _assert_parity(world, actor)
    finally:
        override.delete()
    assert statuses() == {"writer": {"owner", "signature"}, "reader": {"owner", "signature"}}


def test_a_recording_checks_its_evidence_before_it_takes_the_records_lock(
    world: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock may be wider than the record, so everything that only reads comes first."""

    made: list[str] = []
    for name in ("readable_records", "lock_subject_of"):
        original = getattr(checklist_managers, name)

        def noted(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any) -> Any:
            made.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(checklist_managers, name, noted)
    with actor_context(world.writer):
        token = world.inspection.checklist_revision()
        world.inspection.checklist_record("owner", "passed", evidence=(world.report,), revision=token)
    assert made == ["readable_records", "lock_subject_of"]


def test_a_closed_record_keeps_its_results_as_recorded(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A record decided on its checks keeps them after its token moves: history, not stale."""

    _record(world, "owner", "passed")
    with system_context(reason="tests.checklists.closed"):
        Inspection.objects.filter(pk=world.inspection.pk).update(name="Harbour crane, renamed")
    moved = {item.key: (item.status, item.stale) for item in _assess(world, world.writer).items}
    assert moved["owner"] == ("unresolved", True)

    monkeypatch.setattr(Inspection, "checklist_closed_expression", classmethod(
        lambda cls: models.ExpressionWrapper(models.Q(notes="Annual survey"), output_field=models.BooleanField()),
    ))
    closed = _assess(world, world.writer)
    assert closed.closed and not closed.stale
    assert {item.key: (item.status, item.stale) for item in closed.items}["owner"] == ("passed", False)
    _assert_parity(world, world.writer)


def test_edges_with_a_teardown_never_block_their_targets_deletion(db: None) -> None:
    del db
    assert not ChecklistEvidence.blocks_target_delete(Report)
    assert not ChecklistResult.blocks_target_delete(Inspection)


def test_deleting_evidence_costs_a_constant_per_supported_result(world: Any) -> None:
    """The edge index is read once per deletion, not once per edge of every collected result."""

    def deleting(results: int) -> list[str]:
        with system_context(reason="tests.checklists.delete_cost"):
            evidence = Report.objects.create(name=f"Survey {results}")
        _grant(evidence, "reader", world.writer)
        for key in ("owner", "signature", "totals")[:results]:
            _record(world, key, "passed", evidence=(evidence,))
        with system_context(reason="tests.checklists.delete_cost"), CaptureQueriesContext(connection) as captured:
            Report.objects.filter(pk=evidence.pk).delete()
        return [query["sql"] for query in captured]

    with system_context(reason="tests.checklists.delete_cost"):
        Report.objects.filter(pk=Report.objects.create(name="Warm").pk).delete()
    empty, single, multiple = deleting(0), deleting(1), deleting(3)
    none, one, three = len(empty), len(single), len(multiple)
    # This host also installs workflows: result and evidence deletion each check
    # for unfinished runs and audit that structural read (four more per result).
    assert one - none <= 25, (none, one, three)
    assert three - one <= 2 * 11, (none, one, three)
    # The schema/edge index must remain shared, irrespective of collection size.
    assert sum('FROM "rebac_schemageneration"' in sql for sql in single) == sum(
        'FROM "rebac_schemageneration"' in sql for sql in multiple
    )


@pytest.mark.parametrize("deleted", ["child", "parent"])
def test_deleting_a_multi_table_child_deletes_its_results_once(world: Any, deleted: str) -> None:
    """The child's deletion collects its canonical parent too; the teardown runs per instance and is idempotent."""

    admin = create_platform_admin(f"crane-admin-{deleted}")
    with system_context(reason="tests.checklists.child_delete"):
        crane = CraneInspection.objects.create(name="Tower crane", notes="")
    _grant(crane.inspection_ptr, "writer", world.writer)
    with actor_context(world.writer):
        crane.checklist_record("load", "risk", "Rated below the load.", evidence=(world.report,))
        crane.checklist_record("owner", "passed")
    kept = _record(world, "owner", "passed")
    with actor_context(admin):
        (CraneInspection if deleted == "child" else Inspection).objects.get(pk=crane.pk).delete()
    assert set(ChecklistResult._base_manager.values_list("pk", flat=True)) == {kept.pk}
    assert not ChecklistEvidence._base_manager.exists()


def test_assessing_one_record_reads_statuses_and_results_in_one_statement(world: Any) -> None:
    """A scalar payload shares one assessment and one admitted citation batch."""

    _record(world, "owner", "passed", "Owner confirmed.", evidence=(world.report,))
    _record(world, "signature", "risk", "Signature smudged.", evidence=(world.hidden,))
    _assess(world, world.auditor)
    with CaptureQueriesContext(connection) as captured:
        assessed = _assess(world, world.auditor)
    # One revision witness, one parent check, one assessment, one source batch; no structural-read audit.
    assert len(captured) <= 4
    assert sum('AS "_statuses"' in query["sql"] for query in captured) == 1
    assert sum('INSERT INTO "rebac_permissionauditevent"' in query["sql"] for query in captured) == 0
    items = {item.key: item for item in assessed.items}
    assert (items["owner"].status, items["owner"].detail) == ("passed", "Owner confirmed.")
    loaded = items["owner"].result
    assert loaded is not None
    stored = ChecklistResult._base_manager.get(pk=loaded.pk)
    assert [getattr(loaded, field.attname) for field in ChecklistResult._meta.concrete_fields] == [
        getattr(stored, field.attname) for field in ChecklistResult._meta.concrete_fields
    ]
    assert [(ref.model, ref.id) for ref in items["owner"].evidence] == [("checklistdemo.Report", world.report.sqid)]
    assert items["signature"].status == "risk" and items["signature"].result is not None
    assert items["signature"].evidence == ()


def test_a_stale_batch_cannot_replace_current_findings_or_lose_successful_siblings(world: Any) -> None:
    keys = world.inspection.checklist().keys
    with actor_context(world.writer):
        obsolete = world.inspection.checklist_revision()
    with system_context(reason="tests.checklists.batch.inputs"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Current inspection")
    with actor_context(world.writer):
        current = world.inspection.checklist_revision()
        assert current != obsolete
        results = world.inspection.checklist_record_batch(
            revision=current,
            results=[
                ChecklistFinding(key, "unresolved", "Evaluator unavailable") if key == "signature"
                else ChecklistFinding(key, "passed", evidence=[world.report])
                for key in keys
            ],
        )
        with pytest.raises(StaleChecklistRevision):
            world.inspection.checklist_record_batch(
                revision=obsolete, results=[ChecklistFinding(key, "risk") for key in keys],
            )
        with pytest.raises(ValidationError, match="exactly one"):
            world.inspection.checklist_record_batch(revision=current, results=[ChecklistFinding("owner", "risk")])
        with pytest.raises(ValidationError, match="outcome"):
            world.inspection.checklist_record_batch(
                revision=current,
                results=[ChecklistFinding(key, "not_checked" if key == keys[-1] else "risk") for key in keys],
            )
    assessment = _assert_parity(world, world.writer)
    assert assessment.complete and not assessment.stale
    assert [item.result.pk for item in assessment.items] == [result.pk for result in results]
    assert [(item.key, item.status) for item in assessment.items] == [
        (key, "unresolved" if key == "signature" else "passed") for key in keys
    ]


def test_explicit_supersession_needs_current_readable_replacement_findings(world: Any, monkeypatch) -> None:
    declaration = world.inspection.checklist()
    monkeypatch.setattr(
        Inspection, "checklist",
        classmethod(lambda cls: declaration.extend(supersessions={"retired": ("owner", "signature")})),
    )
    _record_retired(world, "retired", "risk")
    old = ChecklistResult._base_manager.get(key="retired")
    for key in declaration.keys:
        if key != "signature":
            _record(world, key, "passed")
    assert _assert_parity(world, world.writer).status == "risk"

    _record(world, "signature", "passed", evidence=(world.report,))
    visible = _assert_parity(world, world.writer)
    assert visible.status == "passed"
    assert "retired" not in [item.key for item in visible.items]
    reader = _assert_parity(world, world.reader)
    assert reader.status == "passed"
    assert "retired" not in [item.key for item in reader.items]

    with system_context(reason="tests.checklists.supersession.inputs"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Current inspection")
    stale = _assert_parity(world, world.writer)
    assert stale.status == "risk"
    assert any(item.result == old for item in stale.items)


def test_capturing_or_publishing_a_checklist_token_requires_evaluation_authority(world: Any) -> None:
    with actor_context(world.outsider):
        with pytest.raises(PermissionDenied):
            world.inspection.checklist_revision()
    with actor_context(world.reader):
        assert world.inspection.checklist_revision()
        with pytest.raises(PermissionDenied):
            world.inspection.checklist_record_batch(revision=None, results=())


def test_a_model_without_an_item_rule_refuses_to_evaluate(world: Any) -> None:
    with pytest.raises(NotImplementedError, match="checklist_finding"):
        world.inspection.checklist_finding("owner", actor=world.writer)


def test_recording_against_a_token_refuses_once_the_record_has_moved(world: Any) -> None:
    with actor_context(world.writer):
        token = world.inspection.checklist_revision()
        current = world.inspection.checklist_record("owner", "passed", "Owner on file.", revision=token)
    assert current.revision == token
    with system_context(reason="tests.checklists.revision.inputs"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Revised survey")
    with actor_context(world.writer), pytest.raises(StaleChecklistRevision):
        world.inspection.checklist_record("totals", "passed", "Totals agree.", revision=token)
    assert list(ChecklistResult._base_manager.values_list("key", flat=True)) == ["owner"]


@pytest.fixture
def completions() -> Any:
    """Receive ``checklist_completed`` for inspections, as a subscriber does."""

    received: list[dict[str, Any]] = []

    def receive(sender: Any, **facts: Any) -> None:
        received.append({"sender": sender, **{name: facts[name] for name in ("model_label", "object_id", "revision")}})

    checklist_completed.connect(receive, sender=Inspection)
    try:
        yield received
    finally:
        checklist_completed.disconnect(receive, sender=Inspection)


def _record_current(world: Any, *keys: str, status: str = "passed") -> str:
    """Record the named items against the inspection's current token, as its writer."""

    with actor_context(world.writer):
        token = world.inspection.checklist_revision()
        for key in keys:
            world.inspection.checklist_record(key, status, revision=token)
    return cast(str, token)


def _revise(world: Any, notes: str) -> None:
    with system_context(reason="tests.checklists.completion.inputs"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes=notes)


def test_completion_is_announced_after_commit_once_every_item_has_a_current_result(
    world: Any, completions: list[dict[str, Any]], django_capture_on_commit_callbacks: Any,
) -> None:
    *first, last = world.inspection.checklist().keys
    with django_capture_on_commit_callbacks(execute=True):
        token = _record_current(world, *first)
    assert completions == []
    with django_capture_on_commit_callbacks(execute=True):
        _record_current(world, last, status="risk")
        assert completions == []
    assert completions == [
        {
            "sender": Inspection, "model_label": Inspection._meta.label,
            "object_id": world.inspection.pk, "revision": token,
        },
    ]


def test_a_record_back_at_earlier_content_is_complete_only_when_its_latest_results_are(
    world: Any, completions: list[dict[str, Any]], django_capture_on_commit_callbacks: Any,
) -> None:
    keys = world.inspection.checklist().keys
    with django_capture_on_commit_callbacks(execute=True):
        first = _record_current(world, *keys)
        _revise(world, "Second survey")
        _record_current(world, "owner")
        _revise(world, "Annual survey")
    assert [fact["revision"] for fact in completions] == [first]
    with django_capture_on_commit_callbacks(execute=True):
        assert ChecklistResult.objects.announce_completion(world.inspection) is False
    assert len(completions) == 1
    with django_capture_on_commit_callbacks(execute=True):
        assert _record_current(world, "owner") == first
    assert [fact["revision"] for fact in completions] == [first, first]


def test_every_recording_path_announces_and_a_lost_announcement_can_be_repeated(
    world: Any, completions: list[dict[str, Any]], django_capture_on_commit_callbacks: Any,
) -> None:
    keys = world.inspection.checklist().keys
    with django_capture_on_commit_callbacks(execute=True), actor_context(world.writer):
        world.inspection.checklist_record_batch(
            revision=world.inspection.checklist_revision(), results=[ChecklistFinding(key, "passed") for key in keys],
        )
    assert len(completions) == 1
    with django_capture_on_commit_callbacks(execute=True):
        assert ChecklistResult.objects.announce_completion(world.inspection) is True
    assert len(completions) == 2
    with django_capture_on_commit_callbacks(execute=True):
        _record(world, "owner", "risk")
    assert len(completions) == 3


def test_completion_is_not_tested_when_nothing_listens(world: Any) -> None:
    _record_current(world, *world.inspection.checklist().keys)
    with CaptureQueriesContext(connection) as queries:
        assert ChecklistResult.objects.announce_completion(world.inspection) is False
    assert len(queries) == 0


# Stored checklist states: a model that keeps its state reads it in lists, filters, counts and its node.


@pytest.fixture
def kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inspections keep their checklist state, as a model whose refresh reaches every token change does."""

    monkeypatch.setattr(Inspection, "checklist_state_kept", True)


STATE_FIELDS = ("status", "categories", "items", "stale", "closed", "revision", "complete", "next_blocking", "digest")


def _states(model: Any = Inspection) -> dict[Any, dict[str, Any]]:
    rows = ChecklistState._base_manager.filter(checklist_type=ContentType.objects.get_for_model(model))
    return {row["parent_object_id"]: {name: row[name] for name in STATE_FIELDS} for row in rows.values(
        "parent_object_id", *STATE_FIELDS,
    )}


def _refresh_states() -> None:
    for model in ChecklistState.objects.kept_models():
        ChecklistState.objects.refresh(model._base_manager.all())


def _rule(world: Any, actor: Any) -> dict[str, Any]:
    """The statuses the rule itself reads now, bypassing any stored state."""

    rows = Inspection.objects.with_actor(actor).filter(pk=world.inspection.pk)
    expressions = {
        "status": ChecklistStatuses.for_rows(rows, "status"),
        "next_blocking": ChecklistStatuses.for_rows(rows, "next_blocking"),
        **{key: ChecklistStatuses.for_rows(rows, ("category", key)) for key in CATEGORIES if key != "archive"},
    }
    return rows.annotate(**expressions).values(*expressions).get()


def _stored(world: Any, actor: Any) -> dict[str, Any]:
    rows = Inspection.objects.with_actor(actor).filter(pk=world.inspection.pk)
    expressions = {
        "status": checklist_status(rows),
        "next_blocking": checklist_next_blocking(rows),
        **{key: checklist_category_status(rows, category=key) for key in CATEGORIES if key != "archive"},
    }
    return rows.annotate(**expressions).values(*expressions).get()


def test_recording_keeps_the_state_the_rule_reads_in_its_transaction(world: Any, kept: None) -> None:
    assert _states() == {}
    _record(world, "owner", "passed", evidence=(world.report,))
    _record(world, "totals", "risk", "Rounding differs.")
    with actor_context(world.writer):
        token = world.inspection.checklist_revision()
    assert _states() == {world.inspection.pk: {
        "status": "risk",
        "categories": {"identity": "not_checked", "content": "risk", "archive": "not_applicable"},
        "items": {"owner": "passed", "signature": "not_checked", "totals": "risk", "marker": "not_checked"},
        "stale": {"owner": False, "signature": False, "totals": False, "marker": False},
        "closed": False, "revision": token, "complete": False, "next_blocking": "totals",
        "digest": Inspection.checklist().digest,
    }}
    assert _stored(world, world.writer) == _rule(world, world.writer)
    assert _states()[world.inspection.pk]["complete"] == _completed(world) is False
    _assert_parity(world, world.writer)
    with actor_context(world.writer):
        world.inspection.checklist_record_batch(
            revision=token, results=[ChecklistFinding(key, "passed") for key in Inspection.checklist().keys],
        )
    state = _states()[world.inspection.pk]
    assert (state["status"], state["complete"], state["next_blocking"]) == ("passed", True, None)
    assert _stored(world, world.writer) == _rule(world, world.writer)
    assert state["complete"] == _completed(world)


def _completed(world: Any) -> bool:
    """Whether the completion test at the current token says the inspection's checklist is complete."""

    rows = Inspection._base_manager.filter(pk=world.inspection.pk)
    with system_context(reason="tests.checklists.completed"):
        return bool(rows.annotate(done=checklist_completion(rows)).values_list("done", flat=True).get()["complete"])


def test_lists_filters_and_counts_read_the_state_without_the_token(world: Any, kept: None) -> None:
    with system_context(reason="tests.checklists.kept"):
        unchecked = Inspection.objects.create(name="Gantry", notes="")
    _grant(unchecked, "reader", world.writer)
    _record(world, "owner", "conflict")
    rows = Inspection.objects.with_actor(world.writer)
    ChecklistResult.objects.counts(rows)
    with CaptureQueriesContext(connection) as captured:
        summary, attention = ChecklistResult.objects.counts(rows)
        blocked = dict(rows.annotate(blocked=checklist_next_blocking(rows)).values_list("name", "blocked"))
        statuses = dict(rows.annotate(status=checklist_status(rows)).values_list("name", "status"))
    # A record with no results has no state and reads as nothing recorded.
    assert summary == [("conflict", 1), ("not_checked", 1)]
    assert ("identity", "Identity", "conflict", 1) in attention
    assert blocked == {"Harbour crane": "owner", "Gantry": "owner"}
    assert statuses == {"Harbour crane": "conflict", "Gantry": "not_checked"}
    assert not any("SHA256" in query["sql"].upper() for query in captured)
    assert not any("checklist_input" in query["sql"] for query in captured)


def test_a_token_change_reaches_the_state_through_its_refresh(world: Any, kept: None) -> None:
    for key in ("owner", "signature", "totals", "marker"):
        _record(world, key, "passed")
    with system_context(reason="tests.checklists.content"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Revised survey")
    # Lists lag until the refresh; the record's own assessment reads the rule at the current token.
    assert _stored(world, world.writer)["status"] == "passed"
    assert _assess(world, world.writer).status == "unresolved"
    with CaptureQueriesContext(connection) as captured:
        completions = ChecklistState.objects.refresh(Inspection._base_manager.all())
    with actor_context(world.writer):
        token = world.inspection.checklist_revision()
    assert {pk: (record.revision, record.complete) for pk, record in completions.items()} == {
        world.inspection.pk: (token, False),
    }
    # The token is computed once, by the selection; the moved state is assessed at it.
    assert sum("SHA256" in query["sql"].upper() for query in captured) == 1
    assert _stored(world, world.writer) == _rule(world, world.writer)
    assert _assert_parity(world, world.writer).stale
    # A refresh with nothing moved writes nothing.
    with CaptureQueriesContext(connection) as again:
        ChecklistState.objects.refresh(Inspection._base_manager.all())
    assert not any(query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for query in again
                   if "checklists_checkliststate" in query["sql"])


def test_the_node_projection_reads_the_state_and_the_assessment_reads_the_rule(world: Any, kept: None) -> None:
    _record(world, "owner", "passed", "Owner confirmed.", evidence=(world.report,))
    _record(world, "signature", "risk", "Signature smudged.")
    with system_context(reason="tests.checklists.content"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Revised survey")
    schema = _schema()
    read = measure_graphql_document(schema, _DOCUMENT, {}, actor=world.auditor)
    [row] = read.data["inspections"]
    items = {item["key"]: item for item in row["checklist"]["items"]}
    # The page shows what was assessed before the change its refresh has not reached.
    assert (row["checklist"]["status"], items["owner"]["status"], items["owner"]["stale"]) == ("risk", "passed", False)
    assert items["owner"]["evidence"] == [{"model": "checklistdemo.Report", "id": world.report.sqid,
                                           "label": str(world.report)}]
    assert {item.key: item.status for item in _assess(world, world.auditor).items}["owner"] == "unresolved"
    # No token is read: the page's statement reads the state beside the latest results.
    assert not any("SHA256" in sql.upper() or "checklist_input" in sql for sql in read.sql)
    _refresh_states()
    [row] = measure_graphql_document(schema, _DOCUMENT, {}, actor=world.auditor).data["inspections"]
    assessed = _assess(world, world.auditor)
    assert row["checklist"]["status"] == assessed.status
    assert {item["key"]: (item["status"], item["stale"], item["detail"]) for item in row["checklist"]["items"]} == {
        item.key: (item.status, item.stale, item.detail) for item in assessed.items
    }


def test_a_stricter_result_policy_reads_the_rule_not_the_state(world: Any, kept: None) -> None:
    _record(world, "owner", "passed")
    _record(world, "signature", "risk")
    override = _override("read", SchemaOverride.KIND_TIGHTEN, "parent__checklistdemo_inspection->manage")
    try:
        assert _stored(world, world.reader) == _rule(world, world.reader)
        assert _stored(world, world.reader)["status"] == "not_checked"
        assert _stored(world, world.writer)["status"] == "risk"
        _assert_parity(world, world.reader)
    finally:
        override.delete()
    assert _stored(world, world.reader)["status"] == "risk"


def test_deleting_evidence_assesses_the_state_again_and_deleting_the_record_forgets_it(
    world: Any, kept: None,
) -> None:
    _record(world, "owner", "passed", evidence=(world.report,))
    _record(world, "signature", "risk", evidence=(world.hidden,))
    with system_context(reason="tests.checklists.delete_evidence"):
        Report.objects.filter(pk=world.hidden.pk).delete()
    assert _states()[world.inspection.pk]["items"]["signature"] == "not_checked"
    assert _stored(world, world.writer) == _rule(world, world.writer)
    with system_context(reason="tests.checklists.delete_evidence"):
        Report.objects.filter(pk=world.report.pk).delete()
    # No result is left, so no state: the record reads as nothing recorded.
    assert _states() == {}
    assert _stored(world, world.writer) == _rule(world, world.writer)
    _record(world, "owner", "passed")
    with system_context(reason="tests.checklists.delete_record"):
        Inspection.objects.filter(pk=world.inspection.pk).delete()
    assert not ChecklistState._base_manager.exists()


def test_a_declaration_change_assesses_the_states_under_it_again(
    world: Any, kept: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("owner", "signature", "totals", "marker"):
        _record(world, key, "passed")
    declared = Inspection.checklist()
    added = declared.extend(items=(ChecklistItem("seal", "Seal intact", category="archive", blocking=True),))
    monkeypatch.setattr(Inspection, "checklist", classmethod(lambda cls: added))
    assert _states()[world.inspection.pk]["digest"] == declared.digest != added.digest
    _refresh_states()
    state = _states()[world.inspection.pk]
    assert (state["digest"], state["status"], state["next_blocking"]) == (added.digest, "unresolved", "seal")
    assert state["categories"]["archive"] == "not_checked"
    assert _stored(world, world.writer) == _rule(world, world.writer)
    # A retired item that needed attention still counts, until it is superseded.
    _record(world, "seal", "conflict")
    retired = Checklist(categories=declared.categories, items=declared.items)
    monkeypatch.setattr(Inspection, "checklist", classmethod(lambda cls: retired))
    assert ChecklistState.objects.rebuild().written == 1
    assert _states()[world.inspection.pk]["status"] == "conflict"
    assert _stored(world, world.writer) == _rule(world, world.writer)


def test_the_rebuild_reproduces_every_state_from_the_results(world: Any, kept: None) -> None:
    with system_context(reason="tests.checklists.rebuild"):
        crane = CraneInspection.objects.create(name="Tower crane", notes="")
        gantry = Inspection.objects.create(name="Gantry", notes="")
    _grant(crane.inspection_ptr, "writer", world.writer)
    _grant(gantry, "writer", world.writer)
    _record(world, "owner", "passed", evidence=(world.report,))
    _record(world, "totals", "risk")
    with actor_context(world.writer):
        crane.checklist_record("load", "risk", "Rated below the load.")
        crane.checklist_record("owner", "passed")
        gantry.checklist_record("owner", "unresolved")
    # The crane's row keeps its own checklist's state beside its parent's.
    assert set(_states()) == {world.inspection.pk, crane.pk, gantry.pk}
    assert set(_states(CraneInspection)) == {crane.pk}
    # Read as an inspection, the crane's load is a retired key whose risk still counts.
    assert _states(CraneInspection)[crane.pk]["items"]["load"] == "risk"
    assert (_states()[crane.pk]["status"], "load" in _states()[crane.pk]["items"]) == ("risk", False)
    rows = CraneInspection.objects.with_actor(world.writer)
    assert rows.annotate(status=checklist_status(rows)).values_list("status", flat=True).get() == "risk"
    recorded = (_states(), _states(CraneInspection))
    call_command("checklist_states", "--check")

    ChecklistState._base_manager.all().delete()
    call_command("checklist_states")
    assert (_states(), _states(CraneInspection)) == recorded
    call_command("checklist_states", "--check")

    ChecklistState._base_manager.filter(parent_object_id=gantry.pk).update(status="passed")
    with pytest.raises(CommandError, match="1 stored checklist state"):
        call_command("checklist_states", "--check")
    call_command("checklist_states")
    assert _states()[gantry.pk]["status"] == "passed", "only the states behind are assessed by default"
    call_command("checklist_states", "--all")
    assert (_states(), _states(CraneInspection)) == recorded
    assert ChecklistState.objects.rebuild().written == 0


def test_a_closed_records_state_reads_its_results_as_recorded_whatever_its_token(
    world: Any, kept: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("owner", "signature", "totals", "marker"):
        _record(world, key, "passed")
    monkeypatch.setattr(Inspection, "checklist_closed_expression", classmethod(
        lambda cls: models.ExpressionWrapper(models.Q(state="closed"), output_field=models.BooleanField()),
    ))
    with system_context(reason="tests.checklists.closed"):
        Inspection.objects.filter(pk=world.inspection.pk).update(state="closed", notes="Revised survey")
    _refresh_states()
    state = _states()[world.inspection.pk]
    assert (state["closed"], state["status"], state["complete"]) == (True, "passed", True)
    assert _stored(world, world.writer) == _rule(world, world.writer)
    with system_context(reason="tests.checklists.closed"):
        Inspection.objects.filter(pk=world.inspection.pk).update(notes="Revised again")
    with CaptureQueriesContext(connection) as captured:
        _refresh_states()
    assert not any("checklists_checkliststate" in query["sql"] and query["sql"].lstrip().upper().startswith(
        ("INSERT", "UPDATE", "DELETE")) for query in captured)
    call_command("checklist_states", "--check")
    assert _assert_parity(world, world.writer).closed


def _processed(plan: Any) -> float:
    """The tuples a plan's nodes produced, over all their loops, from ``EXPLAIN (ANALYZE, FORMAT JSON)``."""

    return plan["Actual Rows"] * plan["Actual Loops"] + sum(_processed(child) for child in plan.get("Plans", ()))


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Counts the tuples PostgreSQL's executed plan processed.")
@pytest.mark.parametrize("keeps", [False, True], ids=["by-rule", "stored"])
def test_a_page_reads_each_records_results_in_time_linear_in_their_number(
    world: Any, monkeypatch: pytest.MonkeyPatch, keeps: bool,
) -> None:
    """The latest result per item, and per retired key, costs a probe per result, never a pass per result row."""

    monkeypatch.setattr(Inspection, "checklist_state_kept", keeps)
    declared = Inspection.checklist()
    retiring = declared.extend(items=(ChecklistItem("seal", "Seal intact"), ChecklistItem("plate", "Plate fixed")))
    records = [world.inspection]
    with system_context(reason="tests.checklists.linear"):
        records += [Inspection.objects.create(name=f"Crane {index}", notes="") for index in range(2)]

    def record_rounds(rounds: int) -> None:
        monkeypatch.setattr(Inspection, "checklist", classmethod(lambda cls: retiring))
        with system_context(reason="tests.checklists.linear"):
            for record in records:
                for round_ in range(rounds):
                    for key in retiring.keys:
                        record.checklist_record(key, "risk" if round_ % 2 else "passed")
        monkeypatch.setattr(Inspection, "checklist", classmethod(lambda cls: declared))

    def processed() -> float:
        with system_context(reason="tests.checklists.linear"), CaptureQueriesContext(connection) as captured:
            ChecklistResult.objects.assess_page(Inspection, [record.pk for record in records])
        (statement,) = (query["sql"] for query in captured if '"_latest"' in query["sql"])
        with connection.cursor() as cursor:
            cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}")
            [[explained]] = cursor.fetchall()
        return _processed((json.loads(explained) if isinstance(explained, str) else explained)[0]["Plan"])

    record_rounds(8)
    fewer = processed()
    record_rounds(8)
    more = processed()
    # Twice the results: about twice the work. A pass per result row would make it about four times.
    assert more / fewer < 2.6, (fewer, more)


# Review fixes: one insert path, bounded batches, the rule's version.


def test_a_result_is_inserted_only_by_its_recorder(world: Any) -> None:
    """Every result reaches its record's stored state, so no insert goes around the recorder."""

    fields = {"key": "owner", "status": "passed", "detail": "", "revision": "",
              **generic_target(world.inspection).lookups(ChecklistResult, "parent")}
    for reason in ("checklists.record", "fixtures.load"):
        with system_context(reason=reason), pytest.raises(PermissionDenied, match="recorder"):
            ChecklistResult.objects.create(**fields)
        with system_context(reason=reason), pytest.raises(PermissionDenied, match="recorder"):
            ChecklistResult.objects.bulk_create([ChecklistResult(**fields)])
    assert not ChecklistResult._base_manager.exists()
    _record(world, "owner", "passed")
    assert ChecklistResult._base_manager.count() == 1


def test_a_new_status_rule_version_assesses_every_state_again(
    world: Any, kept: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record(world, "owner", "passed")
    before = Inspection.checklist().digest
    assert ChecklistState.objects.rebuild().written == 0
    monkeypatch.setattr(checklist_contracts, "CHECKLIST_RULE_VERSION", checklist_contracts.CHECKLIST_RULE_VERSION + 1)
    assert Inspection.checklist().digest != before
    assert ChecklistState.objects.rebuild().written == 1
    assert _states()[world.inspection.pk]["digest"] == Inspection.checklist().digest


def test_a_refresh_assesses_moved_states_in_bounded_batches_that_commit_on_their_own(
    world: Any, kept: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checklist_managers, "REBUILD_BATCH", 2)
    with system_context(reason="tests.checklists.batches"):
        records = [world.inspection, *(Inspection.objects.create(name=f"Crane {index}") for index in range(4))]
        for record in records:
            record.checklist_record("owner", "passed")

    def move(notes: str) -> None:
        with system_context(reason="tests.checklists.batches"):
            Inspection.objects.filter(pk__in=[record.pk for record in records]).update(notes=notes)

    move("Revised survey")
    with CaptureQueriesContext(connection) as captured:
        ChecklistState.objects.refresh(Inspection._base_manager.all())
    # Five moved states, two to a batch: three assessments, each of its own batch's records only.
    assessments = [query["sql"] for query in captured if 'AS "_statuses"' in query["sql"]]
    assert len(assessments) == 3
    assert {state["items"]["owner"] for state in _states().values()} == {"unresolved"}

    # Out of time, a refresh still assesses one batch, and that batch stays assessed.
    move("Revised again")
    refreshed = ChecklistState.objects.refresh(Inspection._base_manager.all(), until=monotonic() - 1)
    with system_context(reason="tests.checklists.batches"):
        tokens = dict(Inspection._base_manager.annotate(
            token=Inspection.checklist_revision_expression(),
        ).values_list("pk", "token"))
    assert len([pk for pk, state in _states().items() if state["revision"] == tokens[pk]]) == 2
    # Every record is answered: its current token, and incomplete where its state was not reached.
    assert {pk: record.revision for pk, record in refreshed.items()} == tokens


def test_the_latest_result_probe_and_the_latest_order_agree_on_a_tie(
    world: Any, kept: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two results stamped at the same instant: the larger key is the latest, to the probe and the ranking alike."""

    instant = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: instant)
    _record(world, "owner", "passed", "First at this instant.")
    _record(world, "owner", "risk", "Second at this instant.")
    earlier, later = ChecklistResult._base_manager.filter(key="owner").order_by("pk")
    assert earlier.created_at == later.created_at
    # The ranking by LATEST_ORDER, the probe behind a page's latest results, and the rule's own item read.
    assert ChecklistResult.objects.latest_results(world.inspection)["owner"].pk == later.pk
    [assessed] = ChecklistResult.objects.assess_page(Inspection, [world.inspection.pk], actor=world.writer).values()
    assert {item.key: item.result.pk for item in assessed.items if item.result is not None} == {"owner": later.pk}
    assert _states()[world.inspection.pk]["items"]["owner"] == "risk"


def test_unscoped_rows_read_under_a_reader_read_the_rule(world: Any, kept: None) -> None:
    """The state shows beside a row the reader's scope admitted; rows read around that scope read the rule."""

    _record(world, "owner", "risk")
    rows = Inspection._base_manager.filter(pk=world.inspection.pk)
    with actor_context(world.outsider):
        status = rows.annotate(status=checklist_status(rows)).values_list("status", flat=True).get()
    # The outsider may read no result, so the rule shows nothing recorded; the state would have said risk.
    assert (status, _states()[world.inspection.pk]["status"]) == ("not_checked", "risk")
    scoped = Inspection.objects.with_actor(world.writer).filter(pk=world.inspection.pk)
    assert scoped.annotate(status=checklist_status(scoped)).values_list("status", flat=True).get() == "risk"


def test_a_refresh_publishes_the_records_whose_shown_state_changed(
    world: Any, kept: None, django_capture_on_commit_callbacks: Any,
) -> None:
    for key in ("owner", "signature", "totals", "marker"):
        _record(world, key, "passed")
    published: list[tuple[str, str, str]] = []

    def receive(sender: Any, *, payload: Any, **kwargs: Any) -> None:
        del sender, kwargs
        published.append((payload.model, payload.id, payload.action))

    change_published.connect(receive, sender=Inspection, weak=False, dispatch_uid="tests.checklists.state_published")
    try:
        with system_context(reason="tests.checklists.content"):
            Inspection.objects.filter(pk=world.inspection.pk).update(notes="Revised survey")
        published.clear()
        with django_capture_on_commit_callbacks(execute=True):
            ChecklistState.objects.refresh(Inspection._base_manager.all())
        # The passes turned unresolved: the record's readers are told; a refresh that moves nothing tells nobody.
        assert published == [("checklistdemo.Inspection", world.inspection.sqid, "update")]
        with django_capture_on_commit_callbacks(execute=True):
            ChecklistState.objects.refresh(Inspection._base_manager.all())
        assert len(published) == 1
    finally:
        change_published.disconnect(sender=Inspection, dispatch_uid="tests.checklists.state_published")


# A selection: which items run, outside the content token. Marks are results; a gate reads what is recorded.


@pytest.fixture
def selecting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inspections switch their owner check off while their lifecycle ``state`` is ``quiet``: configuration."""

    monkeypatch.setattr(Inspection, "checklist_selection_expression", classmethod(
        lambda cls: JSONObject(state=models.F("state")),
    ))
    monkeypatch.setattr(Inspection, "checklist_switched_off", classmethod(
        lambda cls, selection: {"owner": ("not_set_up",)} if selection["state"] == "quiet" else {},
    ))


def _switch(world: Any, state: str, inspection: Any = None) -> None:
    with system_context(reason="tests.checklists.selection"):
        Inspection.objects.filter(pk=(inspection or world.inspection).pk).update(state=state)


def _latest(world: Any, key: str) -> Any:
    return ChecklistResult._base_manager.filter(
        parent_object_id=world.inspection.pk, key=key,
    ).order_by("-created_at", "-id").first()


def _token(world: Any) -> str:
    with actor_context(world.writer):
        return cast(str, world.inspection.checklist_revision())


def _select(world: Any) -> dict[str, list[str]]:
    return ChecklistResult.objects.select(world.inspection, revision=_token(world))


def _refreshed(world: Any) -> Any:
    return ChecklistState.objects.refresh(Inspection._base_manager.all())[world.inspection.pk]


def test_every_checklist_declares_the_marks_codes_and_no_donor_declares_them_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checklist = Inspection.checklist()
    assert {"switched_off", "switched_on"} <= set(checklist.item_codes("owner"))
    assert checklist.code_meaning("owner", "switched_on") == checklist_contracts.MARK_CODES["switched_on"]
    assert checklist.problems() == []
    assert checklist.extend(codes={None: ("switched_off",)}).problems() == [
        "code 'switched_off' is reserved for the selection's marks, which ChecklistMixin declares",
    ]
    assert checklist.extend(codes={"owner": ("switched_on",)}).problems() == [
        "code 'switched_on' is reserved for the selection's marks, which ChecklistMixin declares",
    ]
    # A selecting model whose checklist did not extend ChecklistMixin's lost the marks' codes.
    monkeypatch.setattr(Inspection, "checklist_selection_expression", classmethod(
        lambda cls: Value({}, output_field=models.JSONField()),
    ))
    monkeypatch.setattr(Inspection, "checklist", classmethod(lambda cls: Checklist().extend(
        categories=checklist.categories, items=checklist.items,
    )))
    assert [error.id for error in _checklist_errors(ChecklistResult.check(), Inspection)] == ["checklists.E006"]


def test_a_finding_may_not_carry_a_marks_code(world: Any) -> None:
    for code in ("switched_off", "switched_on"):
        with pytest.raises(ValidationError, match="Only the selection's marks carry"):
            _record(world, "signature", "passed", codes=(code,))


def test_a_selection_marks_an_item_and_restores_its_result_without_moving_the_token(
    world: Any, selecting: None, kept: None,
) -> None:
    _record(world, "owner", "passed", "Owner confirmed.", evidence=(world.report,))
    token = _token(world)
    _switch(world, "quiet")
    assert world.inspection.checklist_switched_off_items() == {"owner": ["switched_off", "not_set_up"]}
    # The state learns the selection from its refresh, as it learns a token, and names what is not applied.
    refreshed = _refreshed(world)
    assert (refreshed.revision, refreshed.unapplied, refreshed.complete) == (token, {"owner": "off"}, False)

    # Marking evaluates nothing: the checklist owner records it as configuration, with no actor.
    assert _select(world) == {"owner": ["switched_off", "not_set_up"]}
    mark = _latest(world, "owner")
    assert (mark.status, mark.codes, mark.revision, mark.is_mark) == (
        "not_applicable", ["switched_off", "not_set_up"], token, True,
    )
    assert mark.detail == checklist_contracts.MARK_CODES["switched_off"]
    assert not ChecklistEvidence._base_manager.filter(result=mark).exists()
    assert _token(world) == token
    state = ChecklistState._base_manager.get(parent_object_id=world.inspection.pk)
    assert (state.items["owner"], state.marks, state.unapplied) == (
        "not_applicable", {"owner": ["switched_off", "not_set_up"]}, {},
    )
    # Applying it again appends nothing, and a switched-off item takes only its mark.
    _select(world)
    assert ChecklistResult._base_manager.filter(parent_object_id=world.inspection.pk, key="owner").count() == 2
    with pytest.raises(SwitchedOffChecklistItem):
        _record(world, "owner", "passed")

    _switch(world, "open")
    assert _refreshed(world).unapplied == {"owner": "on"}
    assert _select(world) == {}
    restored = _latest(world, "owner")
    assert (restored.status, restored.detail, restored.codes, restored.revision, restored.is_mark) == (
        "passed", "Owner confirmed.", [], token, False,
    )
    original = ChecklistResult._base_manager.filter(parent_object_id=world.inspection.pk, key="owner").earliest("id")
    assert restored.restored_from_id == original.pk
    assert [link.record for link in ChecklistEvidence._base_manager.filter(result=restored)] == [world.report]
    assert ChecklistState._base_manager.get(parent_object_id=world.inspection.pk).unapplied == {}
    # Restored again, it still names the check's own result.
    _switch(world, "quiet")
    _select(world)
    _switch(world, "open")
    _select(world)
    again = _latest(world, "owner")
    assert (again.pk, again.status, again.restored_from_id) != (restored.pk, "passed", None)
    assert (again.status, again.restored_from_id) == ("passed", original.pk)
    assert [link.record for link in ChecklistEvidence._base_manager.filter(result=again)] == [world.report]


def test_a_selection_rule_that_changes_with_its_value_fixed_moves_the_state(
    world: Any, selecting: None, kept: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record(world, "owner", "passed")
    assert _refreshed(world).unapplied == {}
    # The value is the same; the rule now switches the owner check off whatever the state says.
    monkeypatch.setattr(Inspection, "checklist_switched_off", classmethod(lambda cls, selection: {"owner": ()}))
    assert _refreshed(world).unapplied == {"owner": "off"}


def test_a_mark_is_stale_at_new_content_and_an_item_switched_on_unchecked_waits_on_its_mark(
    world: Any, selecting: None, kept: None, completions: list[dict[str, Any]],
    django_capture_on_commit_callbacks: Any,
) -> None:
    _record(world, "owner", "passed")
    _switch(world, "quiet")
    _select(world)
    _revise(world, "Revised survey")
    # The mark is a result at its token: content that moved leaves it stale until it is marked again.
    refreshed = _refreshed(world)
    assert not refreshed.complete and refreshed.unapplied == {"owner": "off"}
    _select(world)
    assert (_latest(world, "owner").revision, _latest(world, "owner").codes[0]) == (_token(world), "switched_off")

    # Every other item checked at the new content: the checklist completes with the owner's mark.
    with django_capture_on_commit_callbacks(execute=True):
        _record_current(world, "signature", "totals", "marker")
    assert len(completions) == 1

    # Switched on at content it was never checked at: nothing to restore, so its switched_on mark, still not
    # applicable, says it waits for its check. Gates still pass; completion is not announced again.
    _switch(world, "open")
    with django_capture_on_commit_callbacks(execute=True):
        _select(world)
    switched_on = _latest(world, "owner")
    assert (switched_on.status, switched_on.codes, switched_on.detail) == (
        "not_applicable", ["switched_on"], checklist_contracts.MARK_CODES["switched_on"],
    )
    assert len(completions) == 1
    # Decided: a check switched on does not hold what the checklist gates. The status rule, its completion and
    # the assessment read the mark as recorded and pass while the check waits for a run slot; the announcement,
    # the stored state and ``completed``, for a gate that should wait, need the item's check.
    assert _assess(world, world.writer).status == "passed"
    rows = Inspection._base_manager.filter(pk=world.inspection.pk)
    with system_context(reason="tests.checklists.completion"):
        assert rows.annotate(done=checklist_completion(rows)).values_list("done", flat=True).get()["complete"]
    assert not ChecklistResult.objects.completed(world.inspection)
    state = ChecklistState._base_manager.get(parent_object_id=world.inspection.pk)
    assert (state.complete, state.unapplied) == (False, {"owner": "check"})
    assert ChecklistState.objects.incomplete(Inspection._base_manager.all()) == [world.inspection.pk]
    # Only its check settles a standing switched_on mark at the token: select has nothing to record, so a caller
    # asking takes no lock for it.
    assert ChecklistResult.objects.unapplied(world.inspection, revision=_token(world)) == ({}, {})
    # Its check records, and only then is the checklist complete again.
    _select(world)
    assert _latest(world, "owner").codes == ["switched_on"]
    with django_capture_on_commit_callbacks(execute=True):
        _record_current(world, "owner")
    assert len(completions) == 2
    assert ChecklistResult.objects.completed(world.inspection)


def test_select_leaves_a_record_that_moved_or_closed_since_its_caller_read_it(
    world: Any, selecting: None, kept: None, completions: list[dict[str, Any]],
    django_capture_on_commit_callbacks: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = Inspection.checklist().keys
    with django_capture_on_commit_callbacks(execute=True):
        settled = _record_current(world, *keys)
    assert len(completions) == 1
    _switch(world, "quiet")
    _revise(world, "Revised survey")
    # Its caller read the settled token; under the lock the record is at new content. Nothing is marked at a
    # token the record left, and the settled token is not announced again.
    with django_capture_on_commit_callbacks(execute=True):
        assert ChecklistResult.objects.select(world.inspection, revision=settled) == {
            "owner": ["switched_off", "not_set_up"],
        }
    assert ChecklistResult._base_manager.filter(parent_object_id=world.inspection.pk).count() == len(keys)
    assert len(completions) == 1

    # A closed record is left as it is too, even at its own token.
    monkeypatch.setattr(Inspection, "checklist_closed_expression", classmethod(
        lambda cls: models.ExpressionWrapper(models.Q(notes="Closed survey"), output_field=models.BooleanField()),
    ))
    _revise(world, "Closed survey")
    with django_capture_on_commit_callbacks(execute=True):
        _select(world)
    assert ChecklistResult._base_manager.filter(parent_object_id=world.inspection.pk).count() == len(keys)
    assert len(completions) == 1


def test_a_batch_on_a_closed_record_writes_no_mark(
    world: Any, selecting: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Inspection, "checklist_closed_expression", classmethod(
        lambda cls: models.ExpressionWrapper(models.Q(notes="Closed survey"), output_field=models.BooleanField()),
    ))
    _switch(world, "quiet")
    _revise(world, "Closed survey")
    token = _token(world)
    with actor_context(world.writer):
        world.inspection.checklist_record_batch(revision=token, results=[
            ChecklistFinding(key, "passed") for key in Inspection.checklist().keys if key != "owner"
        ])
    # As select does, the batch leaves a closed record's selection as it is.
    assert _latest(world, "owner") is None


def test_a_model_that_dropped_its_selection_has_nothing_unapplied_anywhere(
    world: Any, selecting: None, kept: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record(world, "owner", "passed")
    _switch(world, "quiet")
    _select(world)
    monkeypatch.setattr(Inspection, "checklist_selection_expression", classmethod(lambda cls: None))
    token = _record_current(world, *(key for key in Inspection.checklist().keys if key != "owner"))
    # Its owner's mark stays its latest result; the recorder, the announcement's test and the stored state agree
    # that nothing waits for a selection the model no longer declares.
    assert _latest(world, "owner").is_mark
    assert ChecklistResult.objects.unapplied(world.inspection, revision=token) == ({}, {})
    assert ChecklistResult.objects.completed(world.inspection)
    assert ChecklistResult.objects.select(world.inspection, revision=token) == {}
    refreshed = _refreshed(world)
    assert (refreshed.unapplied, refreshed.complete) == ({}, True)


def test_an_item_switched_on_again_restores_its_latest_result_only_when_it_is_settled(
    world: Any, selecting: None,
) -> None:
    _record(world, "owner", "passed", "Owner confirmed.")
    _record(world, "owner", "unresolved", "Who owns the crane?")
    _switch(world, "quiet")
    _select(world)
    _switch(world, "open")
    _select(world)
    # What the check said last was unresolved: neither it nor the passed result it replaced is restored.
    latest = _latest(world, "owner")
    assert (latest.codes, latest.restored_from_id) == (["switched_on"], None)


def test_the_selections_results_are_audited_as_its_own(world: Any, selecting: None) -> None:
    reasons: list[tuple[list[str], str | None]] = []

    def note(sender: Any, instance: Any, **kwargs: Any) -> None:
        if instance.key == "owner":
            reasons.append((instance.codes[:1], current_sudo_reason()))

    _record(world, "owner", "passed", evidence=(world.report,))
    models.signals.pre_save.connect(note, sender=ChecklistResult)
    try:
        _switch(world, "quiet")
        _select(world)
        _switch(world, "open")
        _select(world)
    finally:
        models.signals.pre_save.disconnect(note, sender=ChecklistResult)
    # The mark and the restored result are the selection's writes, not a check's recording.
    assert reasons == [(["switched_off"], "checklists.select"), ([], "checklists.select")]
    assert [link.record for link in ChecklistEvidence._base_manager.filter(result=_latest(world, "owner"))] == [
        world.report,
    ]


def test_a_model_that_drops_its_selection_while_its_states_keep_marks_is_named_on_rebuild(
    world: Any, selecting: None, kept: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _record(world, "owner", "passed")
    _switch(world, "quiet")
    _select(world)
    assert ChecklistState._base_manager.get(parent_object_id=world.inspection.pk).marks
    monkeypatch.setattr(Inspection, "checklist_selection_expression", classmethod(lambda cls: None))
    with caplog.at_level("WARNING", logger="angee.checklists.managers"):
        ChecklistState.objects.rebuild()
    assert (
        f"{Inspection._meta.label} declares no checklist selection, but its stored checklist states keep marks "
        "(1 records)"
    ) in caplog.text


def test_marks_keep_the_declared_order_of_their_codes_whatever_order_the_rule_gives(
    world: Any, kept: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Inspection, "checklist_selection_expression", classmethod(
        lambda cls: JSONObject(state=models.F("state")),
    ))
    orders = {
        "open": ("line_missing", "not_set_up", "sum_differs"), "quiet": ("sum_differs", "line_missing", "not_set_up"),
    }
    monkeypatch.setattr(Inspection, "checklist_switched_off", classmethod(
        lambda cls, selection: {"totals": orders[selection["state"]]},
    ))
    _record(world, "owner", "passed")
    expected = {"totals": ["switched_off", "not_set_up", "sum_differs", "line_missing"]}
    assert world.inspection.checklist_switched_off_items() == expected
    _select(world)
    _switch(world, "quiet")
    assert world.inspection.checklist_switched_off_items() == expected
    _select(world)
    assert ChecklistResult._base_manager.filter(parent_object_id=world.inspection.pk, key="totals").count() == 1
    assert _refreshed(world).unapplied == {}


def test_a_batch_records_the_items_switched_on_and_marks_the_others(world: Any, selecting: None) -> None:
    keys = Inspection.checklist().keys
    _switch(world, "quiet")
    token = _token(world)
    with actor_context(world.writer):
        with pytest.raises(StaleChecklistSelection):
            world.inspection.checklist_record_batch(
                revision=token, results=[ChecklistFinding(key, "passed") for key in keys],
            )
        world.inspection.checklist_record_batch(
            revision=token, results=[ChecklistFinding(key, "passed") for key in keys if key != "owner"],
        )
    assert _latest(world, "owner").is_mark
    assert _assert_parity(world, world.writer).complete


def test_a_selection_the_rule_refuses_raises_for_one_record_and_is_logged_and_kept_in_bulk(
    world: Any, selecting: None, kept: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    with system_context(reason="tests.checklists.selection"):
        other = Inspection.objects.create(name="Quay crane", notes="Annual survey")
    _record(world, "owner", "passed")
    _grant(other, "writer", world.writer)
    with actor_context(world.writer):
        other.checklist_record("owner", "passed")
    before = ChecklistState._base_manager.get(parent_object_id=world.inspection.pk)
    rules = {"broken": {"nothing": ()}, "coded": {"owner": ("unknown",)}, "quiet": {"owner": ("not_set_up",)}}
    monkeypatch.setattr(Inspection, "checklist_switched_off", classmethod(
        lambda cls, selection: rules.get(selection["state"], {}),
    ))
    for state, message in (("broken", "undeclared items"), ("coded", "undeclared codes")):
        _switch(world, state)
        with pytest.raises(ValueError, match=message):
            world.inspection.checklist_switched_off_items()
    _switch(world, "broken")
    _switch(world, "quiet", other)
    with caplog.at_level("ERROR", logger="angee.checklists.managers"):
        answers = ChecklistState.objects.refresh(Inspection._base_manager.all())
    # The refused record is named and keeps its state; the other record's selection moves its own.
    assert f"{Inspection._meta.label} {world.inspection.pk}" in caplog.text
    assert ChecklistState._base_manager.get(parent_object_id=world.inspection.pk).marks == before.marks
    assert answers[other.pk].unapplied == {"owner": "off"}
