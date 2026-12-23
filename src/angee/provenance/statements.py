"""Angee retained statements, source trust, permission admission, and replay.

These addon models compose native capture with Angee identity, document, merge,
and evidence contracts. The native capture modules have no dependency on them.
"""

from __future__ import annotations

import importlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from functools import cache
from itertools import batched, groupby
from typing import Any, ClassVar, Protocol, Self, cast

from django.apps import apps
from django.core import checks
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, router, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.query import ModelIterable
from django.utils import timezone
from django.utils.translation import gettext as _
from rebac import (
    PermissionDenied,
    RebacMixin,
    SubjectRef,
    actor_context,
    current_actor,
    system_context,
    to_subject_ref,
)
from rebac.actors import is_sudo
from rebac.resources import model_for_subject_type, model_resource_type
from simple_history.manager import HistoryDescriptor
from simple_history.models import HistoricalRecords
from simple_history.utils import get_history_manager_for_model

from angee.base.fields.state import StateField
from angee.base.lineage import most_derived_concrete
from angee.base.managers import AngeeManager
from angee.base.models.base import AngeeModel, record_display_label
from angee.base.models.identity import SqidMixin
from angee.base.models.locks import OptimisticLockMixin
from angee.base.models.merge_references import MergeContractMixin, references
from angee.base.models.persistence import PersistenceMixin
from angee.base.models.rules import system_write_reason
from angee.base.models.timestamps import TimestampMixin, update_fields_with_auto_now
from angee.base.models.trash import TrashMixin, TrashQuerySet
from angee.base.permissions import instance_actor, reader_queryset, require_rebac_queryset
from angee.base.prefetch import ReaderMemo
from angee.base.querysets import by_key, query_batch_size
from angee.base.validators import validate_value
from angee.provenance.bases import ChangesetHistory
from angee.provenance.context import changeset, current_changeset
from angee.provenance.contrib.angee.history import HistoryDocumentMixin, HistoryMixin, ModelHistory
from angee.provenance.contrib.angee.managers import AngeeHistoryUnscopedManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet, AngeeHistoryUnscopedQuerySet
from angee.provenance.evidence import (
    EvidenceReference,
    FactAuthority,
    readable_evidence,
    readable_evidence_records,
    readable_records,
)

RETAINED_STATEMENTS = "Statements are retained; withdraw them instead."
"""The refusal of every statement delete outside ``StatementsMixin.purge_statements``."""

RETAINED_CITATIONS = "Evidence stays with the record it cites."
"""The refusal of ``StatementsMixin.recite_citations`` unless the cited subject's owner admits it."""

_PURGING: ContextVar[Mapping[type[models.Model], frozenset[Any]]] = ContextVar(
    "angee_statement_purge", default={},
)
"""The statement rows, by table and key, a running ``purge_statements`` may delete."""


def _statement_tables() -> Iterator[type[Statement]]:
    """Every installed statement table."""

    return (model for model in apps.get_models() if issubclass(model, Statement))


def _citable(ref: EvidenceReference) -> bool:
    """Whether the model a reference names lets statements cite its rows (``statement_citable``)."""

    try:
        model = apps.get_model(ref.model)
    except (LookupError, ValueError):
        return True
    return bool(getattr(model, "statement_citable", True))


def _statement_column(model: type[models.Model], name: str) -> models.Field:
    """Resolve declared values through Django's forward field metadata."""

    field = model._meta.get_field(name)
    if not isinstance(field, models.Field):
        raise ImproperlyConfigured(f"{model._meta.label}.{name} must be a forward statement column.")
    return field


def _statement_foreign_key(model: type[models.Model], name: str) -> models.ForeignKey:
    field = _statement_column(model, name)
    if not isinstance(field, models.ForeignKey):
        raise ImproperlyConfigured(f"{model._meta.label}.{name} must be a statement foreign key.")
    return field


class _StatementQuerySet[T: Statement](models.QuerySet[T]):
    """Assertion operations shared by scoped and native base-manager querysets."""

    def update(self, **kwargs: Any) -> int:
        """Attribute the rows to the writing changeset, as ``Statement.save`` does.

        A statement row's ``changeset`` is its last writer and its history copies
        it, so a queryset write that left it would attribute the change to an older
        changeset (and a revert of the writing changeset would not find it).
        """

        if "changeset" not in kwargs and "changeset_id" not in kwargs:
            kwargs["changeset"] = current_changeset(required=True, record=True)
        return super().update(**kwargs)

    def delete(self) -> Any:
        """Refuse: statements are retained. Only ``StatementsMixin.purge_statements`` deletes its subject's rows."""

        purged = _PURGING.get().get(self.model)
        if purged is None or self.exclude(pk__in=purged).exists():
            raise ValidationError(RETAINED_STATEMENTS)
        return super().delete()

    _statement_reader: object | None = None

    def _clone(self, **kwargs: Any) -> Self:
        clone = super()._clone(**kwargs)
        clone._statement_reader = self._statement_reader
        return clone

    def _fetch_all(self) -> None:
        fresh = self._result_cache is None
        super()._fetch_all()
        reader = self._statement_reader
        if fresh and reader is not None and self._result_cache and issubclass(self._iterable_class, ModelIterable):
            prime_readable_statement_records(self._result_cache, reader)

    def current(self) -> Self:
        return self.filter(superseded__isnull=True)

    def for_reader(self, actor: Any) -> Self:
        """Scope shadow rows through every record endpoint the reader may read.

        The scopes are applied eagerly (``scoped()``): a lazily scoped queryset
        embedded as a subquery compiles without the actor's scope. Nullable member
        columns belong to other aspects and do not withhold those rows.
        Without an explicit reader, ambient system scope reads unscoped and an
        absent actor outside that scope fails closed.
        """

        subjects = reader_queryset(self.model.statement_subject_model, actor)
        rows = self.filter(subject_id__in=models.Subquery(cast(Any, subjects).scoped().values("pk")))
        member_names = sorted({name for aspect in self.model.statement_aspects.values() for name in aspect.members})
        for name in member_names:
            field = _statement_column(self.model, name)
            if not isinstance(field, models.ForeignKey):
                continue
            related = field.remote_field.model
            if model_resource_type(related) is None:
                continue
            members = reader_queryset(related, actor).scoped()
            rows = rows.filter(
                Q(**{f"{field.attname}__isnull": True})
                | Q(**{f"{field.attname}__in": models.Subquery(members.values(field.target_field.name))})
            )
        rows._statement_reader = actor
        return rows

    def with_readable_records(self, actor: Any) -> Self:
        """Batch evidence and asserting-source admission for the evaluated page."""

        rows = self._chain()
        rows._statement_reader = actor
        return rows

    def applied(self) -> Self:
        """Standing value assertions selected by survivorship."""

        return self.current().filter(
            status=self.model.StatementStatus.ASSERTED, applied=True, snak=self.model.StatementSnak.VALUE
        )

    def confirmed(self) -> Self:
        """The applied statements (:meth:`applied`: current, asserted, applied) whose stance is a confirmation.

        The stance is ``Statement.CONFIRMED_STANCE``, a person's or a seed's preferred statement with a
        value, which ``Statement.is_confirmed`` checks of a row; that property checks no status, so a
        confirmation that is not applied (a withdrawn one, say) is one as a row and is not here.
        """

        return self.applied().filter(**self.model.CONFIRMED_STANCE)

    def provenance(self, field: str) -> Self:
        """Return the applied assertions, including a preferred dismissal."""

        aspects = [
            name for name, aspect in self.model.statement_aspects.items() if field in (*aspect.fields, *aspect.members)
        ]
        if not aspects:
            raise FieldDoesNotExist(f"No aspect owns {field!r}.")
        return self.current().filter(aspect__in=aspects, applied=True)


class _StatementUnscopedQuerySet[T: Statement](_StatementQuerySet[T], AngeeHistoryUnscopedQuerySet[T]):
    """Native unfiltered base-manager access retains statement rules and history."""


_StatementUnscopedManager = AngeeHistoryUnscopedManager.from_queryset(_StatementUnscopedQuerySet)


class StatementQuerySet[T: Statement](_StatementQuerySet[T], AngeeHistoryQuerySet[T]):
    """Chainable assertion scopes; the manager owns subject admission."""

    def for_reader(self, actor: Any) -> Self:
        """Keep the explicit reader on native statement reads and endpoint scopes."""

        rows = super().for_reader(actor)
        return rows if actor is None else rows.with_actor(actor)


_READABLE = ReaderMemo("_provenance_readable_statement")
"""A statement page's readable evidence and asserting principal, for the reader its page read them for."""


def prime_readable_statement_records(rows: Sequence[Any], actor: Any) -> None:
    """Resolve a statement page's evidence and asserting principals by model, remembered for ``actor``.

    ``rows`` are live statements or their historical versions. Each row then answers
    :func:`readable_statement_read` for that reader from this batch. Under sudo
    nothing is remembered, and each row reads its own answer for the reader it is
    asked for.
    """

    for row, records, source in _readable_statement_reads(rows, actor):
        _READABLE.remember(row, "evidence_records", actor, records)
        _READABLE.remember(row, "asserting_source", actor, source)


def readable_statement_read(
    row: Any,
    actor: Any,
) -> tuple[tuple[tuple[EvidenceReference, models.Model], ...], models.Model | None]:
    """A statement row's readable origins and asserting principal: its page's batch for ``actor``, else read now.

    ``row`` is a live statement or a historical version. A batch remembers both
    answers together, so a remembered origin tuple means an absent principal is
    unreadable. A miss (another reader, a row read alone, or sudo, under which
    nothing is remembered) reads the answer for ``actor``.
    """

    records = _READABLE.get(row, "evidence_records", actor)
    if records is not None:
        return records, _READABLE.get(row, "asserting_source", actor)
    [(_row, records, source)] = _readable_statement_reads([row], actor)
    _READABLE.remember(row, "evidence_records", actor, records)
    _READABLE.remember(row, "asserting_source", actor, source)
    return records, source


def _readable_statement_reads(
    rows: Sequence[Any],
    actor: Any,
) -> list[tuple[Any, tuple[tuple[EvidenceReference, models.Model], ...], models.Model | None]]:
    """Each row's readable origins with their rows and its readable asserting principal, read by model for ``actor``."""

    evidence_by_row: list[tuple[Any, tuple[EvidenceReference, ...]]] = []
    refs: list[EvidenceReference] = []
    sources_by_model: dict[tuple[type[models.Model], str], set[str]] = defaultdict(set)
    sources_by_row: list[tuple[type[models.Model], str, str] | None] = []
    for row in rows:
        evidence = tuple(EvidenceReference.model_validate(value) for value in row.evidence[: Statement.EVIDENCE_LIMIT])
        evidence_by_row.append((row, evidence))
        refs.extend(evidence)
        source = SubjectRef.parse(row.asserted_by)
        resolved = model_for_subject_type(source.subject_type)
        if resolved is None:
            sources_by_row.append(None)
            continue
        model, id_attr = resolved
        sources_by_model[(model, id_attr)].add(source.subject_id)
        sources_by_row.append((model, id_attr, source.subject_id))

    readable_evidence = {
        (ref.model.lower(), ref.id, ref.pointer): record for ref, record in readable_evidence_records(refs, actor)
    }
    readable_sources: dict[tuple[type[models.Model], str, str], models.Model] = {}
    for (model, id_attr), sources in sources_by_model.items():
        visible = reader_queryset(model, actor).filter(**{f"{id_attr}__in": sources})
        readable_sources.update({(model, id_attr, str(getattr(row, id_attr))): row for row in visible})
    return [
        (
            row,
            tuple(
                (ref, readable_evidence[ref.model.lower(), ref.id, ref.pointer])
                for ref in evidence
                if (ref.model.lower(), ref.id, ref.pointer) in readable_evidence
            ),
            readable_sources.get(source_key) if source_key else None,
        )
        for (row, evidence), source_key in zip(evidence_by_row, sources_by_row, strict=True)
    ]


