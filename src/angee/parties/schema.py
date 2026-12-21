"""Strawberry-Django schema contributions for parties.

``Party`` is the unified contact list (the multi-table-inheritance parent);
``Person`` and ``Organization`` are the concrete kinds you create and edit.
Asserted subjects leave active use through the Party's trash owner.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.db.models import Exists, OuterRef, Prefetch, prefetch_related_objects
from rebac.graphql.strawberry_django import optimize
from strawberry import auto
from strawberry_django.fields.field import StrawberryDjangoField
from strawberry_django.queryset import run_type_get_queryset

from angee.base.identity import public_subject_ref
from angee.base.lineage import concrete_child_accessor, concrete_child_models
from angee.graphql.actions import ActionResult, action_guard, authorized_action_target, session_user
from angee.graphql.capabilities import permissions_field
from angee.graphql.data.hasura import (
    AngeeHasuraWriteBackend,
    declared_hasura_resource_fields,
    hasura_model_resource,
    public_pk_decoder,
)
from angee.graphql.ids import PublicID, optional_public_id, require_instance_for_id
from angee.graphql.node import AngeeNode
from angee.graphql.relations import actor_scoped_to_many, actor_scoped_to_one
from angee.graphql.subscriptions import changes
from angee.iam.audit import AuthoredRefMixin
from angee.iam.identity import user_public_id
from angee.integrate.schema import BridgeTypeMixin
from angee.parties.managers import DisplayAvatarPrefetches, DuplicateMergeOutcome
from angee.parties.models import Circle as CircleModel
from angee.parties.models import CircleMember as CircleMemberModel
from angee.parties.models import Party as PartyModel
from angee.parties.models import RelationshipKind as RelationshipKindModel
from angee.storage.schema import FileType
from angee.tags.schema import TaggedNode, tags_input_extensions

Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
Organization = apps.get_model("parties", "Organization")
Handle = apps.get_model("parties", "Handle")
PartyStatement = apps.get_model("parties", "PartyStatement")
Address = apps.get_model("parties", "Address")
Directory = apps.get_model("parties", "Directory")
Folder = apps.get_model("parties", "Folder")
Circle = apps.get_model("parties", "Circle")
CircleMember = apps.get_model("parties", "CircleMember")
SameAsStatement = Party.same_as.model.statements.model
RelationshipKind = apps.get_model("parties", "RelationshipKind")
strawberry.enum(cast(Any, RelationshipKind.PartyKind))
strawberry.enum(DuplicateMergeOutcome)
Relationship = apps.get_model("parties", "Relationship")

_PARTY_EXTENSION_UPDATE_FIELDS = declared_hasura_resource_fields(Party, "hasura_updatable_fields")
_PARTY_EXTENSION_PUBLIC_ID_FIELDS = tuple(
    name for name in _PARTY_EXTENSION_UPDATE_FIELDS if Party._meta.get_field(name).is_relation
)

_PERSON_EXTENSION_INSERT_FIELDS = declared_hasura_resource_fields(Person, "hasura_insertable_fields")
_PERSON_EXTENSION_UPDATE_FIELDS = declared_hasura_resource_fields(Person, "hasura_updatable_fields")
_PERSON_EXTENSION_WRITE_FIELDS = tuple(
    dict.fromkeys((*_PERSON_EXTENSION_INSERT_FIELDS, *_PERSON_EXTENSION_UPDATE_FIELDS))
)
_PERSON_EXTENSION_PUBLIC_ID_FIELDS = tuple(
    name for name in _PERSON_EXTENSION_WRITE_FIELDS if Person._meta.get_field(name).is_relation
)

_ORGANIZATION_EXTENSION_INSERT_FIELDS = declared_hasura_resource_fields(Organization, "hasura_insertable_fields")
_ORGANIZATION_EXTENSION_UPDATE_FIELDS = declared_hasura_resource_fields(Organization, "hasura_updatable_fields")
_ORGANIZATION_EXTENSION_WRITE_FIELDS = tuple(
    dict.fromkeys((*_ORGANIZATION_EXTENSION_INSERT_FIELDS, *_ORGANIZATION_EXTENSION_UPDATE_FIELDS))
)
_ORGANIZATION_EXTENSION_PUBLIC_ID_FIELDS = tuple(
    name for name in _ORGANIZATION_EXTENSION_WRITE_FIELDS if Organization._meta.get_field(name).is_relation
)

# What a person's and an organization's record form reads: `write` (editable), `delete` (Trash,
# Restore, and "Merge into…", which merges the record away) and `manage` (its owner and sharing).
_PARTY_PERMISSIONS = ("delete", "manage", "write")


def _display_avatar_prefetch(name: str) -> Callable[[strawberry.Info], Prefetch]:
    """Select the named read :meth:`PartyManager.display_avatar_prefetches` batches for a page.

    Avatars load through the actor's readable files, optimized for the selected
    ``FileType`` fields.
    """

    def prefetch(info: strawberry.Info) -> Prefetch:
        actor = session_user(info)
        field = cast(StrawberryDjangoField, info._field)
        files = apps.get_model("storage", "File").objects.with_actor(actor)
        avatars = optimize(run_type_get_queryset(files, field.django_type, info), info)
        return cast(Prefetch, getattr(Party.objects.display_avatar_prefetches(actor, avatars=avatars), name))

    return prefetch


@strawberry_django.type(Party)
class PartyType(AuthoredRefMixin, AngeeNode):
    """GraphQL projection of a party (the unified contact)."""

    display_name: auto
    notes: str | None
    handle_count: int | None
    first_met_note: str | None
    introduced_by: "PartyType | None" = actor_scoped_to_one("introduced_by")
    avatar: FileType | None = actor_scoped_to_one("avatar")
    created_at: auto
    updated_at: auto

    @strawberry_django.field(
        only=["avatar_id"],
        prefetch_related=[_display_avatar_prefetch(name) for name in DisplayAvatarPrefetches._fields],
    )
    def display_avatar(self, info: strawberry.Info) -> FileType | None:
        """Return the avatar the party shows: its own, else its strongest handle's."""

        return cast(Any, Party.objects.display_avatar(cast(Any, self), actor=session_user(info)))

    @strawberry_django.field(annotate={"_concrete_kind": lambda info: Party.concrete_kind_expression()})
    def concrete_kind(parent: strawberry.Parent[PartyModel]) -> RelationshipKindModel.PartyKind | None:
        """Return the native MTI subtype used for canonical Party navigation."""

        return parent.concrete_kind

    @strawberry.field
    def merge_scalar_fields(parent: strawberry.Parent[PartyModel]) -> list[str]:
        """Return the scalar merge choices this party projection carries."""

        return list(parent.merge_common_scalar_fields)

    handles: list["HandleType"] = actor_scoped_to_many("handles")

    @strawberry_django.field(
        only=["id"],
        prefetch_related=lambda info: Prefetch(
            "partystatement_set",
            queryset=Party.objects.handle_statements()
            .for_reader(session_user(info))
            .select_related("subject", "handle"),
            to_attr="_readable_handle_statements",
        ),
    )
    def statements(self, info: strawberry.Info) -> list["PartyStatementType"]:
        return cast(Any, self)._readable_handle_statements

    addresses: list["AddressType"] = actor_scoped_to_many("addresses")
    circle_members: list["CircleMemberType"]
    relationships: list["PartyRelationshipType"]
    inbound_relationships: list["PartyRelationshipType"]


