"""Recording checklist results and the one SQL rule that assesses them.

:class:`ChecklistStatuses` is the status rule. A derived input computes the
record's content token once per record row. For each declared item it then
reads the latest structural result row; the row counts only when the reader may
read it (``checklists/result#read``), so an unreadable latest result reads
``not_checked`` and never falls back to an older one. A passed or not-applicable
result recorded against another content token, or against a record whose token
is NULL, reads ``unresolved``. Categories and the record combine their items,
and a result whose key left the checklist still counts while it needs attention.
PostgreSQL keeps each derived input unflattened (``OFFSET 0``), so the token and
each item are evaluated once.

Cells, filters, counts and :meth:`ChecklistResultManager.assess` all read that
expression; the Python projection only adds each item's recorded detail,
evidence and time, chosen by the statuses the SQL returned.

A model that keeps its checklist state (``ChecklistMixin.checklist_state_kept``)
stores the rule's answer per record (:class:`ChecklistStateManager`). Its
status, category and blocking expressions, counts and node projection then read
that state, as long as its reader may read every result of a record it may
read; under a stricter result policy they read the rule itself. Recording, the
completion test and the single-record assessment always read the rule.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from functools import cached_property, partial, reduce
from itertools import batched
from json import dumps
from operator import and_, attrgetter
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Self, cast

from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, router, transaction
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce, JSONObject, NullIf
from django.db.models.lookups import Exact, In, IsNull
from django.utils import timezone
from rebac import current_actor, generic_target, system_context
from rebac.actors import is_sudo
from rebac.conf import app_settings
from rebac.field_backing import canonical_model
from rebac.managers import RebacQuerySet
from rebac.relation_loading import relation_actor
from rebac.schema.cache import schema_operation

from angee.base.expressions import JSONArraySubquery
from angee.base.managers import AngeeManager
from angee.base.models.append_only import AppendOnlyQuerySet
from angee.base.models.identity import public_id_for
from angee.base.models.persistence import lock_subject_of
from angee.base.permissions import candidate_relationships, require_rebac_queryset
from angee.base.querysets import AngeeQuerySet
from angee.base.signals import send_bulk_update
from angee.checklists.contracts import (
    ATTENTION_STATUSES,
    MARK_CODES,
    PASSING_STATUSES,
    SWITCHED_OFF,
    SWITCHED_ON,
    Checklist,
    ChecklistFinding,
    ChecklistStatus,
    Unapplied,
)
from angee.checklists.signals import checklist_completed
from angee.provenance.evidence import EvidenceReference, readable_evidence_records, readable_records

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.db.models.sql.compiler import SQLCompiler, _AsSqlType

    from angee.checklists.models import ChecklistEvidence, ChecklistMixin, ChecklistResult, ChecklistState

logger = logging.getLogger(__name__)

NO_RESULT_DETAIL = "No check result is available."
RETIRED_LABEL = "Earlier check"
"""What a reader calls a result whose item is no longer declared; its key is not a name."""
LATEST_ORDER = ("-created_at", "-id")
"""The order whose first row per item is its result: append order, which the primary key breaks ties in."""


def _superseded() -> models.Exists:
    """Whether a result row has a later result for its record and key, in :data:`LATEST_ORDER`: it is not the latest.

    The same order as :data:`LATEST_ORDER`, spelled as a probe: a later
    ``created_at``, or the same one and a larger primary key. The later row is
    found structurally, whoever reads, so an unreadable latest result still
    hides an older readable one. One probe of the result index per row keeps a
    record's read linear in its results however a planner joins it; a ranking
    correlated to each row re-ranked the record's results once per row.
    """

    return models.Exists(_result_model()._base_manager.filter(
        parent_content_type_id=models.OuterRef("parent_content_type_id"),
        parent_object_id=models.OuterRef("parent_object_id"),
        key=models.OuterRef("key"),
    ).filter(
        models.Q(created_at__gt=models.OuterRef("created_at"))
        | models.Q(created_at=models.OuterRef("created_at"), pk__gt=models.OuterRef("pk")),
    ))


def _mixin() -> type[ChecklistMixin]:
    # Deferred: models.py imports this module for its managers, so importing the mixin here at load would cycle.
    from angee.checklists.models import ChecklistMixin

    return ChecklistMixin


def _result_model() -> type[ChecklistResult]:
    return cast("type[ChecklistResult]", apps.get_model("checklists", "ChecklistResult"))


def _evidence_model() -> type[ChecklistEvidence]:
    return cast("type[ChecklistEvidence]", apps.get_model("checklists", "ChecklistEvidence"))


def _state_model() -> type[ChecklistState]:
    return cast("type[ChecklistState]", apps.get_model("checklists", "ChecklistState"))


def _record_results(model: type[models.Model], record: str = "pk") -> models.QuerySet[Any]:
    """The results of ``model``'s record at ``record``, correlated by its content type's natural key.

    Building it reads no rows.
    """

    target = canonical_model(model) or model
    return _result_model()._base_manager.filter(
        parent_content_type__app_label=target._meta.app_label,
        parent_content_type__model=target._meta.model_name,
        parent_object_id=models.OuterRef(record),
    )


def _target_content_type(model: type[models.Model]) -> ContentType:
    """The content type a model's results key on: its topmost REBAC-typed ancestor's."""

    return ContentType.objects.get_for_model(canonical_model(model) or model)


class _ReadScope:
    """The results a reader may read, built once as an assessment's statement compiles.

    Built inside the statement's fetch, it shares the policy snapshot REBAC pins
    for it and reads no revision of its own. The whole of ``read`` is the
    library's to compile: the rule never states part of it itself, so whatever
    the library may assume about a permission it excludes still holds.
    """

    def __init__(
        self, actor: Any, *, model: type[models.Model] | None = None, record_ids: Sequence[Any] | None = None,
    ) -> None:
        self.actor = actor
        self.model = model
        self.record_ids = record_ids

    @cached_property
    def results(self) -> models.QuerySet[Any] | None:
        """The scope, ready for a subquery; ``None`` under a named system context, or with ``REBAC_ENABLED`` off.

        Either reads every result. Without an actor or system context it fails
        closed, as REBAC's ambient read does.
        """

        if self.actor is None and is_sudo():
            return None
        if not app_settings.REBAC_ENABLED:
            return None  # Nothing is enforced, so no result is hidden.
        rows = (
            require_rebac_queryset(_result_model())
            if self.actor is None
            else require_rebac_queryset(_result_model(), actor=self.actor)
        )
        if self.model is not None and self.record_ids is not None:
            return cast(AngeeQuerySet, rows).for_parents(self.model, self.record_ids).scoped_for_aggregate()
        return rows.with_action("read").scoped_for_aggregate()

    @classmethod
    def compiling(
        cls, actor: Any, *, model: type[models.Model] | None = None, record_ids: Sequence[Any] | None = None,
    ) -> _ReadScope:
        """The scope of the assessment compiling now for ``actor``, or one of its own outside an assessment."""

        scope = _compiling.get()
        if scope is not None and scope.actor == actor and (model is None or (
            scope.model == model and scope.record_ids == record_ids
        )):
            return scope
        return cls(actor, model=model, record_ids=record_ids)


recording: ContextVar[bool] = ContextVar("checklists_recording", default=False)
"""Set while the recorder appends a result: the one path a result is inserted on.

``ChecklistResult.validate_persistence`` refuses any other insert, so every
result reaches its record's stored state (:meth:`ChecklistStateManager.keep`).
"""

_compiling: ContextVar[_ReadScope | None] = ContextVar("checklists_compiling", default=None)
"""The read scope of the assessment compiling now, shared by the read gates it nests."""


class _ReadGate(models.Expression):
    """Whether the reader may read one result row: the row is in their ``read`` scope.

    Under a named system context it admits every row. Building it reads nothing:
    the gate resolves its scope as it compiles.
    """

    conditional = True

    def __init__(self, actor: Any) -> None:
        super().__init__(output_field=models.BooleanField())
        self.actor = actor

    def as_sql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        readable = _ReadScope.compiling(self.actor).results
        condition: Any = (
            models.Value(True, output_field=models.BooleanField())
            if readable is None
            else models.Exists(readable.filter(pk=models.OuterRef("pk")))
        )
        return compiler.compile(condition.resolve_expression(compiler.query))


class _LatestReadable(models.Expression):
    """A record row's latest readable result per item, with its evidence links, as one JSON array.

    Like the read gate, it resolves the reader's ``read`` scope as it compiles,
    inside the policy snapshot of the statement's fetch, so it reads no revision of
    its own. Each element carries the result's columns and its ``evidence`` links;
    :func:`_latest_from_json` turns it back into a :class:`LatestResult`.
    These links are private structural inputs: ``_assess_rows`` admits their
    source identities before any assessment leaves this owner.
    """

    output_field = models.JSONField()

    def __init__(
        self, actor: Any, record_type: tuple[str, str | None], *, record_ids: Sequence[Any],
    ) -> None:
        super().__init__()
        self.actor = actor
        self.record_type = record_type
        self.record_ids = tuple(record_ids)

    def as_sql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        model = _result_model()
        app_label, model_name = self.record_type
        record = {"parent_content_type__app_label": app_label, "parent_content_type__model": model_name}
        scope = _ReadScope.compiling(
            self.actor, model=apps.get_model(app_label, model_name), record_ids=self.record_ids,
        ).results
        readable = model._base_manager.all() if scope is None else scope
        links = (
            _evidence_model()
            ._base_manager.filter(result_id=models.OuterRef("pk"))
            .order_by("pk")
            .values(_item=JSONObject(content_type=models.F("content_type_id"), object_id=models.F("object_id")))
        )
        columns = {
            field.attname: _JSONValue(models.F(field.attname)) if isinstance(field, models.JSONField)
            else models.F(field.attname)
            for field in model._meta.concrete_fields
        }
        rows = (
            # Each item's structurally latest result, then the reader's scope: never an older readable one.
            readable.filter(~_superseded(), **record, parent_object_id=models.OuterRef("pk"))
            .order_by("pk")
            .values(_item=JSONObject(**columns, evidence=JSONArraySubquery(links)))
        )
        return compiler.compile(JSONArraySubquery(rows).resolve_expression(compiler.query))


def _latest_from_json(item: Mapping[str, Any]) -> LatestResult:
    """Load one element of :class:`_LatestReadable` as the result row it was read from.

    JSON carries a datetime as text: PostgreSQL's with its offset, SQLite's as the
    naive UTC value Django stores there.
    """

    model = _result_model()
    fields = model._meta.concrete_fields
    values = []
    for field in fields:
        value = item[field.attname]
        if value is not None:
            value = field.to_python(value)
            if isinstance(value, datetime) and settings.USE_TZ and timezone.is_naive(value):
                value = timezone.make_aware(value, UTC)
        values.append(value)
    result = model.from_db(router.db_for_read(model), [field.attname for field in fields], values)
    assert isinstance(result, model)
    return LatestResult(result=result, evidence=_references(item["evidence"]))


class _InputColumn(models.Expression):
    """One column of the assessment's own derived input, read by the expressions it nests."""

    def __init__(self, table: str, name: str, output_field: models.Field) -> None:
        super().__init__(output_field=output_field)
        self.table = table
        self.name = name

    def as_sql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        quote = connection.ops.quote_name
        return f"{quote(self.table)}.{quote(self.name)}", []

    def get_group_by_cols(self) -> list[Any]:
        return []


_INPUT = "checklist_input"
_ITEMS = "checklist_items"
_REVISION = "_checklist_revision"
_CLOSED = "_checklist_closed"

type StatusOutput = (
    Literal["status", "vector", "projection", "next_blocking", "completion"] | tuple[Literal["category"], str]
)