_StatementManagerBase = AngeeManager.from_queryset(StatementQuerySet)


class StatementManager[T: Statement](_StatementManagerBase[T]):
    """Locked upserts and survivorship on the generated assertion model."""

    def __init__(self, model: type[T] | None = None, instance: models.Model | None = None) -> None:
        super().__init__()
        if model is not None:
            self.model = model
        self.instance = instance

    def get_queryset(self) -> StatementQuerySet[T]:
        rows = cast(StatementQuerySet[T], super().get_queryset())
        if self.instance is None:
            return rows
        actor = self.instance.actor() if isinstance(self.instance, RebacMixin) else None
        if actor is not None:
            rows = rows.with_actor(actor)
        return rows.filter(subject=self.instance)

    def set(
        self,
        *,
        aspect: str,
        values: Mapping[str, Any],
        asserted_by: Any = None,
        link: Any = None,
        evidence: Sequence[Any] = (),
        confidence: float = 1.0,
        rank: str | None = None,
        snak: str | None = None,
        basis_hash: str = "",
        **natural_key: Any,
    ) -> Any:
        """Lock the subject, admit the source, upsert its assertion, then resolve.

        Per-aspect partial keys use locked update_or_create. Equal assertions
        return without saving or creating a historical row.
        """
        declaration = self.model.statement_aspects[aspect]
        member_key = {name: natural_key.pop(name) for name in declaration.members if name in natural_key}
        if self.instance is not None:
            if natural_key:
                raise ValidationError("A bound statement manager already has its subject.")
            natural_key = {"pk": self.instance.pk}
        if not natural_key:
            raise ValidationError("Statements require a subject natural key.")
        with transaction.atomic():
            subject = self.model.statement_subject_model._base_manager.get(**natural_key)
            subject = most_derived_concrete(subject).lock_subject(member_key)
            source, members, defaults = self._admit(
                subject,
                declaration,
                member_key,
                values=values,
                asserted_by=asserted_by,
                link=link,
                evidence=evidence,
                confidence=confidence,
                rank=rank,
                snak=snak,
                basis_hash=basis_hash,
            )
            key = dict(subject=subject, asserted_by=str(source), aspect=aspect, superseded=None, **members)
            candidate = self.model(**key, **defaults)
            candidate.full_clean(validate_unique=False, validate_constraints=False)
            existing = self.model._base_manager.filter(**key).first()
            if existing is not None and existing.same_values(candidate, defaults):
                return existing
            with system_context(reason="statements.set"):
                statement, _ = self.model._base_manager.update_or_create(**key, defaults=defaults)
                self.resolve(subject=subject, aspect=aspect, members=members)
            statement.refresh_from_db()
            return statement

    def asserting_source(self, asserted_by: Any = None) -> SubjectRef:
        """Resolve the asserting principal and require its actor or trusted delegation."""
        requester = instance_actor(self.instance) if self.instance is not None else current_actor()
        source = to_subject_ref(asserted_by if asserted_by is not None else requester)
        if source != requester and not is_sudo():
            raise PermissionDenied("Only the source may change its statement stance.")
        return source

    def authorize_statement(self, subject: Any, source: SubjectRef, *, link: Any = None) -> None:
        """Admit through the declared evidence link, or the subject's ordinary write scope."""

        if link is None:
            subject.require_statement_write(source)
        elif not self.model.statement_link:
            raise ValidationError("This statement declaration has no link model.")
        else:
            link.authorize_statement(subject, source)

    def _admit(
        self,
        subject: Any,
        declaration: Aspect,
        member_key: dict[str, Any],
        *,
        values: Mapping[str, Any],
        asserted_by: Any,
        link: Any,
        evidence: Sequence[Any],
        confidence: float,
        rank: str | None,
        snak: str | None,
        basis_hash: str,
    ) -> tuple[SubjectRef, dict[str, Any], dict[str, Any]]:
        source = self.asserting_source(asserted_by)
        kind = StatementSourceMixin.source_kind_for(source)
        if kind is None:
            raise ValidationError("The source must declare a known per-row source_kind.")
        if kind == SourceKind.PERSON and not declaration.admits_person:
            # Its precedence leaves people out: the fields are the native owner's, and a person's
            # stance at any rank (a preferred one outranks precedence) would displace the source's.
            raise PermissionDenied("A person may not state an aspect whose precedence leaves people out.")
        rank = self.model.StatementRank.NORMAL if rank is None else rank
        snak = self.model.StatementSnak.VALUE if snak is None else snak
        if rank == self.model.StatementRank.PREFERRED and kind not in (
            SourceKind.PERSON,
            SourceKind.SEED,
        ):
            # A preferred statement is a standing decision: a person's, or seeded install
            # data's (a keep-separate recorded without a person, by ruling).
            raise PermissionDenied("Only person and seed sources may assert preferred statements.")
        self.authorize_statement(subject, source, link=link)
        if set(values) - set(declaration.fields) or (snak != self.model.StatementSnak.VALUE and values):
            raise ValidationError("Only value snaks carry the declared aspect's values.")
        refs = validate_value(list[EvidenceReference], list(evidence), field="evidence")
        if uncitable := sorted({ref.model for ref in refs if not _citable(ref)}):
            raise ValidationError(f"{', '.join(uncitable)} rows are never cited as evidence.")
        if kind == SourceKind.PERSON:
            readable_records(refs, (source,))
        members = declaration.coerce_members(self.model, source, member_key, kind=SourceKind(kind))
        defaults = {declaration.column(name): values.get(name) for name in declaration.fields}
        defaults.update(
            snak=snak,
            confidence=confidence,
            rank=rank,
            status=self.model.StatementStatus.ASSERTED,
            source_kind=kind,
            evidence=[ref.model_dump(mode="json") for ref in refs],
            basis_hash=basis_hash,
        )
        if self.model.statement_link:
            defaults["link"] = link
        return source, members, defaults

    def _transition(
        self,
        status: Statement.StatementStatus,
        *,
        asserted_by: Any,
        subjects: Sequence[Any] | None = None,
        supported: Sequence[Mapping[str, Any]] | None = None,
        changeset: Any = None,
        aspect: str | None = None,
        link: Any = None,
        withdrawal_actor: Any = None,
    ) -> int:
        if withdrawal_actor is not None and (status != self.model.StatementStatus.WITHDRAWN or self.instance is None):
            raise ValidationError("Managed withdrawal requires one bound subject and the withdrawn stance.")
        source = self.asserting_source(asserted_by)
        rows = self.model._base_manager.filter(asserted_by=str(source), superseded__isnull=True)
        rows = rows.exclude(status=status)
        if (bound := self.instance) is not None:
            rows = rows.filter(subject=bound)
        if aspect is not None:
            rows = rows.filter(aspect=aspect)
        if link is not None:
            rows = rows.filter(link=link)
        if changeset is not None:
            rows = rows.filter(changeset=changeset)
        ids = set(rows.values_list("pk", flat=True))
        if subjects is not None:
            selected: set[object] = set()
            for subject_batch in by_key(
                self.model.statement_subject_model._base_manager.all(),
                [subject.pk if isinstance(subject, models.Model) else subject for subject in subjects],
            ):
                selected.update(rows.filter(subject__in=subject_batch.values("pk")).values_list("pk", flat=True))
            ids.intersection_update(selected)
        if supported is not None:
            for key in supported:
                if set(key) != {"subject", "aspect", *self.model.statement_aspects[key["aspect"]].members}:
                    raise ValidationError("Supported keys require subject, aspect and every member.")
            width = max((len(key) for key in supported), default=1)
            for supported_batch in batched(supported, query_batch_size(rows, width=width)):
                supported_filter = models.Q(pk__in=[])
                for key in supported_batch:
                    supported_filter |= models.Q(**key)
                ids.difference_update(rows.filter(supported_filter).values_list("pk", flat=True))
        affected: dict[Any, list[Any]] = {}
        for statement_batch in by_key(rows, sorted(ids)):
            for pk, subject_id in statement_batch.values_list("pk", "subject_id"):
                affected.setdefault(subject_id, []).append(pk)
        link_field = self.model.link_field()
        count = 0
        for subject_id, subject_keys in sorted(affected.items()):
            with transaction.atomic():
                subject = self.model.statement_subject_model._base_manager.get(pk=subject_id)
                subject = most_derived_concrete(subject).lock_subject()
                for statement_batch in by_key(rows.filter(subject=subject), subject_keys):
                    if link_field is not None:
                        statement_batch = statement_batch.select_related(link_field.name)
                    for statement in statement_batch:
                        if withdrawal_actor is not None:
                            subject.require_statement_withdrawal(withdrawal_actor)
                        else:
                            linked = getattr(statement, link_field.name) if link_field is not None else None
                            self.authorize_statement(subject, source, link=linked)
                with system_context(reason="statements.transition"):
                    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
                    for statement_batch in by_key(rows.filter(subject=subject), subject_keys):
                        for row in statement_batch.order_by("pk").select_for_update():
                            row.status = status
                            # A transition changes the source's stance, so it moves its recency.
                            row.save(update_fields=("status", "updated_at"))
                            members = {
                                name: _statement_column(type(row), name).value_from_object(row)
                                for name in self.model.statement_aspects[row.aspect].members
                            }
                            groups[row.aspect, *members.values()] = members
                            count += 1
                    for (changed_aspect, *_), members in groups.items():
                        self.resolve(subject=subject, aspect=changed_aspect, members=members)
        return count

    def withdraw(self, asserted_by: Any, subjects: Sequence[Any] | None = None, *, link: Any = None) -> int:
        return self._transition(
            self.model.StatementStatus.WITHDRAWN, asserted_by=asserted_by, subjects=subjects, link=link
        )

    def withdraw_unsupported(
        self, asserted_by: Any, supported: Sequence[Mapping[str, Any]], *, aspect: str | None = None, link: Any = None
    ) -> int:
        return self._transition(
            self.model.StatementStatus.WITHDRAWN, asserted_by=asserted_by, supported=supported, aspect=aspect, link=link
        )

    def resolve(
        self, *, subject: Any = None, aspect: str | None = None, members: Mapping[str, Any] | None = None
    ) -> None:
        """Resolve each field group atomically; normal unknowns never erase values."""
        subject = subject if subject is not None else self.instance
        if subject is None:
            raise ValidationError("Survivorship requires one subject.")
        subject = most_derived_concrete(subject)
        actor = instance_actor(subject)
        if not is_sudo():
            subject.require_statement_write(actor)
        with transaction.atomic(), system_context(reason="statements.resolve"):
            subject = subject.lock_subject(members or {})
            rows = self.model._base_manager.filter(subject=subject, superseded__isnull=True)
            if aspect is not None:
                rows = rows.filter(aspect=aspect, **(members or {}))
            link_field = self.model.link_field()
            if link_field is not None:
                link_model = link_field.remote_field.model
                if not issubclass(link_model, StatementLinkMixin):
                    raise ImproperlyConfigured("Statement link models require StatementLinkMixin.")
                rows = rows.select_related("link", *(f"link__{name}" for name in link_model.authority_related))
            member_names = sorted(
                {name for declaration in self.model.statement_aspects.values() for name in declaration.members}
            )

            def group(row: Any) -> tuple[Any, ...]:
                return (
                    row.aspect,
                    *(
                        _statement_column(type(row), name).value_from_object(row)
                        for name in self.model.statement_aspects[row.aspect].members
                    ),
                )

            for key, grouped in groupby(rows.order_by("aspect", *member_names), key=group):
                candidates = list(grouped)
                declaration = self.model.statement_aspects[key[0]]
                asserted = [row for row in candidates if row.status == self.model.StatementStatus.ASSERTED]
                preferred = sorted(
                    (row for row in asserted if row.rank == self.model.StatementRank.PREFERRED),
                    key=lambda row: row.sort_key(declaration),
                )
                normal: Sequence[Any] = [row for row in asserted if row.rank == self.model.StatementRank.NORMAL]
                if declaration.candidates is not None:
                    normal = declaration.candidates(subject, normal)
                if any(row not in asserted or row.rank != self.model.StatementRank.NORMAL for row in normal):
                    raise ValidationError("Candidate policy may only select asserted normal statements.")
                ordered = sorted(normal, key=lambda row: row.sort_key(declaration))
                winner = (
                    preferred[0]
                    if preferred
                    else next((row for row in ordered if row.snak == self.model.StatementSnak.VALUE), None)
                )
                values = {
                    name: winner.stated_value(name)
                    if winner is not None and winner.snak == self.model.StatementSnak.VALUE
                    else None
                    for name in declaration.fields
                }
                if winner is not None and winner.snak == self.model.StatementSnak.VALUE and declaration.allow_fill:
                    for name, value in values.items():
                        if value in (None, ""):
                            values[name] = next(
                                (
                                    row.stated_value(name)
                                    for row in ordered
                                    if row.snak == self.model.StatementSnak.VALUE
                                    and row.stated_value(name) not in (None, "")
                                ),
                                value,
                            )
                for row in sorted(candidates, key=lambda row: row is winner):
                    if row.applied != (row is winner):
                        row.applied = row is winner
                        row.save(update_fields=("applied",))
                if (winner is not None and winner.snak == self.model.StatementSnak.SOME_VALUE) or (
                    winner is None and any(row.snak == self.model.StatementSnak.SOME_VALUE for row in asserted)
                ):
                    continue
                subject.apply_resolved(
                    aspect=key[0],
                    member=dict(zip(declaration.members, key[1:], strict=True)),
                    values=values,
                    statement=winner,
                    expected_revision=subject.statement_revision,
                )

    def merge(self, reference: Any, rows: models.QuerySet[Any], *, survivor: Any) -> None:
        """Retain both stances on a key collision, then resolve every subject the rows moved to.

        A move re-keys the rows to the record that is kept, or, when their
        asserting principal merges (``asserted_by``), to the principal that is
        kept. A moved row collides with the current row holding the same key
        at the destination. One stays current; the other is superseded
        by it and keeps its values and history. A stance the source has not
        withdrawn stays current over one it withdrew, whichever record survives:
        withdrawing its stance on one record takes no stance against what the
        source still holds on the other, so a person's deny outlasts their
        withdrawn confirmation. Between two stances of one standing the trust
        ordering (:meth:`Statement.sort_key`) keeps the better. A move re-keys a
        stance without changing it, so each row keeps its recency
        (``updated_at``) and the trust ordering ranks it as before. Each subject
        a row moved to is then resolved over every aspect.
        """
        target = reference.lookup(survivor) if reference is not None else {"subject_id": survivor.pk}
        columns = reference.columns if reference is not None else ("subject",)
        withdrawn = self.model.StatementStatus.WITHDRAWN
        subjects = set()
        if self.model.statement_link:
            rows = rows.select_related("link")
        for row in rows.order_by("pk"):
            if row.superseded_id is None:
                key = dict(row.current_key(), superseded__isnull=True)
                key.update(target)
                kept = self.model._base_manager.filter(**key).exclude(pk=row.pk).first()
                if kept is not None:
                    winner = min((kept, row), key=lambda item: (item.status == withdrawn, item.sort_key()))
                    loser = row if winner is kept else kept
                    loser.superseded = winner
                    loser.applied = False
                    loser.save(update_fields=("superseded", "applied"))
            for name, value in target.items():
                setattr(row, name, value)
            # Applied rows from different sources also share the destination's key.
            row.applied = False
            row.save(update_fields=(*columns, "applied"))
            subjects.add(row.subject_id)
        for subject_id in sorted(subjects):
            subject = self.model.statement_subject_model._base_manager.get(pk=subject_id)
            self.resolve(subject=subject)