@strawberry_django.type(Person)
class PersonType(PartyType):
    """GraphQL projection of a person."""

    @strawberry_django.field(annotate={"_concrete_kind": lambda info: Party.concrete_kind_expression()})
    def merge_scalar_fields(parent: strawberry.Parent[PartyModel]) -> list[str]:
        """Return the scalar merge choices the person projection carries, its name parts included."""

        return list(parent.merge_scalar_fields)

    name_prefix: auto
    given_name: auto
    additional_name: auto
    family_name: auto
    name_suffix: auto
    nickname: auto
    birthday: auto
    anniversary: auto
    languages: auto
    occupation: auto
    permissions = permissions_field(_PARTY_PERMISSIONS)

    @strawberry_django.field(only=["id"])
    def circle_names(self) -> list[str]:
        """Return the person's actor-visible circle names as chip values."""

        return cast("list[str]", cast(Any, self).circle_names())

    @strawberry_django.field(only=["user_id"])
    def user(self) -> strawberry.ID | None:
        """Return the linked platform user's public id, when this person is one."""

        return optional_public_id(user_public_id(cast(Any, self).user_id))


@strawberry_django.type(Organization)
class OrganizationType(PartyType):
    """GraphQL projection of an organisation."""

    legal_name: auto
    domain: auto
    permissions = permissions_field(_PARTY_PERMISSIONS)


@strawberry_django.type(Handle)
class HandleType(AngeeNode):
    """GraphQL projection of a handle (a party's reachable address)."""

    platform: auto
    value: auto
    normalized_value: auto
    external_id: auto
    display_name: auto
    label: auto
    is_preferred: auto
    is_verified: auto
    party_link_confirmed: auto
    created_at: auto
    updated_at: auto

    party: PartyType | None = actor_scoped_to_one("party")
    avatar: FileType | None = actor_scoped_to_one("avatar")
    merged_into: HandleType | None = actor_scoped_to_one("merged_into")
    """The readable survivor this handle merged into, which carries the party link.

    A handle merge keeps messages and recipients on the merged handle, so a
    sender reads its party identity here and its envelope on itself.
    """

    @strawberry_django.field(only=["controller_id"])
    def controller(self) -> strawberry.ID | None:
        """Return the controlling user's public id, when a user has claimed this handle."""

        return optional_public_id(user_public_id(cast(Any, self).controller_id))

    @strawberry_django.field(
        only=["party_id"],
        annotate={
            "_resolved_confidence": lambda info: Handle.objects.with_actor(
                session_user(info)
            ).resolved_confidence_expression()
        },
    )
    def confidence(self) -> float | None:
        """Batch the subject-authorized resolution confidence."""
        return cast(Any, self).resolved_confidence


@strawberry.type
class StatementEvidenceType:
    """One independently readable origin."""

    model: str
    id: strawberry.ID
    pointer: str


