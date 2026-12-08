"""Opted-in sources, passages and their embeddings."""

from __future__ import annotations

from typing import ClassVar

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, router
from django_compose.models import Composable
from pgvector.django import VectorField
from rebac import current_actor, system_context

from angee.agents.models import InferenceModelUse
from angee.base.models.base import AngeeDataModel
from angee.base.models.merge_references import MergePolicy
from angee.base.models.refs import RecordRefMixin
from angee.knowledge_graph_pgvector.checks import require_database
from angee.knowledge_graph_pgvector.constants import EMBEDDING_ROLE, PGVECTOR_BACKEND
from angee.knowledge_graph_pgvector.managers import PassageEmbeddingManager, PassageManager
from angee.knowledge_graph_pgvector.sources import (
    IndexState,
    SearchSourceMixin,
    SearchSourceSpec,
    SourceKey,
    SourceSection,
    SourceSnapshot,
    source_for_citation,
)


class SearchSelection(models.Model):
    """Opt in to indexing and separately admit each selected deployment."""

    embedding_model = models.ForeignKey(
        "agents.InferenceModel",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        limit_choices_to={"model_use": InferenceModelUse.EMBEDDING},
    )
    hasura_filterable_fields: ClassVar[tuple[str, ...]] = ("embedding_model",)
    hasura_insertable_fields: ClassVar[tuple[str, ...]] = ("embedding_model",)
    hasura_updatable_fields: ClassVar[tuple[str, ...]] = hasura_insertable_fields

    class Meta:
        abstract = True

    def search_enabled(self) -> bool:
        raise NotImplementedError

    def clean(self) -> None:
        super().clean()
        pk = self.embedding_model_id
        if pk is None or (
            not self._state.adding and type(self)._default_manager.filter(pk=self.pk, embedding_model_id=pk).exists()
        ):
            return
        actor = current_actor()
        with system_context(reason="knowledge_graph_pgvector.selection_admission"):
            model = apps.get_model("agents", "InferenceModel").objects.get(pk=pk)
        model.require_usable(actor, EMBEDDING_ROLE, uses={InferenceModelUse.EMBEDDING})


class VaultSearchSelection(SearchSelection, Composable, extends="knowledge.Vault"):
    """Preserve the vault's native retrieval selection and storage fields."""

    def search_enabled(self) -> bool:
        return self.retrieval_class == PGVECTOR_BACKEND

    class Meta:
        abstract = True


class OptInSearchSelection(SearchSelection):
    search_index_enabled = models.BooleanField(default=False)
    hasura_insertable_fields: ClassVar[tuple[str, ...]] = (
        *SearchSelection.hasura_insertable_fields,
        "search_index_enabled",
    )
    hasura_updatable_fields: ClassVar[tuple[str, ...]] = hasura_insertable_fields

    def search_enabled(self) -> bool:
        return self.search_index_enabled

    def clean(self) -> None:
        if self.search_index_enabled:
            try:
                require_database(router.db_for_write(type(self), instance=self))
            except ImproperlyConfigured as error:
                raise ValidationError({"search_index_enabled": str(error)}) from error
        super().clean()

    class Meta:
        abstract = True


class ChannelSearchSelection(OptInSearchSelection, Composable, extends="messaging.Channel"):
    def search_enabled(self) -> bool:
        return super().search_enabled() and not self.system_only

    class Meta:
        abstract = True


class PageIndexState(IndexState, Composable, extends="knowledge.Page"):
    """The page owns index failures even before any passage can be built."""

    class Meta:
        abstract = True


class MarkdownPageSearchSource(SearchSourceMixin, Composable, extends="knowledge.MarkdownPage"):
    search_source_label = "knowledge.markdownpage"
    search_source = SearchSourceSpec(("body",), "page", "title", "knowledge.page")
    search_namespace_model = "knowledge.vault"
    search_namespace_field = "vault_id"
    search_selection_prefix = "vault__"
    search_change_fields = frozenset({"is_trashed"})
    search_namespace_change_fields = frozenset({"retrieval_class", "is_trashed"})

    class Meta:
        abstract = True

    @classmethod
    def search_selection(cls, rows):
        return rows.untrashed().filter(vault__is_trashed=False, vault__retrieval_class=PGVECTOR_BACKEND)

    @classmethod
    def search_revision(cls):
        return models.F("body_hash")

    def search_sections(self):
        return tuple(
            SourceSection("body", item.start, item.end, item.heading_path) for item in self.sections(self._search_body)
        )