_StatementPairManagerBase = AngeeManager.from_queryset(AngeeHistoryQuerySet)


class StatementPairManager[T: StatementPair](_StatementPairManagerBase[T]):
    """Bind ordered carriers to an endpoint; endpoints own pair admission."""

    def __init__(self, model: type[T] | None = None, instance: models.Model | None = None) -> None:
        super().__init__()
        if model is not None:
            self.model = model
        self.instance = instance

    def get_queryset(self) -> AngeeHistoryQuerySet[T]:
        rows = super().get_queryset()
        return (
            rows if self.instance is None else rows.filter(models.Q(left=self.instance) | models.Q(right=self.instance))
        )

    def kept_separate(self, left: Any, right: Any) -> bool:
        """Whether an applied keep-separate decision (a preferred no-value) stands between the two."""

        first, second = sorted((left.pk, right.pk))
        statements = self.model.statements
        return (
            statements.current()
            .filter(
                subject__left_id=first,
                subject__right_id=second,
                aspect=self.model.pair_name,
                applied=True,
                snak=statements.model.StatementSnak.NO_VALUE,
            )
            .exists()
        )

    def for_pair(self, left: Any, right: Any) -> Any:
        """Read both persisted endpoints, including retained trash, before binding their evidence pair.

        The pair carries ``left``'s audited system reason when it has one, else its actor: with
        enforcement off every caller is unscoped, yet a person still asks as themselves.
        """

        model = _statement_foreign_key(self.model, "left").remote_field.model
        if not all(isinstance(row, model) and row.pk is not None for row in (left, right)) or left.pk == right.pk:
            raise ValidationError("A pair requires two distinct persisted endpoints of its declared model.")
        actor = instance_actor(left)
        _, elevated = left.effective_actor(strict=True)
        if not (elevated and actor is None) and not StatementSourceMixin.is_trusted_system_source(actor):
            visible = cast(AngeeManager, model._default_manager).including_trashed()
            visible = visible.with_actor(actor).with_action("read") if actor is not None else visible.none()
            for endpoint in (left, right):
                if not visible.filter(pk=endpoint.pk).exists():
                    raise PermissionDenied("A pair requires read on both endpoints.")
        ordered = sorted((left, right), key=lambda endpoint: endpoint.pk)
        with transaction.atomic():
            cast(type[StatementsMixin], model).lock_subjects(ordered)
            pair, _ = self.model._base_manager.get_or_create(
                left_id=ordered[0].pk,
                right_id=ordered[1].pk,
            )
            if (reason := system_write_reason(left)) is not None:
                pair.sudo(reason=reason)
            elif actor is not None:
                pair.with_actor(actor)
            if pair.is_trashed:
                if actor is not None or not elevated:
                    pair.require_statement_write(actor)
                with system_context(reason="statements.pair.restore"):
                    pair.restore()
        return pair

    def merge(self, reference: Any, rows: Any, *, survivor: Any) -> None:
        """Re-key third-party decisions; keep the merged endpoints as evidence."""

        for pair in rows.untrashed().order_by("pk"):
            other = pair.right if "left" in reference.columns else pair.left
            if other.pk == survivor.pk:
                continue
            target = self.for_pair(survivor, other)
            self.model.statements.merge(None, pair.statements.all(), survivor=target)
            pair.trash(reason="Merged pair endpoints")


class StatementSubjectQuerySet[T: models.Model](TrashQuerySet[T], AngeeHistoryQuerySet[T]):
    """Canonical asserted rows, retaining withdrawn subjects and their identities."""

    def canonical(self) -> Self:
        return self.untrashed().filter(cast(type[StatementsMixin], self.model).canonical_statement_condition())


_StatementSubjectManagerBase = AngeeManager.from_queryset(StatementSubjectQuerySet)


class StatementSubjectManager[T: models.Model](_StatementSubjectManagerBase[T]):
    """Shared scope for canonical models whose presence is asserted."""


class SourceKind(models.TextChoices):
    """Source classification, never a global precedence order."""

    PERSON = "person", "Person"
    SYSTEM_OF_RECORD = "system_of_record", "System of record"
    DIRECTORY = "directory", "Directory"
    NETWORK = "network", "Network"
    IMPORT = "import", "Import"
    SEED = "seed", "Seed"
    DOCUMENT = "document", "Document"
    EXTRACTION = "extraction", "Extraction"
    RULE = "rule", "Rule"


def origin_words(source_kind: str, name: str = "") -> str:
    """Say where a stated value came from, for a reader: the kind of its source, with its name when they may know it.

    The one wording every surface uses for a statement's source: a field's mark,
    a history row, a mail. A person "set" a value whether they changed it or
    kept it. A value read by a machine is not confirmed until a person or a
    rule states it.
    """

    named, bare = {
        SourceKind.PERSON: (_("Set by %(name)s"), _("Set by a person")),
        SourceKind.RULE: (_("By rule: %(name)s"), _("Set by a rule")),
        SourceKind.SYSTEM_OF_RECORD: (_("From %(name)s"), _("From the system of record")),
        SourceKind.DIRECTORY: (_("From %(name)s"), _("From a directory")),
        SourceKind.NETWORK: (_("From %(name)s"), _("From the network")),
        SourceKind.IMPORT: (_("Imported from %(name)s"), _("Imported")),
        SourceKind.SEED: (_("Installed data"), _("Installed data")),
        SourceKind.DOCUMENT: (_("From the document"), _("From the document")),
        SourceKind.EXTRACTION: (_("Read automatically, not confirmed"), _("Read automatically, not confirmed")),
    }[SourceKind(source_kind)]
    return str(named % {"name": name} if name else bare)


class StatementSourceMixin(models.Model):
    """Principal contract for assertion-time, per-row source classification.

    Principals compose this mixin and implement ``source_kind`` as their own
    property, field or constant. Unknown principals cannot assert statements.
    """

    class Meta:
        abstract = True

    @property
    def source_kind(self) -> SourceKind | None:
        raise ImproperlyConfigured("Statement principals must implement source_kind.")

    @classmethod
    def source_kind_for(cls, subject: Any) -> SourceKind | None:
        """Classify a persisted principal through its declared model contract."""

        source = to_subject_ref(subject)
        resolved = model_for_subject_type(source.subject_type)
        if resolved is None or source.optional_relation or source.subject_id == "*":
            return None
        model, id_attr = resolved
        if not issubclass(model, cls):
            return None
        try:
            principal = model._base_manager.get(**{id_attr: source.subject_id})
            kind = principal.source_kind
            return SourceKind(kind) if kind is not None else None
        except model.DoesNotExist, TypeError, ValueError, ImproperlyConfigured, ValidationError:
            return None

    @classmethod
    def is_trusted_system_source(cls, subject: Any) -> bool:
        """Trust a known non-person principal only inside audited system work."""

        if not is_sudo() or subject is None:
            return False
        kind = cls.source_kind_for(subject)
        return kind is not None and kind != SourceKind.PERSON


