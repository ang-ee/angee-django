"""A party merge moves the merged party's addresses through their owner (``AddressManager.merge``).

A directory names a supplier a person already named from a bill: both parties hold
a primary address. The merge keeps one primary per party and one row per address,
a later sync of the directory changes neither, and reverting the merge restores
every address as it was.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from rebac import actor_context, system_context
from rebac.actors import to_subject_ref

from angee.iam.testing import create_platform_admin
from angee.integrate.states import StreamKind
from angee.integrate.testing.records import current_stream, make_integration
from angee.parties.backends import ParsedAddress, ParsedOrganization

Address = apps.get_model("parties", "Address")
Directory = apps.get_model("parties", "Directory")
Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
RecordLink = apps.get_model("integrate", "RecordLink")

OFFICE = ParsedAddress(label="office", street="1 Main St", city="Springfield", country="US")
DOCK = {"street": "9 Dock Rd", "city": "Springfield", "country": "US"}
SUPPLIER = ParsedOrganization(display_name="Supplier Ltd", addresses=(OFFICE,))


@pytest.fixture
def world(db: None) -> SimpleNamespace:
    """An administrator and a directory with an organizations stream holding one supplier's record."""

    del db
    admin = create_platform_admin("address-merge-admin")
    with system_context(reason="tests.address_merge.seed"):
        directory = make_integration("address-merge-directory", model=Directory)
        stream = current_stream(directory, "organizations", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "supplier")
    return SimpleNamespace(admin=admin, directory=directory, stream=stream, link=link)


def _sync(world: SimpleNamespace, *, target: Any = None, addresses: tuple[ParsedAddress, ...] = (OFFICE,)) -> Any:
    """Land the directory's supplier record, minting its organization on the first pass."""

    with system_context(reason="tests.address_merge.sync"):
        world.link.refresh_from_db()
        return Party.objects.ingest_organization(
            replace(SUPPLIER, addresses=addresses),
            stream=world.stream,
            link=world.link,
            created_by_id=world.directory.owner_id,
            target=target,
        )


def _billed(world: SimpleNamespace, values: dict[str, str], *, model: Any = Party) -> Any:
    """A supplier a person named from a bill, the bill's address its primary."""

    with system_context(reason="tests.address_merge.bill"):
        party = model._base_manager.create(display_name="Supplier", owner=world.admin, created_by=world.admin)
    status, _row = Address.objects.attach_exact(
        party=party, values=values, actor=to_subject_ref(world.admin), label="Billing"
    )
    assert status == "created"
    return party


def _merge(world: SimpleNamespace, kept: Any, merged: Any, capture: Any) -> None:
    """Merge ``merged`` into ``kept`` as the administrator; the merge's changeset closes on commit."""

    with actor_context(world.admin), capture(execute=True):
        Party.objects.get(pk=kept.pk).with_actor(world.admin).merge(records=[merged.public_id])


def _addresses(party: Any) -> list[tuple[str, str, bool]]:
    """The party's addresses outside the trash, in creation order: label, street and primary flag."""

    with system_context(reason="tests.address_merge.read"):
        rows = Address._base_manager.filter(party_id=party.pk, is_trashed=False).order_by("pk")
        return list(rows.values_list("label", "street", "is_primary"))


def _revert(world: SimpleNamespace, merged: Any) -> None:
    """Revert the changeset that merged ``merged``."""

    boundary = Party.history.filter(id=merged.pk).order_by("-history_id").first().changeset
    with actor_context(world.admin):
        boundary.with_actor(world.admin).revert()


def test_a_merge_keeps_the_kept_partys_primary_and_moves_the_other_primary_as_secondary(
    world: SimpleNamespace, django_capture_on_commit_callbacks: Any,
) -> None:
    """Both parties have a primary address: the kept one stays primary, the moved one is secondary, none is lost.

    The moved address keeps the person's stance it carried, so it stays live.
    """

    supplier = _sync(world)
    billed = _billed(world, DOCK)

    _merge(world, supplier, billed, django_capture_on_commit_callbacks)

    assert _addresses(supplier) == [("office", "1 Main St", True), ("Billing", "9 Dock Rd", False)]
    with system_context(reason="tests.address_merge.read"):
        assert not Address._base_manager.filter(party_id=billed.pk).exists()
        moved = Address.objects.canonical().get(party_id=supplier.pk, is_primary=False)
        assert moved.statements.current().get(asserted_by=str(to_subject_ref(world.admin))).status == "asserted"


