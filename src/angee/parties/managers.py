"""Managers that own the directory-sync write path for parties.

A directory backend parses a source into neutral ``ParsedContact`` and
``ParsedOrganization`` rows; these managers turn one into a ``Party`` (a
``Person`` or an ``Organization``) and its ``Handle`` / ``PartyStatement`` /
``Address`` / ``Relationship`` rows. A contact is keyed by the external key of
its observed RecordLink, handles dedupe on
``(platform, value)``, and ``handle_count`` plus the resolved ``Handle.party`` are
maintained here in the same transaction — so every directory source shares one
write path (the map lives on the models, not in each backend) and a re-sync
converges instead of duplicating. The sync runs under ``system_context``, so
``created_by`` is set explicitly to the directory owner; a new party's owner
follows it.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum
from functools import partial
from itertools import batched, chain, combinations
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Self, TypedDict, cast

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.core.exceptions import ValidationError
from django.db import DatabaseError, DataError, IntegrityError, connection, models, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    TextField,
    Value,
    When,
    prefetch_related_objects,
)
from django.db.models.functions import Coalesce, NullIf
from django.db.models.lookups import Exact
from django.utils import timezone
from django.utils.crypto import salted_hmac
from phonenumbers import PhoneNumberMatcher
from pydantic import ValidationError as PydanticValidationError
from rebac import (
    PermissionDenied,
    actor_context,
    check_new,
    current_actor,
    share_id_sets,
    system_context,
)
from rebac.actors import is_sudo, to_subject_ref
from rebac.field_visibility import redacted_fields
from rebac.resources import model_resource_type

from angee.base.email_addresses import ADDRESS_WHITESPACE, require_unpadded_address
from angee.base.fields.identity import SqidField
from angee.base.hooks import resolve_hooks
from angee.base.identity import public_data_id_field
from angee.base.lineage import concrete_child, most_derived_concrete
from angee.base.models.identity import instances_from_public_ids, public_id_for, public_id_of
from angee.base.models.timestamps import auto_now_stamps
from angee.base.models.trash import ArchiveQuerySet
from angee.base.pagination import clamp_page_size
from angee.base.permissions import actor_user_id, reader_queryset
from angee.base.querysets import MergeableQuerySet, by_key, query_batch_size, row_lock_queryset
from angee.base.refs import generic_pointer_model
from angee.base.serialization import canonical_json
from angee.base.signals import MutedChanges, mute_changes, publish_change
from angee.base.transactions import is_lock_conflict
from angee.integrate.errors import IntegrationError
from angee.integrate.models import IntegrationLifecycle, IntegrationManager
from angee.integrate.states import LinkStatus, StreamDirection, StreamKind
from angee.parties.backends import (
    CONTACTS,
    AvatarReport,
    ParsedAddress,
    ParsedContact,
    ParsedOrganization,
    ParsedPhoto,
    payload_created_at,
)
from angee.parties.domains import GENERIC_EMAIL_DOMAINS
from angee.provenance.context import changeset
from angee.provenance.contrib.angee.managers import AngeeHistoryManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet
from angee.provenance.evidence import EvidenceReference
from angee.provenance.statements import (
    SourceKind,
    StatementQuerySet,
    StatementSourceMixin,
    StatementSubjectManager,
    StatementSubjectQuerySet,
)
from angee.storage.exceptions import UploadTooLarge, UploadTypeRefused

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

    from angee.integrate.models import RecordLink
    from angee.parties.connections import ParsedConnection
    from angee.parties.mixins import PartyStatementMixin
    from angee.parties.models import Directory, Folder, Handle, Organization, Party, Person, Relationship

logger = logging.getLogger(__name__)

_DISPLAY_OWN_AVATAR = "_display_own_avatar"
"""Where a page's prefetch parks each party's own avatar the actor can read."""
_DISPLAY_AVATAR_HANDLES = "_display_avatar_handles"
"""Where a page's prefetch parks each party's ranked handles with an avatar the actor can read."""

class Signing(NamedTuple):
    """One sender's signature fragment: the evidence signature mining reads.

    A downstream addon contributes these through ``ANGEE_PARTIES_SIGNING_PROVIDERS``;
    parties reads no other addon's models.
    """

    fragment_hash: str
    text: str
    sender_id: Any
    party_id: Any
    """The sender's resolved party, or ``None``."""
    owner_id: Any
    """The creator of the mail the fragment came from: the user whose parties it may suggest into."""


class DisplayAvatarPrefetches(NamedTuple):
    """The reads :meth:`PartyManager.display_avatar` batches for a page of parties."""

    own: Prefetch
    """Each party's own avatar, when the actor can read it."""
    handles: Prefetch
    """Each party's ranked handles with an avatar the actor can read, avatar loaded."""


IDENTITY_BASIS_DIGEST = "angee.parties.identity_basis"
"""The purpose of an identity review's digest (:attr:`IdentityBasis.facts_hash`); fixed: issued digests rely on it."""
DUPLICATE_SET_DIGEST = "angee.parties.duplicate_set"
"""The purpose of a batch merge set's digest (:attr:`DuplicateSetPreview.digest`)."""


def keyed_facts_digest(purpose: str, facts: Any) -> str:
    """A keyed digest of facts a reader was shown, to compare later under a lock.

    ``purpose`` is Django's ``salted_hmac`` key salt: each purpose derives its
    own key from the site secret, so a digest issued for one purpose never
    stands for another over the same facts, and a client holding a digest
    cannot confirm a guess of what it covers.
    """

    return salted_hmac(purpose, canonical_json(facts), algorithm="sha256").hexdigest()


@dataclass(frozen=True, slots=True)
class IdentityBasis:
    """One Party identity read: the actor-visible facts and the complete basis.

    ``current`` is safe to show the reading actor. ``complete`` may contain rows
    that actor cannot read; it is never shown and only anchors expected-state
    checks through :attr:`facts_hash`.
    """

    party: Any
    current: dict[str, Any]
    complete: dict[str, Any]

    @property
    def facts_hash(self) -> str:
        """Keyed digest of the complete basis; it cannot confirm guesses of hidden rows."""

        return keyed_facts_digest(IDENTITY_BASIS_DIGEST, self.complete)


class _HandleSenderName(TypedDict):
    _sender_name: str


class SelectionDuplicateSets(NamedTuple):
    """The duplicate sets among records a person selected (:meth:`PartyManager.selection_duplicate_sets`)."""

    sets: tuple[tuple[str, ...], ...]
    """Each set's members by public id, as selected; a set over the member cap is kept whole, and refused."""
    left_out: int
    """Selected records in no set: no duplicate of theirs is selected (or they are not the reader's to read)."""
    explicit: bool = False
    """No pair was found among three to ten selected records: the whole selection is one set, as selected."""


class SameAsReviewCounts(NamedTuple):
    """How many pairs a reader may review, and how many are certain (:meth:`PartyManager.same_as_review_counts`)."""

    pairs: int
    certain: int
    capped: bool = False
    """The count stopped at its cap: more pairs than ``pairs``, and possibly more certain ones."""


class HolderRepair(NamedTuple):
    """What a holder repair did (:meth:`HandleManager.resolve_stale_owners`)."""

    stated: int
    """Holders written onto their row that the ``stored_holder`` rule now states."""
    confirmed: tuple[Any, ...]
    """Handles whose confirmed holder was left as it is, for a person to confirm."""
    contested: tuple[Any, ...]
    """Handles whose holder was left as it is because another party's applied statement stands on the row."""
    resolved: int = 0
    """Holders whose statements no longer decided them, re-resolved."""
    remaining: int = 0
    """Holders a capped run left for the next one, at most this many (``limit``)."""


class HandleQuerySet[HandleT: Handle](MergeableQuerySet[HandleT], AngeeHistoryQuerySet[HandleT]):
    """Handle read scopes over the Angee base."""

    def address_twins(self, *, family: Any, key: Any, created_by_id: Any, exclude_pk: Any) -> Self:
        """Return the resolved handles naming the same address in its creator's partition, held by a live party.

        The normalized-twin rule's one read, for one handle or, given ``OuterRef``
        values, for a set of them: a canonical handle of the same
        ``Handle.address_family`` and person-matching key, created by the same user,
        resolved to a party that user owns and that is neither trashed nor merged
        away (a handle keeps pointing at a trashed party until it is restored).
        ``exclude_pk`` leaves the asking handle out.
        """

        return (
            self.held_in_partition(created_by_id)
            .alias(_address_family=self.model.address_family_expression())
            .filter(_address_family=family, normalized_value=key)
            .exclude(pk=exclude_pk)
        )

    def held_in_partition(self, created_by_id: Any) -> Self:
        """Return the canonical handles ``created_by_id`` created, resolved to a live party that user owns.

        The suggesters' partition: a handle's party is evidence for its creator's
        other handles only while that user owns the party and it is neither
        trashed nor merged away (a handle keeps pointing at a trashed party until
        it is restored).
        """

        return self.canonical().filter(
            created_by_id=created_by_id,
            party__owner_id=created_by_id,
            party__is_trashed=False,
            party__merged_into__isnull=True,
        )

    def at_domain(self, domain: str) -> Self:
        """Return the email handles among these whose address is at ``domain``, in any spelling the rule joins.

        The stored person-matching key ends with the address's domain in the
        domain-spelling rule's one spelling (``Handle.normalize_email_domain``), so
        ``domain`` is read through the same rule; a provider's aliases are at their
        domain too. An empty ``domain`` names no handle. Existing filters and actor
        scope are preserved.
        """

        key = self.model.normalize_email_domain(domain)
        if not key:
            return self.none()
        return self.filter(platform=self.model.Platform.EMAIL, normalized_value__endswith="@" + key)

    def held(self, platform: str, value: str) -> Self:
        """Return matching handles with a nonempty party link: the party each resolves to, confirmed or not.

        A directory or an import that states an address links it to its party
        without anyone confirming the link (:meth:`confirmed` narrows to those a
        person or a seed did). Value comparison follows the platform's persisted
        normalization rule. Existing filters and actor scope are preserved.
        """

        return self.filter(
            platform=platform, normalized_value=self.model.normalize_value(platform, value), party__isnull=False,
        )

    def confirmed(self, platform: str, value: str) -> Self:
        """Return the matching handles (:meth:`held`) whose party link is confirmed."""

        return self.held(platform, value).filter(party_link_confirmed=True)

    def with_sender_name(self) -> HandleQuerySet[WithAnnotations[HandleT, _HandleSenderName]]:
        """Select each readable handle's confirmed, readable party/envelope name.

        Explicit actor scopes keep elevated parents from exposing directory
        identities. Empty strings follow the same fallback as absent values.
        """

        actor = self.actor() or current_actor()
        handles = self.with_actor(actor).scoped() if actor is not None else self.none()
        return handles.annotate(_sender_name=handles.sender_name_expression())

    def sender_name_expression(self, prefix: str = "") -> Coalesce:
        """Project the name rule onto an already-readable handle or handle join.

        Callers authorize the handle population; the party fallback keeps its
        own read gate. Prefix follows Django relation paths, including ``__``.
        A merged handle names its survivor's party, since messages and
        recipients stay on the handle they used; its envelope name is its own.
        """

        actor = self.actor() or current_actor()
        party_model = apps.get_model("parties", "Party")
        party_id = MergeableQuerySet.survivor_field(prefix, "party_id", ref=OuterRef)
        party_name = party_model.objects.filter(pk=party_id).readable_scalar_subquery("display_name", actor=actor)
        confirmed = MergeableQuerySet.survivor_field(prefix, "party_link_confirmed")
        return Coalesce(
            NullIf(
                Case(
                    When(Exact(confirmed, True), then=party_name),
                    default=Value(None),
                    output_field=TextField(),
                ),
                Value(""),
            ),
            NullIf(f"{prefix}display_name", Value("")),
            f"{prefix}value",
            Value(""),
            output_field=TextField(),
        )

    def resolved_confidence_expression(self) -> Any:
        rows = (
            apps.get_model("parties", "Party")
            .objects.handle_statements()
            .for_reader(self.actor() or current_actor())
            .applied()
            .filter(subject_id=OuterRef("party_id"), handle_id=OuterRef("pk"))
        )
        return Subquery(rows.values("confidence")[:1])

    def stored_holders(self) -> Self:
        """Live handles whose holder no current statement names: written onto the row, never stated.

        ``party`` is the projection of the winning applied handle statement
        (:meth:`~angee.parties.models.Handle.resolve`). A holder a row carries with
        no statement behind it (a resource row, an older write) is no candidate,
        so the next resolution of the handle, such as a claim stated on it, clears
        it. A trashed holder is one still; a merged-away holder is named through
        its survivor. A holder some statement names, withdrawn or below review
        confidence, is not stored but stale: resolution owns it.
        """

        named = (
            apps.get_model("parties", "Party")
            .objects.handle_statements()
            .filter(handle_id=OuterRef("pk"), subject_id=MergeableQuerySet.survivor_id("party__", ref=OuterRef))
        )
        return self.filter(merged_into__isnull=True, party__isnull=False).exclude(Exists(named))

    @staticmethod
    def _identity_of(user_id: Any) -> Q:
        """The user's own handles: controlled by them or confirmed on their Person."""
        own = Q(controller_id=user_id)
        identity = apps.get_model("parties", "Party").objects.identity_for_user_id(user_id)
        if identity is not None:
            own |= Q(party=identity, party_link_confirmed=True)
        return own

    def identity_of(self, user_id: Any) -> Self:
        """Keep only the user's own handles: controlled by them or confirmed on their Person."""

        return self.none() if user_id is None else self.filter(self._identity_of(user_id))

    def excluding_identity_of(self, user_id: Any) -> Self:
        """Drop the user's own handles: controlled by them or confirmed on their Person."""

        return self if user_id is None else self.exclude(self._identity_of(user_id))


_HandleManagerBase = AngeeHistoryManager.from_queryset(HandleQuerySet)


class ValueOwned(ValidationError):
    """Another live email handle owns this address's spelling key; a second live handle of it is not kept.

    ``Handle.save`` raises it on ``value`` before it writes (``Handle.value_owner``).
    """


class KeyRepair(NamedTuple):
    """What a key repair did (:func:`repair_keys`: ``renormalize_handles``, ``renormalize_domains``)."""

    saved: int
    """Rows whose keys were saved again (a handle's with its rule's version beside them), the folded ones included."""
    failed: int = 0
    """Rows whose save or fold met an error of their own data (:data:`REPAIR_ROW_ERRORS`): logged with the error, left
    as they were, and still behind."""
    remaining: int = 0
    """Rows still behind when the run ended: the failed and refused ones, and those a capped run did not reach."""
    folded: int = 0
    """Live email handles that spelled the address of another, folded into the older one and kept as redirects."""
    refused: int = 0
    """Live email handles that spell an address another handle owns and whose fold the merge refused: logged,
    left live and unkeyed, and still behind."""


REPAIR_BATCH: int = 500
"""The most rows a key repair (:func:`repair_keys`) locks and saves in one transaction; the next batch continues."""

REPAIR_ROW_ERRORS: tuple[type[DatabaseError], ...] = (IntegrityError, DataError)
"""The errors a key repair (:func:`repair_keys`) counts as one row's own: the row's data refused by the database.

They are Django's errors that leave the connection usable, so the row's savepoint is rolled back and the batch goes on.
Any other error stops the run.
"""


class KeyRepairOutcome(StrEnum):
    """What a key repair's handler did with one row (:func:`repair_keys`)."""

    SAVED = "saved"
    """The row's keys were saved again."""
    FOLDED = "folded"
    """The row was folded into the handle owning its address, and saved: it counts as saved too."""
    REFUSED = "refused"
    """The merge refused the row's fold; it was logged and stays behind."""
    DEFERRED = "deferred"
    """The row is handed by key to the repair's ``deferred`` handler once its batch commits."""
    CURRENT = "current"
    """Nothing to do: the row was gone or already current, keyed by another process meanwhile."""


def repair_keys(
    rows: models.QuerySet[Any],
    resave: Callable[[Any], KeyRepairOutcome],
    *,
    reason: str,
    limit: int | None = None,
    read: Sequence[str] = (),
    stale: Callable[..., bool] | None = None,
    deferred: Callable[[Any], KeyRepairOutcome] | None = None,
) -> KeyRepair:
    """Write again, row by row, the rows whose save-derived keys are not their rule's; say what the run did.

    The walk every key repair shares. ``rows`` are the candidates, ordered by
    key; when ``stale`` is given, the columns ``read`` names are read with each
    key and only a row ``stale(*values)`` holds for is taken. They are taken in
    key batches of at most :data:`REPAIR_BATCH` (within the database's
    parameter budget), each batch in one transaction, each row re-read under its
    row lock and handed to ``resave`` in a savepoint of its own, as the named
    system work ``reason``, entered when the first row needs it: a run with
    nothing stale writes nothing, not even the elevation's audit row. The lock is
    PostgreSQL's ``FOR NO KEY UPDATE`` (``row_lock_queryset(no_key=True)``): a
    key repair writes no column another row's foreign key references (no primary
    key, no column under a full unique index), so a writer inserting a row that
    references a locked one (an address of a locked party) does not wait on the
    batch. A handler says what it did
    (:class:`KeyRepairOutcome`); a ``DEFERRED`` row is handed by key to
    ``deferred`` once its batch commits, which answers the same way. A row whose
    handler meets an error of its own data (:data:`REPAIR_ROW_ERRORS`) is rolled
    back to its savepoint, logged with its traceback and counted in ``failed``;
    the rest of the backlog is still saved. Any other error stops the run at once:
    the batch or fold in progress is rolled back (a deferred fold runs after its
    batch committed, so that batch stays saved and the deferred rows after it stay
    behind) and the next run resumes, as when the batch's own lock query fails.
    A captured write with no changeset boundary open
    is one (``ChangesetRequired``): the entrypoint owns the boundary. ``limit``
    caps the rows saved, for a walk whose ``rows`` are exactly the rows behind,
    so a capped run's ``remaining`` is what they still count; with ``stale``
    the rows are candidates, and a cap is refused. Without it every batch is
    taken. No row is selected twice in one run: each batch starts after the last
    key the run read. With nothing to read, the selection is the one query the
    run issues.
    """

    if limit is not None and stale is not None:
        raise ValueError("A capped key repair needs rows that are exactly the rows behind, not candidates and stale.")
    size = min(query_batch_size(rows), REPAIR_BATCH)
    name = rows.model._meta.model_name
    saved = failed = folded = refused = 0
    last: Any = None
    elevated = False
    elevation = ExitStack()

    def tally(outcome: KeyRepairOutcome) -> None:
        nonlocal saved, folded, refused
        saved += outcome in (KeyRepairOutcome.SAVED, KeyRepairOutcome.FOLDED)
        folded += outcome == KeyRepairOutcome.FOLDED
        refused += outcome == KeyRepairOutcome.REFUSED

    with elevation:
        while limit is None or saved < limit:
            reach = size if limit is None else min(size, limit - saved)
            batch = rows if last is None else rows.filter(pk__gt=last)
            read_rows = list(batch.values_list("pk", *read)[:reach]) if read else [
                (pk,) for pk in batch.values_list("pk", flat=True)[:reach]
            ]
            if not read_rows:
                # Every candidate has been read once: the failed and refused rows are what is left behind.
                return KeyRepair(saved, failed, failed + refused, folded=folded, refused=refused)
            last = read_rows[-1][0]
            keys = [row[0] for row in read_rows if stale is None or stale(*row[1:])]
            if not keys:
                continue
            if not elevated:
                elevation.enter_context(system_context(reason=reason))
                elevated = True
            later: list[Any] = []
            with transaction.atomic():
                for row in row_lock_queryset(rows.model, no_key=True).filter(pk__in=keys).order_by("pk"):
                    try:
                        with transaction.atomic():
                            outcome = resave(row)
                    except REPAIR_ROW_ERRORS:
                        logger.exception("The keys of %s %s could not be saved again.", name, row.pk)
                        failed += 1
                        continue
                    if outcome == KeyRepairOutcome.DEFERRED:
                        later.append(row.pk)
                    else:
                        tally(outcome)
            for pk in later:
                try:
                    outcome = deferred(pk) if deferred is not None else KeyRepairOutcome.CURRENT
                except REPAIR_ROW_ERRORS:
                    logger.exception("The keys of %s %s could not be saved again.", name, pk)
                    failed += 1
                    continue
                tally(outcome)
        return KeyRepair(saved, failed, rows.count(), folded=folded, refused=refused)


