"""Recording checklist results and the one SQL rule that assesses them.

:class:`ChecklistStatuses` is the status rule. A derived input computes, once
per record row, the record's content token and whether the reader holds the
record's ``target_read``. For each declared item it then reads the latest
structural result row; the row counts only when the reader may read the record
and no evidence link hides the row (``checklists/result#evidence_hidden``), so an
unreadable latest result reads ``not_checked`` and never falls back to an older
one. A passed or not-applicable result recorded against another content token,
or against a record whose token is NULL, reads ``unresolved``. Categories and the
record combine their items, and a result whose key left the checklist still
counts while it needs attention. PostgreSQL keeps each derived input unflattened
(``OFFSET 0``), so the token, the record's read and each item are evaluated once.

Cells, filters, counts and :meth:`ChecklistResultManager.assess` all read that
expression; the Python projection only adds each item's recorded detail,
evidence and time, chosen by the statuses the SQL returned.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property, partial, reduce
from operator import and_
from typing import TYPE_CHECKING, Any, Literal, Self, cast

from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, router, transaction
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce, JSONObject
from django.db.models.lookups import Exact, In, IsNull
from django.utils import timezone
from rebac import current_actor, generic_target, system_context
from rebac.actors import is_sudo
from rebac.field_backing import canonical_model
from rebac.relation_loading import relation_actor
from rebac.schema import FieldBinding, PermArrow, PermBinOp, PermExpr, PermNil, PermRef

from angee.base.expressions import JSONArraySubquery
from angee.base.managers import AngeeManager
from angee.base.models.append_only import AppendOnlyQuerySet
from angee.base.models.identity import public_id_for
from angee.base.models.persistence import lock_subject_of
from angee.base.permissions import _arrows, candidate_relationships, effective_rebac_definition, require_rebac_queryset
from angee.base.querysets import AngeeQuerySet
from angee.checklists.contracts import (
    ATTENTION_STATUSES,
    PASSING_STATUSES,
    Checklist,
    ChecklistFinding,
    ChecklistStatus,
)
from angee.checklists.signals import checklist_completed
from angee.provenance.evidence import EvidenceReference, readable_records

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.db.models.sql.compiler import SQLCompiler, _AsSqlType

    from angee.checklists.models import ChecklistEvidence, ChecklistMixin, ChecklistResult


NO_RESULT_DETAIL = "No check result is available."
RETIRED_LABEL = "Earlier check"
"""What a reader calls a result whose item is no longer declared; its key is not a name."""
LATEST_ORDER = ("-created_at", "-id")
"""The order whose first row per item is its result: append order, which the primary key breaks ties in."""


def _mixin() -> type[ChecklistMixin]:
    from angee.checklists.models import ChecklistMixin

    return ChecklistMixin


def _result_model() -> type[ChecklistResult]:
    return cast("type[ChecklistResult]", apps.get_model("checklists", "ChecklistResult"))


def _evidence_model() -> type[ChecklistEvidence]:
    return cast("type[ChecklistEvidence]", apps.get_model("checklists", "ChecklistEvidence"))


def _target_content_type(model: type[models.Model]) -> ContentType:
    """The content type a model's results key on: its topmost REBAC-typed ancestor's."""

    return ContentType.objects.get_for_model(canonical_model(model) or model)


def _holding(actor: Any, permission: str) -> models.QuerySet[Any] | None:
    """The results on which ``actor`` holds ``permission``, as a subquery-ready aggregate scope.

    ``None`` under a named system context, which reads every result. Without an
    actor or system context the scope fails closed, as REBAC's ambient read does.
    """

    if actor is None and is_sudo():
        return None
    rows = (
        require_rebac_queryset(_result_model())
        if actor is None
        else require_rebac_queryset(
            _result_model(),
            actor=actor,
        )
    )
    return cast(Any, rows.with_action(permission)).scoped_for_aggregate()


def read_decomposes() -> bool:
    """Whether the effective policy states a result's read as its record's ``target_read`` less ``evidence_hidden``.

    The status rule checks ``target_read`` once per record and ``evidence_hidden``
    per result. That stands in for ``read`` only while ``read`` is exactly
    ``target_read - evidence_hidden`` and every leaf of ``target_read`` is an arrow
    through an unfiltered ``record``-backed relation, so it answers the same for
    every result of one record; a relation or permission named directly would
    answer per result. An override that changes either leaves it unproved, and the
    rule checks ``read`` per result instead.
    """

    definition = effective_rebac_definition(_result_model())
    if definition is None:
        return False
    expressions = {permission.name: permission.expression for permission in definition.permissions}
    target_read = expressions.get("target_read")
    if target_read is None or expressions.get("read") != PermBinOp(
        "-", PermRef("target_read"), PermRef("evidence_hidden")
    ):
        return False
    record = {
        relation.name
        for relation in definition.relations
        if isinstance(relation.backing, FieldBinding)
        and relation.backing.path == "record"
        and not relation.backing.filters
    }

    def arrows_only(expression: PermExpr) -> bool:
        if isinstance(expression, PermBinOp):
            return arrows_only(expression.left) and arrows_only(expression.right)
        return isinstance(expression, PermArrow | PermNil)

    return arrows_only(target_read) and all(arrow.via in record for arrow in _arrows(target_read))


class _Scopes:
    """The result scopes one assessment reads, built as its statement compiles.

    Built inside the statement's fetch, they share the policy snapshot REBAC pins
    for it, so the proof and the scopes read no revision of their own; each is
    built only when a gate needs it.
    """

    def __init__(self, actor: Any) -> None:
        self.actor = actor

    @cached_property
    def decomposed(self) -> bool:
        return read_decomposes()

    @cached_property
    def target_read(self) -> models.QuerySet[Any] | None:
        return _holding(self.actor, "target_read")

    @cached_property
    def evidence_hidden(self) -> models.QuerySet[Any] | None:
        return _holding(self.actor, "evidence_hidden")

    @cached_property
    def read(self) -> models.QuerySet[Any] | None:
        return _holding(self.actor, "read")


_compiling: ContextVar[_Scopes | None] = ContextVar("checklists_compiling", default=None)
"""The scopes of the assessment compiling now, shared by the read gates it nests."""


class _ReadGate(models.Expression):
    """Whether the reader may read a record's results (``"record"``) or one result row (``"result"``).

    While :func:`read_decomposes` holds, a record checks ``target_read`` once and
    a result checks only ``evidence_hidden``; otherwise a record admits every row
    and each result checks ``read``. Under a named system context both admit.
    Building it reads nothing: the gate resolves its scope as it compiles.
    """

    conditional = True

    def __init__(self, actor: Any, gate: Literal["record", "result"], record_type: tuple[str, str | None]) -> None:
        super().__init__(output_field=models.BooleanField())
        self.actor = actor
        self.gate = gate
        self.record_type = record_type

    def _condition(self, scopes: _Scopes) -> Any:
        admitted = models.Value(True, output_field=models.BooleanField())
        if self.gate == "record":
            if not scopes.decomposed or scopes.target_read is None:
                return admitted
            app_label, model_name = self.record_type
            return models.Exists(
                scopes.target_read.filter(
                    content_type__app_label=app_label,
                    content_type__model=model_name,
                    object_id=models.OuterRef("pk"),
                )
            )
        if scopes.decomposed:
            hidden = scopes.evidence_hidden
            return admitted if hidden is None else ~models.Exists(hidden.filter(pk=models.OuterRef("pk")))
        read = scopes.read
        return admitted if read is None else models.Exists(read.filter(pk=models.OuterRef("pk")))

    def as_sql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        scopes = _compiling.get()
        if scopes is None or scopes.actor != self.actor:
            scopes = _Scopes(self.actor)
        return compiler.compile(self._condition(scopes).resolve_expression(compiler.query))


class _LatestReadable(models.Expression):
    """A record row's latest readable result per item, with its evidence links, as one JSON array.

    Like the read gates, it resolves the reader's ``read`` scope as it compiles,
    inside the policy snapshot of the statement's fetch, so it reads no revision of
    its own. Each element carries the result's columns and its ``evidence`` links;
    :func:`_latest_from_json` turns it back into a :class:`LatestResult`.
    """

    output_field = models.JSONField()

    def __init__(self, actor: Any, record_type: tuple[str, str | None]) -> None:
        super().__init__()
        self.actor = actor
        self.record_type = record_type

    def as_sql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        model = _result_model()
        app_label, model_name = self.record_type
        record = {"content_type__app_label": app_label, "content_type__model": model_name}
        # Each row's own record's structurally latest result per key, before the reader's scope applies.
        latest = model._base_manager.filter(**record, object_id=models.OuterRef("object_id")).first_per_group(
            "key", order_by=LATEST_ORDER, limit=1
        )
        scopes = _compiling.get()
        if scopes is None or scopes.actor != self.actor:
            scopes = _Scopes(self.actor)
        readable = model._base_manager.all() if scopes.read is None else scopes.read
        links = (
            _evidence_model()
            ._base_manager.filter(result_id=models.OuterRef("pk"))
            .order_by("pk")
            .values(_item=JSONObject(content_type=models.F("content_type_id"), object_id=models.F("object_id")))
        )
        columns = {field.attname: models.F(field.attname) for field in model._meta.concrete_fields}
        rows = (
            readable.filter(**record, object_id=models.OuterRef("pk"), pk__in=latest.values("pk"))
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
_READABLE = "_checklist_readable"

type Selection = (
    Literal["status", "vector", "projection", "next_blocking", "completion"] | tuple[Literal["category"], str]
)


class ChecklistStatuses(models.Func):
    """Assess one record row's checklist for ``actor``, in one scalar subquery.

    Build it through :meth:`for_rows`, which reads the reader a record queryset
    carries; ``actor`` ``None`` reads through REBAC's ambient scope.

    ``select`` names the output: ``"status"`` (the record's summary),
    ``("category", key)``, ``"next_blocking"`` (the first blocking item that has
    not passed, or ``NULL``), ``"vector"`` (summary and categories as JSON, for
    counts), ``"projection"`` (also each item's status and staleness, for the
    record projection) or ``"completion"`` (the record's content token and whether
    every declared item's latest result is stamped with it, as JSON, for a caller
    that selects the records still to check).
    """

    def __init__(self, model: type[models.Model], *, actor: Any, select: Selection) -> None:
        if not issubclass(model, _mixin()):
            raise TypeError(f"{model._meta.label} does not compose ChecklistMixin.")
        self.checklist: Checklist = model.checklist()
        self.select = select
        target = canonical_model(model) or model
        self.record_type = (target._meta.app_label, target._meta.model_name)
        self.actor = actor
        self.items = self.checklist.category_items(select[1]) if isinstance(select, tuple) else self.checklist.items
        self.retired = select in ("status", "vector", "projection")
        self.projection = select == "projection"
        revision = model.checklist_revision_expression()
        if revision is None:
            revision = models.Value("", output_field=models.CharField())
        read = self._current if select == "completion" else self._item
        sources: list[Any] = [revision, self._record_readable(), *(read(item.key) for item in self.items)]
        if self.retired:
            sources.append(self._retired_status())
        output: models.Field = (
            models.JSONField()
            if select in ("vector", "projection", "completion")
            else models.CharField(null=select == "next_blocking")
        )
        super().__init__(*sources, output_field=output)

    @classmethod
    def for_rows(cls, rows: models.QuerySet[Any], select: Selection) -> ChecklistStatuses:
        """Assess ``rows``' records for the reader the queryset carries."""

        return cls(rows.model, actor=relation_actor(rows), select=select)

    def _results(self, record: str = "pk") -> Any:
        """The record's results, correlated by its content type's natural key so building reads no rows."""

        app_label, model_name = self.record_type
        return _result_model()._base_manager.filter(
            content_type__app_label=app_label,
            content_type__model=model_name,
            object_id=models.OuterRef(record),
        )

    def _record_readable(self) -> models.Expression:
        """Whether the reader may read the record's results: every result of a record shares it."""

        return _ReadGate(self.actor, "record", self.record_type)

    def _shown(self) -> models.Q:
        """A result row the reader may read: the record's results are readable and the row itself is."""

        return models.Q(_InputColumn(_INPUT, _READABLE, models.BooleanField())) & models.Q(
            _ReadGate(self.actor, "result", self.record_type)
        )

    def _fresh(self) -> models.Q:
        """Recorded against the record's current token; a NULL token is never current."""

        token = _InputColumn(_INPUT, _REVISION, models.CharField())
        return models.Q(Exact(models.F("revision"), token)) & models.Q(IsNull(token, False))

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

        latest = (
            self._results("object_id")
            .exclude(key__in=self.checklist.keys)
            .first_per_group("key", order_by=LATEST_ORDER, limit=1)
        )
        strength = models.Case(
            *(models.When(status=status, then=models.Value(rank)) for rank, status in enumerate(ATTENTION_STATUSES)),
            output_field=models.IntegerField(),
        )
        alerting = (
            self._results()
            .exclude(key__in=self.checklist.keys)
            .filter(self._shown(), status__in=ATTENTION_STATUSES, pk__in=latest.values("pk"))
            .annotate(_strength=strength)
            .order_by("_strength")
        )
        for key, replacements in sorted(self.checklist.supersessions.items()):
            if replacements:
                complete = reduce(and_, (models.Q(self._current(item, record="object_id")) for item in replacements))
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
        if self.select == "completion":
            return self._completion()
        items, retired, stale = self._columns()
        if isinstance(self.select, tuple):
            return self._category(items)
        if self.select == "next_blocking":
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
        if self.select == "status":
            return summary
        fields: dict[str, Any] = {"status": summary}
        if categories := self._categories(items):
            fields["categories"] = JSONObject(**categories)
        if self.select == "projection" and self.items:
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
        token = _compiling.set(_Scopes(self.actor))
        try:
            return self._compiled(compiler, connection)
        finally:
            _compiling.reset(token)

    def _compiled(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        quote = connection.ops.quote_name
        revision, readable, *sources = self.get_source_expressions()
        revision_sql, revision_params = compiler.compile(revision)
        readable_sql, readable_params = compiler.compile(readable)
        names = [f"i{index}" for index in range(len(self.items))]
        if self.retired:
            names.append("r")
        compiled = [compiler.compile(source) for source in sources]
        output_sql, output_params = compiler.compile(self._output().resolve_expression(compiler.query))
        # PostgreSQL otherwise flattens each derived input into its readers and
        # repeats the record's token, its read and every item read per reference.
        keep = " OFFSET 0" if connection.vendor == "postgresql" else ""
        columns = ", ".join(f"{sql} AS {quote(name)}" for (sql, _params), name in zip(compiled, names, strict=True))
        if self.select == "completion":
            # The caller compares the token it reads here, so it is never computed a second time.
            columns = ", ".join(filter(None, (columns, f"{quote(_INPUT)}.{quote(_REVISION)}")))
        sql = (
            f"(SELECT {output_sql} FROM (SELECT {columns or 'NULL AS ' + quote('_')} FROM "
            f"(SELECT {revision_sql} AS {quote(_REVISION)}, {readable_sql} AS {quote(_READABLE)}{keep}) "
            f"AS {quote(_INPUT)}{keep}) AS {quote(_ITEMS)})"
        )
        params = (
            *output_params,
            *(param for _sql, params in compiled for param in params),
            *revision_params,
            *readable_params,
        )
        return sql, params


@dataclass(frozen=True)
class LatestResult:
    """A record's latest readable result for one item, with the records that produced it.

    Every evidence reference is readable by the reader the result was read for:
    one hidden link would have hidden the result (``checklists/result#read``).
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

    ``complete`` means every declared item has a readable result; ``stale``
    that a readable current result predates the record's content. Items list
    the declared items in order, then retired keys whose result needs attention.
    """

    status: str
    detail: str
    complete: bool
    stale: bool
    groups: tuple[ChecklistGroupAssessment, ...]
    items: tuple[ChecklistItemAssessment, ...]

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
    )


class ChecklistResultQuerySet[ResultT: ChecklistResult](AppendOnlyQuerySet[ResultT], AngeeQuerySet[ResultT]):
    """Results are recorded once, through :meth:`ChecklistResultManager.record`."""

    def for_record(self, record: models.Model) -> Self:
        """Return the results on one record, keyed by its canonical generic target."""

        return self.filter(**generic_target(record).lookups(self.model, "record"))


_ChecklistResultManagerBase = AngeeManager.from_queryset(ChecklistResultQuerySet)


class StaleChecklistRevision(ValidationError):
    """The evaluated checklist inputs are no longer current."""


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
    ) -> ResultT:
        """Record one result for item ``key`` on ``record`` under the ambient actor.

        The key must be declared by the record's checklist, and ``status`` must be
        an outcome of :class:`~angee.checklists.contracts.ChecklistStatus`: ``not_checked``
        is the absence of a result, never one. Each evidence record must be of a type
        the recording addon declares on ``checklists/evidence``, and readable by the
        recording actor; actorless recording requires a named system context. The
        result's own ``create`` gate requires the record type's declared write.

        With ``revision``, the token the caller read its facts at, the recorder locks
        the record through its lock owner, compares the canonical token and appends, as
        :meth:`record_batch` does for a whole checklist; a changed token raises
        :class:`StaleChecklistRevision` and records nothing. Without it the record's
        current token is read here and stored, so the caller holds the record's row
        lock from the reads its check made until this call; otherwise a concurrent
        edit could be stamped as checked content.
        """

        finding = ChecklistFinding(key, status, detail, evidence)
        checklist = self._checklist(record)
        with transaction.atomic():
            self._require_policy(record, "create", (finding,))
            if revision is not None or checklist_completed.has_listeners(type(record)):
                lock_subject_of(record)
            token = self._revision(record)
            if revision is not None and revision != token:
                raise StaleChecklistRevision("The evaluated checklist revision is no longer current.")
            result = self._append(record, checklist, finding, token or "")
            self._announce_completion(record, checklist, token)
            return result

    def announce_completion(self, record: ChecklistMixin) -> bool:
        """Send ``checklist_completed`` after commit when the record's checklist is complete and current.

        The test is the status rule's own: every declared item's latest result is
        stamped with the record's current content token. It is a fact of the
        record, not of a reader, so it reads results under no actor. Every
        recording makes it once it holds the record's row lock, so two recordings
        that commit together cannot each miss the other's result. A caller may
        repeat it for a record whose announcement might have been lost; it takes
        the same lock, so it never announces a token an uncommitted edit is
        leaving, and receivers are idempotent by content. Returns whether the
        signal was scheduled; with no receiver for the record's model it reads
        nothing.
        """

        checklist = self._checklist(record)
        if not checklist_completed.has_listeners(type(record)):
            return False
        with transaction.atomic():
            lock_subject_of(record)
            return self._announce_completion(record, checklist, self._revision(record))

    def latest_results(self, record: ChecklistMixin) -> dict[str, ResultT]:
        """Return each declared item's latest result, whoever could read it.

        The structural fact the status rule starts from, for the owner's own
        completion test and for system callers that decide what to evaluate. It
        applies no reader's scope, so its rows are never handed to a reader.
        """

        checklist = self._checklist(record)
        latest = self.model._base_manager.filter(
            **generic_target(record).lookups(self.model, "record"), key__in=checklist.keys,
        ).first_per_group("key", order_by=LATEST_ORDER, limit=1)
        return {result.key: result for result in latest}

    def _announce_completion(self, record: ChecklistMixin, checklist: Checklist, token: str | None) -> bool:
        model = type(record)
        if not token or not checklist.keys or not checklist_completed.has_listeners(model):
            return False
        latest = self.latest_results(record)
        if any(key not in latest or latest[key].revision != token for key in checklist.keys):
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
        return self._allows(record, "target_read") and self._allows(record, "create")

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
        target = generic_target(record).lookups(self.model, "record")
        for finding in findings or (None,):
            fields = {} if finding is None else {
                "key": finding.key, "status": finding.status, "detail": finding.detail,
            }
            candidate = self.model(**target, **fields)
            policy = candidate_relationships(candidate, action)
            if policy is None or not policy.allows(actor, action):
                return False
        return True

    def revision(self, record: ChecklistMixin) -> str | None:
        """Capture the exact canonical read token in the authorized evaluation snapshot."""
        self._checklist(record)
        self._require_policy(record, "target_read")
        return self._revision(record)

    @staticmethod
    def _revision(record: ChecklistMixin) -> str | None:
        model = type(record)
        expression = model.checklist_revision_expression()
        if expression is None:
            return None
        return model._base_manager.filter(pk=record.pk).annotate(
            _checklist_revision=expression,
        ).values_list("_checklist_revision", flat=True).get()

    def record_batch(
        self, record: ChecklistMixin, *, revision: str | None, results: Iterable[ChecklistFinding],
    ) -> tuple[ResultT, ...]:
        """Compare and publish every declared result together.

        The caller captures the revision in the snapshot its evaluators read.
        An evaluator failure is an explicit unresolved finding, so its siblings
        still publish. The caller's reference writers share the subject lock
        or contribute versions/query membership to the canonical revision.
        """
        checklist = self._checklist(record)
        findings = tuple(results)
        self._require_policy(record, "create", findings)
        by_key = {finding.key: finding for finding in findings}
        if len(by_key) != len(findings) or by_key.keys() != set(checklist.keys):
            raise ValidationError({"results": "A batch requires exactly one finding for every declared item."})
        with transaction.atomic():
            lock_subject_of(record)
            self._require_policy(record, "create", findings)
            if revision is None or revision != self._revision(record):
                raise StaleChecklistRevision("The evaluated checklist revision is no longer current.")
            appended = tuple(self._append(record, checklist, by_key[key], revision) for key in checklist.keys)
            self._announce_completion(record, checklist, revision)
            return appended

    def _append(
        self, record: ChecklistMixin, checklist: Checklist, finding: ChecklistFinding, token: str,
    ) -> ResultT:
        if checklist.item(finding.key) is None:
            raise ValidationError({"key": f"{type(record)._meta.label} declares no checklist item {finding.key!r}."})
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
                readable_records([EvidenceReference.of(link) for link in links], [actor])
        elif not is_sudo():
            raise PermissionDenied("Recording a checklist result without an actor requires a named system context.")
        result = self.create(
            key=finding.key,
            status=finding.status,
            detail=finding.detail,
            revision=token,
            **generic_target(record).lookups(self.model, "record"),
        )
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
        """Delete ``record``'s results, with their evidence links, whoever deletes the record.

        Only rows keyed on ``record`` itself: rows a merged-away record keeps under
        its own identity stay. Returns the number of results deleted.
        """

        return self._delete(self.for_record(record))

    def delete_supported_by(self, evidence: models.Model) -> int:
        """Delete every result ``evidence`` supports, with all their links, whoever deletes it.

        A result with several links goes when any one goes: its read depended on
        all of them. Returns the number of results deleted.
        """

        links = _evidence_model()._base_manager.filter(**generic_target(evidence).lookups(_evidence_model(), "record"))
        return self._delete(self.filter(pk__in=links.values("result_id")))

    def _delete(self, rows: ChecklistResultQuerySet[ResultT]) -> int:
        """Delete the selected results through the owner delete, under a named system context.

        The deleter of a record needs no authority on its results. Django's
        collector removes their evidence links through the foreign key in batches,
        and every delete receiver runs: REBAC cleanup, record-edge policy, the
        change publication and the timeline's refresh of the checked record.
        """

        with system_context(reason="checklists.delete"):
            _total, deleted = rows.owner_delete()
        return deleted.get(self.model._meta.label, 0)

    def assess_page(
        self, model: type[models.Model], record_ids: Sequence[Any], *, actor: Any = None,
    ) -> dict[Any, ChecklistAssessment]:
        """Read status, latest results and evidence for the page in one policy snapshot."""
        if not record_ids:
            return {}
        if not issubclass(model, _mixin()):
            raise TypeError(f"{model._meta.label} does not compose ChecklistMixin.")
        scoped = require_rebac_queryset(model, actor=actor) if actor is not None else model._default_manager.all()
        rows = scoped.filter(pk__in=record_ids).order_by()
        target = canonical_model(model) or model
        checklist = model.checklist()
        projected = rows.annotate(
            _statuses=ChecklistStatuses.for_rows(rows, "projection"),
            _latest=_LatestReadable(relation_actor(rows), (target._meta.app_label, target._meta.model_name)),
        ).values_list("pk", "_statuses", "_latest")
        assessments = {
            pk: assessment(checklist, statuses or {}, [_latest_from_json(item) for item in latest or []])
            for pk, statuses, latest in projected
        }
        missing = set(record_ids).difference(assessments)
        if missing:
            assessments.update(dict.fromkeys(missing, assessment(checklist, {}, ())))
        return assessments

    def assess(self, record: ChecklistMixin) -> ChecklistAssessment:
        """Assess one record for the ambient actor through the same rule its list reads."""
        model = type(record)
        return self.assess_page(model, [record.pk])[record.pk]

    def counts(
        self,
        rows: models.QuerySet[Any],
    ) -> tuple[list[tuple[str, int]], list[tuple[str, str, str, int]]]:
        """Count records by summary status and by category and attention status.

        Probe the actor-scoped rows before constructing the status vector. When
        rows exist, one fresh grouped statement reads both sets of counts and
        all current revisions together. The probe supplies no row IDs or status
        data to that statement.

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
        summary: dict[str, int] = {}
        attention: dict[tuple[str, str], int] = {}
        for row in grouped:
            vector = row["_checklist_vector"]
            if not isinstance(vector, dict):
                raise ValueError("The checklist status projection has the wrong shape.")
            summary[vector["status"]] = summary.get(vector["status"], 0) + row["count"]
            for category, status in (vector.get("categories") or {}).items():
                if status in ATTENTION_STATUSES:
                    attention[category, status] = attention.get((category, status), 0) + row["count"]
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
    """The record's summary status, for list cells and the ``checklist_status`` filter."""

    return ChecklistStatuses.for_rows(rows, "status")


def checklist_category_status(rows: models.QuerySet[Any], *, category: str) -> models.Expression:
    """One category's status, for the ``checklist_<category>`` filters."""

    if not rows.model.checklist().category_items(category):
        return models.Value(ChecklistStatus.NOT_APPLICABLE, output_field=models.CharField())
    return ChecklistStatuses.for_rows(rows, ("category", category))


def checklist_next_blocking(rows: models.QuerySet[Any]) -> models.Expression:
    """The first blocking item that has not passed, or ``NULL``: records still blocked filter on it."""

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
    whoever could read the results.
    """

    return ChecklistStatuses.for_rows(rows, "completion")


class ChecklistEvidenceQuerySet(AppendOnlyQuerySet[Any], AngeeQuerySet[Any]):
    """Evidence links are authored once with their result."""


ChecklistEvidenceManager = AngeeManager.from_queryset(ChecklistEvidenceQuerySet)
