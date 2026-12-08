"""A question's facts as one reader is shown them: the readable ones, in stored order."""

import pytest
from django.apps import apps
from pydantic import ValidationError
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships
from rebac.relationships import delete_relationships
from rebac.types import RelationshipFilter

from angee.decisions.contracts import (
    EMPTY_VALUE,
    DecisionContext,
    DecisionFact,
    DecisionRecordReference,
    DecisionRequest,
    fact_runs,
    title_case,
)
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.provenance.evidence import FactAuthority

Decision = apps.get_model("decisions", "Decision")


def _revoke_viewer(record, user):
    subject, reference = to_subject_ref(user), to_object_ref(record)
    delete_relationships(RelationshipFilter(
        resource_type=reference.resource_type, resource_id=reference.resource_id, relation="viewer",
        subject_type=subject.object.resource_type, subject_id=subject.object.resource_id,
    ))


def _fact(label, value, *evidence, authority="source", **extra):
    return DecisionFact(
        pointer=f"/{label.lower()}", label=label, value=value, authority=authority,
        evidence=tuple(DecisionRecordReference.of(record) for record in evidence), **extra,
    )


@pytest.fixture
def question(db):
    issuer, reviewer, outsider = (
        create_user(f"facts-{role}", audience="member") for role in ("issuer", "reviewer", "outsider")
    )
    shared, statement = vault_for(issuer, name="Shared"), vault_for(issuer, name="Bank statement")
    write_relationships([
        RelationshipTuple(to_object_ref(record), "viewer", to_subject_ref(reviewer)) for record in (shared, statement)
    ])
    facts = (
        _fact("Supplier", "Acme Ltd"),
        _fact("Amount", 1234.5, widget="money", row={"currency": "EUR"}),
        _fact("Empty", ""),
        _fact("Missing", None),
        _fact("Paid", True, statement, authority="unverified"),
        _fact("Reference", "INV-0042", shared, authority="correction"),
    )
    decision = Decision.objects.ask(DecisionRequest(
        kind="review_facts", records=(shared,), assignees=(reviewer,), requester=issuer,
        proposal={"alternatives": [{"key": "keep", "label": "Keep", "outcome": "done"}]},
        context=DecisionContext(reason="Check the order", facts=facts),
    ), actor=issuer)
    return issuer, reviewer, outsider, statement, Decision.system_queryset().get(pk=decision.pk)


def labels(facts):
    return [fact.label for fact in facts]


def test_a_reader_is_shown_the_facts_with_a_value_in_stored_order(question):
    issuer, reviewer, *_ = question
    row = question[-1]
    for reader in (issuer, reviewer):
        assert labels(row.facts_for(reader)) == ["Supplier", "Amount", "Paid", "Reference"]
    (amount,) = [fact for fact in row.facts_for(reviewer) if fact.label == "Amount"]
    assert (amount.value, amount.widget, amount.row) == (1234.5, "money", {"currency": "EUR"})
    assert amount.authority == "source"


def test_a_revoked_read_on_a_facts_evidence_drops_that_fact_for_that_reader(question):
    issuer, reviewer, _outsider, statement, row = question
    _revoke_viewer(statement, reviewer)
    assert labels(row.facts_for(reviewer)) == ["Supplier", "Amount", "Reference"]
    assert labels(row.facts_for(issuer)) == ["Supplier", "Amount", "Paid", "Reference"]


def test_a_fact_whose_evidence_names_a_model_no_longer_installed_is_shown_to_no_one(question):
    issuer, reviewer, *_rest, row = question
    stale = _fact("Archived", "kept", authority="source").model_copy(
        update={"evidence": (DecisionRecordReference(model="gone.Record", id="gon_1"),)},
    )
    context = DecisionContext.model_validate(row.context)
    with system_context(reason="test.facts.dropped_model"):
        Decision.system_queryset().filter(pk=row.pk).owner_update(
            context=context.model_copy(update={"facts": (*context.facts, stale)}).model_dump(mode="json"),
        )
    row = Decision.system_queryset().get(pk=row.pk)
    for reader in (issuer, reviewer):
        assert "Archived" not in labels(row.facts_for(reader))


