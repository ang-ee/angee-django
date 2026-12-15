"""Operational identity redirects and the owning merge transaction."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, ClassVar, Self

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import ProtectedError, Q, RestrictedError
from rebac import PermissionDenied, actor_context, system_context
from rebac.actors import is_sudo

from angee.base.hooks import resolve_hooks
from angee.base.managers import MergeableUnscopedManager
from angee.base.models.base import AngeeModel
from angee.base.models.identity import public_id_of
from angee.base.models.merge_references import (
    MergeContractMixin,
    MergePolicy,
    Reference,
    named_in_relationships,
    references,
)
from angee.base.models.trash import TrashMixin
from angee.base.permissions import instance_actor
from angee.base.signals import pre_merge

MERGE_REASON = "merge"
MERGE_LIMIT = 100

_maintenance: ContextVar[bool] = ContextVar("angee_merge_maintenance", default=False)


def merge_maintenance() -> bool:
    """Return whether the fold is maintaining pointers, including identity collapses."""

    return _maintenance.get()


@contextmanager
def _maintaining() -> Iterator[None]:
    token = _maintenance.set(True)
    try:
        yield
    finally:
        _maintenance.reset(token)


class MergeableMixin(MergeContractMixin, AngeeModel):
    """Fold records of one model through its locks, move policy and retirement hooks."""

    _angee_base: ClassVar[models.Manager[Self]] = MergeableUnscopedManager()
    _base_manager: ClassVar[MergeableUnscopedManager[Self]]

    retains_merged: ClassVar[bool] = False
    merge_moves_references: ClassVar[bool] = True
    SURVIVOR_PERMISSION: ClassVar[str] = "write"
    MERGED_PERMISSION: ClassVar[str] = "delete"

    merged_into_id: Any
    merged_into = models.ForeignKey(
        "self", null=True, blank=True, editable=False, on_delete=models.PROTECT, related_name="merged_from",
    )

    class Meta:
        abstract = True

    def canonical(self) -> Self:
        """Resolve this row's operational survivor through unscoped identities."""

        target = self.merged_into_id
        if target is None:
            return self
        model = type(self)
        survivor = model.canonical_ids((target,)).get(target)
        if survivor is None:
            raise model.DoesNotExist("The merge survivor no longer exists.")
        return model._base_manager.get(pk=survivor)

    @classmethod
    def canonical_ids(cls, ids: Iterable[Any]) -> dict[Any, Any]:
        """Resolve existing requested keys in batches and reject cyclic redirects."""

        roots = set(ids)
        pending = roots
        links: dict[Any, Any] = {}
        while pending:
            found = dict(cls._base_manager.filter(pk__in=pending).values_list("pk", "merged_into_id"))
            links.update(found)
            pending = {target for target in found.values() if target is not None}.difference(links)

        resolved = {}
        for root in roots:
            seen = set()
            key = root
            while key in links:
                if key in seen:
                    raise ValidationError("A merge redirect contains a cycle.")
                target = links[key]
                if target is None:
                    resolved[root] = key
                    break
                seen.add(key)
                key = target
        return resolved

    def retains(self, merged: Self) -> bool:
        """Return whether the merged row stays stored as an operational redirect."""

        return self.retains_merged or isinstance(merged, TrashMixin) or merged.retained()

    @classmethod
    def merge_blockers(cls) -> tuple[tuple[Q, str], ...]:
        """Share blocker predicates between the verb and eligibility projections."""

        return () if cls.retains_merged and not cls.merge_moves_references else reference_blockers(cls)

    def merge(self, *, records: Sequence[str], **options: Any) -> Self:
        """Authorize the survivor and submit the actor's readable records to the fold."""

        if not records:
            raise ValidationError("Choose the records to merge into this one.")
        if len(records) > MERGE_LIMIT:
            raise ValidationError(f"Merge at most {MERGE_LIMIT} records at once.")
        actor = instance_actor(self)
        model = type(self)
        scope = actor_context(actor) if actor is not None else nullcontext()
        with transaction.atomic(using=self._state.db), scope:
            readable = model._default_manager.using(self._state.db)
            if actor is not None:
                readable = readable.with_actor(actor).with_action("read")
            found = readable.in_bulk_public_ids(records)
            if any(row.pk == self.pk for row in found.values()):
                raise ValidationError("A record cannot be merged into itself.")

            locked = self._lock_merge_rows(tuple(found.values()), allow_survivor_references=True)
            gone = set(records).difference(public for public, row in found.items() if row.pk in locked)
            if gone or self.pk not in locked:
                names = ", ".join(sorted(gone)) or "the kept one"
                raise ValidationError(f"These records no longer exist: {names}.")
            if actor is not None:
                for row in locked.values():
                    row.with_actor(actor)

            survivor = locked.pop(self.pk)
            duplicates = list(locked.values())
            if not survivor.has_access(self.SURVIVOR_PERMISSION):
                raise PermissionDenied("You are not allowed to change the record that is kept.")
            if not all(row.has_access(self.MERGED_PERMISSION) for row in duplicates):
                raise PermissionDenied("You are not allowed to remove every record being merged.")
            survivor._fold(duplicates, join=False, **options)
        self.refresh_from_db()
        return self

    def fold(self, merged: Sequence[Self], **options: Any) -> Self:
        """Fold a duplicate batch inside the system writer's existing boundary."""

        if not is_sudo():
            raise PermissionDenied("A system fold requires a system boundary.")
        if not merged or len(merged) > MERGE_LIMIT:
            raise ValidationError(f"Choose between one and {MERGE_LIMIT} records to fold.")
        if any(type(row) is not type(self) for row in merged):
            raise ValidationError("A fold requires records of the same model.")
        keys = {row.pk for row in merged}
        if self.pk is None or None in keys or self.pk in keys or len(keys) != len(merged):
            raise ValidationError("A fold requires distinct saved records.")

        with transaction.atomic(using=self._state.db):
            locked = self._lock_merge_rows(merged)
            if len(locked) != len(keys) + 1:
                raise ValidationError("A record being folded no longer exists.")
            survivor = locked.pop(self.pk)
            survivor._fold(list(locked.values()), join=True, **options)
        self.refresh_from_db()
        return self

    def _lock_merge_rows(
        self, merged: Sequence[Self], *, allow_survivor_references: bool = False,
    ) -> dict[Any, Self]:
        model = type(self)
        records = (self, *merged)
        model.lock_merge_records(records)
        rows = model._base_manager.using(self._state.db).filter(pk__in=[row.pk for row in records]).order_by("pk")
        locked = {row.pk: row for row in rows.lock_if_supported(no_key=allow_survivor_references)}
        if allow_survivor_references:
            # Block new references to retiring rows while allowing references to the survivor.
            list(rows.exclude(pk=self.pk).lock_if_supported())
        return locked

    def _fold(self, merged: Sequence[Self], *, join: bool, **options: Any) -> None:
        model = type(self)
        with ExitStack() as contexts:
            pre_merge.send(model, survivor=self, join=join, contexts=contexts)
            self.validate_merge(merged)
            self.merge_fields(merged, **options)
            moving = model.moved_references()
            with system_context(reason=MERGE_REASON), _maintaining():
                model._base_manager.filter(merged_into_id__in=[row.pk for row in merged]).update(merged_into=self)
                for row in merged:
                    for reference in moving:
                        pointing = reference.rows(row)
                        if isinstance(self, reference.model) and pointing.filter(pk=self.pk).exists():
                            raise ValidationError(
                                f"The record that is kept refers to {public_id_of(row)} through {reference.label}; "
                                "change that first."
                            )
                        if pointing.exists():
                            reference.move(pointing, survivor=self)
            for row in merged:
                self.retire_merged(row)

    @classmethod
    def moved_references(cls) -> tuple[Reference, ...]:
        """Return the fold's move inventory for execution and history admission."""

        if not cls.merge_moves_references:
            return ()
        return tuple(sorted(
            (reference for reference in references(cls) if reference.policy == MergePolicy.MOVE),
            key=lambda reference: (reference.merge_contract is None, reference.model._meta.label, reference.name),
        ))

    @classmethod
    def lock_merge_records(cls, records: Sequence[Self]) -> None:
        """Acquire domain locks for the batch before locking the core records."""

        for row in sorted(records, key=lambda item: item.pk):
            row.lock_for_merge()

    def lock_for_merge(self) -> None:
        """Acquire domain locks that precede the core record locks."""

    def validate_merge(self, merged: Sequence[Self]) -> None:
        """Apply canonical-state, reference and addon refusals to a locked batch."""

        if any(
            row.merged_into_id is not None or (isinstance(row, TrashMixin) and row.is_trashed)
            for row in (self, *merged)
        ):
            raise ValidationError("Only canonical records can be merged.")

        with system_context(reason=MERGE_REASON):
            model = type(self)
            duplicates = model._base_manager.filter(pk__in=[row.pk for row in merged])
            for condition, message in model.merge_blockers():
                if duplicates.filter(condition).exists():
                    raise ValidationError(message)
            guards = resolve_hooks("ANGEE_MERGE_GUARDS")
            for row in merged:
                if not self.retains(row) and named_in_relationships(row):
                    raise ValidationError(
                        f"This record ({public_id_of(row)}) is shared or named in access rules; remove that first."
                    )
                for guard in guards:
                    if refusal := guard(row):
                        raise ValidationError(refusal)

    def merge_fields(self, merged: Sequence[Self], **options: Any) -> None:
        """Apply the model's declared survivor values."""

        if options:
            raise ValidationError(f"Unsupported merge options: {', '.join(sorted(options))}.")

    def retire_merged(self, merged: Self) -> None:
        """Record a redirect or delete a row whose references allow physical removal."""

        if self.retains(merged):
            merged.merged_into = self
            merged.save(update_fields=("merged_into",))
            if isinstance(merged, TrashMixin):
                merged.trash(reason=MERGE_REASON)
            return

        try:
            # The fold acquired and admitted every retiring row in _lock_merge_rows.
            merged.delete()
        except (ProtectedError, RestrictedError) as error:
            raise ValidationError(
                f"This record ({public_id_of(merged)}) is still referred to and cannot be removed."
            ) from error


def reference_blockers(model: type[models.Model]) -> tuple[tuple[Q, str], ...]:
    """Translate each declared blocking reference into an eligibility predicate."""

    return tuple(
        (Q(reference.pointing(model)), f"{reference.label} still refer to it.")
        for reference in references(model)
        if reference.policy == MergePolicy.BLOCK
    )
