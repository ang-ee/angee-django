"""Record merge: fold records into a survivor and re-point what refers to them.

A model composing :class:`MergeableMixin` merges through one template,
:meth:`MergeableMixin.merge`, called on the survivor. Every row that points at a
merged record is a :class:`Reference` with a :class:`MergePolicy`,
much as Django's ``on_delete`` decides what a delete does to such rows:

- a foreign key Django's delete collects moves to the survivor, except one on an
  append-only model, which can neither move nor outlive the record and so
  blocks, and a ``DO_NOTHING`` key (history), which keeps pointing at the record;
  the pointing model's ``merge_policies`` names a key whose policy differs;
- a polymorphic edge (:class:`~angee.base.models.refs.RecordRefMixin`) follows its
  model's ``merge_policy``, which blocks unless the edge declares another;
- any other generic foreign key has no declared policy and blocks.

A row that names a record in a form no reference reads (a resource ledger's
public id), or work that retiring the record would cancel (an unfinished workflow
run), is its addon's to refuse, through ``ANGEE_MERGE_GUARDS``: each guard is
called with every merged record and returns its refusal's reason, or ``None``. A
merge refusal's reason reaches the person and any log or response that carries
it, so it names the record by its public id or as "this record", never by its
name or another field of personal data.

A move re-keys the pointing column. Where the survivor already holds an equal
row under the reference's identity (the pointing model's ``merge_identity``, an
auto-created many-to-many link's pair), the merged record's copy is dropped; any
other unique collision refuses the merge, including one under a rule no field set
describes (an expression constraint). The merged record's own many-to-many
rows are its data, not references: they leave with it unless
:meth:`MergeableMixin.merge_fields` carries them over. Stored REBAC
relationships naming a merged record (a share, a membership) refuse the merge:
retiring the record would drop them, and no merge moves them yet.

Every merge shares one system fold, :meth:`MergeableMixin._fold`: its refusals, the
moves (and the identity copies they drop) as named system work, and the merge
changeset. While its moves run, :func:`merge_maintenance` is true, for a user's
merge and a system fold alike: a model whose rows refuse ordinary writes by a rule
of their own (a calendar source's replicas) reads it to admit the merge's moves,
collapses and drops, which re-point identity and edit nothing.
:meth:`MergeableMixin.merge` calls it once it has authorized the
actor, whose own delete retires each merged record; under an actor REBAC only
deletes and recreates an edge, which would cost a row its identity. A model's own
system verb that folds a duplicate has no actor to authorize and calls it directly.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, ClassVar, Self, TypeVar, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connections, models, router, transaction
from django.db.models import ProtectedError, Q, RestrictedError
from django.db.models.functions import Coalesce
from django.dispatch import Signal
from django.utils.module_loading import import_string
from rebac import PermissionDenied, actor_context, current_actor, system_context
from rebac.actors import is_sudo

from angee.base.managers import AngeeManager
from angee.base.models.base import AngeeModel
from angee.base.models.identity import instances_from_public_ids, public_id_of
from angee.base.models.merge_references import MergePolicy, Reference, named_in_relationships, references
from angee.base.models.trash import TrashMixin
from angee.base.querysets import AngeeQuerySet, UnscopedGuardedQuerySet

_ModelT = TypeVar("_ModelT", bound=models.Model)

pre_merge = Signal()
"""Enter addon-owned contexts around one record fold (survivor, join, contexts).

``contexts`` is the fold's ExitStack. Receivers may enter a context there;
its cleanup runs after the fold, including when validation or a write fails.
"""

MERGE_REASON = "merge"
"""The system-context reason a merge's moves record."""

MERGE_LIMIT = 100
"""The most records one merge folds into its survivor."""

_MAINTENANCE: ContextVar[bool] = ContextVar("angee_merge_maintenance", default=False)


def merge_maintenance() -> bool:
    """Whether a merge's own maintenance runs now: its moves, and the collapses and drops they make.

    A merge re-points identity; it edits nothing. A model whose rows refuse
    ordinary writes by a rule of its own (a calendar source's replicas, which only
    their source writes) admits this maintenance by reading it. Only
    :meth:`MergeableMixin._fold` sets it, around its moves, for a user's merge and a
    system fold alike.
    """

    return _MAINTENANCE.get()


@contextmanager
def _maintaining() -> Generator[None]:
    token = _MAINTENANCE.set(True)
    try:
        yield
    finally:
        _MAINTENANCE.reset(token)


