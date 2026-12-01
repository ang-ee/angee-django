"""Opted-in sources, passage evidence and namespace-local graph identities."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, ClassVar, Self, cast

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.functions import JSONObject
from django.utils import timezone
from django_compose.models import Composable
from pgvector.django import VectorField
from pydantic import ValidationError as OutputValidationError
from pydantic_ai.exceptions import UnexpectedModelBehavior
from rebac import current_actor, system_context

from angee.agents.models import InferenceModelUse, InferenceOutputError
from angee.base.fields.text import DiagnosticTextField
from angee.base.models.base import AngeeDataModel
from angee.base.models.merge_references import MergePolicy
from angee.base.models.refs import RecordRefMixin
from angee.base.querysets import AngeeQuerySet
from angee.base.validators import validate_value
from angee.integrate.errors import doubling_backoff
from angee.knowledge_graph_pgvector.constants import EMBEDDING_ROLE, PGVECTOR_BACKEND
from angee.knowledge_graph_pgvector.extraction import EXTRACTION_ROLE, Kind, entity_key
from angee.knowledge_graph_pgvector.managers import EntityManager, PassageEmbeddingManager, PassageManager
from angee.knowledge_graph_pgvector.options import default_entity_kinds
from angee.knowledge_graph_pgvector.sources import (
    GraphSourceMixin,
    GraphSourceSpec,
    SourceKey,
    SourceSection,
    SourceSnapshot,
    source_for_citation,
)


class GraphSelection(models.Model):
    """Opt in to indexing and separately admit each selected deployment."""

    embedding_model = models.ForeignKey(
        "agents.InferenceModel",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        limit_choices_to={"model_use": InferenceModelUse.EMBEDDING},
    )
    extraction_model = models.ForeignKey(
        "agents.InferenceModel",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        limit_choices_to={"model_use": InferenceModelUse.CHAT},
    )
    graph_entity_kinds = models.JSONField(default=default_entity_kinds)
    hasura_filterable_fields: ClassVar[tuple[str, ...]] = ("embedding_model", "extraction_model")
    hasura_insertable_fields: ClassVar[tuple[str, ...]] = ("embedding_model", "extraction_model", "graph_entity_kinds")
    hasura_updatable_fields: ClassVar[tuple[str, ...]] = hasura_insertable_fields

    class Meta:
        abstract = True

    def graph_enabled(self) -> bool:
        raise NotImplementedError

    def clean(self) -> None:
        super().clean()
        kinds = validate_value(list[Kind], self.graph_entity_kinds, field="graph_entity_kinds")
        if not 1 <= len(kinds) <= 20 or len(set(kinds)) != len(kinds):
            raise ValidationError({"graph_entity_kinds": "Declare 1 to 20 distinct entity kinds."})
        self.graph_entity_kinds = sorted(kinds)
        actor = current_actor()
        selections = (
            ("embedding_model", EMBEDDING_ROLE, InferenceModelUse.EMBEDDING),
            ("extraction_model", EXTRACTION_ROLE, InferenceModelUse.CHAT),
        )
        for field, role, use in selections:
            pk = getattr(self, f"{field}_id")
            if pk is None:
                continue
            if field == "extraction_model" and not self.graph_enabled():
                raise ValidationError({field: "Enable graph indexing before selecting extraction."})
            if not self._state.adding and type(self).objects.filter(pk=self.pk, **{field: pk}).exists():
                continue
            with system_context(reason="knowledge_graph_pgvector.selection_admission"):
                model = apps.get_model("agents", "InferenceModel").objects.get(pk=pk)
            model.require_usable(actor, role, uses={use})

    def save(self, *args: Any, **kwargs: Any) -> None:
        kinds = sorted(self.graph_entity_kinds)
        if kinds != self.graph_entity_kinds and kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"graph_entity_kinds"}
        self.graph_entity_kinds = kinds
        super().save(*args, **kwargs)


class VaultGraphSelection(GraphSelection, Composable, extends="knowledge.Vault"):
    """Preserve the vault's native retrieval selection and storage fields."""

    def graph_enabled(self) -> bool:
        return self.retrieval_class == PGVECTOR_BACKEND

    class Meta:
        abstract = True


