"""Statements stay retained unless their subject's owner lets them leave with it."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import ProtectedError
from rebac import actor_context, system_context

from angee.iam.testing import create_platform_admin, create_user
from angee.provenance.evidence import EvidenceReference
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
        assert subject.carries_statements()
    assert type(own)._base_manager.filter(pk=own.pk).exists()
