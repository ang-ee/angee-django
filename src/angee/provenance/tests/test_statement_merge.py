"""A record merge folds two subjects' statements: a stance its source still holds outlasts one it withdrew."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.utils import timezone
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref

from angee.base.grants import write_grants
from angee.iam.testing import create_platform_admin, create_user
from tests.extcontrib.models import Claimed

pytestmark = pytest.mark.django_db

Extractor = apps.get_model("provenance", "Extractor")
Statement = Claimed.statements.model
REASON = "tests.statement.merge"


def _duplicates(username: str) -> SimpleNamespace:
    """Two records of one company: a person denies its VAT number on one and withdrew a confirmation on the other.

    An extractor read the same number on both. The withdrawal is the newer
    stance, so the trust ordering alone would keep it over the deny.
    """

    admin = create_platform_admin(username)
    with system_context(reason=REASON):
        reader = Extractor.objects.get_or_create(key=f"tests.reader.{username}")[0]
        denied, withdrawn = (Claimed.objects.create(name=name) for name in ("Acme", "Acme Ltd"))
        for record in (denied, withdrawn):
            record.statements.set(aspect="tax", values={"vat": "READ"}, asserted_by=reader)
    with actor_context(admin):
        deny = denied.with_actor(admin).dismiss_statement(aspect="tax")
        confirmation = withdrawn.with_actor(admin).confirm_statement(aspect="tax", values={"vat": "OLD"})
        Claimed.statements.withdraw(admin, subjects=[withdrawn])
    with system_context(reason=REASON):
        Statement._base_manager.filter(pk=deny.pk).update(updated_at=timezone.now() - timedelta(days=1))
    for row in (deny, confirmation, denied, withdrawn):
        row.refresh_from_db()
    assert (deny.is_dismissed, deny.status, deny.applied, confirmation.status) == (True, "asserted", True, "withdrawn")
    assert min((deny, confirmation), key=lambda row: row.sort_key()) == confirmation
    assert (denied.vat, withdrawn.vat) == ("", "READ")
    return SimpleNamespace(
        admin=admin, reader=reader, denied=denied, withdrawn=withdrawn, deny=deny, confirmation=confirmation
    )


def _merge(merged: Any, survivor: Any) -> None:
    """Fold ``merged``'s statements into ``survivor`` as a record merge's statement contract does."""

    with system_context(reason=REASON):
        Claimed.statements.merge(None, Statement._base_manager.filter(subject=merged), survivor=survivor)


def _versions(row: Any) -> list[tuple[Any, ...]]:
    return list(row.history.order_by("history_id").values_list("history_id", "subject_id", "status", "superseded_id"))


@pytest.mark.parametrize("survivor", ["denied", "withdrawn"])
def test_a_merge_keeps_the_stance_a_source_holds_over_the_one_it_withdrew(survivor: str) -> None:
    """Whichever record survives, the person's deny stays current and applied; their withdrawal is kept beneath it."""

    case = _duplicates(f"merge-live-{survivor}")
    kept, merged = (case.denied, case.withdrawn) if survivor == "denied" else (case.withdrawn, case.denied)
    earlier = {row.pk: _versions(row) for row in (case.deny, case.confirmation)}

    _merge(merged, kept)

    deny, confirmation = case.deny, case.confirmation
    for row in (deny, confirmation, kept):
        row.refresh_from_db()
    assert (deny.subject_id, deny.superseded_id, deny.status, deny.applied) == (kept.pk, None, "asserted", True)
    assert (confirmation.subject_id, confirmation.superseded_id, confirmation.applied) == (kept.pk, deny.pk, False)
    assert (confirmation.status, confirmation.vat) == ("withdrawn", "OLD")
    assert kept.vat == ""
    for row in (deny, confirmation):
        versions = _versions(row)
        assert versions[: len(earlier[row.pk])] == earlier[row.pk]
    assert _versions(confirmation)[-1][1:] == (kept.pk, "withdrawn", deny.pk)


def test_a_later_rerun_restates_the_stance_the_merge_kept() -> None:
    """Each source's next run lands on its current row; the superseded withdrawal stays where the merge put it."""

    case = _duplicates("merge-rerun")
    kept = case.withdrawn
    _merge(case.denied, kept)

    with system_context(reason=REASON):
        unsupported = Claimed.statements.withdraw_unsupported(
            case.reader, [{"subject": kept.pk, "aspect": "tax"}], aspect="tax"
        )
        kept.statements.set(aspect="tax", values={"vat": "NEWER"}, asserted_by=case.reader)
    with actor_context(case.admin):
        again = kept.with_actor(case.admin).dismiss_statement(aspect="tax")
    kept.refresh_from_db()
    assert (unsupported, again.pk, kept.vat) == (0, case.deny.pk, "")

    with actor_context(case.admin):
        restated = kept.with_actor(case.admin).confirm_statement(aspect="tax", values={"vat": "NEW"})
    case.confirmation.refresh_from_db()
    kept.refresh_from_db()
    assert (restated.pk, restated.status, restated.applied, kept.vat) == (case.deny.pk, "asserted", True, "NEW")
    assert (case.confirmation.superseded_id, case.confirmation.vat) == (case.deny.pk, "OLD")
    assert Statement._base_manager.filter(subject=kept, superseded__isnull=True).count() == 2