class HandleManager[HandleT: Handle](_HandleManagerBase[HandleT]):
    """Factory + upsert for handles (the contact-point write path)."""

    REPAIR_LIMIT: ClassVar[int] = 500
    """The most holders one holder repair writes by default (``resolve_stale_owners``); the next run continues."""

    def for_user(self, user: Any) -> Any:
        """Return the account's self-claimed handle for internal attribution."""

        if user is None or user.pk is None:
            raise ValueError("Handle author is required.")
        # The account owner stores the email trimmed and refuses one a non-ASCII space pads (``User.save``).
        email = (user.email or "").replace("\x00", "")
        username = user.get_username().replace("\x00", "").strip()
        value = email or username or str(user.pk)
        display_name = user.get_full_name().replace("\x00", "").strip() or username or value
        return self.claim_control(
            user,
            platform=self.model.Platform.for_value(value),
            value=value,
            display_name=display_name,
            asserted_by=(
                user
                if user.source_kind == SourceKind.PERSON
                else apps.get_model("parties", "Party").objects.rule_source("source_sender")
            ),
        )

    def clean_identity(self, *, platform: str, value: str, external_id: str = "") -> None:
        """Validate an identity as :meth:`upsert` lands it, without a write.

        Runs the platform, value, person-matching key, spelling key and
        external-id field validators and raises the ``ValidationError`` keyed by
        the failing field that ``upsert`` raises, so a caller refuses an address
        before it writes anything (a value whose lower-cased form outgrows its
        column included).
        """

        for name, identifier in {
            "platform": platform,
            "value": value,
            "normalized_value": self.model.normalize_value(platform, value),
            "spelling_key": self.model.spelling_key_of(platform, value),
            "external_id": external_id,
        }.items():
            try:
                field = self.model._meta.get_field(name)
                assert isinstance(field, models.Field)
                field.run_validators(identifier)
            except ValidationError as error:
                raise ValidationError({name: error}) from error

    def upsert(
        self,
        *,
        platform: str,
        value: str,
        created_by_id: Any = None,
        fill_only: Collection[str] = (),
        **fields: Any,
    ) -> Any:
        """Get-or-create a handle on the identity it actually has, refreshing display fields.

        A source-stable ``external_id`` (in ``fields``, when the source has one)
        is the stronger identity — the model's conditional unique key — so an
        address whose human-readable ``value`` drifts (a chat account behind a
        changed number) refreshes the existing row instead of forking a duplicate.
        :meth:`find_identity` owns which existing row the identity lands on,
        including the convergence of a ``@lid`` and its phone JID on the row that
        owns the value, and any letter case or domain spelling of an email address
        on its one live handle, which keeps the spelling first written as its
        ``value``; only when it finds none does this create one, and a concurrent
        insert of the same identity lands where it did (a unique collision, or the
        handle's refusal of a second live handle of an address, ``ValueOwned``). A
        pre-check, never a failed save, keeps a value collision out of the caller's
        transaction. The value-keyed path never rewrites ``external_id`` (it is
        not the key it matched on). Rewriting ``value`` behind a matched
        ``external_id`` is the one change of a write-once key
        (``Handle.immutable_fields``) this verb makes, and only when the address
        moved: another spelling of the row's own address rewrites nothing
        (``Handle.is_spelling_of``). It never changes ``platform`` or ``external_id``, and
        it rewrites nothing when another row already holds the new address (a
        spelling merged into the matched row): the call then lands on the matched
        row, which keeps its address. Only a moved address costs that extra read.
        An ``external_id`` given as a number is matched and stored as its text.

        ``created_by_id`` stamps the creator, who holds the handle's access. Control
        is deliberately excluded from the generic refresh loop; :meth:`claim_control`
        writes it and handle folding carries a merged alias's controller onto a handle
        without one, so a routine upsert cannot silently move an account between users.
        The holder is refused too: it is the projection of the winning statement, so a
        source states the link (``Party.objects.assert_handle``) and resolution writes it.
        A hit writes no key: ``Handle.save`` derives the keys whenever ``value``
        changes, and the key repair (:meth:`renormalize_handles`) keys a row stored
        under an earlier rule. Display fields refresh
        on every hit; blank values never clobber, and a field named in ``fill_only``
        is written only while the handle's own value is blank, so a name a person
        typed fills a handle that has none and never renames a shared one. Source
        display text is truncated to its field limit; identifiers are validated
        (:meth:`clean_identity`) without changing their meaning.
        """

        if "controller" in fields or "controller_id" in fields:
            raise TypeError("Handle control must be written through claim_control().")
        if {"party", "party_id", "party_link_confirmed"}.intersection(fields):
            raise TypeError("Handle.party is resolved from statements: state it with Party.objects.assert_handle().")
        if {"spelling_key", "normalized_value", "normalized_version"}.intersection(fields):
            raise TypeError("Handle.spelling_key, normalized_value and their version are maintained by Handle.save().")
        external_id = str(fields.get("external_id") or "")
        if "external_id" in fields:
            # Matched and stored as text: an account id a source gives as a number is that id.
            fields["external_id"] = external_id
        self.clean_identity(platform=platform, value=value, external_id=external_id)
        for name in ("display_name", "label"):
            if fields.get(name):
                field = self.model._meta.get_field(name)
                assert isinstance(field, models.Field) and field.max_length is not None
                fields[name] = fields[name][: field.max_length]
        handle = self.find_identity(platform=platform, value=value, external_id=external_id)
        if handle is None:
            try:
                # A savepoint isolates the insert, so the caller's transaction stays usable.
                with transaction.atomic():
                    return self.create(platform=platform, value=value, created_by_id=created_by_id, **fields)
            except (IntegrityError, ValueOwned):
                # A concurrent writer created this identity, or a spelling of it, first: land where it did.
                handle = self.find_identity(platform=platform, value=value, external_id=external_id)
                if handle is None:
                    raise
        if (
            external_id
            and handle.external_id == external_id
            and not handle.is_spelling_of(value)
            and (platform, value) not in self.find_identities([(platform, value)])
        ):
            # The source's stable id matched: the address behind it moved, and the row follows it.
            self._refresh(handle, {"value": value, **fields}, fill_only=fill_only, allow_immutable=("value",))
        else:
            # The value or another spelling of it matched, not the external id, or another row holds the address the
            # id's row would move to (a spelling merged into it): never rewrite a key here.
            refresh = {name: val for name, val in fields.items() if name != "external_id"}
            self._refresh(handle, refresh, fill_only=fill_only)
        return handle

    def reidentify(
        self, handle: Any, *, expected_value: str, value: str, display_name: str = "", dry_run: bool = False,
    ) -> tuple[bool, bool] | None:
        """Rewrite a canonical handle or fold it into the existing value owner.

        This is admitted system work, like the native fold it composes. The
        rewrite changes ``value``, a write-once key (``Handle.immutable_fields``),
        and its one save holds that allowance; a fold changes neither row's keys.
        Return ``(folded, name_filled)``; a gone/redirected/changed source is a
        stale request and returns None. Source and target Handles are locked in
        canonical identity order before Parties and their statements. A value
        created during a rewrite is retried after releasing the failed attempt's
        locks, so the same order holds for its subsequent fold. ``dry_run``
        validates the same locked source and projected survivor without business
        or provenance mutations or merge signals. Native elevated-read audit
        records remain expected. Its result describes current facts, not a reservation.
        """

        if not is_sudo():
            raise PermissionDenied("Handle identity rewrites require an admitted system boundary.")
        while True:
            try:
                with transaction.atomic():
                    source = self.model.system_queryset().filter(pk=handle.pk).first()
                    if source is None or source.merged_into_id is not None or source.value != expected_value:
                        return None
                    target = self.find_identity(platform=source.platform, value=value)
                    ids = (source.pk, target.pk) if target is not None else (source.pk,)
                    handles, _parties = apps.get_model("parties", "Party").objects.lock_identity_rows(
                        party_ids=(), handle_ids=ids,
                    )
                    source = handles.get(source.pk)
                    if source is None or source.merged_into_id is not None or source.value != expected_value:
                        return None
                    if target is not None and target.pk != source.pk:
                        target = handles[target.pk]
                        if target.merged_into_id is not None:
                            continue
                        if dry_run:
                            target.validate_merge([source])
                            carried = target.merge_values([source])
                            return True, bool(display_name and not carried.get("display_name", target.display_name))
                        kept = target.fold([source])
                        folded = True
                    else:
                        if dry_run:
                            return False, bool(display_name and not source.display_name)
                        source.value = value
                        source.allow_immutable_save("value")
                        source.save(update_fields=("value", "updated_at"))
                        kept, folded = source, False
                    named = bool(display_name and not kept.display_name)
                    if named:
                        kept.display_name = display_name
                        kept.save(update_fields=("display_name", "updated_at"))
                    return folded, named
            except (IntegrityError, ValueOwned):
                target = self.find_identity(platform=handle.platform, value=value)
                if target is None or target.pk == handle.pk:
                    raise

    def find_identity(self, *, platform: str, value: str, external_id: str = "") -> Any | None:
        """Return the existing handle :meth:`upsert` lands an identity on, or ``None`` when it would create one.

        The ``external_id`` match wins, unless its ``value`` is no spelling of the
        reported one (``Handle.is_spelling_of``, computed from the row's ``value``) and the
        reported address lands on a contact point a different row already owns
        (:meth:`find_identities`): a WhatsApp ``@lid`` handle whose sender resolved
        to an ``+E164`` a phone-JID handle holds. The value *is* the contact point,
        so that owner wins, as it does when no row has the external id; it keeps
        its own ``external_id`` (the other source's idempotency key), and the moved
        row keeps its old value for the offline backfill to merge. Without an
        external id, :meth:`find_identities`' rule. Read-only, so a verb that must
        never create a handle shares this rule.
        """

        if not external_id:
            return self.find_identities([(platform, value)]).get((platform, value))
        handle = self.filter(platform=platform, external_id=external_id).first()
        if handle is None or not handle.is_spelling_of(value):
            owner = self.find_identities([(platform, value)]).get((platform, value))
            if owner is not None:
                return owner
        return handle.canonical() if handle is not None else None

    def find_identities(self, identities: Iterable[tuple[str, str]]) -> dict[tuple[str, str], Any]:
        """Return the handle each ``(platform, value)`` lands on, for the identities that have one, keyed as asked:
        :meth:`find_identity_owners`, each resolved to its merge survivor (``canonical``, a read only for a merged
        row)."""

        return {identity: owner.canonical() for identity, owner in self.find_identity_owners(identities).items()}

    def find_identity_owners(self, identities: Iterable[tuple[str, str]]) -> dict[tuple[str, str], Any]:
        """Return the row owning each ``(platform, value)``, live or merged away, before its merge redirect.

        :meth:`find_identity`'s rule without an external id, for many identities in
        one read: the row owning ``(platform, value)``; else, for an email address,
        the live handle owning its spelling key (``Handle.spelling_key_of``: any
        letter case or domain spelling of a stored address), else the oldest
        merged-away row owning it. :meth:`find_identities` resolves each to the
        handle it lands on; a caller that also needs the row an address named,
        merged away or not, reads this. Read-only, for a caller that resolves a whole batch (a
        sync page's attendees) at once. Each platform's values are one arm naming
        that platform (the email arm is ``Handle.spellings_filter``), so an index
        serves every arm.
        """

        values: defaultdict[str, set[str]] = defaultdict(set)
        for platform, value in identities:
            values[platform].add(value)
        if not values:
            return {}
        email = self.model.Platform.EMAIL
        match = Q()
        for platform, spelled in sorted(values.items()):
            if platform == email:
                match |= self.model.spellings_filter(spelled)
            else:
                match |= Q(platform=platform, value__in=sorted(spelled))
        rows = list(self.filter(match))
        exact: dict[tuple[str, str], Any] = {(str(row.platform), row.value): row for row in rows}
        owners: dict[str, Any] = {}
        # The live owner of a key first, then the oldest merged-away one: a spelling of an address merged away lands
        # on its survivor. Only email rows carry a key.
        for row in sorted(rows, key=lambda row: (row.merged_into_id is not None, _age(row))):
            if row.spelling_key:
                owners.setdefault(row.spelling_key, row)
        found = {}
        for platform, spelled in values.items():
            for value in spelled:
                owner = exact.get((platform, value)) or owners.get(self.model.spelling_key_of(platform, value))
                if owner is not None:
                    found[(platform, value)] = owner
        return found

    @staticmethod
    def _refresh(
        handle: Any,
        fields: dict[str, Any],
        *,
        fill_only: Collection[str] = (),
        allow_immutable: Collection[str] = (),
    ) -> None:
        """Apply the non-blank ``fields`` that differ; one save, only when dirty.

        A field named in ``fill_only`` is applied only while the handle's stored
        value is blank: when the loaded handle shows it blank, the row is locked
        and read again first, so a value another transaction has just written is
        kept rather than overwritten (and the handle given that value). Only that
        fill pays for the lock. ``allow_immutable`` names the write-once keys
        (``Handle.immutable_fields``) the calling verb may change: the one save that
        applies them holds that allowance, and the handle's guard refuses any other.
        Adapter-owned metadata merges key-wise so refreshing one identifier does not
        erase another adapter's retained identifiers. Assertion provenance belongs to
        statements, independently of this transport metadata.
        """

        merged = fields.get("metadata")
        if isinstance(merged, dict):
            current = handle.metadata if isinstance(handle.metadata, dict) else {}
            fields = {**fields, "metadata": {**current, **merged}}
        dirty = [
            name for name, new in fields.items()
            if new and getattr(handle, name, None) != new and not (name in fill_only and getattr(handle, name, None))
        ]
        filling = [name for name in dirty if name in fill_only]
        if not dirty:
            return
        with transaction.atomic() if filling else nullcontext():
            if filling:
                stored = row_lock_queryset(type(handle)).get(pk=handle.pk)
                for name in filling:
                    if value := getattr(stored, name, None):
                        setattr(handle, name, value)
                        dirty.remove(name)
            if dirty:
                for name in dirty:
                    setattr(handle, name, fields[name])
                handle.allow_immutable_save(*(name for name in dirty if name in allow_immutable))
                handle.save(update_fields=[*dirty, "updated_at"])

    def claim_control(
        self,
        user: Any,
        *,
        platform: str,
        value: str,
        asserted_by: Any = None,
        evidence: Iterable[Any] = (),
        display_name: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        """Record ``value`` as the account handle ``user`` controls and their normal identity claim.

        The one verb the connect flows (OIDC login, CardDAV/OAuth connect) call for
        the signed-in user's own address. It writes BOTH facts the model separates:
        the **control** fact (:attr:`Handle.controller` — this user sends/syncs as the
        address) and the **identity** fact (a normal-rank :class:`PartyStatement` to the
        user's own :class:`~angee.parties.models.Person`, so the address resolves to
        them). Directory *contacts'* handles get neither. Idempotent.

        A claim is contested when another user already controls the row. The
        existing controller is never replaced; instead the competing user's
        identity link is recorded unconfirmed at ``0.3`` confidence and returned
        for later review. The identity statement would move the address like a
        confirmation does, so where someone holds the address whom the
        statement's author may not take it from (``PartyManager.holding_blocker``:
        an account's own sign-in address is always its own), the identity link is
        stated as a claim for review at ``Party.CLAIM_CONFIDENCE``, as a contact
        states an address someone else holds, and control stays as it is. Neither
        contested path refuses or touches the handle's display fields: signing in
        and connecting never settle who holds an address. The whole decision is
        atomic and row-locked.
        """

        evidence = tuple(evidence)
        author = asserted_by or user
        person_model = apps.get_model("parties", "Person")
        link_owner = apps.get_model("parties", "Party").objects
        with (
            system_context(reason="parties.handle.claim_control"),
            transaction.atomic(),
        ):
            handle = self.upsert(platform=platform, value=value, created_by_id=user.pk)
            handles, _parties = link_owner.lock_identity_rows(
                party_ids=(),
                handle_ids=(handle.pk,),
            )
            handle = handles[handle.pk]
            person = person_model.objects.for_user(user)
            controlled = handle.controller_id is not None and handle.controller_id != user.pk
            held = (
                not controlled
                and handle.party_id != person.pk
                and StatementSourceMixin.source_kind_for(to_subject_ref(author)) == SourceKind.PERSON
                and link_owner.holding_blocker(person, handle, author=author) is not None
            )
            if controlled or held:
                link_owner.assert_handle(
                    person,
                    handle,
                    confidence=0.3 if controlled else link_owner.model.CLAIM_CONFIDENCE,
                    asserted_by=author,
                    evidence=evidence,
                )
                return handle
            handle = self.upsert(
                platform=platform,
                value=value,
                created_by_id=user.pk,
                display_name=display_name,
                metadata=metadata or {},
            )
            if handle.controller_id is None:
                handle.controller = user
                handle.save(update_fields=["controller", "updated_at"])
            link_owner.assert_handle(
                person,
                handle,
                confidence=1.0,
                asserted_by=author,
                evidence=evidence,
            )
        return handle

    def state_stored_holders(self, handles: Iterable[Any] | None = None, *, limit: int | None = None) -> HolderRepair:
        """State each stored holder's link as the ``stored_holder`` rule, so resolution keeps it; return what it did.

        A holder no current statement names (:meth:`HandleQuerySet.stored_holders`)
        gains that rule's normal statement at full confidence, with the handle as its
        evidence, as named system work rechecked under the identity locks; a
        merged-away holder is stated for its survivor. Three holders are left as
        they are, so the repair moves no address and clears no confirmation. A
        trashed one: resolution ignores a trashed party, so stating its link would
        clear the row; the repair after a restore states it. A confirmed one,
        reported: only a person or a seed states the preferred link that keeps the
        flag, and the rule's normal statement would clear it. A contested one,
        reported, on a row where another live party's applied statement stands: the
        rule is the last kind the handle aspect ranks (below a person, a system of
        record, a directory and an import, above kinds it does not list), so that
        party would take the address. A run states at most ``limit`` holders and
        counts the ones it did not reach as ``remaining``.

        ``handles`` are resource rows a load just wrote, and the holder each names
        is the seed's word. What an earlier load stated for a holder a row no
        longer names is withdrawn first, else the old holder would take the address
        back, or stay linked beside the new one and be proposed as the same person;
        then each named holder no standing statement names is stated. Idempotent.
        """

        party_model = apps.get_model("parties", "Party")
        statements = party_model.objects.handle_statements()
        stated = 0
        remaining = 0
        confirmed: list[Any] = []
        contested: list[Any] = []
        with system_context(reason="parties.handle.state_stored_holders"):
            if handles is None:
                pending = list(self.stored_holders().order_by("pk").values_list("pk", "party_id"))
                naming = statements
            else:
                seeded = {row.pk: row.party_id for row in handles}
                self._withdraw_moved_holders(seeded)
                pending = sorted((pk, party_id) for pk, party_id in seeded.items() if party_id is not None)
                naming = statements.filter(status=statements.model.StatementStatus.ASSERTED)
            survivors = party_model.canonical_ids({party_id for _pk, party_id in pending})
            competing = statements.applied().filter(subject__is_trashed=False)
            source = None
            for index, (pk, party_id) in enumerate(pending):
                if limit is not None and stated >= limit:
                    remaining = len(pending) - index
                    break
                holder = survivors.get(party_id, party_id)
                with transaction.atomic():
                    locked, parties = party_model.objects.lock_identity_rows(party_ids=(holder,), handle_ids=(pk,))
                    row = locked.get(pk)
                    party = parties.get(holder)
                    if (
                        row is None
                        or party is None
                        or party.is_trashed
                        or (handles is None and row.party_id != party_id)
                        or naming.filter(handle_id=pk, subject_id=holder).exists()
                    ):
                        continue
                    if row.party_link_confirmed:
                        confirmed.append(pk)
                        continue
                    if competing.filter(handle_id=pk).exclude(subject_id=holder).exists():
                        contested.append(pk)
                        continue
                    source = source or party_model.objects.rule_source("stored_holder")
                    party_model.objects.assert_handle(party, row, asserted_by=source, evidence=[row])
                stated += 1
        return HolderRepair(stated, tuple(confirmed), tuple(contested), remaining=remaining)

    @staticmethod
    def _withdraw_moved_holders(holders: Mapping[Any, Any]) -> int:
        """Withdraw the ``stored_holder`` rule's statements on these handles for anyone but each one's holder."""

        party_model = apps.get_model("parties", "Party")
        source = apps.get_model("provenance", "Rule")._base_manager.filter(key="parties.stored_holder").first()
        if not holders or source is None:
            return 0
        survivors = party_model.canonical_ids({party_id for party_id in holders.values() if party_id is not None})
        stance = party_model.statements.model
        standing = (
            stance._base_manager.filter(
                aspect="handle", asserted_by=str(to_subject_ref(source)), superseded__isnull=True,
            )
            .exclude(status=stance.StatementStatus.WITHDRAWN)
            .values_list("subject_id", "handle_id")
        )
        moved = {
            (subject_id, handle_id)
            for subject_id, handle_id in standing.filter(handle_id__in=sorted(holders))
            if subject_id != survivors.get(holders[handle_id], holders[handle_id])
        }
        if not moved:
            return 0
        kept = [
            {"subject": subject_id, "aspect": "handle", "handle": handle_id}
            for subject_id, handle_id in standing
            if (subject_id, handle_id) not in moved
        ]
        return int(party_model.statements.withdraw_unsupported(source, kept, aspect="handle"))

    def resolve_stale_owners(self, *, limit: int | None = None) -> HolderRepair:
        """Make every holder the projection of its statements again; return what was stated, left and re-resolved.

        Stored holders are stated first (:meth:`state_stored_holders`); the ones it
        leaves (trashed, confirmed, contested) keep their row as it is. A holder
        whose statements no longer decide it (a withdrawn link, a suggestion below
        review confidence) re-resolves, unless it is trashed: resolution ignores a
        trashed party and would clear its address. A run writes at most ``limit``
        holders, stated and re-resolved together, and reports the rest as
        ``remaining`` for the next run, which continues where it stopped.
        Idempotent: a second complete run states and re-resolves nothing.
        """

        repair = self.state_stored_holders(limit=limit)
        budget = None if limit is None else limit - repair.stated
        statements = apps.get_model("parties", "Party").objects.handle_statements()
        decisive = statements.applied().filter(handle_id=OuterRef("pk"), subject_id=OuterRef("party_id"))
        stale = (
            self.filter(party__isnull=False)
            .exclude(party__is_trashed=True, party__merged_into__isnull=True)
            .exclude(Exists(decisive))
            .exclude(pk__in=self.stored_holders().values("pk"))
            .order_by("pk")
        )
        resolved = 0
        for handle in stale.iterator():
            if budget is not None and resolved >= budget:
                break
            handle.resolve()
            resolved += 1
        remaining = repair.remaining
        if budget is not None and resolved >= budget:
            remaining += stale.count()
        return repair._replace(resolved=resolved, remaining=remaining)

    def renormalize_handles(self, *, limit: int | None = None) -> KeyRepair:
        """Save again every handle's keys computed under another version of their rule; return what the run did.

        ``spelling_key`` and ``normalized_value`` are what ``Handle.spelling_key_of``
        and ``Handle.normalize_value`` gave when a row was last saved, and
        ``normalized_version`` the version the rule had then. A change of the rule
        (``Handle.NORMALIZATION_VERSION``) leaves stored keys behind, the lookups
        that read keys miss those rows, and a writer that misses a row makes a
        second one. So a run takes the whole backlog; ``limit`` is for an operator
        who wants a share of it, the most rows the run saves. The run selects the
        rows whose version is not the rule's, of every platform, by the version's
        index: an earlier one, 0 for a row stored before the rule had a version, or
        a later one that newer code wrote before a rollback. Each is read again
        under its lock and its key columns alone are written as the handle derives
        them (``Handle.derived_keys``, what its save writes), with the version, so
        a row whose keys are already what the rule gives has them written again
        unchanged and leaves the selection. A repair is no edit: ``value`` is never
        written and ``updated_at`` stays as it was; a queryset update records one
        version in the row's history, in the run's changeset.

        A live email handle whose spelling key another live handle owns is one
        address with it, which the handle's save refuses to key
        (``Handle.value_owner``, ``ValueOwned``): the repair asks the same owner
        first and defers the row. After its batch commits, each deferred row is taken
        in a transaction of its own, so no transaction holds a batch's locks while
        it takes another row's and its parties'. The row and the owner are locked
        in the identity order (``PartyManager.lock_identity_rows``: handles, their
        parties, their statements) and the owner is asked again under that lock,
        since an earlier fold of the run or a person may have merged it away; a
        row no live handle shares its key with any more is saved alone. Else the
        older of the two survives (``_age``, which for a handle is key order in
        effect) and the other is folded into it (``Handle.fold``): what refers to
        the folded row moves or stays by each reference's merge policy, and the
        folded row is kept as a redirect, saved with its keys once it is read
        again. Both count in ``saved``, a fold in ``folded`` too. A fold the merge
        refuses (``Handle.validate_merge``, a merge blocker, an
        ``ANGEE_MERGE_GUARDS`` guard) writes nothing; it is logged once, without a
        traceback, naming both handles and the reason, and counted in
        ``refused``. That row stays live, unkeyed and behind: its exact value
        still finds it, every save that would key it is refused, and the next run
        tries again.

        The walk is :func:`repair_keys`, which the organization domain-key repair
        shares; this repair's own part is the selection, by the version's index,
        since a handle's keyed columns are written once and only a change of the
        rule leaves a row behind. Batches of at most :data:`REPAIR_BATCH` each
        commit on their own, so an interrupted run keeps what it saved and the next
        one resumes; no row is selected twice in one run. A row deleted before its
        lock is not there to save, one another process saved meanwhile is read at
        the rule's version and skipped, and a save or fold that meets an error of
        the row's own data is rolled back, logged with its traceback and counted in
        ``failed``. That row stays behind for the next run and the rest of the
        backlog is still saved; any other error stops the run (:func:`repair_keys`).
        With nothing behind, the selection is the one query the repair
        issues. Named system work. Idempotent: a second run saves and folds
        nothing.
        """

        version = self.model.NORMALIZATION_VERSION
        # A range on either side of the version uses its index; a plain inequality would not.
        behind = self.model._base_manager.filter(
            Q(normalized_version__lt=version) | Q(normalized_version__gt=version)
        ).order_by("pk")

        def key(handle: Any) -> KeyRepairOutcome:
            if handle.normalized_version == version:
                return KeyRepairOutcome.CURRENT
            if handle.value_owner() is not None:
                return KeyRepairOutcome.DEFERRED
            self._write_keys(handle)
            return KeyRepairOutcome.SAVED

        return repair_keys(behind, key, reason="parties.handle.renormalize", limit=limit, deferred=self._key_spelling)

    def _key_spelling(self, pk: Any) -> KeyRepairOutcome:
        """Key a row its batch deferred, folding it with the live handle that owns its spelling key; say what it did.

        ``SAVED`` when no live handle shares its key any more, ``FOLDED``,
        ``REFUSED``, or ``CURRENT`` for a row gone or saved by another process
        meanwhile (:meth:`renormalize_handles`). The owner is read first without a
        lock, to lock the pair in the identity order, then asked again under it;
        one that changed in between is locked anew.
        """

        version = self.model.NORMALIZATION_VERSION
        party_owner = apps.get_model("parties", "Party").objects
        while True:
            row = self.model._base_manager.filter(pk=pk).first()
            if row is None or row.normalized_version == version:
                return KeyRepairOutcome.CURRENT
            candidate = row.value_owner()
            with transaction.atomic():
                ids = (pk,) if candidate is None else (pk, candidate.pk)
                handles, _parties = party_owner.lock_identity_rows(party_ids=(), handle_ids=ids)
                row = handles.get(pk)
                if row is None or row.normalized_version == version:
                    return KeyRepairOutcome.CURRENT
                owner = row.value_owner()
                if getattr(owner, "pk", None) != getattr(candidate, "pk", None):
                    continue
                if owner is None:
                    self._write_keys(row)
                    return KeyRepairOutcome.SAVED
                survivor, other = sorted((row, handles[owner.pk]), key=_age)
                try:
                    survivor.fold([other])
                except ValidationError as refusal:
                    logger.warning(
                        "Handle %s spells the address of handle %s and was not folded into it: %s",
                        public_id_of(other), public_id_of(survivor), " ".join(refusal.messages),
                    )
                    return KeyRepairOutcome.REFUSED
                # The fold read both rows afresh and refreshed only the survivor: read this row again before keying it.
                self._write_keys(self.model._base_manager.get(pk=pk))
                return KeyRepairOutcome.FOLDED

    def _write_keys(self, handle: Any) -> None:
        """Write ``handle``'s key columns alone, as it derives them (``Handle.derived_keys``): no edit, one version."""

        self.model._base_manager.filter(pk=handle.pk).update(**handle.derived_keys())

    def fill_avatar(self, report: AvatarReport) -> bool:
        """Set the avatar a source reports on its handle; return whether it changed.

        The handle is the one :meth:`upsert` lands the reported identity on
        (:meth:`find_identity`), so an avatar lands where the source's messages
        did. A report for a handle that does not exist changes nothing, so a report
        never creates a handle or rewrites its identity. ``avatar=None`` clears the
        handle's avatar; bytes storage refuses as an image (empty, not a raster
        image, too large) change nothing.
        """

        with system_context(reason="parties.handle.fill_avatar"):
            handle = self.find_identity(platform=report.platform, value=report.value, external_id=report.external_id)
        if handle is None:
            return False
        avatar = None
        if report.avatar is not None:
            try:
                avatar = apps.get_model("storage", "File").objects.ingest_image(report.avatar)
            except UploadTooLarge, UploadTypeRefused:
                logger.info("A reported %s handle avatar was not an accepted image.", report.platform)
                return False
        return handle.set_avatar(avatar)

class PartyStatementQuerySet[StatementT: PartyStatementMixin](StatementQuerySet[StatementT]):
    """Party handle scopes; serving callers explicitly authorize both endpoints."""

    def handles(self) -> Self:
        return self.current().filter(aspect="handle")

    def members(self) -> Self:
        """One strongest current stance per subject/member, including weak claims."""
        representative = (
            self.model._base_manager
            .current()
            .filter(aspect="handle")
            .filter(
                subject_id=OuterRef("subject_id"),
                handle_id=OuterRef("handle_id"),
                status=self.model.StatementStatus.ASSERTED,
            )
            .order_by("-applied", *self.model.trust_ordering)
            .values("pk")[:1]
        )
        return self.filter(pk=Subquery(representative))

    def to_review(self) -> Self:
        decision = (
            self.model._base_manager
            .current()
            .filter(aspect="handle")
            .filter(
                subject_id=OuterRef("subject_id"),
                handle_id=OuterRef("handle_id"),
                status=self.model.StatementStatus.ASSERTED,
                rank=self.model.StatementRank.PREFERRED,
            )
        )
        return (
            self.handles()
            .members()
            .filter(
                status=self.model.StatementStatus.ASSERTED,
                rank=self.model.StatementRank.NORMAL,
                snak=self.model.StatementSnak.VALUE,
                confidence__lt=self.model.statement_subject_model.REVIEW_CONFIDENCE,
            )
            .exclude(Exists(decision))
        )

    def asserted(self) -> Self:
        """Publish eligible applied directory/person assertions or confirmations."""
        return (
            self.applied()
            .filter(aspect="handle")
            .filter(
                Q(rank=self.model.StatementRank.PREFERRED)
                | Q(source_kind__in=(SourceKind.DIRECTORY, SourceKind.PERSON)),
            )
        )

    def standing(self) -> Self:
        """Each party's strongest current stance on a handle, where it asserts a value: the claims that still stand.

        One row per party and handle (:meth:`members`). A claim stands whatever
        its confidence: a stance its source withdrew or a merge superseded makes
        nothing stand, and a person's dismissal outranks every claim. A caller
        that asks only who still claims what reads no evidence;
        :meth:`standing_claims` adds the records behind each.
        """

        return self.members().filter(status=self.model.StatementStatus.ASSERTED, snak=self.model.StatementSnak.VALUE)

    def standing_claims(self) -> dict[tuple[Any, Any], frozenset[EvidenceReference]]:
        """Return the handle claims among these statements that still stand, each with the records behind it.

        Keyed by ``(party id, handle id)``, for the claims :meth:`standing`
        answers. The records behind a standing claim are the evidence of each
        current stance that asserts the handle for the party, whichever source
        states it, and of the stances a merge folded under one of them: two
        parties' claims by one source collapse into one when the parties merge,
        and the records that carried the address for either still stand behind
        it. Evidence is parsed here, reference by reference, for the caller to
        compare in Python (``EvidenceReference.named_record`` says which record
        a reference names): a party and a handle share a handful of stances, and
        asking a database whether a JSON list contains an entry is not portable.
        Narrow the statements first, by handle or by party.
        """

        stance = self.model
        claims: dict[tuple[Any, Any], set[EvidenceReference]] = {
            pair: set() for pair in self.standing().order_by().values_list("subject_id", "handle_id")
        }
        if not claims:
            return {}
        asserting = Q(status=stance.StatementStatus.ASSERTED, snak=stance.StatementSnak.VALUE)
        stated = self.handles().filter(asserting).order_by()
        folded = stance._base_manager.filter(
            asserting,
            Exists(
                stated.filter(
                    subject_id=OuterRef("subject_id"),
                    handle_id=OuterRef("handle_id"),
                    asserted_by=OuterRef("asserted_by"),
                )
            ),
            aspect="handle",
            superseded__isnull=False,
            handle_id__in=stated.values("handle_id"),
        )
        for stances in (stated, folded):
            for party_id, handle_id, evidence in stances.values_list("subject_id", "handle_id", "evidence"):
                if (party_id, handle_id) in claims:
                    claims[party_id, handle_id].update(EvidenceReference.model_validate(ref) for ref in evidence)
        return {pair: frozenset(records) for pair, records in claims.items()}

class EmailBasis(StrEnum):
    """How :meth:`PartyManager.people_for_emails` found a person for an email address."""

    ACCOUNT = "account"
    """The user account with that address is the person's: they are its own Person."""
    HELD = "held"
    """The person holds the address: it is their resolved email handle."""
    CLAIM = "claim"
    """The one person a current asserted contact claim proposes the address for; no live person holds it yet."""


class EmailHolder(NamedTuple):
    """One person an email address names, and the basis it names them by.

    ``handle`` is the email handle that ties the address to the person: the one
    they hold, or the one claimed for them; for an account, the one its person
    holds, else ``None``. Only a ``HELD`` holder holds the address; a caller
    states more about a person found otherwise.
    """

    email: str
    """The address as the caller gave it."""
    person: Person
    basis: EmailBasis
    handle: Handle | None


def _email_key(value: str) -> str:
    """Return the normalized email address ``value`` (``Handle.normalize_value``), the key every lookup compares."""

    handle_model = apps.get_model("parties", "Handle")
    return cast(str, handle_model.normalize_value(handle_model.Platform.EMAIL, value))


@dataclass
class EmailLookup:
    """Who email addresses name and which an account signs in with, read once for a page.

    :meth:`PartyManager.lookup_emails` fills it; every key is a normalized
    address. ``holders`` keeps :meth:`PartyManager.people_for_emails`' answers
    for each address read (an empty list when it names nobody), less the claim
    basis for an address a lapsed holder keeps; ``lapsed`` the keys of each
    address's lapsed holders (:meth:`PartyManager.lapsed_holders`); and
    ``sign_in`` the addresses a person account signs in with, in any spelling or alias.
    A record that lands or withdraws an address marks it ``changed``, so the
    next lookup of it reads it again. ``verdicts`` keeps each adoption verdict
    (:meth:`PartyManager.adoption_blocker`) by person and link, so the target
    decision and the ingest that binds the person admit them once.
    """

    holders: dict[str, list[EmailHolder]] = field(default_factory=dict)
    lapsed: dict[str, set[Any]] = field(default_factory=dict)
    sign_in: set[str] = field(default_factory=set)
    changed: set[str] = field(default_factory=set)
    verdicts: dict[tuple[Any, Any], str | None] = field(default_factory=dict)

    def named(self, email: str) -> list[EmailHolder]:
        """Return the people ``email`` names, on every basis, as read."""

        return self.holders.get(_email_key(email), [])

    def signs_in(self, emails: Iterable[str]) -> bool:
        """Whether any of ``emails`` is an address a person account signs in with."""

        return any(_email_key(email) in self.sign_in for email in emails)


@dataclass(frozen=True, slots=True)
class SameAsPair:
    """One deterministic pair with the person-matching key it shares and readable evidence rows."""

    left: Any
    right: Any
    normalized_value: str
    handles: tuple[Any, ...]
    id: str = ""
    """The pair's public id: its place in the review list, where the next page continues (``after``)."""


@dataclass(frozen=True, slots=True)
class CertainSameAsPair:
    """A pair awaiting review that one confirm would merge now (:meth:`PartyManager.certain_same_as_pairs`)."""

    left: Any
    right: Any
    normalized_value: str
    survivor: Any
    """The older record, which the merge keeps."""
    id: str = ""
    """The pair's public id, where the next batch continues (``after``)."""


class DuplicateMergeOutcome(StrEnum):
    """What :meth:`PartyManager.merge_duplicates` did with one confirmed set of records."""

    MERGED = "merged"
    REFUSED = "refused"
    """A guard or the merge refused the set as confirmed; ``reason`` says why and nothing merged."""
    NOT_CERTAIN = "not_certain"
    """A set confirmed as a certain pair is no longer one; nothing merged."""
    STOPPED = "stopped"
    """The database stopped the merge for a concurrent write (a deadlock, a lock timeout); nothing merged."""
    FAILED = "failed"
    """Any other database failure (a statement timeout, a lost connection) rolled the set back; nothing merged."""


@dataclass(frozen=True, slots=True)
class MergeFieldValues:
    """A merge field whose values differ across a set's members, and what the merged record will show.

    A preview files it as a disagreement (two different stated values, a choice
    for the person) or as a fill (one value stated, the rest empty, which the
    merge gives the survivor), :class:`DuplicateSetPreview`.
    """

    field: str
    values: tuple[str | None, ...]
    """Each member's value as text, in the set's member order."""
    shown: str | None
    """The value the survivor shows after the merge: the provenance ranking's winner among every member's statement
    of the field, or, when no member states it, the survivor's value, else the first member's that has one."""


@dataclass(frozen=True, slots=True)
class DuplicateSetPreview:
    """One set of records a person says are one, as :meth:`PartyManager.merge_duplicates` would merge it now."""

    members: tuple[Any, ...]
    """The readable members, oldest first: the first survives and the others fold into it in key order."""
    outcome: DuplicateMergeOutcome | None
    """``None`` when the set merges as listed; else why it would not."""
    reason: str = ""
    disagreements: tuple[MergeFieldValues, ...] = ()
    """The merge fields the members state at least two different values for, only for a set that
    merges: what a person must look at. A field the actor's ``read__<field>`` gate hides on any
    member is left out, here and in :attr:`fills`."""
    fills: tuple[MergeFieldValues, ...] = ()
    """The merge fields exactly one value is stated for, the rest empty, only for a set that merges:
    nothing to choose, the merge gives the survivor that value (``Party.merge_values``)."""
    grouping: tuple[MergeFieldValues, ...] = ()
    """For a set that merges, a row for each field the list grouped it by that is a text merge field,
    whether or not its members differ, so a member that moved from its group shows even when all
    moved alike; a relation, a date bucket or another field gets none."""
    digest: str = ""
    """For a set that merges, a keyed digest of everything the dialog shows of it, the fills
    included, which the merge compares under its lock (:meth:`PartyManager.merge_duplicates`)."""

    @property
    def survivor(self) -> Any:
        return self.members[0] if self.members and self.outcome is None else None


@dataclass(frozen=True, slots=True)
class DuplicateSetOutcome:
    """What one confirmed set came to: merged into ``survivor``, or left, and why."""

    members: tuple[str, ...]
    """The member ids as the person confirmed them."""
    outcome: DuplicateMergeOutcome
    survivor: Any = None
    reason: str = ""


class SamePersonLink(NamedTuple):
    """One party's link to an address (:meth:`PartyManager.same_person_links`)."""

    party: Any
    handle: Any
    source: Any
    """The source the link is attributed to: its asserting principal.

    A holder written onto its row, and a link one of parties' ``LINKING_RULES``
    states on a record's behalf (any source's claim, a holder found on its row),
    name no single source: each such link is a source of its own.
    """


def _age(record: Any) -> tuple[Any, Any]:
    """A record's place in a merge: the oldest record survives, then key order.

    Its age is its ``created_at``. A party's is the earliest time its provenance
    states, a source's creation time included (``Party.backdate_creation``), so
    the record its sources have known longest survives, not the one imported here
    first. A handle's is the moment it was recorded here, so for handles the rule
    is key order in effect.
    """

    return record.created_at, record.pk


def _refusal(error: Exception) -> str:
    """The person-facing message of a refused merge."""

    messages = getattr(error, "messages", None)
    return "; ".join(str(message) for message in messages) if messages else str(error)


class PartyQuerySet[PartyT: Party](MergeableQuerySet[PartyT], StatementSubjectQuerySet[PartyT]):
    """Party read scopes: canonical (unmerged) rows and organisation membership."""

    def with_display_avatars(self, actor: Any) -> Self:
        """Batch :meth:`PartyManager.display_avatar` for these parties, through ``actor``'s readable files.

        For a read owner that hands parties to a page outside the GraphQL
        optimizer (a navigator row, a same_as pair), so no party reads its
        avatar on its own.
        """

        avatars = apps.get_model("storage", "File").objects.with_actor(actor)
        return self.prefetch_related(*self.model._default_manager.display_avatar_prefetches(actor, avatars=avatars))

    def confirmed_on(self, handles: models.QuerySet[Any]) -> Self:
        """Return the canonical parties among these confirmed on any of ``handles``, whoever confirmed last.

        A handle resolves to one party, the winner of its applied statements; each
        party with an applied confirmation on it (``StatementQuerySet.confirmed``: a
        person's or a seed's preferred statement) holds a confirmed claim on its
        address all the same. A handle's own confirmed party counts too, as a row
        stored before its statements carries it. One query: the confirmations and
        ``handles`` are subqueries.

        The confirmations are read structurally; the caller authorizes both
        endpoints. It passes handles it may read: scoped for an embedded read
        (``scoped_for_aggregate``), or the base-manager rows of handles it has
        already read under its actor. Existing filters and actor scope on these
        parties are preserved, so it calls this on parties scoped as it needs.
        """

        confirmed = apps.get_model("parties", "Party").objects.handle_statements().confirmed()
        return self.canonical().filter(
            Q(pk__in=confirmed.filter(handle__in=handles.values("pk")).values("subject_id"))
            | Q(pk__in=handles.filter(party_link_confirmed=True).values("party_id"))
        )

    def named(self, name: str) -> Self:
        """Return canonical candidates with an exact display or legal name.

        Comparison ignores case and collapses surrounding and internal whitespace
        on both sides. Several parties may match. Compositions with ArchiveQuerySet
        also exclude archived rows; existing filters and actor scope are preserved.
        """

        words = name.split()
        if not words:
            return self.none()
        pattern = r"^\s*" + r"\s+".join(re.escape(word) for word in words) + r"\s*$"
        candidates = self.canonical()
        if isinstance(candidates, ArchiveQuerySet):
            candidates = candidates.unarchived()
        actor, _unscoped = self.effective_actor()
        organization = apps.get_model("parties", "Organization")
        # The outer queryset already admits and audits this structural read.
        organizations = (
            organization._base_manager.all() if self.is_sudo()
            else reader_queryset(organization, actor).scoped_for_aggregate()
        )
        legal_name_ids = organizations.filter(legal_name__iregex=pattern).values("pk")
        return candidates.filter(
            Q(display_name__iregex=pattern) | Q(pk__in=Subquery(legal_name_ids)),
        )

    def to_review(self) -> Self:
        """Return canonical parties with an undecided low-confidence handle statement."""

        visible_review_link = (
            apps.get_model("parties", "Party")
            .objects.handle_statements()
            .for_reader(self.actor() or current_actor())
            .to_review()
            .filter(subject_id=OuterRef("pk"))
        )
        return (
            self.canonical()
            .annotate(
                _has_visible_review_link=Exists(visible_review_link),
            )
            .filter(_has_visible_review_link=True)
        )

    def organization_memberships(self) -> Any:
        """Readable current organisation relationships anchored at these parties."""

        actor = self.actor() or current_actor()
        organizations = reader_queryset(apps.get_model("parties", "Organization"), actor)
        relationships = reader_queryset(apps.get_model("parties", "Relationship").objects.all(), actor).canonical()
        organizations = organizations.scoped_for_aggregate()
        relationships = relationships.scoped_for_aggregate()
        return relationships.filter(
            party_id__in=Subquery(self.scoped_for_aggregate().order_by().values("pk")),
            other_party_id__in=Subquery(organizations.order_by().values("pk")),
            ended_at__isnull=True,
        )

    def person_id_for_user(self, user_id: Any) -> Any | None:
        """Return this queryset's Person id linked to ``user_id``, without creating it."""

        person_model = apps.get_model("parties", "Person")
        people = person_model._base_manager.filter(user_id=user_id).values("pk")
        return self.filter(pk__in=Subquery(people)).values_list("pk", flat=True).first()

    def account_for_party(self, party_id: Any) -> Any | None:
        """Return the user account for a selected Person party, when one exists."""

        if self.filter(pk=party_id).values_list("pk", flat=True).first() is None:
            return None
        person_model = apps.get_model("parties", "Person")
        person = person_model._base_manager.select_related("user").filter(pk=party_id).first()
        return person.user if person is not None and person.user_id is not None else None

    REVIEW_WINDOW: ClassVar[int] = 20
    """The fewest pairs one window of the review walk judges (:meth:`review_walk`)."""

    def same_as_pairs(
        self, *, limit: int | None = 50, parties: Collection[Any] | None = None, after: str | None = None,
    ) -> list[SameAsPair]:
        """The resolved value pairs the reader may review, in key order: at most ``limit`` after ``after``.

        A pair is the reader's to review when they read both endpoints and every
        handle its evidence cites. The pairs are walked window by window after the
        cursor (:meth:`review_walk`) until the page is full or they end, and only
        the page's pairs are read in full. The order is the pair rows' own key, so
        ``after`` (a pair's ``id``, the last of the previous page) continues past it
        however many pairs left the list meanwhile, a merged or kept-apart pair
        included: no page skips or repeats a pair. A caller's page is at most 101;
        ``limit=None`` reads every pair. ``parties`` narrows the read to pairs whose
        both endpoints are among those keys.
        """

        if limit is not None:
            limit = max(0, min(int(limit), 101))
            if not limit:
                return []
        page: list[tuple[Any, tuple[Any, ...]]] = []
        for window, _examined in self.review_walk(parties=parties, after=after, size=2 * (limit or 0)):
            page.extend(window)
            if limit is not None and len(page) >= limit:
                break
        return self.review_pairs(page if limit is None else page[:limit])

    def review_walk(
        self, *, parties: Collection[Any] | None = None, after: str | None = None, size: int = 0,
    ) -> Iterator[tuple[list[tuple[Any, tuple[Any, ...]]], int]]:
        """Walk the reader's review pairs after ``after`` in key order, one window at a time.

        Each step yields the window's pairs the reader may review, each with the
        handles its evidence cites, and how many pairs the window judged. The
        reader's read of both endpoints and the cursor (``pk > after``) are SQL, so
        a window holds only pairs whose parties the reader reads; a window of at
        least ``size`` pairs (and :attr:`REVIEW_WINDOW`) then reads their first
        applied statements and every handle those cite, through the reader, and
        leaves out a pair citing a handle the reader may not read. The walk is not
        capped: a caller stops when it has what it needs, so every pair stays
        reachable. Its cost is a few reads per window, flat for a reader who reads
        the cited handles. The residual worst case: a reader who reads both
        endpoints of a long run of pairs but not their cited handles walks that run.
        A window's statement shares its permission id sets (``share_id_sets``), so the
        reader's party scope, read for both endpoints, is written and planned once.
        """

        actor, unscoped = self.effective_actor(strict=True)
        pair_model = self.model.same_as.model
        start = None
        if after is not None:
            start = cast(SqidField, pair_model._meta.get_field("sqid")).public_id_to_value(after)
            if start is None:
                raise ValidationError({"after": "No such pair."})
        visible = self.canonical().scoped_for_aggregate().values("pk")
        statements = pair_model.statements.applied()
        statements = statements.sudo(reason="parties.same_as_pairs") if unscoped else statements.with_actor(actor)
        pairs = share_id_sets(
            pair_model._base_manager.filter(left_id__in=Subquery(visible), right_id__in=Subquery(visible))
            .untrashed()
            .filter(Q() if parties is None else Q(left_id__in=list(parties), right_id__in=list(parties)))
            .filter(Exists(statements.filter(subject_id=OuterRef("pk"))))
            .order_by("pk")
        )
        handle_model = apps.get_model("parties", "Handle")
        handles = (
            handle_model.objects.sudo(reason="parties.same_as_pairs")
            if unscoped
            else handle_model.objects.with_actor(actor)
        )
        size = max(size, self.REVIEW_WINDOW)
        while True:
            window = list(
                (pairs if start is None else pairs.filter(pk__gt=start)).values_list("pk", flat=True)[:size]
            )
            if not window:
                return
            start = window[-1]
            cited: dict[Any, list[EvidenceReference]] = {}
            for subject_id, evidence in (
                statements.filter(subject_id__in=window)
                .order_by("subject_id", "pk")
                .values_list("subject_id", "evidence")
            ):
                cited.setdefault(subject_id, [
                    ref for value in evidence
                    if (ref := EvidenceReference.model_validate(value)).model.lower() == "parties.handle"
                ])
            readable = instances_from_public_ids(
                handle_model, {ref.id for refs in cited.values() for ref in refs}, queryset=handles,
            )
            yield [
                (pk, tuple(readable[ref.id] for ref in cited[pk]))
                for pk in window
                if pk in cited and all(ref.id in readable for ref in cited[pk])
            ], len(window)
            if len(window) < size:
                return

    def review_pairs(self, entries: Sequence[tuple[Any, tuple[Any, ...]]]) -> list[SameAsPair]:
        """Read these walked pairs (:meth:`review_walk`) in full, endpoints included, in their order.

        The walk and this read are separate statements: a pair whose party was
        merged away or trashed between them (its endpoint no longer canonical) is
        moot and left out, never read through a missing relation.
        """

        if not entries:
            return []
        actor, unscoped = self.effective_actor(strict=True)
        pair_model = self.model.same_as.model
        rows = pair_model._base_manager.in_bulk([pk for pk, _cited in entries])
        endpoints = self.canonical() if unscoped else self.canonical().with_display_avatars(actor)
        parties = endpoints.in_bulk({pk for row in rows.values() for pk in (row.left_id, row.right_id)})
        pairs = []
        for pk, cited in entries:
            row = rows.get(pk)
            left = parties.get(row.left_id) if row is not None else None
            right = parties.get(row.right_id) if row is not None else None
            if left is None or right is None:
                continue
            pairs.append(SameAsPair(
                left, right, cited[0].normalized_value if cited else "", cited, id=pair_model.public_id_from_pk(pk),
            ))
        return pairs


_PartyManagerBase = AngeeHistoryManager.from_queryset(PartyQuerySet)


class PartyManager[PartyT: Party](_PartyManagerBase[PartyT]):
    """Factory for parties, including the idempotent directory-sync ingest.

    Also the effective manager of the MTI children (``Person`` / ``Organization``
    inherit the parent's concrete default manager), so the Person-per-user factory
    :meth:`for_user` lives here.
    """

    def display_avatar(self, party: Any, *, actor: Any) -> Any | None:
        """Return the avatar ``party`` shows ``actor``: its own, else its strongest handle's.

        Its own avatar counts when ``actor`` can read it. Otherwise it is the avatar
        of a handle resolution gave to this party (``Handle.party``, so only the
        party that won a handle shows its avatar), ranked by what that resolution
        materialised on the handle: a human-confirmed winner
        (``party_link_confirmed``) first, then the oldest handle. Statement
        confidence does not rank, so among unconfirmed handles an older inferred one
        shows before a newer one a card asserts. Only the handles ``actor`` can read
        count, which is what a party shared with its handles grants, and only avatars
        it can read: storage's image drive, which every signed-in user reads, holds
        every avatar stored since that drive existed. Derived for display only: never
        stored, and never part of the directory projection, so no address book
        receives it. A page of parties batches the same reads with
        :meth:`display_avatar_prefetches`.
        """

        if hasattr(party, _DISPLAY_OWN_AVATAR):
            own, handles = getattr(party, _DISPLAY_OWN_AVATAR), getattr(party, _DISPLAY_AVATAR_HANDLES)
        else:
            avatars = apps.get_model("storage", "File").objects.with_actor(actor)
            own = avatars.filter(pk=party.avatar_id).first() if party.avatar_id is not None else None
            handles = self._display_avatar_handles(actor, avatars).filter(party_id=party.pk)[:1]
        if own is not None:
            return own
        handle = next(iter(handles), None)
        return handle.avatar if handle is not None else None

    def display_avatar_prefetches(self, actor: Any, *, avatars: Any) -> DisplayAvatarPrefetches:
        """Return the prefetches :meth:`display_avatar` reads for a page of parties.

        ``avatars`` is ``actor``'s readable File queryset every avatar loads through;
        a GraphQL page passes it optimized for its selection.
        """

        return DisplayAvatarPrefetches(
            own=Prefetch("avatar", queryset=avatars, to_attr=_DISPLAY_OWN_AVATAR),
            handles=Prefetch(
                "handles", queryset=self._display_avatar_handles(actor, avatars), to_attr=_DISPLAY_AVATAR_HANDLES
            ),
        )

    @staticmethod
    def _display_avatar_handles(actor: Any, avatars: Any) -> Any:
        """Handles ``actor`` reads that carry an avatar in ``avatars``, strongest first, avatar loaded."""

        return (
            apps.get_model("parties", "Handle").objects.with_actor(actor)
            .filter(avatar__in=avatars.scoped().values("pk"))
            .order_by("-party_link_confirmed", "pk")
            .prefetch_related(Prefetch("avatar", queryset=avatars))
        )

    def handle_statements(self) -> Any:
        """Return the unscoped handle-statement owner for internal composition."""

        return apps.get_model("parties", "Party").statements.handles()

    LINKING_SOURCE_KINDS: ClassVar[tuple[SourceKind, ...]] = (
        SourceKind.PERSON,
        SourceKind.SYSTEM_OF_RECORD,
        SourceKind.DIRECTORY,
        SourceKind.IMPORT,
    )
    """Kinds of source whose handle statement links a party to an address: each states its own record."""

    LINKING_RULES: ClassVar[tuple[str, ...]] = ("source_sender", "stored_holder")
    """Parties' rules, by :meth:`rule_source` key, whose handle statement links a party to an address.

    A source's claim (:meth:`propose_claimed_handle_as_system`) and a holder found
    on its row (:meth:`HandleManager.state_stored_holders`) state a record's own
    address. Every other rule or extraction, parties' suggesters included, infers
    a link from other evidence and links nobody until it is named here
    (:meth:`same_person_links`).
    """

    SHARED_ADDRESS_LIMIT: ClassVar[int] = 4
    """The most parties one address links; an address more are linked to is shared and pairs nobody."""

    @staticmethod
    def rule_source(key: str) -> Any:
        with system_context(reason="parties.rule"):
            return apps.get_model("provenance", "Rule").objects.get(key=f"parties.{key}")

    @staticmethod
    def shared_sender_ids() -> frozenset[Any]:
        """The handles ``ANGEE_PARTIES_SHARED_SENDER_PROVIDERS`` name: addresses several people speak through.

        Each provider is a dotted callable a downstream addon contributes, returning
        the handle ids of list and notification senders; parties reads no other
        addon's models. A provider that raises does so before its caller writes.
        Read as named system work: complete evidence spans every owner's mail.
        """

        with system_context(reason="parties.shared_sender_ids"):
            return frozenset(
                chain.from_iterable(provider() for provider in resolve_hooks("ANGEE_PARTIES_SHARED_SENDER_PROVIDERS"))
            )

    @classmethod
    def linking_rule_refs(cls) -> list[str]:
        """The asserting references of :attr:`LINKING_RULES`, in one read."""

        rules = apps.get_model("provenance", "Rule")._base_manager.filter(
            key__in=[f"parties.{key}" for key in cls.LINKING_RULES]
        )
        return [str(to_subject_ref(rule)) for rule in rules.order_by("pk")]

    def same_person_links(
        self,
        *,
        addresses: Collection[tuple[str, str]] | None = None,
        shared: Collection[Any] = (),
        every_address: bool = False,
    ) -> dict[tuple[str, str], list[SamePersonLink]]:
        """Each address two to :attr:`SHARED_ADDRESS_LIMIT` live parties are linked to, with its links.

        With ``every_address`` (and ``addresses``), every requested address any
        live party is linked to, whatever their number: who is linked to an
        address, for a source deciding whether it may only claim it
        (:meth:`_contested_addresses`); a shared one is still no pair.

        A link is a holding or a standing statement (asserted, current, a value, not
        dismissed by a person), whatever its confidence, by a source that states its
        own record: :attr:`LINKING_SOURCE_KINDS` or :attr:`LINKING_RULES`. A holding
        is the applied statement that decides a handle's holder, whatever its
        source, or a holder written onto its row with no statement behind it
        (:meth:`HandleQuerySet.stored_holders`); a holder whose statements no longer
        decide it is stale and links nothing. Only a handle that names one account
        links (:meth:`~angee.parties.models.Handle.identifies_account`), and a
        contested control claim (an account's person claiming an address another
        account controls, :meth:`HandleManager.claim_control`) does not. Live means
        neither trashed nor merged away.

        An address more parties are linked to is shared (a switchboard, a family
        line) and left out, as is one that a ``shared`` handle has (a sender the
        shared-sender providers name, :meth:`shared_sender_ids`). The candidate
        addresses are found in SQL first, grouped by platform and person-matching key,
        and only their links are read. ``addresses`` narrows the read to those.
        Each link names the source it is attributed to (:class:`SamePersonLink`).
        """

        handle_model = apps.get_model("parties", "Handle")
        person_model = apps.get_model("parties", "Person")
        rule_refs = self.linking_rule_refs()
        statements = self.handle_statements()
        stance = statements.model
        dismissed = statements.filter(
            subject_id=OuterRef("subject_id"),
            handle_id=OuterRef("handle_id"),
            status=stance.StatementStatus.ASSERTED,
            **stance.DISMISSED_STANCE,
        )
        contested = Q(handle__controller__isnull=False) & Exists(
            person_model._base_manager.filter(pk=OuterRef("subject_id"), user__isnull=False).exclude(
                user_id=OuterRef("handle__controller_id")
            )
        )
        stated = Q(source_kind__in=self.LINKING_SOURCE_KINDS) | Q(asserted_by__in=rule_refs)
        links = (
            statements.filter(
                handle_model.identifies_account_filter("handle__"),
                status=stance.StatementStatus.ASSERTED,
                snak=stance.StatementSnak.VALUE,
                handle__merged_into__isnull=True,
                subject__is_trashed=False,
                subject__merged_into__isnull=True,
            )
            .exclude(handle__normalized_value="")
            .filter(Q(applied=True, subject_id=F("handle__party_id")) | (stated & ~contested & ~Exists(dismissed)))
            .order_by()
        )
        bare = (
            handle_model.objects.system_context(reason="parties.same_person_links")
            .stored_holders()
            .filter(handle_model.identifies_account_filter(), party__is_trashed=False, party__merged_into__isnull=True)
            .exclude(normalized_value="")
            .order_by()
        )
        if addresses is not None:
            wanted = set(addresses)
            values = sorted({value for _platform, value in wanted})
            links = links.filter(handle__normalized_value__in=values)
            bare = bare.filter(normalized_value__in=values)
        candidates = set(
            links.values("handle__platform", "handle__normalized_value")
            .annotate(parties=Count("subject_id", distinct=True))
            .filter(**({} if every_address else {"parties__gte": 2, "parties__lte": self.SHARED_ADDRESS_LIMIT}))
            .values_list("handle__platform", "handle__normalized_value")
        )
        held = list(bare.values_list("platform", "normalized_value", "party_id", "pk"))
        candidates.update((platform, value) for platform, value, _party, _handle in held)
        if addresses is not None:
            candidates &= wanted
        found: defaultdict[tuple[str, str], list[SamePersonLink]] = defaultdict(list)
        for platform, value, party_id, handle_id in held:
            if (platform, value) in candidates:
                found[platform, value].append(SamePersonLink(party_id, handle_id, ("holder", party_id, handle_id)))
        values = sorted({value for _platform, value in candidates})
        columns = ("handle__platform", "handle__normalized_value", "subject_id", "handle_id", "asserted_by")
        for batch in batched(values, query_batch_size(links)):
            for platform, value, party_id, handle_id, source in links.filter(
                handle__normalized_value__in=batch
            ).values_list(*columns):
                if (platform, value) in candidates:
                    key = (source, party_id, handle_id) if source in rule_refs else source
                    found[platform, value].append(SamePersonLink(party_id, handle_id, key))
        if shared:
            shared_ids = set(shared)
            rows = handle_model._base_manager.all()
            for batch in batched(values, query_batch_size(rows)):
                for pk, platform, value in rows.filter(normalized_value__in=batch).values_list(
                    "pk", "platform", "normalized_value"
                ):
                    if pk in shared_ids:
                        found.pop((platform, value), None)
        return {
            address: address_links
            for address, address_links in sorted(found.items())
            if every_address or 2 <= len({link.party for link in address_links}) <= self.SHARED_ADDRESS_LIMIT
        }

    @staticmethod
    def party_kinds(party_ids: Iterable[Any]) -> tuple[dict[Any, Any], frozenset[Any]]:
        """Read which parties are people, with each person's account, and which are organizations.

        Returns ``({person id: user id or None}, organization ids)``; a party in
        neither is of no concrete kind.
        """

        ids = sorted(set(party_ids))
        people: dict[Any, Any] = {}
        organizations: set[Any] = set()
        for batch in by_key(apps.get_model("parties", "Person")._base_manager.all(), ids):
            people.update(batch.values_list("pk", "user_id"))
        for rows in by_key(apps.get_model("parties", "Organization")._base_manager.all(), ids):
            organizations.update(rows.values_list("pk", flat=True))
        return people, frozenset(organizations)

    def pairable(self, party_ids: Iterable[Any]) -> Callable[[Any, Any], bool]:
        """Whether two of these parties may be proposed as one person: the kind rule every same-person pair keeps.

        Two parties pair when they are of one kind (a person is never paired with
        an organization, whose merge ``Party.kind_merge_blocker`` refuses; two
        parties of no kind pair) and are not both an account's own person.
        """

        people, organizations = self.party_kinds(party_ids)

        def kind(party_id: Any) -> str:
            return "person" if party_id in people else "organization" if party_id in organizations else ""

        def pairable(left_id: Any, right_id: Any) -> bool:
            return kind(left_id) == kind(right_id) and not (people.get(left_id) and people.get(right_id))

        return pairable

    def same_person_pairs(
        self, links: Mapping[tuple[str, str], Sequence[SamePersonLink]]
    ) -> dict[tuple[Any, Any], tuple[Any, ...]]:
        """Every two parties these links (:meth:`same_person_links`) make a same-person pair, with their handle ids.

        Two parties linked to one address are a pair when they are :meth:`pairable`
        and are linked by two sources between them: two parties whose only
        links to the address one source states are that source's distinct records
        (two cards of one address book sharing a number). Pairs come ordered, each
        citing the handles that link the two at every address that pairs them.
        """

        pairable = self.pairable(link.party for address in links.values() for link in address)
        pairs: dict[tuple[Any, Any], dict[Any, None]] = {}
        for address in links.values():
            handles: defaultdict[Any, dict[Any, None]] = defaultdict(dict)
            sources: defaultdict[Any, set[Any]] = defaultdict(set)
            for link in address:
                handles[link.party][link.handle] = None
                sources[link.party].add(link.source)
            for left_id, right_id in combinations(sorted(handles), 2):
                if not pairable(left_id, right_id) or len(sources[left_id] | sources[right_id]) < 2:
                    continue
                pairs.setdefault((left_id, right_id), {}).update(dict.fromkeys((*handles[left_id], *handles[right_id])))
        return {pair: tuple(handle_ids) for pair, handle_ids in sorted(pairs.items())}

    def assert_handle(
        self,
        party: Any,
        handle: Any,
        *,
        asserted_by: Any,
        confidence: float = 1.0,
        evidence: Iterable[Any] = (),
        link: Any = None,
    ) -> Any:
        """Assert normal handle facts from native supporting records, preserving person decisions."""
        with transaction.atomic():
            source = to_subject_ref(asserted_by)
            subject = apps.get_model("parties", "Party")._base_manager.get(pk=party.pk)
            refs = [EvidenceReference.of(row) for row in evidence]
            existing = (
                subject.statements.current().filter(aspect="handle", handle=handle, asserted_by=str(source)).first()
            )
            if existing is not None and existing.rank == existing.StatementRank.PREFERRED:
                subject.statements.asserting_source(asserted_by)
                subject.require_statement_write(source)
                return existing
            return subject.statements.set(
                aspect="handle",
                handle=handle,
                values={},
                asserted_by=asserted_by,
                confidence=confidence,
                evidence=refs,
                link=link,
            )

    def lock_identity_rows(
        self,
        *,
        party_ids: Iterable[int],
        handle_ids: Iterable[int],
    ) -> tuple[dict[int, Any], dict[int, Any]]:
        """Lock Handles, all retained Parties and statements in bounded key batches.

        A removed holder still participates in identity resolution and recounting;
        the public listing default must not drop it from this structural lock set.
        """
        with system_context(reason="parties.identity.lock"):
            handle_model = apps.get_model("parties", "Handle")
            party_model = apps.get_model("parties", "Party")
            handles: dict[int, Any] = {}
            for batch in by_key(handle_model.objects.all(), sorted(set(handle_ids))):
                handles.update((row.pk, row) for row in batch.order_by("pk").lock_if_supported())
            ids = set(party_ids) | {row.party_id for row in handles.values() if row.party_id is not None}
            statements = self.handle_statements()
            for statement_handles in by_key(handle_model._base_manager.all(), sorted(handles)):
                ids.update(
                    statements.filter(handle_id__in=statement_handles.values("pk")).values_list("subject_id", flat=True)
                )
            parties: dict[int, Any] = {}
            for party_batch in by_key(party_model.objects.including_trashed(), sorted(ids)):
                parties.update((row.pk, row) for row in party_batch.order_by("pk").lock_if_supported())
            for statement_handles in by_key(handle_model._base_manager.all(), sorted(handles)):
                keys = list(
                    statements.filter(handle_id__in=statement_handles.values("pk")).values_list("pk", flat=True)
                )
                for rows in by_key(statements, sorted(keys)):
                    list(rows.order_by("pk").lock_if_supported())
        return handles, parties

    def propose_manual_contact(
        self,
        party: Any,
        *,
        platform: str,
        value: str,
        label: str = "",
        actor: Any,
    ) -> Any:
        """Add one unconfirmed manual contact claim without asserting sender identity.

        Handles are globally deduplicated on the identity the handle owner lands
        (``HandleManager.find_identity``: any letter case or domain spelling of an
        email address is its one handle), while the Party association remains a
        reviewable ``PartyStatement``. Reusing a global Handle therefore requires
        read access and never refreshes its display fields. Repeating a dismissed
        Party association returns that durable anti-link unchanged; confirmation
        remains the explicit human action. An email value is trimmed of ASCII
        whitespace only; one a non-ASCII space still pads at either end is
        refused on ``value``, as an account's email and a typed recipient are.
        A phone value is trimmed of any whitespace and read by the phone rule.
        """

        actor = to_subject_ref(party.require_access("write", actor))
        handle_model = apps.get_model("parties", "Handle")
        allowed_platforms = {
            str(handle_model.Platform.EMAIL),
            str(handle_model.Platform.PHONE),
        }
        normalized_platform = str(platform or "").strip().lower()
        normalized_label = " ".join(str(label or "").split()).strip()
        if normalized_platform not in allowed_platforms:
            raise ValidationError({"platform": "Choose email or phone."})
        # An email address is trimmed of ASCII whitespace only, as its handle keys it; a phone number keeps its trim.
        email = normalized_platform == str(handle_model.Platform.EMAIL)
        contact_value = str(value or "").strip(ADDRESS_WHITESPACE if email else None)
        if not contact_value:
            raise ValidationError({"value": "Enter an email address or phone number."})
        if email:
            # Never trimmed onto the plain address, nor kept as a padded handle of its own from a paste.
            require_unpadded_address(contact_value, key="value")
        candidate = handle_model(
            platform=normalized_platform,
            value=contact_value,
            normalized_value=handle_model.normalize_value(normalized_platform, contact_value),
            label=normalized_label,
            created_by_id=actor_user_id(actor),
        )
        candidate.full_clean(validate_unique=False, validate_constraints=False)

        with transaction.atomic(), actor_context(actor):
            handle_owner = handle_model.objects
            with system_context(reason="parties.statement.propose_manual_contact.handle"):
                handle = handle_owner.find_identity(platform=normalized_platform, value=contact_value)
            if handle is None:
                if not candidate.with_actor(actor).has_access("create"):
                    raise PermissionDenied("Denied: cannot create this contact point.")
                with system_context(reason="parties.statement.propose_manual_contact.handle"):
                    handle = handle_owner.upsert(
                        platform=normalized_platform,
                        value=contact_value,
                        created_by_id=actor_user_id(actor),
                    )
            handles, parties = self.lock_identity_rows(
                party_ids=(party.pk,),
                handle_ids=(handle.pk,),
            )
            handle = handles[handle.pk]
            if handle.merged_into_id is not None:
                raise ValidationError("This contact point was merged concurrently; try again.")
            locked_party = parties[party.pk]
            locked_party.require_access("write", actor)
            if not handle.with_actor(actor).has_access("read"):
                raise PermissionDenied("Denied: cannot add this contact point.")
            if normalized_label and not handle.label and handle.has_access("write"):
                handle.label = normalized_label
                handle.save(update_fields=("label", "updated_at"))

            existing = self.handle_statements().filter(subject=locked_party, handle=handle).members().first()
            if existing is not None:
                return existing.with_actor(actor)
            return self.assert_handle(locked_party, handle, asserted_by=actor, confidence=0.4).with_actor(actor)

    def propose_claimed_handle_as_system(
        self,
        party: Any,
        handle: Any,
        *,
        evidence: Any,
        reason: str,
        confidence: float = 0.4,
    ) -> Any:
        """Retain an unconfirmed address claim for human identity review, under the caller's named reason.

        The evidence record may be a Message, document, or another readable native
        record. This owner deliberately records only that the source claimed the
        handle. Transport authentication remains unknown, independently of any
        later human confirmation of Party ownership. The calling verb's own gate
        authorized the claim (an access decision admitting its requester), so no
        actor is checked, neither an explicit, pinned nor ambient one.
        """

        if not reason.strip():
            raise ValueError("A system claim proposal requires a named reason.")
        if not 0 < confidence < self.model.REVIEW_CONFIDENCE:
            raise ValidationError(
                {"confidence": f"Claimed-handle proposals require confidence below {self.model.REVIEW_CONFIDENCE}."}
            )
        evidence_ref = EvidenceReference.of(evidence).model_dump(mode="json")
        with system_context(reason=reason), transaction.atomic():
            handles, parties = self.lock_identity_rows(
                party_ids=(party.pk,),
                handle_ids=(handle.pk,),
            )
            locked_handle = handles[handle.pk]
            locked_party = parties[party.pk]
            source = self.rule_source("source_sender")
            existing = (
                self.handle_statements()
                .filter(
                    subject=locked_party,
                    handle=locked_handle,
                    asserted_by=str(to_subject_ref(source)),
                )
                .first()
            )
            refs = list(existing.evidence) if existing is not None else []
            if evidence_ref not in refs:
                refs.append(evidence_ref)
            return locked_party.statements.set(
                aspect="handle",
                handle=locked_handle,
                values={},
                asserted_by=source,
                confidence=confidence,
                evidence=refs,
            )

    def claimant_as_system(
        self,
        *,
        email: str = "",
        phone: str = "",
        display_name: str = "",
        given_name: str = "",
        family_name: str = "",
        evidence: Any,
        own: models.QuerySet[Any],
        owner_id: Any = None,
        reason: str,
    ) -> tuple[Any, Any | None, Any | None]:
        """Return the person a source makes of a contact its record carried, with their email and phone handles.

        Each source creates its own people. ``evidence`` is the caller's record
        that carried the contact. Which records are the caller's own is the
        caller's rule, and ``own`` carries it: a queryset of them, the record
        links of its integration. The email decides, and a contact without one
        is decided by its number. The person found again is one whose standing
        claim on a handle of that address has a row of ``own`` behind it
        (:meth:`PartyStatementQuerySet.standing_claims`), never one a column
        names: another spelling or alias of the address is the same address, a trashed
        person is nobody's answer, a merged one is found as its survivor
        (``Party.canonical_ids``), and of several the earliest. Nobody else's
        person is taken, whoever holds or claims the address, an account's own
        person included; otherwise a new ``Person`` is made, named as given
        (``Party.PLACEHOLDER_NAME`` without a name) and created by ``owner_id``.
        A contact with neither finds nobody again. An email that cannot be an
        address at all (``Handle.is_email_address``) is no address, and a number
        the handle owner reads nothing in, or refuses, is no number: each is
        left out, so two contacts that gave the same non-address are never one
        person for it.

        Nothing is stated in full. Each returned handle the person does not hold
        is recorded as a claim for review with ``evidence`` behind it
        (:meth:`propose_claimed_handle_as_system`): it decides nothing and moves
        nothing away from whoever holds the address. A claim gains one evidence
        reference per record that carried the address, deduplicated, which is how
        the next record finds the person. A person found again has nothing new
        stated of them: they carry a handle only when they hold it or a row of
        ``own`` stands behind their claim on it, since a number given beside a
        known address may be someone else's. A new person's number is known or
        made.

        The rows of the address and of the number, the parties they name and
        their statements are locked in one :meth:`lock_identity_rows` call before
        any claim is read, so two callers that meet a new address decide one
        after the other and no claim read here changes before it is written. The
        whole verb is named system work under ``reason``, in one transaction: the
        caller's own gate admitted its record, so no actor is checked.

        It proposes no same-person pair, and no caller needs to: a claim links
        its person to the address (:attr:`LINKING_RULES`), so the scheduled
        pairing pass (:meth:`reconcile_same_as` over :meth:`same_person_links`)
        proposes the claimant and whoever else is linked to it for a person's
        review.

        Returns ``(person, email handle, phone handle)``; a handle is ``None``
        where the contact has none or the person may not carry it.
        """

        if not reason.strip():
            raise ValueError("A system claimant requires a named reason.")
        if not isinstance(evidence, own.model):
            raise TypeError("A claimant's evidence is a record of the caller's own kind.")
        handle_model = apps.get_model("parties", "Handle")
        person_model = apps.get_model("parties", "Person")
        platforms = handle_model.Platform
        name = " ".join(display_name.split()) or " ".join(f"{given_name} {family_name}".split())
        address = email.strip() if handle_model.is_email_address(email) else ""
        number = phone.strip() if handle_model.normalize_value(platforms.PHONE, phone) else ""
        with system_context(reason=reason), transaction.atomic():
            emails = self._address_handles(platforms.EMAIL, address)
            if address and not emails:
                emails = [
                    handle_model.objects.upsert(
                        platform=platforms.EMAIL, value=address, display_name=name, created_by_id=owner_id
                    )
                ]
            numbers = self._address_handles(platforms.PHONE, number)
            locked, _parties = self.lock_identity_rows(
                party_ids=(), handle_ids=[row.pk for row in (*emails, *numbers)]
            )
            emails, numbers = [locked[row.pk] for row in emails], [locked[row.pk] for row in numbers]
            stated = self.handle_statements().filter(handle__in=[*emails, *numbers]).standing_claims()
            survivors = apps.get_model("parties", "Party").canonical_ids({party_id for party_id, _handle in stated})
            claims: defaultdict[tuple[Any, Any], frozenset[EvidenceReference]] = defaultdict(frozenset)
            for (party_id, handle_id), records in stated.items():
                if party_id in survivors:
                    claims[survivors[party_id], handle_id] |= records

            # One read of ``own`` says which of these claims are the caller's, however many parties claim the rows.
            vouched = self._vouched(claims, own)

            def carried(person_id: Any, rows: Sequence[Any]) -> Any | None:
                held = next((row for row in rows if row.party_id == person_id), None)
                return held or next((row for row in rows if (person_id, row.pk) in vouched), None)

            deciding = {row.pk for row in (emails if address else numbers)}
            claimants = {party_id for party_id, handle_id in vouched if handle_id in deciding}
            person = person_model._base_manager.filter(pk__in=claimants, is_trashed=False).order_by("pk").first()
            if person is not None:
                email_handle, phone_handle = carried(person.pk, emails), carried(person.pk, numbers)
            else:
                person = person_model.objects.create(
                    display_name=name or person_model.PLACEHOLDER_NAME,
                    given_name=given_name.strip(),
                    family_name=family_name.strip(),
                    created_by_id=owner_id,
                )
                email_handle = emails[0] if emails else None
                phone_handle = numbers[0] if numbers else None
                if phone_handle is None and number:
                    try:
                        phone_handle = handle_model.objects.upsert(
                            platform=platforms.PHONE, value=number, created_by_id=owner_id
                        )
                    except ValidationError:
                        phone_handle = None
            for handle in (email_handle, phone_handle):
                if handle is not None and handle.party_id != person.pk:
                    # The record that carried the address stands behind the claim: the first one, and each after it.
                    self.propose_claimed_handle_as_system(person, handle, evidence=evidence, reason=reason)
            return person, email_handle, phone_handle

    @staticmethod
    def _address_handles(platform: str, value: str) -> list[Any]:
        """Return the handle rows of ``value`` on ``platform``, every spelling or alias of it, oldest first.

        A row merged away is left out: its survivor is the address's row, and a
        claim stated on a redirect would link nobody.
        """

        handle_model = apps.get_model("parties", "Handle")
        if not value:
            return []
        return list(
            handle_model._base_manager.filter(
                platform=platform,
                normalized_value=handle_model.normalize_value(platform, value),
                merged_into__isnull=True,
            ).order_by("pk")
        )

    @staticmethod
    def _vouched(
        claims: Mapping[tuple[Any, Any], Collection[EvidenceReference]], own: models.QuerySet[Any]
    ) -> set[tuple[Any, Any]]:
        """Return the claims a row of ``own`` stands behind, from one read of ``own`` by key for all of them.

        A reference names a record by the model its generic pointers resolve to
        and its public id (``EvidenceReference.named_record``, the one comparison
        of which record a reference names), and the id decodes to the row's key
        through the model's public id field. Only the keys the references name
        are asked for, in batches within the database's parameter budget
        (``by_key``), and only keys are read: ``own`` is never read as a whole,
        and nothing is read when no reference is of its model.
        """

        model = generic_pointer_model(own.model)
        field = public_data_id_field(model)
        named: dict[tuple[Any, Any], set[Any]] = {}
        for claim, references in claims.items():
            for reference in references:
                label, public_id = reference.named_record
                if label != model._meta.label_lower:
                    continue
                key = field.public_id_to_value(public_id) if field else model._meta.pk.to_python(public_id)
                if key is not None:
                    named.setdefault(claim, set()).add(key)
        ours: set[Any] = set()
        for batch in by_key(own.order_by(), sorted(set().union(*named.values()))):
            ours.update(batch.values_list("pk", flat=True))
        return {claim for claim, keys in named.items() if keys & ours}

    def suggest_for(self, handle: Any) -> Any:
        """Propose a party for a freshly-seen, unresolved ``handle`` (the EMAIL_MATCH producer).

        Two branches, none confirming its link and none duplicating an existing
        pair: the handle's resolved twins (:meth:`_suggest_twins`) suggest their
        parties; otherwise an email whose
        non-generic domain matches tracked organizations suggests them, by the rule
        ``email_domain``. One matching organization is the organization, suggested at
        ``0.4``, below review confidence too, so a person confirms it. Several sharing the
        domain are each a suggestion at the twins' ``0.3``, so none is chosen over another
        and every one goes to review; they are asserted in primary-key order, which is
        deterministic because the key is unique and fixed at creation, where the model's
        default ``-updated_at`` moves with every save. The
        handle's domain is its spelling key's (``Handle.domain_of``, from its own value),
        and organizations are found by their domain key (``Organization.domain_filter``),
        so any spelling of the domain the one rule (``Handle.normalize_email_domain``)
        joins finds them, however it was typed; otherwise no-op. Both branches stay
        inside the partition of the handle's creator: handles that user created and
        parties that user owns. Public mailbox-provider domains never imply organization
        membership. Returns the strongest created/existing link (of several
        organizations, the first in that order), or ``None``.
        """

        if handle.party_id is not None:
            return None
        if handle.created_by_id is None:
            return None
        if twins := self._suggest_twins(handle, self.rule_source("normalized_twin")):
            return twins[0]
        handle_model = apps.get_model("parties", "Handle")
        domain = handle_model.domain_of(handle.platform, handle.value)
        if domain and domain not in GENERIC_EMAIL_DOMAINS:
            organization_model = apps.get_model("parties", "Organization")
            organizations = list(
                organization_model.objects.filter(
                    organization_model.domain_filter(domain), owner_id=handle.created_by_id
                ).order_by("pk")
            )
            links = [
                self.assert_handle(
                    organization,
                    handle,
                    confidence=0.4 if len(organizations) == 1 else 0.3,
                    asserted_by=self.rule_source("email_domain"),
                    evidence=[handle],
                )
                for organization in organizations
            ]
            if links:
                return links[0]
        return None

    def reconcile_same_as(self, *, limit: int = 1000, shared: Collection[Any] | None = None) -> int:
        """Propose every same-person pair as one person; withdraw what no link supports any more.

        Pairs are :meth:`same_person_pairs` over :meth:`same_person_links`, which
        leave out every address a ``shared`` handle has (by default the ones the
        shared-sender providers name, :meth:`shared_sender_ids`). Each pair is
        stated once by the ``parties.same_as`` rule, citing the handles that link
        it; a pair holding any current assertion or a person's keep-separate
        decision is skipped before the cap, so retained statements advance
        discovery without continuation state. The rule's statements no pair
        supports any more are withdrawn exactly, except one stated after this run
        began (an importer's proposal committed meanwhile), which the next run
        judges. A supported statement citing a handle that no longer links the two
        (deleted, merged away) is stated again with the handles that do, so the
        review list can show it. Each run withdraws, restates and proposes at most
        ``limit`` pairs between them, looks the rule up once, and holds only the
        candidate addresses' links and the rule's own statements in memory. A pair
        the ``same_number`` rule proposed (:meth:`reconcile_same_numbers`) yields to
        this rule: its statement is withdrawn and this rule's stated in its place,
        and counts as one change.
        """

        limit = max(0, min(int(limit), 1000))
        if not limit:
            return 0
        started = timezone.now()
        source = self.rule_source("same_as")
        shared = self.shared_sender_ids() if shared is None else shared
        supported = self.same_person_pairs(self.same_person_links(shared=shared))
        statements = self.model.same_as.model.statements
        current = statements.current().filter(status=statements.model.StatementStatus.ASSERTED)
        own = list(
            current.filter(asserted_by=str(to_subject_ref(source)))
            .order_by("subject__left_id", "subject__right_id")
            .values_list("subject_id", "subject__left_id", "subject__right_id", "updated_at", "evidence")
        )
        source_ref = str(to_subject_ref(source))
        yielding_source = self.rule_source("same_number")
        yielding_ref = str(to_subject_ref(yielding_source))
        decided = {(left_id, right_id) for _subject, left_id, right_id, _at, _cited in own}
        others: set[tuple[Any, Any]] = set()
        # The same-number rule's proposal of a pair this rule supports yields to it: the pair is not decided.
        yielding: dict[tuple[Any, Any], Any] = {}
        lefts = sorted({left_id for left_id, _right in supported})
        for batch in batched(lefts, query_batch_size(current)):
            for subject_id, left_id, right_id, asserted_by in current.filter(subject__left_id__in=batch).values_list(
                "subject_id", "subject__left_id", "subject__right_id", "asserted_by"
            ):
                if asserted_by == yielding_ref:
                    yielding[left_id, right_id] = subject_id
                    continue
                decided.add((left_id, right_id))
                if asserted_by != source_ref:
                    others.add((left_id, right_id))
        unsupported = [
            subject for subject, left_id, right_id, at, _cited in own if (left_id, right_id) not in supported
            and at < started
        ][:limit]
        changed = statements.withdraw(source, unsupported) if unsupported else 0
        handle_model = apps.get_model("parties", "Handle")
        # Only the rule's own undecided pair is restated: a person's decision (or another source's) stands.
        stale = [
            (left_id, right_id)
            for _subject, left_id, right_id, _at, cited in own
            if (left_id, right_id) in supported
            and (left_id, right_id) not in others
            and not {EvidenceReference.model_validate(ref).id for ref in cited}
            <= {public_id_for(handle_model, pk) for pk in supported[left_id, right_id]}
        ]
        work = [*((pair, True) for pair in stale), *((pair, False) for pair in supported if pair not in decided)]
        work = work[: limit - changed]
        handles = handle_model._base_manager.in_bulk(sorted({pk for pair, _restate in work for pk in supported[pair]}))
        for (left_id, right_id), restate in work:
            evidence = [handles[pk] for pk in supported[left_id, right_id]]
            with transaction.atomic():
                if (yielded := yielding.get((left_id, right_id))) is not None:
                    statements.withdraw(yielding_source, [yielded])
                if self._state_same_person(left_id, right_id, evidence, source=source, restate=restate) is not None:
                    changed += 1
        return changed

    def propose_same_person_as_system(self, left: Any, right: Any, *, evidence: Iterable[Any], reason: str) -> None:
        """Propose, once the caller commits, that two parties are one person, citing the handles that link them.

        An importer lands its own party and claim, then calls this. The call checks
        its arguments, issues no query and registers the proposal with
        ``transaction.on_commit``: nothing runs inside the caller's transaction, so
        it takes no lock there and waits on no pair, and a caller that rolls back
        proposes nothing. Called outside a transaction, it runs at once. After the
        commit it runs in a short transaction and changeset of its own, as named
        system work under ``reason``: each cited handle is read as its merge
        survivor and must link one of the two (:meth:`same_person_links`), and the
        two must be a same-person pair at a cited address
        (:meth:`same_person_pairs`). Then it states, under the pair's locks, the
        ``parties.same_as`` rule's pair statement, the one the scheduled job
        (:meth:`reconcile_same_as`) states, keeps while the pair stands and
        withdraws when it does not. It never merges, and writes nothing when the
        two are one party, either is trashed or merged away, the pair holds a
        current assertion or a person's keep-separate decision, or the evidence
        does not hold. A failure after the commit is logged, never raised; the job
        heals any miss, and consults the shared-sender providers this call does not.
        It elevates: the caller's own gate admitted the record it proposes for.
        """

        if not reason.strip():
            raise ValueError("A system same-person proposal requires a named reason.")
        handle_model = apps.get_model("parties", "Handle")
        handles = list(evidence)
        if not handles or not all(isinstance(row, handle_model) and row.pk is not None for row in handles):
            raise ValidationError({"evidence": "A same-person proposal cites the handle rows that link the two."})
        if left.pk is None or right.pk is None:
            raise ValidationError({"pair": "A same-person proposal names two saved parties."})
        if left.pk != right.pk:
            cited = tuple(row.pk for row in handles)
            transaction.on_commit(partial(self._propose_cited, left.pk, right.pk, cited, reason), robust=True)

    def _propose_cited(self, left_id: Any, right_id: Any, handle_ids: Sequence[Any], reason: str) -> Any | None:
        """Run one committed proposal of :meth:`propose_same_person_as_system`; return its statement or ``None``."""

        handle_model = apps.get_model("parties", "Handle")
        with changeset(fresh=True, activity="system", change_reason=reason), system_context(reason=reason):
            survivors = handle_model.canonical_ids(handle_ids)
            cited = list(dict.fromkeys(survivors[pk] for pk in handle_ids if pk in survivors))
            rows = handle_model._base_manager.in_bulk(cited)
            links = self.same_person_links(addresses={(row.platform, row.normalized_value) for row in rows.values()})
            pair = (min(left_id, right_id), max(left_id, right_id))
            linking = {link.handle for address in links.values() for link in address if link.party in pair}
            if not cited or not linking.issuperset(cited) or pair not in self.same_person_pairs(links):
                logger.info("A same-person proposal under %s is not supported by its evidence.", reason)
                return None
            return self._state_same_person(*pair, [rows[pk] for pk in cited], source=self.rule_source("same_as"))

    def _state_same_person(
        self,
        left_id: Any,
        right_id: Any,
        handles: Sequence[Any],
        *,
        source: Any,
        restate: bool = False,
        confidence: float = 1.0,
    ) -> Any | None:
        """State ``source``'s same_as value statement at ``confidence`` on the live, undecided pair, citing ``handles``.

        The pair's endpoints lock in one pass first (``Party.lock_subjects``), then
        their state and the pair's decisions are read again under the lock; ``None``
        when either is trashed or merged away or the pair holds a current
        assertion, other than ``source``'s own when ``restate`` refreshes it. Runs
        inside the caller's system context, in its own transaction unless the
        caller holds one.
        """

        party_model = apps.get_model("parties", "Party")
        stances = party_model.same_as.model.statements
        decided = stances.current().filter(
            subject__left_id=min(left_id, right_id),
            subject__right_id=max(left_id, right_id),
            status=stances.model.StatementStatus.ASSERTED,
        )
        if restate:
            decided = decided.exclude(asserted_by=str(to_subject_ref(source)))
        # A decided pair is read before it is locked: it takes no lock and makes no pair row.
        if decided.exists():
            return None
        with transaction.atomic():
            parties = party_model._base_manager.filter(pk__in=(left_id, right_id))
            live = parties.filter(is_trashed=False, merged_into__isnull=True)
            if live.count() != 2:
                return None
            first, second = parties.order_by("pk")
            pair = party_model.same_as.for_pair(first.with_actor(to_subject_ref(source)), second)
            # The pair locked both parties: read their state and the pair's decisions again under the lock.
            if live.count() != 2 or decided.exists():
                return None
            return pair.statements.set(
                aspect="same_as",
                values={},
                asserted_by=source,
                evidence=[EvidenceReference.of(row) for row in handles],
                confidence=confidence,
            )

    def propose_directory_match(self, person: Any, other: Any, *, evidence: Sequence[Any]) -> Any | None:
        """Propose, as the ``directory_match`` rule, that a directory's ``person`` and ``other`` are one party.

        Only for what the one same-person verb (:meth:`propose_same_person_as_system`)
        cannot cite and its job would withdraw as unsupported: the person of
        another record the source merged into the contact
        (``DirectoryBackend.apply_record``), an account whose sign-in address the
        contact states while no handle of theirs carries it (:meth:`ingest_contact`),
        and a party a replica's new record may be by its name or an address it
        holds, of a kind the same-person rule never pairs
        (:meth:`propose_replica_matches`). A pair two people's links to one address
        tie is the verb's. ``evidence`` names what ties them (the contact's link, then
        the merged record's link). The pair joins the same-as review
        (:meth:`PartyQuerySet.same_as_pairs`), where a person merges or dismisses
        it. A pair kept separate is not proposed again, and proposing an unchanged
        pair again changes nothing (``StatementManager.set``). The ``same_as``
        rule's reconciler withdraws only its own rule's pairs
        (:meth:`reconcile_same_as`), so it leaves these standing; the rule's
        earlier proposals of an address pair stay reviewable as they are. Returns
        the rule's statement, ``None`` when nothing is proposed.
        """

        party = apps.get_model("parties", "Party")
        if person.pk == other.pk or party.same_as.kept_separate(person, other):
            return None
        with system_context(reason="parties.directory_match"):
            rule = self.rule_source("directory_match")
            left, right = (party._base_manager.get(pk=row.pk) for row in (person, other))
            pair = party.same_as.for_pair(left.with_actor(to_subject_ref(rule)), right)
            return pair.statements.set(
                aspect="same_as",
                values={},
                asserted_by=rule,
                evidence=[EvidenceReference.of(row) for row in evidence],
            )

    REPLICA_MATCH_LIMIT: ClassVar[int] = 10
    """The most parties one new replica record is proposed as (:meth:`propose_replica_matches`)."""

    def propose_replica_matches(self, party: Any, *, link: RecordLink, emails: Iterable[str] = ()) -> int:
        """Propose, as the ``directory_match`` rule, each live party a pull replica's new ``party`` may be.

        A replica record minted ``party`` (:meth:`ingest_linked_party`): a party
        recorded before the source listed it (a supplier a person named from a
        bill) may be the same one. A candidate bears ``party``'s display or legal
        name (:meth:`PartyQuerySet.named`) or holds one of ``emails``
        (:meth:`HandleQuerySet.held`), is of a kind a merge folds with
        ``party``'s (its own, or none: ``Party.kind_merge_blocker``), and is named
        by no other record of ``link``'s stream, which the source keeps apart.
        At most :attr:`REPLICA_MATCH_LIMIT` of them, in key order, are proposed
        (:meth:`propose_directory_match`), citing the link, for the same-as review,
        where a person merges or dismisses each. Named system work; returns how
        many it proposed.
        """

        party_model = apps.get_model("parties", "Party")
        handle_model = apps.get_model("parties", "Handle")
        names = {party.display_name}
        if isinstance(party, apps.get_model("parties", "Organization")) and party.legal_name:
            names.add(party.legal_name)
        with system_context(reason="parties.directory_match"):
            parties = party_model.objects.sudo(reason="parties.directory_match")
            handles = handle_model.objects.sudo(reason="parties.directory_match")
            matched = Q(pk__in=[])
            for name in names:
                matched |= Q(pk__in=parties.named(name).values("pk"))
            for email in emails:
                matched |= Q(pk__in=handles.held(handle_model.Platform.EMAIL, email).values("party_id"))
            candidates: models.QuerySet[Party] = parties.canonical().filter(matched).exclude(pk=party.pk)
            if (kind := party.concrete_kind) is not None:
                candidates = candidates.alias(_kind=party_model.concrete_kind_expression()).filter(
                    Q(_kind=kind) | Q(_kind__isnull=True),
                )
            found = list(candidates.order_by("pk")[: self.REPLICA_MATCH_LIMIT])
            same_source = {
                row.target_object_id
                for row in self._naming_links(row.pk for row in found).filter(stream_id=link.stream_id)
            }
        proposed = 0
        for other in found:
            if str(other.pk) not in same_source and self.propose_directory_match(party, other, evidence=[link]):
                proposed += 1
        return proposed

    def withdraw_directory_match(self, person: Any, other: Any) -> int:
        """Withdraw the ``directory_match`` rule's proposal that ``person`` and ``other`` are one person.

        Called when the proposal is moot: the two are merged (``Party.merge_fields``),
        or the contact whose link left ``person`` lands on ``other`` or proposes its
        new person as ``other`` (:meth:`ingest_contact`). Returns how many
        statements it withdrew.
        """

        party = apps.get_model("parties", "Party")
        left_id, right_id = sorted((person.pk, other.pk))
        pair = party.same_as.model._base_manager.filter(left_id=left_id, right_id=right_id).first()
        if pair is None:
            return 0
        with system_context(reason="parties.directory_match"):
            return party.same_as.model.statements.withdraw(self.rule_source("directory_match"), [pair.pk])

    def reconcile_suggestions(self, *, shared: Collection[Any] | None = None) -> int:
        """Reconcile the evidence-backed suggestions with every registered evidence provider.

        Twin, national-number and display-name evidence are parties' own: the
        ``normalized_twin`` rule states the twins' parties for unresolved handles it
        has not yet decided (:meth:`_reconcile_twins`), which reaches the addresses
        imported history brought in without asking, and the ``national_number`` rule
        suggests, for review only, the parties of the international numbers a
        national-format one may be (:meth:`_reconcile_national_numbers`).
        Downstream addons contribute the rest as dotted callables, so parties reads
        no other addon's models:

        - ``shared`` handles, by default the ones ``ANGEE_PARTIES_SHARED_SENDER_PROVIDERS``
          name (:meth:`shared_sender_ids`), are addresses whose display names are no
          evidence (list and notification senders).
        - ``ANGEE_PARTIES_SIGNING_PROVIDERS`` callables yield :class:`Signing` rows.
          Each yields all of its evidence, since a signature suggestion the signings
          no longer support is withdrawn. With no provider registered there is no
          signature evidence to judge, and the signature suggestions stay.

        A provider that raises does so before its pass writes anything. The verb
        runs as named system work: complete evidence spans every owner's mail,
        whatever the caller may read. Returns the suggestions created plus those
        withdrawn.
        """

        with system_context(reason="parties.reconcile_suggestions"):
            changed = self._reconcile_twins()
            changed += self._reconcile_national_numbers()
            changed += self._reconcile_display_names(
                self.shared_sender_ids() if shared is None else frozenset(shared)
            )
            if providers := resolve_hooks("ANGEE_PARTIES_SIGNING_PROVIDERS"):
                changed += self._reconcile_signatures(chain.from_iterable(provider() for provider in providers))
        return changed

    def _suggest_twins(self, handle: Any, rule: Any) -> list[Any]:
        """State the parties of ``handle``'s resolved twins (``HandleQuerySet.address_twins``) by ``rule``.

        Twins span the handle's address family: a card's number and the WhatsApp,
        iMessage or Signal account on it, or an email address and the iMessage
        account on it. One live party among them is the handle's: its statement at
        ``1.0`` decides the handle's party. Several parties holding the same address
        (a household line, a switchboard, a shared mailbox) decide nothing: each is
        a ``0.3`` suggestion, below ``Party.REVIEW_CONFIDENCE``, for review, in the
        order of their earliest twin's ``sqid``. Returns the statements, or ``[]``.
        """

        handle_model = apps.get_model("parties", "Handle")
        if not handle.normalized_value:
            return []
        twins = (
            handle_model.objects.address_twins(
                family=handle_model.address_family(handle.platform, handle.normalized_value),
                key=handle.normalized_value,
                created_by_id=handle.created_by_id,
                exclude_pk=handle.pk,
            )
            .select_related("party")
            .order_by("sqid")
        )
        evidence: dict[Any, Any] = {}
        for twin in twins:
            evidence.setdefault(twin.party_id, twin)
        confidence = 1.0 if len(evidence) == 1 else 0.3
        return [
            self.assert_handle(twin.party, handle, confidence=confidence, asserted_by=rule, evidence=[twin])
            for twin in evidence.values()
        ]

    TWIN_RECONCILE_LIMIT: ClassVar[int] = 1000
    """The most handles one :meth:`_reconcile_twins` run asks about; the next run continues."""

    def _reconcile_twins(self) -> int:
        """State the twins' parties for every unresolved handle the ``normalized_twin`` rule has not yet decided.

        A handle first seen in imported history is never suggested on arrival
        (historical ingest has no side effects), so this pass reaches it: an
        unresolved handle with a resolved twin (``HandleQuerySet.address_twins``)
        and no statement of the rule, current or superseded, at most
        :attr:`TWIN_RECONCILE_LIMIT` a run in primary-key order. It also asks again
        about a handle the rule judged ambiguous once its twins name one live party,
        every current stance of the rule on it names that party and none applies at
        review confidence: the parties that shared the address were merged, whose
        stances the merge collapsed onto the survivor, so the rule states the one
        holder unambiguously. A stance left on a trashed party or on one that stopped
        holding the address keeps the handle as judged, so trashing a holder never
        links a shared line to the other. Otherwise a judged handle is never asked
        again, so a rerun writes nothing; a person's dismissal is their own stance,
        which the rule's never outranks. A twin holder appearing later is the
        arrival path's.
        Each handle runs in its own savepoint, so one that fails is logged and the
        rest go on. Returns the statements written.
        """

        handle_model = apps.get_model("parties", "Handle")
        rule = self.rule_source("normalized_twin")
        twins = handle_model.objects.address_twins(
            family=OuterRef("_address_family"),
            key=OuterRef("normalized_value"),
            created_by_id=OuterRef("created_by_id"),
            exclude_pk=OuterRef("pk"),
        )
        stated = self.handle_statements().filter(handle_id=OuterRef("pk"), asserted_by=str(to_subject_ref(rule)))
        standing = stated.current().filter(status=stated.model.StatementStatus.ASSERTED)
        deciding = standing.filter(confidence__gte=self.model.REVIEW_CONFIDENCE)
        # The twins' holders, counted in one group: one party left among them is no longer ambiguous.
        one_holder = (
            twins.order_by()
            .values("created_by_id")
            .annotate(holders=Count("party_id", distinct=True))
            .filter(holders=1)
        )
        # A stance of the rule on a party that holds no twin: trashed, or no longer holding the address.
        stray = standing.exclude(
            Exists(
                handle_model.objects.address_twins(
                    family=OuterRef(OuterRef("_address_family")),
                    key=OuterRef(OuterRef("normalized_value")),
                    created_by_id=OuterRef(OuterRef("created_by_id")),
                    exclude_pk=OuterRef(OuterRef("pk")),
                ).filter(party_id=OuterRef("subject_id"))
            )
        )
        candidates = (
            handle_model.objects.canonical()
            .filter(party__isnull=True, created_by__isnull=False)
            .exclude(normalized_value="")
            .annotate(_address_family=handle_model.address_family_expression())
            .filter(Exists(twins))
            .filter(~Exists(stated) | (Exists(one_holder) & ~Exists(deciding) & ~Exists(stray)))
            .order_by("pk")[: self.TWIN_RECONCILE_LIMIT]
        )
        written = 0
        for handle in candidates:
            try:
                with transaction.atomic():
                    written += len(self._suggest_twins(handle, rule))
            except (DatabaseError, ValidationError, PermissionDenied):
                logger.exception("Could not suggest a party for handle %s from its twins.", handle.pk)
        return written

    def _reconcile_signatures(self, signings: Iterable[Signing]) -> int:
        """Reconcile weak party-to-phone suggestions with every signature in the owners' mail.

        Each :class:`Signing` is neutral evidence that one sender signed with one
        fragment. This manager owns phone extraction, Handle creation, link
        provenance, owner partition (a suggestion links only a party the mail's
        creator owns to a handle that user created) and the durable-pair check. A
        number is a person's own only while that one person (or one unresolved
        address) signs with it in the owner's mail: forwards, company switchboards
        and conference bridges repeat a number under several people, and none of
        them owns it. Each such number of a resolved sender is one ``0.3``
        suggestion recording its fragment; an undecided suggestion the evidence no
        longer supports is withdrawn, so ``signings`` must be complete. An existing
        pair, including a dismissed anti-link, is never changed.

        A signer is the resolved party, or the address while it is unresolved: one
        person writing from a resolved and an unresolved address counts twice until
        the second resolves, and people resolved onto one shared card count once.
        """

        handle_model = apps.get_model("parties", "Handle")
        party_model = apps.get_model("parties", "Party")
        numbers: dict[str, tuple[str, ...]] = {}
        signers: defaultdict[tuple[Any, str], set[Any]] = defaultdict(set)
        evidence: dict[tuple[Any, Any, str], Any] = {}
        for signing in signings:
            if signing.owner_id is None:
                continue
            if signing.fragment_hash not in numbers:
                numbers[signing.fragment_hash] = self._signature_phone_values(signing.text, handle_model=handle_model)
            signer = ("party", signing.party_id) if signing.party_id is not None else ("handle", signing.sender_id)
            for value in numbers[signing.fragment_hash]:
                signers[signing.owner_id, value].add(signer)
                if signing.party_id is not None:
                    evidence.setdefault((signing.owner_id, signing.party_id, value), signing.sender_id)
        # Support stays inside the owner partition: another owner's mail never
        # proposes, or keeps, a suggestion in this owner's review queue.
        supported = {key for key in evidence if len(signers[key[0], key[2]]) == 1}
        party_ids = {party_id for _owner_id, party_id, _value in supported}
        existing = set(
            self.handle_statements()
            .filter(
                status=self.handle_statements().model.StatementStatus.ASSERTED,
                handle__platform=handle_model.Platform.PHONE,
                subject_id__in=party_ids,
            )
            .values_list("subject_id", "handle__normalized_value")
        )
        parties = party_model.objects.in_bulk(party_ids)
        created = 0
        ordered = sorted(evidence.items(), key=lambda item: (item[0][2], str(item[0][1])))
        for key, sender_id in ordered:
            owner_id, party_id, value = key
            party = parties.get(party_id)
            if (
                key not in supported
                or (party_id, value) in existing
                or party is None
                or party.owner_id != owner_id
            ):
                continue
            handle = handle_model.objects.upsert(
                platform=handle_model.Platform.PHONE,
                value=value,
                created_by_id=owner_id,
            )
            if handle.created_by_id != owner_id:
                # Handles are globally unique by source identity. Evidence owned by
                # one directory must never attach another owner's pre-existing row.
                continue
            created += self._suggest(
                party,
                handle,
                confidence=0.3,
                kind="signature_phone",
                evidence=[handle_model._base_manager.get(pk=sender_id)],
            )
        withdrawn = self._withdraw_unsupported(
            "signature_phone", supported, ("handle__created_by_id", "subject_id", "handle__normalized_value")
        )
        return created + withdrawn

    def _reconcile_display_names(self, shared: frozenset[Any]) -> int:
        """Reconcile weak identity links with the full display names pooled per handle creator.

        A resolved handle supplies evidence only to a handle on another platform,
        and only for a party that bears the same full name itself. A one-word name
        (a first name, a brand) identifies nobody, and a party named otherwise, such
        as a nameless card holding several people's numbers, is not that person.
        ``shared`` handles are addresses several people speak through: their display
        names name whoever spoke last and are no evidence. Each distinct candidate
        party the creator owns receives one ``0.4`` rule link per unresolved handle. A
        suggestion is withdrawn only when its names no longer support it, not when
        its handle later resolves to a party; existing pairs, including dismissed
        links, remain untouched.
        """

        handle_model = apps.get_model("parties", "Handle")
        supported: set[tuple[Any, Any]] = set()
        created = 0
        owner_ids = (
            handle_model.objects.canonical().exclude(created_by_id=None)
            .exclude(display_name="")
            .values_list("created_by_id", flat=True)
            # Clear the model's default ordering: its columns silently join the
            # DISTINCT, yielding one "distinct owner" PER HANDLE — the pass then
            # repeats its full per-owner sweep tens of thousands of times.
            .order_by()
            .distinct()
        )
        for owner_id in owner_ids:
            handles = tuple(
                handle_model.objects.canonical().filter(created_by_id=owner_id)
                .exclude(display_name="")
                .select_related("party")
                .order_by("sqid")
            )
            existing_pairs = self._asserted_pairs(owner_id)
            held = set(
                handle_model.objects.held_in_partition(owner_id).exclude(display_name="").values_list("pk", flat=True)
            )
            pools: defaultdict[str, list[Any]] = defaultdict(list)
            for handle in handles:
                normalized_name = handle_model.normalize_display_name(handle.display_name)
                if " " in normalized_name and handle.pk not in shared:
                    pools[normalized_name].append(handle)

            for handle in handles:
                if handle.pk in shared:
                    continue
                normalized_name = handle_model.normalize_display_name(handle.display_name)
                seen_parties: set[Any] = set()
                for candidate in pools.get(normalized_name, ()):
                    if (
                        candidate.pk not in held
                        or handle_model.normalize_display_name(candidate.party.display_name) != normalized_name
                        or candidate.platform == handle.platform
                        or candidate.party_id in seen_parties
                    ):
                        continue
                    seen_parties.add(candidate.party_id)
                    supported.add((candidate.party_id, handle.pk))
                    if handle.party_id is not None or (candidate.party_id, handle.pk) in existing_pairs:
                        continue
                    existing_pairs.add((candidate.party_id, handle.pk))
                    created += self._suggest(
                        candidate.party,
                        handle,
                        confidence=0.4,
                        kind="display_name",
                        evidence=[candidate],
                    )
        return created + self._withdraw_unsupported("display_name", supported, ("subject_id", "handle_id"))

    def _reconcile_national_numbers(self) -> int:
        """Reconcile review-only suggestions between national-format numbers and the international ones they may be.

        An address book often stores a number without its ``+``, as it is dialled
        at home or as bare international digits, so its key is the phone rule's fallback digits and never
        meets the same person's WhatsApp, iMessage or Signal account
        (``Handle.is_fallback_key``). No country is assumed: each such handle is
        read in every region of its creator's international numbers
        (``Handle.national_readings``, ``Handle.phone_region``), the only regions in
        which a reading can be a number the creator has a handle of, and it is
        evidence only when exactly one reading is, held by a party or not. Several
        such readings say nothing about which number it is, so the handle is left
        alone.

        Across that one match, each live party in the creator's partition
        (``HandleQuerySet.held_in_partition``) holding one side is suggested at
        ``0.3`` for each unresolved handle on the other side, by the
        ``national_number`` rule citing the side that carries the party. It stays
        below ``Party.REVIEW_CONFIDENCE``, so a person accepts or dismisses every
        one; nothing is linked silently. As for twins, a handle already resolved
        is left as it is: two parties holding the two sides are proposed as one
        person by the ``same_number`` rule (:meth:`reconcile_same_numbers`). A pair any
        statement already asserts, a dismissal included, is never stated again;
        a suggestion its readings no longer support is withdrawn, so every run
        reads every creator's numbers. Returns the suggestions created plus those
        withdrawn.
        """

        handle_model = apps.get_model("parties", "Handle")
        numbers = (
            handle_model.objects.canonical()
            .filter(created_by__isnull=False)
            .exclude(normalized_value="")
            .alias(_address_family=handle_model.address_family_expression())
        )
        national = numbers.filter(handle_model.fallback_key_filter()).exclude(value__contains="+")
        supported: set[tuple[Any, Any]] = set()
        created = 0
        # Clear the default ordering: its columns would join the DISTINCT (see the display-name pass).
        for owner_id in national.values_list("created_by_id", flat=True).order_by().distinct():
            # The owner's numbers and partition are read once: a steady-state run writes nothing and probes no card.
            international, regions = self._international_numbers(owner_id)
            cards = list(national.filter(created_by_id=owner_id).select_related("party").order_by("sqid"))
            held = set(
                handle_model.objects.held_in_partition(owner_id)
                .filter(platform__in=handle_model.PHONE_ADDRESS_PLATFORMS)
                .values_list("pk", flat=True)
            )
            existing_pairs = self._asserted_pairs(owner_id)
            for card in cards:
                number, _exact = self.carried_number(card, international.keys(), regions)
                if not number:
                    continue
                twins = international[number]
                # Each side a live party holds suggests that party for the other side's handles.
                sides = [(card, twins)] + [(twin, [card]) for twin in twins]
                for holder, handles in sides:
                    if holder.pk not in held:
                        continue
                    for handle in handles:
                        supported.add((holder.party_id, handle.pk))
                        if handle.party_id is not None or (holder.party_id, handle.pk) in existing_pairs:
                            continue
                        existing_pairs.add((holder.party_id, handle.pk))
                        created += self._suggest(
                            holder.party, handle, confidence=0.3, kind="national_number", evidence=[holder]
                        )
        return created + self._withdraw_unsupported("national_number", supported, ("subject_id", "handle_id"))

    def _international_numbers(self, owner_id: Any) -> tuple[dict[str, list[Any]], frozenset[str]]:
        """The handles ``owner_id`` created that carry an international number, by number, and those numbers' regions.

        The regions (``Handle.phone_region``) are the only ones in which a
        national-format number of that owner can read as a number they have a
        handle of (``Handle.national_readings``). Each number's handles come in
        ``sqid`` order, their parties read with them.
        """

        handle_model = apps.get_model("parties", "Handle")
        international: defaultdict[str, list[Any]] = defaultdict(list)
        for row in (
            handle_model.objects.canonical()
            .filter(created_by_id=owner_id)
            .alias(_address_family=handle_model.address_family_expression())
            .filter(_address_family="phone_number")
            .select_related("party")
            .order_by("sqid")
        ):
            international[row.normalized_value].append(row)
        regions = frozenset(region for key in international if (region := handle_model.phone_region(key)))
        return dict(international), regions

    def carried_number(self, handle: Any, international: Collection[str], regions: Iterable[str]) -> tuple[str, bool]:
        """The international number ``handle`` carries among an owner's ``international`` numbers, and whether exactly.

        ``(key, True)`` when its key is a number (``Handle.address_family``);
        ``(number, False)`` when its national-format value reads, in ``regions``, as
        exactly one of ``international`` (``Handle.national_readings``); ``("", False)``
        otherwise, several readings included, which say nothing about which number
        it is. ``international`` and ``regions`` are :meth:`_international_numbers`'.
        """

        handle_model = apps.get_model("parties", "Handle")
        if handle_model.address_family(handle.platform, handle.normalized_value) == "phone_number":
            return handle.normalized_value, True
        readings = handle_model.national_readings(handle.platform, handle.value, regions) & set(international)
        return (next(iter(readings)), False) if len(readings) == 1 else ("", False)

    SAME_NUMBER_HOLDER_LIMIT: ClassVar[int] = 2
    """The most parties one phone number pairs (:meth:`reconcile_same_numbers`): any more hold a shared line.

    Stricter than :attr:`SHARED_ADDRESS_LIMIT`: there, each party is linked by a
    source that states its own record; here, a number is only held, and a third
    holder of one number is a household line or a switchboard far more often than a
    third record of one person.
    """

    def reconcile_same_numbers(self, *, shared: Collection[Any] | None = None) -> int:
        """Propose, for review only, two live parties of one owner that hold one phone number as one person.

        A number's handles resolved to two parties in their creator's partition
        (``HandleQuerySet.held_in_partition``) say the two may be one person: a
        card's number on one contact and the WhatsApp account on it resolved to
        another, or two cards of one address book carrying one number. The
        address-pair rule (:meth:`reconcile_same_as`) proposes neither: it compares
        one platform's addresses, and a pair only one source links it leaves as
        that source's distinct records. A handle carries a number exactly or
        through its one national reading (:meth:`carried_number`).

        The ``same_number`` rule states each such pair once
        (:meth:`_state_same_person`), citing a handle of each party, at ``0.4``
        when both carry the number exactly and ``0.3`` when a side only reads as
        it. A pair statement applies whatever its confidence, so the pair joins the
        same-as review either way; the confidence ranks this evidence below a
        source's own, and nothing merges by itself. A number held by more than
        :attr:`SAME_NUMBER_HOLDER_LIMIT` parties pairs nobody, nor does a number one
        of the owner's ``shared`` handles carries (by default the shared-sender
        providers', :meth:`shared_sender_ids`). Two parties pair only when
        :meth:`pairable` (a person and an organization holding one number are a
        person and where they work) and when their merge would not set two contacts
        of one pull-only directory on one person (:meth:`directory_merge_blocker`,
        read for every holder at once by :meth:`pull_directories`), so the review
        offers no pair it must refuse.

        A pair holding any other current assertion, a person's keep-separate
        decision included, is never stated again; a pair the address-pair rule
        supports is that rule's, which withdraws this one's statement as it states
        its own. This rule's statement is stated again when its citations or
        confidence change, and withdrawn when no number supports the pair any more,
        so every run reads every owner's held numbers. Named system work; returns
        the statements stated plus those withdrawn.
        """

        handle_model = apps.get_model("parties", "Handle")
        with system_context(reason="parties.reconcile_same_numbers"):
            source = self.rule_source("same_number")
            source_ref = str(to_subject_ref(source))
            shared_ids = set(self.shared_sender_ids() if shared is None else shared)
            candidates: list[tuple[Any, Any, float, list[Any]]] = []
            owners = (
                handle_model.objects.canonical()
                .filter(
                    party__isnull=False, created_by__isnull=False, platform__in=handle_model.PHONE_ADDRESS_PLATFORMS
                )
                .values_list("created_by_id", flat=True)
                .order_by()
                .distinct()
            )
            for owner_id in sorted(owners):
                international, regions = self._international_numbers(owner_id)
                excluded = {key for key, rows in international.items() if any(row.pk in shared_ids for row in rows)}
                holders: defaultdict[str, dict[Any, tuple[Any, bool]]] = defaultdict(dict)
                for row in (
                    handle_model.objects.held_in_partition(owner_id)
                    .filter(platform__in=handle_model.PHONE_ADDRESS_PLATFORMS)
                    .exclude(normalized_value="")
                    .order_by("sqid")
                ):
                    number, exact = self.carried_number(row, international.keys(), regions)
                    if not number:
                        continue
                    if row.pk in shared_ids:
                        excluded.add(number)
                    held = holders[number].get(row.party_id)
                    if held is None or (exact and not held[1]):
                        holders[number][row.party_id] = (row, exact)
                kinds_pair = self.pairable(party for parties in holders.values() for party in parties)
                for number, parties in sorted(holders.items()):
                    if number in excluded or not 2 <= len(parties) <= self.SAME_NUMBER_HOLDER_LIMIT:
                        continue
                    left_id, right_id = sorted(parties)
                    if kinds_pair(left_id, right_id):
                        (left, left_exact), (right, right_exact) = parties[left_id], parties[right_id]
                        confidence = 0.4 if left_exact and right_exact else 0.3
                        candidates.append((left_id, right_id, confidence, [left, right]))
            directories = self.pull_directories({party for pair in candidates for party in pair[:2]})
            proposals: dict[tuple[Any, Any], tuple[float, list[Any]]] = {}
            for left_id, right_id, confidence, evidence in candidates:
                if directories.get(str(left_id), set()) & directories.get(str(right_id), set()):
                    continue
                if confidence > proposals.get((left_id, right_id), (0.0, []))[0]:
                    proposals[left_id, right_id] = (confidence, evidence)
            statements = self.model.same_as.model.statements
            current = statements.current().filter(status=statements.model.StatementStatus.ASSERTED)
            columns = ("subject_id", "subject__left_id", "subject__right_id", "confidence", "evidence")
            own = {
                (left_id, right_id): (subject_id, stated, [EvidenceReference.model_validate(ref).id for ref in cited])
                for subject_id, left_id, right_id, stated, cited in current.filter(asserted_by=source_ref).values_list(
                    *columns
                )
            }
            decided: set[tuple[Any, Any]] = set()
            lefts = sorted({left_id for left_id, _right in proposals})
            for batch in batched(lefts, query_batch_size(current)):
                decided.update(
                    current.filter(subject__left_id__in=batch)
                    .exclude(asserted_by=source_ref)
                    .values_list("subject__left_id", "subject__right_id")
                )
            unsupported = [subject_id for pair, (subject_id, _c, _e) in own.items() if pair not in proposals]
            changed = statements.withdraw(source, unsupported) if unsupported else 0
            for (left_id, right_id), (confidence, evidence) in sorted(proposals.items()):
                stated = own.get((left_id, right_id))
                if (left_id, right_id) in decided or (
                    stated is not None
                    and (stated[1], stated[2]) == (confidence, [EvidenceReference.of(row).id for row in evidence])
                ):
                    continue
                if self._state_same_person(
                    left_id, right_id, evidence, source=source, restate=stated is not None, confidence=confidence
                ) is not None:
                    changed += 1
        return changed

    def _asserted_pairs(self, owner_id: Any) -> set[tuple[Any, Any]]:
        """The (party, handle) pairs an asserted statement names on the handles ``owner_id`` created.

        The suggesters' durable-pair check: a pair any source asserts, a person's
        dismissal included, is never suggested again. Read once per owner, not once
        per pair: steady state re-proposes tens of thousands of existing links, and
        a probe for each is a pass's dominant cost.
        """

        statements = self.handle_statements()
        return set(
            statements.filter(status=statements.model.StatementStatus.ASSERTED, handle__created_by_id=owner_id)
            .values_list("subject_id", "handle_id")
        )

    def _withdraw_unsupported(self, kind: str, supported: set[tuple[Any, ...]], key: tuple[str, ...]) -> int:
        source = self.rule_source(kind)
        rows = self.handle_statements().filter(asserted_by=str(to_subject_ref(source)))
        keys = [
            {"subject": row["subject_id"], "aspect": "handle", "handle": row["handle_id"]}
            for row in rows.values("subject_id", "handle_id", *key)
            if tuple(row[name] for name in key) in supported
        ]
        return rows.model.objects.withdraw_unsupported(source, keys)

    def _suggest(self, party: Any, handle: Any, *, confidence: float, kind: str, evidence: list[Any]) -> int:
        source = self.rule_source(kind)
        existing = (
            self.handle_statements()
            .filter(subject=party, handle=handle, asserted_by=str(to_subject_ref(source)))
            .first()
        )
        self.assert_handle(party, handle, asserted_by=source, confidence=confidence, evidence=evidence)
        return int(existing is None or existing.status != existing.StatementStatus.ASSERTED)

    @staticmethod
    def _signature_phone_values(text: str, *, handle_model: Any) -> tuple[str, ...]:
        """Return deterministic canonical phone values mined from signature text.

        libphonenumber's matcher finds only valid numbers written with their country
        code. A digit run without one, such as a ticket or comment id, names no
        number and is never mined.
        """

        return tuple(
            sorted(
                {
                    handle_model.normalize_value(handle_model.Platform.PHONE, match.raw_string)
                    for match in PhoneNumberMatcher(text or "", None)
                }
            )
        )

    def identity_basis(self, party_id: str, *, actor: Any, lock: bool = False) -> IdentityBasis:
        """Read one Party's identity under ``actor``'s read authorization.

        ``current`` projects only the Address and PartyStatement rows ``actor`` can
        read (a link to an unreadable Handle stays hidden) and is what reviewers
        see. ``complete`` projects every row, read under a system context, so
        :attr:`IdentityBasis.facts_hash` is actor-independent: a reviewer who
        cannot read a private handle compares the same basis the workflow actor
        froze, while a concurrent change to that handle still invalidates the
        review. ``lock`` locks the complete row set in the shared Handle, Party,
        PartyStatement order, then the Party's addresses.
        """

        party = self.with_actor(actor).from_public_id(party_id)
        if party is None:
            raise ValidationError({"party_id": "Party was not found."})
        party.require_access("read", actor)
        reason = "parties.party.identity_basis"
        address_owner = apps.get_model("parties", "Address").objects
        link_owner = apps.get_model("parties", "Party").objects
        addresses = address_owner.system_context(reason=reason).canonical().filter(party=party)
        links = link_owner.handle_statements().system_context(reason=reason).filter(subject=party)
        if lock:
            _handles, locked_parties = link_owner.lock_identity_rows(
                party_ids=(party.pk,),
                handle_ids=tuple(links.values_list("handle_id", flat=True)),
            )
            party = locked_parties[party.pk].with_actor(actor)
            addresses = addresses.lock_if_supported()
        address_rows = list(addresses.order_by("is_primary", "sqid"))
        link_rows = list(links.select_related("handle").order_by("pk"))
        readable_addresses = set(address_owner.with_actor(actor).filter(party=party).values_list("pk", flat=True))
        readable_links = set(
            link_owner.handle_statements()
            .for_reader(actor)
            .members()
            .filter(subject=party)
            .values_list("pk", flat=True)
        )
        return IdentityBasis(
            party=party,
            current=party.identity_values(
                [row for row in address_rows if row.pk in readable_addresses],
                [link for link in link_rows if link.pk in readable_links],
            ),
            complete=party.identity_values(address_rows, link_rows, include_evidence=True),
        )

    def identity_snapshot(self, party_id: str, *, actor: Any, lock: bool = False) -> tuple[Any, dict[str, Any]]:
        """Return the Party and its actor-visible identity from :meth:`identity_basis`."""

        basis = self.identity_basis(party_id, actor=actor, lock=lock)
        return basis.party, basis.current

    def apply_same_as_pair(self, *, left_id: str, right_id: str, survivor: str, action: str, actor: Any) -> str:
        """Apply one merge or durable dismissal using plain values and an explicit actor."""

        if survivor not in {"left", "right"} or action not in {"merge", "keep_separate"}:
            raise ValidationError({"pair": "Unsupported same_as pair operation."})
        with transaction.atomic(), actor_context(actor):
            rows = self.including_trashed().with_actor(actor)
            left = rows.from_public_id(left_id)
            right = rows.from_public_id(right_id)
            if left is None or right is None:
                raise ValidationError({"pair": "Same_as pair references a missing party."})
            if action == "keep_separate":
                pair = self.model.same_as.for_pair(left.with_actor(actor), right).with_actor(actor)
                pair.dismiss_statement(aspect="same_as")
                return "dismissed"
            into, source = (
                (left, right) if survivor == "left" else (right, left)
            )
            already_merged = source.merged_into_id == into.pk
            if already_merged and into.merged_into_id is None:
                return "already_merged"
            into.merge(records=[source.public_id])
            return "already_merged" if already_merged else "merged"

    BATCH_SETS: ClassVar[int] = 50
    """The most sets of records one batch merge takes."""

    SET_MEMBERS: ClassVar[int] = 10
    """The most records one set of a batch merge holds."""

    CHANGED_REASON: ClassVar[str] = (
        "These records changed since you looked at them; nothing merged. Look at them again before merging."
    )
    """What a person reads of a set whose shown facts changed between the preview and the merge."""
    STOPPED_REASON: ClassVar[str] = (
        "The database stopped this merge for a concurrent change; nothing merged, try again."
    )
    """What a person reads of a set a lock conflict stopped."""
    FAILED_REASON: ClassVar[str] = (
        "The database could not complete this merge; nothing merged. Try again, or ask an operator to read the log."
    )
    """What a person reads of a set a database failure stopped; the error itself goes to the log."""
    BATCH_CONFIRMED_FIELDS: ClassVar[tuple[str, ...]] = ()
    """The merge fields a batch merge records as the person's choice: none.

    Each record's statements move to the survivor as their sources' own and the
    provenance ranking decides what shows; an empty survivor field takes a merged
    record's value as a plain value no one states. ``("display_name",)`` would pin
    the survivor's name, which the dialog shows.
    """

    def certain_same_as_pairs(
        self, *, actor: Any, limit: int = 50, after: str | None = None,
    ) -> list[CertainSameAsPair]:
        """The certain pairs awaiting ``actor``'s review that ``actor`` may merge in a batch, at most ``limit``.

        The batch is the first certain pairs (:meth:`certain_pairs`) of ``actor``'s
        review list after ``after`` (the last pair of the previous batch), in its
        order, at most :attr:`BATCH_SETS`: the Review page's source for a batch
        merge, whose sets :meth:`merge_duplicates` re-checks. The review walk
        (:meth:`PartyQuerySet.review_walk`) goes on window by window until the batch
        is full or the pairs end, so the next batch continues past the last one and
        every certain pair is reached.
        """

        limit = max(0, min(int(limit), self.BATCH_SETS))
        if not limit:
            return []
        readable = apps.get_model("parties", "Party")._default_manager.with_actor(actor)
        batch: list[CertainSameAsPair] = []
        for window, _examined in readable.review_walk(after=after, size=2 * limit):
            batch.extend(self.certain_pairs(readable.review_pairs(window), actor=actor))
            if len(batch) >= limit:
                break
        return batch[:limit]

    SELECTION_LIMIT: ClassVar[int] = 1000
    """The most records one ungrouped selection may hand :meth:`selection_duplicate_sets`."""

    def selection_pairs(self, *, actor: Any, parties: Collection[Any]) -> list[tuple[Any, Any]]:
        """Which two of these selected parties are one: the rule a selection's duplicate sets follow.

        Two selected parties are one when ``actor`` may review a same-person pair
        between them, by the review read's own scope and rules
        (:meth:`PartyQuerySet.review_walk`): a proposed pair, certain or not, that no
        person kept apart, whose parties ``actor`` reads and whose cited handles
        ``actor`` reads. Whatever else should make two selected records one belongs here.
        """

        readable = apps.get_model("parties", "Party")._default_manager.with_actor(actor)
        found: list[tuple[Any, Any]] = []
        for window, _examined in readable.review_walk(parties=parties, size=500):
            found.extend((pair.left.pk, pair.right.pk) for pair in readable.review_pairs(window))
        return found

    def selection_duplicate_sets(self, *, actor: Any, ids: Sequence[str]) -> SelectionDuplicateSets:
        """The duplicate sets among records a person selected on an ungrouped list, under ``actor``'s own read.

        The pairs between selected records (:meth:`selection_pairs`) join them; each
        connected group is a set, a group over :attr:`SET_MEMBERS` kept whole, so the
        merge refuses it with its reason rather than splitting what the person never
        split. Selected records in no set are counted as left out. Three to ten
        selected records with no pair among them are one explicit set, as selected:
        the only way to merge records the system never paired. At most
        :attr:`SELECTION_LIMIT` records.
        """

        named = list(dict.fromkeys(str(pk) for pk in ids))
        if len(named) > self.SELECTION_LIMIT:
            raise ValidationError(
                {"ids": f"Select at most {self.SELECTION_LIMIT:,} records; {len(named):,} are selected."}
            )
        party_model = apps.get_model("parties", "Party")
        found = instances_from_public_ids(party_model, named, queryset=party_model._default_manager.with_actor(actor))
        public = {row.pk: public_id for public_id, row in found.items()}
        root = {pk: pk for pk in public}

        def find(pk: Any) -> Any:
            while root[pk] != pk:
                root[pk] = root[root[pk]]
                pk = root[pk]
            return pk

        for left, right in self.selection_pairs(actor=actor, parties=list(public)):
            root[find(left)] = find(right)
        groups: defaultdict[Any, list[Any]] = defaultdict(list)
        for pk in sorted(public):
            groups[find(pk)].append(pk)
        sets = tuple(
            tuple(public[pk] for pk in members)
            for members in sorted(groups.values(), key=lambda members: members[0])
            if len(members) > 1
        )
        if not sets and 3 <= len(named) <= self.SET_MEMBERS:
            return SelectionDuplicateSets((tuple(named),), 0, explicit=True)
        return SelectionDuplicateSets(sets, len(named) - sum(len(members) for members in sets))

    REVIEW_COUNT_CAP: ClassVar[int] = 1000
    """The most pairs the Review page's totals count exactly (:meth:`same_as_review_counts`)."""

    def same_as_review_counts(self, *, actor: Any, cap: int | None = None) -> SameAsReviewCounts:
        """How many pairs ``actor`` may review and how many of those are certain, counted up to a cap.

        One review walk in the same scope as the rows counts the reviewable pairs
        until it holds more than ``cap`` (:attr:`REVIEW_COUNT_CAP`) or they end, and
        the certain pairs among the first ``cap`` of them. ``capped`` says the walk
        stopped at the cap: then there are more than ``cap`` pairs, and the certain
        count covers the first ``cap`` only, so more may be certain.
        """

        cap = self.REVIEW_COUNT_CAP if cap is None else max(0, int(cap))
        readable = apps.get_model("parties", "Party")._default_manager.with_actor(actor)
        counted: list[tuple[Any, tuple[Any, ...]]] = []
        for window, _examined in readable.review_walk(size=500):
            counted.extend(window)
            if len(counted) > cap:
                break
        capped = len(counted) > cap
        certain = self.certain_pairs(readable.review_pairs(counted[:cap]), actor=actor)
        return SameAsReviewCounts(min(len(counted), cap), len(certain), capped)

    def certain_pairs(self, review: Sequence[SameAsPair], *, actor: Any) -> list[CertainSameAsPair]:
        """The certain pairs among these review pairs, each with its survivor: the one definition of certain.

        A pair is certain when both are people and neither is an account's own
        person, ``actor`` may merge both in a batch (``batch_merge``: an active
        person account that may merge each away), both bear a real name that is none of the
        pair's cited addresses (``Party.names_an_address``) and equals the other's
        but for case, accents and hyphens (``Party.comparable_name``), and exactly
        these two parties are linked to an address the pair cites
        (:meth:`same_person_links`, the shared-sender providers consulted, read only
        when a pair passes the rest). The older record survives.
        """

        if not review:
            return []
        ids = {party.pk for pair in review for party in (pair.left, pair.right)}
        people, _organizations = self.party_kinds(ids)
        permitted = self.batch_mergeable(actor, ids)

        def mergeable(party: Any, handles: Sequence[Any]) -> bool:
            return (
                party.pk in permitted
                and party.pk in people
                and people[party.pk] is None
                and bool(party.has_real_name)
                and not party.names_an_address(handles)
            )

        candidates = [
            pair
            for pair in review
            if mergeable(pair.left, pair.handles)
            and mergeable(pair.right, pair.handles)
            and pair.left.comparable_name == pair.right.comparable_name
        ]
        if not candidates:
            return []
        with system_context(reason="parties.certain_pairs"):
            links = self.same_person_links(
                addresses={(row.platform, row.normalized_value) for pair in candidates for row in pair.handles},
                shared=self.shared_sender_ids(),
            )
        linked = {address: {link.party for link in address_links} for address, address_links in links.items()}
        return [
            CertainSameAsPair(
                pair.left, pair.right, pair.normalized_value, min((pair.left, pair.right), key=_age), id=pair.id,
            )
            for pair in candidates
            if any(
                linked.get((row.platform, row.normalized_value)) == {pair.left.pk, pair.right.pk}
                for row in pair.handles
            )
        ]

    def batch_mergeable(self, actor: Any, ids: Iterable[Any]) -> set[Any]:
        """Return parties a person may manage and confirm as the same identity."""

        if StatementSourceMixin.source_kind_for(actor) != SourceKind.PERSON:
            return set()

        # Read on the party, the owner of the permission, whichever model's manager the caller used.
        parties = apps.get_model("parties", "Party")._default_manager
        rows = parties.including_trashed().with_actor(actor).with_action('manage').filter(pk__in=sorted(set(ids)))
        return set(rows.values_list("pk", flat=True))

    def preview_duplicates(
        self,
        *,
        actor: Any,
        sets: Sequence[Sequence[str]],
        certain: bool = False,
        groupings: Sequence[Sequence[str]] | None = None,
    ) -> list[DuplicateSetPreview]:
        """Each set of records ``actor`` confirms are one, as :meth:`merge_duplicates` would merge it now.

        Read in a fixed number of queries whatever the number of sets and members.
        A set merges when it holds two to :attr:`SET_MEMBERS` records, every one
        readable, live (neither trashed nor merged away) and of one kind, which a
        member of no kind adopts (``Party.kind_merge_blocker``); none is an
        account's own person, which a person merges by hand on the compare page;
        ``actor`` may merge every one in a batch (:meth:`batch_mergeable`); and no
        two of them were kept apart by a person. With ``certain`` each set must also
        be a certain pair (:meth:`certain_pairs`). The oldest member of the set's
        kind survives (the earliest ``created_at``, a source's creation time
        included: :func:`_age`), so a member of no kind never survives one of a
        kind, and the others fold into it in key order. More than
        :attr:`BATCH_SETS` sets refuse the batch. ``groupings`` names, per set, the
        fields a list grouped it by (names only): each that is a text merge field
        gets a row (:attr:`DuplicateSetPreview.grouping`).
        """

        confirmed = self._confirmed_sets(sets, groupings)
        return self._judge_sets(actor, confirmed, certain=certain, groupings=groupings)

    def merge_duplicates(
        self,
        *,
        actor: Any,
        sets: Sequence[Sequence[str]],
        certain: bool = False,
        digests: Sequence[str] | None = None,
        groupings: Sequence[Sequence[str]] | None = None,
    ) -> list[DuplicateSetOutcome]:
        """Merge each confirmed set into its survivor as ``actor``'s merge; return every outcome.

        A set merges exactly as confirmed. Its size, the actor's read of every
        member and the actor's batch permission (:meth:`batch_mergeable`) are
        checked first, for every set in one batch of reads (:meth:`_admission`), so
        a set the actor may not merge takes no lock and is not read further.
        Then, in its own transaction, its members, their same-person partners and
        every Handle any of them holds or names are locked in one pass
        (``Party.lock_merge_records``), the set is judged again under those locks
        (:meth:`preview_duplicates`), and a set whose shown facts changed since the
        preview (its ``digests`` entry, :attr:`DuplicateSetPreview.digest`, judged
        with the same ``groupings``, no longer matches) is refused with
        :attr:`CHANGED_REASON`, as is a member that changed
        since the person looked (merged elsewhere, trashed, kept apart from another)
        refuses the set rather than shrinking it. Then the others fold into the
        survivor in key order through ``Party.merge``, whose own permission and guards
        decide, under the person's confirmation of each pair. Values: each record's
        statements move as their sources' own and the provenance ranking decides
        what shows; an empty survivor field takes a merged record's value as a plain
        value the sources may still replace; no value is recorded as the person's
        choice (:attr:`BATCH_CONFIRMED_FIELDS`). Each set runs in its own
        transaction and stands alone: a refusal is reported with its reason, a merge
        a lock conflict stops (a deadlock, a lock that was not granted in time,
        :func:`is_lock_conflict`) as ``stopped``, and any other database failure (a
        statement timeout, a lost connection) as ``failed`` with
        :attr:`FAILED_REASON`, its error logged for an operator; the next set still
        runs. More than :attr:`BATCH_SETS` sets refuse the batch.
        """

        party_model = apps.get_model("parties", "Party")
        confirmed = self._confirmed_sets(sets, groupings)
        if digests is not None and len(digests) != len(confirmed):
            raise ValidationError({"digests": "Send one digest for each set."})
        readable = self._readable_members(actor, confirmed)
        permitted = self.batch_mergeable(actor, sorted({row.pk for row in readable.values()}))
        outcomes = []
        # Each set's own writes would publish row by row as it ran, a stream of changes every viewer refetches on.
        # The request's sets merge muted, collecting what they wrote, and every row a committed set wrote (its
        # records, and what their merge re-pointed) is published once after the last, each through its own gate.
        written = MutedChanges()
        with mute_changes(collect=written):
            for index, ids in enumerate(confirmed):
                if refusal := self._admission(ids, readable, permitted):
                    outcomes.append(DuplicateSetOutcome(ids, DuplicateMergeOutcome.REFUSED, reason=refusal))
                    continue
                try:
                    with transaction.atomic():
                        # The members the batch read before any lock (``_admission``) anchor the set's lock pass.
                        party_model.lock_merge_records(sorted((readable[pk] for pk in ids), key=lambda row: row.pk))
                        (preview,) = self._judge_sets(
                            actor, [ids], certain=certain, groupings=None if groupings is None else [groupings[index]],
                            permitted=permitted,
                        )
                        if preview.outcome is not None:
                            outcomes.append(DuplicateSetOutcome(ids, preview.outcome, reason=preview.reason))
                            continue
                        if digests is not None and preview.digest != digests[index]:
                            outcomes.append(
                                DuplicateSetOutcome(ids, DuplicateMergeOutcome.REFUSED, reason=self.CHANGED_REASON)
                            )
                            continue
                        survivor, *merged = preview.members
                        kept = survivor.with_actor(actor).merge(
                            records=[row.public_id for row in merged],
                            fill_empty=True,
                            confirmed_fields=self.BATCH_CONFIRMED_FIELDS,
                        )
                        # The survivor gained the merged records even where its own row was not written: it is
                        # collected with the set, so it is published once if the set commits.
                        publish_change(survivor, action="update", update_fields=None)
                except (PermissionDenied, ValidationError) as error:
                    outcomes.append(DuplicateSetOutcome(ids, DuplicateMergeOutcome.REFUSED, reason=_refusal(error)))
                except DatabaseError as error:
                    if is_lock_conflict(error):
                        outcomes.append(
                            DuplicateSetOutcome(ids, DuplicateMergeOutcome.STOPPED, reason=self.STOPPED_REASON)
                        )
                    else:
                        logger.exception("parties.merge_duplicates: the database failed one set; nothing of it merged")
                        outcomes.append(
                            DuplicateSetOutcome(ids, DuplicateMergeOutcome.FAILED, reason=self.FAILED_REASON)
                        )
                else:
                    outcomes.append(DuplicateSetOutcome(ids, DuplicateMergeOutcome.MERGED, survivor=kept))
        written.publish()
        return outcomes

    def _readable_members(
        self, actor: Any, confirmed: Sequence[tuple[str, ...]], *, statements: bool = False,
    ) -> Mapping[str, Any]:
        """The members of the sets within the size cap that ``actor`` reads, by the public id given, in one read.

        ``statements`` loads with them the handle statements they show ``actor``
        (:meth:`readable_statements_prefetch`), inside that same read.
        Retired members remain readable here so the set reports their lifecycle refusal.
        """

        party_model = apps.get_model("parties", "Party")
        named = {pk for ids in confirmed if len(ids) <= self.SET_MEMBERS for pk in ids}
        readable = party_model._default_manager.including_trashed().with_actor(actor)
        if statements:
            readable = readable.prefetch_related(self.readable_statements_prefetch(actor))
        return instances_from_public_ids(party_model, named, queryset=readable)

    def _admission(self, ids: Sequence[str], readable: Mapping[str, Any], permitted: Collection[Any]) -> str:
        """Why a set is refused before it is locked or read further, or ``""``.

        Its size, the actor's read of every member, then the actor's batch
        permission on every member (``permitted``, from :meth:`batch_mergeable`).
        """

        if not 2 <= len(ids) <= self.SET_MEMBERS:
            return f"Choose two to {self.SET_MEMBERS} records to merge as one."
        if any(pk not in readable for pk in ids):
            return "A record is gone or you may not read it."
        if any(readable[pk].pk not in permitted for pk in ids):
            return "Only a person managing every record may merge them in a batch."
        return ""

    def _confirmed_sets(
        self, sets: Sequence[Sequence[str]], groupings: Sequence[Sequence[str]] | None = None,
    ) -> list[tuple[str, ...]]:
        confirmed = [tuple(dict.fromkeys(str(pk) for pk in ids)) for ids in sets]
        if len(confirmed) > self.BATCH_SETS:
            raise ValidationError({"sets": f"Merge at most {self.BATCH_SETS} sets of records in one batch."})
        if groupings is not None and len(groupings) != len(confirmed):
            raise ValidationError({"groupings": "Name the grouping fields of each set, or of none."})
        return confirmed

    def _judge_sets(
        self,
        actor: Any,
        confirmed: Sequence[tuple[str, ...]],
        *,
        certain: bool,
        groupings: Sequence[Sequence[str]] | None = None,
        permitted: Collection[Any] | None = None,
    ) -> list[DuplicateSetPreview]:
        """Judge every confirmed set against the live records in one batch of reads (:meth:`preview_duplicates`).

        ``permitted`` is the actor's batch permission (:meth:`batch_mergeable`) when
        the caller asked it once for the whole batch, as :meth:`merge_duplicates`
        does before any lock; ``Party.merge`` still checks write on every record.
        """

        party_model = apps.get_model("parties", "Party")
        readable = party_model._default_manager.with_actor(actor)
        # With the statements the dialog lists, read once for every member and digested (the schema reuses them).
        found = self._readable_members(actor, confirmed, statements=True)
        pks = sorted({row.pk for row in found.values()})
        people, organizations = self.party_kinds(pks)
        if permitted is None:
            permitted = self.batch_mergeable(actor, pks)
        stance = party_model.same_as.model.statements.model
        # The same keep-apart decision ``StatementPairManager.kept_separate`` reads, for every pair of the sets at once.
        kept_apart = set(
            stance._base_manager.filter(
                superseded__isnull=True,
                subject__left_id__in=pks,
                subject__right_id__in=pks,
                aspect=party_model.same_as.model.pair_name,
                applied=True,
                snak=stance.StatementSnak.NO_VALUE,
            ).values_list("subject__left_id", "subject__right_id")
        )
        review = readable.same_as_pairs(limit=101, parties=pks) if certain and pks else []
        sure = {(pair.left.pk, pair.right.pk) for pair in self.certain_pairs(review, actor=actor)}
        kinds = apps.get_model("parties", "RelationshipKind").PartyKind

        def kind_of(pk: Any) -> Any:
            return kinds.PERSON if pk in people else kinds.ORGANIZATION if pk in organizations else None

        previews = []
        for ids in confirmed:
            # A member of no kind adopts the others' kind (``Party.kind_merge_blocker``), so it never survives them.
            members = sorted(
                (found[pk] for pk in ids if pk in found), key=lambda row: (kind_of(row.pk) is None, _age(row)),
            )
            keys = [row.pk for row in members]
            if admission := self._admission(ids, found, permitted):
                reason = admission
            elif any(row.is_trashed or row.merged_into_id is not None for row in members):
                reason = "A record is trashed or already merged into another."
            elif kind_refusal := party_model.kind_merge_blocker(kind_of(keys[0]), map(kind_of, keys[1:])):
                reason = kind_refusal
            elif any(people.get(pk) is not None for pk in keys):
                reason = "An account's own person is merged by hand, on the compare page."
            elif any((left, right) in kept_apart for left, right in combinations(sorted(keys), 2)):
                reason = "A person kept two of these records apart."
            else:
                reason = ""
            if reason:
                previews.append(DuplicateSetPreview(tuple(members), DuplicateMergeOutcome.REFUSED, reason))
            elif certain and (len(keys) != 2 or (min(keys), max(keys)) not in sure):
                previews.append(
                    DuplicateSetPreview(tuple(members), DuplicateMergeOutcome.NOT_CERTAIN, "No longer a certain pair.")
                )
            else:
                previews.append(DuplicateSetPreview(tuple(members), None))
        # Only a set the actor may merge discloses its members' values.
        differing = self._differing_fields(
            actor, [preview.members if preview.outcome is None else () for preview in previews], people, groupings,
        )
        judged = [
            replace(preview, disagreements=differing[index][0], fills=differing[index][1], grouping=differing[index][2])
            for index, preview in enumerate(previews)
        ]
        return [
            replace(preview, digest=self._shown_digest(preview)) if preview.outcome is None else preview
            for preview in judged
        ]

    def readable_statements_prefetch(self, actor: Any) -> Prefetch:
        """The handle statements a party shows ``actor``, each with its handle read through ``actor``."""

        handles = apps.get_model("parties", "Handle").objects.with_actor(actor)
        return Prefetch(
            "partystatement_set",
            queryset=self.handle_statements().for_reader(actor).prefetch_related(Prefetch("handle", queryset=handles)),
            to_attr="_readable_handle_statements",
        )

    @staticmethod
    def _shown_digest(preview: DuplicateSetPreview) -> str:
        """The keyed digest of what the dialog shows of a set (:attr:`DuplicateSetPreview.digest`).

        It covers what the reader was shown and nothing else: each member's id,
        name, creation time, first-met note (as the reader's gates leave it) and
        the readable handle statements with their source and handle, the
        survivor, and the disagreements, the fills and the grouping rows with the values that will show.
        """

        def statement(row: Any) -> list[Any]:
            handle = row.handle
            return [
                public_id_for(type(row), row.pk), str(row.source_kind),
                *([handle.public_id, str(handle.platform), handle.value] if handle is not None else []),
            ]

        return keyed_facts_digest(DUPLICATE_SET_DIGEST, {
            "members": [
                {
                    "id": row.public_id,
                    "name": row.display_name,
                    "created": row.created_at.isoformat() if row.created_at else None,
                    "first_met": row.first_met_note,
                    "statements": sorted(statement(item) for item in row._readable_handle_statements),
                }
                for row in preview.members
            ],
            "survivor": preview.members[0].public_id if preview.members else None,
            "disagreements": [[row.field, list(row.values), row.shown] for row in preview.disagreements],
            "fills": [[row.field, list(row.values), row.shown] for row in preview.fills],
            "grouping": [[row.field, list(row.values), row.shown] for row in preview.grouping],
        })

    @staticmethod
    def _differing_fields(
        actor: Any,
        sets: Sequence[Sequence[Any]],
        people: Mapping[Any, Any],
        groupings: Sequence[Sequence[str]] | None = None,
    ) -> list[tuple[tuple[MergeFieldValues, ...], tuple[MergeFieldValues, ...], tuple[MergeFieldValues, ...]]]:
        """For each set, its disagreements, fills and grouping rows (:class:`DuplicateSetPreview`), in fixed reads.

        A merge field whose values differ is a disagreement when its members state
        at least two different values, else a fill: one value stated, the rest
        empty. A field ``groupings`` names for the set that is a text merge field
        gets a grouping row whether or not its values differ. Each row carries every
        member's value and what the survivor will show.

        ``sets`` hold members read through ``actor`` and the person rows are read
        through it too, so each field's own ``read__<field>`` gate has hidden what
        the actor may not read, as on the record read, for the whole batch at
        once. A field hidden on any member of a set is not compared there: the
        actor sees neither its values nor whether they differ.
        """

        party_model = apps.get_model("parties", "Party")
        person_model = apps.get_model("parties", "Person")
        pks = sorted({row.pk for members in sets for row in members})
        if not pks:
            return [((), (), ()) for _members in sets]
        persons = person_model._default_manager.with_actor(actor).in_bulk([pk for pk in pks if pk in people])
        owners: dict[str, tuple[Any, str]] = {}
        stated: defaultdict[tuple[str, Any], list[Any]] = defaultdict(list)
        for statements in (party_model.statements, person_model.statements):
            aspects = {
                aspect: declaration
                for aspect, declaration in statements.model.statement_aspects.items()
                if declaration.fields and not declaration.members
            }
            for aspect, declaration in aspects.items():
                for name in declaration.fields:
                    owners[name] = (statements.model, aspect)
            rows = (
                statements.model._base_manager.filter(subject_id__in=pks, aspect__in=list(aspects))
                .filter(superseded__isnull=True, status=statements.model.StatementStatus.ASSERTED, applied=True)
                .filter(snak=statements.model.StatementSnak.VALUE)
                .select_related("subject", "link")
            )
            for row in rows:
                stated[row.aspect, row.subject_id].append(row)

        def text(value: Any) -> str | None:
            if value in (None, ""):
                return None
            return value.isoformat() if hasattr(value, "isoformat") else str(value)

        personal = set(party_model.merge_scalar_fields_of("person")) - set(party_model.merge_scalar_fields_of(None))

        def source_of(row: Any, name: str) -> Any:
            return persons.get(row.pk, row) if name in personal else row

        def is_text(name: str) -> bool:
            field = (person_model if name in personal else party_model)._meta.get_field(name)
            return isinstance(field, models.CharField | models.TextField)

        result: list[tuple[tuple[MergeFieldValues, ...], tuple[MergeFieldValues, ...], tuple[MergeFieldValues, ...]]]
        result = []
        for index, members in enumerate(sets):
            if len(members) < 2:
                result.append(((), (), ()))
                continue
            kind = "person" if all(row.pk in people for row in members) else None
            fields = party_model.merge_scalar_fields_of(kind)
            grouped = set(groupings[index]) if groupings is not None else set()
            disagreements: list[MergeFieldValues] = []
            fills: list[MergeFieldValues] = []
            grouping: list[MergeFieldValues] = []
            for name in fields:
                sources = [source_of(row, name) for row in members]
                if any(name in redacted_fields(source) for source in sources):
                    continue
                values = tuple(text(getattr(source, name, None)) for source in sources)
                differ = len(set(values)) > 1
                if not differ and not (name in grouped and is_text(name)):
                    continue
                _model, aspect = owners.get(name, (None, ""))
                candidates = [statement for row in members for statement in stated.get((aspect, row.pk), ())]
                if candidates:
                    winner = min(candidates, key=lambda statement: statement.sort_key())
                    shown = text(winner.stated_value(name))
                else:
                    shown = next((value for value in values if value is not None), None)
                compared = MergeFieldValues(name, values, shown)
                if name in grouped and is_text(name):
                    grouping.append(compared)
                if differ:
                    given = {value for value in values if value is not None}
                    (disagreements if len(given) > 1 else fills).append(compared)
            result.append((tuple(disagreements), tuple(fills), tuple(grouping)))
        return result

    def for_user(self, user: Any, *, adopt: Any = None) -> Any:
        """Return the :class:`Person` linked to ``user``, get-or-created on the ``user`` O2O.

        The single owner of the one-Person-per-user invariant: every identity-link
        writer (OIDC first login, the connect flows, messaging reaction attribution)
        routes through here, so a user never grows two person rows. Targets the
        ``Person`` model explicitly, runs within the caller's ``system_context``, and
        stamps ``created_by``, so the user also owns their Person.

        ``adopt`` is an existing Person a trusted ingress resolved as this user
        (an imported contact, carried by IAM's person event): it becomes the user's
        Person instead of a new row, keeping its identity and statements, and its
        ownership passes to the account, as a Person created here is owned by its
        user. A Person already linked to another user, or a user already linked to
        another Person, refuses rather than moving an identity.
        """

        person_model = apps.get_model("parties", "Person")
        if adopt is None:
            person, _created = person_model.objects.get_or_create(
                user=user,
                defaults={"display_name": _user_display_name(user), "created_by_id": user.pk},
            )
            return person
        with transaction.atomic():
            person = person_model._base_manager.filter(pk=adopt.pk).lock_if_supported().get()
            linked = person_model._base_manager.filter(user=user).exclude(pk=person.pk).exists()
            if linked or person.user_id not in (None, user.pk):
                raise ValidationError({"user": "This person and this account already have other identities."})
            if person.user_id is None:
                person.user, person.owner = user, user
                person.save(update_fields=["user", "owner", "updated_at"])
            return person

    def follow_user_name(self, user: Any) -> None:
        """Rename ``user``'s linked :class:`Person` after the account, as :meth:`for_user` names it.

        Runs within the caller's ``system_context``; a person already carrying
        the account's name is left untouched, and so is one whose name a source
        states (an adopted contact): the ``identity`` aspect's survivorship owns it.
        A person's own statement of their name is no source: it follows the account.
        """

        name = _user_display_name(user)
        person_model = apps.get_model("parties", "Person")
        party_model = apps.get_model("parties", "Party")
        stated = party_model.statements.model._base_manager.filter(
            aspect="identity", applied=True, superseded__isnull=True
        ).exclude(source_kind=SourceKind.PERSON)
        people = person_model.objects.filter(user=user).exclude(display_name=name)
        for person in people.exclude(pk__in=stated.values("subject_id")):
            person.display_name = name
            person.save(update_fields=["display_name", "updated_at"])

    def search_display_name(self, query: str, *, limit: int = 20) -> list[Any]:
        """Return a bounded actor-visible people list filtered by display name."""

        bounded = clamp_page_size(limit)
        return list(
            self.canonical()
            .filter(display_name__icontains=query.strip())
            .order_by("display_name", "sqid")[:bounded]
        )

    def identity_for_user_id(self, user_id: Any) -> Any | None:
        """Return the existing Person party linked to ``user_id`` without creating one."""

        person_model = apps.get_model("parties", "Person")
        party_id = self.sudo(reason="parties.party.identity_for_user").person_id_for_user(user_id)
        return person_model._base_manager.filter(pk=party_id).first() if party_id is not None else None

    def user_for(self, party: Any) -> Any | None:
        """Return the platform user linked to ``party`` when it is a Person.

        This manager owns the Party-to-Person MTI lookup so consumers never
        inspect the concrete child table or its base manager themselves. An
        organization or external Person without a user resolves to ``None``.
        """

        return self.sudo(reason="parties.party.user_for").account_for_party(party.pk)

    def ingest_connections(
        self, parsed_connections: Iterable[tuple[ParsedConnection, Any]], *, created_by_id: Any, asserted_by: Any
    ) -> list[Any]:
        """Idempotently land parsed social connections and return their Person rows.

        The batch entry point: the source user, its anchor Party, and each required
        ``RelationshipKind`` resolve once for the whole run — a friends export is
        thousands of records and must not repeat loop-invariant lookups.
        Each item pairs the parsed value with its observed RecordLink. Records land
        in separate transactions, so one bad record fails alone. Organization names
        in social exports are free text, not stable identities, so an employer
        lands as ``Relationship.other_name`` exactly like directory employment.
        """

        if StatementSourceMixin.source_kind_for(to_subject_ref(asserted_by)) != SourceKind.IMPORT:
            raise ValidationError("Connection exports require an identified IMPORT integration.")
        user_model = apps.get_model(settings.AUTH_USER_MODEL)
        with system_context(reason="parties.connection.ingest"):
            user = user_model._base_manager.get(pk=created_by_id)
            anchor_party = self.for_user(user)
            kinds: dict[Any, Any] = {}
            return [
                self._ingest_connection(
                    parsed, link=link, anchor_party=anchor_party, kinds=kinds,
                    created_by_id=created_by_id, asserted_by=asserted_by,
                )
                for parsed, link in parsed_connections
            ]

    def _ingest_connection(
        self,
        parsed: ParsedConnection,
        *,
        link: Any,
        anchor_party: Any,
        kinds: dict[Any, Any],
        created_by_id: Any,
        asserted_by: Any,
    ) -> Any:
        """Land one parsed connection and return its Person.

        The source account's user is the relationship anchor. The imported person
        becomes its ``acquaintance`` from ``connected_at`` onward; normal handle
        assertions name the supplied IMPORT integration and are never preferred: an
        export is a source, not the person's decision. It decides the handle's party
        (confidence 1.0) only when the handle names an account by a real identifier
        (:meth:`Handle.identified_connection`); a name alone lands at 0.4, for review.
        Optional email and employment facts compose the same Handle, PartyStatement
        and Relationship owners.
        """

        handle_model = apps.get_model("parties", "Handle")
        relationships = apps.get_model("parties", "Relationship").objects
        if to_subject_ref(link.stream.integration) != to_subject_ref(asserted_by):
            raise ValidationError("The connection link must belong to its asserting integration.")
        with transaction.atomic():
            handle = handle_model.objects.upsert(
                platform=parsed.handle.platform,
                value=parsed.handle.value,
                external_id=parsed.handle.external_id,
                display_name=parsed.handle.display_name,
                metadata=parsed.handle.metadata,
                created_by_id=created_by_id,
            )
            person = self._connection_person(
                handle,
                display_name=parsed.handle.display_name or parsed.handle.value,
                asserted_by=asserted_by,
                created_by_id=created_by_id,
            )
            parent = apps.get_model("parties", "Party")._base_manager.get(pk=person.pk)
            apps.get_model("integrate", "RecordLink").objects.bind_target(link, parent)
            self.assert_handle(
                person,
                handle,
                confidence=1.0 if handle_model.identified_connection(parsed.handle) else 0.4,
                asserted_by=asserted_by,
                link=link,
                evidence=[handle],
            )
            if parsed.email:
                email = handle_model.objects.upsert(
                    platform=handle_model.Platform.EMAIL,
                    value=parsed.email,
                    display_name=person.display_name,
                    created_by_id=created_by_id,
                )
                self.assert_handle(
                    person, email, confidence=1.0, asserted_by=asserted_by, link=link, evidence=[handle],
                )
            relationships.land_acquaintance(
                anchor_party,
                person,
                connected_at=parsed.connected_at,
                kinds=kinds,
                created_by_id=created_by_id,
                asserted_by=asserted_by,
                link=link,
                evidence=handle,
            )
            employer = parsed.organization.strip()
            relationships.land_employment(
                person,
                [Employment(employer, parsed.title)] if employer else [],
                kinds=kinds,
                created_by_id=created_by_id,
                asserted_by=asserted_by,
                link=link,
                evidence=[handle],
            )
            parent.statements.set(
                aspect="identity",
                values={"display_name": parsed.handle.display_name or parsed.handle.value},
                asserted_by=asserted_by,
                link=link,
                evidence=[EvidenceReference.of(handle)],
            )
            person.refresh_from_db()
            return person

    def _connection_person(self, handle: Any, *, display_name: str, asserted_by: Any, created_by_id: Any) -> Any:
        """Return the handle's Person; identity statements own subsequent names.

        The person who holds the handle, by the holding rule :meth:`people_for_emails`
        answers with (:meth:`_holders`: through merge survivors, never an
        organization or a trashed person); otherwise the untrashed person an earlier
        run of the same import linked it to, since a claim awaiting review, or one
        the person dismissed, resolves nothing; a re-import therefore never mints a
        second person, and one whose earlier person is trashed mints a new one.
        An existing name is never overwritten: it may be user-curated, and export
        text must not clobber curation on every re-run.
        """

        person_model = apps.get_model("parties", "Person")
        held = self._holders([handle]).get(handle.pk)
        if held is not None and held[1] is not None:
            return held[1]
        party_id = (
            apps.get_model("parties", "PartyStatement")
            ._base_manager.filter(
                handle=handle,
                aspect="handle",
                asserted_by=str(to_subject_ref(asserted_by)),
                subject__is_trashed=False,
            )
            .order_by("pk")
            .values_list("subject_id", flat=True)
            .first()
        )
        if party_id is not None:
            person = person_model._base_manager.filter(pk=party_id).first()
            if person is not None:
                return person
        return person_model.objects.create(
            display_name=display_name or person_model.PLACEHOLDER_NAME,
            created_by_id=created_by_id,
        )

    def people_for_emails(self, emails: Iterable[str]) -> list[EmailHolder]:
        """Return the people the given email addresses name, each with the basis it names them by; decide nothing.

        ``emails`` come in the caller's preference order, and so does the answer: per
        address, at most one person on each basis, in this order (:class:`EmailBasis`):

        1. ``ACCOUNT``: the user account with that address is its user's existing
           Person (``UserManager.person_for_email``'s rule: an address two
           accounts share names nobody); an account without a Person names
           nobody, and a caller that needs one asks ``for_user`` itself;
        2. ``HELD``: the first email handle of the address that a live Person
           holds names them, through merge survivors;
        3. ``CLAIM``: whenever no live Person holds the address, the one live
           person a current asserted contact claim proposes a handle of it for;
           two claimants name nobody.

        A holder that is no live Person (an organization, a trashed person) does
        not count as holding the address: the next handle a live Person holds
        answers ``HELD``, and with none the claims answer, so a person minted
        earlier for an organization's address is found again by their claim.
        Handles compare by ``Handle.normalized_value``, so an alias of the address
        (a Gmail dot or plus-tag) is the same address whichever row holds it (the account
        compares by the account's own normalization). A trashed person, an
        organization and a merged-away row are nobody's answer. One person may come
        under several bases, and an address two people share (a family's) names
        them both: each caller applies its own policy, and only a ``HELD`` holder
        holds the address. Any batch reads in a bounded number of queries, and the
        lookup writes nothing. This is a system identity lookup: the caller gates
        what it reveals.
        """

        handle_model = apps.get_model("parties", "Handle")
        person_model = apps.get_model("parties", "Person")
        users = get_user_model().objects
        given = [email for email in dict.fromkeys(emails) if email.strip()]
        if not given:
            return []
        values = {email: handle_model.normalize_value(handle_model.Platform.EMAIL, email) for email in given}
        addresses = {email: users.normalize_email(email) for email in given}
        live = person_model._base_manager.filter(is_trashed=False, merged_into__isnull=True)
        account_people = self.account_people(given)
        with system_context(reason="parties.people_for_emails"):
            known = list(
                handle_model._base_manager.filter(
                    platform=handle_model.Platform.EMAIL, normalized_value__in=set(values.values())
                ).order_by("pk")
            )
            holders = self._holders(known)
            held: dict[str, tuple[Any, Any]] = {}
            for handle in known:
                if (holding := holders.get(handle.pk)) is not None and holding[1] is not None:
                    held.setdefault(handle.normalized_value, holding)
            statements = self.handle_statements()
            claims: defaultdict[str, dict[Any, Any]] = defaultdict(dict)
            for value, subject_id, handle_id in (
                statements.filter(handle__in=known, subject__in=live.values("pk"))
                .standing()
                .order_by("handle_id")
                .values_list("handle__normalized_value", "subject_id", "handle_id")
            ):
                claims[value].setdefault(subject_id, handle_id)
            claimed = {value: next(iter(found.items())) for value, found in claims.items() if len(found) == 1}
            claimants = live.in_bulk([subject_id for subject_id, _handle_id in claimed.values()])
        by_pk = {handle.pk: handle for handle in known}
        answer = []
        for email in given:
            holding = held.get(values[email], (None, None))
            if (person := account_people.get(addresses[email])) is not None:
                own_handle = holding[0] if holding[1] is not None and holding[1].pk == person.pk else None
                answer.append(EmailHolder(email, person, EmailBasis.ACCOUNT, own_handle))
            if holding[1] is not None:
                answer.append(EmailHolder(email, holding[1], EmailBasis.HELD, holding[0]))
            elif (claim := claimed.get(values[email])) is not None and claim[0] in claimants:
                answer.append(EmailHolder(email, claimants[claim[0]], EmailBasis.CLAIM, by_pk[claim[1]]))
        return answer

    def account_people(self, emails: Iterable[str]) -> dict[str, Person]:
        """Return the live Person of the one person account each address signs in with, by the account's address.

        The rule :meth:`people_for_emails` answers ``ACCOUNT`` by
        (``UserManager.person_for_email``'s: an address two accounts share names
        nobody, and an account without a Person names nobody). Keys are the
        accounts' own normalized addresses (``UserManager.normalize_email``). A
        system identity read in two queries; the caller gates what it reveals.
        """

        users = get_user_model().objects
        addresses = {users.normalize_email(email) for email in emails} - {""}
        if not addresses:
            return {}
        live = apps.get_model("parties", "Person")._base_manager.filter(is_trashed=False, merged_into__isnull=True)
        with system_context(reason="parties.account_people"):
            accounts: defaultdict[str, list[Any]] = defaultdict(list)
            for user in users.people().filter(email__in=addresses):
                accounts[user.email].append(user)
            owners = {found[0].pk: address for address, found in accounts.items() if len(found) == 1}
            return {owners[person.user_id]: person for person in live.filter(user_id__in=list(owners))}

    def lookup_emails(self, emails: Iterable[str], *, lookup: EmailLookup | None = None) -> EmailLookup:
        """Return ``lookup`` (new by default) knowing whom each of ``emails`` names and which an account signs in with.

        Only an address it has not read, or one a record of its page changed
        since (:attr:`EmailLookup.changed`), is read: its holders through
        :meth:`people_for_emails`, its lapsed holders (:meth:`lapsed_holders`),
        and whether a person account signs in with it in any spelling or alias, the one
        given or one a handle holds, compared by iam's own key and by the
        handle's normalized one (``UserManager.sign_in_addresses``). An address
        a lapsed holder keeps is still theirs, so a claim names nobody by it:
        the claim basis is left out of its holders.
        Writes nothing; the caller reads it under the locks of the addresses it
        decides on.
        """

        lookup = EmailLookup() if lookup is None else lookup
        given = [email for email in dict.fromkeys(emails) if email.strip()]
        wanted = [email for email in given if (key := _email_key(email)) not in lookup.holders or key in lookup.changed]
        if not wanted:
            return lookup
        keys = {_email_key(email) for email in wanted}
        handle_model = apps.get_model("parties", "Handle")
        lapsed = self.lapsed_holders(handle_model.Platform.EMAIL, keys)
        lookup.holders.update((key, []) for key in keys)
        for key in keys:
            lookup.lapsed[key] = lapsed.get(key, set())
        for holder in self.people_for_emails(wanted):
            key = _email_key(holder.email)
            found = lookup.holders[key]
            if holder.basis == EmailBasis.CLAIM and lookup.lapsed[key]:
                continue
            if not any(row.basis == holder.basis and row.person.pk == holder.person.pk for row in found):
                found.append(holder)
        with system_context(reason="parties.lookup_emails"):
            spellings = {
                *wanted,
                *handle_model._base_manager.filter(
                    platform=handle_model.Platform.EMAIL, normalized_value__in=keys
                ).values_list("value", flat=True),
            }
        lookup.sign_in.difference_update(keys)
        signed_in = get_user_model().objects.sign_in_addresses(spellings, key=_email_key)
        lookup.sign_in.update(_email_key(email) for email in signed_in)
        lookup.changed.difference_update(keys)
        return lookup

    def lapsed_holders(self, platform: str, values: Collection[str]) -> dict[str, set[Any]]:
        """Return, by matching key, the IDs of trashed parties who still hold an address of ``platform``.

        Such a person (trashed, never merged away) has an applied, current
        statement of a handle of the address in some spelling or alias: a restore makes
        them its holder again, so what a source may state about the address, and
        who may confirm it, treats them as its holder (:meth:`lookup_emails`).
        :meth:`people_for_emails` answers nobody for them and stays as it is.
        One read; ``values`` are normalized (``Handle.normalize_value``).
        """

        if not values:
            return {}
        lapsed: defaultdict[str, set[Any]] = defaultdict(set)
        with system_context(reason="parties.lapsed_holders"):
            rows = self.handle_statements().applied().filter(
                handle__platform=platform,
                handle__normalized_value__in=sorted(values),
                subject__is_trashed=True,
                subject__merged_into__isnull=True,
            )
            for value, subject_id in rows.values_list("handle__normalized_value", "subject_id"):
                lapsed[value].add(subject_id)
        return dict(lapsed)

    def holding_blocker(self, party: Any, handle: Any, *, author: Any) -> str | None:
        """Return why ``author``'s stance may not make ``party`` the holder of ``handle``'s address, else ``None``.

        A person's stance that wins a handle (a confirmation, taking control, a
        restored confirmation) gives ``party`` the address and what is
        attributed to it. Its holders are read by the address, its platform and
        person-matching key in every spelling or alias, as the page lookup reads them: each
        live party a handle of it resolves to (through merge survivors, an
        organization included), each lapsed holder (:meth:`lapsed_holders`), and,
        for an email address, the person of the person account that signs in
        with it (:meth:`lookup_emails`). An account's sign-in address is its
        own: ``party`` may take it when it is that account's person, and nobody
        may while the account has no person. Otherwise ``author`` needs
        ``write`` on every holder but ``party``. The refusal is one message,
        whoever holds the address, so it reveals no holder ``author`` cannot read.
        """

        handle_model = apps.get_model("parties", "Handle")
        party_model = apps.get_model("parties", "Party")
        refusal = "This address cannot be given to this party."
        platform, value = handle.platform, handle.normalized_value
        with system_context(reason="parties.holding_blocker"):
            resolved = handle_model._base_manager.filter(platform=platform, normalized_value=value, party__isnull=False)
            survivors = party_model.canonical_ids(set(resolved.values_list("party_id", flat=True)))
            live = party_model._base_manager.filter(pk__in=set(survivors.values()), is_trashed=False)
            holders = set(live.values_list("pk", flat=True))
        holders |= self.lapsed_holders(platform, {value}).get(value, set())
        if platform == handle_model.Platform.EMAIL:
            lookup = self.lookup_emails([handle.value])
            accounts = {row.person.pk for row in lookup.named(handle.value) if row.basis == EmailBasis.ACCOUNT}
            if party.pk in accounts:
                return None
            if lookup.signs_in([handle.value]) and not accounts:
                return refusal
            holders |= accounts
        holders.discard(party.pk)
        rows = party_model._base_manager.filter(pk__in=holders) if holders else ()
        return refusal if any(not row.with_actor(author).has_access("write") for row in rows) else None

    def _holders(self, handles: Sequence[Any]) -> dict[Any, tuple[Any, Any | None]]:
        """Return each handle's merge survivor and the live Person holding it, by handle pk, in bounded reads.

        The survivor's party is followed to its own survivor; a party that is no
        Person, or a trashed one, holds nothing (``None``). A handle whose survivor
        has no party is absent.
        """

        handle_model = apps.get_model("parties", "Handle")
        person_model = apps.get_model("parties", "Person")
        loaded = {handle.pk: handle for handle in handles}
        redirects = handle_model.canonical_ids([handle.pk for handle in handles if handle.merged_into_id is not None])
        loaded.update(handle_model._base_manager.in_bulk(set(redirects.values()) - set(loaded)))
        survivors = {handle.pk: loaded[redirects.get(handle.pk, handle.pk)] for handle in handles}
        parties = apps.get_model("parties", "Party").canonical_ids(
            {survivor.party_id for survivor in survivors.values() if survivor.party_id is not None}
        )
        people = person_model._base_manager.filter(is_trashed=False).in_bulk(set(parties.values()))
        return {
            pk: (survivor, people.get(parties.get(survivor.party_id)))
            for pk, survivor in survivors.items()
            if survivor.party_id is not None
        }

    def contact_person(self, link: RecordLink) -> Person | None:
        """Resolve a contact through its native generic target and Person relation."""

        return self._linked_party(link, apps.get_model("parties", "Person"))

    def contact_people(self, links: Iterable[RecordLink]) -> dict[Any, Person | None]:
        """Return the live Person each link names, keyed by link pk and read once for the batch.

        A trashed person is nobody's target: it, like an unbound link, maps to
        ``None``. The one rule a directory's comparison, its absence sweep, its
        target resolution and the ingest's rebinding guard share.
        """

        return self._live_parties(links, apps.get_model("parties", "Person"))

    def _live_parties(self, links: Iterable[RecordLink], model: Any) -> dict[Any, Any | None]:
        """Return each link's untrashed ``model`` child (Person or Organization) by link pk; ``None`` while unbound."""

        links = list(links)
        prefetch_related_objects(
            links, GenericPrefetch("target", [self.model._base_manager.select_related(model._meta.model_name)])
        )
        linked = {link.pk: self._linked_party(link, model) for link in links}
        ids = [row.pk for row in linked.values() if row is not None]
        live = {row.pk: row for row in model.objects.untrashed().filter(pk__in=ids)} if ids else {}
        return {pk: live.get(row.pk) if row is not None else None for pk, row in linked.items()}

    @staticmethod
    def _linked_party(link: RecordLink, model: Any) -> Any | None:
        """Resolve ``link``'s Party target to its ``model`` child (Person or Organization); ``None`` while unbound."""

        target = link.target
        if target is None:
            if link.target_content_type_id is not None or link.target_object_id:
                raise ValidationError("The contact's linked target no longer exists.")
            return None
        child = concrete_child(target, model) if isinstance(target, apps.get_model("parties", "Party")) else None
        if child is None:
            raise ValidationError(f"A contact target must be a Party of kind {model.__name__}.")
        return child

    def holding_links(self, link: RecordLink, replaces: Sequence[RecordLink] = (), *, readmitted: bool) -> set[Any]:
        """Return the keys of ``link`` and of the links it ``replaces`` whose party stays or passes to it unadmitted.

        Such a link is bound and observing (neither tombstoned nor withdrawn)
        and, for a replaced one, of ``link``'s stream: ``link`` keeps its own
        party, and a merge at the source hands the replaced record's over. Where
        ``link`` returning from a tombstone is ``readmitted`` (a contact of a
        directory that adopts, ``DirectoryBackend.adopts_existing_people``), its
        party is a candidate admitted again (:meth:`adoption_blocker`), as is any
        other link's; elsewhere (a directory that adopts nobody, a stream that
        writes back, an organization) ``link`` keeps its bound party through a
        tombstone.
        """

        rows = (
            type(link)
            .objects.sudo(reason="parties.holding_links")
            .filter(
                pk__in=[link.pk, *(row.pk for row in replaces)],
                stream_id=link.stream_id,
                target_object_id__isnull=False,
            )
        )
        holding = set(rows.observing().values_list("pk", flat=True))
        if link.target_object_id and not readmitted:
            holding.add(link.pk)
        return holding

    def _naming_links(self, party_ids: Iterable[Any]) -> Any:
        """Return the links naming any of ``party_ids`` that have not withdrawn it, each with its stream.

        A tombstoned link still names its party: a record that returns lands
        there again once admitted, so no other contact of its source takes the
        party meanwhile.
        """

        parties = apps.get_model("parties", "Party")._base_manager.filter(pk__in=list(party_ids))
        return (
            apps.get_model("integrate", "RecordLink")
            .objects.sudo(reason="parties.naming_links")
            .filter(pk__in=parties.values("record_links"))
            .exclude(status=LinkStatus.WITHDRAWN)
            .select_related("stream")
        )

    def backdate_creation(self, pk: Any, at: datetime | None) -> datetime | None:
        """Move party ``pk``'s ``created_at`` back to ``at`` when ``at`` is earlier; return the time it moved to.

        The one rule that moves a party's creation time after its insert: only
        earlier, never later and never past now (:meth:`Party.backdate_creation`,
        the instance form, calls it). A tracked update of the canonical row compared
        in SQL, under the caller's changeset: history records one version, the
        change feed publishes the party (or collects it under ``mute_changes``), and
        ``updated_at`` is stamped. A party already as old costs one read and writes
        nothing: no version, no event. ``None`` when ``at`` is ``None`` or nothing
        moved.
        """

        if at is None:
            return None
        now = timezone.now()
        at = min(at, now)
        parties = apps.get_model("parties", "Party")
        rows = parties._base_manager.filter(pk=pk, created_at__gt=at)
        if not rows.exists() or not rows.update(created_at=at, **auto_now_stamps(parties, now)):
            return None
        return at

    def backdate_from_sources(self) -> tuple[int, int, int, datetime | None, datetime | None]:
        """Move each party's creation time back to the earliest its directory records state; return what it did.

        The repair for parties imported before a contact carried its source's
        creation time, run at every provision and as ``backdate_parties_from_sources``:
        each canonical party's ``created_at`` becomes the earliest of its own and
        the creation time each of its directory records' stored payloads states
        (:func:`~angee.parties.backends.payload_created_at`), through
        :meth:`Party.backdate_creation`. It needs no knowledge of which record
        made the party: a party takes the minimum of every record it holds, and a
        merge survivor holds the records it folded in. ``moved`` parties moved and
        ``kept`` were already as old; ``unstated`` records' contact payloads state
        no time (stored before a contact carried one, or from a source that states
        none), which only a re-read of the source fills, never this repair. The
        result is ``(moved, kept, unstated, oldest, newest)``: ``oldest`` and
        ``newest`` are the earliest and the latest creation time it moved a party
        to, ``None`` when it moved none. Idempotent: a second run moves nothing.
        """

        reason = "parties.backdate_from_sources"
        parties = apps.get_model("parties", "Party")
        directories = apps.get_model("parties", "Directory")._base_manager.values("pk")
        earliest: dict[Any, datetime] = {}
        unstated = 0
        with changeset(fresh=True, activity="system", change_reason=reason), system_context(reason=reason):
            stored = (
                parties._base_manager.filter(
                    merged_into__isnull=True,
                    record_links__stream__key=CONTACTS,
                    record_links__stream__integration__in=directories,
                )
                .values_list("pk", "record_links__source_payload")
                .order_by("pk")
            )
            for pk, payload in stored.iterator(chunk_size=500):
                if not isinstance(payload, dict) or "contact" not in payload:
                    continue
                at = payload_created_at(payload)
                if at is None:
                    unstated += 1
                elif pk not in earliest or at < earliest[pk]:
                    earliest[pk] = at
            times = [
                party.created_at
                for party in parties._base_manager.filter(pk__in=list(earliest)).order_by("pk")
                if party.backdate_creation(earliest[party.pk])
            ]
        return len(times), len(earliest) - len(times), unstated, min(times, default=None), max(times, default=None)

    def pull_directories(self, party_ids: Iterable[Any]) -> dict[str, set[Any]]:
        """The pull-only directories each of these parties is a contact of: their integration ids, by party id.

        Read from each party's bound, live links (neither tombstoned nor
        withdrawn), in one query for any number of parties; what
        :meth:`directory_merge_blocker` judges a merge by. Keyed by the party id as
        its links name it (``target_object_id``).
        """

        directory = apps.get_model("parties", "Directory")
        found: defaultdict[str, set[Any]] = defaultdict(set)
        for row in self._naming_links(party_ids).observing().select_related("stream__integration"):
            kind = row.stream.integration.declared_concrete_model()
            if row.stream.direction == StreamDirection.PULL and kind is not None and issubclass(kind, directory):
                found[row.target_object_id].add(row.stream.integration_id)
        return dict(found)

    def directory_merge_blocker(self, survivor: Party, merged: Sequence[Party]) -> str | None:
        """Return why merging ``merged`` into ``survivor`` would set two contacts of one directory on one person.

        A survivor takes every link its merged records had (a link follows its
        record's survivor). Two bound, live links of one pull-only directory,
        from different records, would put two records the source keeps
        separate on one person, and the directory's statements, keyed by its
        integration, would overwrite each other on every sync. A tombstoned or
        withdrawn link counts for nothing, and a pair already on one record is
        not this merge's. Any other merge is the merging person's to make, an
        account's own person or a person a two-way card names included. ``None``
        when nothing refuses.
        """

        contacts: defaultdict[Any, set[str]] = defaultdict(set)
        for party_id, integrations in self.pull_directories([survivor.pk, *(row.pk for row in merged)]).items():
            for integration_id in integrations:
                contacts[integration_id].add(party_id)
        if any(len(records) > 1 for records in contacts.values()):
            return (
                "These are two contacts of one directory, kept separate at its source: merged here, each sync would "
                "overwrite one with the other. Merge them at the source, or remove one there; once the directory "
                "has seen it gone, these two can be merged."
            )
        return None

    def adoption_blocker(
        self,
        person: Person,
        *,
        link: RecordLink,
        parsed: ParsedContact,
        lookup: EmailLookup | None = None,
        replaces: Sequence[RecordLink] = (),
    ) -> str | None:
        """Return why ``link``'s directory may not bind its contact ``parsed`` to the existing ``person``, or ``None``.

        Adopting a person makes the directory one of their statement sources.
        Every limit must hold,
        each read from rows loaded here under the contact
        locks the caller holds, never from the objects passed in: the link's
        stream is pull-only; the person is live (neither trashed nor merged away)
        and no account's own; no address the contact carries is a person
        account's sign-in address in any spelling or alias (``lookup.sign_in``), whichever
        address found the person and whether or not the account has a person;
        the directory's owner holds ``manage`` on them, checked for that user though sync runs as system
        work; no other contact of the directory names them, a tombstoned one
        included, since its statements are keyed by integration, not by link
        (the links of the records ``replaces`` folded into this one are this
        contact's own); and no live link of a stream that writes back names them,
        which would publish what this source states about them. ``lookup`` is
        the page's (:meth:`lookup_emails`) and keeps each verdict, so the target
        decision and the ingest that binds the person admit them once; without
        one the contact's addresses are looked up here.
        :meth:`ingest_contact` calls it for every person new to its link where
        the link's directory adopts (``DirectoryBackend.adopts_existing_people``).
        """

        stream = link.stream
        if stream.direction != StreamDirection.PULL:
            return "A directory that writes back adopts nobody."
        emails = [value for value, _label, _preferred in parsed.emails]
        lookup = self.lookup_emails(emails, lookup=lookup)
        if (person.pk, link.pk) in lookup.verdicts:
            return lookup.verdicts[person.pk, link.pk]
        candidate = apps.get_model("parties", "Person")._base_manager.filter(pk=person.pk).first()
        owner = stream.integration.owner
        refusal = None
        if candidate is None or candidate.is_trashed or candidate.merged_into_id is not None:
            refusal = "The person is no longer live."
        elif candidate.user_id is not None:
            refusal = "The person is a user account's own."
        elif lookup.signs_in(emails):
            refusal = "An address of the contact is a user account's sign-in address."
        elif owner is None or not candidate.with_actor(owner).has_access('manage'):
            refusal = "The directory's owner may not adopt the person."
        else:
            naming = self._naming_links([person.pk]).exclude(pk__in=[link.pk, *(row.pk for row in replaces)])
            if any(row.stream.integration_id == stream.integration_id for row in naming):
                refusal = "Another contact of the directory is the person."
            elif any(row.stream.writes_back for row in naming.observing()):
                refusal = "A stream that writes back names the person."
        lookup.verdicts[person.pk, link.pk] = refusal
        return refusal

    def _target_is_new[M: models.Model](
        self,
        link: RecordLink,
        model: type[M],
        target: M | None,
        *,
        replaces: Sequence[RecordLink] = (),
        readmitted: bool,
    ) -> bool:
        """Return whether ``target``, the ``model`` row the caller decided ``link`` lands on, needs admission.

        Binding a link lends its party to the directory's contact readers, so a
        target must be a ``model`` row, and a link that holds a live row
        (:meth:`holding_links`) keeps it: an ingest never rebinds it. Its own row,
        or one a replaced link hands over, needs no admission; ``None`` mints
        one. Any other row is new to the link, and its verb admits it or
        refuses. Where a link returning from a tombstone is ``readmitted`` (the
        person of a contact whose directory adopts), the row it named is new to
        it too; where no rule admits a row (a directory that adopts nobody, an
        organization), the link keeps its own through a tombstone. A link whose
        row is trashed names nobody (:meth:`contact_people`).
        """

        if target is not None and not isinstance(target, model):
            raise ValidationError(f"A contact target must be a Party of kind {model.__name__}.")
        named = self._live_parties([link, *replaces], model)
        holding = self.holding_links(link, replaces, readmitted=readmitted)
        kept = named[link.pk] if link.pk in holding else None
        if kept is not None and (target is None or kept.pk != target.pk):
            raise ValidationError("A bound link keeps its target; ingestion never rebinds it.")
        return target is not None and not any(
            (row := named[pk]) is not None and row.pk == target.pk for pk in holding
        )

    def _adopted_through(self, party: Any, *, source: Any) -> Handle | None:
        """Return the handle ``source``'s identity statement on ``party`` cites: the one an adoption found them by."""

        handle_model = apps.get_model("parties", "Handle")
        statements = party.statements.model
        stated = (
            statements._base_manager.filter(
                subject_id=party.pk,
                aspect="identity",
                asserted_by=str(to_subject_ref(source)),
                status=statements.StatementStatus.ASSERTED,
                superseded__isnull=True,
            )
            .order_by("pk")
            .values_list("evidence", flat=True)
            .first()
        )
        ids = [
            ref.id
            for ref in (EvidenceReference.model_validate(value) for value in stated or ())
            if ref.model.lower() == handle_model._meta.label_lower
        ]
        found = instances_from_public_ids(handle_model, ids[:1], queryset=handle_model._base_manager.all())
        return cast("Handle", found[ids[0]].canonical()) if ids and ids[0] in found else None

    def _withdraw_link(self, link: RecordLink, *, lookup: EmailLookup | None = None) -> int:
        """Withdraw what ``link`` asserts on the person it leaves, their addresses and edges, never handing it on.

        ``RecordLink.withdraw_statements`` moves a link's assertions to another
        observing link of its source naming the same record; a contact link
        leaving a person must withdraw them instead, or they stay asserted on
        that person through the sibling. Every statement table a contact's link
        states into is a person's (consumer groups included), an address's or a
        relationship's. The email addresses it stated are marked changed in
        ``lookup``, as landing them does. Returns how many it withdrew.
        """

        stated = self._stated_emails(link)
        source = link.asserting_source()
        tables = {
            model: None
            for owner in ("Person", "Address", "Relationship")
            for model in apps.get_model("parties", owner).statement_models()
        }
        withdrawn = sum(model.objects.withdraw(source, link=link) for model in tables)
        if lookup is not None:
            lookup.changed.update(stated)
        return withdrawn

    def withdraw_contact(self, link: RecordLink, *, lookup: EmailLookup | None = None) -> int:
        """Withdraw what a contact's ``link`` states as its record leaves the source, the party kept.

        A tombstone's withdrawal (``RecordLink.withdraw_statements``: what
        another observing link of the source evidences moves there). The email
        addresses it stated are marked changed in ``lookup``, as landing them
        does, so a later record of the page reads their holders again. Returns
        how many it withdrew.
        """

        stated = self._stated_emails(link)
        withdrawn = link.withdraw_statements()
        if lookup is not None:
            lookup.changed.update(stated)
        return withdrawn

    def _stated_emails(self, link: RecordLink) -> set[str]:
        """Return the normalized email addresses ``link`` asserts: withdrawing it may change their holders."""

        email = apps.get_model("parties", "Handle").Platform.EMAIL
        statements = self.handle_statements()
        asserted = statements.filter(link=link, status=statements.model.StatementStatus.ASSERTED)
        return set(asserted.filter(handle__platform=email).values_list("handle__normalized_value", flat=True))

    def contact_handle_ids(self, contacts: Iterable[ParsedContact | ParsedOrganization]) -> set[Any]:
        """Return the handles the contacts' emails and phones name, every spelling or alias of each.

        A provider's alias of an address (a Gmail dot or plus-tag) is a row of its
        own, and a row the key repair has not reached may still spell another's
        address; a lock of an address's identities covers them all.
        """

        handle_model = apps.get_model("parties", "Handle")
        values: defaultdict[str, set[str]] = defaultdict(set)
        for contact in contacts:
            for platform, points in (("email", contact.emails), ("phone", contact.phones)):
                values[platform].update(handle_model.normalize_value(platform, item[0]) for item in points)
        if not any(values.values()):
            return set()
        spelled = Q(pk__in=[])
        for platform, normalized in values.items():
            spelled |= Q(platform=platform, normalized_value__in=sorted(normalized))
        with system_context(reason="parties.contact_handles"):
            return set(handle_model.objects.filter(spelled).values_list("pk", flat=True))

    def lock_contact(
        self,
        *parties: Any | None,
        parsed: ParsedContact | ParsedOrganization | None = None,
    ) -> None:
        """Lock the mapped contact aggregates of ``parties`` before a caller rechecks or lands one.

        Follow the shared Handle, Party, PartyStatement order (the handles the
        parties' statements and ``parsed`` name first, every spelling or alias of each:
        :meth:`contact_handle_ids`) before locking each Person, Organization or
        Party row given and its mapped collections. The parent row lock also
        fences inserts through its foreign keys while the page transaction is
        open. ``None`` entries are skipped.
        """

        associations = apps.get_model("parties", "Party").objects
        rows = sorted((party for party in parties if party is not None), key=lambda row: row.pk)
        ids = [row.pk for row in rows]
        handle_ids = (
            set(associations.handle_statements().filter(subject_id__in=ids).values_list("handle_id", flat=True))
            if ids
            else set()
        )
        if parsed is not None:
            handle_ids.update(self.contact_handle_ids([parsed]))
        associations.lock_identity_rows(party_ids=ids, handle_ids=handle_ids)
        if not rows:
            return
        employee = apps.get_model("parties", "RelationshipKind").employee()
        for row in rows:
            list(type(row).objects.filter(pk=row.pk).order_by("pk").lock_if_supported())
        list(apps.get_model("parties", "Address").objects.filter(party_id__in=ids).order_by("pk").lock_if_supported())
        list(
            apps.get_model("parties", "Relationship")
            .objects.filter(party_id__in=ids, kind=employee)
            .order_by("pk")
            .lock_if_supported()
        )

    def project_contact(self, person: Any) -> ParsedContact:
        """Read one contact through the same batched projection used by sync."""

        projected = self.project_contacts((person,))
        if person.pk not in projected:
            raise apps.get_model("parties", "Person").DoesNotExist
        return projected[person.pk]

    def project_contacts(self, people: Iterable[Any]) -> dict[Any, ParsedContact]:
        """Project contacts with bounded queries and no avatar storage reads.

        Explicitly bound value queries read related scalar facts in bulk. The
        shared contact projection owns canonical ordering and JSON encoding.
        Contact points are only the person's asserted links: a suggestion stays
        inside Angee until a human confirms it, so it is never written to a card.
        """

        people = tuple(apps.get_model("parties", "Person").objects.filter(pk__in=[row.pk for row in people]))
        ids = [person.pk for person in people]
        if not ids:
            return {}
        platforms = apps.get_model("parties", "Handle").Platform
        handles: dict[Any, dict[str, list[tuple[str, str, bool]]]] = defaultdict(lambda: defaultdict(list))
        for row in (
            self.handle_statements()
            .asserted()
            .filter(subject_id__in=ids, handle__platform__in=(platforms.EMAIL, platforms.PHONE))
            .values("subject_id", "handle__platform", "handle__value", "handle__label", "handle__is_preferred")
        ):
            handles[row["subject_id"]][row["handle__platform"]].append(
                (row["handle__value"], row["handle__label"], row["handle__is_preferred"])
            )
        addresses: dict[Any, list[ParsedAddress]] = defaultdict(list)
        for address in apps.get_model("parties", "Address").objects.canonical().filter(party_id__in=ids):
            addresses[address.party_id].append(
                ParsedAddress(
                    label=address.label,
                    po_box=address.po_box,
                    extended=address.extended,
                    street=address.street,
                    city=address.city,
                    region=address.region,
                    postal_code=address.postal_code,
                    country=str(address.country),
                )
            )
        employee = apps.get_model("parties", "RelationshipKind").employee()
        employment = {
            edge.party_id: edge
            for edge in (
                apps.get_model("parties", "Relationship")
                .objects.canonical()
                .filter(party_id__in=ids, kind=employee, other_party__isnull=True)
            )
        }
        photos = {
            row["pk"]: ParsedPhoto(content_hash=row["content_hash"], mime=row["mime_type__mime_type"] or "")
            for row in (
                apps.get_model("storage", "File")
                .objects.filter(pk__in=[person.avatar_id for person in people if person.avatar_id])
                .values("pk", "content_hash", "mime_type__mime_type")
            )
        }
        result = {}
        for person in people:
            edge = employment.get(person.pk)
            result[person.pk] = ParsedContact(
                # ingest_contact stores the placeholder for a nameless card; the card stays nameless.
                display_name="" if person.display_name == person.PLACEHOLDER_NAME else person.display_name,
                name_prefix=person.name_prefix,
                given_name=person.given_name,
                additional_name=person.additional_name,
                family_name=person.family_name,
                name_suffix=person.name_suffix,
                nickname=person.nickname,
                notes=person.notes,
                birthday=person.birthday,
                anniversary=person.anniversary,
                emails=tuple(handles[person.pk][platforms.EMAIL]),
                phones=tuple(handles[person.pk][platforms.PHONE]),
                addresses=tuple(addresses[person.pk]),
                organization=edge.other_name if edge is not None else "",
                title=edge.title if edge is not None else "",
                role=edge.notes if edge is not None else "",
                photo=photos.get(person.avatar_id),
            )
        return result

    def prepare_contact[V: ParsedContact | ParsedOrganization](self, parsed: V) -> V:
        """Take a fetched contact's or organization's stored form before contact locks.

        Addresses take their stored form (:meth:`AddressManager.as_stored`), so the
        projection both sync sides compare reads a source's "USA" as the stored
        "US"; an organization has nothing else to prepare. A contact's photo is
        stored as the person's avatar (``File.objects.ingest_image``, which refuses
        a non-image or oversized photo) and keeps its content address.
        """

        addresses = apps.get_model("parties", "Address").objects
        parsed = replace(parsed, addresses=tuple(addresses.as_stored(address) for address in parsed.addresses))
        if not isinstance(parsed, ParsedContact):
            return parsed
        photo = parsed.photo
        if photo is None or photo.content_hash:
            return parsed
        if photo.uri:
            raise ValidationError("Contact photo URIs must be resolved before preparation.")
        if not photo.data:
            return replace(parsed, photo=None)
        avatar = apps.get_model("storage", "File").objects.ingest_image(photo.data)
        mime: Any = avatar.mime_type
        return replace(
            parsed,
            photo=ParsedPhoto(content_hash=avatar.content_hash, mime=mime.mime_type if mime is not None else ""),
        )

    def resolve_contact_photo(self, photo: ParsedPhoto | None) -> Any:
        """Resolve a prepared photo to its stored avatar image, validated under its row lock.

        Only the image drive holds avatars (``File.objects.images``), so a photo's
        content address never resolves to a user's file with the same bytes.
        """

        if photo is None:
            return None
        if not photo.content_hash or photo.data is not None or photo.uri:
            raise ValidationError("Contact photos must have a prepared content address.")
        avatar = (
            apps.get_model("storage", "File")
            .objects.images()
            .filter(content_hash=photo.content_hash, mime_type__mime_type=photo.mime)
            .lock_if_supported()
            .order_by("pk")
            .first()
        )
        if avatar is None:
            raise ValidationError("The prepared contact photo is no longer available.")
        return avatar

    def _land_handles(
        self,
        party: Any,
        parsed: ParsedContact | ParsedOrganization,
        *,
        display_name: str,
        source: Any,
        link: Any,
        created_by_id: Any,
        replaces: Sequence[Any] = (),
        through: Handle | None = None,
        claims: Collection[tuple[str, str]] = (),
    ) -> set[str]:
        """Assert the emails and phones ``link`` names for ``party``; withdraw the others it or ``replaces`` asserted.

        Each handle dedupes on its value and keeps the label and preference the
        source gives it, and the name the source gives its party (``display_name``;
        a blank one keeps the handle's); the Party row is the assertion's evidence.
        An email alias of ``through``'s address (its person-matching key) lands on that handle, the one an
        adoption found ``party`` by, never on a second row of another alias.
        An email or phone whose ``(platform, person-matching key)`` is in ``claims``
        is someone else's (:meth:`_contested_addresses`): it is stated as a claim for review, below
        ``Party.REVIEW_CONFIDENCE``, so it never resolves the handle, and the
        handle's display fields stay its holder's. ``replaces`` are the links of
        records a merge at the source folded into this one: a handle only they
        asserted on ``party`` is withdrawn, never moved. Returns the normalized
        email addresses it stated or withdrew, whose holders may have changed.
        """

        handle_model = apps.get_model("parties", "Handle")
        handles = handle_model.objects
        landed = set(
            self.handle_statements()
            .filter(
                subject_id=party.pk,
                link__in=[link, *replaces],
                status=self.handle_statements().model.StatementStatus.ASSERTED,
                handle__platform=handle_model.Platform.EMAIL,
            )
            .values_list("handle__normalized_value", flat=True)
        )
        supported = []
        for platform, points in (("email", parsed.emails), ("phone", parsed.phones)):
            for value, label, preferred in points:
                normalized = handle_model.normalize_value(platform, value)
                if through is not None and platform == through.platform and normalized == through.normalized_value:
                    value = through.value
                claim = (platform, normalized) in claims
                shown: dict[str, Any] = (
                    {} if claim else {"display_name": display_name, "label": label, "is_preferred": preferred}
                )
                handle = handles.upsert(platform=platform, value=value, created_by_id=created_by_id, **shown)
                mapped = {} if claim else {"label": label, "is_preferred": preferred}
                dirty = [name for name, value in mapped.items() if getattr(handle, name) != value]
                if dirty:
                    for name in dirty:
                        setattr(handle, name, mapped[name])
                    handle.save(update_fields=(*dirty, "updated_at"))
                confidence = self.model.CLAIM_CONFIDENCE if claim else 1.0
                self.assert_handle(
                    party, handle, asserted_by=source, link=link, evidence=[party], confidence=confidence
                )
                supported.append({"subject": party, "aspect": "handle", "handle": handle})
                if platform == handle_model.Platform.EMAIL:
                    landed.add(normalized)
        for stating in (link, *replaces):
            party.statements.withdraw_unsupported(source, supported, aspect="handle", link=stating)
        return landed

    def _contested_addresses(
        self, party: Party, parsed: ParsedContact | ParsedOrganization, *, source: Any, lookup: EmailLookup
    ) -> tuple[set[tuple[str, str]], list[tuple[Any, Handle | None]]]:
        """Return contact points this source may only claim and any competing live Parties.

        Read the settled holders of both subtypes, standing source claims, and
        addresses used to sign in. A lapsed holder keeps its point through trash,
        and a source claim stays a claim until a decision grants the point. Only
        a Person import uses the returned rivals to propose a same-person pair.
        """
        handle_model = apps.get_model("parties", "Handle")
        email, phone = handle_model.Platform.EMAIL, handle_model.Platform.PHONE
        addresses = {
            (platform, key)
            for platform, points in ((email, parsed.emails), (phone, parsed.phones))
            for value, _label, _preferred in points
            if (key := handle_model.normalize_value(platform, value))
        }
        if not addresses:
            return set(), []
        handles = handle_model.objects.filter(
            merged_into__isnull=True,
            platform__in=(email, phone),
            normalized_value__in=sorted({value for _platform, value in addresses}),
            party_id=party.pk,
        )
        statements = self.handle_statements()
        applied = statements.applied().filter(
            subject_id=party.pk, handle_id=OuterRef("pk"), confidence__gte=self.model.REVIEW_CONFIDENCE,
        )
        held = set(handles.stored_holders().values_list("platform", "normalized_value"))
        held.update(handles.filter(Exists(applied)).values_list("platform", "normalized_value"))
        claimed = set(
            statements.filter(
                subject_id=party.pk,
                asserted_by=str(to_subject_ref(source)),
                status=statements.model.StatementStatus.ASSERTED,
                confidence__lt=self.model.REVIEW_CONFIDENCE,
                handle__platform__in=(email, phone),
            ).values_list("handle__platform", "handle__normalized_value")
        )
        claims: set[tuple[str, str]] = set()
        others: dict[Any, tuple[Any, Handle | None]] = {}
        for value, _label, _preferred in parsed.emails:
            normalized = handle_model.normalize_value(email, value)
            found = lookup.named(value)
            if (email, normalized) in held:
                continue
            # Address lookup also names cached person pointers. Settled holders
            # come from the live applied/stored evidence below.
            rivals = [holder for holder in found if holder.basis != EmailBasis.HELD and holder.person.pk != party.pk]
            account = normalized in lookup.sign_in and not any(
                holder.basis == EmailBasis.ACCOUNT and holder.person.pk == party.pk for holder in found
            )
            if rivals or account or lookup.lapsed.get(normalized) or (email, normalized) in claimed:
                claims.add((email, normalized))
            for holder in rivals:
                others.setdefault(holder.person.pk, (holder.person, holder.handle))
        unheld = addresses - held
        if unheld:
            linked = self.same_person_links(addresses=unheld, every_address=True)
            rivals_by_address = {
                address: [link for link in links if link.party != party.pk] for address, links in linked.items()
            }
            parties = apps.get_model("parties", "Party")._base_manager.in_bulk(
                sorted({link.party for links in rivals_by_address.values() for link in links})
            )
            rival_handles = handle_model._base_manager.in_bulk(
                sorted({link.handle for links in rivals_by_address.values() for link in links})
            )
            lapsed = self.lapsed_holders(phone, {value for platform, value in unheld if platform == phone})
            for platform, value in sorted(unheld):
                address = (platform, value)
                linked_others = rivals_by_address.get(address, [])
                if linked_others or address in claimed or (platform == phone and lapsed.get(value)):
                    claims.add(address)
                for relation in linked_others:
                    others.setdefault(relation.party, (parties[relation.party], rival_handles[relation.handle]))
        return claims, list(others.values())

    def ingest_contact(
        self,
        parsed: ParsedContact,
        *,
        stream: Any,
        created_by_id: Any,
        link: Any,
        target: Person | None = None,
        replaces: Sequence[Any] = (),
        through: Handle | None = None,
        lookup: EmailLookup | None = None,
    ) -> Any:
        """Assert one link's contact facts; preserve other sources and person preferences.

        The link owns the contact's source identity (its external key) and what the
        source sent. ``stream`` is the link's contacts stream as the page holds it,
        so its container (the address book, whose folder belongs to the same
        directory) and integration resolve once per page. ``target`` is the person
        the caller decided the contact is, ``None`` to mint one; a link holding a
        live person keeps it (:meth:`_target_is_new`). A person new to the link
        is refused unless its directory adopts
        (``DirectoryBackend.adopts_existing_people``, off by default), and then
        binds only as adoption admits it (:meth:`adoption_blocker`), under the
        contact's locks, taken first. ``through`` is the handle an adoption
        found ``target`` by: the identity statement cites it as evidence,
        restated on every later record, and the contact's spelling or alias of its address
        lands on it. On a pull-only stream, whether or not its directory adopts,
        ``lookup`` (the page's, :meth:`lookup_emails`; else one read here) says
        who each address names: an email another person is linked to (holds it,
        claims it, keeps it as a lapsed holder, or signs in with it) is only
        claimed, for review, and each such live person is proposed here as the
        contact's same person (:meth:`_contested_addresses`; a phone number
        another live party is linked to likewise): through the one
        same-person verb, citing the handle that names them
        (:meth:`propose_same_person_as_system`, once the page commits), or, for an
        account's sign-in address no handle of theirs carries, which links no
        one to it, through :meth:`propose_directory_match`; so a
        contact never moves an address away from anyone; the addresses it lands
        are marked changed in the lookup. A link leaving a person
        withdraws what it stated on them before it binds its new person (the
        addresses it withdrew are read again before the contact's are judged),
        and,
        when the person it leaves is trashed, the proposals pairing them with
        that person, or with whom its addresses now name. ``replaces`` are
        the links of records a merge at the source folded into this one: whatever
        they stated on the person that this record restates moves to ``link``
        (statements are keyed by source, subject and aspect), and the rest is
        withdrawn with this link's own unsupported handles, addresses and
        employers. Addresses land through :meth:`AddressManager.land_addresses`
        and the employer through :meth:`RelationshipManager.land_employment`;
        removed members withdraw only this source's statements instead of
        deleting rows. The contact's creation time (``ParsedContact.created_at``)
        is a minted person's own; on a person that exists it moves their creation
        time earlier when it is earlier (``Party.backdate_creation``), never later.
        """
        container = stream.container if stream.container_id is not None else None
        folder = container.target if container is not None else None
        folders = apps.get_model("parties", "Folder")
        if (
            link.stream_id != stream.pk
            or not isinstance(folder, folders)
            or folder.directory_id != stream.integration_id
        ):
            raise ValidationError("Contact ingestion requires a link of its directory's address-book stream.")
        pull = stream.direction == StreamDirection.PULL
        # The folder belongs to the stream's own directory, checked above.
        adopts = pull and cast("Directory", folder.directory).backend.adopts_existing_people()
        return self._ingest_contact(
            parsed, link=link, created_by_id=created_by_id, target=target,
            replaces=replaces, through=through, lookup=lookup, adopts=adopts,
        )

    def ingest_linked_party(
        self,
        parsed: ParsedContact | ParsedOrganization,
        *,
        link: RecordLink,
        created_by_id: Any,
        employer: Organization | None = None,
        contact_bound: bool = True,
    ) -> Party:
        """Land a pull replica on its own Party, keeping its bound subtype through withdrawal.

        The replica must run in Integrate's trusted record-application context.
        It may mint a contact and assert handles through the shared claim policy;
        a party it mints is proposed as each one recorded before by its name or
        address (:meth:`propose_replica_matches`). Only this link's own target can
        receive its source assertions. A
        resolved employer is the employment owner’s tracked counterparty,
        taking precedence over the parsed fallback name. A person replica
        without contact coverage withdraws its own contact claim instead of
        asserting blank notes or avatar.
        """
        stream = link.stream
        if stream.direction != StreamDirection.PULL or stream.kind != StreamKind.RECORD_REPLICA:
            raise ValidationError("Linked party ingestion requires a pull replica.")
        party: Party
        if isinstance(parsed, ParsedOrganization):
            model = apps.get_model("parties", "Organization")
            target = self._linked_party(link, model)
            party = self._ingest_organization(
                parsed, link=link, created_by_id=created_by_id, target=target
            )
        else:
            target = self.contact_person(link)
            party = self._ingest_contact(
                parsed, link=link, created_by_id=created_by_id, target=target, employer=employer,
                contact_bound=contact_bound,
            )
        if target is None:
            # The source lists a party this record has just minted: one recorded before may be it.
            self.propose_replica_matches(party, link=link, emails=[value for value, _label, _pref in parsed.emails])
        return party

    def _ingest_contact(
        self,
        parsed: ParsedContact,
        *,
        link: RecordLink,
        created_by_id: Any,
        target: Person | None,
        replaces: Sequence[Any] = (),
        through: Handle | None = None,
        lookup: EmailLookup | None = None,
        adopts: bool = False,
        employer: Organization | None = None,
        contact_bound: bool = True,
    ) -> Person:
        parsed = self.prepare_contact(parsed)
        people = apps.get_model("parties", "Person").objects
        source = link.asserting_source()
        pull = link.stream.direction == StreamDirection.PULL
        with transaction.atomic():
            self.lock_contact(target, parsed=parsed)
            if adopts:
                lookup = self.lookup_emails((value for value, _label, _preferred in parsed.emails), lookup=lookup)
            new = self._target_is_new(link, people.model, target, replaces=replaces, readmitted=adopts)
            if new and target is not None:
                if not adopts:
                    raise ValidationError(
                        "This source binds no existing person: a contact lands on its own person, on the person "
                        "of a record it replaced, or on a new one."
                    )
                blocker = self.adoption_blocker(target, link=link, parsed=parsed, lookup=lookup, replaces=replaces)
                if blocker is not None:
                    raise ValidationError(blocker)
            person = target or people.insert(people.model(
                display_name=(parsed.display_name or parsed.family_name or people.model.PLACEHOLDER_NAME),
                created_by_id=created_by_id,
            ).stamp_created_at(parsed.created_at))
            if target is not None:
                person.backdate_creation(parsed.created_at)
            parent = apps.get_model("parties", "Party")._base_manager.get(pk=person.pk)
            through = through.canonical() if through is not None else self._adopted_through(parent, source=source)
            left = link.target if link.target_object_id and link.target_object_id != str(parent.pk) else None
            gone = left is not None and self.contact_people([link])[link.pk] is None
            if left is not None:
                # What the link stated on the person it leaves goes first.
                self._withdraw_link(link, lookup=lookup)
            apps.get_model("integrate", "RecordLink").objects.bind_target(link, parent)
            for subject, aspect, values, evidence in (
                (
                    parent,
                    "identity",
                    {"display_name": (parsed.display_name or parsed.family_name or people.model.PLACEHOLDER_NAME)},
                    [through] if through is not None else [],
                ),
                (
                    parent,
                    "contact",
                    {"notes": parsed.notes, "avatar": self.resolve_contact_photo(parsed.photo)},
                    [],
                ),
                (
                    person,
                    "name",
                    {name: getattr(parsed, name) for name in person.statements.model.statement_aspects["name"].fields},
                    [],
                ),
                (person, "dates", {"birthday": parsed.birthday, "anniversary": parsed.anniversary}, []),
            ):
                if aspect == "contact" and not contact_bound:
                    subject.statements.withdraw_unsupported(source, [], aspect=aspect, link=link)
                    continue
                subject.statements.set(
                    aspect=aspect,
                    values=values,
                    asserted_by=source,
                    link=link,
                    evidence=[EvidenceReference.of(row) for row in evidence],
                )
            if pull:
                # What the link withdrew from the person it left may have been all that held an address.
                lookup = self.lookup_emails((value for value, _label, _preferred in parsed.emails), lookup=lookup)
            claims, others = (
                self._contested_addresses(parent, parsed, source=source, lookup=lookup)
                if pull and lookup is not None
                else (set(), [])
            )
            landed = self._land_handles(
                parent,
                parsed,
                display_name=parsed.display_name,
                source=source,
                link=link,
                created_by_id=created_by_id,
                replaces=replaces,
                through=through,
                claims=claims,
            )
            if lookup is not None:
                lookup.changed.update(landed)
            for other, handle in others:
                if handle is not None:
                    # Linked to one address: the same-person verb proposes the pair once this page commits.
                    self.propose_same_person_as_system(
                        person, other, evidence=[handle], reason="parties.directory.contact_claim"
                    )
                else:
                    # An account's sign-in address that no handle of theirs carries links no one to it.
                    self.propose_directory_match(person, other, evidence=[link])
            if gone:
                # What the link proposed for the trashed person it left is moot: its new person is, or is
                # proposed as, them. A live person it left (refused on its return) stays proposed.
                for other in (person, *(row for row, _handle in others)):
                    self.withdraw_directory_match(left, other)
            apps.get_model("parties", "Address").objects.land_addresses(
                person,
                parsed.addresses,
                asserted_by=source,
                link=link,
                created_by_id=created_by_id,
                replaces=replaces,
            )
            organization = employer or parsed.organization
            apps.get_model("parties", "Relationship").objects.land_employment(
                person,
                [Employment(organization, parsed.title, parsed.role)] if organization else [],
                created_by_id=created_by_id,
                asserted_by=source,
                link=link,
                replaces=replaces,
            )
            person.refresh_from_db()
            return person

    def ingest_organization(
        self,
        parsed: ParsedOrganization,
        *,
        stream: Any,
        link: Any,
        created_by_id: Any,
        target: Organization | None = None,
    ) -> Any:
        """Assert one link's organization facts; preserve other sources and person decisions.

        The organization counterpart of :meth:`ingest_contact`, for a directory
        stream whose records are organizations. ``stream`` is the link's stream as
        the page holds it: its integration's kind is read from the row in hand
        (``Integration.declared_concrete_model``). ``target`` is the organization
        the caller decided the record is, ``None`` to mint one; a link holding a
        live organization keeps it, through a tombstone too, since no rule
        admits it again (:meth:`_target_is_new`). Until matching an
        existing organization is ruled, any other organization is refused: binding
        one would lend it to the directory's contact readers and make the source
        one of its statement sources with no admission rule. The record's locks
        are taken before that decision, as a contact's are. The
        link is bound before the facts are stated: identity, the legal identity,
        handles and addresses, each withdrawing this link's statements it no
        longer supports. The legal identity is stated whole (an omitted field is
        stated empty, so legal name and domain move together) when the source
        carries either field, and withdrawn when it carries neither, so the
        sources that know it keep it.
        """

        kind = stream.integration.declared_concrete_model()
        if link.stream_id != stream.pk or kind is None or not issubclass(kind, apps.get_model("parties", "Directory")):
            raise ValidationError("Organization ingestion requires a link of its directory's stream.")
        return self._ingest_organization(parsed, link=link, created_by_id=created_by_id, target=target)

    def _ingest_organization(
        self,
        parsed: ParsedOrganization,
        *,
        link: RecordLink,
        created_by_id: Any,
        target: Organization | None,
    ) -> Organization:
        parsed = self.prepare_contact(parsed)
        organizations = apps.get_model("parties", "Organization").objects
        name = parsed.display_name or parsed.legal_name
        source = link.asserting_source()
        with transaction.atomic():
            self.lock_contact(target, parsed=parsed)
            if self._target_is_new(link, organizations.model, target, readmitted=False):
                raise ValidationError("Organizations are not matched yet: a record binds its own or a new one.")
            organization: Any = target or organizations.create(
                display_name=name or organizations.model.PLACEHOLDER_NAME, created_by_id=created_by_id
            )
            parent = apps.get_model("parties", "Party")._base_manager.get(pk=organization.pk)
            apps.get_model("integrate", "RecordLink").objects.bind_target(link, parent)
            parent.statements.set(
                aspect="identity",
                values={"display_name": name or organizations.model.PLACEHOLDER_NAME},
                asserted_by=source,
                link=link,
            )
            legal = organization.statements.model.statement_aspects["legal_identity"].fields
            if any(getattr(parsed, field) for field in legal):
                organization.statements.set(
                    aspect="legal_identity",
                    values={field: getattr(parsed, field) for field in legal},
                    asserted_by=source,
                    link=link,
                )
            else:
                organization.statements.withdraw_unsupported(source, [], aspect="legal_identity", link=link)
            claims: set[tuple[str, str]] = set()
            if link.stream.direction == StreamDirection.PULL:
                lookup = self.lookup_emails(value for value, _label, _preferred in parsed.emails)
                claims, _ = self._contested_addresses(parent, parsed, source=source, lookup=lookup)
            self._land_handles(
                parent, parsed, display_name=name, source=source, link=link,
                created_by_id=created_by_id, claims=claims,
            )
            apps.get_model("parties", "Address").objects.land_addresses(
                organization, parsed.addresses, asserted_by=source, link=link, created_by_id=created_by_id
            )
            organization.refresh_from_db()
            return organization


def _user_display_name(user: Any) -> str:
    """Return a human display name for a user's Person from the native account, else its stable id."""

    for candidate in (user.get_full_name(), user.get_username(), user.email):
        if text := (candidate or "").strip():
            return text
    return str(user.pk)


class Employment(NamedTuple):
    """One employer a source names for a person, as :meth:`RelationshipManager.land_employment` lands it.

    ``employer`` is the counterparty: a tracked Organization, or the free-text
    name of one that is not tracked (``Relationship.other_name``). ``title`` and
    ``notes`` are the edge's own (a vCard ``TITLE`` and ``ROLE``).
    """

    employer: Organization | str
    title: str = ""
    notes: str = ""


class OrganizationManager[OrganizationT: Organization](PartyManager[OrganizationT]):
    """The party manager of an organization (a multi-table child of ``Party``), with its domain key's repair."""

    def renormalize_domains(self) -> KeyRepair:
        """Key again every organization whose stored domain key is not its domain's; return what the run did.

        ``Organization.save`` keys every save of the domain; this keys the rest,
        at every provision and as ``renormalize_organization_domains``: a row
        stored before the column existed (its migration leaves ``""``), a domain a
        queryset ``update`` wrote, and every row the domain-spelling rule
        (``Handle.normalize_email_domain``) now spells otherwise. The walk is
        :func:`repair_keys`, which the handle key repair shares; this repair's own
        part is the selection, a full scan of these organizations' domains and keys,
        since ``domain`` is written as often as any field and no version marks a
        stale key: a queryset ``update`` of the domain leaves no other trace, so
        every provision reads the whole table. A row whose key differs is read
        again under its lock and its key alone is written from the domain it holds
        now, by a queryset update of its most derived concrete row (a company as a
        company), which records one version in that row's own history, in the run's
        changeset. A repair is no edit: ``updated_at``, which orders organization
        lists, stays as it was. A write that meets an error of the row's own data is
        rolled back, logged and counted in ``failed``; any other error stops the run
        (:func:`repair_keys`). Named system work, entered only when a row is stale.
        Idempotent: a second run reads every batch and writes nothing.
        """

        normalize = apps.get_model("parties", "Handle").normalize_email_domain

        def key(organization: Any) -> KeyRepairOutcome:
            domain_key = normalize(organization.domain)
            if domain_key == organization.domain_key:
                return KeyRepairOutcome.CURRENT
            row = most_derived_concrete(organization)
            type(row)._base_manager.filter(pk=row.pk).update(domain_key=domain_key)
            return KeyRepairOutcome.SAVED

        return repair_keys(
            self.model._base_manager.order_by("pk"),
            key,
            reason="parties.organization.renormalize_domains",
            read=("domain", "domain_key"),
            stale=lambda domain, stored: normalize(domain) != stored,
        )


class RelationshipManager[RelationshipT: Relationship](StatementSubjectManager[RelationshipT]):
    """Own imported connection edges and their source statements."""

    def _connection_kind(self, slug: str, kinds: dict[Any, Any]) -> Any:
        """Return a required relationship kind, resolved once per batch."""

        if slug not in kinds:
            kind_model = self.model._meta.get_field("kind").related_model
            try:
                kinds[slug] = kind_model.objects.get(slug=slug)
            except kind_model.DoesNotExist as error:
                raise ValidationError(
                    f"Social connection import requires the {slug!r} RelationshipKind master row."
                ) from error
        return kinds[slug]

    def land_acquaintance(
        self,
        anchor_party: Any,
        person: Any,
        *,
        connected_at: date | datetime | None,
        kinds: dict[Any, Any],
        created_by_id: Any,
        asserted_by: Any,
        link: Any,
        evidence: Any,
    ) -> None:
        """Record the source account's idempotent connection to ``person``."""

        if anchor_party.pk == person.pk:
            return
        edge, _ = self.get_or_create(
            party=anchor_party,
            other_party=person,
            kind=self._connection_kind("acquaintance", kinds),
            defaults={"created_by_id": created_by_id},
        )
        edge.statements.set(
            aspect="relationship",
            asserted_by=asserted_by,
            link=link,
            evidence=[EvidenceReference.of(evidence)],
            values={
                "other_name": "",
                "title": "",
                "started_at": connected_at.date() if isinstance(connected_at, datetime) else connected_at,
                "ended_at": None,
                "notes": "",
            },
        )

    def land_employment(
        self,
        person: Any,
        employers: Iterable[Employment],
        *,
        created_by_id: Any,
        asserted_by: Any,
        link: Any,
        evidence: Iterable[Any] = (),
        kinds: dict[Any, Any] | None = None,
        replaces: Sequence[Any] = (),
    ) -> None:
        """State the employers ``link`` names for ``person``; withdraw the link's edges it no longer names.

        An organization is the edge's tracked counterparty, one edge per pair
        (``uq_relationship_edge``) that every source naming it states, taken with
        an atomic get-or-create on that key. A free-text name is a value of the
        link's own edge, not its identity: a name the link already states keeps its
        edge, a new name renames in place an edge whose name the link no longer
        states, and only then is an edge created, so a source keeps one edge per
        employer it names. An employer named twice lands once, as its first
        naming states it. A dropped employer loses only this link's statement;
        rows are never deleted. Landing an employer first locks the person's
        identity rows (``Party.lock_subject``, the shared Handle, Party order),
        whatever the caller holds; a call naming none only withdraws, which locks
        each edge it changes. ``evidence`` names the records supporting the
        claims; ``kinds`` caches the employee kind across a batch. ``replaces`` are
        the links of records a merge at the source folded into ``link``'s: their
        edges are the link's own for reuse, and one it no longer names is withdrawn.
        """

        kinds = {} if kinds is None else kinds
        if "employee" not in kinds:
            kinds["employee"] = self.model._meta.get_field("kind").related_model.employee()
        kind = kinds["employee"]
        named: dict[Any, Employment] = {}
        for employment in employers:
            if not employment.employer:
                raise ValidationError("An employer is an organization or a non-empty name.")
            employer = employment.employer
            named.setdefault(employer if isinstance(employer, str) else ("organization", employer.pk), employment)
        employers = list(named.values())
        if kind is None:
            if employers:
                raise ValidationError("Employment requires the employee RelationshipKind master row.")
            return  # Without the kind no employment edge exists to withdraw.
        if employers:
            person.lock_subject()
        stating = (link, *replaces)
        stated = dict(
            self.model.statements.current()
            .filter(link__in=stating, subject__party_id=person.pk, subject__kind=kind)
            .values_list("subject_id", "other_name")
        )
        names = {employment.employer for employment in employers if isinstance(employment.employer, str)}
        # Only a free-text name reuses a stated edge row; a withdrawal needs the keys alone.
        edges = self.model._base_manager.in_bulk(list(stated)) if names else {}
        landed: dict[int, Any] = {}
        for index, employment in enumerate(employers):
            organization = employment.employer
            if not isinstance(organization, str):
                landed[index], _ = self.model._base_manager.get_or_create(
                    party_id=person.pk,
                    other_party=organization,
                    kind=kind,
                    defaults={"created_by_id": created_by_id},
                )
        # A free-text name takes an edge the link stated by name: its own first, then one to rename in place.
        claimed = {edge.pk for edge in landed.values()}
        pool = [edges[pk] for pk in sorted(edges) if stated[pk] and pk not in claimed]
        own: dict[str | None, Any] = {}
        for edge in pool:
            own.setdefault(stated[edge.pk], edge)
        spare = [edge for edge in pool if stated[edge.pk] not in names or own[stated[edge.pk]] is not edge]
        for index, employment in enumerate(employers):
            name = employment.employer
            if isinstance(name, str):
                landed[index] = (
                    own.pop(name, None)
                    or (spare.pop(0) if spare else None)
                    or self.create(party_id=person.pk, kind=kind, other_name=name, created_by_id=created_by_id)
                )
        refs = [EvidenceReference.of(row) for row in evidence]
        for index, employment in enumerate(employers):
            landed[index].statements.set(
                aspect="relationship",
                asserted_by=asserted_by,
                link=link,
                evidence=refs,
                values={
                    "other_name": employment.employer if isinstance(employment.employer, str) else "",
                    "title": employment.title,
                    "notes": employment.notes,
                    "started_at": None,
                    "ended_at": None,
                },
            )
        if dropped := sorted(set(stated) - {edge.pk for edge in landed.values()}):
            for each in stating:
                self.model.statements.withdraw(asserted_by, dropped, link=each)


class FolderManager[FolderT: Folder](AngeeHistoryManager[FolderT]):
    """Own address-book folder ingest and the name its source states."""

    def ingest_addressbook(self, link: Any, *, name: str) -> FolderT:
        """State an address book's name on the folder its link targets, creating it first.

        ``link`` is the address book's identity in its directory's ``addressbooks``
        stream. A new folder belongs to that directory and its owner; the link is
        bound before the statement so the directory is admitted to state it.
        Survivorship applies the name, so a person's rename keeps outranking it.
        A name longer than the folder's is truncated, never refused. Database
        work only, inside the stream's page transaction.
        """

        name = name[: self.model._meta.get_field("name").max_length]
        integration = link.stream.integration
        folder = link.target if isinstance(link.target, self.model) else None
        with transaction.atomic():
            if folder is None:
                folder = self.create(name=name, directory_id=integration.pk, created_by_id=integration.owner_id)
                apps.get_model("integrate", "RecordLink").objects.bind_target(link, folder)
            folder.statements.set(aspect="identity", values={"name": name}, asserted_by=integration, link=link)
            return folder


class DirectoryManager[DirectoryT: Directory](IntegrationManager[DirectoryT]):
    """Connect directories: the one sequence every vendor's connect verb runs."""

    def connect(
        self,
        owner: Any,
        *,
        backend_class: str,
        display_name: str,
        credential_kind: str,
        material: dict[str, Any],
        config: dict[str, Any] | None = None,
    ) -> DirectoryT:
        """Connect ``owner``'s account at a contact source, tested before anything is saved, and queue its first sync.

        Called outside any transaction, since it reaches the network, and refused
        inside one. ``owner`` must hold ``create`` on a directory
        (``parties/directory``), checked first. ``backend_class`` is resolved
        next, an unknown one refused as itself. ``config`` is what a person
        submits, so this is where a directory's configuration is edited: it is
        validated strictly against the backend's config model, and a setting the
        model does not know is a ``ValidationError`` naming it (a save that
        edits nothing keeps what is stored, and a reader ignores what it does
        not know). A backend whose seeded vendor row is not loaded yet is an
        operator refusal that says to load resources; any configuration error
        building the unsaved credential (``credential_kind`` and its secret
        ``material``) and directory then stays itself. The backend admits the credential and tests the connection
        (``DirectoryBackend.test_connection``) outside any transaction, and its
        refusal is a ``ValidationError`` carrying the backend's own operator
        message, so a directory that could never sync is never saved. Then one
        transaction, as system work, creates the directory (its vendor is the
        backend's seeded one, ``IntegrationManager.build``) and a credential of
        its own, named after the backend, ``display_name`` and the directory's id
        so no connection or reconnect ever reuses one, connects the directory
        with it (``Integration.attach_connection``, which enters connection
        discovery), and claims the address the account signs in as as the owner's
        own handle (``DirectoryBackend.account_address``); held by someone the
        owner may not take it from, it is only claimed for review, and the
        connection stands. Once that commits, the
        first sync is requested if the directory is ready for work; a backend
        whose discovery is pending gets its first sync from the discovery's
        completion. A failure to queue it is logged, and the directory stays
        connected for its next scheduled sync. A vendor's connect mutation calls
        this; it has no GraphQL of its own.
        """

        if connection.in_atomic_block:
            raise RuntimeError("Connecting a directory runs outside any transaction: its connection test is remote.")
        resource_type = model_resource_type(self.model)
        if resource_type is None or not check_new(
            subject=to_subject_ref(owner), action="create", resource_type=resource_type
        ).allowed:
            raise PermissionDenied("This account may not connect a directory.")
        credentials = apps.get_model("integrate", "Credential").objects
        impl = self.model._meta.get_field("backend_class").resolve_class(backend_class)
        submitted = dict(config or {})
        impl.parse_config(submitted)
        if impl.config_model is not None:
            try:
                impl.config_model.model_validate(submitted, extra="forbid")
            except PydanticValidationError as error:
                unknown = sorted(".".join(map(str, issue["loc"])) for issue in error.errors(include_url=False))
                raise ValidationError({"config": f"Unknown settings: {', '.join(unknown)}."}) from None
        if not self._vendor_loaded(impl):
            # The backend's vendor is a seeded row (its master resource), absent until resources load.
            raise ValidationError(
                "This directory's vendor is not loaded on this server: run `manage.py resources load`, "
                "then connect again."
            )
        fields = {
            "backend_class": backend_class,
            "owner": owner,
            "display_name": display_name,
            "config": submitted,
            "created_by_id": owner.pk,
        }
        candidate = self.build(**fields, lifecycle=IntegrationLifecycle.CONNECTED)
        name = f"{impl.label} — {display_name}"
        unsaved = credentials.prepare_local_credential(owner, kind=credential_kind, name=name, material=material)
        candidate.attach_connection(unsaved)
        try:
            candidate.test_connection()
        except IntegrationError as error:
            raise ValidationError(error.public_message) from error
        with system_context(reason="parties.directory.connect"), transaction.atomic():
            directory = self.build(**fields, lifecycle=IntegrationLifecycle.DISCONNECTED)
            directory.save()
            suffix = f" ({directory.sqid})"
            limit = cast(int, credentials.model._meta.get_field("name").max_length) - len(suffix)
            credential = credentials.create_local_credential(
                owner, kind=credential_kind, name=f"{name[:limit]}{suffix}", material=material
            )
            directory.attach_connection(credential)
            if address := directory.backend.account_address():
                handles = apps.get_model("parties", "Handle").objects
                handles.claim_control(
                    owner,
                    platform=handles.model.Platform.for_value(address),
                    value=address,
                    asserted_by=owner,
                    evidence=[directory],
                    display_name=display_name,
                )
        if directory.discovery_ready:
            try:
                directory.request_sync()
            except Exception:  # noqa: BLE001 -- the committed directory stays connected; its next scheduled sync runs.
                logger.warning("The first sync of directory %s could not be queued.", directory.pk, exc_info=True)
        return directory

    def _vendor_loaded(self, impl: Any) -> bool:
        """Whether the seeded vendor row the backend ``impl``'s defaults name is loaded (or it names none)."""

        slug = impl.effective_defaults().get("vendor")
        vendors = self.model._meta.get_field("vendor").related_model
        with system_context(reason="parties.directory.connect"):
            return not isinstance(slug, str) or vendors._base_manager.filter(slug=slug).exists()