@strawberry_django.type(PartyStatement)
class PartyStatementType(AngeeNode):
    """Subject-authorized handle assertion; the member retains its read gate."""

    subject: PartyType | None = actor_scoped_to_one("subject")
    handle: HandleType | None = actor_scoped_to_one("handle")
    confidence: auto
    source_kind: auto
    rank: auto
    snak: auto
    status: auto
    applied: auto
    created_at: auto
    updated_at: auto

    @strawberry_django.field(only=["asserted_by", "source_kind"])
    def asserted_by(self, info: strawberry.Info) -> str:
        """The asserting principal when the reader may read it; otherwise only its source kind.

        A statement read never widens what the party reader sees: the principal
        resolves through its own read gate, like ``handle`` and ``subject``.
        """

        row = cast(Any, self)
        source = row.readable_asserting_source(session_user(info))
        if source is not None:
            return str(public_subject_ref(source))
        return str(row.source_kind)

    @strawberry_django.field(only=["rank", "snak"])
    def is_confirmed(self) -> bool:
        return bool(cast(Any, self).is_confirmed)

    @strawberry_django.field(only=["rank", "snak"])
    def is_dismissed(self) -> bool:
        return bool(cast(Any, self).is_dismissed)

    @strawberry_django.field(only=["subject_id", "evidence"])
    def evidence(self, info: strawberry.Info) -> list[StatementEvidenceType]:
        refs = cast(Any, self).readable_evidence(session_user(info))
        return [StatementEvidenceType(model=ref.model, id=strawberry.ID(ref.id), pointer=ref.pointer) for ref in refs]

    @strawberry_django.field(only=["subject_id", "evidence"])
    def evidence_truncated(self, info: strawberry.Info) -> bool:
        return bool(cast(Any, self).evidence_truncated)


@strawberry_django.type(Address)
class AddressType(AngeeNode):
    """GraphQL projection of a physical/postal address."""

    party: PartyType | None
    label: auto
    po_box: auto
    extended: auto
    street: auto
    city: auto
    region: auto
    postal_code: auto
    country: auto
    latitude: auto
    longitude: auto
    is_primary: auto


@strawberry_django.type(Folder)
class ContactFolderType(AngeeNode):
    """GraphQL projection of a contact folder (a synced address book's parties).

    Named distinctly from storage's file ``FolderType`` — a different concept.
    """

    name: auto
    directory: "DirectoryType | None"
    created_at: auto
    updated_at: auto


@strawberry_django.type(Directory)
class DirectoryType(BridgeTypeMixin, AngeeNode):
    """GraphQL projection of a connected contacts directory (e.g. a CardDAV source)."""

    poll_interval: auto


@strawberry_django.type(Circle)
class CircleType(AngeeNode):
    """GraphQL projection of a circle (a private, overlapping grouping of parties)."""

    name: auto
    description: auto
    color: auto
    icon: auto
    position: auto
    parent: "CircleType | None"
    created_at: auto
    updated_at: auto

    @strawberry_django.field(only=["id"])
    def member_count(self) -> int:
        """Return the manager-annotated distinct subtree member count."""

        return cast(CircleModel, self).member_count()


@strawberry_django.type(CircleMember)
class CircleMemberType(AngeeNode):
    """GraphQL projection of a party's circle membership."""

    circle: CircleType | None
    party: PartyType | None
    confidence: auto
    is_confirmed: auto
    is_dismissed: auto
    created_at: auto


@strawberry_django.type(SameAsStatement)
class SameAsStatementType(AngeeNode):
    """A symmetric identity statement, admitted and read through its endpoints."""

    snak: auto
    rank: auto
    status: auto


@strawberry_django.type(RelationshipKind)
class RelationshipKindType(AngeeNode):
    """GraphQL projection of a relationship-vocabulary kind."""

    slug: auto
    name: auto
    inverse_name: auto
    category: auto
    party_kind: auto
    other_party_kind: auto


@strawberry_django.type(Relationship)
class PartyRelationshipType(AngeeNode):
    """GraphQL projection of a typed party edge (anchor viewpoint)."""

    party: PartyType | None
    other_party: PartyType | None
    other_name: auto
    kind: RelationshipKindType | None
    title: auto
    started_at: auto
    ended_at: auto
    notes: auto
    created_at: auto


@strawberry.type
class SameAsPairType:
    """Two actor-visible parties sharing one deterministic normalized handle."""

    id: strawberry.ID
    """The pair's public id: the next page of the review list continues after it (``after``)."""
    left: PartyType
    right: PartyType
    normalized_value: str


@strawberry.type
class SelectionDuplicateSetsType:
    """The duplicate sets among selected records: each set's member ids, and how many were left out."""

    sets: list[list[strawberry.ID]]
    left_out: int
    explicit: bool
    """No pair was found among three to ten selected records: the selection is one set, as selected."""


@strawberry.type
class SameAsPairCountsType:
    """How many pairs the reader may review, and how many of those are certain."""

    pairs: int
    certain: int
    capped: bool
    """The count stopped at its cap: there are more pairs than ``pairs``, and possibly more certain ones."""


@strawberry.type
class CertainSameAsPairType:
    """A same-person pair one confirm would merge now: the two, the address linking them, and the older survivor."""

    id: strawberry.ID
    """The pair's public id: the next batch continues after it (``after``)."""
    left: PartyType
    right: PartyType
    normalized_value: str
    survivor: PartyType


@strawberry.type
class MergeFieldValuesType:
    """A merge field whose values differ across a set's members: each member's value, and what the survivor shows."""

    field: str
    values: list[str | None]
    shown: str | None