class MessageSearchSource(IndexState, SearchSourceMixin, Composable, extends="messaging.Message"):
    search_source_label: ClassVar[str] = "messaging.message"
    search_source = SearchSourceSpec(("body",), "message", "_title_text", "messaging.message")
    search_namespace_model: ClassVar[str] = "messaging.channel"
    search_namespace_field: ClassVar[str] = "channel_id"
    search_selection_prefix: ClassVar[str] = "channel__"
    search_change_fields = frozenset({"status", "is_trashed", "parts"})
    search_namespace_change_fields = frozenset({"search_index_enabled", "backend_class"})

    class Meta:
        abstract = True

    @classmethod
    def search_selection(cls, rows):
        channels = apps.get_model("messaging", "Channel").objects
        parts = apps.get_model("messaging", "Part").objects
        return rows.published().filter(
            ~parts.unreadable_text_parts(rows),
            channel__search_index_enabled=True,
            channel__backend_class__in=channels.public_backend_keys(),
        )

    @classmethod
    def search_content(cls, rows):
        parts = apps.get_model("messaging", "Part").objects
        return rows.with_title_text().annotate(_search_field_0=parts.plain_body_expression(models.F("pk")))

    @classmethod
    def search_lock(cls, key, namespace, *, using):
        super().search_lock(key, namespace, using=using)
        parts = apps.get_model("messaging", "Part")._base_manager.using(using)
        list(parts.filter(message_id=key.pk).order_by("pk").select_for_update())


class PartySearchSource(IndexState, OptInSearchSelection, SearchSourceMixin, Composable, extends="parties.Party"):
    search_source_label: ClassVar[str] = "parties.party"
    search_source = SearchSourceSpec(("notes",), "party", "display_name", "parties.party")
    search_namespace_model: ClassVar[str] = "parties.party"
    search_namespace_field: ClassVar[str] = "pk"
    search_change_fields = frozenset({"merged_into", "is_trashed", "search_index_enabled"})

    class Meta:
        abstract = True

    @classmethod
    def search_selection(cls, rows):
        notes = rows.with_action("read__notes").scoped_for_aggregate().order_by().values("pk")
        return rows.untrashed().filter(merged_into__isnull=True, search_index_enabled=True, pk__in=notes)


class Passage(RecordRefMixin, AngeeDataModel, concrete=True):
    """Offsets into a canonical source revision. Unchanged evidence retains its ID."""

    accepts_any_record_target = True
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
    search = SearchVectorField(null=True, editable=False)
    objects = PassageManager()

    class Meta:
        abstract = True
        ordering = ("source_content_type_id", "source_id", "ordinal")
        rebac_resource_type = "knowledge_graph_pgvector/passage"
        rebac_display_fields = ('id',)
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
    def _source_declaration(self) -> type[SearchSourceMixin]:
        citation = SourceKey.from_content_type(self.source_content_type, self.source_id)
        return source_for_citation(citation.model)

    @property
    def source_key(self) -> SourceKey:
        return self.source_key_for(self._source_declaration)

    def source_key_for(self, declaration: type[SearchSourceMixin]) -> SourceKey:
        """Resolve the stored source through its already-bound declaration."""

        return SourceKey(declaration.search_source_label, self.source_id)

    @property
    def namespace_model(self) -> str:
        return self.namespace_key.model

    @property
    def namespace_key(self) -> SourceKey:
        return self._namespace_key_for(self._source_declaration)

    def _namespace_key_for(self, declaration: type[SearchSourceMixin]) -> SourceKey:
        return SourceKey(declaration.search_namespace_model, self.namespace_id)

    def matches_source(self, source: SourceSnapshot, *, declaration: type[SearchSourceMixin] | None = None) -> bool:
        declaration = declaration or self._source_declaration
        return (
            self.source_key_for(declaration) == source.key
            and self._namespace_key_for(declaration) == source.namespace
            and self.source_body_hash == source.body_hash
            and self.source_title == source.title
            and self.embedding_model_id == source.embedding_model_id
            and self.embedding_deployment == source.embedding_deployment
        )

    def text(self, source: SourceSnapshot, *, declaration: type[SearchSourceMixin] | None = None) -> str:
        """Read the cited slice from the exact current document."""

        if not self.matches_source(source, declaration=declaration):
            raise ValueError("The passage is stale; its source has changed.")
        return source.title if self.title_only else source.body[self.start : self.end]

    @property
    def title_only(self) -> bool:
        """An empty stored body range carries title-only evidence."""

        return self.start == self.end == 0

    def locator(self, source: SourceSnapshot) -> SourceSection:
        if self.title_only:
            return SourceSection("title", 0, len(source.title))
        return SourceSection(self.field, self.start, self.end, tuple(self.heading_path))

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
        rebac_display_fields = ('id',)
        constraints = (models.UniqueConstraint(fields=("passage", "model"), name="pgv_embedding_passage_model"),)
        indexes = (models.Index(fields=("model", "passage"), name="pgv_embedding_model_passage"),)
