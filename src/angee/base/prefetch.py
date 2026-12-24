"""Batch per reader, answer per row: owner-computed native prefetches and the answers they remember."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable
from typing import Any, ClassVar, cast

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models.query import EmptyQuerySet
from rebac import to_subject_ref
from rebac.actors import is_sudo
from rebac.relation_loading import relation_actor

from angee.base.refs import display_references


class InstancePrefetch:
    """A relation its owner computes, read through Django's native instance-prefetch protocol.

    Assign an instance as a model class attribute and hint it as
    ``Prefetch("<attribute>", queryset=..., to_attr=...)``: Django reads the
    listed instances' related rows once, through :meth:`related`, and assigns each
    instance its rows (its row, or ``None``, when ``single``) to ``to_attr``.
    ``queryset`` is the hint's own queryset: the rows an adapter reads through it,
    or only the reader it carries (:meth:`reader`).
    """

    single: ClassVar[bool] = True
    name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    @staticmethod
    def reader(queryset: models.QuerySet[Any]) -> Any:
        """The reader the hint's queryset names (REBAC's ``relation_actor``).

        ``None`` for an emptied hint (``require_rebac_queryset(..., actor=None)``)
        or when no actor resolves. An owner keys per-reader answers on it; an
        owner that reads related rows composes ``relation_read_queryset`` instead,
        so an actorless read takes REBAC's ambient scope.
        """

        return None if isinstance(queryset, EmptyQuerySet) else relation_actor(queryset)

    def related(
        self, instances: list[Any], queryset: models.QuerySet[Any],
    ) -> tuple[Iterable[Any], Callable[[Any], object], Callable[[Any], object]]:
        """Return the related rows, each row's key and each listed instance's key."""

        raise NotImplementedError

    def get_prefetch_querysets(
        self, instances: list[Any], querysets: list[models.QuerySet[Any]] | None = None,
    ) -> tuple[Iterable[Any], Callable[[Any], object], Callable[[Any], object], bool, str, bool]:
        """Django's protocol: one queryset and a ``to_attr`` select what :meth:`related` reads."""

        if querysets is None or len(querysets) != 1:
            raise ValueError(f"Prefetching {self.name or type(self).__name__} requires one queryset and to_attr.")
        rows, row_key, instance_key = self.related(instances, querysets[0])
        return rows, row_key, instance_key, self.single, self.name, False


class ReaderBatch(InstancePrefetch):
    """Answer one reader's facts for a whole row list through Django's native instance prefetch.

    The trigger, not the store: ``batch`` names a classmethod of the listed rows'
    model, called once with the rows and the reader the hint's queryset names
    (:meth:`InstancePrefetch.reader`), and the batch classmethod remembers into a
    :class:`ReaderMemo`, which each row's own method then answers from. Only the
    prefetch's ``to_attr`` marker is attached; a list read without a reader is left
    to answer per row.
    """

    def __init__(self, batch: str) -> None:
        self.batch = batch

    def related(
        self, instances: list[Any], queryset: models.QuerySet[Any],
    ) -> tuple[list[Any], Callable[[Any], object], Callable[[Any], object]]:
        actor = self.reader(queryset)
        if actor is not None and instances:
            getattr(type(instances[0]), self.batch)(instances, actor)
        return [], id, lambda row: row.pk


def prefetched(row: models.Model, to_attr: str, build: Callable[[], models.Prefetch]) -> Any:
    """``row``'s ``to_attr``, read for ``row`` alone through ``build()``'s hint when no list read prefetched it.

    The hint is built only on that miss, so a listed row's resolve never builds one
    (an optimized queryset, a reader's scope). ``build`` returns the same hint the
    field declares, whose ``to_attr`` is this one.
    """

    if not hasattr(row, to_attr):
        prefetch = build()
        if prefetch.to_attr != to_attr:
            raise ValueError(f"Reading {to_attr} for one row needs a hint to it, not to {prefetch.to_attr}.")
        models.prefetch_related_objects([row], prefetch)
    return getattr(row, to_attr)


def prefetched_objects(row: models.Model, relation: str) -> list[Any] | None:
    """Read an ordinary Django to-many prefetch without evaluating a queryset.

    ``None`` is a cache miss; an empty list is a prefetched empty relation.
    Authorization and completeness belong to the reader of these materialized
    rows, which may reject them and fall back to its own queryset.
    """

    # Django creates this native cache only when relations are prefetched.
    queryset = getattr(row, "_prefetched_objects_cache", {}).get(relation)
    return queryset._result_cache if queryset is not None else None