@strawberry.type
class DuplicateSetPreviewType:
    """A set of records a person says are one, as the batch merge would merge it now.

    ``members`` come oldest first, each with what tells it apart (its statements'
    handles and sources, its dates); the first survives. Only a set that merges
    lists ``disagreements``, and only fields the reader may read on every member.
    """

    members: list[PartyType]
    survivor: PartyType | None
    outcome: DuplicateMergeOutcome | None
    reason: str
    digest: str
    """For a set that merges, the keyed digest of what the dialog shows of it: send it back to ``merge_duplicates``."""
    disagreements: list[MergeFieldValuesType]
    """Fields the members state at least two different values for: what a person must look at."""
    fills: list[MergeFieldValuesType]
    """Fields exactly one value is stated for, the rest empty: the merge gives the survivor that value."""
    grouping: list[MergeFieldValuesType]
    """For each field the set was grouped by that is a text merge field, its members' values, differing or not."""


@strawberry.type
class DuplicateSetOutcomeType:
    """What one confirmed set of records came to: merged into ``survivor``, or left, and why."""

    members: list[strawberry.ID]
    outcome: DuplicateMergeOutcome
    survivor: PartyType | None
    reason: str


def _prefetch_member_facts(members: list[Any], actor: Any) -> None:
    """Load what the duplicate dialog shows of every member in one batch: kind, statements, avatars.

    The members reach the schema in a plain list, outside the optimizer, so these
    prefetches stand in for its hints: the MTI children ``concrete_kind`` reads,
    and the reader's handle statements, each statement's handle read through
    ``actor`` so ``actor_scoped_to_one`` reuses it. A member's addresses are its
    statements' handles: every holder is the projection of one (the
    ``stored_holder`` rule states a bare one), so ``handles`` adds no address.
    """

    files = apps.get_model("storage", "File").objects.with_actor(actor)
    prefetch_related_objects(
        members,
        *(concrete_child_accessor(Party, child) for child in concrete_child_models(Party)),
        # The preview read these already to digest them; Django skips a fetched ``to_attr``.
        Party.objects.readable_statements_prefetch(actor),
        *Party.objects.display_avatar_prefetches(actor, avatars=files),
    )


@strawberry.enum
class PeopleWorkbenchScope(StrEnum):
    """The bounded smart-view vocabulary for the People workbench."""

    ALL = "all"
    UNASSIGNED = "unassigned"
    TO_REVIEW = "to_review"
    CIRCLE = "circle"


@strawberry.type
class PeopleWorkbenchType:
    """Circle navigation, smart counts, and the selected people row scope."""

    circles: list[CircleType]
    all_count: int
    unassigned_count: int
    to_review_count: int
    filtered_ids: list[strawberry.ID] | None
    truncated: bool


@strawberry.type
class PartiesReviewQuery:
    """Bounded read surfaces for party search and human review queues."""

    @strawberry.field
    def same_as_pairs(self, limit: int = 50, after: strawberry.ID | None = None) -> list[SameAsPairType]:
        """Return the pairs awaiting a survivor choice, in review order: at most ``limit`` after the pair ``after``."""

        return cast(
            "list[SameAsPairType]",
            Party.objects.all().same_as_pairs(limit=limit, after=after),
        )

    @strawberry.field
    def certain_same_as_pairs(
        self, info: strawberry.Info, limit: int = 50, after: strawberry.ID | None = None,
    ) -> list[CertainSameAsPairType]:
        """Return the certain pairs awaiting the signed-in person's review after the pair ``after``, at most 50."""

        return cast(
            "list[CertainSameAsPairType]",
            Party.objects.certain_same_as_pairs(actor=session_user(info), limit=limit, after=after),
        )

    @strawberry.field
    def selection_duplicate_sets(self, info: strawberry.Info, ids: list[strawberry.ID]) -> SelectionDuplicateSetsType:
        """Return the duplicate sets among records selected on an ungrouped list, under the signed-in reader."""

        found = Party.objects.selection_duplicate_sets(actor=session_user(info), ids=[str(pk) for pk in ids])
        return SelectionDuplicateSetsType(
            sets=[[strawberry.ID(pk) for pk in members] for members in found.sets],
            left_out=found.left_out,
            explicit=found.explicit,
        )

    @strawberry.field
    def same_as_pair_counts(self, info: strawberry.Info) -> SameAsPairCountsType:
        """Return how many pairs the signed-in person may review, and how many of those are certain."""

        counts = Party.objects.same_as_review_counts(actor=session_user(info))
        return SameAsPairCountsType(pairs=counts.pairs, certain=counts.certain, capped=counts.capped)

    @strawberry.field
    def duplicate_set_previews(
        self,
        info: strawberry.Info,
        sets: list[list[strawberry.ID]],
        certain: bool = False,
        groupings: list[list[str]] | None = None,
    ) -> list[DuplicateSetPreviewType]:
        """Return each set of records as the batch merge would merge it now, with what tells its members apart.

        ``groupings`` names, per set, the fields a list grouped it by (names only, never values).
        """

        actor = session_user(info)
        previews = Party.objects.preview_duplicates(
            actor=actor, sets=[[str(pk) for pk in ids] for ids in sets], certain=certain, groupings=groupings,
        )
        _prefetch_member_facts([member for preview in previews for member in preview.members], actor)
        return cast("list[DuplicateSetPreviewType]", previews)

    @strawberry.field
    def search_parties(self, query: str, limit: int = 20) -> list[PersonType]:
        """Return actor-visible people whose display name contains ``query``."""

        return cast("list[PersonType]", Person.objects.search_display_name(query, limit=limit))

    @strawberry.field
    def party_record(self, id: str) -> PartyType | None:
        """Return the live party a party id names now: itself, or the survivor its merge folded it into.

        The record roots read canonical parties only, so a merged-away id resolves
        here: the id's row is read in the actor's scope, its redirect is identity
        (``canonical_ids``), and the survivor is read in the actor's canonical scope.
        """

        party = Party.objects.including_trashed().from_public_id(id)
        if party is None:
            return None
        survivor = Party.canonical_ids((party.pk,)).get(party.pk)
        if survivor is None:
            return None
        return cast("PartyType | None", Party.objects.canonical().filter(pk=survivor).first())

    @strawberry.field
    def people_workbench(
        self,
        scope: PeopleWorkbenchScope = PeopleWorkbenchScope.ALL,
        circle: strawberry.ID | None = None,
        limit: int = 1000,
    ) -> PeopleWorkbenchType:
        """Return actor-scoped People navigation and the selected scope's ids."""

        people = Person.objects.all().scoped_for_aggregate().canonical()
        filtered = None
        if scope is PeopleWorkbenchScope.UNASSIGNED:
            filtered = people.unassigned()
        elif scope is PeopleWorkbenchScope.TO_REVIEW:
            filtered = people.to_review()
        elif scope is PeopleWorkbenchScope.CIRCLE:
            selected = require_instance_for_id(
                Circle,
                circle or "",
                queryset=Circle.objects.all(),
                not_found="circle not found",
            )
            filtered = people.in_circle(selected)

        bounded_limit = max(1, min(int(limit), 1000))
        filtered_values = (
            list(filtered.values_list("sqid", flat=True)[: bounded_limit + 1]) if filtered is not None else []
        )
        return PeopleWorkbenchType(
            circles=cast(
                "list[CircleType]",
                list(Circle.objects.all().with_member_counts().select_related("parent")),
            ),
            all_count=people.count(),
            unassigned_count=people.unassigned().count(),
            to_review_count=people.to_review().count(),
            filtered_ids=(
                [strawberry.ID(str(value)) for value in filtered_values[:bounded_limit]]
                if filtered is not None
                else None
            ),
            truncated=len(filtered_values) > bounded_limit,
        )