class StatementLinkMixin(models.Model):
    """Contract of the model a ``StatementRecords(link=…)`` declaration names.

    The link carries the stream fact survivorship reads: ``authoritative`` says
    whether the asserting system-of-record stream outranks people for the aspects
    that list its kind. ``authority_related`` names the relations ``resolve()``
    preloads to read it without a query per statement.
    """

    authority_related: ClassVar[tuple[str, ...]] = ()
    presentation_related: ClassVar[tuple[str, ...]] = ()
    """Relations the link owner needs to project its source label in a batched read."""

    @property
    def statement_source_label(self) -> str:
        """Present this source through its native record label by default."""

        return record_display_label(self)

    class Meta:
        abstract = True

    def require_statement_source(self, source: SubjectRef) -> None:
        """Require the asserting principal to read the link it cites."""

        if not require_rebac_queryset(type(self), actor=source).filter(pk=self.pk).exists():
            raise PermissionDenied("The asserting source requires read on the link.")

    def authorize_statement(self, subject: Any, source: SubjectRef) -> None:
        """Ordinary evidence links require subject write and link read by the source."""

        subject.require_statement_write(source)
        self.require_statement_source(source)

    @property
    def authoritative(self) -> bool:
        return False


@dataclass(frozen=True)
class Aspect:
    """One field group and its optional typed membership identity.

    ``member`` reuses a canonical field name or maps names to new Django fields;
    a mapped foreign key keeps the reverse name it declares
    (:meth:`StatementRecords.copy_fields`). Shared members reuse one field.
    ``allow_fill`` fills missing winner values.
    Value fields keep their subject names; :meth:`column` names their statement
    column.
    """

    fields: tuple[str, ...] = ()
    member: str | Mapping[str, models.Field] | None = None
    precedence: tuple[SourceKind, ...] = ()
    allow_fill: bool = False
    candidates: Callable[[Any, Sequence[Any]], Sequence[Any]] | None = None
    apply: Callable[..., None] | None = None

    @property
    def members(self) -> tuple[str, ...]:
        """Return deterministic member-column names for the aspect's key."""

        if isinstance(self.member, str):
            return (self.member,)
        return tuple(sorted(self.member or ()))

    def column(self, name: str) -> str:
        """The statement column holding this aspect's field or member ``name``.

        A value field the stance already names a column after (a subject's own
        ``status``, beside the stance's) is held as ``stated_<name>``; every other
        field and member keeps its name.
        """

        return f"stated_{name}" if name in self.fields and name in Statement.reserved_columns() else name

    @property
    def admits_person(self) -> bool:
        """Whether a person states this aspect; one whose precedence leaves PERSON out belongs to its native owner."""

        return not self.precedence or SourceKind.PERSON in self.precedence

    def priority(self, row: Any) -> int:
        """Place the row's source in this precedence; unlisted kinds sort last.

        A statement from an ``authoritative`` system-of-record stream precedes
        PERSON wherever this aspect lists both kinds: the stream is the system of
        record for the aspect, a plain stream is a system of reference below
        people. Every row is placed in one order, so rows of one group compare:
        where the precedence lists the system of record after PERSON, that order has
        an authoritative system-of-record place just before PERSON. Preferred rank is
        decided before this, so a person's confirm or dismiss stays on top.
        """

        kinds = self.precedence
        index = kinds.index(row.source_kind) if row.source_kind in kinds else len(kinds)
        if SourceKind.PERSON not in kinds or SourceKind.SYSTEM_OF_RECORD not in kinds:
            return index
        person = kinds.index(SourceKind.PERSON)
        if kinds.index(SourceKind.SYSTEM_OF_RECORD) < person:
            return index
        if row.source_kind == SourceKind.SYSTEM_OF_RECORD and row.authoritative:
            return person
        return index + 1 if index >= person else index

    def coerce_members(
        self,
        model: type[models.Model],
        source: SubjectRef,
        key: dict[str, Any],
        *,
        kind: SourceKind,
    ) -> dict[str, Any]:
        """Consume this aspect's complete identity through native field ownership."""

        members = {name: key.pop(name) for name in self.members if name in key}
        if set(members) != set(self.members) or any(value is None for value in members.values()):
            raise ValidationError("Every aspect member is required.")
        for name, value in members.items():
            field = _statement_column(model, name)
            if isinstance(field, models.ForeignKey):
                pk = field.target_field.value_from_object(value) if isinstance(value, models.Model) else value
                rows = (
                    require_rebac_queryset(field.remote_field.model, actor=source).with_action("read")
                    if kind == SourceKind.PERSON and not is_sudo()
                    else field.remote_field.model._base_manager.all()
                )
                members[name] = rows.get(**{field.target_field.name: pk})
            else:
                members[name] = field.to_python(value)
        return members