class MergeableQuerySet(models.QuerySet[_ModelT]):
    """Operational identities; compose trash and archival scopes independently."""

    def canonical(self) -> Self:
        """Rows that redirect nowhere, plus a retained redirect whose survivor these rows do not reach.

        A redirect is identity, not content: a reader this scope withholds the
        survivor from (an actor's read, a channel filter) still reads the copy it
        does reach, so a merged record never disappears from a reader who could
        see only it.
        """

        survivors = self.filter(pk=models.OuterRef("merged_into_id")).order_by().values("pk")
        return self.filter(models.Q(merged_into__isnull=True) | ~models.Exists(survivors))

    @staticmethod
    def survivor_id(through: str = "", *, ref: Callable[[str], Any] = models.F) -> Coalesce:
        """Return the survivor id of a row, or of the mergeable row reached through ``through``.

        The survivor id is the id a row redirects to, else its own. Redirects are
        flattened to one hop, so :meth:`redirect_group` of a survivor is exactly the
        rows whose survivor id is its pk. ``ref`` builds each column reference:
        ``F`` within the query, ``OuterRef`` from a subquery.
        """

        return Coalesce(ref(f"{through}merged_into_id"), ref(f"{through}pk"))

    @staticmethod
    def survivor_field(through: str, name: str, *, ref: Callable[[str], Any] = models.F) -> Coalesce:
        """Return column ``name`` of the survivor of the mergeable row reached through ``through``.

        A row pointing at a retired record reads its survivor's value, as if the
        merge had moved it. It is a ``Coalesce``: where the survivor's value is
        null (a survivor with no party), the row's own value reads instead.
        Redirects are flattened to one hop, so the survivor is one join away.
        ``ref`` builds each column reference, as in :meth:`survivor_id`.
        """

        return Coalesce(ref(f"{through}merged_into__{name}"), ref(f"{through}{name}"))

    @staticmethod
    def group_filter(survivor: models.Model) -> Q:
        return Q(pk=survivor.pk) | Q(merged_into_id=survivor.pk)

    def redirect_group(self, survivor: _ModelT) -> Self:
        """Return ``survivor`` and the one-hop redirects flattened into it.

        The disjunction probes the primary key and redirect indexes, which suits a
        bounded or per-row lookup; a corpus-wide join keys on :meth:`survivor_ids`.
        """

        return self.filter(self.group_filter(survivor))

    def redirect_groups(self, survivors: Any) -> Self:
        """Return every survivor in ``survivors`` and the one-hop redirects flattened into it.

        ``survivors`` holds canonical primary keys: values, or an uncorrelated
        queryset or ``Subquery`` selecting them. A reader of rows a merge kept on
        retired records selects them through the groups of the survivors it reads.
        Values probe the primary key and redirect indexes, as :meth:`redirect_group`
        does. A subquery selects ``pk IN`` the id union of the two indexed arms
        instead: PostgreSQL cannot estimate ``IN (subquery) OR IN (subquery)`` and
        plans it as a scan of most of the table. A correlated input (an ``OuterRef``)
        is not supported: it sits one query deeper there, so its reference would
        name another query.
        """

        if not hasattr(survivors, "resolve_expression"):
            return self.filter(models.Q(pk__in=survivors) | models.Q(merged_into_id__in=survivors))
        rows = self.model._base_manager.order_by()
        return self.filter(pk__in=rows.filter(pk__in=survivors).values("pk").union(
            rows.filter(merged_into_id__in=survivors).values("pk"), all=True,
        ))

    def survivor_ids(self) -> models.QuerySet[Any]:
        """Return each row's :meth:`survivor_id` as ``survivor``.

        This uncorrelated projection can supply corpus-wide membership tests.
        Correlating it to an outer row can instead cause repeated group scans.
        """

        return self.order_by().values(survivor=self.survivor_id())


class MergeableRecordQuerySet(MergeableQuerySet[_ModelT], AngeeQuerySet[_ModelT]):
    """Read operational identities within the current actor's scope."""


class MergeableUnscopedQuerySet(MergeableQuerySet[_ModelT], UnscopedGuardedQuerySet[_ModelT]):
    """Explicit operational identity API for a model that owns merge redirects."""


_MergeableUnscopedManagerBase = models.Manager.from_queryset(MergeableUnscopedQuerySet)


