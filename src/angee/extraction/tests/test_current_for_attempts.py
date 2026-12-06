"""Pinned evidence reads are actor-equivalent and bounded for a whole page."""

from copy import deepcopy
from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import pytest
import strawberry
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, generic_target, system_context, to_subject_ref

from angee.base.testing.permissions import grant_test_relation
from angee.base.testing.queries import assert_flat_list_queries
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
        grant_test_relation(drive, "viewer", reader)
        private = apps.get_model("storage", "Drive").objects.create(
            backend_id=drive.backend_id, slug="private", name="Private", prefix="private", owner=outsider,
        )

    def history(index, *, private_source=False):
        source_drive = private if private_source else drive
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

    for actor in (histories.reader, histories.outsider, None):
        expected = {}
        for row in attempts:
            try:
                expected[row.pk] = Extraction.objects.current_for_attempt(row, actor=actor, **histories.contract)
            except (PermissionDenied, ValidationError):
                pass
        actual = Extraction.objects.current_for_attempts(
            (row.pk for row in attempts), actor=actor, **histories.contract,
        )
        assert actual == expected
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


@pytest.mark.parametrize("fault", [
    "unreadable_head", "unreadable_anchor", "unreadable_authority", "head_contract",
    "head_lineage", "missing_head", "authority_id", "authority_map", "authority_chain",
])
def test_current_for_attempts_rejects_unreadable_or_invalid_evidence(histories, fault):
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
            row = {"unreadable_head": head, "unreadable_anchor": history.first,
                   "unreadable_authority": authority}[fault]
            Extraction.objects.filter(pk=row.pk).owner_update(
                **generic_target(histories.private).lookups(Extraction, "root"),
            )
        elif fault == "head_contract":
            Extraction.objects.filter(pk=head.pk).owner_update(schema_digest="0" * 64)
        elif fault in {"head_lineage", "missing_head"}:
            other = histories.make("other").first if fault == "head_lineage" else None
            apps.get_model("extraction", "ExtractionLineage").objects.filter(
                pk=head.lineage_id,
            ).owner_update(head_id=other.pk if other else None)
        elif fault == "authority_map":
            changed = deepcopy(authority.document_map)
            changed[0]["identity"] = "different"
            Extraction.objects.filter(pk=authority.pk).owner_update(document_map=changed)
        else:
            outcome = deepcopy(head.outcome if fault == "authority_id" else authority.outcome)
            if fault == "authority_id":
                outcome["identity_correspondence"]["expected_base_id"] = str(history.first.sqid)
            else:
                outcome["identity_correspondence"] = {
                    "last_known_revision": history.first.revision, "expected_base_id": str(history.first.sqid),
                }
            Extraction.objects.filter(pk=head.pk if fault == "authority_id" else authority.pk).owner_update(
                outcome=outcome,
            )
    with pytest.raises((PermissionDenied, ValidationError)):
        Extraction.objects.current_for_attempt(supplied, actor=histories.reader, **histories.contract)
    assert Extraction.objects.current_for_attempts(
        [supplied.pk], actor=histories.reader, **histories.contract,
    ) == {}


@strawberry.type
class CurrentAttemptView:
    id: str
    revision: int
    authority_revision: int
    title: str


def test_current_for_attempts_page_queries_are_flat(histories, record_property):
    """A real GraphQL page reads distinct histories through the public batch API."""
    page_ids = []

    def make_rows(size):
        for index in range(size):
            history = histories.make(index)
            history.append(base=history.first, request_key="authority")
            history.append(
                request_key="held", error_code="source_hold", result=replace(history.result, value={}, claims={}),
            )
            page_ids.append(history.first.pk)

    @strawberry.type
    class Query:
        @strawberry.field
        def attempts(self, info: strawberry.Info, limit: int, offset: int) -> list[CurrentAttemptView]:
            reader = info.context.request.user
            page = list(
                Extraction.objects.with_actor(reader).filter(pk__in=page_ids).order_by("pk")[offset:offset + limit]
            )
            current = Extraction.objects.current_for_attempts(
                [row.pk for row in page], actor=reader, **histories.contract,
            )
            return [
                CurrentAttemptView(
                    id=str(row.sqid), revision=current[row.pk].attempt.revision,
                    authority_revision=current[row.pk].identity_authority.revision,
                    title=current[row.pk].identity_authority.fact("/documents/0/title"),
                )
                for row in page
            ]

    schema = addon_schema({"console": {"query": [Query]}}, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="attempts",
        selection="id revision authority_revision title", make_rows=make_rows, actor=histories.reader,
    )
    record_property("graphql_queries_2_and_12", [read.statements for read in reads])
    for read in reads:
        assert all(row["revision"] == 3 and row["authority_revision"] == 2 and row["title"] == "Note"
                   for row in read.data["attempts"])
    counts = []
    for size in (2, 12):
        with CaptureQueriesContext(connection) as queries:
            views = Extraction.objects.current_for_attempts(
                page_ids[:size], actor=histories.reader, **histories.contract,
            )
            assert len(views) == size
        counts.append(len(queries))
    assert counts[0] == counts[1]
    record_property("api_queries_2_and_12", counts)