class OptInGraphSelection(GraphSelection):
    graph_index_enabled = models.BooleanField(default=False)
    hasura_insertable_fields: ClassVar[tuple[str, ...]] = (
        *GraphSelection.hasura_insertable_fields,
        "graph_index_enabled",
    )
    hasura_updatable_fields: ClassVar[tuple[str, ...]] = hasura_insertable_fields

    def graph_enabled(self) -> bool:
        return self.graph_index_enabled

    class Meta:
        abstract = True


class ChannelGraphSelection(OptInGraphSelection, Composable, extends="messaging.Channel"):
    def graph_enabled(self) -> bool:
        return super().graph_enabled() and not self.system_only

    class Meta:
        abstract = True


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

    def record_index_failure(self, snapshot: dict[str, Any], error: Exception) -> None:
        """Retain only failure type and input identity, never provider text or secrets."""

        with transaction.atomic():
            rows = cast(AngeeQuerySet[Self], type(self)._default_manager.get_queryset()).filter(pk=self.pk)
            row = rows.lock_if_supported(no_key=True).first()
            if row is None:
                return
            attempts = row.index_attempts + 1 if row.index_failure == snapshot else 1
            invalid_output = isinstance(error, (OutputValidationError, InferenceOutputError, UnexpectedModelBehavior))
            retry_at = None if invalid_output else timezone.now() + doubling_backoff(attempts, cap=timedelta(days=1))
            rows.update(
                index_failure=snapshot,
                index_attempts=attempts,
                index_retry_at=retry_at,
                index_error=type(error).__name__,
            )


class PageIndexState(IndexState, Composable, extends="knowledge.Page"):
    """The page owns index failures even before any passage can be built."""

    class Meta:
        abstract = True


class MarkdownPageGraphSource(GraphSourceMixin, Composable, extends="knowledge.MarkdownPage"):
    graph_source_label = "knowledge.markdownpage"
    graph_source = GraphSourceSpec(("body",), "page", "title", "knowledge.page")
    graph_namespace_model = "knowledge.vault"
    graph_namespace_field = "vault_id"
    graph_selection_prefix = "vault__"

    class Meta:
        abstract = True

    @classmethod
    def graph_selection(cls, rows):
        return rows.untrashed().filter(vault__is_trashed=False, vault__retrieval_class=PGVECTOR_BACKEND)

    @classmethod
    def graph_revision(cls):
        return models.F("body_hash")

    def graph_sections(self):
        return tuple(
            SourceSection("body", item.start, item.end, item.heading_path) for item in self.sections(self._graph_body)
        )


class MessageGraphSource(IndexState, GraphSourceMixin, Composable, extends="messaging.Message"):
    graph_source_label = "messaging.message"
    graph_source = GraphSourceSpec(("body",), "message", "_title_text", "messaging.message")
    graph_namespace_model = "messaging.channel"
    graph_namespace_field = "channel_id"
    graph_selection_prefix = "channel__"

    class Meta:
        abstract = True

    @classmethod
    def graph_selection(cls, rows):
        channels = apps.get_model("messaging", "Channel").objects
        return rows.untrashed().filter(
            channel__graph_index_enabled=True,
            channel__backend_class__in=channels.public_backend_keys(),
            status__in=cls.PUBLISHED_STATUSES,
        )

    @classmethod
    def graph_content(cls, rows):
        parts = apps.get_model("messaging", "Part").objects
        return rows.with_title_text().annotate(_graph_field_0=parts.plain_body_expression(models.F("pk")))

    @classmethod
    def graph_lock(cls, key, namespace, *, using):
        super().graph_lock(key, namespace, using=using)
        parts = apps.get_model("messaging", "Part")._base_manager.using(using)
        list(parts.filter(message_id=key.pk).order_by("pk").select_for_update())


class PartyGraphSource(IndexState, OptInGraphSelection, GraphSourceMixin, Composable, extends="parties.Party"):
    graph_source_label = "parties.party"
    graph_source = GraphSourceSpec(("notes",), "party", "display_name", "parties.party")
    graph_namespace_model = "parties.party"
    graph_namespace_field = "pk"

    class Meta:
        abstract = True

    @classmethod
    def graph_selection(cls, rows):
        notes = rows.with_action("read__notes").scoped_for_aggregate().order_by().values("pk")
        return rows.untrashed().filter(merged_into__isnull=True, graph_index_enabled=True, pk__in=notes)