def test_the_same_address_on_both_parties_collapses_into_the_kept_row(
    world: SimpleNamespace, django_capture_on_commit_callbacks: Any,
) -> None:
    """An address the kept party holds, spelled in another case, is one fact: the kept row holds both stances.

    The kept party's row stays and takes the copy's statements, and survivorship
    resolves it: the person's stance from the bill outranks the directory's. The
    copy goes to the trash on the merged party with no statement left on it.
    """

    supplier = _sync(world)
    billed = _billed(world, {"street": "1 MAIN ST", "city": "springfield", "country": "US"})
    with system_context(reason="tests.address_merge.read"):
        office = Address._base_manager.get(party_id=supplier.pk)

    _merge(world, supplier, billed, django_capture_on_commit_callbacks)

    assert _addresses(supplier) == [("Billing", "1 MAIN ST", True)]
    with system_context(reason="tests.address_merge.read"):
        kept = Address._base_manager.get(party_id=supplier.pk)
        assert kept.pk == office.pk
        stated = kept.statements.current()
        assert stated.get(link=world.link).status == "asserted"
        assert stated.get(asserted_by=str(to_subject_ref(world.admin))).status == "asserted"
        copy = Address._base_manager.get(party_id=billed.pk)
        assert copy.is_trashed
        assert not copy.statements.exists()


@pytest.mark.parametrize(
    ("billing", "expected"),
    [
        pytest.param(
            {"street": "1 Main St", "city": "Springfield", "country": "US"},
            [("9 Dock Rd", False), ("1 Main St", True)],
            id="moved",
        ),
        pytest.param(DOCK, [("9 Dock Rd", True)], id="collapsed"),
    ],
)
def test_the_merged_primary_stays_primary_when_the_kept_party_has_none(
    world: SimpleNamespace,
    django_capture_on_commit_callbacks: Any,
    billing: dict[str, str],
    expected: list[tuple[str, bool]],
) -> None:
    """The kept party holds only a secondary address: the merged party's primary moves as its primary.

    The same address folds into the kept row instead, which takes the primary place.
    """

    with system_context(reason="tests.address_merge.seed"):
        kept = Party._base_manager.create(display_name="Supplier", owner=world.admin, created_by=world.admin)
    _status, depot = Address.objects.attach_exact(
        party=kept, values=DOCK, actor=to_subject_ref(world.admin), label="Depot", is_primary=False
    )
    billed = _billed(world, billing)

    _merge(world, kept, billed, django_capture_on_commit_callbacks)

    assert [(street, is_primary) for _label, street, is_primary in _addresses(kept)] == expected
    with system_context(reason="tests.address_merge.read"):
        assert Address._base_manager.get(party_id=kept.pk, street="9 Dock Rd").pk == depot.pk


@pytest.mark.parametrize(
    "billing",
    [
        pytest.param(DOCK, id="moved"),
        pytest.param({"street": "1 main st", "city": "Springfield", "country": "US"}, id="collapsed"),
    ],
)
def test_reverting_the_merge_restores_each_address_and_its_primary_flag(
    world: SimpleNamespace, django_capture_on_commit_callbacks: Any, billing: dict[str, str],
) -> None:
    """The revert puts the merged party's primary back on it, primary, and leaves the kept party's as it was.

    A collapsed copy leaves the trash with its statements, and the kept row holds only its own again.
    """

    supplier = _sync(world)
    billed = _billed(world, billing)
    before = {party.pk: _addresses(party) for party in (supplier, billed)}

    _merge(world, supplier, billed, django_capture_on_commit_callbacks)
    _revert(world, billed)

    assert {party.pk: _addresses(party) for party in (supplier, billed)} == before
    assert _addresses(billed) == [("Billing", billing["street"], True)]
    with system_context(reason="tests.address_merge.read"):
        restored = Address._base_manager.get(party_id=billed.pk)
        assert restored.statements.current().get(asserted_by=str(to_subject_ref(world.admin))).status == "asserted"
        office = Address._base_manager.get(party_id=supplier.pk)
        assert list(office.statements.current().values_list("link_id", flat=True)) == [world.link.pk]


@pytest.mark.parametrize("kept", ["directory", "bill"])
def test_a_later_directory_sync_flips_no_primary_and_lands_no_copy(
    world: SimpleNamespace, django_capture_on_commit_callbacks: Any, kept: str,
) -> None:
    """After the merge the directory restates its address on the row the merge left; a withdrawal still demotes.

    Whichever party is kept, its primary stays primary and the directory's address
    stays where the merge put it. The directory withdrawing its record takes its
    address out of the primary place (the withdrawn-primary rule), and its return
    restores that place only while the party has no live primary.
    """

    supplier = _sync(world)
    billed = _billed(world, DOCK, model=Organization)
    survivor, merged = (supplier, billed) if kept == "directory" else (billed, supplier)

    primary, secondary = ("1 Main St", "9 Dock Rd") if kept == "directory" else ("9 Dock Rd", "1 Main St")

    _merge(world, survivor, merged, django_capture_on_commit_callbacks)
    merged_view = _addresses(survivor)
    assert {(street, is_primary) for _label, street, is_primary in merged_view} == {(primary, True), (secondary, False)}

    _sync(world, target=survivor)
    assert _addresses(survivor) == merged_view

    _sync(world, target=survivor, addresses=())
    withdrawn = [street for _label, street, is_primary in _addresses(survivor) if is_primary]
    assert withdrawn == ([] if kept == "directory" else [primary])

    _sync(world, target=survivor)
    assert _addresses(survivor) == merged_view
