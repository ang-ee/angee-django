"""Incremental passage indexing and fenced embedding writes."""

from __future__ import annotations

import hashlib
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from itertools import batched
from typing import TYPE_CHECKING, Any, Self

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import connections, models, transaction
from django.db.models.functions import Coalesce, JSONArray
from django.utils import timezone
from rebac import system_context
from semantic_text_splitter import MarkdownSplitter

from angee.agents.models import InferenceModelUse
from angee.base.expressions import search_vector
from angee.base.managers import AngeeManager
from angee.base.querysets import AngeeQuerySet
from angee.jobs.enqueue import enqueue_task
from angee.knowledge_graph_pgvector.checks import require_database
from angee.knowledge_graph_pgvector.constants import (
    CHUNK_FILL_DIVISOR,
    CHUNK_OVERLAP_DIVISOR,
    EMBED_BATCH,
    EMBED_SOURCE_TASK,
    EMBEDDING_ROLE,
    MIN_CHUNK_BYTES,
    PASSAGE_BYTES,
    PASSAGE_OVERLAP,
    RECONCILE_BATCH,
    RECONCILE_SECONDS,
)
from angee.knowledge_graph_pgvector.sources import (
    SearchProjection,
    SearchSourceMixin,
    SourceKey,
    SourceSection,
    SourceSnapshot,
    embedding_deployments,
    snapshots_for,
    source_models,
)

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

    from angee.knowledge_graph_pgvector.models import Passage, PassageEmbedding
    from angee.knowledge_graph_pgvector.sources import IndexState


def _record_current_failure(
    owner: IndexState,
    source: SourceSnapshot,
    failure: dict[str, Any],
    error: Exception,
    *,
    using: str,
) -> None:
    """Publish failure only while the same source input still owns the work."""

    with transaction.atomic(using=using):
        source_models()[source.key.model].search_lock(source.key, source.namespace, using=using)
        current = snapshots_for((source.key,), using=using).get(source.key)
        if current is None or current.index_input() != source.index_input():
            return
        retry = owner.record_index_failure(failure, error)
    if retry is not None:
        raise retry from error


def _namespace_fields(namespace: SourceKey, using: str) -> dict[str, int]:
    return {"namespace_content_type_id": namespace.content_type(using).pk, "namespace_id": namespace.pk}


def _source_fields(source: SourceSnapshot, using: str) -> dict[str, Any]:
    return {
        "source_content_type_id": SourceKey(source.citation_model, source.key.pk).content_type(using).pk,
        "source_id": source.key.pk,
        **_namespace_fields(source.namespace, using),
        "source_body_hash": source.body_hash,
        "source_title": source.title,
        "embedding_model_id": source.embedding_model_id,
        "embedding_deployment": source.embedding_deployment,
    }


def _deployment_expression(selection: str, deployments: dict[int, Any]) -> models.Case:
    # Fence the ORM projection against a catalogue edit concurrent with SQL
    # compilation. Backend defaults are resolved by deployment_identity().
    def condition(model: Any) -> dict[str, Any]:
        return {
            f"{selection}_id": model.pk,
            f"{selection}__name": model.name,
            f"{selection}__config": model.config,
            f"{selection}__model_use": model.model_use,
            f"{selection}__provider_id": model.provider_id,
            f"{selection}__provider__backend_class": model.provider.backend_class,
            f"{selection}__provider__base_url": model.provider.base_url,
            f"{selection}__provider__config": model.provider.config,
        }

    return models.Case(
        models.When(**{f"{selection}_id__isnull": True}, then=models.Value("")),
        *(
            models.When(**condition(model), then=models.Value(fingerprint))
            for model, fingerprint in deployments.values()
        ),
        output_field=models.CharField(),
    )


class SourceRevisionProjection(SearchProjection):
    _search_embedding_deployment: str
    _search_embedding_or_absent: int


