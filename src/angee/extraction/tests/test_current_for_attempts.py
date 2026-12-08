"""Pinned evidence reads are actor-equivalent and bounded for a whole page."""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, generic_target, system_context, to_subject_ref

from angee.base.testing.permissions import grant_test_relation
from angee.base.testing.queries import assert_flat_list_queries
from angee.extraction import schema as evidence_schema
from angee.extraction.contracts import CurrentExtraction
from angee.extraction.testing.fixtures import evidence as evidence
from angee.graphql.testing.documents import measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.storage.testing import drive as drive

Extraction = apps.get_model("extraction", "Extraction")


@pytest.fixture
def histories(evidence, drive):
    retain, values = evidence
    reader = create_user("evidence-page-reader")
    outsider = create_user("private-evidence-owner")
    with system_context(reason="fixtures.load"):
        public_drives = [drive, *[
            apps.get_model("storage", "Drive").objects.create(
                backend_id=drive.backend_id, slug=f"public-{index}", name=f"Public {index}",
                prefix=f"public-{index}", owner=values["actor"],
            )
            for index in range(2)
        ]]
        for public in public_drives:
            grant_test_relation(public, "viewer", reader)
        private = apps.get_model("storage", "Drive").objects.create(
            backend_id=drive.backend_id, slug="private", name="Private", prefix="private", owner=outsider,
        )

    def history(index, *, private_source=False, parent=0):
        source_drive = private if private_source else public_drives[parent]
        actor = outsider if private_source else values["actor"]
        content = f"Note\nFirst line\nSecond line\nSource {index}".encode()
        with actor_context(actor):
            target, _created = apps.get_model("storage", "File").objects.ingest_bytes(
                content, filename=f"note-{index}.txt", drive_id=str(source_drive.sqid),
            )
        source = replace(values["sources"][0], file=target, content=content, content_hash=target.content_hash)
        part = replace(values["result"].parts[0], value=content.decode(), content_hash=target.content_hash)
        result = replace(values["result"], parts=(part,))

        def append(**changes):
            return retain(**dict(target=target, actor=actor, sources=(source,), result=result) | changes)

        first = append()
        return SimpleNamespace(first=first, append=append, result=result)

    return SimpleNamespace(
        make=history, reader=reader, outsider=outsider, private=private,
        contract=dict(profile=values["profile"], schema=values["schema"]),
    )


def test_current_for_attempts_equals_per_record_for_each_reader(histories):
    old = histories.make("revised")
    revised = old.append(base=old.first, request_key="revised")
    held = old.append(
        request_key="held", error_code="source_hold", result=replace(old.result, value={}, claims={}),
    )
    current = histories.make("current").first
    private = histories.make("private", private_source=True).first
    other_schema = {**histories.contract["schema"], "$id": "urn:test:extraction:parallel"}
    parallel = old.append(schema=other_schema, request_key="parallel")
    attempts = [old.first, revised, held, current, parallel, private, Extraction(pk=10**9)]
    assert parallel.lineage_id != old.first.lineage_id != current.lineage_id

    # Hand-computed views are independent of both APIs' shared implementation.
    held_view = CurrentExtraction(old.first, held, (), revised)
    expected_public = dict.fromkeys((old.first.pk, revised.pk, held.pk), held_view)
    expected_public[current.pk] = CurrentExtraction(current, current, current.document_refs, current)
    expected_private = {private.pk: CurrentExtraction(private, private, private.document_refs, private)}
    for actor, expected in ((histories.reader, expected_public), (histories.outsider, expected_private), (None, {})):
        per_record = {}
        for row in attempts:
            try:
                per_record[row.pk] = Extraction.objects.current_for_attempt(row, actor=actor, **histories.contract)
            except (PermissionDenied, ValidationError):
                pass
        actual = Extraction.objects.current_for_attempts(
            (row.pk for row in attempts), actor=actor, **histories.contract,
        )
        assert actual == expected == per_record
        if actor == histories.reader:
            assert set(actual) == {old.first.pk, revised.pk, held.pk, current.pk}
            view = actual[old.first.pk]
            assert view.anchor == old.first and view.attempt == held and view.identity_authority == revised
            assert view.current_documents == ()
            assert actual[current.pk].attempt == actual[current.pk].identity_authority == current
        elif actor == histories.outsider:
            assert set(actual) == {private.pk}
        else:
            assert actual == {}
        for view in actual.values():
            for row in (view.anchor, view.attempt, view.identity_authority):
                if row is not None:
                    assert row.actor() == to_subject_ref(actor) and not row.is_sudo()

    # An explicit reader wins over the ambient owner, and a later call reads
    # fresh permission state instead of remembering a rejection on the inputs.
    with actor_context(histories.outsider):
        assert Extraction.objects.current_for_attempts(
            [private.pk], actor=histories.reader, **histories.contract,
        ) == {}
    with system_context(reason="fixtures.load"):
        grant_test_relation(histories.private, "viewer", histories.reader)
    assert Extraction.objects.current_for_attempts(
        [private.pk], actor=histories.reader, **histories.contract,
    )[private.pk].attempt == private
    assert Extraction.objects.current_for_attempts(
        [parallel.pk], actor=histories.reader, **(histories.contract | {"schema": other_schema}),
    )[parallel.pk].attempt == parallel