class StatementsMixin(PersistenceMixin, HistoryDocumentMixin):
    """Subject-owned eligibility and application hooks for typed statements."""

    statements: HistoryDescriptor | None = None
    statement_write_permission: ClassVar[str] = "write"
    """The subject permission admitting a source's assertions (:meth:`require_statement_write`).

    A subject whose ``write`` other rows inherit names a narrower permission, so a
    system of record reaches only the rows it states, never what their access lends.
    """
    person_stances_once_stated: ClassVar[bool] = False
    """Whether a person's save states aspects only on a row that already carries a statement.

    Retained statements protect their subject and every row they name from
    deletion. A subject whose local rows stay deletable sets this: a person's
    edit on a row no source has stated is an ordinary save, and the row joins
    survivorship with its first statement (:meth:`carries_statements`).
    """

    class Meta:
        abstract = True

    def require_statement_withdrawal(self, actor: Any) -> None:
        """Admit a reset only on subjects with their own management authority."""

        cast(AngeeModel, self).require_access("manage", actor)

    def withdraw_statements(self, *, actor: Any) -> int:
        """Withdraw this subject's current stances through their history-preserving transition.

        An explicit managing actor may withdraw every source, including one whose
        write permission has since been revoked. Authorship, values, evidence and
        superseded history stay retained and continue protecting referenced records.
        MTI tables participate once each. Pair subjects cannot be reset independently.
        """
        if actor is None:
            raise PermissionDenied("Withdrawing a subject's statements requires an explicit managing actor.")
        with transaction.atomic(), actor_context(actor), system_context(reason="statements.withdraw_subject"):
            subject = most_derived_concrete(self).lock_subject()
            subject.require_statement_withdrawal(actor)
            count = 0
            for manager in subject.statement_managers():
                sources = manager.model._base_manager.filter(subject_id=subject.pk, superseded__isnull=True).exclude(
                    status=manager.model.StatementStatus.WITHDRAWN,
                ).order_by("asserted_by").values_list("asserted_by", flat=True).distinct()
                for source in sources:
                    count += manager._transition(
                        manager.model.StatementStatus.WITHDRAWN,
                        asserted_by=SubjectRef.parse(source), withdrawal_actor=actor,
                    )
            return count

    statement_citable: ClassVar[bool] = True
    """Whether another source's statement may cite this row as evidence.

    An owner whose rows are never anyone's evidence (an edge that carries only
    its own statements, say) sets ``False`` on the model its references name,
    before any row is cited. Stating evidence that names such a row is then
    refused, and so is reciting citations onto one, which lets its purge skip
    the scan of every statement table's evidence (:meth:`evidence_citations`).
    """

    def statement_purge_blocker(self) -> str | None:
        """Why this subject's statements stay; ``None`` lets :meth:`purge_statements` delete them.

        Statements are retained: a source withdraws its stance, and the row, its
        history and the records it names stay. A subject owner whose own hard
        deletion is admitted (a document that never took effect, say) overrides
        this to let the subject's statements leave with it. The purge asks under
        the subject's lock, in its caller's context.
        """

        return RETAINED_STATEMENTS

    def asserted_claims(self) -> Iterator[tuple[type[Statement], models.QuerySet[Any]]]:
        """This row's claims as a source on other records' statements, table by table, outside any actor scope."""

        source = str(to_subject_ref(self))
        own = set(self.statement_models())
        for model in _statement_tables():
            rows = model._base_manager.filter(asserted_by=source)
            yield model, rows.exclude(subject_id=self.pk) if model in own else rows

    def withdrawn_claims(self, model: type[Statement]) -> Q:
        """This row's withdrawn, unapplied claims in ``model``: its purge removes them with its own statements."""

        return Q(asserted_by=str(to_subject_ref(self)), status=model.StatementStatus.WITHDRAWN, applied=False)

    def holds_live_claims(self) -> bool:
        """Whether this row still asserts a claim on another record that is not withdrawn and unapplied."""

        return any(rows.exclude(self.withdrawn_claims(model)).exists() for model, rows in self.asserted_claims())

    def cited_by_statements(self, *, besides_recitable: bool = False) -> bool:
        """Whether another source's statement names this row in a column, pairs it, or cites it as evidence.

        Read outside any actor scope across the row's MTI lineage. The row's own
        statements do not count: they name it as their subject. Nor do its own
        claims on other records (:meth:`asserted_claims`): its purge removes the
        withdrawn ones and refuses while it holds a live one. With
        ``besides_recitable``, the citations :meth:`recite_citations` would point
        elsewhere do not count either.
        """

        own = set(self.statement_models())
        source = str(to_subject_ref(self))
        for reference in references(type(self)):
            if issubclass(reference.model, (Statement, StatementPair)):
                rows = reference.rows(self)
                if reference.model in own:
                    rows = rows.exclude(subject_id=self.pk)
                if issubclass(reference.model, Statement):
                    rows = rows.exclude(asserted_by=source)
                if rows.exists():
                    return True
        return any(
            (rows.exclude(source_kind=SourceKind.PERSON) if besides_recitable else rows).exists()
            for _model, rows in self.evidence_citations()
        )

    def evidence_citations(self) -> Iterator[tuple[type[Statement], models.QuerySet[Any]]]:
        """Another source's statements that cite this row as evidence, table by table, outside any actor scope.

        The row's own statements and its own claims on other records do not count,
        as in :meth:`cited_by_statements`. A row whose model is not ``statement_citable``
        has none, and no table is scanned.
        """

        if not _citable(EvidenceReference.of(self)):
            return
        own = set(self.statement_models())
        source = str(to_subject_ref(self))
        cited = EvidenceReference.of(self)
        for model in _statement_tables():
            rows = model._base_manager.filter(evidence__icontains=cited.id).exclude(asserted_by=source)
            if model in own:
                rows = rows.exclude(subject_id=self.pk)
            ids = [
                pk for pk, evidence in rows.values_list("pk", "evidence").iterator()
                if any(EvidenceReference.model_validate(value).named_record == cited.named_record
                       for value in evidence)
            ]
            if ids:
                yield model, model._base_manager.filter(pk__in=ids)

    def recitable_citations(self) -> Iterator[tuple[type[Statement], models.QuerySet[Any]]]:
        """The citations :meth:`recite_citations` points elsewhere: those a person stated, table by table."""

        for model, rows in self.evidence_citations():
            rows = rows.filter(source_kind=SourceKind.PERSON)
            if rows.exists():
                yield model, rows

    def statement_recite_blocker(self, to: models.Model) -> str | None:
        """Why people's citations of this subject stay; ``None`` lets :meth:`recite_citations` point them at ``to``.

        A person's statement cites the record they looked at, so its evidence stays.
        A subject owner that retires this row in favour of ``to``, the same thing
        recorded again, overrides this to let the citations follow it. The verb
        asks under the subject's lock, in its caller's context.
        """

        return RETAINED_CITATIONS

    def recite_citations(self, to: models.Model, *, actor: Any, reason: str) -> dict[str, int]:
        """Point people's evidence citations of this subject at ``to``; return how many statements changed, by table.

        The explicit ``actor`` needs ``delete`` on the subject and ``read`` on
        ``to``, and the subject's owner must admit it
        (:meth:`statement_recite_blocker`). Each person's statement citing the
        subject (:meth:`recitable_citations`) then cites ``to`` in its place, with
        the same pointer, or drops the reference when it already cites ``to``. Only
        the evidence changes: the stance's values, source, status and time stay. Each
        change is recorded in the statement history under its own changeset, with
        ``reason``. Another source's citations stay, and keep the subject cited
        (:meth:`cited_by_statements`).
        """
        if actor is None:
            raise PermissionDenied("Reciting a subject's citations requires an explicit actor.")
        if not reason:
            raise ValidationError("Reciting a subject's citations requires a reason.")
        with transaction.atomic():
            with system_context(reason="statements.recite_citations"):
                subject = most_derived_concrete(self).lock_subject()
            cast(AngeeModel, subject).require_access("delete", actor)
            cast(AngeeModel, to).require_access("read", actor)
            if EvidenceReference.of(to).named_record == EvidenceReference.of(subject).named_record:
                raise ValidationError("A subject's citations cannot be pointed at the subject itself.")
            if not _citable(EvidenceReference.of(to)):
                raise ValidationError(f"{to._meta.label} rows are never cited as evidence.")
            if (blocked := subject.statement_recite_blocker(to)) is not None:
                raise ValidationError(blocked)
            cited, target = EvidenceReference.of(subject), EvidenceReference.of(to)
            counts: dict[str, int] = {}
            with (
                actor_context(actor), system_context(reason="statements.recite_citations"),
                changeset(change_reason=reason, fresh=True),
            ):
                for model, rows in subject.recitable_citations():
                    for row in rows.select_for_update().order_by("pk"):
                        evidence = [EvidenceReference.model_validate(value) for value in row.evidence]
                        holds_target = any(ref.named_record == target.named_record for ref in evidence)
                        moved: list[EvidenceReference] = []
                        for ref in evidence:
                            if ref.named_record != cited.named_record:
                                moved.append(ref)
                            elif not holds_target:
                                moved.append(EvidenceReference.of(to, pointer=ref.pointer))
                                holds_target = True
                        row.evidence = [ref.model_dump(mode="json") for ref in moved]
                        row.save(update_fields=("evidence",))
                        counts[model._meta.label] = counts.get(model._meta.label, 0) + 1
            return counts

    def purge_statements(self, *, actor: Any = None) -> int:
        """Delete this subject's own statements and withdrawn claims ahead of its deletion; return how many left.

        An explicit ``actor`` needs ``delete`` on the subject. Without one, the
        caller's audited system scope must carry a reason the subject's model
        trusts (``system_write_reasons``): a record-reference edge's
        ``teardown_for_target`` purges its rows this way, because a target's
        deletion carries no actor and never waits on its edges. Either way the
        subject owner must admit the purge (:meth:`statement_purge_blocker`). The purge
        takes the subject's statements in every MTI table and its own withdrawn,
        unapplied claims on other records, so nothing is left citing it. A claim
        the subject still holds on another record (:meth:`holds_live_claims`), or a
        statement of another source that names, pairs or cites it
        (:meth:`cited_by_statements`), refuses the purge and stays retained. A
        superseded row leaves before the row that superseded it, and each deletion
        is recorded in the statement history. The caller deletes the subject in the
        same transaction.
        """
        caller_reason = system_write_reason(self) if actor is None else None
        with transaction.atomic():
            with system_context(reason="statements.purge_subject"):
                subject = most_derived_concrete(self).lock_subject()
            if actor is not None:
                cast(AngeeModel, subject).require_access("delete", actor)
            elif not type(subject).accepts_system_reason(caller_reason):
                raise PermissionDenied(
                    "Purging a subject's statements requires an explicit actor or a system scope its model trusts.",
                )
            if (reason := subject.statement_purge_blocker()) is not None:
                raise ValidationError(reason)
            with actor_context(actor) if actor is not None else nullcontext(), system_context(
                reason="statements.purge_subject",
            ):
                if subject.cited_by_statements():
                    raise ValidationError("Another record's statement cites this subject; it stays retained.")
                if subject.holds_live_claims():
                    raise ValidationError("This subject still asserts claims on other records; withdraw them first.")
                selected: dict[type[Statement], set[Any]] = {
                    model: set(model._base_manager.filter(subject_id=subject.pk).values_list("pk", flat=True))
                    for model in subject.statement_models()
                }
                for model, rows in subject.asserted_claims():
                    selected.setdefault(model, set()).update(
                        rows.filter(subject.withdrawn_claims(model)).values_list("pk", flat=True),
                    )
                token = _PURGING.set({model: frozenset(ids) for model, ids in selected.items() if ids})
                try:
                    count = 0
                    for model, ids in sorted(selected.items(), key=lambda item: item[0]._meta.label):
                        rows = model._base_manager.filter(pk__in=ids)
                        while rows.exists():
                            leaves = rows.exclude(pk__in=rows.filter(superseded__isnull=False).values("superseded_id"))
                            if not leaves.exists():
                                raise ValidationError("These statements supersede one another in a cycle.")
                            count += leaves.delete()[1].get(model._meta.label, 0)
                    return count
                finally:
                    _PURGING.reset(token)

    def statement_link_targets(self) -> tuple[models.Model, ...]:
        """The records an import link may target to state this subject.

        Dependent aspect owners may return their persisted parent. This lends
        no read or write authority and must never trust an unsaved binding.
        """

        return (self,)

    @classmethod
    def canonical_statement_condition(cls) -> Q:
        """Match a row with no statements or at least one non-withdrawn statement."""
        manager = cls.statements
        if manager is None:
            raise ImproperlyConfigured("Canonical subjects require a StatementRecords declaration.")
        statement_model = manager.model
        statements = statement_model._base_manager.filter(subject_id=OuterRef("pk"))
        remaining = statements.exclude(status=statement_model.StatementStatus.WITHDRAWN)
        return Q(~Exists(statements)) | Q(Exists(remaining))

    @classmethod
    def history_related_columns(cls) -> dict[type[models.Model], tuple[str, ...]]:
        """Include pair endpoint identities without making participation imply capture."""

        columns = super().history_related_columns()
        for pair in cls.pair_models():
            columns[pair] = (*columns.get(pair, ()), "left_id", "right_id")
        return columns

    @classmethod
    def history_related_scopes(cls, predicate: Q, root_pk: Any, *, direct: bool) -> dict[type[models.Model], Q]:
        """Contribute assertions for direct subjects or the document's retained owned lines."""

        scopes = super().history_related_scopes(predicate, root_pk, direct=direct)
        subjects = get_history_manager_for_model(cls).filter(predicate).values(cls._meta.pk.attname)
        subject_scope = Q(subject_id=root_pk) if direct else Q(subject_id__in=models.Subquery(subjects))
        for statement in cls.statement_models():
            scopes[statement] = scopes[statement] | subject_scope if statement in scopes else subject_scope
        return scopes

    @classmethod
    def statement_models(cls) -> Iterable[type[Statement]]:
        """Yield the declared statement tables once, including MTI parents."""

        seen = set()
        for owner in (*reversed(cls._meta.get_parent_list()), cls):
            declaration = owner.statements if issubclass(owner, StatementsMixin) else None
            if declaration is not None and declaration.model not in seen:
                seen.add(declaration.model)
                yield declaration.model

    @classmethod
    def pair_models(cls) -> tuple[type[StatementPair], ...]:
        """Read generated pair carriers from Django's declared endpoint relations."""

        carriers = {
            relation.related_model
            for relation in cls._meta.get_fields(include_hidden=True)
            if relation.auto_created
            and relation.one_to_many
            and relation.related_model is not None
            and issubclass(relation.related_model, StatementPair)
        }
        return tuple(sorted(carriers, key=lambda model: model._meta.label_lower))

    def statement_managers(self) -> Iterable[Any]:
        """Yield each MTI owner's bound table once, including parent declarations.

        A parent declaration's subject is the ancestor row built by Django's
        ``from_db`` from this row's primary key and loaded fields, deferring what
        this row deferred, so binding it reads nothing.
        """

        deferred = self.get_deferred_fields()
        for model in self.statement_models():
            subject_model = model.statement_subject_model
            subject: Any = self
            if self._meta.concrete_model is not subject_model:
                fields = [
                    field
                    for field in subject_model._meta.concrete_fields
                    if field.primary_key or field.attname not in deferred
                ]
                subject = subject_model.from_db(
                    self._state.db,
                    [field.attname for field in fields],
                    [self.pk if field.primary_key else getattr(self, field.attname) for field in fields],
                )
            if subject is not self and (actor := instance_actor(self)) is not None:
                if not isinstance(subject, RebacMixin):
                    raise ImproperlyConfigured("Statement subjects require REBAC actor binding.")
                subject.with_actor(actor)
            yield cast(StatementsMixin, subject).statements

    def carries_statements(self) -> bool:
        """Whether a statement table, a parent declaration's included, names this persisted row."""

        return not self._state.adding and any(
            model._base_manager.filter(subject_id=self.pk).exists() for model in self.statement_models()
        )

    def statements_for(self, aspect: str) -> Any:
        """Return the single table declaring this aspect; conflicting owners refuse."""

        owners = [manager for manager in self.statement_managers() if aspect in manager.model.statement_aspects]
        if len(owners) != 1:
            raise ImproperlyConfigured(f"Expected one statement owner for {aspect!r}.")
        return owners[0]

    def revert_subjects(self) -> list[Any]:
        """A restored subject re-derives its aspects after the whole replay."""

        return [self]

    def save(
        self, *args: Any, statement_evidence: Sequence[Any] = (), state_unchanged: bool = False, **kwargs: Any,
    ) -> None:
        """Ordinary person edits assert normal statements; resolved saves stay ordinary.

        An aspect whose declared precedence leaves PERSON out is not a person's to
        state: its fields belong to the native owner, so a person's save writes them
        as an ordinary save and records no statement that later resolution could
        restore over the owner's writes. A create states no group whose values are
        all empty: an empty field on insert is the absence of a fact, so it never
        outranks a later source. A subject declaring ``person_stances_once_stated``
        states nothing until its row carries a statement. Explicit
        ``confirm_statement`` and ``dismiss_statement`` stay available.

        Two arguments serve a caller that applies a person's deliberate choice,
        such as an answered decision. ``statement_evidence`` is cited by every
        statement this save asserts; the person must be able to read each record
        it names. With ``state_unchanged`` the save asserts the aspects of the
        fields it saves whether or not their values changed, since a person who
        keeps a value on purpose takes a stance as much as one who changes it;
        pass ``update_fields`` with it, or every aspect is asserted. The rows are
        still normal-rank, so a colleague's later edit stands. A save that asserts
        nothing, a system's or a non-person's, ignores both.
        """

        if is_sudo():
            super().save(*args, **kwargs)
            return
        actor = instance_actor(self)
        if (
            actor is None
            or StatementSourceMixin.source_kind_for(actor) != SourceKind.PERSON
            or (self.person_stances_once_stated and not self.carries_statements())
        ):
            super().save(*args, **kwargs)
            return
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        update_fields = kwargs.get("update_fields")
        saved_fields = (
            None
            if update_fields is None
            else {
                field.name
                for field in self._meta.concrete_fields
                if field.name in update_fields or field.attname in update_fields
            }
        )
        with actor_context(actor), transaction.atomic(using=using):
            previous = type(self)._base_manager.filter(pk=self.pk).first() if self.pk else None
            super().save(*args, **kwargs)
            resolved_fields: set[str] = set()
            reloaded = False
            for manager in self.statement_managers():
                for aspect, declaration in manager.model.statement_aspects.items():
                    fields = declaration.fields
                    if (
                        declaration.members
                        or not fields
                        or not declaration.admits_person
                        or not any(
                            (saved_fields is None or name in saved_fields)
                            and (
                                state_unchanged
                                or previous is None
                                or getattr(previous, name) != getattr(self, name)
                            )
                            for name in fields
                        )
                    ):
                        continue
                    values = {
                        name: getattr(self if saved_fields is None or name in saved_fields else previous, name)
                        for name in fields
                    }
                    if previous is None and all(value in (None, "") for value in values.values()):
                        # A field left empty on create is no fact; a later edit that clears one is.
                        continue
                    manager.set(aspect=aspect, values=values, asserted_by=actor, evidence=statement_evidence)
                    resolved_fields.update(fields if saved_fields is None else set(fields) & saved_fields)
                    # An aspect's own apply may write any column (a projected stage, say).
                    reloaded = reloaded or declaration.apply is not None
            if reloaded:
                self.refresh_from_db()
            elif resolved_fields:
                self.refresh_from_db(fields=sorted(resolved_fields))

    @classmethod
    def lock_subjects(cls, subjects: Sequence[Any]) -> None:
        """Lock several subjects of this model before a write that spans them, as a pair's endpoints.

        The default locks each in key order (:meth:`lock_subject`). A subject whose
        lock takes prerequisite rows first overrides this to take every subject's
        prerequisites before any subject row, so two subjects never interleave
        their lock order.
        """

        for subject in sorted(subjects, key=lambda row: row.pk):
            subject.lock_subject()

    def require_statement_write(self, actor: SubjectRef | None, *, including_trashed: bool = False) -> None:
        """Admit people through REBAC and non-person sources through trusted system work."""

        if StatementSourceMixin.is_trusted_system_source(actor):
            return
        rows = (
            reader_queryset(cast(AngeeManager, type(self)._default_manager).including_trashed(), actor)
            if including_trashed and isinstance(self, TrashMixin)
            else require_rebac_queryset(type(self), actor=actor)
        )
        rows = rows.filter(pk=self.pk).with_action(self.statement_write_permission)
        if not rows.exists():
            raise PermissionDenied("The asserting source requires write on the subject.")

    def apply_resolved(
        self,
        *,
        aspect: str,
        member: Mapping[str, Any],
        values: Mapping[str, Any],
        statement: Any | None,
        expected_revision: int | None = None,
    ) -> None:
        declaration = self.statements_for(aspect).model.statement_aspects[aspect]
        if declaration.apply is not None:
            declaration.apply(self, member=member, values=values, statement=statement)
            return
        # No statement or an unknown value retains the operational values; a
        # winning no-value (a person's dismissal) clears them so removal sticks.
        if statement is None or statement.snak == statement.StatementSnak.SOME_VALUE:
            return
        if member:
            raise ImproperlyConfigured("Member aspects require the subject's apply_resolved hook.")
        changed = []
        for name, value in values.items():
            field = _statement_column(type(self), name)
            value = field.get_default() if value is None and not field.null else value
            if getattr(self, field.attname) != value:
                setattr(self, field.attname, value)
                changed.append(name)
        if changed:
            kwargs: dict[str, Any] = {"update_fields": update_fields_with_auto_now(self, changed)}
            if isinstance(self, OptimisticLockMixin):
                kwargs["expected_revision"] = expected_revision
            self.save(**kwargs)

    @property
    def statement_revision(self) -> int | None:
        return getattr(self, self.REVISION_FIELD) if isinstance(self, OptimisticLockMixin) else None

    def provenance(self, field: str) -> Any:
        for manager in self.statement_managers():
            if any(field in (*aspect.fields, *aspect.members) for aspect in manager.model.statement_aspects.values()):
                return manager.provenance(field)
        raise FieldDoesNotExist(f"No aspect owns {field!r}.")

    def confirm_statement(self, *, aspect: str, values: Mapping[str, Any], **members: Any) -> Any:
        """Write the acting person's preferred statement of ``aspect``'s ``values`` on this subject.

        Named for the statement, not the subject: a subject's own ``confirm``
        (an order's transition, say) keeps its name.
        """

        manager = self.statements_for(aspect)
        return manager.set(aspect=aspect, values=values, **manager.model.CONFIRMED_STANCE, **members)

    def dismiss_statement(self, *, aspect: str, **members: Any) -> Any:
        """Write the acting person's preferred no-value statement of ``aspect`` on this subject."""

        manager = self.statements_for(aspect)
        return manager.set(aspect=aspect, values={}, **manager.model.DISMISSED_STANCE, **members)

    def apply_pair(self, *, aspect: str, other: Any, statement: Any | None) -> None:
        raise ImproperlyConfigured("Pair aspects require the endpoint's apply_pair hook.")


