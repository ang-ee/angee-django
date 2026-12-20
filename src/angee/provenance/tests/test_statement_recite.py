"""People's citations of a retired subject follow its replacement only when the subject's owner admits it."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from rebac import actor_context, system_context, to_subject_ref

from angee.iam.testing import create_platform_admin, create_user
from angee.provenance.evidence import EvidenceReference
from angee.provenance.statements import RETAINED_CITATIONS, SourceKind
from tests.extcontrib.models import Claimed, Disposable

REASON = "tests: the spent record was recorded again"


def _pair(name):
    """A spent disposable whose partner records the same thing again."""

    with system_context(reason="tests.statement.recite"):
        twin = Disposable.objects.create(name=f"{name} again")
        spent = Disposable.objects.create(name=name, spent=True, partner=twin)
    return spent, twin


def _cite(admin, *records, vat="PL1234567890"):
    """A person's statement on a claimed record citing ``records`` as its evidence."""

    with system_context(reason="tests.statement.recite"):
        claimed = Claimed.objects.create(name="Citing")
    with actor_context(admin):
        statement = claimed.with_actor(admin).statements.set(
            aspect="tax", values={"vat": vat}, evidence=[EvidenceReference.of(record) for record in records],
        )
    assert statement.source_kind == SourceKind.PERSON
    return statement


def _named(statement):
    statement.refresh_from_db()
    return [EvidenceReference.model_validate(value).named_record for value in statement.evidence]


def test_citations_stay_unless_the_subjects_owner_lets_them_follow_its_replacement(db):
    admin = create_platform_admin("statement-recite-admin")
    with system_context(reason="tests.statement.recite"):
        kept = Disposable.objects.create(name="Kept")
        other = Disposable.objects.create(name="Other")
    citing = _cite(admin, kept)
    with pytest.raises(ValidationError, match=RETAINED_CITATIONS):
        kept.recite_citations(other, actor=admin, reason=REASON)
    assert _named(citing) == [EvidenceReference.of(kept).named_record]

    spent, twin = _pair("Spent")
    cited = _cite(admin, spent)
    # The owner names the one record the citations may follow, and never the subject itself.
    for target in (other, spent):
        with pytest.raises(ValidationError):
            spent.recite_citations(target, actor=admin, reason=REASON)
    with pytest.raises(PermissionDenied):
        spent.recite_citations(twin, actor=create_user("statement-recite-outsider"), reason=REASON)
    assert _named(cited) == [EvidenceReference.of(spent).named_record]


def test_a_recited_citation_names_the_replacement_and_keeps_its_stance_with_history(db):
    admin = create_platform_admin("statement-recite-admin")
    spent, twin = _pair("Spent")
    cited = _cite(admin, spent)
    table = type(cited)
    stance = (cited.vat, cited.asserted_by, cited.status, cited.applied, cited.updated_at, cited.source_kind)
    versions = table.history.filter(id=cited.pk).count()
    assert spent.cited_by_statements() and not spent.cited_by_statements(besides_recitable=True)

    assert spent.recite_citations(twin, actor=admin, reason=REASON) == {table._meta.label: 1}
    assert _named(cited) == [EvidenceReference.of(twin).named_record]
    assert (cited.vat, cited.asserted_by, cited.status, cited.applied, cited.updated_at, cited.source_kind) == stance
    latest = table.history.filter(id=cited.pk).latest("history_id")
    assert table.history.filter(id=cited.pk).count() == versions + 1
    assert latest.history_type == "~"
    assert latest.changeset.change_reason == REASON
    assert not spent.cited_by_statements()
    assert spent.purge_statements(actor=admin) == 0

    # A statement that already cites the replacement drops the old reference.
    again, replacement = _pair("Again")
    both = _cite(admin, again, replacement, vat="PL0987654321")
    assert again.recite_citations(replacement, actor=admin, reason=REASON) == {table._meta.label: 1}
    assert _named(both) == [EvidenceReference.of(replacement).named_record]


def test_another_sources_citation_is_not_recited_and_keeps_the_subject_cited(db):
    admin = create_platform_admin("statement-recite-admin")
    spent, twin = _pair("Spent")
    with system_context(reason="tests.statement.recite"):
        claimed = Claimed.objects.create(name="Claimed")
        source = Disposable.objects.create(name="Document")
        document = Claimed.statements.model._base_manager.create(
            subject=claimed, aspect="tax", asserted_by=str(to_subject_ref(source)),
            source_kind=SourceKind.DOCUMENT, vat="PL1234567890",
            evidence=[EvidenceReference.of(spent).model_dump(mode="json")],
        )
    person = _cite(admin, spent, vat="PL0987654321")
    assert spent.cited_by_statements(besides_recitable=True)

    assert spent.recite_citations(twin, actor=admin, reason=REASON) == {type(person)._meta.label: 1}
    assert _named(person) == [EvidenceReference.of(twin).named_record]
    assert _named(document) == [EvidenceReference.of(spent).named_record]
    assert spent.cited_by_statements()
    with pytest.raises(ValidationError, match="cites"):
        spent.purge_statements(actor=admin)