def test_a_reader_of_no_concerned_record_is_shown_no_fact_drawn_from_one(question):
    """The facts with no evidence are the question's own; every other one needs its record's read."""

    _issuer, _reviewer, outsider, _statement, row = question
    assert labels(row.facts_for(outsider)) == ["Supplier", "Amount"]


@pytest.mark.parametrize(
    ("key", "card"),
    [
        ("due_date", "Due Date"),
        ("dueDate", "Due Date"),
        ("invoiceNumber", "Invoice Number"),
        ("vat-id", "Vat Id"),
        ("iban.check:status", "Iban Check Status"),
        ("Read value", "Read Value"),
        ("line2Total", "Line2 Total"),
    ],
)
def test_a_value_key_reads_as_the_cards_title_case(key, card):
    """The card's ``titleCase``: camelCase and ``-_./:`` split, every word capitalised."""

    assert title_case(key) == card


@pytest.mark.parametrize(
    ("value", "widget", "text"),
    [
        pytest.param("INV-0042", None, "INV-0042", id="text"),
        pytest.param(1234.5, "money", "1234.5", id="widget-reads-the-bare-value"),
        pytest.param(["A", None, 3], None, "A; —; 3", id="list"),
        pytest.param(
            {"due_date": "2027-03-01", "amountPaid": 12, "note": ""}, None, "Due Date 2027-03-01 · Amount Paid 12",
            id="object",
        ),
        pytest.param(True, None, "yes", id="boolean"),
    ],
)
def test_a_fact_has_one_text_form(value, widget, text):
    fact = DecisionFact(pointer="/x", label="X", value=value, authority="source", widget=widget,
                        row={"currency": "EUR", "precision": 2})
    assert fact.as_text() == text


# ---------- a fact may be a table ----------

LINES = DecisionFact(
    pointer="/lines", label="Order lines", authority=FactAuthority.SOURCE, columns=("Description", "Quantity", "Paid"),
    value=[["Piano tuning", 1, True], ["Travel", None, False], ["Strings", 2.5, None]],
)


def test_a_table_fact_is_written_as_its_rows_cells_by_a_dot_and_rows_by_a_semicolon():
    assert LINES.as_text() == "Piano tuning · 1 · yes; Travel · — · no; Strings · 2.5 · —"
    assert LINES.text_rows() == [["Piano tuning", "1", "yes"], ["Travel", "—", "no"], ["Strings", "2.5", "—"]]
    assert LINES.model_copy(update={"value": []}).as_text() == EMPTY_VALUE == "—", "an empty table reads a dash"
    with pytest.raises(ValueError, match="Only a table fact has rows"):
        _fact("Supplier", "Acme Ltd").text_rows()


@pytest.mark.parametrize(
    ("shape", "refusal"),
    [
        pytest.param({"columns": ()}, "at least 1 item", id="no-headings"),
        pytest.param({"value": "Piano tuning"}, "a list of rows, each a list of cells", id="not-a-list"),
        pytest.param({"value": ["Piano tuning"]}, "a list of rows, each a list of cells", id="a-row-not-a-list"),
        pytest.param({"value": [["Piano tuning", 1]]}, "holds 3 cells, one per column", id="short-row"),
        pytest.param({"value": [["Piano tuning", 1, True, "x"]]}, "holds 3 cells, one per column", id="long-row"),
        pytest.param({"value": [["Piano tuning", [1], True]]}, "a string, a finite number", id="list-cell"),
        pytest.param({"value": [["Piano tuning", {"n": 1}, True]]}, "a string, a finite number", id="object-cell"),
        pytest.param({"widget": "money"}, "names no widget and no widget row", id="widget"),
        pytest.param({"row": {"currency": "EUR"}}, "names no widget and no widget row", id="row"),
    ],
)
def test_a_table_fact_of_any_other_shape_is_refused_and_says_why(shape, refusal):
    with pytest.raises(ValidationError, match=refusal):
        DecisionFact.model_validate({**LINES.model_dump(mode="json"), **shape})