class StatementHistory(ModelHistory):
    """Retained stance replay and subject admission on statement history."""

    def get_extra_fields(self, model: Any, fields: Any) -> dict[str, Any]:
        """Declare the readable link projection populated by a record-history page."""

        return {**super().get_extra_fields(model, fields), "_readable_statement_link": None}

    def subjects(self, first: Any, last: Any, previous: Any) -> Iterable[Any]:
        model = type(first.instance).statement_subject_model
        ids = sorted({version.subject_id for version in (first, last, previous) if version is not None})
        for pk in ids:
            subject = model._base_manager.filter(pk=pk).first()
            if subject is None:
                raise ValidationError(f"{model._meta.label} {pk}: a retained subject is missing.")
            yield subject

    def authorize_revert(self, first: Any, last: Any, previous: Any, actor: Any) -> None:
        if not is_sudo():
            for subject in self.subjects(first, last, previous):
                subject.require_statement_write(to_subject_ref(actor), including_trashed=True)

    def revert_order(self, first: Any, last: Any, previous: Any) -> tuple[Any, ...]:
        return (1, previous is None, first._meta.label_lower, first.id)

    def stage_revert(self, first: Any, last: Any, previous: Any) -> None:
        """Release applied uniqueness and stage collisions against a retained peer.

        A real row sharing the current key temporarily holds supersession;
        replay restores the exact predecessor stance within this transaction.
        """

        rows = type(first.instance)._base_manager
        row = rows.filter(pk=first.id).first()
        if row is None:
            raise ValidationError(f"{first._meta.label} {first.id}: a retained statement is missing.")
        if row.superseded_id is None:
            row.superseded = rows.filter(**row.current_key()).exclude(pk=row.pk).first()
        row.applied = False
        row.save(update_fields=("superseded", "applied"))

    def revert_row(self, first: Any, last: Any, previous: Any) -> list[Any]:
        """Restore the stance before the changeset, recency included; a first assertion withdraws.

        ``updated_at`` is the stance's recency in :meth:`Statement.sort_key`, so a
        restored stance keeps the recency it had: stamping the revert's time would
        let a reverted stance outrank the stance it lost to before the changeset.
        A withdrawal is a status transition and takes the revert's time, as
        :meth:`StatementManager._transition` does. One captured queryset update
        writes the row, since a save stamps ``auto_now`` columns.
        """
        row = (previous or first).instance
        model = type(row)
        values = {
            field.attname: getattr(row, field.attname) for field in model._meta.concrete_fields if not field.primary_key
        }
        values.pop("changeset_id", None)  # the update attributes the writing changeset
        values.update(applied=False)
        if previous is None:
            values.update(
                status=row.StatementStatus.WITHDRAWN,
                updated_at=timezone.now(),
                superseded_id=model._base_manager.filter(**row.current_key(), superseded__isnull=True)
                .exclude(pk=row.pk)
                .values_list("pk", flat=True)
                .first(),
            )
        model._base_manager.filter(pk=row.pk).update(**values)
        return list(self.subjects(first, last, previous))


class StatementPairHistory(ModelHistory):
    """Pair replay is admitted through both canonical endpoints."""

    def authorize_revert(self, first: Any, last: Any, previous: Any, actor: Any) -> None:
        if not is_sudo():
            (previous or last).instance.require_statement_write(to_subject_ref(actor), including_trashed=True)


