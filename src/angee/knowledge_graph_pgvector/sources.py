"""Opted-in document projections shared by indexing and current evidence reads."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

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
    TEXT_INFERENCE_MODEL_USES,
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
from angee.knowledge_graph_pgvector.extraction import EXTRACTION_ROLE

if TYPE_CHECKING:
    from collections.abc import Iterable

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
class GraphSourceSpec:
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
    extraction_model_id: int | None
    extraction_deployment: str
    kinds: tuple[str, ...]
    citation_model: str
    citation_id: str
    kind: str
    sections: tuple[SourceSection, ...]
    updated_at: datetime

    def index_input(self) -> dict[str, Any]:
        return {
            "body_hash": self.body_hash,
            "title": self.title,
            "namespace": [self.namespace.model, self.namespace.pk],
            "embedding_model": self.embedding_model_id,
            "embedding_deployment": self.embedding_deployment,
            "extraction_model": self.extraction_model_id,
            "extraction_deployment": self.extraction_deployment,
            "kinds": list(self.kinds),
        }


def deployment_fingerprint(model: InferenceModel) -> str:
    """Hash the non-secret inference deployment contract used to produce evidence."""

    deployment = model.deployment_identity(include_embedding_input=True)
    identity = json.dumps(deployment, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()


def deployment_is_usable(model: InferenceModel, *, role: str) -> bool:
    """Ask Agents whether this deployment may currently serve this role."""

    try:
        model.require_approved(role)
        uses = {InferenceModelUse.EMBEDDING} if role == EMBEDDING_ROLE else TEXT_INFERENCE_MODEL_USES
        model.require_capability(uses)
    except InferenceModelUnavailable, PermissionDenied, ValueError, ImproperlyConfigured:
        return False
    return True


def admitted_deployments(
    model_ids: Iterable[int],
    *,
    using: str,
    role: str,
    lock: bool = False,
    admit: bool = True,
) -> dict[int, tuple[InferenceModel, str]]:
    """Resolve only the deployment IDs selected by an already-scoped source query."""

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
    deployments = {}
    for model in rows:
        try:
            if admit and not deployment_is_usable(model, role=role):
                continue
            deployments[model.pk] = (model, deployment_fingerprint(model))
        except InferenceModelUnavailable, PermissionDenied, ValueError, ImproperlyConfigured:
            continue
    return deployments


INDEX_TASK_RETRIES = 3


class IndexRetry(TransientInferenceError):
    """A transient provider failure with a persisted, short-delay retry deadline."""

    def __init__(self, retry_at: datetime, error: TransientInferenceError) -> None:
        super().__init__(retry_at, error)
        self.retry_at = retry_at
        self.error = error

    def __str__(self) -> str:
        return str(self.error)


class IndexState(models.Model):
    """Failure state shared by the owning page index and passage graph work.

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