def _source_projection(
    source: type[SearchSourceMixin],
    rows: AngeeQuerySet[SearchSourceMixin],
) -> tuple[AngeeQuerySet[WithAnnotations[SearchSourceMixin, SourceRevisionProjection]], set[tuple[int, str]]]:
    selected = source.search_config(rows).order_by().values_list("_search_embedding", flat=True).distinct()
    embedding = embedding_deployments((pk for pk in selected if pk is not None), using=rows.db, admit=False)
    projected = source.search_queryset(rows).annotate(
        _search_embedding_deployment=_deployment_expression(
            f"{source.search_selection_prefix}embedding_model", embedding
        ),
    ).alias(
        _search_embedding_or_absent=Coalesce(
            "_search_embedding", models.Value(-1), output_field=models.BigIntegerField(),
        )
    )
    return projected, {(pk, fingerprint) for pk, (_, fingerprint) in embedding.items()}


_SOURCE_REVISION = (
    ("source_body_hash", "_search_body_hash"),
    ("source_title", "_search_title"),
    ("namespace_id", "_search_namespace"),
    ("embedding_deployment", "_search_embedding_deployment"),
)


@dataclass(frozen=True, slots=True)
class PassageReadScope[T: Passage]:
    """Actor-bound passage predicates and the source declarations that produced them."""

    passages: PassageQuerySet[T]
    sources: dict[int, type[SearchSourceMixin]]
    deployments: frozenset[tuple[int, str]]

    def read_evidence(self) -> Self:
        """Allow internal passage reads after binding source permissions to the caller."""
        return replace(
            self,
            passages=self.passages.system_context(reason="knowledge_graph_pgvector.retrieve_passages"),
        )


class PassageQuerySet[T: Passage](AngeeQuerySet[T]):
    """Read revision-matched evidence through source permissions before ranking."""

    def current_readable(
        self, *, source_models: tuple[str, ...] = (), vault_ids: tuple[int, ...] = (),
    ) -> PassageQuerySet[T]:
        """Fix source permissions to the requesting actor without elevating Passage access.

        The evidence reader must evaluate these predicates in its own named
        system block; ordinary reads and mutations remain subject to REBAC.
        """

        return self.readable_scope(source_models=source_models, vault_ids=vault_ids).passages

    def readable_scope(
        self, *, source_models: tuple[str, ...] = (), vault_ids: tuple[int, ...] = (),
    ) -> PassageReadScope[T]:
        """Bind eligible source models and selected deployments for one read."""

        predicates = models.Q(pk__in=[])
        sources = {}
        deployments = set()
        for source in search_source_models(source_models):
            if vault_ids and source.search_namespace_model != "knowledge.vault":
                continue
            rows = source.search_rows(using=self.db)
            if vault_ids:
                rows = rows.filter(**{f"{source.search_namespace_field}__in": vault_ids})
            live, selected = _source_projection(source, rows)
            deployments.update(selected)
            live = live.filter(pk=models.OuterRef("source_id")).order_by()
            comparisons = {annotation: models.OuterRef(field) for field, annotation in _SOURCE_REVISION}
            comparisons["_search_embedding_or_absent"] = models.OuterRef("_embedding_model_or_absent")
            citation_type_id = SourceKey(source.search_source.citation_model, 0).content_type(self.db).pk
            sources[citation_type_id] = source
            namespace = SourceKey(source.search_namespace_model, 0)
            pointer = models.Q(
                source_content_type_id=citation_type_id,
                namespace_content_type_id=namespace.content_type(self.db).pk,
            )
            live = live.filter(**comparisons)
            predicates |= pointer & models.Q(models.Exists(live))
        passages = self.alias(
            _embedding_model_or_absent=Coalesce(
                "embedding_model_id", models.Value(-1), output_field=models.BigIntegerField(),
            ),
        ).filter(predicates)
        return PassageReadScope(passages, sources, frozenset(deployments))


def search_source_models(labels: tuple[str, ...] = ()) -> tuple[type[SearchSourceMixin], ...]:
    return tuple(
        source
        for label, source in source_models().items()
        if not labels or label in labels or source.search_source.citation_model in labels
    )