class Statement(MergeContractMixin, HistoryMixin, ChangesetHistory, SqidMixin, TimestampMixin, RebacMixin):
    """Retained shadow row; its canonical subject owns admission and field gates."""

    class StatementSnak(models.TextChoices):
        VALUE = "value"
        SOME_VALUE = "some_value"
        NO_VALUE = "no_value"

    class StatementRank(models.TextChoices):
        PREFERRED = "preferred"
        NORMAL = "normal"

    class StatementStatus(models.TextChoices):
        ASSERTED = "asserted"
        WITHDRAWN = "withdrawn"
        QUARANTINED = "quarantined"
        DEPRECATED = "deprecated"

    CONFIRMED_STANCE: ClassVar[Mapping[str, str]] = {"rank": StatementRank.PREFERRED, "snak": StatementSnak.VALUE}
    """A confirmation's stance, column by column: a preferred statement with a value.

    Only a person or a seed source asserts a preferred statement (``stance_constraint``). The verb
    ``confirm_statement`` writes it, :attr:`is_confirmed` checks a row's stance alone, and
    ``confirmed()`` keeps the applied statements with it, so all three read this one mapping.
    ``is_confirmed`` checks no status: a confirmation that is not applied (a withdrawn one, say) is
    still one as a row and is absent from ``confirmed()``, on purpose. A source's later stance on the
    same key replaces its row (``set``), so a person who dismisses what they confirmed leaves a
    dismissal, not a confirmation beside it.
    """
    DISMISSED_STANCE: ClassVar[Mapping[str, str]] = {"rank": StatementRank.PREFERRED, "snak": StatementSnak.NO_VALUE}
    """A dismissal's stance, column by column: a preferred statement asserting no value.

    The verb ``dismiss_statement`` writes it and :attr:`is_dismissed` checks a row's stance alone; a
    query for dismissals filters by this mapping and the status it needs.
    """

    history = StatementHistory(inherit=True)
    objects = StatementManager()
    _angee_base = _StatementUnscopedManager()
    statement_subject_model: type[StatementsMixin]
    statement_aspects: dict[str, Aspect]
    statement_link: str | None
    merge_subject_fields = ("asserted_by",)
    """A merged principal's stances become the survivor's, through :meth:`merge_contract`."""
    subject: models.ForeignKey[Any, Any]
    asserted_by = models.TextField()
    source_kind = StateField(choices_enum=SourceKind)
    """Retained assertion-time classification, independent of later principal edits."""
    aspect = models.CharField(max_length=64)
    snak = StateField(choices_enum=StatementSnak, default=StatementSnak.VALUE)
    confidence = models.FloatField(default=1.0, validators=(MinValueValidator(0), MaxValueValidator(1)))
    rank = StateField(choices_enum=StatementRank, default=StatementRank.NORMAL)
    status = StateField(choices_enum=StatementStatus, default=StatementStatus.ASSERTED)
    applied = models.BooleanField(default=False)
    evidence = models.JSONField(default=list, blank=True)
    basis_hash = models.CharField(max_length=64, blank=True)
    superseded = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="+")

    class Meta:
        abstract = True
        base_manager_name = "_angee_base"
        rebac_resource_type = None

    @classmethod
    def live_reference_filter(cls, *, principal: SubjectRef | None) -> Q:
        """Retain current non-withdrawn claims and every other principal's claim."""

        if principal is None:
            return Q()
        current = cls._base_manager.current().exclude(status=cls.StatementStatus.WITHDRAWN)
        return ~Q(asserted_by=str(principal)) | Q(pk__in=current.values("pk"))

    @classmethod
    def stance_constraint(cls) -> models.CheckConstraint:
        return models.CheckConstraint(
            condition=Q(confidence__gte=0, confidence__lte=1)
            & (
                Q(rank=cls.StatementRank.NORMAL)
                | Q(rank=cls.StatementRank.PREFERRED, source_kind__in=[SourceKind.PERSON, SourceKind.SEED])
            )
            & Q(
                snak__in=cls.StatementSnak.values,
                status__in=cls.StatementStatus.values,
                source_kind__in=SourceKind.values,
            ),
            name="%(app_label)s_%(class)s_stance",
        )

    @classmethod
    def reserved_columns(cls) -> frozenset[str]:
        """Names the stance's own columns and relations hold on every statement model."""

        return _stance_columns()

    @classmethod
    def valid_column(cls, name: str, field: Any) -> bool:
        """The generator omits invalid columns; check() reports their declarations."""

        return (
            name not in cls.reserved_columns()
            and name.isidentifier()
            and isinstance(field, models.Field)
            and not field.primary_key
            and not field.many_to_many
            and not isinstance(field, models.GeneratedField)
            and not (isinstance(field, models.ForeignKey) and field.remote_field.parent_link)
        )

    @classmethod
    def link_field(cls) -> models.ForeignKey[Any, Any] | None:
        """Return the declared optional link's native field when enabled."""

        return _statement_foreign_key(cls, "link") if cls.statement_link else None

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """Validate declarations after all subject and relation models are prepared."""

        errors = super().check(**kwargs)
        if cls._meta.abstract:
            return errors

        def error(message: str, code: str) -> None:
            errors.append(checks.Error(message, obj=cls, id=f"provenance.{code}"))

        if not issubclass(cls.statement_subject_model, StatementsMixin) or not cls.statement_aspects:
            error("StatementRecords requires StatementsMixin and at least one aspect.", "E039")
        link_field = cls.link_field()
        if link_field is not None:
            link_model = link_field.remote_field.model
            if not isinstance(link_model, type) or not issubclass(link_model, StatementLinkMixin):
                error(f"Statement link model {cls.statement_link!r} must compose StatementLinkMixin.", "E044")
        claimed: set[str] = set()
        member_fields: dict[str, Any] = {}
        for key, aspect in sorted(cls.statement_aspects.items()):
            if not key or len(key) > 64 or not isinstance(aspect, Aspect):
                error(f"Invalid or conflicting aspect {key!r}; use a key of at most 64 characters.", "E040")
                continue
            value_columns = [aspect.column(name) for name in aspect.fields]
            if claimed.intersection(value_columns) or len(set(value_columns)) != len(value_columns):
                error("A value field belongs to exactly one aspect.", "E041")
            claimed.update(value_columns)
            if len(set(aspect.precedence)) != len(aspect.precedence) or any(
                kind not in SourceKind.values for kind in aspect.precedence
            ):
                error(f"Invalid source precedence on {key!r}.", "E042")
            columns = {aspect.column(name): cls.statement_subject_model._meta.get_field(name) for name in aspect.fields}
            members = (
                aspect.member
                if isinstance(aspect.member, Mapping)
                else {name: cls.statement_subject_model._meta.get_field(name) for name in aspect.members}
            )
            for name, field in {**columns, **members}.items():
                if not cls.valid_column(name, field):
                    error(f"Invalid statement column {name!r}.", "E043")
                try:
                    cls._meta.get_field(name)
                except FieldDoesNotExist:
                    error(f"Aspect {key!r} claims excluded column {name!r}.", "E043")
            for name, field in members.items():
                if name in member_fields and member_fields[name] is not field:
                    error(f"Member {name!r} must reuse the same field.", "E041")
                member_fields[name] = field
        if claimed.intersection(member_fields):
            error("A member cannot also be a value column.", "E041")
        return errors

    trust_ordering: ClassVar[tuple[str, ...]] = ("-rank", "-confidence", "-updated_at", "-pk")
    """SQL display order of stances (after ``-applied``); precedence is not a column, see :meth:`sort_key`."""

    EVIDENCE_LIMIT: ClassVar[int] = 20

    def sort_key(self, aspect: Aspect | None = None) -> tuple[Any, ...]:
        """The one trust ordering: preferred rank, source precedence, confidence, ties, recency, identity.

        Survivorship, cross-subject member resolution and merge collapse all sort
        by this key; merge collapse first keeps a stance its source still holds
        over one it withdrew (:meth:`StatementManager.merge`).
        Recency is ``updated_at``, when the source last changed its stance
        (:meth:`save`).
        """

        declaration = self.statement_aspects[self.aspect] if aspect is None else aspect
        return (
            self.rank != self.StatementRank.PREFERRED,
            declaration.priority(self),
            -self.confidence,
            *self.tie_break(),
            -self.updated_at.timestamp(),
            -self.pk,
        )

    def tie_break(self) -> tuple[Any, ...]:
        """Domain tie-breaks between equally trusted stances, before recency."""

        return ()

    @property
    def authoritative(self) -> bool:
        """Whether the asserting stream is the system of record for this statement's aspects."""

        field = self.link_field()
        if field is None:
            return False
        link = field.value_from_object(self)
        if link is None:
            return False
        linked = getattr(self, field.name)
        if not isinstance(linked, StatementLinkMixin):
            raise ImproperlyConfigured("Statement link models require StatementLinkMixin.")
        return linked.authoritative

    @property
    def fact_authority(self) -> FactAuthority:
        """Classify this applied fact with the shared decision-context vocabulary."""

        if self.source_kind == SourceKind.PERSON:
            return FactAuthority.CORRECTION
        if self.source_kind in (SourceKind.EXTRACTION, SourceKind.RULE):
            return FactAuthority.UNVERIFIED
        return FactAuthority.SOURCE

    def readable_asserting_source(self, actor: Any) -> SubjectRef | None:
        """Return the asserting principal only when ``actor`` may read it."""

        return SubjectRef.parse(self.asserted_by) if self.readable_asserting_record(actor) is not None else None

    def readable_asserting_record(self, actor: Any) -> models.Model | None:
        """The asserting principal's row when ``actor`` may read it."""

        return readable_statement_read(self, actor)[1]

    def readable_evidence_records(self, actor: Any) -> tuple[tuple[Any, models.Model], ...]:
        """The readable origins and their rows for ``actor``."""

        return readable_statement_read(self, actor)[0]

    @property
    def is_confirmed(self) -> bool:
        return all(getattr(self, name) == value for name, value in self.CONFIRMED_STANCE.items())

    @property
    def is_dismissed(self) -> bool:
        return all(getattr(self, name) == value for name, value in self.DISMISSED_STANCE.items())

    def member_values(self) -> dict[str, Any]:
        """This stance's member identity, as the subject verbs take it."""

        return {name: getattr(self, name) for name in self.statement_aspects[self.aspect].members}

    def confirm(self) -> Any:
        """Write the acting person's preferred statement for this stance's values."""

        values = {name: self.stated_value(name) for name in self.statement_aspects[self.aspect].fields}
        return self.subject.with_actor(instance_actor(self)).confirm_statement(
            aspect=self.aspect, values=values, **self.member_values()
        )

    def dismiss(self) -> Any:
        """Write the acting person's preferred no-value statement for this stance."""

        subject = self.subject.with_actor(instance_actor(self))
        return subject.dismiss_statement(aspect=self.aspect, **self.member_values())

    @property
    def evidence_truncated(self) -> bool:
        return len(self.evidence) > self.EVIDENCE_LIMIT

    def readable_evidence(self, actor: Any) -> list[Any]:
        """The bounded origins ``actor`` may read; each origin keeps its own read gate.

        A page ``for_reader(actor)`` read answers from its batch.
        """

        remembered = _READABLE.get(self, "evidence_records", actor)
        if remembered is not None:
            return [ref for ref, _record in remembered]
        self.subject.require_access("read", actor)
        refs = [EvidenceReference.model_validate(value) for value in self.evidence[: self.EVIDENCE_LIMIT]]
        return readable_evidence(refs, actor)

    @classmethod
    def stated_field(cls, aspect: str, name: str) -> models.Field:
        """The column holding subject field or member ``name`` on this model's ``aspect`` stances."""

        return _statement_column(cls, cls.statement_aspects[aspect].column(name))

    def stated_value(self, name: str) -> Any:
        """The value this stance states for subject field or member ``name``; a version reads ``stated_field``."""

        return self.stated_field(self.aspect, name).value_from_object(self)

    def same_values(self, other: Statement, names: Iterable[str]) -> bool:
        return all(
            _statement_column(type(self), name).value_from_object(self)
            == _statement_column(type(self), name).value_from_object(other)
            for name in names
        )

    def current_key(self) -> dict[str, Any]:
        """The aspect's identity, shared by merge collapse and its inverse."""

        fields = ("subject", "asserted_by", "aspect", *self.statement_aspects[self.aspect].members)
        return {
            _statement_column(type(self), name).attname: _statement_column(type(self), name).value_from_object(self)
            for name in fields
        }

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Record the writing changeset; a partial save writes only the columns it names.

        ``updated_at`` is the stance's recency in :meth:`sort_key`, so only a
        change of stance moves it: ``set()``'s ``update_or_create`` and a status
        transition name it. Bookkeeping (``applied``, supersession, a merge's
        re-key) leaves it, or a moved older stance would outrank a newer one.
        """

        if not is_sudo():
            raise PermissionDenied("Write statements through their owning manager verbs.")
        self.changeset = current_changeset(required=True, record=True)
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = (*kwargs["update_fields"], "changeset")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise ValidationError(RETAINED_STATEMENTS)

    def lock_subject(self, members: Mapping[str, Any] | None = None) -> Any:
        """Lock this retained statement row for history replay."""

        del members
        return type(self)._base_manager.select_for_update().get(pk=self.pk)

    @classmethod
    def merge_contract(cls, reference: Any, rows: Any, *, survivor: Any) -> None:
        cls.objects.merge(reference, rows, survivor=survivor)


@cache
def _stance_columns() -> frozenset[str]:
    """The abstract stance's column and relation names, read once from its prepared metadata."""

    return frozenset({field.name for field in Statement._meta.fields} | {"subject", "link", "id", "pk", "history"})


class StatementPairQuerySet(TrashQuerySet, AngeeHistoryQuerySet):
    """Retained pair carriers use the same removal scopes as canonical subjects."""


class _StatementPairUnscopedQuerySet(TrashQuerySet, AngeeHistoryUnscopedQuerySet):
    """Native unfiltered pair access retains removal scopes and capture."""


_StatementPairManager = StatementPairManager.from_queryset(StatementPairQuerySet)
_StatementPairUnscopedManager = AngeeHistoryUnscopedManager.from_queryset(_StatementPairUnscopedQuerySet)


class _PairStatements(Protocol):
    """The ``statements`` descriptor :class:`PairAspect` generates on every carrier.

    simple-history's ``HistoryDescriptor`` returns the table's manager on the
    class, and bound to the pair on a row.
    """

    def __get__(
        self, instance: models.Model | None, owner: type[models.Model] | None = None
    ) -> StatementManager[Statement]: ...


