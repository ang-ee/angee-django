"""Opted-in document projections shared by indexing and current evidence reads."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, Self, TypedDict, cast

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import models, transaction
from django.db.models.functions import Concat, JSONObject
from django.utils import timezone
from pydantic import ValidationError as OutputValidationError
from pydantic_ai.exceptions import UnexpectedModelBehavior
from rebac.field_backing import canonical_model

from angee.agents.backends import TransientInferenceError
from angee.agents.models import (
    InferenceModelUnavailable,
    InferenceModelUse,
    InferenceOutputError,
)
from angee.base.expressions import TextSHA256
from angee.base.fields.text import DiagnosticTextField
from angee.base.models.identity import public_id_for
from angee.base.querysets import AngeeQuerySet
from angee.integrate.errors import doubling_backoff
from angee.knowledge_graph_pgvector.constants import EMBEDDING_ROLE

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django_stubs_ext import WithAnnotations

    from angee.agents.models import InferenceModel


@dataclass(frozen=True, order=True, slots=True)
class SourceKey:
    model: str
    pk: int

    def model_class(self) -> type[models.Model]:
        return apps.get_model(self.model)

    def content_type(self, using: str) -> ContentType:
        model = self.model_class()
        return ContentType.objects.db_manager(using).get_for_model(canonical_model(model) or model)

    @classmethod
    def from_content_type(cls, content_type: ContentType, pk: int) -> Self:
        return cls(f"{content_type.app_label}.{content_type.model}", pk)


@dataclass(frozen=True, slots=True)
class SearchSourceSpec:
    fields: tuple[str, ...]
    kind: str
    title_field: str
    citation_model: str


@dataclass(frozen=True, slots=True)
class SourceSection:
    field: str
    start: int
    end: int
    heading_path: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    key: SourceKey
    title: str
    body: str
    body_hash: str
    namespace: SourceKey
    embedding_model_id: int | None
    embedding_deployment: str
    citation_model: str
    citation_id: str
    kind: str
    sections: tuple[SourceSection, ...]

    def index_input(self) -> dict[str, Any]:
        return {
            "body_hash": self.body_hash,
            "title": self.title,
            "namespace": [self.namespace.model, self.namespace.pk],
            "embedding_model": self.embedding_model_id,
            "embedding_deployment": self.embedding_deployment,
        }


class SearchEmbedding(TypedDict):
    _search_embedding: int | None


class SearchProjection(SearchEmbedding):
    _search_title: str
    _search_body: str
    _search_namespace: int
    _search_body_hash: str


def deployment_fingerprint(model: InferenceModel) -> str:
    """Hash the non-secret inference deployment contract used to produce evidence."""

    deployment = model.deployment_identity(include_embedding_input=True)
    identity = json.dumps(deployment, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()


def embedding_deployments(
    model_ids: Iterable[int],
    *,
    using: str,
    lock: bool = False,
    admit: bool = True,
) -> dict[int, tuple[InferenceModel, str]]:
    """Resolve selected embedding deployments and optionally admit them for provider calls."""

    if not (ids := sorted(set(model_ids))):
        return {}
    rows = (
        apps.get_model("agents", "InferenceModel")
        .objects.using(using)
        .system_context(reason="knowledge_graph_pgvector.selected_deployment")
        .filter(pk__in=ids)
        .select_related("provider")
        .order_by("pk")
    )
    if lock:
        rows = rows.select_for_update(of=("self", "provider"))
    deployments: dict[int, tuple[InferenceModel, str]] = {}
    for model in rows:
        try:
            if admit:
                model.require_approved(EMBEDDING_ROLE)
                model.require_capability({InferenceModelUse.EMBEDDING})
            deployments[model.pk] = (model, deployment_fingerprint(model))
        except InferenceModelUnavailable, PermissionDenied, ValueError, ImproperlyConfigured:
            continue
    return deployments


INDEX_TASK_RETRIES = 3


class IndexRetry(TransientInferenceError):
    """A transient provider failure with a persisted, short-delay retry deadline."""

    def __init__(self, retry_at: datetime, error: TransientInferenceError) -> None:
        super().__init__(str(error), diagnostic=error.diagnostic)
        # Exception pickling reconstructs this subclass from its positional arguments.
        self.args = (retry_at, error)
        self.retry_at = retry_at
        self.error = error

    def __str__(self) -> str:
        return str(self.error)


class IndexState(models.Model):
    """Track the embedding index failures on the source that owns the input.

    The exact input snapshot invalidates a failure when source or selection
    changes. Invalid output completes that input with an error; other failures
    wait with doubling backoff, capped at one day.
    """

    index_failure = models.JSONField(default=dict, blank=True, editable=False)
    index_attempts = models.PositiveIntegerField(default=0, editable=False)
    index_retry_at = models.DateTimeField(null=True, blank=True, editable=False)
    index_error = DiagnosticTextField(blank=True, default="")

    class Meta:
        abstract = True

    @staticmethod
    def index_due(**snapshot: Any) -> models.Q:
        return (
            models.Q(index_attempts=0)
            | ~models.Q(index_failure=JSONObject(**snapshot))
            | models.Q(index_retry_at__lte=timezone.now())
        )

    @staticmethod
    def cleared_index_failure() -> dict[str, Any]:
        return {"index_failure": {}, "index_attempts": 0, "index_retry_at": None, "index_error": ""}

    def record_index_failure(self, snapshot: dict[str, Any], error: Exception) -> IndexRetry | None:
        """Persist the failure and return the eligible short-delay retry signal."""

        using = self._state.db
        with transaction.atomic(using=using):
            rows = cast(AngeeQuerySet[Self], type(self)._default_manager.using(using)).filter(pk=self.pk)
            row = rows.lock_if_supported(no_key=True).first()
            if row is None:
                return None
            attempts = row.index_attempts + 1 if row.index_failure == snapshot else 1
            invalid_output = isinstance(error, (OutputValidationError, InferenceOutputError, UnexpectedModelBehavior))
            retry_at = None if invalid_output else timezone.now() + doubling_backoff(attempts, cap=timedelta(days=1))
            rows.update(
                index_failure=snapshot,
                index_attempts=attempts,
                index_retry_at=retry_at,
                index_error=type(error).__name__,
            )
        if retry_at is not None and isinstance(error, TransientInferenceError) and attempts <= INDEX_TASK_RETRIES:
            return IndexRetry(retry_at, error)
        return None


class SearchSourceMixin(models.Model):
    """Declare a readable document on a composed source without storing a copy."""

    search_source: ClassVar[SearchSourceSpec]
    search_source_label: ClassVar[str]
    search_namespace_model: ClassVar[str]
    search_namespace_field: ClassVar[str]
    search_selection_prefix: ClassVar[str] = ""
    search_change_fields: ClassVar[frozenset[str]] = frozenset()
    search_namespace_change_fields: ClassVar[frozenset[str]] = frozenset()
    search_config_fields: ClassVar[frozenset[str]] = frozenset({"embedding_model"})

    @classmethod
    def search_watches(cls) -> frozenset[str]:
        """Observe this participant's declared source fields and own selection changes."""

        namespace = (
            cls._meta.pk if cls.search_namespace_field == "pk" else cls._meta.get_field(cls.search_namespace_field)
        )
        assert isinstance(namespace, models.Field)
        fields = {
            *cls.search_source.fields,
            cls.search_source.title_field,
            *cls.search_change_fields,
            namespace.name,
            namespace.attname,
        }
        if not cls.search_selection_prefix:
            fields.update(cls.search_config_fields)
        return frozenset(fields)

    @classmethod
    def search_namespace_watches(cls) -> frozenset[str]:
        return cls.search_namespace_change_fields | cls.search_config_fields

    class Meta:
        abstract = True

    @classmethod
    def search_selection(cls, rows: AngeeQuerySet[Self]) -> AngeeQuerySet[Self]:
        """Filter the current reader's rows to live, opted-in sources."""

        raise NotImplementedError

    @classmethod
    def search_rows(cls, *, using: str | None = None) -> AngeeQuerySet[Self]:
        """Scope eagerly before supplying any subquery to internal evidence reads."""

        rows = cls._default_manager.using(using)
        if not isinstance(rows, AngeeQuerySet):
            raise ImproperlyConfigured(f"{cls._meta.label} does not have a source authorization queryset.")
        return cls.search_selection(rows.with_action("read")).scoped_for_aggregate()

    @classmethod
    def search_queryset(
        cls, rows: AngeeQuerySet[Self] | None = None,
    ) -> AngeeQuerySet[WithAnnotations[Self, SearchProjection]]:
        """Apply the canonical document/selection projection to actor-bound rows."""

        if rows is None:
            rows = cls.search_rows()
        rows = cls.search_content(rows)
        fields = [models.F(f"_search_field_{index}") for index in range(len(cls.search_source.fields))]
        body = (
            fields[0]
            if len(fields) == 1
            else Concat(
                *(
                    expression
                    for index, field in enumerate(fields)
                    for expression in ((models.Value("\n\n"), field) if index else (field,))
                ),
                output_field=models.TextField(),
            )
        )
        return (
            cls.search_config(rows)
            .annotate(
                _search_title=models.F(cls.search_source.title_field),
                _search_body=body,
                _search_namespace=models.F(cls.search_namespace_field),
            )
            .annotate(_search_body_hash=cls.search_revision())
        )

    @classmethod
    def search_config(cls, rows: AngeeQuerySet[Self]) -> AngeeQuerySet[WithAnnotations[Self, SearchEmbedding]]:
        prefix = cls.search_selection_prefix
        return rows.annotate(
            _search_embedding=models.F(f"{prefix}embedding_model_id"),
        )

    @classmethod
    def search_content(cls, rows: AngeeQuerySet[Self]) -> AngeeQuerySet[Self]:
        return rows.annotate(
            **{f"_search_field_{index}": models.F(field) for index, field in enumerate(cls.search_source.fields)}
        )

    @classmethod
    def search_revision(cls) -> models.Expression:
        return TextSHA256("_search_body")

    def search_sections(self) -> tuple[SourceSection, ...]:
        start = 0
        sections = []
        for index, field in enumerate(self.search_source.fields):
            end = start + len(getattr(self, f"_search_field_{index}"))
            sections.append(SourceSection(field, start, end))
            start = end + 2
        return tuple(sections)

    @classmethod
    def search_lock(cls, key: SourceKey, namespace: SourceKey, *, using: str) -> None:
        """Serialize publishing with updates to the source and its selection owner."""

        for model, pk in dict.fromkeys(((namespace.model_class(), namespace.pk), (cls, key.pk))):
            list(model._base_manager.using(using).filter(pk=pk).order_by().select_for_update())

    @classmethod
    def index_state_model(cls) -> type[IndexState]:
        """Return the installed source type after verifying its index-state contract."""

        if not issubclass(cls, IndexState):
            raise ImproperlyConfigured(f"Invalid search source declaration on {cls._meta.label}.")
        return cls

    @classmethod
    def search_snapshot(
        cls, row: WithAnnotations[Self, SearchProjection], *, embedding_deployment: str = "",
    ) -> SourceSnapshot:
        """Read the exact projection used by the live SQL filter."""

        spec = cls.search_source
        return SourceSnapshot(
            key=SourceKey(cls._meta.label_lower, row.pk),
            title=row._search_title,
            body=row._search_body,
            body_hash=row._search_body_hash,
            namespace=SourceKey(cls.search_namespace_model, row._search_namespace),
            embedding_model_id=row._search_embedding,
            embedding_deployment=embedding_deployment,
            citation_model=spec.citation_model,
            citation_id=public_id_for(apps.get_model(spec.citation_model), row.pk),
            kind=spec.kind,
            sections=row.search_sections(),
        )