@pytest.mark.parametrize("number", [float("nan"), float("inf")])
def test_a_table_cell_is_a_finite_number(number):
    with pytest.raises(ValidationError, match="a string, a finite number"):
        DecisionFact.model_validate({**LINES.model_dump(mode="python"), "value": [["Piano tuning", number, True]]})


def test_the_facts_run_in_order_plain_runs_together_and_each_table_alone():
    """The card's ordering case (DecisionContext.test.tsx): two plain facts, two tables, one plain fact."""

    supplier, number, total = _fact("Supplier", "Acme Ltd"), _fact("Number", "INV-7"), _fact("Total", "120.00")
    lines = DecisionFact(pointer="/lines", label="Order lines", authority="source", columns=("Description",),
                         value=[["Tuning"]])
    deliveries = DecisionFact(pointer="/deliveries", label="Deliveries", authority="source",
                              columns=("Delivery", "Status"), value=[["DN-1", "Received"]])
    assert fact_runs([supplier, number, lines, deliveries, total]) == [[supplier, number], lines, deliveries, [total]]
    assert fact_runs([]) == [] and fact_runs([lines]) == [lines]
    assert [lines.is_table, supplier.is_table] == [True, False]


@pytest.mark.parametrize("authority", list(FactAuthority))
def test_every_authority_has_its_note(authority):
    """Every member, so a new one fails here until it has its phrase; only the source's value has none."""

    note = _fact("Amount", "1", authority=authority).authority_note
    assert (note == "") is (authority is FactAuthority.SOURCE)
    assert note in {"", "Set by a person", "Not confirmed"}, "what the card says (context.correction, unverified)"


def test_a_plain_fact_stores_no_columns_and_a_context_stored_before_tables_still_validates():
    stored = {"reason": "Check the order", "facts": [
        {"pointer": "/supplier", "label": "Supplier", "value": "Acme Ltd", "authority": "source",
         "evidence": [], "widget": None, "row": {}},
    ], "references": []}
    context = DecisionContext.model_validate(stored)
    assert context.facts[0].columns is None
    assert context.model_dump(mode="json") == stored


def test_a_context_holding_a_table_fact_round_trips_through_storage(question):
    issuer, *_ = question
    supplier = _fact("Supplier", "Acme Ltd")
    decision = Decision.objects.ask(DecisionRequest(
        kind="review_lines", records=(vault_for(issuer, name="Order"),),
        requester=issuer, proposal={"alternatives": [{"key": "keep", "label": "Keep", "outcome": "done"}]},
        context=DecisionContext(facts=(supplier, LINES)),
    ), actor=issuer)
    stored = Decision.system_queryset().get(pk=decision.pk)
    assert [fact.get("columns") for fact in stored.context["facts"]] == [None, ["Description", "Quantity", "Paid"]]
    assert "columns" not in stored.context["facts"][0]
    assert DecisionContext.model_validate(stored.context).facts == (supplier, LINES)
    assert stored.facts_for(issuer) == [supplier, LINES]


def test_a_reader_who_may_not_read_a_tables_evidence_is_shown_no_part_of_it(question):
    issuer, reviewer, _outsider, statement, row = question
    lines = LINES.model_copy(update={"evidence": (DecisionRecordReference.of(statement),)})
    context = DecisionContext.model_validate(row.context)
    with system_context(reason="test.facts.table"):
        Decision.system_queryset().filter(pk=row.pk).owner_update(
            context=context.model_copy(update={"facts": (*context.facts, lines)}).model_dump(mode="json"),
        )
    row = Decision.system_queryset().get(pk=row.pk)
    assert labels(row.facts_for(reviewer))[-1] == "Order lines"
    _revoke_viewer(statement, reviewer)
    row = Decision.system_queryset().get(pk=row.pk)
    assert "Order lines" not in labels(row.facts_for(reviewer))
    assert labels(row.facts_for(issuer))[-1] == "Order lines" and row.facts_for(issuer)[-1] == lines