def test_withdrawing_the_kept_stance_never_brings_back_the_one_it_superseded() -> None:
    """Once the person withdraws the deny the merge kept, the extractor's reading applies, not the old confirmation."""

    case = _duplicates("merge-removal")
    kept = case.withdrawn
    _merge(case.denied, kept)

    with actor_context(case.admin):
        withdrawn = Claimed.statements.withdraw(case.admin, subjects=[kept])

    deny, confirmation = case.deny, case.confirmation
    for row in (deny, confirmation, kept):
        row.refresh_from_db()
    assert withdrawn == 1
    assert (deny.superseded_id, deny.status, deny.applied) == (None, "withdrawn", False)
    assert (confirmation.superseded_id, confirmation.applied) == (deny.pk, False)
    assert kept.vat == "READ"


@pytest.mark.parametrize("survivor", ["older", "newer"])
def test_between_two_held_stances_of_one_source_the_trust_ordering_keeps_the_newer(survivor: str) -> None:
    """Withdrawal decides only between a held and a withdrawn stance; two held ones still rank by recency."""

    admin = create_platform_admin(f"merge-held-{survivor}")
    with system_context(reason=REASON):
        records = {name: Claimed.objects.create(name=name) for name in ("older", "newer")}
    with actor_context(admin):
        stances = {
            name: records[name].with_actor(admin).statements.set(aspect="tax", values={"vat": name.upper()})
            for name in ("older", "newer")
        }
    with system_context(reason=REASON):
        Statement._base_manager.filter(pk=stances["older"].pk).update(updated_at=timezone.now() - timedelta(days=1))
    kept = records[survivor]

    _merge(records["newer" if survivor == "older" else "older"], kept)

    for row in (*stances.values(), kept):
        row.refresh_from_db()
    assert (stances["newer"].superseded_id, stances["newer"].applied) == (None, True)
    assert (stances["older"].superseded_id, stances["older"].applied) == (stances["newer"].pk, False)
    assert kept.vat == "NEWER"


def test_a_merged_principal_s_stances_become_the_kept_principal_s() -> None:
    """Merging a person's second account re-keys its stances; where both accounts stated one fact, one stays current."""

    admin = create_platform_admin("merge-principals-admin")
    kept, merged = (create_user(name, audience="member") for name in ("principal-kept", "principal-merged"))
    with system_context(reason=REASON):
        shared, own = (Claimed.objects.create(name=name) for name in ("Acme", "Globex"))
        write_grants(origin=REASON, grants=[
            RelationshipTuple(resource=to_object_ref(record), relation="writer", subject=to_subject_ref(user))
            for record in (shared, own) for user in (kept, merged)
        ])
        both = [shared.statements.set(aspect="tax", values={"vat": vat}, asserted_by=user)
                for user, vat in ((kept, "KEPT"), (merged, "MERGED"))]
        moved = own.statements.set(aspect="tax", values={"vat": "OWN"}, asserted_by=merged)

    with actor_context(admin):
        kept.with_actor(admin).merge(records=[merged.public_id])

    principal = str(to_subject_ref(kept))
    for row in (*both, moved):
        row.refresh_from_db()
    assert {row.asserted_by for row in (*both, moved)} == {principal}
    assert (moved.subject_id, moved.superseded_id) == (own.pk, None)
    current = [row for row in both if row.superseded_id is None]
    assert len(current) == 1 and {row.superseded_id for row in both} == {None, current[0].pk}
    assert not Statement._base_manager.filter(asserted_by=str(to_subject_ref(merged))).exists()


def test_a_subject_field_must_name_a_text_column(monkeypatch: pytest.MonkeyPatch) -> None:
    """``merge_subject_fields`` fails ``angee.E063`` on a name that is no text column."""

    assert "asserted_by" in Statement.declared_merge_subject_fields()
    assert not [error for error in Statement.check() if error.id == "angee.E063"]
    monkeypatch.setattr(Statement, "merge_subject_fields", ("subject",))
    assert [error.id for error in Statement.check() if error.id == "angee.E063"] == ["angee.E063"]