def source_models() -> dict[str, type[SearchSourceMixin]]:
    """Discover owning classes once per operation through Django's installed registry."""

    participants: dict[str, type[SearchSourceMixin]] = {}
    citations = set()
    for model in sorted(apps.get_models(), key=lambda item: item._meta.label_lower):
        if not issubclass(model, SearchSourceMixin):
            continue
        label = model._meta.label_lower
        if label != model.search_source_label:
            continue  # An MTI child inherits its owning participant's declaration.
        spec = model.search_source
        if (
            not spec.fields
            or len(set(spec.fields)) != len(spec.fields)
            or any(not field or len(field) > 64 for field in spec.fields)
            or not spec.kind
            or not spec.title_field
            or canonical_model(model) is not apps.get_model(spec.citation_model)
            or spec.citation_model in citations
        ):
            raise ImproperlyConfigured(f"Invalid search source declaration on {model._meta.label}.")
        model.index_state_model()
        participants[label] = model
        citations.add(spec.citation_model)
    return participants


def source_for_citation(model: str) -> type[SearchSourceMixin]:
    candidates = source_models()
    if model in candidates:
        return candidates[model]
    return next(candidate for candidate in candidates.values() if candidate.search_source.citation_model == model)


def snapshots_for(keys: Iterable[SourceKey], *, using: str | None = None) -> dict[SourceKey, SourceSnapshot]:
    """Batch canonical snapshots, with permissions fixed to the calling actor."""

    by_model: dict[str, list[int]] = defaultdict(list)
    for key in keys:
        by_model[key.model].append(key.pk)
    result = {}
    for label, cls in source_models().items():
        if label not in by_model:
            continue
        rows = cls.search_queryset(cls.search_rows(using=using).filter(pk__in=by_model[label])).order_by()
        sources = list(rows)
        embedding = embedding_deployments(
            (row._search_embedding for row in sources if row._search_embedding is not None),
            using=rows.db,
            admit=False,
        )
        for row in sources:
            model_id = row._search_embedding
            deployment = embedding.get(model_id) if model_id is not None else None
            snapshot = cls.search_snapshot(row, embedding_deployment=deployment[1] if deployment else "")
            result[snapshot.key] = snapshot
    return result