def deliver_display_references(rows: list[Any], lookups: Iterable[Any]) -> None:
    """Answer each prefetched to-one target the reader may not read as its display reference.

    Walks the listed rows' prefetch hints after Django ran them. A to-one hint whose
    queryset asks for display references (``AngeeQuerySet.with_display_references``)
    left ``None`` for each target its reader may not read; those of a level are read by
    one query (``display_references``) and cached in their place, so a list of
    references is never a read each. Nested hints are walked on the rows their hint
    prefetched. A system read, a hint without a reader and a model without display
    columns leave ``None``.
    """

    for lookup in lookups:
        if not rows or not isinstance(lookup, models.Prefetch) or lookup.queryset is None:
            continue
        name = lookup.prefetch_through
        try:
            field = type(rows[0])._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        queryset = lookup.queryset
        if getattr(queryset, "_display_references", False) and isinstance(field, models.ForeignKey):
            _answer_display_references(rows, field, queryset)
        nested = getattr(queryset, "_prefetch_related_lookups", ())
        if nested:
            deliver_display_references(_prefetched_rows(rows, field, lookup.to_attr), nested)


def _answer_display_references(rows: list[Any], field: models.ForeignKey[Any, Any], queryset: Any) -> None:
    reader, bypass = queryset.effective_actor(strict=False)
    if reader is None or bypass or not field.target_field.primary_key:
        return
    missing: dict[Any, list[Any]] = {}
    for row in rows:
        key = vars(row).get(field.attname)
        if key is not None and field.name in row._state.fields_cache and row._state.fields_cache[field.name] is None:
            missing.setdefault(key, []).append(row)
    references = display_references(
        cast(type[models.Model], field.related_model), missing, actor=reader, using=rows[0]._state.db,
    )
    for key, reference in references.items():
        for row in missing[key]:
            row._state.fields_cache[field.name] = reference


def _prefetched_rows(rows: list[Any], field: Any, to_attr: str | None) -> list[Any]:
    """The related rows a hint prefetched onto ``rows``, flattened."""

    related: list[Any] = []
    for row in rows:
        if to_attr:
            value = vars(row).get(to_attr)
        elif field.many_to_many or field.one_to_many:
            value = prefetched_objects(row, field.name)
        else:
            value = row._state.fields_cache.get(field.name)
        if isinstance(value, list):
            related.extend(value)
        elif isinstance(value, models.Model):
            related.append(value)
    return related


class ReaderMemo:
    """Answers one reader's batch read remembered on each row it answers.

    The store, not the trigger: the batch classmethod a :class:`ReaderBatch` hint
    names remembers into a ``ReaderMemo``; an explicit primer such as
    ``needaction_for_messages`` fills it directly. A batch reads once for a reader
    and remembers each listed row's answer under
    the reader's subject reference; the row's own method answers from it, and any
    other actor asks the owning rule again. Nothing is remembered without an actor,
    under sudo (whose answers bypass the reader's policy) or as ``None``, which
    :meth:`get` returns for a row with no answer; nor is anything answered under
    sudo. ``None`` is therefore a miss, never an empty answer: every owner reading
    a memo answers a miss from its rule, so an elevated or unbatched read returns
    what the reader's batch would have.
    """

    def __init__(self, attribute: str) -> None:
        self.attribute = attribute
        """The row attribute holding the answers; one per owner, so an owner forgets only its own."""

    def remember(self, row: Any, key: Hashable, actor: Any, value: Any) -> None:
        """Keep ``value`` as ``row``'s answer ``key`` for ``actor``."""

        if actor is not None and value is not None and not is_sudo():
            vars(row).setdefault(self.attribute, {})[key, to_subject_ref(actor)] = value

    def get(self, row: Any, key: Hashable, actor: Any) -> Any:
        """``row``'s answer ``key`` remembered for ``actor``, or ``None`` without one, under sudo or unanswered."""

        if actor is None or is_sudo():
            return None
        return vars(row).get(self.attribute, {}).get((key, to_subject_ref(actor)))

    def forget(self, row: Any) -> None:
        """Drop every answer this memo remembered on ``row``."""

        vars(row).pop(self.attribute, None)