class GraphSourceMixin(models.Model):
    """Declare a readable document on a composed source without storing a copy."""

    graph_source: ClassVar[GraphSourceSpec]
    graph_source_label: ClassVar[str]
    graph_namespace_model: ClassVar[str]
    graph_namespace_field: ClassVar[str]
    graph_selection_prefix: ClassVar[str] = ""
    graph_change_fields: ClassVar[frozenset[str]] = frozenset()
    graph_namespace_change_fields: ClassVar[frozenset[str]] = frozenset()
    graph_config_fields: ClassVar[frozenset[str]] = frozenset(
        {
            "embedding_model",
            "extraction_model",
            "graph_entity_kinds",
        }
    )

    @classmethod
    def graph_watches(cls) -> frozenset[str]:
        """Observe this participant's declared source fields and own selection changes."""

        namespace = (
            cls._meta.pk if cls.graph_namespace_field == "pk" else cls._meta.get_field(cls.graph_namespace_field)
        )
        assert isinstance(namespace, models.Field)
        fields = {
            *cls.graph_source.fields,
            cls.graph_source.title_field,
            *cls.graph_change_fields,
            namespace.name,
            namespace.attname,
        }
        if not cls.graph_selection_prefix:
            fields.update(cls.graph_config_fields)
        return frozenset(fields)

    @classmethod
    def graph_namespace_watches(cls) -> frozenset[str]:
        return cls.graph_namespace_change_fields | cls.graph_config_fields

    class Meta:
        abstract = True

    @classmethod
    def graph_selection(cls, rows: AngeeQuerySet[Self]) -> AngeeQuerySet[Self]:
        """Filter the current reader's rows to live, opted-in sources."""

        raise NotImplementedError

    @classmethod
    def graph_rows(cls, *, using: str | None = None) -> AngeeQuerySet[Self]:
        """Scope eagerly before supplying any subquery to internal evidence reads."""

        return cls.graph_selection(cls._default_manager.using(using).with_action("read")).scoped_for_aggregate()

    @classmethod
    def graph_queryset(cls, rows: AngeeQuerySet[Self] | None = None) -> AngeeQuerySet[Self]:
        """Apply the canonical document/selection projection to actor-bound rows."""

        if rows is None:
            rows = cls.graph_rows()
        rows = cls.graph_content(rows)
        fields = [models.F(f"_graph_field_{index}") for index in range(len(cls.graph_source.fields))]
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
            cls.graph_config(rows)
            .annotate(
                _graph_title=models.F(cls.graph_source.title_field),
                _graph_body=body,
                _graph_namespace=models.F(cls.graph_namespace_field),
                _graph_updated_at=models.F("updated_at"),
            )
            .annotate(_graph_body_hash=cls.graph_revision())
        )

    @classmethod
    def graph_config(cls, rows: AngeeQuerySet[Self]) -> AngeeQuerySet[Self]:
        prefix = cls.graph_selection_prefix
        return rows.annotate(
            _graph_embedding=models.F(f"{prefix}embedding_model_id"),
            _graph_extraction=models.F(f"{prefix}extraction_model_id"),
            _graph_kinds=models.F(f"{prefix}graph_entity_kinds"),
        )

    @classmethod
    def graph_content(cls, rows: AngeeQuerySet[Self]) -> AngeeQuerySet[Self]:
        return rows.annotate(
            **{f"_graph_field_{index}": models.F(field) for index, field in enumerate(cls.graph_source.fields)}
        )

    @classmethod
    def graph_revision(cls) -> models.Expression:
        return TextSHA256("_graph_body")

    def graph_sections(self) -> tuple[SourceSection, ...]:
        start = 0
        sections = []
        for index, field in enumerate(self.graph_source.fields):
            end = start + len(getattr(self, f"_graph_field_{index}"))
            sections.append(SourceSection(field, start, end))
            start = end + 2
        return tuple(sections)

    @classmethod
    def graph_lock(cls, key: SourceKey, namespace: SourceKey, *, using: str) -> None:
        """Serialize publishing with updates to the source and its selection owner."""

        for model, pk in dict.fromkeys(((namespace.model_class(), namespace.pk), (cls, key.pk))):
            list(model._base_manager.using(using).filter(pk=pk).order_by().select_for_update())

    def graph_snapshot(
        self,
        *,
        embedding_deployment: str = "",
        extraction_deployment: str = "",
    ) -> SourceSnapshot:
        """Read the exact projection used by the live SQL filter."""

        spec = self.graph_source
        return SourceSnapshot(
            key=SourceKey(self._meta.label_lower, self.pk),
            title=self._graph_title,
            body=self._graph_body,
            body_hash=self._graph_body_hash,
            namespace=SourceKey(self.graph_namespace_model, self._graph_namespace),
            embedding_model_id=self._graph_embedding,
            embedding_deployment=embedding_deployment,
            extraction_model_id=self._graph_extraction,
            extraction_deployment=extraction_deployment,
            kinds=tuple(self._graph_kinds),
            citation_model=spec.citation_model,
            citation_id=public_id_for(apps.get_model(spec.citation_model), self.pk),
            kind=spec.kind,
            sections=self.graph_sections(),
            updated_at=self._graph_updated_at,
        )


def source_models() -> dict[str, type[GraphSourceMixin]]:
    """Discover owning classes once per operation through Django's installed registry."""

    participants = {}
    citations = set()
    for model in sorted(apps.get_models(), key=lambda item: item._meta.label_lower):
        if not issubclass(model, GraphSourceMixin):
            continue
        label = model._meta.label_lower
        if label != model.graph_source_label:
            continue  # An MTI child inherits its owning participant's declaration.
        spec = model.graph_source
        if (
            not issubclass(model, IndexState)
            or not spec.fields
            or len(set(spec.fields)) != len(spec.fields)
            or any(not field or len(field) > 64 for field in spec.fields)
            or not spec.kind
            or not spec.title_field
            or canonical_model(model) is not apps.get_model(spec.citation_model)
            or spec.citation_model in citations
        ):
            raise ImproperlyConfigured(f"Invalid graph source declaration on {model._meta.label}.")
        participants[label] = model
        citations.add(spec.citation_model)
    return participants


def source_for_citation(model: str) -> type[GraphSourceMixin]:
    candidates = source_models()
    if model in candidates:
        return candidates[model]
    return next(candidate for candidate in candidates.values() if candidate.graph_source.citation_model == model)


def snapshots_for(keys: Iterable[SourceKey], *, using: str | None = None) -> dict[SourceKey, SourceSnapshot]:
    """Batch canonical snapshots, with permissions fixed to the calling actor."""

    by_model: dict[str, list[int]] = defaultdict(list)
    for key in keys:
        by_model[key.model].append(key.pk)
    result = {}
    for label, cls in source_models().items():
        if label not in by_model:
            continue
        rows = cls.graph_queryset(cls.graph_rows(using=using).filter(pk__in=by_model[label])).order_by()
        sources = list(rows)
        embedding = admitted_deployments(
            (row._graph_embedding for row in sources if row._graph_embedding is not None),
            using=rows.db,
            role=EMBEDDING_ROLE,
            admit=False,
        )
        extraction = admitted_deployments(
            (row._graph_extraction for row in sources if row._graph_extraction is not None),
            using=rows.db,
            role=EXTRACTION_ROLE,
            admit=False,
        )
        for row in sources:
            snapshot = row.graph_snapshot(
                embedding_deployment=embedding.get(row._graph_embedding, (None, ""))[1],
                extraction_deployment=extraction.get(row._graph_extraction, (None, ""))[1],
            )
            result[snapshot.key] = snapshot
    return result