class Passage(IndexState, RecordRefMixin, AngeeDataModel, concrete=True):
    """Offsets into a canonical source revision. Unchanged evidence retains its ID."""

    sqid_prefix = "psg_"
    on_target_delete = models.CASCADE
    merge_policy = MergePolicy.KEEP
    source_content_type = models.ForeignKey("contenttypes.ContentType", on_delete=models.PROTECT, related_name="+")
    source_id = models.PositiveBigIntegerField()
    source = GenericForeignKey("source_content_type", "source_id")
    namespace_content_type = models.ForeignKey("contenttypes.ContentType", on_delete=models.PROTECT, related_name="+")
    namespace_id = models.PositiveBigIntegerField()
    field = models.CharField(max_length=64, default="body")
    ordinal = models.PositiveIntegerField()
    heading_path = models.JSONField(default=list, blank=True)
    start = models.PositiveIntegerField()
    end = models.PositiveIntegerField()
    text_hash = models.CharField(max_length=64)
    source_body_hash = models.CharField(max_length=64)
    source_title = models.TextField()
    embedding_model_id = models.BigIntegerField(null=True, editable=False)
    embedding_deployment = models.CharField(max_length=64, blank=True, default="", editable=False)
    extraction_model_id = models.BigIntegerField(null=True, editable=False)
    extraction_deployment = models.CharField(max_length=64, blank=True, default="", editable=False)
    entity_kinds = models.JSONField(default=list, editable=False)
    search = SearchVectorField(null=True, editable=False)
    graph_model = models.ForeignKey(
        "agents.InferenceModel",
        null=True,
        blank=True,
        editable=False,
        on_delete=models.SET_NULL,
        related_name="extracted_passages",
    )
    graph_kinds = models.JSONField(default=list, blank=True, editable=False)
    graph_deployment = models.CharField(max_length=64, blank=True, default="", editable=False)
    objects = PassageManager()

    class Meta:
        abstract = True
        ordering = ("source_content_type_id", "source_id", "ordinal")
        rebac_resource_type = "knowledge_graph_pgvector/passage"
        constraints = (
            models.UniqueConstraint(
                fields=("source_content_type", "source_id", "ordinal"),
                name="pgv_passage_source_ordinal",
            ),
            models.CheckConstraint(condition=models.Q(end__gte=models.F("start")), name="pgv_passage_offsets"),
        )
        indexes = (GinIndex(fields=("search",), name="pgv_passage_search"),)

    @property
    def source_model(self) -> str:
        return self.source_key.model

    @property
    def source_key(self) -> SourceKey:
        citation = SourceKey.from_content_type(self.source_content_type, self.source_id)
        return SourceKey(source_for_citation(citation.model)._meta.label_lower, citation.pk)

    @property
    def namespace_model(self) -> str:
        return self.namespace_key.model

    @property
    def namespace_key(self) -> SourceKey:
        return SourceKey(
            source_for_citation(
                SourceKey.from_content_type(self.source_content_type, self.source_id).model,
            ).graph_namespace_model,
            self.namespace_id,
        )

    def matches_source(self, source: SourceSnapshot) -> bool:
        return (
            self.source_key == source.key
            and self.namespace_key == source.namespace
            and self.source_body_hash == source.body_hash
            and self.source_title == source.title
            and self.embedding_model_id == source.embedding_model_id
            and self.embedding_deployment == source.embedding_deployment
            and self.extraction_model_id == source.extraction_model_id
            and self.extraction_deployment == source.extraction_deployment
            and self.entity_kinds == list(source.kinds)
        )

    def text(self, source: SourceSnapshot) -> str:
        """Read the cited slice from the exact current document."""

        if not self.matches_source(source):
            raise ValueError("The passage is stale; its source has changed.")
        return source.body[self.start : self.end] or source.title

    def embedding_text(self, source: SourceSnapshot) -> str:
        prefix = " › ".join((source.title, *self.heading_path))
        return f"{prefix}\n{source.body[self.start : self.end]}".strip()