class StatementPair(
    MergeContractMixin, TrashMixin, StatementsMixin, HistoryMixin, SqidMixin, TimestampMixin, RebacMixin
):
    """Ordered pair subject; admission and application stay on its endpoints."""

    history = StatementPairHistory(inherit=True)

    objects = _StatementPairManager()
    _angee_base = _StatementPairUnscopedManager()
    left: models.ForeignKey[Any, Any]
    right: models.ForeignKey[Any, Any]
    pair_name: str
    statements: _PairStatements

    class Meta:
        abstract = True
        base_manager_name = "_angee_base"
        rebac_resource_type = None

    def require_statement_write(self, actor: SubjectRef | None, *, including_trashed: bool = False) -> None:
        for endpoint in (self.left, self.right):
            endpoint.require_statement_write(actor, including_trashed=including_trashed)

    def require_statement_withdrawal(self, actor: Any) -> None:
        raise PermissionDenied("Statement pairs cannot be reset independently.")

    def lock_subject(self, members: Mapping[str, Any] | None = None) -> Any:
        """Lock both endpoint owners in one pass (``lock_subjects``) before their retained pair."""

        endpoints = cast(type[StatementsMixin], _statement_foreign_key(type(self), "left").remote_field.model)
        endpoints.lock_subjects((self.left, self.right))
        return super().lock_subject(members)

    @classmethod
    def merge_contract(cls, reference: Any, rows: Any, *, survivor: Any) -> None:
        """Union third-party stances while retaining the merged pair as evidence."""

        cls.objects.merge(reference, rows, survivor=survivor)

    def apply_resolved(
        self,
        *,
        aspect: str,
        member: Mapping[str, Any],
        values: Mapping[str, Any],
        statement: Any | None,
        expected_revision: int | None = None,
    ) -> None:
        self.left.apply_pair(aspect=self.pair_name, other=self.right, statement=statement)


class StatementField(models.Field):
    """Field base for explicit adaptation after simple-history copies statement fields."""

    def for_statement(self, fields: Mapping[str, models.Field]) -> models.Field:
        """Keep the native field by default; a specialized field owns any replacement."""
        return self


class StatementRecords(HistoricalRecords):
    """Generate typed assertions with simple-history's native model generator.

    A concrete MTI child declaring its own aspects gets its own statement table.
    An inherited parent declaration uses the parent's table through the shared pk.
    ``excluded_fields`` excludes copied subject fields, as in simple-history.
    ``link`` names an optional foreign-key model label; the default omits it.
    Native ``bases``, ``history_manager`` and ``historical_queryset`` compose
    domain row behavior and member locking without another generator.
    """

    def __init__(
        self,
        *,
        aspects: Mapping[str, Aspect],
        sqid_prefix: str = "",
        excluded_fields: Sequence[str] = (),
        link: str | None = None,
        bases: Sequence[type[models.Model]] = (Statement,),
        history_manager: type[StatementManager] = StatementManager,
        historical_queryset: type[StatementQuerySet] = StatementQuerySet,
        model_name: str | None = None,
    ) -> None:
        """``model_name`` names the generated model when ``<Subject>Statement`` is taken by a domain model."""

        super().__init__(
            inherit=True,
            bases=bases,
            history_manager=history_manager,
            historical_queryset=historical_queryset,
            excluded_fields=excluded_fields,
            custom_model_name=(lambda name: f"{name}Statement") if model_name is None else (lambda name: model_name),
        )
        self.model_name = model_name
        self.aspects = dict(aspects)
        self.sqid_prefix = sqid_prefix
        self.link = link

    def contribute_to_class(self, cls: Any, name: str) -> None:
        super().contribute_to_class(cls, name)
        # Keep source declarations available for additive abstract donors.
        # Native finalization replaces this with HistoryDescriptor on concrete rows.
        setattr(cls, name, self)

    def aspects_for(self, model: Any) -> dict[str, Any]:
        aspects: dict[str, Any] = {}
        for donor in reversed(model.__mro__):
            if donor is not model and (
                donor is models.Model
                or not issubclass(donor, models.Model)
                or not donor._meta.abstract
                or any(issubclass(parent, donor) for parent in model._meta.parents)
            ):
                continue
            declaration = self if donor is self.cls else donor.__dict__.get(self.manager_name)
            if isinstance(declaration, StatementRecords):
                for key, aspect in declaration.aspects.items():
                    # A conflicting declaration is reported by Statement.check().
                    aspects[key] = None if key in aspects and aspects[key] != aspect else aspect
        return aspects

    def declaration_for(self, model: Any) -> StatementRecords | None:
        """The declaration owning ``model``'s one statement table, or None when a parent's table serves it.

        Declarations are read down the MRO until an inherited concrete table's
        descriptor. The composer orders donors before the subject source in the
        composed bases (``django_compose.rendering``), so the last declaration at
        this level is the source's own: it owns bases, prefix, queryset and link,
        while every donor contributes its aspects through :meth:`aspects_for`.
        """

        declarations = []
        for owner in model.__mro__:
            declared = owner.__dict__.get(self.manager_name)
            if isinstance(declared, StatementRecords):
                declarations.append(declared)
            elif declared is not None and owner is not model:
                break
        return declarations[-1] if declarations else None

    def finalize(self, sender: Any, **kwargs: Any) -> None:
        if sender._meta.abstract or sender._meta.proxy or not issubclass(sender, self.cls):
            return
        if self.declaration_for(sender) is not self:
            return
        module = importlib.import_module(sender.__module__)
        name = self.get_history_model_name(sender)
        if name.lower() in sender._meta.apps.all_models[sender._meta.app_label] or hasattr(module, name):
            raise ImproperlyConfigured(f"Generated model {name} already exists.")
        model = self.create_history_model(sender, inherited=sender is not self.cls)
        setattr(module, name, model)
        setattr(sender, self.manager_name, HistoryDescriptor(model, self.history_manager, self.historical_queryset))

    def value_columns(self, model: Any) -> dict[str, str]:
        """Each value field's statement column (:meth:`Aspect.column`), by subject field name."""

        return {
            name: aspect.column(name)
            for aspect in self.aspects_for(model).values()
            if isinstance(aspect, Aspect)
            for name in aspect.fields
        }

    def fields_included(self, model: Any) -> list[models.Field]:
        fields = {}
        columns = self.value_columns(model)
        for aspect in self.aspects_for(model).values():
            if not isinstance(aspect, Aspect):
                continue
            fields.update(
                {
                    name: model._meta.get_field(name)
                    for name in (*aspect.fields, *aspect.members)
                    if not isinstance(aspect.member, Mapping) or name not in aspect.member
                }
            )
            if isinstance(aspect.member, Mapping):
                for name, field in aspect.member.items():
                    if isinstance(field, models.Field):
                        field = copy(field)
                        field.set_attributes_from_name(name)
                        field.model = model
                        fields[name] = field
        return [
            field
            for name, field in sorted(fields.items())
            if name not in self.excluded_fields and Statement.valid_column(columns.get(name, name), field)
        ]

    def copy_fields(self, model: Any) -> dict[str, models.Field]:
        """Copy each statement column, a value field under its aspect's column name.

        simple-history rebuilds every copied foreign key with ``related_name="+"``,
        so a copy of a subject field never takes the accessor that field holds. A
        member an aspect maps to a new foreign key has no subject field: it keeps
        the ``related_name`` it declares (Django formats ``%(class)s`` with the
        statement model), and its target reaches the statements naming it. One
        that declares none, and the statement table's own history, get none.
        """

        reverse_names = {
            name: field.remote_field.related_name
            for aspect in self.aspects_for(model).values()
            if isinstance(aspect, Aspect) and isinstance(aspect.member, Mapping)
            for name, field in aspect.member.items()
            if isinstance(field, models.ForeignKey) and field.remote_field.related_name
        }
        columns = self.value_columns(model)
        fields = {}
        for name, field in super().copy_fields(model).items():
            if (column := columns.get(name, name)) != name:
                field.name, field.db_column = column, None
            fields[column] = field
        for name, field in list(fields.items()):
            if isinstance(field, StatementField):
                field = fields[name] = field.for_statement(fields)
            field.null = field.blank = True
            field.default = field.db_default = models.NOT_PROVIDED
            field.auto_created = False
            if isinstance(field, models.ForeignKey):
                field.remote_field.on_delete = models.PROTECT
                field.remote_field.parent_link = False
                field.db_constraint = True
                if name in reverse_names:
                    field.remote_field.related_name = reverse_names[name]
        return fields

    def get_extra_fields(self, model: Any, fields: Any) -> dict[str, Any]:
        return {
            "__module__": model.__module__,
            "sqid_prefix": self.sqid_prefix,
            "statement_subject_model": model,
            "statement_aspects": self.aspects_for(model),
            "statement_link": self.link,
            "subject": models.ForeignKey(model, on_delete=models.PROTECT),
            "aspect": models.CharField(max_length=64, choices={name: name for name in sorted(self.aspects_for(model))}),
            **(
                {
                    "link": models.ForeignKey(
                        self.link, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
                    )
                }
                if self.link
                else {}
            ),
        }

    def get_meta_options(self, model: Any) -> dict[str, Any]:
        constraints = [*Statement._meta.constraints, Statement.stance_constraint()]
        for key, aspect in sorted(self.aspects_for(model).items()):
            if not isinstance(aspect, Aspect):
                continue
            current = Q(aspect=key, superseded__isnull=True)
            for suffix, identity, condition in (
                ("key", ("asserted_by", "subject", "aspect", *aspect.members), current),
                ("applied", ("subject", "aspect", *aspect.members), current & Q(applied=True)),
            ):
                constraints.append(
                    models.UniqueConstraint(
                        fields=identity, condition=condition, name=f"%(app_label)s_%(class)s_{suffix}_{key}"
                    )
                )
            if aspect.members:
                constraints.append(
                    models.CheckConstraint(
                        condition=~Q(aspect=key) | Q(**{f"{member}__isnull": False for member in aspect.members}),
                        name=f"%(app_label)s_%(class)s_member_{key}",
                    )
                )
        constraints.append(
            models.CheckConstraint(
                condition=Q(aspect__in=tuple(sorted(self.aspects_for(model)))), name="%(app_label)s_%(class)s_aspect"
            )
        )
        return {
            "app_label": model._meta.app_label,
            # A named model takes Django's default table for that name, which no other
            # model of the app can hold; the default name keeps "<subject table>_statement".
            "db_table": (
                f"{model._meta.app_label}_{self.model_name.lower()}"
                if self.model_name
                else f"{model._meta.db_table}_statement"
            ),
            "base_manager_name": Statement._meta.base_manager_name,
            "rebac_resource_type": None,
            "constraints": constraints,
            "indexes": Statement._meta.indexes,
        }


class PairAspect(StatementRecords):
    """Declare a canonically ordered carrier with its own generated assertions."""

    def __init__(self, *, link: str | None = None) -> None:
        super().__init__(aspects={}, link=link)
        self.bases = (StatementPair,)
        self.history_manager = StatementPairManager
        self.historical_queryset = StatementPairQuerySet
        self.custom_model_name = lambda name: (
            f"{name}{''.join(part.title() for part in self.manager_name.split('_'))}Pair"
        )

    def fields_included(self, model: Any) -> list[models.Field]:
        return []

    def get_extra_fields(self, model: Any, fields: Any) -> dict[str, Any]:
        return {
            "__module__": model.__module__,
            "pair_name": self.manager_name,
            "left": models.ForeignKey(model, on_delete=models.PROTECT, related_name="+"),
            "right": models.ForeignKey(model, on_delete=models.PROTECT, related_name="+"),
            "statements": StatementRecords(aspects={self.manager_name: Aspect()}, link=self.link),
        }

    def get_meta_options(self, model: Any) -> dict[str, Any]:
        return {
            "app_label": model._meta.app_label,
            "base_manager_name": StatementPair._meta.base_manager_name,
            "rebac_resource_type": None,
            "constraints": [
                models.UniqueConstraint(fields=("left", "right"), name="%(app_label)s_%(class)s_pair"),
                models.CheckConstraint(condition=Q(left__lt=F("right")), name="%(app_label)s_%(class)s_order"),
            ],
        }