class MergeableUnscopedManager[T: models.Model](_MergeableUnscopedManagerBase[T]):
    """Unfiltered manager for a model's declared merge identity capability."""

    model: type[T]


class MergeableMixin(AngeeModel):
    """Merge records of this model into a survivor through one template.

    :meth:`merge` locks the survivor and the merged records and authorizes the
    actor, then folds them (:meth:`MergeableMixin._fold`): the fold refuses a record a
    :meth:`merge_blockers` condition, a stored relationship or a merge guard
    holds, :meth:`validate_merge` adds the model's own refusals,
    :meth:`merge_fields` carries values over, references move as named system
    work and :meth:`retire_merged` retires each merged record. A model adapts the
    merge by overriding those hooks and calling ``super()``.
    """

    objects: ClassVar[models.Manager[Self]] = AngeeManager.from_queryset(MergeableRecordQuerySet)()
    _angee_base: ClassVar[models.Manager[Self]] = MergeableUnscopedManager()
    _base_manager: ClassVar[MergeableUnscopedManager[Self]]

    retains_merged: ClassVar[bool] = False
    """Keep every merged record as a redirect, even one no other row names."""
    merge_moves_references: ClassVar[bool] = True
    """Whether a fold re-points ``MOVE`` references.

    ``False`` keeps them on the retired record, which readers resolve through
    :meth:`canonical`.
    """

    merged_into_id: object | None
    merged_into = models.ForeignKey(
        "self", null=True, blank=True, editable=False, on_delete=models.PROTECT, related_name="merged_from",
    )

    def canonical(self) -> Self:
        """Resolve the operational survivor; corrupt redirect cycles fail closed.

        A redirect is identity, not content: it resolves outside any actor scope,
        and the caller gates what it then reads from the survivor.
        """

        if self.merged_into_id is None:
            return self
        pk = type(self).canonical_ids((self.merged_into_id,), using=self._state.db).get(self.merged_into_id)
        if pk is None:
            raise type(self).DoesNotExist("The merge survivor no longer exists.")
        return type(self)._base_manager.using(self._state.db).get(pk=pk)

    @classmethod
    def canonical_ids(cls, ids: Iterable[Any], *, using: str | None = None) -> dict[Any, Any]:
        """Resolve existing identities in batches, without loading record bodies.

        Missing records are omitted; corrupt redirects fail closed, as on the
        instance read. One query per redirect depth serves the entire input.
        """

        pending = set(ids)
        redirects: dict[Any, Any] = {}
        roots = pending.copy()
        rows = cls._base_manager.using(using)
        while pending:
            found = dict(rows.filter(pk__in=pending).values_list("pk", "merged_into_id"))
            redirects.update(found)
            pending = {pk for pk in found.values() if pk is not None and pk not in redirects}
        result = {}
        for root in roots:
            pk, seen = root, set()
            while pk in redirects:
                if pk in seen:
                    raise ValidationError("A merge redirect contains a cycle.")
                seen.add(pk)
                target = redirects[pk]
                if target is None:
                    result[root] = pk
                    break
                pk = target
        return result

    def retains(self, merged: Self) -> bool:
        """Whether retiring ``merged`` keeps it as a redirect rather than deleting it.

        The model's policy (:attr:`retains_merged`), a trash owner (removal is a
        redirect it can restore) or the record's own evidence
        (:meth:`~angee.base.models.base.AngeeModel.retained`) each retain it.
        """

        return self.retains_merged or isinstance(merged, TrashMixin) or merged.retained()

    SURVIVOR_PERMISSION: ClassVar[str] = "write"
    """The permission a merge needs on the record that is kept."""

    MERGED_PERMISSION: ClassVar[str] = "delete"
    """The permission a merge needs on each merged record."""

    class Meta:
        """Django model options for merge-only abstract inheritance."""

        abstract = True
        base_manager_name = "_angee_base"

    @classmethod
    def merge_blockers(cls) -> tuple[tuple[Q, str], ...]:
        """Return each condition on a merged record that refuses its merge, with its message.

        A verb and a batched projection share these: a row matching any of them
        cannot be merged. The default (:func:`reference_blockers`) refuses while a
        ``BLOCK`` reference points at the record; a model whose merged records
        stay as redirects with every reference in place has nothing such a
        reference could lose, so it has none. Overrides add the model's own
        conditions to ``super()``'s.
        """

        if cls.retains_merged and not cls.merge_moves_references:
            return ()
        return reference_blockers(cls)

    def merge(self, *, records: Sequence[str], **options: Any) -> Self:
        """Merge the records named by public id into this one and return it.

        A record the actor cannot read reads as gone. The whole merge commits or
        none of it does.
        """

        model = type(self)
        actor = self.actor() or current_actor()
        if not records:
            raise ValidationError("Choose the records to merge into this one.")
        if len(records) > MERGE_LIMIT:
            raise ValidationError(f"Merge at most {MERGE_LIMIT} records at once.")
        using = router.db_for_write(model, instance=self)
        scope = actor_context(actor) if actor is not None else nullcontext()
        with transaction.atomic(using=using), scope:
            readable = model._default_manager.using(using)
            if actor is not None:
                readable = readable.with_actor(actor).with_action("read")
            found = instances_from_public_ids(
                model, records, queryset=readable,
            )
            gone = sorted(set(records) - set(found))
            merged_ids = sorted({row.pk for row in found.values()})
            if self.pk in merged_ids:
                raise ValidationError("A record cannot be merged into itself.")
            model.lock_merge_records((self, *found.values()))
            rows = model._base_manager.using(using).filter(pk__in=(self.pk, *merged_ids)).order_by("pk")
            # The kept record only changes, so new rows may still refer to it; a
            # merged record goes, so nothing new may refer to it before the moves.
            locked = {
                row.pk: row.with_actor(actor) if actor is not None else row
                for row in rows.select_for_update(no_key=connections[using].features.has_select_for_no_key_update)
            }
            list(rows.exclude(pk=self.pk).select_for_update())
            gone += [public for public, row in found.items() if row.pk not in locked]
            if gone or self.pk not in locked:
                raise ValidationError(f"These records no longer exist: {', '.join(sorted(gone)) or 'the kept one'}.")
            survivor = locked[self.pk]
            merged = [locked[pk] for pk in merged_ids]
            if not survivor.has_access(self.SURVIVOR_PERMISSION):
                raise PermissionDenied("You are not allowed to change the record that is kept.")
            if not all(record.has_access(self.MERGED_PERMISSION) for record in merged):
                raise PermissionDenied("You are not allowed to remove every record being merged.")

            survivor._fold(merged, join=False, **options)
        self.refresh_from_db(using=using)
        return self

    def fold(self, merged: Sequence[Self], **options: Any) -> Self:
        """Fold as named system work, joining the caller's changeset and locks.

        This entry cannot elevate an actor. It is for admitted merge hooks and
        system producers; user entrypoints use :meth:`merge`.
        """

        if not is_sudo():
            raise PermissionDenied("A system fold requires a system boundary.")
        if not merged or len(merged) > MERGE_LIMIT:
            raise ValidationError(f"Choose between one and {MERGE_LIMIT} records to fold.")
        model = type(self)
        if any(type(row) is not model for row in merged):
            raise ValidationError("A fold requires records of the same model.")
        if any(row._state.db != self._state.db for row in merged):
            raise ValidationError("A fold requires records on the same database.")
        keys = {row.pk for row in merged}
        if self.pk in keys or self.pk is None or None in keys:
            raise ValidationError("A fold requires distinct saved records.")
        ids = sorted(keys)
        using = router.db_for_write(model, instance=self)
        with transaction.atomic(using=using):
            model.lock_merge_records((self, *merged))
            rows = model._base_manager.using(using).filter(pk__in=[self.pk, *ids]).order_by("pk")
            locked = {row.pk: row for row in rows.select_for_update()}
            if len(locked) != len(ids) + 1:
                raise ValidationError("A record being folded no longer exists.")
            survivor = locked[self.pk]
            duplicates = [locked[pk] for pk in ids]

            survivor._fold(duplicates, join=True, **options)
        self.refresh_from_db(using=using)
        return self

    def _fold(self, merged: Sequence[Self], *, join: bool, **options: Any) -> None:
        """Fold already locked rows through this model's guards, carry and retirement."""

        survivor = self
        model = type(survivor)
        with ExitStack() as contexts:
            pre_merge.send(sender=model, survivor=survivor, join=join, contexts=contexts)
            self.validate_merge(merged)
            self.merge_fields(merged, **options)
            moving = model.moved_references()
            with system_context(reason=MERGE_REASON), _maintaining():
                # Redirects are identity, even when a container keeps its members.
                # Tracked updates make flattening reversible with this same merge.
                model._base_manager.using(self._state.db).filter(
                    merged_into_id__in=[record.pk for record in merged],
                ).update(merged_into=survivor)
                for record in merged:
                    for reference in moving:
                        pointing = reference.rows(record)
                        if isinstance(survivor, reference.model) and pointing.filter(pk=survivor.pk).exists():
                            raise ValidationError(
                                f"The record that is kept refers to {public_id_of(record)} through {reference.label}; "
                                "change that first."
                            )
                        if pointing.exists():
                            reference.move(pointing, survivor=survivor)
            for record in merged:
                self.retire_merged(record)

    @classmethod
    def moved_references(cls) -> tuple[Reference, ...]:
        """Return the references a fold of this model re-points at the survivor.

        The one list the fold moves and the history contract checks
        (``angee.E053``): every ``MOVE`` reference, unless the model keeps
        references on the retired record (:attr:`merge_moves_references`).
        """

        if not cls.merge_moves_references:
            return ()
        # Owners can re-project a moved fact; generic moves handle references still pointing at the retired record.
        return tuple(sorted(
            (reference for reference in references(cast(Any, cls)) if reference.policy == MergePolicy.MOVE),
            key=lambda reference: (reference.merge_contract is None, reference.model._meta.label, reference.name),
        ))

    @classmethod
    def lock_merge_records(cls, records: Sequence[Self]) -> None:
        """Acquire domain locks for the complete batch before core record locks."""

        for row in sorted(records, key=lambda item: item.pk):
            row.lock_for_merge()

    def lock_for_merge(self) -> None:
        """Acquire domain locks that must precede the core record locks."""

    def validate_merge(self, merged: Sequence[Self]) -> None:
        """Read canonical, reference and addon refusals without mutating records."""

        if any(
            row.merged_into_id is not None or (isinstance(row, TrashMixin) and row.is_trashed)
            for row in (self, *merged)
        ):
            raise ValidationError("Only canonical records can be merged.")

        retained = all(self.retains(record) for record in merged)
        with system_context(reason=MERGE_REASON):
            rows = type(self)._base_manager.using(self._state.db).filter(pk__in=[record.pk for record in merged])
            for condition, message in type(self).merge_blockers():
                if rows.filter(condition).exists():
                    raise ValidationError(message)
            guards = tuple(import_string(path) for path in getattr(settings, "ANGEE_MERGE_GUARDS", ()))
            for record in merged:
                if not retained and named_in_relationships(record):
                    raise ValidationError(
                        f"This record ({public_id_of(record)}) is shared or named in access rules; remove that first."
                    )
                for guard in guards:
                    if refusal := guard(record):
                        raise ValidationError(refusal)

    def merge_fields(self, merged: Sequence[Self], **options: Any) -> None:
        """Carry values over from the merged records; the default keeps this record's own."""

        del merged
        if options:
            raise ValidationError(f"Unsupported merge options: {', '.join(sorted(options))}.")

    def retire_merged(self, merged: Self) -> None:
        """Retain a redirect where :meth:`retains` says so; otherwise delete through its lock."""

        if self.retains(merged):
            merged.merged_into = self
            merged.save(using=self._state.db, update_fields=("merged_into",))
            if isinstance(merged, TrashMixin):
                merged.trash(reason=MERGE_REASON)
            return
        rows = type(merged)._base_manager.using(merged._state.db)
        locked = merged.lock_for_delete(queryset=rows)
        if locked is None:
            raise ValidationError(f"This record ({public_id_of(merged)}) no longer exists.")
        try:
            actor = merged.actor() or current_actor()
            if actor is not None:
                locked.with_actor(actor)
            locked.delete(using=merged._state.db)
        except (ProtectedError, RestrictedError) as error:
            raise ValidationError(
                f"This record ({public_id_of(merged)}) is still referred to and cannot be removed."
            ) from error


def reference_blockers(model: type[models.Model]) -> tuple[tuple[Q, str], ...]:
    """Return a refusal condition on ``model`` rows per ``BLOCK`` reference, with its message.

    A row a ``BLOCK`` reference points at cannot be merged: the refusal every
    merge shares (:meth:`MergeableMixin._fold`) and the default of
    :meth:`MergeableMixin.merge_blockers`.
    """

    return tuple(
        (Q(reference.pointing(model)), f"{reference.label} still refer to it.")
        for reference in references(cast(Any, model))
        if reference.policy == MergePolicy.BLOCK
    )