@pytest.mark.parametrize(("fault", "error_type"), [
    ("unreadable_head", PermissionDenied),
    ("unreadable_anchor", PermissionDenied),
    ("unreadable_authority", PermissionDenied),
    ("head_contract", ValidationError),
    ("unreadable_head_contract", ValidationError),
    ("head_lineage", ValidationError),
    ("missing_head", ValidationError),
    ("missing_authority", ValidationError),
    ("authority_id", ValidationError),
    ("authority_map", ValidationError),
    ("authority_chain", ValidationError),
    ("unreadable_authority_map", ValidationError),
    ("unreadable_authority_id", ValidationError),
    ("unreadable_authority_chain", ValidationError),
])
def test_current_for_attempts_rejects_unreadable_or_invalid_evidence(histories, fault, error_type):
    history = histories.make("fault")
    authority = history.append(base=history.first, request_key="authority")
    head = history.append(
        request_key="held", error_code="source_hold", result=replace(history.result, value={}, claims={}),
    )
    supplied = authority if fault == "unreadable_anchor" else history.first
    # Deliberately damage one retained invariant to exercise fail-closed reads.
    # These are fixture writes, never a bypass in the read being measured.
    with system_context(reason="retain authorized extraction snapshot"):
        if fault.startswith("unreadable_"):
            row = {"head": head, "anchor": history.first, "authority": authority}[fault.split("_")[1]]
            Extraction.objects.filter(pk=row.pk).owner_update(
                **generic_target(histories.private).lookups(Extraction, "parent"),
            )
        if fault in {"head_contract", "unreadable_head_contract"}:
            Extraction.objects.filter(pk=head.pk).owner_update(schema_digest="0" * 64)
        elif fault in {"head_lineage", "missing_head"}:
            other = histories.make("other").first if fault == "head_lineage" else None
            apps.get_model("extraction", "ExtractionLineage").objects.filter(
                pk=head.lineage_id,
            ).owner_update(head_id=other.pk if other else None)
        elif fault in {"authority_map", "unreadable_authority_map"}:
            changed = deepcopy(authority.document_map)
            changed[0]["identity"] = "different"
            Extraction.objects.filter(pk=authority.pk).owner_update(document_map=changed)
        elif fault in {"missing_authority", "authority_id", "authority_chain",
                       "unreadable_authority_id", "unreadable_authority_chain"}:
            damage_head = fault.endswith("authority_id") or fault == "missing_authority"
            outcome = deepcopy(head.outcome if damage_head else authority.outcome)
            if fault == "missing_authority":
                outcome["identity_correspondence"]["last_known_revision"] = 10**9
            elif damage_head:
                outcome["identity_correspondence"]["expected_base_id"] = str(history.first.sqid)
            else:
                outcome["identity_correspondence"] = {
                    "last_known_revision": history.first.revision, "expected_base_id": str(history.first.sqid),
                }
            Extraction.objects.filter(pk=head.pk if damage_head else authority.pk).owner_update(
                outcome=outcome,
            )
    with pytest.raises(error_type) as error:
        Extraction.objects.current_for_attempt(supplied, actor=histories.reader, **histories.contract)
    assert type(error.value) is error_type
    assert Extraction.objects.current_for_attempts(
        [supplied.pk], actor=histories.reader, **histories.contract,
    ) == {}