@strawberry.type
class PartiesIdentityMutation:
    """Human decisions on party statements and same_as pairs."""

    @strawberry.mutation
    @action_guard("Could not add this contact.")
    def propose_manual_contact(
        self,
        info: strawberry.Info,
        party_id: PublicID,
        platform: str,
        value: str,
        label: str,
    ) -> ActionResult:
        """Add an unconfirmed email or phone claim to a writable party."""

        actor = session_user(info)
        party = authorized_action_target(info, Party, party_id, "write")
        statement = Party.objects.propose_manual_contact(
            party,
            platform=platform,
            value=value,
            label=label,
            actor=actor,
        )
        if statement.is_dismissed:
            return ActionResult(
                ok=False,
                message=("This contact remains dismissed. Confirm it in Identity if it should be restored."),
            )
        return ActionResult(ok=True, message="Contact is available in Identity for review.", id=statement.sqid)

    @strawberry.mutation
    def confirm_party_statement(self, info: strawberry.Info, id: strawberry.ID) -> PartyStatementType:
        """Confirm a handle statement (the review queue's accept)."""

        link = require_instance_for_id(
            PartyStatement,
            id,
            queryset=Party.objects.handle_statements().for_reader(session_user(info)),
            not_found="party statement not found",
        )
        return cast(PartyStatementType, link.with_actor(session_user(info)).confirm())

    @strawberry.mutation
    def dismiss_party_statement(self, info: strawberry.Info, id: strawberry.ID) -> PartyStatementType:
        """Dismiss a handle statement — the durable anti-link (the review queue's reject)."""

        link = require_instance_for_id(
            PartyStatement,
            id,
            queryset=Party.objects.handle_statements().for_reader(session_user(info)),
            not_found="party statement not found",
        )
        return cast(PartyStatementType, link.with_actor(session_user(info)).dismiss())

    @strawberry.mutation
    def merge_parties(
        self,
        into_id: strawberry.ID,
        from_id: strawberry.ID,
        field_overrides: strawberry.scalars.JSON | None = None,
    ) -> PartyType:
        """Merge one writable party into another through the model-owned transaction."""

        survivor = Party.objects.all().from_public_id(str(into_id))
        source = Party.objects.all().from_public_id(str(from_id))
        if survivor is None or source is None:
            raise ValueError("party not found")
        return cast(
            PartyType,
            survivor.merge(records=[source.public_id], field_overrides=field_overrides),
        )

    @strawberry.mutation
    def merge_duplicates(
        self,
        info: strawberry.Info,
        sets: list[list[strawberry.ID]],
        digests: list[str],
        certain: bool = False,
        groupings: list[list[str]] | None = None,
    ) -> list[DuplicateSetOutcomeType]:
        """Merge each confirmed set into its survivor as the signed-in person; return every outcome.

        The survivor is the oldest member of the set's kind: a member of no kind adopts the others'.

        ``digests`` are the sets' ``digest`` from ``duplicate_set_previews``, one per set, judged with the
        same ``groupings``: a set whose shown facts changed since is refused, to be looked at again.
        """

        return cast(
            "list[DuplicateSetOutcomeType]",
            Party.objects.merge_duplicates(
                actor=session_user(info), sets=[[str(pk) for pk in ids] for ids in sets], certain=certain,
                digests=digests, groupings=groupings,
            ),
        )

    @strawberry.mutation
    def dismiss_same_as(self, a_id: strawberry.ID, b_id: strawberry.ID) -> SameAsStatementType:
        """Persist the durable keep-separate decision for two writable parties."""

        party_a = Party.objects.all().from_public_id(str(a_id))
        party_b = Party.objects.all().from_public_id(str(b_id))
        if party_a is None or party_b is None:
            raise ValueError("party not found")
        return cast(SameAsStatementType, Party.same_as.for_pair(party_a, party_b).dismiss_statement(aspect="same_as"))