_PassageManager = AngeeManager.from_queryset(PassageQuerySet)


class PassageManager[T: Passage](_PassageManager[T]):
    """Own contextual chunking, identity-preserving diffs and bounded indexing."""

    def passages(
        self,
        source: SourceSnapshot,
        *,
        max_input_tokens: int | None = None,
        prior: list[T] | None = None,
    ) -> list[T]:
        budget = min(PASSAGE_BYTES, max_input_tokens) if max_input_tokens else PASSAGE_BYTES
        rows: list[T] = []
        metadata = _source_fields(source, self.db)
        sections = (
            source.sections
            if prior is None
            else tuple(SourceSection(row.field, row.start, row.end, tuple(row.heading_path)) for row in prior)
        )
        for index, section in enumerate(sections):
            body = source.body[section.start : section.end]
            if prior is not None and self._fits(prior[index], source, budget):
                chunks = [(0, body)]
            else:
                chunks = self._split(source, section, budget)
            for offset, chunk in chunks:
                rows.append(
                    self.model(
                        ordinal=len(rows),
                        field=section.field,
                        heading_path=list(section.heading_path),
                        start=section.start + offset,
                        end=section.start + offset + len(chunk),
                        **metadata,
                    )
                )
        if not rows:
            declaration = source_models()[source.key.model].search_source
            rows.append(
                self.model(
                    ordinal=0,
                    field=declaration.fields[0],
                    heading_path=[],
                    start=0,
                    end=0,
                    **metadata,
                )
            )
        for row in rows:
            if not self._fits(row, source, budget):
                raise ValueError("The embedding input budget cannot hold the source title and heading path.")
            row.text_hash = hashlib.sha256(row.embedding_text(source).encode("utf-8")).hexdigest()
        return rows

    @staticmethod
    def _fits(row: T, source: SourceSnapshot, budget: int) -> bool:
        return len(row.embedding_text(source).encode("utf-8")) <= budget

    @staticmethod
    def _split(source: SourceSnapshot, section: SourceSection, budget: int) -> list[tuple[int, str]]:
        prefix = " › ".join((source.title, *section.heading_path))
        capacity = budget - len((prefix + "\n").encode("utf-8"))
        if capacity < MIN_CHUNK_BYTES:
            raise ValueError("The embedding input budget cannot hold the source title and heading path.")
        splitter = MarkdownSplitter.from_callback(
            lambda text: len(text.encode("utf-8")),
            (max(1, capacity // CHUNK_FILL_DIVISOR), capacity),
            overlap=min(PASSAGE_OVERLAP, capacity // CHUNK_OVERLAP_DIVISOR),
        )
        return splitter.chunk_indices(source.body[section.start : section.end])

    def rebuild_for(self, source: SourceSnapshot, *, max_input_tokens: int | None = None) -> list[T]:
        """Keep surviving offsets, embeddings and evidence with their existing IDs."""

        cls = source_models()[source.key.model]
        fields = _source_fields(source, self.db)
        with system_context(reason="knowledge_graph_pgvector.passages"), transaction.atomic(using=self.db):
            cls.search_lock(source.key, source.namespace, using=self.db)
            current = snapshots_for((source.key,), using=self.db).get(source.key)
            if current is None or current.index_input() != source.index_input():
                return []
            rows = self.filter(
                source_content_type_id=fields["source_content_type_id"],
                source_id=source.key.pk,
            )
            existing = list(rows.select_related("source_content_type").order_by("ordinal"))
            same_document = existing and all(
                row.source_body_hash == current.body_hash
                and row.source_title == current.title
                and row.namespace_key == current.namespace
                for row in existing
            )
            budget = min(PASSAGE_BYTES, max_input_tokens) if max_input_tokens else PASSAGE_BYTES
            if same_document and all(
                row.matches_source(current) and self._fits(row, current, budget) for row in existing
            ):
                return existing
            desired = self.passages(
                current, max_input_tokens=max_input_tokens, prior=existing if same_document else None
            )
            by_hash: dict[tuple[str, str], deque[T]] = defaultdict(deque)
            for row in existing:
                if row.namespace_content_type_id == fields["namespace_content_type_id"] and (
                    row.namespace_id == current.namespace.pk
                ):
                    by_hash[row.field, row.text_hash].append(row)
            shift = max((row.ordinal for row in existing), default=0) + len(desired) + 1
            rows.update(ordinal=models.F("ordinal") + shift)
            retained, kept, added = [], [], []
            updated = ("ordinal", "start", "end", "heading_path", *fields)
            for candidate in desired:
                matches = by_hash[candidate.field, candidate.text_hash]
                if matches:
                    row = matches.popleft()
                    for field in updated:
                        setattr(row, field, getattr(candidate, field))
                    kept.append(row)
                else:
                    row = candidate
                    if connections[self.db].vendor == "postgresql":
                        row.search = search_vector(row.embedding_text(current))
                    added.append(row)
                retained.append(row)
            self.bulk_update(kept, updated)
            self.bulk_create(added)
            rows.exclude(pk__in=[row.pk for row in retained]).delete()
            return retained

    def _stale_sources(
        self, cls: type[SearchSourceMixin], *, vault_id: int | None = None,
    ) -> AngeeQuerySet[WithAnnotations[SearchSourceMixin, SourceRevisionProjection]]:
        rows = cls.search_rows(using=self.db)
        if vault_id is not None:
            rows = rows.filter(**{cls.search_namespace_field: vault_id})
        live, _ = _source_projection(cls, rows)
        pointers = self.filter(
            source_content_type_id=SourceKey(cls.search_source.citation_model, 0).content_type(self.db).pk,
            source_id=models.OuterRef("pk"),
            namespace_content_type_id=SourceKey(cls.search_namespace_model, 0).content_type(self.db).pk,
        )
        current = pointers.filter(**{field: models.OuterRef(annotation) for field, annotation in _SOURCE_REVISION})
        current = current.alias(
            _embedding_model_or_absent=Coalesce(
                "embedding_model_id", models.Value(-1), output_field=models.BigIntegerField(),
            )
        ).filter(_embedding_model_or_absent=models.OuterRef("_search_embedding_or_absent"))
        embeddings = apps.get_model("knowledge_graph_pgvector", "PassageEmbedding")
        pending = current.filter(
            ~models.Exists(
                embeddings.objects.filter(
                    passage_id=models.OuterRef("pk"),
                    model_id=models.OuterRef("embedding_model_id"),
                    deployment=models.OuterRef("embedding_deployment"),
                )
            )
        )
        return live.filter(
            cls.index_state_model().index_due(
                body_hash=models.F("_search_body_hash"),
                title=models.F("_search_title"),
                namespace=JSONArray(models.Value(cls.search_namespace_model), models.F("_search_namespace")),
                embedding_model=models.F("_search_embedding"),
                embedding_deployment=models.F("_search_embedding_deployment"),
            )
        ).filter(~models.Exists(current) | (models.Q(_search_embedding_deployment__gt="") & models.Exists(pending)))

    def reconcile(self, *, vault_id: int | None = None, namespace: SourceKey | None = None) -> int:
        """Recheck bounded batches of live sources and collect unused vectors."""

        try:
            require_database(self.db)
        except ImproperlyConfigured:
            return 0
        count = 0
        with system_context(reason="knowledge_graph_pgvector.reconcile"):
            for cls in search_source_models():
                if vault_id is not None and cls.search_namespace_model != "knowledge.vault":
                    continue
                if namespace is not None and cls.search_namespace_model != namespace.model:
                    continue
                stale = self._stale_sources(cls, vault_id=vault_id)
                if namespace is not None:
                    stale = stale.filter(**{cls.search_namespace_field: namespace.pk})
                ids = stale.order_by("updated_at", "pk").values_list("pk", flat=True)[:RECONCILE_BATCH]
                for pk in ids:
                    enqueue_task(
                        EMBED_SOURCE_TASK,
                        kwargs={"model": cls._meta.label_lower, "pk": pk},
                        expires=RECONCILE_SECONDS,
                        robust=True,
                    )
                    count += 1
            apps.get_model("knowledge_graph_pgvector", "PassageEmbedding").objects.collect_unused()
        return count

class PassageEmbeddingManager[T: PassageEmbedding](AngeeManager[T]):
    """Build source passages and fence each embedding batch at publication."""

    def collect_unused(self) -> int:
        rows = self.exclude(
            model_id=models.F("passage__embedding_model_id"),
            deployment=models.F("passage__embedding_deployment"),
        )
        ids = list(rows.order_by("pk").values_list("pk", flat=True)[:RECONCILE_BATCH])
        return rows.filter(pk__in=ids).delete()[0]

    def embed_source(self, key: SourceKey) -> int:
        with system_context(reason="knowledge_graph_pgvector.embed_source"):
            source = snapshots_for((key,), using=self.db).get(key)
            if source is None:
                return 0
            require_database(self.db)
            cls = source_models()[key.model]
            owner_rows = cls.index_state_model()._default_manager.using(self.db).filter(pk=key.pk)
            owner = owner_rows.first()
            if owner is None:
                return 0
            failure = source.index_input()
            if (
                owner.index_attempts
                and owner.index_failure == failure
                and (owner.index_retry_at is None or owner.index_retry_at > timezone.now())
            ):
                return 0
            passage_manager = apps.get_model("knowledge_graph_pgvector", "Passage").objects.db_manager(self.db)
            model_id = source.embedding_model_id
            binding = embedding_deployments((model_id,), using=self.db).get(model_id) if model_id is not None else None
            model, fingerprint = binding if binding is not None else (None, "")
            try:
                passages = passage_manager.rebuild_for(
                    source, max_input_tokens=model.max_input_tokens() if model else None
                )
                if not passages:
                    return 0
                if source.embedding_model_id is not None and model is None:
                    raise PermissionDenied("The selected embedding deployment is unavailable or unapproved.")
                if fingerprint != source.embedding_deployment:
                    return 0
                count = 0
                if model is not None:
                    embedded = set(
                        self.filter(
                            passage__in=passages,
                            model_id=model.pk,
                            deployment=fingerprint,
                        ).values_list("passage_id", flat=True)
                    )
                    for batch in batched((row for row in passages if row.pk not in embedded), EMBED_BATCH):
                        vectors = model.embed(
                            [row.embedding_text(source) for row in batch],
                            input_type="document",
                            role=EMBEDDING_ROLE,
                        )
                        with transaction.atomic(using=self.db):
                            cls.search_lock(key, source.namespace, using=self.db)
                            locked = embedding_deployments(
                                (model.pk,),
                                using=self.db,
                                lock=True,
                                admit=False,
                            )
                            current = snapshots_for((key,), using=self.db).get(key)
                            if (
                                current is None
                                or current.index_input() != failure
                                or (model.pk not in locked or locked[model.pk][1] != fingerprint)
                            ):
                                enqueue_task(EMBED_SOURCE_TASK, kwargs={"model": key.model, "pk": key.pk}, robust=True)
                                return count
                            locked[model.pk][0].require_approved(EMBEDDING_ROLE)
                            locked[model.pk][0].require_capability({InferenceModelUse.EMBEDDING})
                            self.bulk_create(
                                [
                                    self.model(
                                        passage_id=row.pk, model_id=model.pk, embedding=vector, deployment=fingerprint
                                    )
                                    for row, vector in zip(batch, vectors, strict=True)
                                ],
                                update_conflicts=True,
                                unique_fields=("passage", "model"),
                                update_fields=("deployment", "embedding"),
                            )
                            count += len(batch)
                owner_rows.update(**owner.cleared_index_failure())
                return count
            except Exception as error:
                _record_current_failure(owner, source, failure, error, using=self.db)
                raise
