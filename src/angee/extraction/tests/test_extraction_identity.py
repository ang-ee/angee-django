"""A held candidate cannot silently adopt retained document or line identities."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, connections, transaction
from rebac.actors import is_sudo

from angee.extraction.contracts import ExtractionPartKind
from angee.extraction.managers import StaleExtraction
from angee.extraction.testing.fixtures import evidence as evidence
from angee.storage.testing import drive as drive

Extraction = apps.get_model("extraction", "Extraction")


def test_repeated_held_candidate_keeps_successful_authority_until_correspondence(evidence):
    retain, values = evidence
    first = retain()
    reference = first.document_refs[0]
    candidate = deepcopy(values["result"].value)
    candidate["documents"][0]["lines"].reverse()
    result = replace(values["result"], value=candidate)
    held = retain(base=first, request_key="held", result=result)
    assert held.awaiting_correspondence
    assert held.fact("/documents/0/lines/0/text") == "Second line"
    with pytest.raises(ValueError, match="requires correspondence"):
        held.selected_document(reference.identity)
    with pytest.raises(ValueError, match="requires correspondence"):
        held.selected_line(reference.identity, reference.lines[0].identity)

    repeated = retain(base=held, request_key="repeated-held", result=result)
    assert repeated.awaiting_correspondence
    assert repeated.outcome["identity_correspondence"] == {
        "last_known_revision": first.revision,
        "expected_base_id": str(first.sqid),
    }
    resolved = retain(
        base=repeated,
        request_key="resolved",
        result=result,
        identity_mapping={
            reference.selector: reference.identity,
            reference.lines[0].selector: reference.lines[1].identity,
            reference.lines[1].selector: reference.lines[0].identity,
        },
    )
    assert resolved.outcome["kind"] == "succeeded"
    assert resolved.selected_line(reference.identity, reference.lines[0].identity)[0]["text"] == "First line"


def test_retired_line_and_absent_fact_do_not_resolve_to_a_surviving_position(evidence):
    retain, values = evidence
    first = retain()
    reference = first.document_refs[0]
    candidate = deepcopy(values["result"].value)
    candidate["documents"][0]["lines"].pop(0)
    candidate["documents"][0].pop("optional")
    resolved = retain(
        base=first,
        request_key="retired",
        result=replace(values["result"], value=candidate),
        identity_mapping={
            reference.selector: reference.identity,
            reference.lines[0].selector: reference.lines[1].identity,
        },
        retired_identities={reference.lines[0].identity: "The first line is absent"},
    )
    with pytest.raises(KeyError):
        resolved.selected_line(reference.identity, reference.lines[0].identity)
    with pytest.raises(KeyError):
        resolved.fact("/documents/0/optional")
    assert resolved.selected_line(reference.identity, reference.lines[1].identity)[0]["text"] == "Second line"


@pytest.mark.parametrize("omit", [False, True])
def test_inference_retention_preserves_source_grounding_before_schema_validation(evidence, omit):
    retain, values = evidence
    first = retain()
    candidate = deepcopy(first.result)
    if omit:
        candidate["documents"][0].pop("title")
    else:
        candidate["documents"][0]["title"] = "Invented"
    candidate["documents"][0]["optional"] = "Inferred"
    result = replace(values["result"], value=candidate, claims={})
    successor = retain(base=first, result=result, request_key="preserved")
    assert successor.outcome["kind"] == "succeeded"
    assert successor.fact("/documents/0/title") == "Note"
    assert successor.fact("/documents/0/optional") == "Inferred"
    assert successor.claims == first.claims
    assert successor.fact_authority("/documents/0/title") == "source"
    assert retain(base=first, result=result, request_key="preserved").pk == successor.pk


def test_inference_retention_rejects_replacement_carriers(evidence):
    retain, values = evidence
    first = retain()
    changed = replace(values["result"].parts[0], value="Rewritten source")
    with pytest.raises(ValidationError, match="cannot replace retained evidence parts"):
        retain(base=first, request_key="rewritten", result=replace(values["result"], parts=(changed,)))
    assert Extraction.objects.count() == 1


@pytest.mark.parametrize(("original", "replacement"), [(True, 1), (1, 1.0)])
def test_exact_retained_carriers_preserve_json_scalar_types(evidence, original, replacement):
    retain, values = evidence
    part = replace(values["result"].parts[0], kind=ExtractionPartKind.STRUCTURED, value={"flag": original})
    result = replace(values["result"], parts=(part,))
    first = retain(result=result)
    with pytest.raises(ValidationError, match="cannot replace retained evidence parts"):
        retain(
            base=first,
            request_key="changed-json-type",
            result=replace(result, parts=(replace(part, value={"flag": replacement}),)),
        )


def test_source_hold_separates_a_current_attempt_from_historical_authority(evidence):
    retain, values = evidence
    first = retain()
    held = retain(
        request_key="read-failed", error_code="source_hold", result=replace(values["result"], value={}, claims={}),
    )
    view = Extraction.objects.current_for(
        values["target"], profile=values["profile"], schema=values["schema"], actor=values["actor"],
    )
    assert view.anchor == first and view.attempt == held
    assert view.current_documents == ()
    assert view.identity_authority == first
    with pytest.raises(ValueError, match="requires correspondence"):
        held.selected_document(first.document_refs[0].identity)


def test_first_partial_attempt_can_own_current_facts_and_later_resolve(evidence):
    retain, values = evidence
    partial = retain(error_code="source_hold")
    assert partial.current_document_refs == partial.document_refs
    identity = partial.current_document_refs[0].identity
    assert partial.selected_document(identity)[0]["title"] == "Note"

    replacement = retain(base=partial, request_key="read-resolved")
    view = Extraction.objects.current_for_attempt(
        partial, profile=values["profile"], schema=values["schema"], actor=values["actor"],
    )
    assert view.anchor == partial and view.attempt == replacement
    assert view.identity_authority == replacement
    assert [document.identity for document in view.current_documents] == [identity]


def test_lock_current_attempt_reuses_pinned_contract_and_read_authority(evidence):
    retain, values = evidence
    anchor = retain()
    args = dict(profile=values["profile"], schema=values["schema"], actor=values["actor"])
    replacement = retain(base=anchor, request_key="replacement")
    with Extraction.objects.lock_current_for_attempt(anchor, **args) as current:
        assert not is_sudo()
        assert current.anchor == anchor and current.attempt == replacement
    with pytest.raises(PermissionDenied, match="Read access"), Extraction.objects.lock_current_for_attempt(
        anchor, **{**args, "actor": None},
    ):
        pytest.fail("A missing actor must not receive a retained attempt.")
    with (
        pytest.raises(ValidationError, match="different evidence contract"),
        Extraction.objects.lock_current_for_attempt(anchor, **{**args, "schema": {}}),
    ):
        pytest.fail("An incompatible contract must not receive a retained attempt.")
    with pytest.raises(StaleExtraction):
        retain(base=anchor, request_key="stale-after-lock")


@pytest.mark.django_db(transaction=True)
def test_lineage_lock_blocks_retention_until_enclosing_transaction_exits(evidence):
    if connection.vendor != "postgresql":
        pytest.skip("The native row lock is verified on PostgreSQL.")
    retain, values = evidence
    anchor = retain()
    args = dict(profile=values["profile"], schema=values["schema"], actor=values["actor"])

    def replace_head() -> None:
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '250ms'")
                retain(base=anchor, request_key="next")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        with Extraction.objects.lock_current_for_attempt(anchor, **args) as current:
            assert current.attempt == anchor
        with pytest.raises(DatabaseError) as error:
            pool.submit(replace_head).result(timeout=10)
        assert getattr(error.value.__cause__, "sqlstate", None) == "55P03"

    replacement = retain(base=anchor, request_key="next")
    with Extraction.objects.lock_current_for_attempt(anchor, **args) as current:
        assert current.attempt == replacement


def test_a_parallel_schema_never_replaces_the_pinned_source_contract(evidence):
    retain, values = evidence
    first = retain()
    other_schema = {**values["schema"], "$id": "urn:test:extraction:other-notes"}
    other = retain(schema=other_schema)
    assert other != first
    assert other.revision == first.revision == 1
    for existing, schema in ((first, values["schema"]), (other, other_schema)):
        view = Extraction.objects.current_for(
            values["target"], profile=values["profile"], schema=schema, actor=values["actor"],
        )
        assert view.anchor == view.attempt == existing
    with pytest.raises(ValidationError, match="different evidence contract"):
        Extraction.objects.current_for_attempt(
            first, profile=values["profile"], schema=other_schema, actor=values["actor"],
        )


def test_a_fresh_partial_attempt_keeps_proven_current_correspondence(evidence):
    retain, values = evidence
    first = retain()
    partial = retain(request_key="partial-next", error_code="source_hold")
    view = Extraction.objects.current_for_attempt(
        first, profile=values["profile"], schema=values["schema"], actor=values["actor"],
    )
    assert view.attempt == view.identity_authority == partial
    assert view.current_documents == first.document_refs


def test_a_changed_fresh_read_holds_previous_grounded_facts(evidence):
    retain, values = evidence
    first = retain()
    edited = deepcopy(values["result"].value)
    edited["documents"][0]["title"] = "Changed"
    held = retain(request_key="new-value", result=replace(values["result"], value=edited))
    assert held.outcome["code"] == "source_hold:source_authority_conflict"
    assert held.current_document_refs == ()
    assert first.selected_document(first.document_refs[0].identity)[0]["title"] == "Note"


def test_a_covered_document_container_keeps_proven_unchanged_current_authority(evidence):
    retain, values = evidence
    carrier_claims = {"/documents": values["result"].claims["/documents/0/title"]}
    result = replace(values["result"], claims=carrier_claims)
    first = retain(result=result)
    repeated = retain(result=result, request_key="again")
    assert repeated.current_document_refs == first.current_document_refs
    assert repeated.claims == carrier_claims