class PassageEmbedding(AngeeDataModel, concrete=True):
    """One vector space per inference model; exact cosine search needs no ANN index."""

    sqid_prefix = "pse_"
    passage = models.ForeignKey("knowledge_graph_pgvector.Passage", on_delete=models.CASCADE, related_name="embeddings")
    model = models.ForeignKey("agents.InferenceModel", on_delete=models.CASCADE, related_name="passage_embeddings")
    embedding = VectorField()
    deployment = models.CharField(max_length=64, blank=True, default="", editable=False)
    objects = PassageEmbeddingManager()

    class Meta:
        abstract = True
        rebac_resource_type = "knowledge_graph_pgvector/passage_embedding"
        constraints = (models.UniqueConstraint(fields=("passage", "model"), name="pgv_embedding_passage_model"),)
        indexes = (models.Index(fields=("model", "passage"), name="pgv_embedding_model_passage"),)


class Entity(RecordRefMixin, AngeeDataModel, concrete=True):
    """A namespace-local identity; only readable mentions expose its name. No summaries."""

    sqid_prefix = "kge_"
    on_target_delete = models.CASCADE
    merge_policy = MergePolicy.KEEP
    namespace_content_type = models.ForeignKey("contenttypes.ContentType", on_delete=models.PROTECT, related_name="+")
    namespace_id = models.PositiveBigIntegerField()
    namespace = GenericForeignKey("namespace_content_type", "namespace_id")
    key = models.CharField(max_length=200)
    kind = models.CharField(max_length=64)
    objects = EntityManager()

    class Meta:
        abstract = True
        verbose_name_plural = "entities"
        ordering = ("key", "kind", "pk")
        rebac_resource_type = "knowledge_graph_pgvector/entity"
        constraints = (
            models.UniqueConstraint(
                fields=("namespace_content_type", "namespace_id", "key", "kind"),
                name="pgv_entity_namespace_key",
            ),
        )
        indexes = (GinIndex(fields=("key",), opclasses=("gin_trgm_ops",), name="pgv_entity_key_trgm"),)


class EntityMention(AngeeDataModel, concrete=True):
    """One passage's evidence about an entity; never a cross-page description."""

    sqid_prefix = "kgm_"
    passage = models.ForeignKey(
        "knowledge_graph_pgvector.Passage", on_delete=models.CASCADE, related_name="entity_mentions"
    )
    entity = models.ForeignKey("knowledge_graph_pgvector.Entity", on_delete=models.CASCADE, related_name="mentions")
    name = models.CharField(max_length=200)
    name_key = models.TextField(db_index=True, editable=False)
    description = models.TextField(blank=True)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.name_key = entity_key(self.name)
        if kwargs.get("update_fields") is not None and "name" in kwargs["update_fields"]:
            kwargs["update_fields"] = {*kwargs["update_fields"], "name_key"}
        super().save(*args, **kwargs)

    class Meta:
        abstract = True
        rebac_resource_type = "knowledge_graph_pgvector/entity_mention"
        constraints = (models.UniqueConstraint(fields=("passage", "entity"), name="pgv_mention_passage_entity"),)


class EntityEdge(AngeeDataModel, concrete=True):
    """One supporting passage per relationship; weights combine only at query time."""

    sqid_prefix = "kgr_"
    passage = models.ForeignKey(
        "knowledge_graph_pgvector.Passage", on_delete=models.CASCADE, related_name="entity_edges"
    )
    subject = models.ForeignKey(
        "knowledge_graph_pgvector.Entity", on_delete=models.CASCADE, related_name="outgoing_edges"
    )
    predicate = models.CharField(max_length=128)
    object = models.ForeignKey(
        "knowledge_graph_pgvector.Entity", on_delete=models.CASCADE, related_name="incoming_edges"
    )
    description = models.TextField(blank=True)
    weight = models.FloatField(default=1)

    class Meta:
        abstract = True
        rebac_resource_type = "knowledge_graph_pgvector/entity_edge"
        constraints = (
            models.UniqueConstraint(fields=("passage", "subject", "predicate", "object"), name="pgv_edge_evidence"),
            models.CheckConstraint(condition=models.Q(weight__gt=0, weight__lte=1), name="pgv_edge_weight"),
            models.CheckConstraint(condition=~models.Q(subject=models.F("object")), name="pgv_edge_distinct_ends"),
        )