_PARTY_RESOURCE = hasura_model_resource(
    PartyType,
    model=Party,
    name="parties",
    filterable=list(
        dict.fromkeys(
            [
                "id",
                "display_name",
                "created_at",
                "updated_at",
                *declared_hasura_resource_fields(Party, "hasura_filterable_fields"),
            ]
        )
    ),
    sortable=[
        "display_name",
        "created_at",
        "updated_at",
        *declared_hasura_resource_fields(Party, "hasura_sortable_fields"),
    ],
    aggregatable=["id"],
    groupable=list(
        dict.fromkeys(
            [
                "created_at",
                *declared_hasura_resource_fields(Party, "hasura_groupable_fields"),
            ]
        )
    ),
    insert=False,
    updatable=["display_name", "notes", *_PARTY_EXTENSION_UPDATE_FIELDS],
    write_backend=AngeeHasuraWriteBackend(Party, public_id_fields=_PARTY_EXTENSION_PUBLIC_ID_FIELDS),
    # Canonical parties only: a merged-away or trashed party is no row, count, group or candidate.
    get_queryset=lambda info: Party.objects.canonical(),
)
_PERSON_RESOURCE = hasura_model_resource(
    PersonType,
    model=Person,
    name="people",
    filterable=list(
        dict.fromkeys(
            [
                "id",
                "display_name",
                "given_name",
                "family_name",
                "created_at",
                "updated_at",
                *declared_hasura_resource_fields(Person, "hasura_filterable_fields"),
            ]
        )
    ),
    sortable=[
        "display_name",
        "given_name",
        "family_name",
        "created_at",
        "updated_at",
        *declared_hasura_resource_fields(Person, "hasura_sortable_fields"),
    ],
    aggregatable=["id"],
    groupable=list(
        dict.fromkeys(
            [
                "display_name",
                "given_name",
                "family_name",
                "created_at",
                *declared_hasura_resource_fields(Person, "hasura_groupable_fields"),
            ]
        )
    ),
    insertable=[
        "display_name",
        "notes",
        "name_prefix",
        "given_name",
        "additional_name",
        "family_name",
        "name_suffix",
        "nickname",
        "birthday",
        "anniversary",
        "languages",
        "occupation",
        *_PERSON_EXTENSION_INSERT_FIELDS,
    ],
    updatable=[
        "display_name",
        "notes",
        "name_prefix",
        "given_name",
        "additional_name",
        "family_name",
        "name_suffix",
        "nickname",
        "birthday",
        "anniversary",
        "languages",
        "occupation",
        *_PERSON_EXTENSION_UPDATE_FIELDS,
    ],
    delete=False,
    write_backend=AngeeHasuraWriteBackend(
        Person,
        public_id_fields=_PERSON_EXTENSION_PUBLIC_ID_FIELDS,
    ),
    get_queryset=lambda info: Person.objects.canonical().with_circle_names(),
)
_ORGANIZATION_RESOURCE = hasura_model_resource(
    OrganizationType,
    model=Organization,
    name="organizations",
    filterable=list(
        dict.fromkeys(
            [
                "id",
                "display_name",
                "legal_name",
                "domain",
                "created_at",
                "updated_at",
                *declared_hasura_resource_fields(Organization, "hasura_filterable_fields"),
            ]
        )
    ),
    sortable=[
        "display_name",
        "legal_name",
        "domain",
        "created_at",
        "updated_at",
        *declared_hasura_resource_fields(Organization, "hasura_sortable_fields"),
    ],
    aggregatable=["id"],
    groupable=list(
        dict.fromkeys(
            [
                "display_name",
                "legal_name",
                "domain",
                "created_at",
                *declared_hasura_resource_fields(Organization, "hasura_groupable_fields"),
            ]
        )
    ),
    insertable=[
        "display_name",
        "notes",
        "legal_name",
        "domain",
        *_ORGANIZATION_EXTENSION_INSERT_FIELDS,
    ],
    updatable=[
        "display_name",
        "notes",
        "legal_name",
        "domain",
        *_ORGANIZATION_EXTENSION_UPDATE_FIELDS,
    ],
    delete=False,
    write_backend=AngeeHasuraWriteBackend(
        Organization,
        public_id_fields=_ORGANIZATION_EXTENSION_PUBLIC_ID_FIELDS,
    ),
    get_queryset=lambda info: Organization.objects.canonical(),
)
_HANDLE_RESOURCE = hasura_model_resource(
    HandleType,
    model=Handle,
    name="handles",
    get_queryset=lambda info: Handle.objects.canonical(),
    filterable=[
        "id",
        "value",
        "display_name",
        "party",
        "platform",
        "is_verified",
        "is_preferred",
        "created_at",
    ],
    sortable=["platform", "value", "created_at"],
    aggregatable=["id"],
    groupable=["party", "party__display_name"],
    # Handle identity and its resolved Party projection are maintained by
    # ingestion, connection, and PartyStatement owners, never generic CRUD.
    insert=False,
    update=False,
    delete=False,
    record_representation="value",
)
_ADDRESS_RESOURCE = hasura_model_resource(
    AddressType,
    model=Address,
    name="addresses",
    filterable=["id", "street", "city", "region", "postal_code", "party", "label", "created_at"],
    record_search_fields=("label", "street", "city", "region", "postal_code"),
    sortable=["party", "label", "is_primary", "created_at", "updated_at"],
    aggregatable=["id"],
    insertable=[
        "party",
        "label",
        "po_box",
        "extended",
        "street",
        "city",
        "region",
        "postal_code",
        "country",
        "is_primary",
    ],
    updatable=[
        "label",
        "po_box",
        "extended",
        "street",
        "city",
        "region",
        "postal_code",
        "country",
        "is_primary",
    ],
    field_id_decode={"party": public_pk_decoder(Party)},
    write_backend=AngeeHasuraWriteBackend(Address, public_id_fields=("party",)),
    get_queryset=lambda info: Address.objects.canonical(),
)
_PARTY_STATEMENT_RESOURCE = hasura_model_resource(
    PartyStatementType,
    model=PartyStatement,
    name="party_statements",
    filterable=[
        "id",
        "subject",
        "handle",
        "confidence",
        "asserted_by",
        "source_kind",
        "rank",
        "snak",
        "status",
        "applied",
        "created_at",
        "to_review",
    ],
    record_search_fields=("asserted_by",),
    filter_expressions={
        "to_review": Exists(Party.statements.to_review().filter(pk=OuterRef("pk"))),
    },
    sortable=["confidence", "rank", "created_at", "updated_at"],
    aggregatable=["id", "confidence"],
    # No handle-field axis: a group key would read handle rows the party reader may
    # not read; ``handle`` resolves through its own gate.
    groupable=["handle", "subject", "subject__display_name", "source_kind"],
    insert=False,
    update=False,
    delete=False,
    field_id_decode={"subject": public_pk_decoder(Party), "handle": public_pk_decoder(Handle)},
    get_queryset=lambda info: (
        Party.objects.handle_statements()
        .for_reader(session_user(info))
        .with_readable_records(session_user(info))
        .members()
    ),
)
_CIRCLE_RESOURCE = hasura_model_resource(
    CircleType,
    model=Circle,
    name="circles",
    filterable=["id", "name", "parent", "created_at", "updated_at"],
    sortable=["position", "name", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["parent", "parent__name"],
    insertable=["name", "description", "color", "icon", "position", "parent"],
    updatable=["name", "description", "color", "icon", "position", "parent"],
    field_id_decode={"parent": public_pk_decoder(Circle)},
    write_backend=AngeeHasuraWriteBackend(Circle, public_id_fields=("parent",)),
    get_queryset=lambda info: Circle.objects.all().with_member_counts(),
)


class CircleMemberWriteBackend(AngeeHasuraWriteBackend):
    """A person's insert is their own add, which the manager stores confirmed."""

    model: type[CircleMemberModel]

    def _create_decided(self, info: strawberry.Info, values: dict[str, Any]) -> Any:
        del info
        return self.model.objects.add_confirmed(**values)


_CIRCLE_MEMBER_RESOURCE = hasura_model_resource(
    CircleMemberType,
    model=CircleMember,
    name="circle_members",
    filterable=["id", "circle", "party", "confidence", "created_at"],
    sortable=["circle", "confidence", "created_at"],
    aggregatable=["id"],
    groupable=["circle", "circle__name", "party", "party__display_name"],
    # A person names the membership pair, which is their decision; its score
    # and decision flags are server-owned.
    insertable=["circle", "party"],
    update=False,
    field_id_decode={
        "circle": public_pk_decoder(Circle),
        "party": public_pk_decoder(Party),
    },
    write_backend=CircleMemberWriteBackend(CircleMember, public_id_fields=("circle", "party")),
)
_RELATIONSHIP_KIND_RESOURCE = hasura_model_resource(
    RelationshipKindType,
    model=RelationshipKind,
    name="relationship_kinds",
    filterable=["id", "slug", "name", "category"],
    sortable=["slug", "name", "category"],
    aggregatable=["id"],
    groupable=["category"],
    insertable=["slug", "name", "inverse_name", "category", "party_kind", "other_party_kind"],
    updatable=["name", "inverse_name", "category", "party_kind", "other_party_kind"],
)
_RELATIONSHIP_RESOURCE = hasura_model_resource(
    PartyRelationshipType,
    model=Relationship,
    name="party_relationships",
    filterable=["id", "title", "other_name", "party", "other_party", "kind", "started_at", "ended_at", "created_at"],
    record_search_fields=("title", "other_name"),
    sortable=["kind", "started_at", "created_at"],
    aggregatable=["id"],
    groupable=["kind", "kind__name"],
    insertable=["party", "other_party", "other_name", "kind", "title", "started_at", "ended_at", "notes"],
    updatable=["other_party", "other_name", "kind", "title", "started_at", "ended_at", "notes"],
    field_id_decode={
        "party": public_pk_decoder(Party),
        "other_party": public_pk_decoder(Party),
        "kind": public_pk_decoder(RelationshipKind),
    },
    write_backend=AngeeHasuraWriteBackend(Relationship, public_id_fields=("party", "other_party", "kind")),
    get_queryset=lambda info: Relationship.objects.canonical(),
)
_CONTACT_FOLDER_RESOURCE = hasura_model_resource(
    ContactFolderType,
    model=Folder,
    name="contact_folders",
    filterable=["id", "directory", "name", "updated_at"],
    sortable=["directory", "name", "created_at", "updated_at"],
    aggregatable=["id"],
    insert=False,
    update=False,
    delete=False,
    field_id_decode={"directory": public_pk_decoder(Directory)},
)
_DIRECTORY_RESOURCE = hasura_model_resource(
    DirectoryType,
    model=Directory,
    name="directories",
    filterable=[
        "id",
        "display_name",
        "backend_class",
        "lifecycle",
        "runtime_status",
        "sync_stage",
        "last_sync_completed_at",
        "updated_at",
    ],
    sortable=["display_name", "backend_class", "lifecycle", "runtime_status", "last_sync_completed_at", "updated_at"],
    aggregatable=["id", "last_sync_items"],
    groupable=["backend_class", "lifecycle", "runtime_status", "sync_stage"],
    insert=False,
    update=False,
    delete=False,
)


@strawberry_django.type(Party, name="PartyType", extend=True)
class PartyTags(TaggedNode):
    """Console-only tags on a party; the public party node stays unchanged."""


@strawberry_django.type(Person, name="PersonType", extend=True)
class PersonTags(TaggedNode):
    """Console-only tags on a person, which its party carries."""


@strawberry_django.type(Organization, name="OrganizationType", extend=True)
class OrganizationTags(TaggedNode):
    """Console-only tags on an organization, which its party carries."""


@strawberry_django.type(Handle, name="HandleType", extend=True)
class HandleTags(TaggedNode):
    """Console-only tags on a handle; its resource takes no writes, so the ``tag`` verbs write them."""


_RESOURCE_TYPES = [
    *_PARTY_RESOURCE.types,
    *_PERSON_RESOURCE.types,
    *_ORGANIZATION_RESOURCE.types,
    *_HANDLE_RESOURCE.types,
    *_PARTY_STATEMENT_RESOURCE.types,
    *_ADDRESS_RESOURCE.types,
    *_CIRCLE_RESOURCE.types,
    *_CIRCLE_MEMBER_RESOURCE.types,
    *_RELATIONSHIP_KIND_RESOURCE.types,
    *_RELATIONSHIP_RESOURCE.types,
    *_CONTACT_FOLDER_RESOURCE.types,
    *_DIRECTORY_RESOURCE.types,
]


_PARTIES_SCHEMA_BUCKET = {
    "query": [
        PartiesReviewQuery,
        _PARTY_RESOURCE.query,
        _PERSON_RESOURCE.query,
        _ORGANIZATION_RESOURCE.query,
        _HANDLE_RESOURCE.query,
        _PARTY_STATEMENT_RESOURCE.query,
        _ADDRESS_RESOURCE.query,
        _CIRCLE_RESOURCE.query,
        _CIRCLE_MEMBER_RESOURCE.query,
        _RELATIONSHIP_KIND_RESOURCE.query,
        _RELATIONSHIP_RESOURCE.query,
        _CONTACT_FOLDER_RESOURCE.query,
        _DIRECTORY_RESOURCE.query,
    ],
    "mutation": [
        PartiesIdentityMutation,
        _PARTY_RESOURCE.mutation,
        _PERSON_RESOURCE.mutation,
        _ORGANIZATION_RESOURCE.mutation,
        _HANDLE_RESOURCE.mutation,
        _PARTY_STATEMENT_RESOURCE.mutation,
        _ADDRESS_RESOURCE.mutation,
        _CIRCLE_RESOURCE.mutation,
        _CIRCLE_MEMBER_RESOURCE.mutation,
        _RELATIONSHIP_KIND_RESOURCE.mutation,
        _RELATIONSHIP_RESOURCE.mutation,
        _CONTACT_FOLDER_RESOURCE.mutation,
        _DIRECTORY_RESOURCE.mutation,
    ],
    "types": [
        PartyType,
        PersonType,
        OrganizationType,
        HandleType,
        PartyStatementType,
        AddressType,
        CircleType,
        CircleMemberType,
        SameAsStatementType,
        SameAsPairType,
        CertainSameAsPairType,
        MergeFieldValuesType,
        DuplicateSetPreviewType,
        DuplicateSetOutcomeType,
        PeopleWorkbenchScope,
        PeopleWorkbenchType,
        RelationshipKindType,
        PartyRelationshipType,
        DirectoryType,
        ContactFolderType,
        *_RESOURCE_TYPES,
    ],
}


schemas = {
    "public": {
        **_PARTIES_SCHEMA_BUCKET,
    },
    "console": {
        **_PARTIES_SCHEMA_BUCKET,
        "subscription": [
            changes(Party, field="partyChanged"),
            changes(Handle, field="handleChanged"),
            changes(Directory, field="directoryChanged"),
            changes(Circle, field="circleChanged"),
            changes(CircleMember, field="circleMemberChanged"),
            changes(Relationship, field="relationshipChanged"),
        ],
        "type_extensions": [PartyTags, PersonTags, OrganizationTags, HandleTags],
        "input_extensions": [
            *tags_input_extensions(_PARTY_RESOURCE),
            *tags_input_extensions(_PERSON_RESOURCE),
            *tags_input_extensions(_ORGANIZATION_RESOURCE),
        ],
    },
}