def test_current_for_attempts_requires_integer_primary_keys(histories):
    row = histories.make("ids").first
    for actor in (histories.reader, None):
        for invalid in (str(row.pk), str(row.sqid), True, float(row.pk), None, {}):
            with CaptureQueriesContext(connection) as queries:
                with pytest.raises(ValidationError, match="integer database primary keys"):
                    Extraction.objects.current_for_attempts(
                        [row.pk, invalid], actor=actor, **histories.contract,
                    )
            assert not queries
    assert Extraction.objects.current_for_attempts([], actor=histories.reader, **histories.contract) == {}
    views = Extraction.objects.current_for_attempts(
        (key for key in (row.pk, row.pk, 10**9)), actor=histories.reader, **histories.contract,
    )
    assert views == {row.pk: CurrentExtraction(row, row, row.document_refs, row)}


@pytest.mark.parametrize("page_kind", ["single_parent", "several_parents", "partially_readable"])
def test_current_for_attempts_page_queries_are_flat(histories, record_property, page_kind):
    """Measure the shipped list root and its page-level batch consumer together."""
    page_ids = []
    public_ids = {}
    expected = {}

    def make_rows(size):
        for index in range(size):
            if page_kind == "partially_readable":
                # The production root must filter these before pagination.
                histories.make(f"hidden-{index}", private_source=True)
            history = histories.make(index, parent=0 if page_kind == "single_parent" else index % 3)
            authority = history.append(base=history.first, request_key="authority")
            head = history.append(
                request_key="held", error_code="source_hold", result=replace(history.result, value={}, claims={}),
            )
            page_ids.append(history.first.pk)
            public_ids[str(history.first.sqid)] = history.first.pk
            if page_kind == "partially_readable" and index % 2:
                # A readable anchor/head can have hidden identity authority.
                # Its view must be absent, without substituting an older map.
                with system_context(reason="retain authorized extraction snapshot"):
                    Extraction.objects.filter(pk=authority.pk).owner_update(
                        **generic_target(histories.private).lookups(Extraction, "parent"),
                    )
            else:
                expected[history.first.pk] = CurrentExtraction(history.first, head, (), authority)

    schema = addon_schema(evidence_schema.schemas, "console")

    def read_page(document, variables, *, actor):
        with CaptureQueriesContext(connection) as queries:
            read = measure_graphql_document(schema, document, variables, actor=actor)
            ids = [public_ids[row["id"]] for row in read.data["extraction"]]
            assert ids == page_ids[:variables["limit"]]
            views = Extraction.objects.current_for_attempts(ids, actor=actor, **histories.contract)
            assert views == {key: expected[key] for key in ids if key in expected}
            for view in views.values():
                assert view.identity_authority.fact("/documents/0/title") == "Note"
        return replace(read, statements=len(queries), sql=tuple(query["sql"] for query in queries))

    reads = assert_flat_list_queries(
        read_page, root="extraction", selection="id revision", make_rows=make_rows, actor=histories.reader,
        arguments="where: {revision: {_eq: 1}}, order_by: [{created_at: asc}]",
    )
    record_property("graphql_queries_2_and_12", [read.statements for read in reads])
    counts = []
    for size in (2, 12):
        with CaptureQueriesContext(connection) as queries:
            views = Extraction.objects.current_for_attempts(
                page_ids[:size], actor=histories.reader, **histories.contract,
            )
            assert views == {key: expected[key] for key in page_ids[:size] if key in expected}
        counts.append(len(queries))
    assert counts[0] == counts[1]
    record_property("api_queries_2_and_12", counts)