class ChecklistStatuses(models.Func):
    """Assess one record row's checklist for ``actor``, in one scalar subquery: the status rule.

    Built directly, it is always the rule, as the record's own assessment, the
    completion test and the stored state's assessment read it. :meth:`for_rows`
    is the one reader's entry, which reads a model's stored answer where it
    keeps one. ``actor`` ``None`` reads through REBAC's ambient scope.

    ``output`` names what it answers: ``"status"`` (the record's summary),
    ``("category", key)``, ``"next_blocking"`` (the first blocking item that has
    not passed, or ``NULL``), ``"vector"`` (summary and categories as JSON, for
    counts), ``"projection"`` (also each item's status and staleness, for the
    record projection) or ``"completion"`` (the record's content token and whether
    every declared item's latest result is stamped with it, as JSON, for a caller
    that selects the records still to check). Completion reads results alone: it
    does not wait for a selection to be applied, so an item switched on again
    counts while its ``switched_on`` mark stands
    (:meth:`ChecklistResultManager.completed` does wait).
    """

    def __init__(
        self, model: type[models.Model], *, actor: Any, output: StatusOutput, record_ids: Sequence[Any] | None = None,
        revisions: Mapping[Any, str | None] | None = None,
    ) -> None:
        if not issubclass(model, _mixin()):
            raise TypeError(f"{model._meta.label} does not compose ChecklistMixin.")
        self.checklist: Checklist = model.checklist()
        self.output = output
        self.actor = actor
        self.model = model
        self.record_ids = None if record_ids is None else tuple(record_ids)
        self.items = self.checklist.category_items(output[1]) if isinstance(output, tuple) else self.checklist.items
        self.retired = output in ("status", "vector", "projection")
        self.projection = output == "projection"
        revision = model.checklist_revision_expression() if revisions is None else models.Case(
            *(models.When(pk=pk, then=models.Value(value)) for pk, value in revisions.items()),
            default=models.Value(None), output_field=models.CharField(),
        )
        if revision is None:
            revision = models.Value("", output_field=models.CharField())
        closed = model.checklist_closed_expression()
        if closed is None:
            closed = models.Value(False, output_field=models.BooleanField())
        read = self._current if output == "completion" else self._item
        sources: list[Any] = [revision, closed, *(read(item.key) for item in self.items)]
        if self.retired:
            sources.append(self._retired_status())
        field: models.Field = (
            models.JSONField()
            if output in ("vector", "projection", "completion")
            else models.CharField(null=output == "next_blocking")
        )
        super().__init__(*sources, output_field=field)

    @classmethod
    def for_rows(
        cls, rows: models.QuerySet[Any], output: StatusOutput, *, record_ids: Sequence[Any] | None = None,
        page_revisions: bool = False,
    ) -> models.Expression:
        """Assess ``rows``' records for the reader the queryset carries: the one dispatch of every list read.

        Where :func:`_reads_state` admits the rows, ``output`` reads the stored
        state's answer, one indexed probe per row in the same vocabulary, which
        lags a change of the token until the model's refresh reaches it.
        Otherwise it reads the rule; with ``page_revisions`` the page's tokens
        are read first, once, in a statement of their own. ``"completion"``
        always reads the rule: it is the test at the current token that gates
        decide on, results alone, which does not wait for an unapplied selection.
        """

        if output != "completion" and _reads_state(rows):
            return _stored_statuses(rows.model, output)
        revisions = None
        if page_revisions:
            revision = rows.model.checklist_revision_expression()
            if revision is None:
                revision = models.Value("", output_field=models.CharField())
            page = rows.order_by().annotate(_checklist_page_revision=revision)
            revisions = dict(page.values_list("pk", "_checklist_page_revision"))
        return cls(rows.model, actor=relation_actor(rows), output=output, record_ids=record_ids, revisions=revisions)

    def _results(self, record: str = "pk") -> Any:
        """The record's results, correlated by its content type's natural key so building reads no rows."""

        return _record_results(self.model, record)

    def _shown(self) -> models.Q:
        """A result row the reader may read."""

        return models.Q(_ReadGate(self.actor))

    def _fresh(self) -> models.Q:
        """Recorded against the record's current token, or kept as recorded on a closed record.

        A NULL token is never current.
        """

        token = _InputColumn(_INPUT, _REVISION, models.CharField())
        current = models.Q(Exact(models.F("revision"), token)) & models.Q(IsNull(token, False))
        return current | models.Q(_InputColumn(_INPUT, _CLOSED, models.BooleanField()))

    def _value(self, status: models.Expression | models.F, stale: bool) -> models.Expression | models.F:
        if not self.projection:
            return status
        return JSONObject(status=status, stale=models.Value(stale, output_field=models.BooleanField()))

    def _item(self, key: str) -> models.Expression:
        """One item's status (and, for the projection, its staleness) from its latest row, in one subquery."""

        not_checked = self._value(models.Value(ChecklistStatus.NOT_CHECKED), False)
        output: models.Field = models.JSONField() if self.projection else models.CharField()
        item = models.Case(
            models.When(~self._shown(), then=not_checked),
            models.When(
                models.Q(status__in=PASSING_STATUSES) & ~self._fresh(),
                then=self._value(models.Value(ChecklistStatus.UNRESOLVED), True),
            ),
            models.When(~self._fresh(), then=self._value(models.F("status"), True)),
            default=self._value(models.F("status"), False),
            output_field=output,
        )
        return Coalesce(self._latest_item(key, item), not_checked, output_field=output)

    def _latest_item(self, key: str, value: models.Expression, *, record: str = "pk") -> models.Subquery:
        latest = self._results(record).filter(key=key).annotate(_item=value).order_by(*LATEST_ORDER)
        return models.Subquery(latest.values("_item")[:1])

    def _current(self, key: str, *, record: str = "pk") -> models.Expression:
        """Whether the item's latest row is readable and stamped with the record's current token."""

        current = models.Case(
            models.When(self._shown() & self._fresh(), then=models.Value(True)),
            default=models.Value(False),
            output_field=models.BooleanField(),
        )
        latest = self._latest_item(key, current, record=record)
        return Coalesce(latest, models.Value(False), output_field=models.BooleanField())

    def _retired_status(self) -> models.Subquery:
        """The strongest attention status among the readable latest results of retired keys."""

        strength = models.Case(
            *(models.When(status=status, then=models.Value(rank)) for rank, status in enumerate(ATTENTION_STATUSES)),
            output_field=models.IntegerField(),
        )
        alerting = (
            self._results()
            .exclude(key__in=self.checklist.keys)
            .filter(~_superseded(), self._shown(), status__in=ATTENTION_STATUSES)
            .annotate(_strength=strength)
            .order_by("_strength")
        )
        for key, replacements in sorted(self.checklist.supersessions.items()):
            if replacements:
                complete = reduce(
                    and_, (models.Q(self._current(item, record="parent_object_id")) for item in replacements)
                )
                alerting = alerting.exclude(models.Q(key=key) & complete)
        return models.Subquery(alerting.values("status")[:1], output_field=models.CharField(null=True))

    def _columns(self) -> tuple[list[models.Expression], _InputColumn | None, list[models.Expression]]:
        """Each item's status and staleness as the combining expressions read them, and the retired status."""

        statuses: list[models.Expression] = []
        stale: list[models.Expression] = []
        for index in range(len(self.items)):
            if self.projection:
                column = _InputColumn(_ITEMS, f"i{index}", models.JSONField())
                statuses.append(KeyTextTransform("status", column))
                stale.append(KeyTransform("stale", column))
            else:
                statuses.append(_InputColumn(_ITEMS, f"i{index}", models.CharField()))
        retired = _InputColumn(_ITEMS, "r", models.CharField(null=True)) if self.retired else None
        return statuses, retired, stale

    def _summary(self, items: Sequence[models.Expression], retired: _InputColumn | None) -> models.Expression:
        conditions = []
        for attention in ATTENTION_STATUSES:
            condition = models.Q(Exact(retired, models.Value(attention))) if retired is not None else models.Q()
            for item in items:
                condition |= models.Q(Exact(item, models.Value(attention)))
            if condition:
                conditions.append(models.When(condition, then=models.Value(attention)))
        if not items:
            return models.Case(
                *conditions,
                default=models.Value(ChecklistStatus.NOT_CHECKED),
                output_field=models.CharField(),
            )
        unchecked = [models.Q(Exact(item, models.Value(ChecklistStatus.NOT_CHECKED))) for item in items]
        all_unchecked = unchecked[0]
        none_unchecked = ~unchecked[0]
        for condition in unchecked[1:]:
            all_unchecked &= condition
            none_unchecked &= ~condition
        return models.Case(
            *conditions,
            models.When(all_unchecked, then=models.Value(ChecklistStatus.NOT_CHECKED)),
            models.When(none_unchecked, then=models.Value(ChecklistStatus.PASSED)),
            default=models.Value(ChecklistStatus.UNRESOLVED),
            output_field=models.CharField(),
        )

    @staticmethod
    def _category(items: Sequence[models.Expression]) -> models.Expression:
        if not items:
            return models.Value(ChecklistStatus.NOT_APPLICABLE, output_field=models.CharField())
        conditions = []
        for value in (*ATTENTION_STATUSES, ChecklistStatus.NOT_CHECKED):
            condition = models.Q(Exact(items[0], models.Value(value)))
            for item in items[1:]:
                condition |= models.Q(Exact(item, models.Value(value)))
            conditions.append(models.When(condition, then=models.Value(value)))
        all_not_applicable = models.Q(Exact(items[0], models.Value(ChecklistStatus.NOT_APPLICABLE)))
        for item in items[1:]:
            all_not_applicable &= models.Q(Exact(item, models.Value(ChecklistStatus.NOT_APPLICABLE)))
        return models.Case(
            *conditions,
            models.When(all_not_applicable, then=models.Value(ChecklistStatus.NOT_APPLICABLE)),
            default=models.Value(ChecklistStatus.PASSED),
            output_field=models.CharField(),
        )

    def _categories(self, items: Sequence[models.Expression]) -> dict[str, models.Expression]:
        by_key = dict(zip((item.key for item in self.items), items, strict=True))
        return {
            category.key: self._category([by_key[item.key] for item in self.checklist.category_items(category.key)])
            for category in self.checklist.categories
        }

    def _completion(self) -> models.Expression:
        """The record's token and whether no declared item lacks a result stamped with it."""

        complete: models.Expression = models.Value(True, output_field=models.BooleanField())
        if self.items:
            columns = (_InputColumn(_ITEMS, f"i{index}", models.BooleanField()) for index in range(len(self.items)))
            complete = models.Case(
                models.When(reduce(and_, map(models.Q, columns)), then=models.Value(True)),
                default=models.Value(False),
                output_field=models.BooleanField(),
            )
        return JSONObject(revision=_InputColumn(_ITEMS, _REVISION, models.CharField(null=True)), complete=complete)

    def _output(self) -> models.Expression:
        if self.output == "completion":
            return self._completion()
        items, retired, stale = self._columns()
        if isinstance(self.output, tuple):
            return self._category(items)
        if self.output == "next_blocking":
            return models.Case(
                *(
                    models.When(~models.Q(In(column, PASSING_STATUSES)), then=models.Value(item.key))
                    for item, column in zip(self.items, items, strict=True)
                    if item.blocking
                ),
                default=models.Value(None),
                output_field=models.CharField(null=True),
            )
        summary = self._summary(items, retired)
        if self.output == "status":
            return summary
        fields: dict[str, Any] = {"status": summary}
        if self.output == "projection":
            fields["closed"] = _InputColumn(_ITEMS, _CLOSED, models.BooleanField())
            fields["revision"] = _InputColumn(_ITEMS, _REVISION, models.CharField(null=True))
        if categories := self._categories(items):
            fields["categories"] = JSONObject(**categories)
        if self.output == "projection" and self.items:
            fields["items"] = JSONObject(**{item.key: column for item, column in zip(self.items, items, strict=True)})
            fields["stale"] = JSONObject(**{item.key: column for item, column in zip(self.items, stale, strict=True)})
        return JSONObject(**fields)

    def as_sql(
        self,
        compiler: SQLCompiler,
        connection: BaseDatabaseWrapper,
        function: str | None = None,
        template: str | None = None,
        arg_joiner: str | None = None,
        **extra_context: Any,
    ) -> _AsSqlType:
        token = _compiling.set(_ReadScope.compiling(
            self.actor, model=canonical_model(self.model) or self.model, record_ids=self.record_ids,
        ))
        try:
            return self._compiled(compiler, connection)
        finally:
            _compiling.reset(token)

    def _compiled(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        quote = connection.ops.quote_name
        revision, closed, *sources = self.get_source_expressions()
        revision_sql, revision_params = compiler.compile(revision)
        closed_sql, closed_params = compiler.compile(closed)
        names = [f"i{index}" for index in range(len(self.items))]
        if self.retired:
            names.append("r")
        compiled = [compiler.compile(source) for source in sources]
        output_sql, output_params = compiler.compile(self._output().resolve_expression(compiler.query))
        # PostgreSQL otherwise flattens each derived input into its readers and
        # repeats the record's token and every item read per reference.
        keep = " OFFSET 0" if connection.vendor == "postgresql" else ""
        columns = ", ".join(f"{sql} AS {quote(name)}" for (sql, _params), name in zip(compiled, names, strict=True))
        if self.output in ("completion", "projection"):
            # The caller compares the token it reads here, so it is never computed a second time.
            columns = ", ".join(filter(None, (columns, f"{quote(_INPUT)}.{quote(_REVISION)}")))
        if self.output == "projection":
            columns = ", ".join(filter(None, (columns, f"{quote(_INPUT)}.{quote(_CLOSED)}")))
        sql = (
            f"(SELECT {output_sql} FROM (SELECT {columns or 'NULL AS ' + quote('_')} FROM "
            f"(SELECT {revision_sql} AS {quote(_REVISION)}, {closed_sql} AS {quote(_CLOSED)}{keep}) "
            f"AS {quote(_INPUT)}{keep}) AS {quote(_ITEMS)})"
        )
        params = (
            *output_params, *(param for _sql, params in compiled for param in params), *revision_params, *closed_params,
        )
        return sql, params


@dataclass(frozen=True)
class LatestResult:
    """A record's latest readable result for one item, with the records that produced it.

    Source references accompany the result; displaying each source's label
    still requires that source's own read permission.
    """

    result: ChecklistResult
    evidence: tuple[EvidenceReference, ...]


@dataclass(frozen=True)
class ChecklistItemAssessment:
    """One item's assessed status with its latest readable result and that result's evidence."""

    key: str
    label: str
    category: str | None
    blocking: bool
    status: str
    detail: str
    stale: bool
    result: ChecklistResult | None = None
    evidence: tuple[EvidenceReference, ...] = ()

    @property
    def recorded_at(self) -> datetime | None:
        return self.result.created_at if self.result is not None else None

    @property
    def codes(self) -> tuple[str, ...]:
        """The latest readable result's codes, as recorded: with ``stale``, they describe the earlier content."""
        return tuple(self.result.codes) if self.result is not None else ()


@dataclass(frozen=True)
class ChecklistGroupAssessment:
    """One category's assessed status over its items."""

    key: str
    label: str
    status: str
    detail: str
    item_keys: tuple[str, ...]


@dataclass(frozen=True)
class ChecklistAssessment:
    """A record's checklist as its reader sees it: summary, categories and items.

    ``complete`` means every declared item has a readable result, a mark
    included: it does not wait for a selection to be applied
    (:meth:`ChecklistResultManager.completed` does); ``stale`` that a readable
    current result predates the record's content. ``closed``
    that the record's checklist is closed: its results are read as recorded.
    Items list the declared items in order, then retired keys whose result
    needs attention.
    """

    status: str
    detail: str
    complete: bool
    stale: bool
    groups: tuple[ChecklistGroupAssessment, ...]
    items: tuple[ChecklistItemAssessment, ...]
    closed: bool = False
    revision: str | None = None
    cited_records: Mapping[tuple[str, str], models.Model] = dataclass_field(
        default_factory=dict, compare=False, repr=False,
    )
    """Already admitted sources for this assessment's labels, never a cross-read permission cache."""

    @property
    def recorded_at(self) -> datetime | None:
        times = [item.recorded_at for item in self.items if item.recorded_at is not None]
        return max(times) if times else None

    @property
    def blocking_unmet(self) -> tuple[ChecklistItemAssessment, ...]:
        """The blocking items that have not passed, in declaration order."""

        return tuple(item for item in self.items if item.blocking and item.status not in PASSING_STATUSES)


def _detail(items: Sequence[ChecklistItemAssessment], status: str) -> str:
    """Describe a summary or a category by its status and its items' recorded details."""

    if status == ChecklistStatus.NOT_CHECKED:
        return "One or more check results are unavailable." if items else NO_RESULT_DETAIL
    if status in ATTENTION_STATUSES:
        return next(
            (item.detail for item in items if item.status == status),
            "The complete current checklist has not been recorded.",
        )
    if status == ChecklistStatus.NOT_APPLICABLE:
        return "No applicable checks."
    applicable = sum(item.status != ChecklistStatus.NOT_APPLICABLE for item in items)
    return f"{applicable} applicable check{'s' if applicable != 1 else ''} passed."


def _item_detail(status: str, result: ChecklistResult | None) -> str:
    if result is None:
        return NO_RESULT_DETAIL
    if status != result.status and result.status in PASSING_STATUSES:
        return f"The record changed since this check. Before the change: {result.detail}"
    return str(result.detail)


def assessment(
    checklist: Checklist, statuses: Mapping[str, Any], latest: Iterable[LatestResult]
) -> ChecklistAssessment:
    """Build a record's assessment from its SQL statuses and its latest readable results."""

    by_key = {entry.result.key: entry for entry in latest}
    item_statuses = statuses.get("items") or {}
    stale = statuses.get("stale") or {}
    items: list[ChecklistItemAssessment] = []
    for item in checklist.items:
        status = str(item_statuses.get(item.key, ChecklistStatus.NOT_CHECKED))
        shown = by_key.get(item.key) if status != ChecklistStatus.NOT_CHECKED else None
        items.append(
            ChecklistItemAssessment(
                key=item.key,
                label=item.label,
                category=item.category,
                blocking=item.blocking,
                status=status,
                detail=_item_detail(status, shown.result if shown else None),
                stale=bool(stale.get(item.key)),
                result=shown.result if shown else None,
                evidence=shown.evidence if shown else (),
            )
        )
    items.extend(
        ChecklistItemAssessment(
            key=key,
            label=RETIRED_LABEL,
            category=None,
            blocking=False,
            status=str(entry.result.status),
            detail=str(entry.result.detail),
            stale=False,
            result=entry.result,
            evidence=entry.evidence,
        )
        for key, entry in sorted(by_key.items())
        if checklist.item(key) is None and entry.result.status in ATTENTION_STATUSES
        and not (
            (replacements := checklist.supersessions.get(key))
            and all(item_statuses.get(item, ChecklistStatus.NOT_CHECKED) != ChecklistStatus.NOT_CHECKED
                    and not stale.get(item) for item in replacements)
        )
    )
    categories = statuses.get("categories") or {}
    groups = tuple(
        ChecklistGroupAssessment(
            key=category.key,
            label=category.label,
            status=(group := str(categories.get(category.key, ChecklistStatus.NOT_APPLICABLE))),
            detail=_detail(members := [item for item in items if item.category == category.key], group),
            item_keys=tuple(item.key for item in members),
        )
        for category in checklist.categories
    )
    summary = str(statuses.get("status") or ChecklistStatus.NOT_CHECKED)
    declared = items[: len(checklist.items)]
    return ChecklistAssessment(
        status=summary,
        detail=_detail(items, summary),
        complete=all(item.status != ChecklistStatus.NOT_CHECKED for item in declared),
        stale=any(item.stale for item in declared),
        groups=groups,
        items=tuple(items),
        closed=bool(statuses.get("closed")),
        revision=statuses.get("revision"),
    )


@schema_operation
def _reads_state(rows: models.QuerySet[Any]) -> bool:
    """Whether ``rows``' reader sees the stored state: their model keeps it and their reader reads every result.

    The state is the rule's answer for a reader who may read every result.
    ``REBAC_ENABLED`` off reads every result, and so does a named system context
    the rows read under. Otherwise the rows must be read-scoped, a REBAC queryset
    whose scope admits each row for the same reader the rule would scope the
    results for, and the result's ``read`` must provably be its record's
    (the bounded parent proof): then every row it reads shows its state. Unscoped
    rows read under a reader, a stricter authored or overridden result policy, and
    no reader at all read the rule. The proof's reads of the effective schema
    share one snapshot, and the snapshot of the operation that asks, where there
    is one.
    """

    model = rows.model
    if not issubclass(model, _mixin()) or not model.checklist_state_kept or model._meta.proxy:
        return False
    if not app_settings.REBAC_ENABLED:
        return True
    pinned = relation_actor(rows)
    if pinned is None and is_sudo():
        return True
    if not isinstance(rows, RebacQuerySet):
        return False
    reader, unscoped = rows.effective_actor(strict=False)
    if unscoped or reader is None or (pinned is not None and pinned != reader):
        return False
    result = _result_model()
    return result.uses_parent_permission("read", bounded=True) and result.bounded_parent_permission_matches(
        canonical_model(model) or model, "read",
    )


def _states(model: type[models.Model], record: str = "pk") -> models.QuerySet[Any]:
    """``model``'s stored states of the record at ``record``, correlated by natural keys so building reads no rows."""

    target = canonical_model(model) or model
    return _state_model()._base_manager.filter(
        parent_content_type__app_label=target._meta.app_label,
        parent_content_type__model=target._meta.model_name,
        parent_object_id=models.OuterRef(record),
        checklist_type__app_label=model._meta.app_label,
        checklist_type__model=model._meta.model_name,
    )


class _JSONValue(models.Func):
    """A stored JSON column nested in a JSON object: SQLite reads its text as JSON only through ``json()``."""

    template = "%(expressions)s"
    output_field = models.JSONField()

    def as_sqlite(
        self, compiler: SQLCompiler, connection: BaseDatabaseWrapper, **extra_context: Any,
    ) -> _AsSqlType:
        return super().as_sql(compiler, connection, template="json(%(expressions)s)", **extra_context)


def _stored_statuses(model: type[models.Model], output: StatusOutput) -> models.Expression:
    """The stored state's answer for ``output``, in the rule's vocabulary: one indexed probe per record row.

    A record with no state, which has no results, reads the rule's answer for no
    results (:func:`_unrecorded_state`).
    """

    unrecorded = _unrecorded_state(cast("type[ChecklistMixin]", model).checklist())
    field: models.Field
    value: Any
    if isinstance(output, tuple):
        value, default, field = KeyTextTransform(output[1], "categories"), unrecorded["categories"][output[1]], (
            models.CharField()
        )
    elif output == "status":
        value, default, field = models.F("status"), unrecorded["status"], models.CharField()
    elif output == "next_blocking":
        # One probe: an empty string is a state with nothing blocked, NULL a record with no state.
        probe = _states(model).annotate(_value=Coalesce("next_blocking", models.Value(""))).values("_value")[:1]
        return NullIf(
            Coalesce(models.Subquery(probe), models.Value(unrecorded["next_blocking"] or "")),
            models.Value(""), output_field=models.CharField(null=True),
        )
    elif output in ("vector", "projection"):
        names = ("status", "categories") if output == "vector" else STATE_PROJECTION
        value = JSONObject(**{
            name: _JSONValue(models.F(name)) if name in ("categories", "items", "stale") else models.F(name)
            for name in names
        })
        default, field = {name: unrecorded[name] for name in names}, models.JSONField()
    else:
        raise ValueError(f"The stored state has no {output!r} answer: completion is read at the current token.")
    probe = _states(model).annotate(_value=value).values("_value")[:1]
    return Coalesce(
        models.Subquery(probe, output_field=field), models.Value(default, output_field=field), output_field=field,
    )


STATE_PROJECTION = ("status", "categories", "items", "stale", "closed", "revision")
"""The stored state's columns a record's assessment reads, in the shape of the rule's projection."""


def _unrecorded(checklist: Checklist) -> dict[str, Any]:
    """The rule's projection of a record with no results: every item not checked, and a category not applicable
    only when it has no items."""

    return {
        "status": ChecklistStatus.NOT_CHECKED.value,
        "categories": {
            category.key: (ChecklistStatus.NOT_CHECKED if checklist.category_items(category.key)
                           else ChecklistStatus.NOT_APPLICABLE).value
            for category in checklist.categories
        },
        "items": dict.fromkeys(checklist.keys, ChecklistStatus.NOT_CHECKED.value),
        "stale": {},
        "closed": False,
        "revision": None,
    }


def _unrecorded_state(checklist: Checklist) -> dict[str, Any]:
    """The stored columns of a record with no results: every default a stored read falls back to."""

    return _state_fields(checklist, _unrecorded(checklist))


def _state_fields(
    checklist: Checklist, statuses: Mapping[str, Any], *, marks: Mapping[str, list[str]] | None = None,
    unapplied: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The stored columns of one record's projection by the rule, with completion and the first unmet block.

    Completion is :class:`ChecklistAssessment`'s own reading of a current
    evaluation, ``complete and not stale``, and needs nothing ``unapplied``;
    the first unmet block is its ``blocking_unmet``. ``marks`` are the marks
    the record's selection called for when it was assessed.
    """

    assessed = assessment(checklist, statuses, ())
    unmet = assessed.blocking_unmet
    return {
        "digest": checklist.digest,
        "revision": statuses.get("revision"),
        "closed": bool(statuses.get("closed")),
        "status": assessed.status,
        "next_blocking": unmet[0].key if unmet else None,
        "complete": assessed.complete and not assessed.stale and not unapplied,
        "categories": dict(statuses.get("categories") or {}),
        "items": dict(statuses.get("items") or {}),
        "stale": {key: bool(value) for key, value in (statuses.get("stale") or {}).items()},
        "marks": dict(marks or {}),
        "unapplied": dict(unapplied or {}),
    }


def _selects(model: type[ChecklistMixin]) -> bool:
    """Whether ``model`` declares a selection (:meth:`ChecklistMixin.checklist_selection_expression`)."""

    return model.checklist_selection_expression() is not None


def _unapplied(
    checklist: Checklist, marks: Mapping[str, list[str]], latest: Mapping[str, ChecklistResult], token: str | None,
    *, selects: bool,
) -> dict[str, str]:
    """The items whose latest result does not follow the selection's ``marks`` at ``token``, and what each needs.

    ``"off"``: switched off, and its latest result is not its mark at the
    token, with its codes. ``"on"``: switched on, and its latest result is
    still its ``switched_off`` mark, so :meth:`ChecklistResultManager.select`
    restores its result or records ``switched_on``. ``"check"``: switched on,
    and its ``switched_on`` mark stands, so only its check settles it, in a run.
    ``select`` records ``"off"`` and ``"on"`` whatever runs are open; a run is
    started for ``"check"`` once none is open at the token. A
    record without a token checks nothing, so it applies nothing, and neither
    does a model that declares no selection (``selects``, :func:`_selects`):
    marks a dropped selection left are its check-logic version's to retire
    (:meth:`ChecklistStateManager.rebuild` names them). Every reader of the
    selection's state, the recorder, the announcement and the stored state,
    asks this one function.
    """

    if not token or not selects:
        return {}
    unapplied: dict[str, str] = {}
    for key in checklist.keys:
        result = latest.get(key)
        if key in marks:
            if result is None or (result.revision, list(result.codes)) != (token, marks[key]):
                unapplied[key] = Unapplied.OFF
        elif result is not None and result.is_mark:
            unapplied[key] = Unapplied.CHECK if result.codes[0] == SWITCHED_ON else Unapplied.ON
    return unapplied


class ChecklistResultQuerySet[ResultT: ChecklistResult](AppendOnlyQuerySet[ResultT], AngeeQuerySet[ResultT]):
    """Results are recorded once, through :meth:`ChecklistResultManager.record`."""

    def for_record(self, record: models.Model) -> Self:
        """Return the results on one record, keyed by its canonical generic target."""

        return self.filter(**generic_target(record).lookups(self.model, "parent"))


_ChecklistResultManagerBase = AngeeManager.from_queryset(ChecklistResultQuerySet)


SELECTION_REASON = "checklists.select"
"""The audited reason of every result the selection records: its marks and the results it restores."""


class _RecordInputs(NamedTuple):
    """What one statement read of a record: its content token, the marks its selection calls for, its closed state."""

    revision: str | None
    marks: dict[str, list[str]]
    closed: bool


class StaleChecklistRevision(ValidationError):
    """The evaluated checklist inputs are no longer current."""


class StaleChecklistSelection(StaleChecklistRevision):
    """The record's selection changed since its batch was evaluated: the batch is not of the items it switches on."""


class SwitchedOffChecklistItem(ValidationError):
    """The record's selection switches the item off: it takes its mark, never a finding."""


class ChecklistResultManager[ResultT: ChecklistResult](_ChecklistResultManagerBase[ResultT]):
    """Records results and reads them through the one status rule."""

    def record(
        self,
        record: ChecklistMixin,
        key: str,
        status: str,
        detail: str = "",
        *,
        evidence: Iterable[models.Model] = (),
        revision: str | None = None,
        codes: Iterable[str] = (),
    ) -> ResultT:
        """Record one result for item ``key`` on ``record`` under the ambient actor.

        The key must be declared by the record's checklist, and ``status`` must be
        an outcome of :class:`~angee.checklists.contracts.ChecklistStatus`: ``not_checked``
        is the absence of a result, never one. Each of ``codes`` must be declared
        for the item (:meth:`Checklist.item_codes`), and none is a mark's. Each
        evidence record must have a canonical identity and be readable by the
        recording actor; actorless recording requires a named system context. The
        result's own ``create`` gate requires the record type's declared write.

        With ``revision``, the token the caller read its facts at, the recorder locks
        the record through its lock owner, compares the canonical token and appends, as
        :meth:`record_batch` does for a whole checklist; a changed token raises
        :class:`StaleChecklistRevision` and records nothing. Without it the record's
        current token is read here and stored, so the caller holds the record's row
        lock from the reads its check made until this call; otherwise a concurrent
        edit could be stamped as checked content.

        An item the record's selection switches off, read with the token, takes
        only its mark (:meth:`select`): its finding raises
        :class:`SwitchedOffChecklistItem` and records nothing.
        """

        finding = ChecklistFinding(key, status, detail, evidence, tuple(codes))
        checklist = self._checklist(record)
        with transaction.atomic():
            # Everything that only reads comes before the record's lock, which may be wider than the record.
            self._require_policy(record, "create", (finding,))
            links = self._admitted_evidence(record, checklist, finding)
            if revision is not None or checklist_completed.has_listeners(type(record)):
                lock_subject_of(record)
            token, marks, _closed = self._inputs(record)
            if revision is not None and revision != token:
                raise StaleChecklistRevision("The evaluated checklist revision is no longer current.")
            if key in marks:
                raise SwitchedOffChecklistItem({"key": f"The record's selection switches item {key!r} off."})
            result = self._append(record, finding, token or "", links)
            _state_model().objects.keep(record, revision=token)
            self._announce_completion(record, checklist, token, marks)
            return result

    def announce_completion(self, record: ChecklistMixin) -> bool:
        """Send ``checklist_completed`` after commit when the record's checklist is complete and current.

        The test is :meth:`completed`'s. It is a fact of the record, not of a
        reader, so it reads results under no actor. Every recording makes it
        once it holds the record's row lock, so two recordings that commit
        together cannot each miss the other's result. A caller may repeat it for
        a record whose announcement might have been lost; it takes the same
        lock, so it never announces a token an uncommitted edit is leaving, and
        receivers are idempotent by content. Returns whether the signal was
        scheduled; with no receiver for the record's model it reads nothing.
        """

        checklist = self._checklist(record)
        if not checklist_completed.has_listeners(type(record)):
            return False
        with transaction.atomic():
            lock_subject_of(record)
            inputs = self._inputs(record)
            return self._announce_completion(record, checklist, inputs.revision, inputs.marks)

    def completed(self, record: ChecklistMixin) -> bool:
        """Whether every declared item's latest result is at the record's token, and follows its selection.

        The announcement's test (:meth:`announce_completion`), for a gate that
        waits for a selection to be applied: an item switched on again counts
        once its check records, not while its ``switched_on`` mark stands. The
        status rule, :func:`checklist_completion` and
        :attr:`ChecklistAssessment.complete` do not wait for it: gates that read
        them pass meanwhile. Read structurally, under no reader's scope. A caller
        that decides a write on it calls it under the record's lock
        (``lock_subject_of``), as the announcement does, so no recording or edit
        commits between the test and the write.
        """

        checklist = self._checklist(record)
        inputs = self._inputs(record)
        return self._completed(record, checklist, inputs.revision, inputs.marks)

    def latest_results(self, record: ChecklistMixin) -> dict[str, ResultT]:
        """Return each declared item's latest result, whoever could read it.

        The structural fact the status rule starts from, for the owner's own
        completion test and for system callers that decide what to evaluate. It
        applies no reader's scope, so its rows are never handed to a reader.
        """

        checklist = self._checklist(record)
        latest = self.model._base_manager.filter(
            **generic_target(record).lookups(self.model, "parent"),
            key__in=checklist.keys,
        ).first_per_group("key", order_by=LATEST_ORDER, limit=1)
        return {result.key: result for result in latest}

    def switched_off_items(self, record: ChecklistMixin) -> dict[str, list[str]]:
        """Return the items ``record``'s selection switches off now, each with its mark's codes.

        :meth:`ChecklistMixin.checklist_marks` of the selection read now; empty,
        without a read, for a model that declares no selection.
        """

        self._checklist(record)
        return self._inputs(record, token=False).marks

    def unapplied(self, record: ChecklistMixin, *, revision: str) -> tuple[dict[str, list[str]], dict[str, str]]:
        """Return the marks ``record``'s selection calls for, and the items :meth:`select` has to record.

        Read now, without the record's lock, for a caller deciding whether
        :meth:`select` has anything to do; ``select`` reads both again under
        the lock. An item whose ``switched_on`` mark stands (``"check"``) is left
        out: only its check settles it, so ``select`` would record nothing and
        need not take the lock. Read as the system, as configuration and
        results' structure.
        """

        checklist = self._checklist(record)
        marks = self._inputs(record, token=False).marks
        unapplied = _unapplied(checklist, marks, self.latest_results(record), revision, selects=_selects(type(record)))
        return marks, {key: side for key, side in unapplied.items() if side != Unapplied.CHECK}

    def select(self, record: ChecklistMixin, *, revision: str) -> dict[str, list[str]]:
        """Bring ``record``'s results at ``revision`` to its selection; return the marks it calls for.

        ``revision`` is the record's token as its caller read it. Under the
        record's lock its token, closed state and selection are read again, in
        one statement: a record that moved since, or whose checklist is closed,
        is left as it is, and the next refresh applies its selection. Otherwise
        each item whose latest result does not follow the selection gets one
        result:

        - switched off and not marked at the token with the marks' codes: its
          mark, ``not_applicable`` with ``switched_off`` and the rule's codes,
          and the first of their meanings as its detail;
        - switched on with a mark as its latest result: its latest other result
          at the token restored, when that result is settled, as a copy that
          keeps its evidence and names its original in ``restored_from``;
          else the mark ``switched_on``, still ``not_applicable``, which
          waits for the item's check. An unresolved result is not restored:
          what settles it, a question say, ended when the item was switched off.

        The selection is the record's configuration, not a check's finding: the
        checklist owner records it as the named system context
        ``checklists.select``, and evaluates nothing. Its stored state is kept
        and completion announced in the same transaction. A model that declares
        no selection is left as it is.
        """

        checklist = self._checklist(record)
        if not _selects(type(record)):
            return {}
        with transaction.atomic():
            lock_subject_of(record)
            inputs = self._inputs(record, closed=True)
            if inputs.revision != revision or inputs.closed:
                return inputs.marks
            if self._apply_selection(record, checklist, revision, inputs.marks):
                _state_model().objects.keep(record, revision=revision)
                self._announce_completion(record, checklist, revision, inputs.marks)
        return inputs.marks

    def _apply_selection(
        self, record: ChecklistMixin, checklist: Checklist, token: str, marks: Mapping[str, list[str]],
    ) -> bool:
        """Append the one result each item needs to follow ``marks`` at ``token``; return whether any was.

        Every result is the selection's, written and audited as ``checklists.select``.
        """

        latest = self.latest_results(record)
        results = self.model._base_manager.filter(**generic_target(record).lookups(self.model, "parent"))
        appended = False
        with system_context(reason=SELECTION_REASON):
            for key, side in _unapplied(checklist, marks, latest, token, selects=_selects(type(record))).items():
                if side == Unapplied.CHECK:
                    # Its switched_on mark stands: only its check settles it.
                    continue
                if side == Unapplied.OFF:
                    detail = next(
                        (meaning for code in marks[key][1:] if (meaning := checklist.code_meaning(key, code))),
                        checklist.code_meaning(key, SWITCHED_OFF),
                    )
                    self._append(record, ChecklistFinding(
                        key, ChecklistStatus.NOT_APPLICABLE, detail, codes=tuple(marks[key]),
                    ), token, (), reason=SELECTION_REASON)
                    appended = True
                    continue
                earlier = results.filter(key=key, revision=token).exclude(
                    # A result with no codes has no first code: SQL's NULL, which the exclusion must keep.
                    codes__0__isnull=False, codes__0__in=list(MARK_CODES),
                ).order_by(*LATEST_ORDER).first()
                if earlier is not None and earlier.status != ChecklistStatus.UNRESOLVED:
                    self._restore(record, earlier, token)
                else:
                    self._append(record, ChecklistFinding(
                        key, ChecklistStatus.NOT_APPLICABLE, checklist.code_meaning(key, SWITCHED_ON),
                        codes=(SWITCHED_ON,),
                    ), token, (), reason=SELECTION_REASON)
                appended = True
        return appended

    def _restore(self, record: ChecklistMixin, earlier: ResultT, token: str) -> ResultT:
        """Append ``earlier`` again at ``token``, with copies of its evidence links.

        ``restored_from`` names the check's own result: ``earlier``, or the
        original ``earlier`` itself names when it was restored too.
        """

        restored = self._append(record, ChecklistFinding(
            earlier.key, earlier.status, earlier.detail, codes=tuple(earlier.codes),
        ), token, (), restored_from_id=earlier.restored_from_id or earlier.pk, reason=SELECTION_REASON)
        evidence_model = _evidence_model()
        links = evidence_model._base_manager.filter(result=earlier).order_by("pk")
        with system_context(reason=SELECTION_REASON):
            evidence_model.objects.bulk_create([
                evidence_model(result=restored, content_type_id=content_type_id, object_id=object_id)
                for content_type_id, object_id in links.values_list("content_type_id", "object_id")
            ])
        return restored

    def _completed(
        self, record: ChecklistMixin, checklist: Checklist, token: str | None, marks: Mapping[str, list[str]],
    ) -> bool:
        latest = self.latest_results(record)
        return bool(token) and not any(
            key not in latest or latest[key].revision != token for key in checklist.keys
        ) and not _unapplied(checklist, marks, latest, token, selects=_selects(type(record)))

    def _announce_completion(
        self, record: ChecklistMixin, checklist: Checklist, token: str | None, marks: Mapping[str, list[str]],
    ) -> bool:
        model = type(record)
        if not token or not checklist.keys or not checklist_completed.has_listeners(model):
            return False
        if not self._completed(record, checklist, token, marks):
            return False
        transaction.on_commit(
            partial(
                checklist_completed.send_robust, sender=model,
                model_label=model._meta.label, object_id=record.pk, revision=token,
            ),
            robust=True,
        )
        return True

    @staticmethod
    def _checklist(record: ChecklistMixin) -> Checklist:
        if not isinstance(record, _mixin()):
            raise TypeError(f"{type(record)._meta.label} does not compose ChecklistMixin.")
        return type(record).checklist()

    def can_record(self, record: ChecklistMixin) -> bool:
        """Whether the ambient actor may read ``record``'s content token and record results on it.

        The gates of :meth:`revision` and :meth:`record`, asked without doing
        either: for a caller that would otherwise learn it by being refused, once
        for every item. A named system context may; no actor may not.
        """

        self._checklist(record)
        return self._allows(record, 'read') and self._allows(record, "create")

    def _require_policy(
        self, record: ChecklistMixin, action: str, findings: tuple[ChecklistFinding, ...] = (),
    ) -> None:
        if not self._allows(record, action, findings):
            raise PermissionDenied("The actor cannot access this checklist operation.")

    def _allows(self, record: ChecklistMixin, action: str, findings: tuple[ChecklistFinding, ...] = ()) -> bool:
        """Whether the ambient actor holds ``action`` on each result the findings would make of ``record``."""
        if is_sudo():
            return True
        actor = current_actor()
        if actor is None:
            return False
        target = generic_target(record).lookups(self.model, "parent")
        for finding in findings or (None,):
            fields = {} if finding is None else {
                "key": finding.key, "status": finding.status, "detail": finding.detail, "codes": list(finding.codes),
            }
            candidate = self.model(**target, **fields)
            policy = candidate_relationships(candidate, action)
            if policy is None or not policy.allows(actor, action):
                return False
        return True

    def revision(self, record: ChecklistMixin) -> str | None:
        """Capture the exact canonical read token in the authorized evaluation snapshot."""
        self._checklist(record)
        self._require_policy(record, 'read')
        return self._revision(record)

    @classmethod
    def _revision(cls, record: ChecklistMixin) -> str | None:
        return cls._inputs(record, selection=False).revision

    @staticmethod
    def _inputs(
        record: ChecklistMixin, *, token: bool = True, selection: bool = True, closed: bool = False,
    ) -> _RecordInputs:
        """Read the record's content token, the marks its selection calls for and, asked, its closed state.

        One statement reads whichever is asked for and declared: no token reads
        ``None``, no selection calls for no mark, and no closed expression is
        open. They are configuration and content, no reader's fact, so the
        statement reads as the named system context ``checklists.selection``.
        """

        model = type(record)
        expressions = {
            name: expression for name, expression in (
                ("_checklist_revision", model.checklist_revision_expression() if token else None),
                ("_checklist_selection", model.checklist_selection_expression() if selection else None),
                ("_checklist_closed", model.checklist_closed_expression() if closed else None),
            ) if expression is not None
        }
        if not expressions:
            return _RecordInputs(None, {}, False)
        with system_context(reason="checklists.selection"):
            row = model._base_manager.filter(pk=record.pk).annotate(**expressions).values(*expressions).get()
        marks = model.checklist_marks(row["_checklist_selection"]) if "_checklist_selection" in expressions else {}
        return _RecordInputs(row.get("_checklist_revision"), marks, bool(row.get("_checklist_closed")))

    def record_batch(
        self, record: ChecklistMixin, *, revision: str | None, results: Iterable[ChecklistFinding],
    ) -> tuple[ResultT, ...]:
        """Compare and publish every declared result together.

        The caller captures the revision in the snapshot its evaluators read.
        An evaluator failure is an explicit unresolved finding, so its siblings
        still publish. The caller's reference writers share the subject lock
        or contribute versions/query membership to the canonical revision.

        A batch has one finding for every item the record's selection switches
        on, read with the token under the lock, and the others take their marks
        in the same transaction (:meth:`select`), unless the record's checklist
        is closed: as ``select`` does, the batch then writes no mark. A batch of
        other items raises :class:`StaleChecklistSelection`: the selection moved
        since it was evaluated.
        """
        checklist = self._checklist(record)
        findings = tuple(results)
        self._require_policy(record, "create", findings)
        by_key = {finding.key: finding for finding in findings}
        if len(by_key) != len(findings) or not by_key.keys() <= set(checklist.keys):
            raise ValidationError({"results": "A batch requires exactly one finding for every declared item."})
        admitted = {key: self._admitted_evidence(record, checklist, finding) for key, finding in by_key.items()}
        with transaction.atomic():
            lock_subject_of(record)
            self._require_policy(record, "create", findings)
            token, marks, closed = self._inputs(record, closed=True)
            if revision is None or revision != token:
                raise StaleChecklistRevision("The evaluated checklist revision is no longer current.")
            if by_key.keys() != set(checklist.keys) - marks.keys():
                if not _selects(type(record)):
                    raise ValidationError({"results": "A batch requires exactly one finding for every declared item."})
                raise StaleChecklistSelection("The batch is not of the items the record's selection switches on.")
            appended = tuple(
                self._append(record, by_key[key], revision, admitted[key]) for key in checklist.keys if key in by_key
            )
            if not closed:
                self._apply_selection(record, checklist, revision, marks)
            _state_model().objects.keep(record, revision=revision)
            self._announce_completion(record, checklist, revision, marks)
            return appended

    def _admitted_evidence(
        self, record: ChecklistMixin, checklist: Checklist, finding: ChecklistFinding,
    ) -> list[models.Model]:
        """Check that ``finding`` may be recorded and return its evidence records, each once.

        The item is declared, the status is an outcome, every code is declared for
        the item, every evidence record has a canonical identity and is readable
        by the recording actor. It only reads, so a recorder calls it before it
        takes the record's lock.
        """

        if checklist.item(finding.key) is None:
            raise ValidationError({"key": f"{type(record)._meta.label} declares no checklist item {finding.key!r}."})
        if undeclared := [code for code in finding.codes if code not in checklist.item_codes(finding.key)]:
            raise ValidationError({
                "codes": f"{type(record)._meta.label} declares no code {undeclared!r} for item {finding.key!r}.",
            })
        if reserved := sorted(MARK_CODES.keys() & set(finding.codes)):
            raise ValidationError({"codes": f"Only the selection's marks carry {reserved!r}."})
        if finding.status not in ChecklistStatus.values:
            raise ValidationError({"status": f"{finding.status!r} is not a checklist status."})
        if finding.status == ChecklistStatus.NOT_CHECKED:
            raise ValidationError({"status": "A result records an outcome; not checked is the absence of one."})
        links = list(dict.fromkeys(finding.evidence))
        evidence_model = _evidence_model()
        for link in links:
            evidence_model.validate_target(link)
        actor = current_actor()
        if actor is not None:
            if links:
                links = readable_records(
                    [EvidenceReference.of(link) for link in links], [actor], reference=True, role="evidence",
                )
        elif not is_sudo():
            raise PermissionDenied("Recording a checklist result without an actor requires a named system context.")
        return links

    def _append(
        self, record: ChecklistMixin, finding: ChecklistFinding, token: str, links: Sequence[models.Model],
        *, restored_from_id: int | None = None, reason: str = "checklists.record",
    ) -> ResultT:
        """Write one admitted result at ``token`` with its evidence links, audited as ``reason``."""

        evidence_model = _evidence_model()
        result = self.model(
            key=finding.key,
            status=finding.status,
            detail=finding.detail,
            codes=list(dict.fromkeys(finding.codes)),
            revision=token,
            restored_from_id=restored_from_id,
            **generic_target(record).lookups(self.model, "parent"),
        )
        if not is_sudo():
            result.require_access("create")
        appending = recording.set(True)
        try:
            with system_context(reason=reason):
                result.sudo(reason=reason).save(force_insert=True)
                result.unsudo()
        finally:
            recording.reset(appending)
        if links:
            with system_context(reason="checklists.record_evidence"):
                evidence_model.objects.bulk_create(
                    [
                        evidence_model(result=result, **generic_target(link).lookups(evidence_model, "record"))
                        for link in links
                    ]
                )
        return result

    def delete_for_record(self, record: models.Model) -> int:
        """Delete ``record``'s results, with their evidence links and its stored states, whoever deletes the record.

        Only rows keyed on ``record`` itself: rows a merged-away record keeps under
        its own identity stay. Returns the number of results deleted.
        """

        deleted = self._delete(self.for_record(record))
        _state_model().objects.forget(record)
        return deleted

    def delete_supported_by(self, evidence: models.Model) -> int:
        """Delete every result ``evidence`` supports, with all their links, whoever deletes it.

        A result with several links goes when any one goes: it must not outlive
        its supporting evidence. The stored states of the records those results
        were on are assessed again. Returns the number of results deleted.
        """

        links = _evidence_model()._base_manager.filter(**generic_target(evidence).lookups(_evidence_model(), "record"))
        if not links.exists():
            return 0
        parents: dict[int, set[Any]] = {}
        if _state_model().objects.kept_models():
            # Whoever deletes the evidence: its results' records are read structurally, as the delete itself runs.
            supported = self.model._base_manager.filter(pk__in=links.values("result_id"))
            for content_type_id, object_id in supported.values_list("parent_content_type_id", "parent_object_id"):
                parents.setdefault(content_type_id, set()).add(object_id)
        deleted = self._delete(self.filter(pk__in=links.values("result_id")))
        for content_type_id, object_ids in sorted(parents.items()):
            target = ContentType.objects.get_for_id(content_type_id).model_class()
            if target is not None:
                _state_model().objects.keep_records(target, sorted(object_ids))
        return deleted

    @schema_operation
    def _delete(self, rows: ChecklistResultQuerySet[ResultT]) -> int:
        """Delete the selected results through the owner delete, with its own audited queryset.

        The deleter of a record needs no authority on its results. Django's
        collector removes their evidence links through the foreign key in batches,
        and every delete receiver shares one policy snapshot: REBAC cleanup,
        record-edge policy, change publication and the checked record's timeline refresh.
        """

        _total, deleted = rows.sudo(reason="checklists.delete").owner_delete()
        return deleted.get(self.model._meta.label, 0)

    @schema_operation
    def assess_page(
        self, model: type[models.Model], record_ids: Sequence[Any], *, actor: Any = None,
    ) -> dict[Any, ChecklistAssessment]:
        """Assess a materialized page of records in one policy snapshot, from their stored state where kept.

        A model that keeps its state is read from it: the page computes no token,
        so it can show what was assessed before a change its refresh has not
        reached yet. Otherwise the page captures its tokens once, then assesses
        bounded results; it keeps those input tokens for its other read-only
        projections. The single-record assessment (:meth:`assess`) and mutation
        checks read the rule at the current token instead.
        """
        if not record_ids:
            return {}
        if not issubclass(model, _mixin()):
            raise TypeError(f"{model._meta.label} does not compose ChecklistMixin.")
        scoped = require_rebac_queryset(model, actor=actor) if actor is not None else model._default_manager.all()
        rows = scoped.filter(pk__in=record_ids).order_by()
        statuses = ChecklistStatuses.for_rows(rows, "projection", record_ids=record_ids, page_revisions=True)
        return self._assess_rows(rows, record_ids, statuses)

    def _assess_rows(
        self, rows: models.QuerySet[Any], record_ids: Sequence[Any], statuses: models.Expression,
    ) -> dict[Any, ChecklistAssessment]:
        """Project ``statuses`` (a ``"projection"``) beside each record's latest readable results, in one fetch."""

        model = rows.model
        target = canonical_model(model) or model
        checklist = model.checklist()
        projected = rows.annotate(
            _statuses=statuses,
            _latest=_LatestReadable(
                relation_actor(rows), (target._meta.app_label, target._meta.model_name), record_ids=record_ids,
            ),
        ).values_list("pk", "_statuses", "_latest")
        # Both projections compile during this one fetch, inside its pinned
        # policy snapshot. The bounded parent admission is shared only here.
        token = _compiling.set(_ReadScope(relation_actor(rows), model=target, record_ids=tuple(record_ids)))
        try:
            assessments = {
                pk: assessment(checklist, statuses or {}, [_latest_from_json(item) for item in latest or []])
                for pk, statuses, latest in projected
            }
        finally:
            _compiling.reset(token)
        missing = set(record_ids).difference(assessments)
        if missing:
            assessments.update(dict.fromkeys(missing, assessment(checklist, {}, ())))
        references = tuple(dict.fromkeys(
            ref for value in assessments.values() for item in value.items for ref in item.evidence
        ))
        cited = {
            ref.named_record: record
            for ref, record in readable_evidence_records(references, relation_actor(rows))
        }
        return {
            pk: replace(
                value,
                items=tuple(replace(item, evidence=tuple(
                    ref for ref in item.evidence if ref.named_record in cited
                )) for item in value.items),
                cited_records={
                    ref.named_record: cited[ref.named_record]
                    for item in value.items for ref in item.evidence if ref.named_record in cited
                },
            ) for pk, value in assessments.items()
        }

    def assess(self, record: ChecklistMixin) -> ChecklistAssessment:
        """Assess one record for the ambient actor through the rule, at its current content token.

        Gates and reports read this, never a stored state: a verdict waits for
        the checks of the content it decides on.
        """
        model = type(record)
        rows = model._default_manager.filter(pk=record.pk).order_by()
        statuses = ChecklistStatuses(model, actor=relation_actor(rows), output="projection", record_ids=[record.pk])
        return self._assess_rows(rows, [record.pk], statuses)[record.pk]

    @schema_operation
    def counts(
        self,
        rows: models.QuerySet[Any],
    ) -> tuple[list[tuple[str, int]], list[tuple[str, str, str, int]]]:
        """Count records by summary status and by category and attention status.

        Probe the actor-scoped rows before constructing the status vector. When
        rows exist, one fresh grouped statement reads both sets of counts, as
        :meth:`ChecklistStatuses.for_rows` reads them: the stored states where the
        model keeps them, else the rule. The probe supplies no row IDs or status
        data to that statement. The count is one schema operation: the probe, the
        decision and the grouped read share one validated policy snapshot.

        Summary buckets are the nonempty statuses, summing to the rows counted.
        Attention lists every declared category, in order with its label, and each
        attention status, zero included: ``(category, label, status, count)``.
        """

        checklist: Checklist = rows.model.checklist()
        grouped: Iterable[dict[str, Any]] = ()
        if rows.order_by().values_list("pk", flat=True)[:1]:
            grouped = (
                rows.order_by()
                .annotate(_checklist_vector=ChecklistStatuses.for_rows(rows, "vector"))
                .values("_checklist_vector")
                .annotate(count=models.Count("pk"))
                .order_by()
            )
        vectors = [(row["_checklist_vector"], row["count"]) for row in grouped]
        summary: dict[str, int] = {}
        attention: dict[tuple[str, str], int] = {}
        for vector, count in vectors:
            if not isinstance(vector, dict):
                raise ValueError("The checklist status projection has the wrong shape.")
            summary[vector["status"]] = summary.get(vector["status"], 0) + count
            for category, status in (vector.get("categories") or {}).items():
                if status in ATTENTION_STATUSES:
                    attention[category, status] = attention.get((category, status), 0) + count
        return sorted(summary.items()), [
            (category.key, category.label, status, attention.get((category.key, status), 0))
            for category in checklist.categories
            for status in ATTENTION_STATUSES
        ]


def _references(links: Iterable[Mapping[str, Any]]) -> tuple[EvidenceReference, ...]:
    """Name each evidence link's record publicly, in link order."""

    references = []
    for link in links:
        target = ContentType.objects.get_for_id(link["content_type"]).model_class()
        if target is not None:
            references.append(EvidenceReference(model=target._meta.label, id=public_id_for(target, link["object_id"])))
    return tuple(references)


def checklist_status(rows: models.QuerySet[Any]) -> models.Expression:
    """The record's summary status, for list cells and the ``checklist_status`` filter.

    Read through :meth:`ChecklistStatuses.for_rows`.
    """

    return ChecklistStatuses.for_rows(rows, "status")


def checklist_category_status(rows: models.QuerySet[Any], *, category: str) -> models.Expression:
    """One category's status, for the ``checklist_<category>`` filters (:meth:`ChecklistStatuses.for_rows`)."""

    if not rows.model.checklist().category_items(category):
        return models.Value(ChecklistStatus.NOT_APPLICABLE, output_field=models.CharField())
    return ChecklistStatuses.for_rows(rows, ("category", category))


def checklist_next_blocking(rows: models.QuerySet[Any]) -> models.Expression:
    """The first blocking item that has not passed, or ``NULL``: records still blocked filter on it.

    For a model that keeps its checklist state it is advisory, the stored answer
    that lags a change of the token until the refresh reaches it; a gate reads
    :attr:`ChecklistAssessment.blocking_unmet` of the record's own assessment.
    """

    return ChecklistStatuses.for_rows(rows, "next_blocking")


def checklist_completion(rows: models.QuerySet[Any]) -> models.Expression:
    """Each record's content token and whether every declared item has a result at it.

    One JSON object per row, ``{"revision": ..., "complete": ...}``: the test
    :meth:`ChecklistResultManager.announce_completion` makes for one record, as one
    statement over many, with each record's token computed once. A ``NULL`` token
    has no result stamped with it; a model that declares no token reads the empty
    string. A checklist without items is complete, where the announcement has
    nothing to announce. A reader's queryset counts the results that reader may
    read; a caller deciding what to evaluate reads under a named system context,
    whoever could read the results. It reads results alone, so it does not wait
    for a selection to be applied: an item switched on again counts while its
    ``switched_on`` mark stands, and a gate reading it passes meanwhile. A gate
    that waits for the item's check reads
    :meth:`ChecklistResultManager.completed`, the announcement's own test.
    """

    return ChecklistStatuses.for_rows(rows, "completion")


class ChecklistEvidenceQuerySet(AppendOnlyQuerySet[Any], AngeeQuerySet[Any]):
    """Evidence links are authored once with their result."""


ChecklistEvidenceManager = AngeeManager.from_queryset(ChecklistEvidenceQuerySet)


@dataclass(frozen=True)
class ChecklistStateRebuild:
    """What a rebuild of the stored checklist states wrote, deleted, and, when checking, found different."""

    written: int = 0
    deleted: int = 0
    differing: tuple[str, ...] = ()
    """``"<model label> <record id>"`` of each state that differs from the rule's answer, when checking."""


@dataclass(frozen=True)
class ChecklistRefresh:
    """One record as :meth:`ChecklistStateManager.refresh` left it, or as its stored state says (``stored``).

    ``revision`` is the record's current content token. ``complete`` says that
    every declared item has a result at it, as :func:`checklist_completion` reads
    it, and that nothing is ``unapplied``: the items whose results do not follow
    the record's selection yet, each with what it needs
    (:class:`~angee.checklists.contracts.Unapplied`,
    :class:`~angee.checklists.models.ChecklistState`). A state the refresh left
    to its writer, or did not reach before its time ran out, reads incomplete,
    and ``reselected`` says its selection moved too: what it does not apply is
    known only once its record is refreshed under its lock. ``values`` holds the
    caller's own annotations, by name.
    """

    revision: str | None
    complete: bool
    unapplied: Mapping[str, str]
    values: Mapping[str, Any]
    reselected: bool = False

    @property
    def applies_selection(self) -> bool:
        """Whether a refresh has a selection to apply, which starts no run and waits for none.

        An item switched off without its mark (:attr:`Unapplied.OFF`), or one
        switched on whose latest result is still its mark (:attr:`Unapplied.ON`);
        a selection that moved where the state was left to its writer too
        (``reselected``), as what it needs is read under the record's lock. An
        item whose ``switched_on`` mark stands (:attr:`Unapplied.CHECK`) needs a
        run instead.
        """

        return self.reselected or not {Unapplied.OFF, Unapplied.ON}.isdisjoint(self.unapplied.values())


STATE_FIELDS = (
    "digest", "revision", "closed", "status", "next_blocking", "complete", "categories", "items", "stale",
    "marks", "unapplied",
)
"""Every column the rule's answer writes to a stored state."""
SHOWN_FIELDS = frozenset(STATE_FIELDS) - {"digest", "revision", "marks"}
"""The columns a reader of the state sees: a change of one is published for the record."""
REBUILD_BATCH = 200
"""Records assessed together, each batch in its own transaction, by a refresh, a repair or a rebuild."""
STATE_WRITE_BATCH = 100
"""States written by one ``UPDATE`` statement."""


class ChecklistStateManager[StateT: ChecklistState](AngeeManager[StateT]):
    """Keeps each record's stored checklist state, and rebuilds it from the recorded results.

    A state is the rule (:class:`ChecklistStatuses`) read for a reader who may
    read every result. Recording and deleting results assess it again in their
    own transaction (:meth:`keep`, :meth:`keep_records`, :meth:`forget`); a
    change of the record's token reaches it through :meth:`refresh`, which the
    model's refresh owner calls; :meth:`rebuild` assesses it again from results.
    Every assessment runs in batches of :data:`REBUILD_BATCH` records, each in a
    transaction of its own, so a mass change of tokens progresses batch by batch.
    Not a GraphQL surface: the rows are internal, written by the checklist owner
    whoever the ambient actor is.
    """

    @staticmethod
    def kept_models(model: type[models.Model] | None = None) -> tuple[type[ChecklistMixin], ...]:
        """The models that keep a state, by label; with ``model``, those a row of its canonical type keeps."""

        target = None if model is None else canonical_model(model) or model
        return tuple(sorted(
            (
                candidate for candidate in apps.get_models()
                if issubclass(candidate, _mixin()) and candidate.checklist_state_kept and not candidate._meta.proxy
                and (target is None or (canonical_model(candidate) or candidate) is target)
            ),
            key=attrgetter("_meta.label"),
        ))

    def keep(self, record: ChecklistMixin, *, revision: str | None = None) -> None:
        """Assess ``record``'s stored states again after its results changed, in the caller's transaction.

        Each state is locked first and assessed in a statement of its own, so of
        two recordings on one record committing together, the later sees the
        earlier's result. ``revision`` is the token the caller read for the
        record's own model; it spares reading it again.
        """

        model = type(record)
        for kept in self.kept_models(model):
            if not isinstance(record, kept) and not kept._base_manager.filter(pk=record.pk).exists():
                continue
            revisions = {record.pk: revision} if kept is model and revision is not None else None
            self._assess_batch(kept, [record.pk], revisions=revisions)

    def keep_records(self, model: type[models.Model], object_ids: Sequence[Any]) -> None:
        """Assess again the stored states of these records of ``model``'s canonical type, whose results changed."""

        for kept in self.kept_models(model):
            members = kept._base_manager.filter(pk__in=object_ids).order_by("pk").values_list("pk", flat=True)
            for batch in batched(list(members), REBUILD_BATCH):
                self._assess_batch(kept, list(batch))

    def forget(self, record: models.Model) -> None:
        """Delete a deleted record's stored states."""

        target = generic_target(record)
        states = self.model._base_manager.filter(parent_content_type=target.content_type)
        states.filter(parent_object_id=target.object_id).delete()

    def records_with_state(self, model: type[models.Model], *, closed: bool | None = None) -> models.QuerySet[Any]:
        """``model``'s records that have a stored state, unscoped, for the refresh owner's sweep.

        ``closed`` narrows them to the states assessed as closed, or not. A closed
        record's results read as recorded, so its state no longer depends on its
        token.
        """

        target = canonical_model(model) or model
        states = self.model._base_manager.filter(
            parent_content_type__app_label=target._meta.app_label,
            parent_content_type__model=target._meta.model_name,
            checklist_type__app_label=model._meta.app_label,
            checklist_type__model=model._meta.model_name,
        )
        if closed is not None:
            states = states.filter(closed=closed)
        return model._base_manager.filter(pk__in=states.values("parent_object_id"))

    def refresh(
        self, rows: models.QuerySet[Any], *, until: float | None = None, **annotations: Any,
    ) -> dict[Any, ChecklistRefresh]:
        """Bring ``rows``' stored states to each record's current token and selection; answer each record.

        One statement reads each record's token, selection and closed state
        beside its stored state, and the caller's own ``annotations`` (named
        expressions over the rows, read back in :attr:`ChecklistRefresh.values`),
        so a caller that decides from completion computes each token once. The
        selection is compared as the marks it calls for
        (:meth:`ChecklistMixin.checklist_marks`), so a change of the rule moves
        the states it concerns as a change of its value does. A state moved when
        its record's token, marks, closed state or declaration differs from it,
        or when the record has results and no state, or a state and no results;
        a closed record's token or marks moving does not move it. A record whose
        selection the rule refuses is logged and keeps its state. Moved states are
        assessed at the token and marks that statement read, in batches of
        :data:`REBUILD_BATCH`, each in a transaction of its own; a state some
        writer holds is left to it. With ``until``, a :func:`time.monotonic`
        instant, the batches stop once it has passed, after the first, so each
        call progresses. The records whose shown state changed are published
        (:meth:`ChecklistState.change_batch_targets`). It reads as the system: the
        token is no reader's fact.
        """

        model = rows.model
        checklist = model.checklist()
        if collisions := {name for name in annotations if name.startswith("_checklist_")}:
            raise ValueError(f"Refresh annotations may not use the owner's names: {sorted(collisions)}.")
        token = model.checklist_revision_expression()
        closed = model.checklist_closed_expression()
        selection = model.checklist_selection_expression()
        selected = {} if selection is None else {"_checklist_selection": selection}
        with system_context(reason="checklists.state.refresh"):
            read = list(rows.order_by().annotate(
                _checklist_token=models.Value("", output_field=models.CharField()) if token is None else token,
                _checklist_closed=models.Value(False, output_field=models.BooleanField()) if closed is None else closed,
                _checklist_stored=_stored_state(model),
                _checklist_recorded=models.Exists(_record_results(model)),
                **selected,
                **annotations,
            ).values("pk", "_checklist_token", "_checklist_closed", "_checklist_stored", "_checklist_recorded",
                     *selected, *annotations))
            values: dict[str, dict[str, list[str]] | str] = {}
            for row in read:
                row["_checklist_marks"] = _marks(model, row, values) if selection is not None else {}
            moved = {
                row["pk"]: row for row in read
                if row["_checklist_marks"] is not None and (
                    row["_checklist_recorded"] != (row["_checklist_stored"] is not None) or (
                        row["_checklist_stored"] is not None
                        and _moved(row["_checklist_stored"], row["_checklist_token"], bool(row["_checklist_closed"]),
                                   checklist.digest, row["_checklist_marks"])
                    )
                )
            }
            assessed: dict[Any, dict[str, Any]] = {}
            for index, batch in enumerate(batched(sorted(moved), REBUILD_BATCH)):
                if index and until is not None and monotonic() >= until:
                    break
                assessed.update(self._assess_batch(
                    model, list(batch), revisions={pk: moved[pk]["_checklist_token"] for pk in batch},
                    marks={pk: moved[pk]["_checklist_marks"] for pk in batch},
                    expected={pk: moved[pk]["_checklist_stored"] for pk in batch}, wait=False, publish=True,
                ))
        return {row["pk"]: ChecklistRefresh(
            revision=row["_checklist_token"],
            complete=_refreshed_complete(row, assessed, moved, checklist),
            unapplied=_refreshed_unapplied(row, assessed, moved),
            values={name: row[name] for name in annotations},
            reselected=row["pk"] in moved and row["pk"] not in assessed and row["_checklist_stored"] is not None
            and row["_checklist_stored"]["marks"] != row["_checklist_marks"],
        ) for row in read}

    def stored(self, rows: models.QuerySet[Any], **annotations: Any) -> dict[Any, ChecklistRefresh]:
        """Answer each of ``rows``' records as its stored state last did, with ``annotations``, reading no token.

        Between the refreshes that bring a state to its record's token and
        selection, what the state says is what a refresh would find, as of the
        last one: the token it was assessed at, its completion and the items whose
        results do not follow the selection yet. A state assessed as closed no
        longer follows its token, so it reads incomplete, for the refresh to
        assess it again. A record with no state, which has no results, answers
        its current token, read for those records alone in one more statement,
        and is complete only when its checklist has no items. Read as the system.
        A refresh owner drains its backlog from it between full passes.
        """

        model = rows.model
        checklist = model.checklist()
        if collisions := {name for name in annotations if name.startswith("_checklist_")}:
            raise ValueError(f"Stored-state annotations may not use the owner's names: {sorted(collisions)}.")
        with system_context(reason="checklists.state.stored"):
            read = list(rows.order_by().annotate(_checklist_stored=_stored_state(model), **annotations).values(
                "pk", "_checklist_stored", *annotations,
            ))
            unchecked = [row["pk"] for row in read if row["_checklist_stored"] is None]
            token = model.checklist_revision_expression()
            tokens = dict(model._base_manager.filter(pk__in=unchecked).annotate(_checklist_token=token).values_list(
                "pk", "_checklist_token",
            )) if unchecked and token is not None and checklist.items else {}
        answers: dict[Any, ChecklistRefresh] = {}
        for row in read:
            state, values = row["_checklist_stored"], {name: row[name] for name in annotations}
            if state is None:
                answers[row["pk"]] = ChecklistRefresh(
                    revision=tokens.get(row["pk"]), complete=not checklist.items, unapplied={}, values=values,
                )
                continue
            answers[row["pk"]] = ChecklistRefresh(
                revision=state["revision"], complete=bool(state["complete"]) and not state["closed"],
                unapplied=dict(state["unapplied"] or {}), values=values,
            )
        return answers

    def incomplete(self, rows: models.QuerySet[Any]) -> list[Any]:
        """The keys of ``rows``' records due a refresh, by their stored state (:meth:`stored`).

        A record with a token is due when an item lacks a result at it or does
        not follow the selection yet. A record without a token is never
        incomplete: nothing checks it. At most two statements, the second only
        for records with no state; read as the system.
        """

        return [pk for pk, record in self.stored(rows).items() if record.revision and not record.complete]

    def rebuild(self, *, everything: bool = False, check: bool = False) -> ChecklistStateRebuild:
        """Assess the stored states again from the recorded results, at each record's current token.

        Without ``everything``, only the states that are behind: a record with
        results and no state, a state under another declaration, and a state
        whose record has no results, or whose model no longer keeps one. With
        ``check`` it writes nothing and names every state that differs from the
        rule's answer now, a missing or extra one included; a state whose refresh
        has not reached a change of its token yet differs too, unless its record
        is closed. Every pass runs in batches of :data:`REBUILD_BATCH` records.
        A model that keeps a state and declares no selection while its states
        keep marks is named in a logged warning whenever this runs (``manage.py
        checklist_states``): it dropped its selection, and its check-logic
        version must be bumped for those items to be checked again.
        """

        written = deleted = 0
        differing: list[str] = []
        kept_types: set[int] = set()
        results = _result_model()._base_manager
        for model in self.kept_models():
            parent_type = ContentType.objects.get_for_model(canonical_model(model) or model)
            checklist_type = ContentType.objects.get_for_model(model, for_concrete_model=False)
            kept_types.add(checklist_type.pk)
            states = self.model._base_manager.filter(parent_content_type=parent_type, checklist_type=checklist_type)
            if not _selects(model) and (marked := states.exclude(marks={}).count()):
                # Its marks stay its items' latest results, and nothing reads them as switched on again.
                logger.warning(
                    "%s declares no checklist selection, but its stored checklist states keep marks (%d records): "
                    "bump its check-logic version so those items are checked again.", model._meta.label, marked,
                )
            recorded = model._base_manager.filter(
                pk__in=results.filter(parent_content_type=parent_type).values("parent_object_id"),
            )
            if check:
                recorded_ids = list(recorded.order_by("pk").values_list("pk", flat=True))
                for batch in batched(sorted(set(recorded_ids) | set(
                    states.values_list("parent_object_id", flat=True),
                )), REBUILD_BATCH):
                    assessed = self._assessed(model, [pk for pk in batch if pk in set(recorded_ids)])
                    stored = {row.parent_object_id: row for row in states.filter(parent_object_id__in=batch)}
                    differing.extend(
                        f"{model._meta.label} {pk}" for pk in batch
                        if (pk in assessed) != (pk in stored)
                        or ((answer := assessed.get(pk)) is not None and _differs(stored[pk], answer))
                    )
                continue
            behind = recorded if everything else recorded.exclude(
                pk__in=states.filter(digest=model.checklist().digest).values("parent_object_id"),
            )
            for batch in batched(list(behind.order_by("pk").values_list("pk", flat=True)), REBUILD_BATCH):
                written += len(self._assess_batch(model, list(batch)))
            orphans = states.exclude(parent_object_id__in=recorded.values("pk"))
            deleted += orphans.delete()[1].get(self.model._meta.label, 0)
        stray = self.model._base_manager.exclude(checklist_type__in=kept_types)
        if check:
            differing.extend(f"{row.checklist_type_id} {row.parent_object_id}" for row in stray.order_by("pk"))
        else:
            deleted += stray.delete()[1].get(self.model._meta.label, 0)
        return ChecklistStateRebuild(written=written, deleted=deleted, differing=tuple(differing))

    def _assess_batch(
        self, model: type[ChecklistMixin], object_ids: Sequence[Any], *,
        revisions: Mapping[Any, str | None] | None = None, marks: Mapping[Any, Mapping[str, list[str]]] | None = None,
        expected: Mapping[Any, Mapping[str, Any] | None] | None = None, wait: bool = True, publish: bool = False,
    ) -> dict[Any, dict[str, Any]]:
        """Lock one batch of records' states of ``model``, assess them by the rule and write the answers.

        One transaction for the batch, which its caller bounds. A placeholder
        gives a record without a state a row to lock; a record ``expected`` to
        have one gets none, since inserting beside a state a writer holds would
        wait for that writer. The rule is read after the lock, in a statement of
        its own, so it sees whatever a writer that held the lock committed. A
        record without results loses its state, and one whose selection the rule
        refuses keeps it. ``wait`` false skips a state another writer holds. With
        ``expected`` (the state each record had when its token was read), a state
        that changed since is skipped too: its writer assessed it later. With
        ``publish``, the records whose shown state changed are published once the
        batch is written. Returns the answers written, by record.
        """

        if not object_ids:
            return {}
        parent_type = ContentType.objects.get_for_model(canonical_model(model) or model)
        checklist_type = ContentType.objects.get_for_model(model, for_concrete_model=False)
        states = self.model._base_manager.filter(parent_content_type=parent_type, checklist_type=checklist_type)
        with transaction.atomic():
            self.model._base_manager.bulk_create(
                [
                    self.model(
                        parent_content_type=parent_type, parent_object_id=pk, checklist_type=checklist_type,
                        digest="", status=ChecklistStatus.NOT_CHECKED,
                    )
                    for pk in object_ids if expected is None or expected.get(pk) is None
                ],
                ignore_conflicts=True,
            )
            locked = {
                row.parent_object_id: row
                for row in states.filter(parent_object_id__in=object_ids).order_by("parent_object_id")
                .lock_if_supported(skip_locked=not wait)
                if expected is None or _unchanged(row, expected.get(row.parent_object_id))
            }
            assessed = self._assessed(model, sorted(locked), revisions, marks)
            shown, written = [], []
            for pk, row in locked.items():
                if (answer := assessed.get(pk)) is None:
                    continue
                if row.digest == "" or any(getattr(row, name) != answer[name] for name in SHOWN_FIELDS):
                    shown.append(row)
                for name, value in answer.items():
                    setattr(row, name, value)
                written.append(row)
            if written:
                self.model._base_manager.bulk_update(written, fields=list(STATE_FIELDS), batch_size=STATE_WRITE_BATCH)
            if gone := [row.pk for pk, row in locked.items() if pk not in assessed]:
                self.model._base_manager.filter(pk__in=gone).delete()
            if publish and shown:
                send_bulk_update(sender=self.model, instances=shown, update_fields=SHOWN_FIELDS)
        return {pk: fields for pk, fields in assessed.items() if pk in locked and fields is not None}

    @staticmethod
    def _assessed(
        model: type[ChecklistMixin], object_ids: Sequence[Any], revisions: Mapping[Any, str | None] | None = None,
        marks: Mapping[Any, Mapping[str, list[str]]] | None = None,
    ) -> dict[Any, dict[str, Any] | None]:
        """The rule's answer, as stored columns, for each of these records that has results.

        One statement, read as the system, at ``revisions`` where given (they
        cover every record) and else at each record's token. A model that
        declares a selection reads its marks the same way, at ``marks`` or from
        that statement, and one more statement reads each item's latest result, so
        the answer names the items whose results do not follow them yet. A
        record whose selection the rule refuses is logged and answers ``None``:
        its state is kept as it was. A closed record's results are history:
        nothing is left for it to apply.
        """

        if not object_ids:
            return {}
        checklist = model.checklist()
        expression = model.checklist_selection_expression()
        annotations: dict[str, Any] = {
            "_statuses": ChecklistStatuses(model, actor=None, output="projection", revisions=revisions),
            "_recorded": models.Exists(_record_results(model)),
        }
        if expression is not None and marks is None:
            annotations["_checklist_selection"] = expression
        with system_context(reason="checklists.state"):
            rows = model._base_manager.filter(pk__in=object_ids).order_by()
            read = [row for row in rows.annotate(**annotations).values("pk", *annotations) if row["_recorded"]]
            latest: dict[Any, dict[str, ChecklistResult]] = {}
            if expression is not None and read:
                for result in _result_model()._base_manager.filter(
                    parent_content_type=_target_content_type(model), parent_object_id__in=[row["pk"] for row in read],
                    key__in=checklist.keys,
                ).first_per_group("parent_object_id", "key", order_by=LATEST_ORDER, limit=1):
                    latest.setdefault(result.parent_object_id, {})[result.key] = result
        answers: dict[Any, dict[str, Any] | None] = {}
        values: dict[str, dict[str, list[str]] | str] = {}
        for row in read:
            statuses = row["_statuses"] or {}
            called = (marks or {}).get(row["pk"], {}) if expression is None or marks is not None else _marks(
                model, row, values,
            )
            if called is None:
                answers[row["pk"]] = None
                continue
            unapplied = {} if statuses.get("closed") else _unapplied(
                checklist, called, latest.get(row["pk"], {}), statuses.get("revision"), selects=expression is not None,
            )
            answers[row["pk"]] = _state_fields(checklist, statuses, marks=called, unapplied=unapplied)
        return answers


def _refreshed_complete(
    row: Mapping[str, Any], assessed: Mapping[Any, Mapping[str, Any]], moved: Mapping[Any, Any], checklist: Checklist,
) -> bool:
    """Whether a refreshed record's checklist is complete at its token: its assessed, or unmoved, state's answer."""

    pk = row["pk"]
    if pk in assessed:
        return bool(assessed[pk]["complete"])
    if not row["_checklist_recorded"]:
        return not checklist.items
    stored = row["_checklist_stored"]
    return pk not in moved and stored is not None and bool(stored["complete"])


def _refreshed_unapplied(
    row: Mapping[str, Any], assessed: Mapping[Any, Mapping[str, Any]], moved: Mapping[Any, Any],
) -> dict[str, str]:
    """The items a refreshed record's results do not follow its selection for: its assessed, or unmoved, state's.

    A record without results, and a moved state the refresh did not reach, read
    incomplete instead.
    """

    pk = row["pk"]
    if pk in assessed:
        return dict(assessed[pk]["unapplied"])
    stored = row["_checklist_stored"]
    return dict(stored["unapplied"] or {}) if pk not in moved and stored is not None else {}


def _stored_state(model: type[models.Model]) -> models.Subquery:
    """Each record's stored state of ``model`` as a refresh compares it: one JSON object, or ``NULL`` without one."""

    return models.Subquery(_states(model).values(_state=JSONObject(
        revision=models.F("revision"), closed=models.F("closed"), digest=models.F("digest"),
        complete=models.F("complete"), marks=_JSONValue(models.F("marks")),
        unapplied=_JSONValue(models.F("unapplied")),
    ))[:1], output_field=models.JSONField())


def _marks(
    model: type[ChecklistMixin], row: Mapping[str, Any], read: dict[str, dict[str, list[str]] | str],
) -> dict[str, list[str]] | None:
    """The marks a read row's selection calls for, or ``None`` when the model's rule refuses it.

    ``read`` keeps each distinct selection value's answer for the statement's
    other rows: records of one company and supplier share it, so the rule and
    the checklist it reads are built once per value, not per record. One
    record's selection the rule refuses is a declaration problem of that
    record's inputs: it is logged with the record's identity, and its state is
    kept, so a page, a refresh or a sweep goes on with the other records.
    """

    value = row["_checklist_selection"]
    key = dumps(value, sort_keys=True, default=str)
    if key not in read:
        try:
            read[key] = model.checklist_marks(value)
        except ValueError as refused:
            read[key] = str(refused)
    answer = read[key]
    if isinstance(answer, str):
        logger.error(
            "The checklist selection of %s %s is refused (%s); its state is kept.",
            model._meta.label, row["pk"], answer,
        )
        return None
    return answer


def _moved(stored: Mapping[str, Any], token: str | None, closed: bool, digest: str, marks: Any) -> bool:
    """Whether a stored state is no longer the rule's answer for a record at ``token``, ``marks``, ``closed``
    and ``digest``.

    A state assessed as closed and still closed reads its results as recorded,
    whatever its token and its marks now are.
    """

    if (bool(stored["closed"]), stored["digest"]) != (closed, digest):
        return True
    return not closed and (stored["revision"], stored["marks"]) != (token, marks)


def _differs(row: ChecklistState, assessed: Mapping[str, Any]) -> bool:
    """Whether a stored state says anything else than the rule's answer now, the token and marks of a closed
    one aside."""

    return _moved(
        {"closed": row.closed, "digest": row.digest, "revision": row.revision, "marks": row.marks},
        assessed["revision"], assessed["closed"], assessed["digest"], assessed["marks"],
    ) or any(getattr(row, name) != value for name, value in assessed.items() if name not in ("revision", "marks"))


def _unchanged(row: ChecklistState, expected: Mapping[str, Any] | None) -> bool:
    """Whether a locked state is still the one read before: a fresh placeholder where there was none."""

    if expected is None:
        return row.digest == ""
    return (row.revision, row.closed, row.digest, row.complete, row.marks) == (
        expected["revision"], bool(expected["closed"]), expected["digest"], bool(expected["complete"]),
        expected["marks"],
    )
