"""Statements stay retained unless their subject's owner lets them leave with it."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import ProtectedError
from rebac import actor_context, system_context, to_subject_ref

from angee.iam.testing import create_platform_admin, create_user
from angee.provenance.evidence import EvidenceReference
from angee.provenance.statements import SourceKind
from tests.extcontrib.models import Claimed, Disposable


def _disposable(name, *, spent=True):
    with system_context(reason="tests.statement.purge"):
        return Disposable.objects.create(name=name, spent=spent)


def test_statements_stay_retained_by_default(db):
    admin = create_platform_admin("statement-purge-admin")
    kept = _disposable("Kept", spent=False)
    with actor_context(admin):
        statement = kept.with_actor(admin).statements.set(aspect="identity", values={"name": "Kept"})
    with pytest.raises(ValidationError, match="retained"):
        kept.purge_statements(actor=admin)
    with pytest.raises(ValidationError, match="retained"):
        type(statement)._base_manager.filter(pk=statement.pk).delete()
    assert kept.carries_statements()
    with system_context(reason="tests.statement.purge"), pytest.raises(ProtectedError):
        kept.delete()


def test_an_admitted_purge_deletes_the_subjects_statements_and_keeps_their_history(db):
    admin = create_platform_admin("statement-purge-admin")
    outsider = create_user("statement-purge-outsider")
    spent = _disposable("Spent")
    other = _disposable("Other")
    with actor_context(admin):
        statement = spent.with_actor(admin).statements.set(aspect="identity", values={"name": "Spent"})
        unrelated = other.with_actor(admin).statements.set(aspect="identity", values={"name": "Other"})
    table = type(statement)
    with pytest.raises(PermissionDenied):
        spent.purge_statements(actor=outsider)
    assert spent.carries_statements()

    assert spent.purge_statements(actor=admin) == 1
    assert not spent.carries_statements()
    assert list(table.history.filter(id=statement.pk).order_by("history_id").values_list("history_type", flat=True))[
        -1
    ] == "-"
    assert table._base_manager.filter(pk=unrelated.pk).exists()
    with pytest.raises(ValidationError, match="retained"):
        table._base_manager.filter(pk=unrelated.pk).delete()
    with system_context(reason="tests.statement.purge"):
        spent.delete()
    assert not Disposable._base_manager.filter(pk=spent.pk).exists()


def test_a_purge_without_an_actor_needs_a_system_scope_its_model_trusts(db):
    admin = create_platform_admin("statement-purge-admin")
    spent = _disposable("Spent")
    kept = _disposable("Kept", spent=False)
    with actor_context(admin):
        statement = spent.with_actor(admin).statements.set(aspect="identity", values={"name": "Spent"})
        kept.with_actor(admin).statements.set(aspect="identity", values={"name": "Kept"})
    table = type(statement)
    with system_context(reason="tests.statement.teardown"), pytest.raises(PermissionDenied, match="system scope"):
        spent.purge_statements()  # an instance bound to a person keeps that person's scope
    spent, kept = (Disposable._base_manager.get(pk=row.pk) for row in (spent, kept))  # as a teardown loads them

    with pytest.raises(PermissionDenied, match="system scope"):
        spent.purge_statements()
    with system_context(reason="tests.statement.purge"), pytest.raises(PermissionDenied, match="system scope"):
        spent.purge_statements()
    assert spent.carries_statements()

    with system_context(reason="tests.statement.teardown"):
        with pytest.raises(ValidationError, match="retained"):
            kept.purge_statements()
        assert spent.purge_statements() == 1
        spent.delete()
    assert kept.carries_statements()
    assert not Disposable._base_manager.filter(pk=spent.pk).exists()
    assert table.history.filter(id=statement.pk).latest("history_id").history_type == "-"


def test_another_records_statement_naming_or_citing_the_subject_refuses_its_purge(db):
    admin = create_platform_admin("statement-purge-admin")
    named = _disposable("Named")
    cited = _disposable("Cited")
    naming = _disposable("Naming", spent=False)
    with system_context(reason="tests.statement.purge"):
        citing = Claimed.objects.create(name="Citing")
    with actor_context(admin):
        own = named.with_actor(admin).statements.set(aspect="identity", values={"name": "Named"})
        naming.with_actor(admin).statements.set(aspect="partner", values={"partner": named})
        cited.with_actor(admin).statements.set(aspect="identity", values={"name": "Cited"})
        citing.with_actor(admin).statements.set(
            aspect="tax", values={"vat": "PL1234567890"}, evidence=[EvidenceReference.of(cited)],
        )
    for subject in (named, cited):
        assert subject.cited_by_statements()
        with pytest.raises(ValidationError, match="cites"):
            subject.purge_statements(actor=admin)
        with system_context(reason="tests.statement.teardown"), pytest.raises(ValidationError, match="cites"):
            Disposable._base_manager.get(pk=subject.pk).purge_statements()
        assert subject.carries_statements()
    assert type(own)._base_manager.filter(pk=own.pk).exists()


def _claim(source, on, *, status):
    """Store a document claim ``source`` asserted on the claimed record ``on``, citing ``source``."""

    with system_context(reason="tests.statement.purge"):
        return Claimed.statements.model._base_manager.create(
            subject=on, aspect="tax", asserted_by=str(to_subject_ref(source)), source_kind=SourceKind.DOCUMENT,
            vat="PL1234567890", status=status, evidence=[EvidenceReference.of(source).model_dump()],
        )


def test_the_purge_takes_the_subjects_own_withdrawn_claims_and_refuses_a_live_one(db):
    admin = create_platform_admin("statement-purge-admin")
    with system_context(reason="tests.statement.purge"):
        claimed = Claimed.objects.create(name="Claimed")
    withdrawn_source = _disposable("Withdrawn source")
    withdrawn = _claim(withdrawn_source, claimed, status="withdrawn")
    table = type(withdrawn)
    assert not withdrawn_source.cited_by_statements() and not withdrawn_source.holds_live_claims()
    assert withdrawn_source.purge_statements(actor=admin) == 1
    assert not table._base_manager.filter(pk=withdrawn.pk).exists()
    assert table.history.filter(id=withdrawn.pk).latest("history_id").history_type == "-"

    live_source = _disposable("Live source")
    live = _claim(live_source, claimed, status="asserted")
    assert live_source.holds_live_claims() and not live_source.cited_by_statements()
    with pytest.raises(ValidationError, match="still asserts"):
        live_source.purge_statements(actor=admin)
    assert table._base_manager.filter(pk=live.pk).exists()


def test_an_uncitable_subject_refuses_citations_and_purges_without_scanning_evidence(db, monkeypatch):
    monkeypatch.setattr(Disposable, "statement_citable", False)
    admin = create_platform_admin("statement-purge-admin")
    spent = _disposable("Spent")
    source = _disposable("Source")
    with system_context(reason="tests.statement.purge"):
        citing = Claimed.objects.create(name="Citing")
    with actor_context(admin):
        spent.with_actor(admin).statements.set(aspect="identity", values={"name": "Spent"})
        with pytest.raises(ValidationError, match="never cited"):
            citing.with_actor(admin).statements.set(
                aspect="tax", values={"vat": "PL1234567890"}, evidence=[EvidenceReference.of(spent)],
            )
    with pytest.raises(ValidationError, match="never cited"):
        source.recite_citations(spent, actor=admin, reason="tests.statement.recite")

    # A citation written around the verb is not looked for: the declaration is the owner's promise.
    with system_context(reason="tests.statement.purge"):
        Claimed.statements.model._base_manager.create(
            subject=citing, aspect="tax", asserted_by=str(to_subject_ref(admin)), source_kind=SourceKind.PERSON,
            vat="PL1234567890", status="asserted", evidence=[EvidenceReference.of(spent).model_dump()],
        )
    assert list(spent.evidence_citations()) == []
    assert not spent.cited_by_statements()
    assert spent.purge_statements(actor=admin) == 1
