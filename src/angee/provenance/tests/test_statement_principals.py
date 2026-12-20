"""Provenance's persisted principals: the kind each states as, and an extractor's statements apart from a rule's."""

from __future__ import annotations

from dataclasses import replace

import pytest
from django.apps import apps
from rebac import system_context, to_subject_ref

from angee.base.models.base import record_display_label
from angee.base.models.identity import public_id_of
from angee.iam.testing import create_platform_admin
from angee.provenance.evidence import FactAuthority
from angee.provenance.schema import field_provenance
from angee.provenance.statements import SourceKind, StatementSourceMixin, origin_words
from tests.extcontrib.models import Claimed

pytestmark = pytest.mark.django_db

Rule = apps.get_model("provenance", "Rule")
Extractor = apps.get_model("provenance", "Extractor")

READ_AUTOMATICALLY = "Read automatically, not confirmed"


@pytest.mark.parametrize(
    ("name", "kind"),
    [("Rule", SourceKind.RULE), ("Seed", SourceKind.SEED), ("Extractor", SourceKind.EXTRACTION)],
)
def test_each_principal_states_as_its_own_kind_and_only_inside_system_work(name: str, kind: SourceKind) -> None:
    with system_context(reason="tests.provenance.principals"):
        principal = apps.get_model("provenance", name)._base_manager.create(key=f"tests.principals.{name.lower()}")
        trusted = StatementSourceMixin.is_trusted_system_source(principal)

    assert StatementSourceMixin.source_kind_for(principal) == kind
    assert trusted
    assert not StatementSourceMixin.is_trusted_system_source(principal)


def test_one_key_is_one_extractor_and_its_statements_read_as_unconfirmed() -> None:
    """A source obtains its extractor by key, so a rerun signs as the same principal; a name never changes the words."""

    with system_context(reason="tests.provenance.principals"):
        extractor, created = Extractor.objects.get_or_create(key="tests.reader.topics")
        again, created_again = Extractor.objects.get_or_create(key="tests.reader.topics")

    assert (created, created_again, again.pk) == (True, False, extractor.pk)
    assert public_id_of(extractor).startswith("xtr_")
    named, bare = origin_words(extractor.source_kind, "Topic reader"), origin_words(extractor.source_kind)
    assert named == bare == READ_AUTOMATICALLY


@pytest.mark.parametrize(
    ("precedence", "winner", "vat"),
    [
        pytest.param((SourceKind.RULE, SourceKind.EXTRACTION), "rule", "RULE", id="rule-first"),
        pytest.param((SourceKind.EXTRACTION, SourceKind.RULE), "extractor", "READ", id="extraction-first"),
    ],
)
def test_an_extractors_statement_ranks_and_explains_as_an_extraction_apart_from_a_rule(
    monkeypatch: pytest.MonkeyPatch, precedence: tuple[SourceKind, ...], winner: str, vat: str
) -> None:
    """The aspect's precedence for the kind decides, over confidence; the field says where its value came from."""

    aspects = Claimed.statements.model.statement_aspects
    monkeypatch.setitem(aspects, "tax", replace(aspects["tax"], precedence=precedence))
    admin = create_platform_admin("principals-admin")
    with system_context(reason="tests.provenance.principals"):
        sources = {
            "rule": Rule._base_manager.create(key="tests.principals.rule"),
            "extractor": Extractor.objects.get_or_create(key="tests.reader.tax")[0],
        }
        record = Claimed.objects.create(name="Acme")
        # The winner is the less confident source, so only precedence can place it first.
        stances = {
            name: record.statements.set(
                aspect="tax",
                values={"vat": value},
                asserted_by=sources[name],
                confidence=0.4 if name == winner else 0.9,
            )
            for name, value in (("rule", "RULE"), ("extractor", "READ"))
        }

    record.refresh_from_db()
    for stance in stances.values():
        stance.refresh_from_db()
    read = stances["extractor"]
    assert record.vat == vat
    assert (read.source_kind, read.fact_authority) == (SourceKind.EXTRACTION, FactAuthority.UNVERIFIED)
    assert stances["rule"].source_kind == SourceKind.RULE
    assert {name: stance.applied for name, stance in stances.items()} == {
        "rule": winner == "rule",
        "extractor": winner == "extractor",
    }
    shown = [
        (row.authority, row.source_kind, row.origin) for row in field_provenance(record, admin) if row.field == "vat"
    ]
    if winner == "extractor":
        assert shown == [(FactAuthority.UNVERIFIED, SourceKind.EXTRACTION, READ_AUTOMATICALLY)]
    else:
        rule_origin = origin_words(SourceKind.RULE, record_display_label(sources["rule"]))
        assert shown == [(FactAuthority.UNVERIFIED, SourceKind.RULE, rule_origin)]


def test_a_rerun_withdraws_only_the_statements_its_own_key_no_longer_supports() -> None:
    """``withdraw_unsupported`` under one extractor leaves another extractor's statements, on every record, alone."""

    with system_context(reason="tests.provenance.principals"):
        mine = Extractor.objects.get_or_create(key="tests.reader.mine")[0]
        theirs = Extractor.objects.get_or_create(key="tests.reader.theirs")[0]
        kept, dropped = Claimed.objects.create(name="Kept"), Claimed.objects.create(name="Dropped")
        for record in (kept, dropped):
            for source, value in ((theirs, "THEIRS"), (mine, "MINE")):
                record.statements.set(aspect="tax", values={"vat": value}, asserted_by=source)
        withdrawn = Claimed.statements.withdraw_unsupported(mine, [{"subject": kept.pk, "aspect": "tax"}], aspect="tax")

    rows = Claimed.statements.model._base_manager.filter(subject__in=(kept, dropped))
    mine_ref, theirs_ref = str(to_subject_ref(mine)), str(to_subject_ref(theirs))
    assert withdrawn == 1
    assert {(row.subject_id, row.asserted_by): row.status for row in rows} == {
        (kept.pk, mine_ref): "asserted",
        (kept.pk, theirs_ref): "asserted",
        (dropped.pk, mine_ref): "withdrawn",
        (dropped.pk, theirs_ref): "asserted",
    }
    dropped.refresh_from_db()
    assert dropped.vat == "THEIRS"
