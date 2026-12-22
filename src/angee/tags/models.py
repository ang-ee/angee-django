"""Tags: a polymorphic shared labelling vocabulary.

A :class:`Tag` is one label in a vocabulary; a :class:`TagAssignment` is the
polymorphic edge attaching a tag to a record of a taggable type: a
``content_type``/``object_id`` pair with a
:class:`~django.contrib.contenttypes.fields.GenericForeignKey` ``target``, stored
at :func:`rebac.generic_target`. Tags reach every taggable model without a FK
back to it. A :class:`TagCategory` groups tags in a manual order and may cap how
many of its tags one record holds; a tag sits in at most one category, and an
uncategorised tag stays valid.

**Scope.** Tags and categories are reference vocabulary readable by workspace
members; platform administrators curate them. A tag assignment takes read and
write authority from the tagged owner's canonical ``parent``. Its tag and target
are references whose fields retain their own read gates.

**A taggable type is declared by its owner.** The owning addon depends on
``angee.tags``, composes :class:`TaggedModel` onto the model, declares the parent's
policy backing on ``tags/tag_assignment``, and composes
:class:`angee.tags.schema.TaggedNode` and
:func:`angee.tags.schema.tags_input_extensions` onto its console types and inputs.
``TaggedModel.tag_parent`` defaults to the record itself; a child declares
``tag_parent_field`` or overrides that method to use its existing authority owner.
The reverse accessor owns deletion and the input consumer saves tags with the
record. :meth:`TagAssignment.check` verifies the canonical target placement.
The tags addon never names another addon's model.
Compose :class:`TaggedModel` on the topmost REBAC-typed MTI ancestor the
canonical edge keys on, never on a child, so the delete collector filters at the
same content type the write used (the placement invariant in
:mod:`angee.base.refs`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from operator import attrgetter
from typing import Any, ClassVar, Self, cast

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import models, transaction
from rebac import GenericTarget, PermissionDenied, generic_target
from rebac.field_backing import canonical_model
from rebac.resources import model_for_resource_type

from angee.base.fields.ordering import FractionalRankField
from angee.base.fields.text import ColorField
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel, AngeeModel
from angee.base.models.identity import instance_from_public_id
from angee.base.models.inputs import InputExtensionsMixin
from angee.base.models.merge import MergeableMixin
from angee.base.models.merge_references import MergePolicy
from angee.base.models.parent_access import ParentAccessMixin
from angee.base.models.refs import RecordRefMixin
from angee.base.models.trash import ArchiveMixin, ArchiveQuerySet
from angee.base.querysets import AngeeQuerySetMixin, MergeableQuerySet
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.provenance.contrib.angee.managers import AngeeHistoryManager, AngeeHistoryMergeableUnscopedManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet


class TagCategoryQuerySet[CategoryT: TagCategory](ArchiveQuerySet[CategoryT], AngeeHistoryQuerySet[CategoryT]):
    """Archive read scopes layered over the REBAC-scoped category queryset."""


TagCategoryManager = AngeeHistoryManager.from_queryset(TagCategoryQuerySet)


class TagCategory(HistoryMixin, ArchiveMixin, AngeeDataModel, concrete=True):
    """A named, manually ordered group of tags, shared like the tags themselves.

    Every taggable type can carry a category's tags; a category narrows no model.
    ``max_per_record`` caps how many of its tags one record holds, archived tags
    included, which :meth:`TagAssignmentManager.require_category_maximum` judges
    on every write that can raise a record's count. Deleting a category leaves its
    tags uncategorised.
    """

    sqid_prefix = "tgc_"

    name = models.CharField(max_length=128)
    description = models.TextField(blank=True, default="")
    position = FractionalRankField()
    max_per_record = models.PositiveSmallIntegerField(null=True, blank=True)
    """The most tags of this category one record may hold; ``None`` sets no maximum."""

    objects = TagCategoryManager()

    class Meta:
        """Django model options for a tag category."""

        abstract = True
        ordering = ("position", "name", "sqid")
        rebac_resource_type = "tags/tag_category"
        rebac_display_fields = ('id',)
        verbose_name_plural = "tag categories"
        constraints = (
            models.UniqueConstraint(fields=("position",), name="%(app_label)s_category_position"),
            models.CheckConstraint(
                condition=models.Q(max_per_record__isnull=True) | models.Q(max_per_record__gte=1),
                name="%(app_label)s_category_max_per_record_positive",
                violation_error_message="A category's maximum per record is at least one tag.",
            ),
        )

    def __str__(self) -> str:
        """Return the category name for Django displays."""

        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save the category; a lowered maximum must already hold on every record it tags.

        Only a maximum lowered against the stored row is judged, under
        :meth:`lock_filing`, and a refusal rolls the save back; raising or
        removing it, and every other edit, is not judged.
        """

        update_fields = kwargs.get("update_fields")
        writes = (
            not self._state.adding
            and self.max_per_record is not None
            and (update_fields is None or "max_per_record" in update_fields)
        )
        with transaction.atomic(using=kwargs.get("using")):
            stored = self.lock_filing() if writes else None
            lowered = stored is not None and (
                stored.max_per_record is None
                or (self.max_per_record is not None and self.max_per_record < stored.max_per_record)
            )
            super().save(*args, **kwargs)
            if lowered:
                _assignments(type(self)).require_category_maximum(
                    models.Q(tag__category=self.pk),
                    field="max_per_record",
                    lowered=True,
                )

    def lock_filing(self, *tags: Tag) -> Self | None:
        """Lock this category for a write that can raise its records' counts; return its stored row.

        The category row takes a full row lock, which filing a new tag under it
        (the tag's foreign-key check) waits on. Its tags, with ``tags``, take
        ``no_key`` locks in key order: the locks an edge write holds while it reads
        a tag's category (:meth:`TagAssignmentManager.lock_tags`). The holder's
        judgement therefore sees every edge written before it, and every edge
        written after it reads the holder's committed category and maximum.
        """

        rows = type(self).system_queryset().filter(pk=self.pk)
        assert isinstance(rows, AngeeQuerySetMixin)
        stored = rows.lock_if_supported().first()
        tag_model = apps.get_model(self._meta.app_label, "Tag")
        filed = tag_model._base_manager.filter(models.Q(category=self.pk) | models.Q(pk__in=[tag.pk for tag in tags]))
        assert isinstance(filed, AngeeQuerySetMixin)
        list(filed.order_by("pk").lock_if_supported(no_key=True))
        return stored


class TagQuerySet[TagT: Tag](
    MergeableQuerySet[TagT],
    ArchiveQuerySet[TagT],
    AngeeHistoryQuerySet[TagT],
):
    """Archive read scopes layered over the REBAC-scoped tag queryset."""


TagManager = AngeeHistoryManager.from_queryset(TagQuerySet)


class Tag(HistoryMixin, MergeableMixin, ArchiveMixin, AngeeDataModel, concrete=True):
    """One label in a vocabulary shared by every non-anonymous actor."""

    _angee_base = AngeeHistoryMergeableUnscopedManager()

    sqid_prefix = "tag_"

    name = models.CharField(max_length=128)
    color = ColorField(max_length=32, blank=True, default="")
    attention = models.BooleanField(default=False, db_index=True)
    """Whether this tag marks a record for attention, beside the record's open decisions."""
    category = models.ForeignKey(
        "tags.TagCategory",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tags",
    )
    """The one category this tag is filed under; ``None`` leaves it uncategorised."""

    objects = TagManager()

    class Meta:
        """Django model options for a tag."""

        abstract = True
        ordering = ("name", "sqid")
        rebac_resource_type = "tags/tag"
        rebac_display_fields = ('id',)

    def __str__(self) -> str:
        """Return the tag name for Django displays."""

        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save the tag; filing it under another category keeps every record holding it within the maximum.

        Judged only when the save writes a category that differs from the stored
        row's, and only over the records holding this tag, under the category's
        :meth:`TagCategory.lock_filing`; a refusal rolls the save back.
        """

        update_fields = kwargs.get("update_fields")
        writes = not self._state.adding and (
            update_fields is None or bool({"category", "category_id"} & set(update_fields))
        )
        category = self.category if writes else None
        with transaction.atomic(using=kwargs.get("using")):
            refiled = False
            if category is not None:
                category.lock_filing(self)
                stored = type(self)._base_manager.filter(pk=self.pk).values_list("category_id", flat=True).first()
                refiled = stored != category.pk
            super().save(*args, **kwargs)
            if refiled:
                _assignments(type(self)).require_category_maximum(
                    models.Q(tag__category=self.category_id),
                    beside=models.Q(tag=self.pk),
                    field="category",
                )


class TagAssignmentQuerySet[AssignmentT: TagAssignment](AngeeHistoryQuerySet[AssignmentT]):
    """Chainable read scopes for the polymorphic tag edge."""

    def for_record(self, record: TaggedModel) -> Self:
        """Return the edges on one row, keyed by its canonical generic target."""

        target = record.tag_parent()
        parent = target.content_type.get_object_for_this_type(pk=target.object_id)
        rows = self.filter(**generic_target(record).lookups(self.model, "target"))
        try:
            return rows.for_parent(cast(AngeeModel, parent))
        except PermissionDenied:
            return rows.none()

    def by_tag(self) -> Self:
        """Order edges as their tags list: the tag model's own ordering, through ``tag``."""

        tag_model = self.model.tag.field.related_model
        return self.order_by(*(f"tag__{name}" for name in (tag_model._meta.ordering or ())))


_TagAssignmentManagerBase = AngeeHistoryManager.from_queryset(TagAssignmentQuerySet)


class TagAssignmentManager[AssignmentT: TagAssignment](_TagAssignmentManagerBase[AssignmentT]):
    """Owns the polymorphic tag edge: target resolution, attach, detach, set, and the category maximum.

    Every read and write runs under the ambient actor. The target and each tag
    resolve through REBAC-scoped lookups, which fail fast on a row the actor
    cannot read, and the edge's own ``create`` and ``delete`` gates require the
    target authority its type's app declares, so a type no
    relation names is refused.
    """

    def resolve_target(self, target_type: str, target_id: str) -> GenericTarget | None:
        """Resolve the canonical edge target for a public target address.

        ``target_type`` is a REBAC resource type (e.g. ``parties/party``) and
        ``target_id`` the row's public id. Returns ``None`` when the type or row
        is unknown **or unreadable** — the lookup runs on the actor-scoped default
        manager. The returned :class:`rebac.GenericTarget` carries the
        ``content_type`` and ``object_id`` canonicalized to the target's topmost
        REBAC MTI ancestor (:func:`rebac.generic_target`): a ``parties/person``
        address and a ``parties/party`` address resolve to one ``parties/party``
        edge, so mixed-level addressing never splits the edge set.
        """

        model = model_for_resource_type(target_type)
        if model is None:
            return None
        instance = instance_from_public_id(model, target_id)
        if instance is None:
            return None
        return generic_target(instance)

    def for_target(self, target_type: str, target_id: str) -> TagAssignmentQuerySet[AssignmentT]:
        """Return the assignments on one target row, empty when it does not resolve."""

        target = self.resolve_target(target_type, target_id)
        if target is None:
            return self.none()
        return self.filter(**target.lookups(self.model, "target")).through_parent()

    def attach(self, target_type: str, target_id: str, tag_ids: list[str]) -> list[Any]:
        """Attach each tag to the target row, idempotently per edge.

        Fails fast with :class:`ValueError` on an unresolvable target or tag (an
        unreadable row is indistinguishable from a missing one, by design); the
        parent is admitted once for the batch. Each new edge retains the structural
        checks in :meth:`TagAssignment.save`; a refusal attaches nothing.
        """

        target = self.resolve_target(target_type, target_id)
        if target is None:
            raise ValueError("tag target not found")
        tag_rows = [self._tag_for_id(tag_id) for tag_id in tag_ids]
        lookups = target.lookups(self.model, "target")
        with transaction.atomic():
            record = self.lock_record(target.content_type.pk, target.object_id)
            self.lock_tags(tag_row.pk for tag_row in tag_rows)
            with self.editing(record) as edges:
                return [edges.get_or_create(tag=tag_row, **lookups)[0] for tag_row in tag_rows]

    def detach(self, target_type: str, target_id: str, tag_ids: list[str]) -> int:
        """Detach each tag from the target row; return the number of edges removed.

        Target and tags resolve as in :meth:`attach`; the same parent write gate
        admits removing the selected edges.
        """

        target = self.resolve_target(target_type, target_id)
        if target is None:
            raise ValueError("tag target not found")
        tag_pks = [self._tag_for_id(tag_id).pk for tag_id in tag_ids]
        with transaction.atomic():
            record = self.lock_record(target.content_type.pk, target.object_id)
            with self.editing(record) as edges:
                deleted, _by_model = edges.filter(tag_id__in=tag_pks, **target.lookups(self.model, "target")).delete()
        return deleted

    @contextmanager
    def editing(self, record: TaggedModel) -> Iterator[Any]:
        """Admit one locked tagged parent for this owner's batch persistence."""

        candidate = self.model(**generic_target(record).lookups(self.model, "target"))
        candidate.bind_tag_parent(record)
        actor, bypass = self.get_queryset().effective_actor(strict=True)
        if bypass:
            yield self.get_queryset()
            return
        with candidate.with_actor(actor).parent_write("create", reason="tags.assignment.write"):
            yield self.system_context(reason="tags.assignment.write")

    def set_for(self, record: models.Model, tag_ids: Iterable[str]) -> None:
        """Make ``record``'s tags exactly ``tag_ids``: attach the missing ones, detach the rest.

        Runs in the save of an owner's insert or update carrying the ``tags``
        input, under the same actor: the parent gate admits the batch once.
        Removals run before additions, and each new edge is structurally judged
        as it is saved (:meth:`TagAssignment.save`), so a swap within
        a category's maximum succeeds and a result over it leaves the record's tags
        as they were.
        """

        wanted = {self._tag_for_id(tag_id).pk for tag_id in tag_ids}
        target = generic_target(record)
        lookups = target.lookups(self.model, "target")
        with transaction.atomic():
            record = self.lock_record(target.content_type.pk, target.object_id)
            with self.editing(record) as edges:
                current = set(edges.filter(**lookups).values_list("tag_id", flat=True))
                added = sorted(wanted - current)
                self.lock_tags(added)
                edges.filter(tag_id__in=current - wanted, **lookups).delete()
                for tag_pk in added:
                    edges.create(tag_id=tag_pk, **lookups)

    def require_category_maximum(
        self,
        scope: models.Q,
        *,
        beside: models.Q | None = None,
        field: str = NON_FIELD_ERRORS,
        lowered: bool = False,
    ) -> None:
        """Refuse when a record holds more tags of one category than the category's maximum.

        ``scope`` selects the edges to count, and ``beside`` narrows them to the
        records that hold an edge matching it. Each record's edges in a category
        with a maximum count as named system work, so archived tags and tags the
        actor cannot read count too. The first group over its maximum raises
        :class:`ValidationError` under ``field``; ``lowered`` words it for a
        maximum lowered below what records hold.

        Every write that can raise a record's count runs it inside its
        transaction, after the write, so a refusal rolls the write back:
        :meth:`TagAssignment.save` on each insert (one record, its tag's category,
        under the record's and the tag's locks), :meth:`Tag.save` when it files the
        tag under another category (that category, the records holding the tag),
        :meth:`TagCategory.save` when it lowers the maximum (the category), and a
        merge's :meth:`judging_fold`. ``bulk_create``, queryset ``update`` and
        ``bulk_update`` bypass those and are not judged.
        """

        edges = self.model.system_queryset().filter(scope, tag__category__max_per_record__isnull=False)
        if beside is not None:
            holders = self.model.system_queryset().filter(
                beside,
                content_type=models.OuterRef("content_type"),
                object_id=models.OuterRef("object_id"),
            )
            edges = edges.filter(models.Exists(holders))
        over = (
            edges.values("tag__category", "content_type", "object_id")
            .annotate(held=models.Count("pk"))
            .filter(held__gt=models.F("tag__category__max_per_record"))
            .order_by("tag__category__position", "tag__category")
            .values_list("tag__category__name", "tag__category__max_per_record")
            .first()
        )
        if over is None:
            return
        name, maximum = over
        noun = "tag" if maximum == 1 else "tags"
        if lowered:
            raise ValidationError({field: f"Records already hold more than {maximum} {noun} from {name}."})
        raise ValidationError({field: f"A record may hold at most {maximum} {noun} from {name}."})

    @contextmanager
    def judging_fold(self, survivor: models.Model) -> Iterator[None]:
        """Judge what a merge moves onto ``survivor`` once its references have moved.

        Entered through ``pre_merge`` (:mod:`angee.tags.signals`), so it exits after
        the fold's moves and inside its transaction, where a refusal rolls the
        merge back. A tag survivor's records gain it in its category, so the records
        holding it are judged there; the merge holds the survivor tag's lock. A
        taggable survivor gains the merged records' tags, so it is judged in the
        categories of the tags it gained, read under those tags' locks.
        """

        if isinstance(survivor, Tag):
            yield
            if survivor.category_id is not None:
                self.require_category_maximum(
                    models.Q(tag__category=survivor.category_id),
                    beside=models.Q(tag=survivor.pk),
                )
            return
        if not isinstance(survivor, TaggedModel):
            yield
            return
        lookups = generic_target(survivor).lookups(self.model, "target")
        held = self.model.system_queryset().filter(**lookups)
        before = list(held.values_list("tag_id", flat=True))
        yield
        # The fold holds the records' locks; the gained tags lock next, as an edge write's do.
        filed = self.lock_tags(held.exclude(tag_id__in=before).values_list("tag_id", flat=True))
        categories = {category for category in filed.values() if category is not None}
        if categories:
            self.require_category_maximum(models.Q(**lookups, tag__category__in=categories))

    def lock_record(self, content_type_id: Any, object_id: Any) -> TaggedModel:
        """Hold the tagged row's lock (``no_key``) to the end of the transaction.

        Edges key on the canonical model, so every address of one row takes the
        same lock and tag writes on it serialize. Raises :class:`ValueError` when the
        row does not exist.
        """

        model = ContentType.objects.get_for_id(content_type_id).model_class()
        rows = model._base_manager.filter(pk=object_id) if model is not None else None
        if rows is None:
            raise ValueError("tag target not found")
        assert isinstance(rows, AngeeQuerySetMixin), f"{model} is tagged but is not an Angee model"
        record = rows.lock_if_supported(no_key=True).first()
        if not isinstance(record, TaggedModel):
            raise ValueError("tag target not found")
        return record

    def lock_tags(self, tag_ids: Iterable[Any]) -> dict[Any, Any]:
        """Lock the tag rows (``no_key``, in key order) and return each one's category id, read under the lock.

        A category-side write takes the same locks (:meth:`TagCategory.lock_filing`),
        so an edge write and a refiling or a lowered maximum never judge each
        other's uncommitted state. Every edge write locks its tags after its record,
        and in key order, so concurrent writers do not deadlock.
        """

        tag_model = self.model.tag.field.related_model
        rows = tag_model._base_manager.filter(pk__in=set(tag_ids)).order_by("pk")
        assert isinstance(rows, AngeeQuerySetMixin)
        return {row.pk: row.category_id for row in rows.lock_if_supported(no_key=True)}

    def copy(self, pairs: Iterable[tuple[models.Model, models.Model]]) -> None:
        """Give each ``(source, target)`` pair's target the tags its source carries that the actor reads.

        One read covers every source and one every target, under the ambient
        actor; each new edge passes its ``create`` gate (the target owner's
        declared tag authority). A tag the target already carries stays single.
        """

        targets = [(generic_target(source), generic_target(target)) for source, target in pairs]
        if not targets:
            return

        def edges(rows: Iterable[GenericTarget]) -> dict[tuple[Any, Any], set[Any]]:
            wanted = models.Q(pk__in=[])
            for row in rows:
                wanted |= models.Q(content_type_id=row.content_type.pk, object_id=row.object_id)
            found: dict[tuple[Any, Any], set[Any]] = {}
            for content_type_id, object_id, tag_id in (
                self.filter(wanted)
                .through_parent()
                .values_list(
                    "content_type_id",
                    "object_id",
                    "tag_id",
                )
            ):
                found.setdefault((content_type_id, object_id), set()).add(tag_id)
            return found

        carried = edges(source for source, _target in targets)
        present = edges(target for _source, target in targets)
        for source, target in targets:
            key = (target.content_type.pk, target.object_id)
            missing = carried.get((source.content_type.pk, source.object_id), set()) - present.get(key, set())
            for tag_pk in sorted(missing):
                self.create(tag_id=tag_pk, **target.lookups(self.model, "target"))
                present.setdefault(key, set()).add(tag_pk)

    def _tag_for_id(self, tag_id: str) -> Tag:
        """Return the actor-readable tag row for one public id, or fail fast."""

        tag_model = self.model.tag.field.related_model
        tag_row = instance_from_public_id(tag_model, str(tag_id))
        if tag_row is None:
            raise ValueError(f"tag {str(tag_id)!r} not found")
        return tag_row.canonical()


class TagAssignment(ParentAccessMixin, HistoryMixin, AuditMixin, RecordRefMixin, AngeeDataModel, concrete=True):
    """Polymorphic edge attaching one :class:`Tag` to a record of a taggable type.

    The ``target`` generic foreign key stores :func:`rebac.generic_target`. Each
    taggable type's app declares the ``target``-backed relation that authorizes
    the edge by its record (``permissions.zed``); :meth:`check` requires those
    relations and the models composing :class:`TaggedModel` to match.
    """

    parent_permissions = {**ParentAccessMixin.parent_permissions, "create": "write", "delete": "write"}
    system_write_reasons = ("tags.assignment.create", "tags.assignment.write")

    history_revert_permission = "delete"
    merge_policy = MergePolicy.MOVE
    merge_identity = (("tag", "content_type", "object_id"),)
    merge_policies = {"parent": MergePolicy.MOVE}
    parent_content_type: models.ForeignKey[ContentType | None] = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        on_delete=models.PROTECT,
        related_name="+",
        editable=False,
    )
    parent_object_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        editable=False,
    )
    parent = GenericForeignKey("parent_content_type", "parent_object_id")
    """Canonical authority declared by the tagged record."""

    record_ref_name = "target"
    binding_fields = ("content_type", "object_id", "parent_content_type", "parent_object_id")
    binding_move_reasons = dict.fromkeys(
        ("content_type_id", "object_id", "parent_content_type_id", "parent_object_id"), ("merge",),
    )

    @classmethod
    def parent_copy_source(cls) -> str:
        """The tagged target's tag_parent() owns the authority bind_tag_parent copies."""

        return "target"

    sqid_prefix = "tga_"

    tag = models.ForeignKey(
        "tags.Tag",
        on_delete=models.CASCADE,
        related_name="assignments",
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("content_type", "object_id")

    objects = TagAssignmentManager()

    class Meta:
        """Django model options for a tag assignment."""

        abstract = True
        ordering = ("-created_at", "sqid")
        rebac_resource_type = "tags/tag_assignment"
        indexes = (
            models.Index(fields=("parent_content_type", "parent_object_id")),
            models.Index(fields=("content_type", "object_id")),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("tag", "content_type", "object_id"),
                name="%(app_label)s_assignment_tag_content_type_object_id",
            ),
        )

    def __str__(self) -> str:
        """Return a readable label for Django displays."""

        return f"{self.tag_id}->{self.content_type_id}:{self.object_id}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save the edge; a new edge must leave its record within its tag's category maximum.

        An insert locks the record's row and the tag's row, reads the tag's
        category under that lock, writes, then judges that one record in that one
        category (:meth:`TagAssignmentManager.require_category_maximum`). Every
        insert path is judged: the ``tag`` verb, a record's ``tags`` input, a
        changeset revert's restore, a resource load and ``objects.create``.
        ``bulk_create`` is not.
        """

        if not self._state.adding:
            super().save(*args, **kwargs)
            return
        edges = type(self).objects
        with transaction.atomic(using=kwargs.get("using")):
            record = edges.lock_record(self.content_type_id, self.object_id)
            self.bind_tag_parent(record)
            category = edges.lock_tags([self.tag_id]).get(self.tag_id)
            with self.parent_write("create", reason="tags.assignment.create"):
                super().save(*args, **kwargs)
            if category is not None:
                edges.require_category_maximum(
                    models.Q(content_type=self.content_type_id, object_id=self.object_id, tag__category=category),
                    field="tags",
                )

    def bind_tag_parent(self, record: TaggedModel) -> None:
        """Bind the authority declared by the tagged owner, refusing a supplied different parent."""

        values = record.tag_parent().lookups(type(self), "parent")
        for name, value in values.items():
            supplied = getattr(self, name)
            if supplied is not None and supplied != value:
                raise ValidationError({"parent": "A tag assignment must use its target's authority."})
            setattr(self, name, value)

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        if previous is None:
            record = type(self).objects.lock_record(self.content_type_id, self.object_id)
            self.bind_tag_parent(record)
        super().validate_persistence(previous, fields=fields, reason=reason)

    @classmethod
    def accepted_target_models(cls, **kwargs: Any) -> dict[str, type[models.Model]]:
        """The TaggedModel declaration owns targets; policy relations own parents."""

        return {
            model._meta.label_lower: model
            for model in sorted(cls._meta.apps.get_models(), key=attrgetter("_meta.label_lower"))
            if issubclass(model, TaggedModel) and canonical_model(model) is model
        }

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """Require taggable models to own their canonical tag edges.

        A taggable model composes :class:`TaggedModel` on its canonical model,
        the topmost REBAC-typed MTI ancestor its edges key on. Authorization follows
        the stored ``parent`` independently of the tagged
        target. Native REBAC checks validate those parent backings; the target
        retains its ``tags`` field and delete cascade.
        """

        errors = super().check(**kwargs)
        for model in sorted(cls._meta.apps.get_models(), key=attrgetter("_meta.label")):
            if not issubclass(model, TaggedModel):
                continue
            owner = canonical_model(model)
            if owner is not None and issubclass(owner, TaggedModel):
                continue
            errors.append(
                checks.Error(
                    f"{model._meta.label} composes TaggedModel, but its rows are tagged as "
                    + (f"{owner._meta.label}, which does not." if owner else "no REBAC type."),
                    hint="Compose TaggedModel on the topmost REBAC-typed MTI ancestor.",
                    obj=model,
                    id="tags.E001",
                )
            )
        return errors



class TaggedModel(InputExtensionsMixin):
    """A model whose rows carry tags saved with the row.

    Declares the ``tag_assignments`` reverse accessor the tags read and the
    delete collector use, and consumes the ``tags`` value an owner's
    :func:`angee.tags.schema.tags_input_extensions` adds to its insert and set
    inputs: the row's write hands it here after the row is saved, in the same
    transaction. Compose it before the model base, on the topmost REBAC-typed
    MTI ancestor, and declare its authority through ``tag_parent`` and the matching
    ``tags/tag_assignment`` parent backing (:meth:`TagAssignment.check`).
    """

    tag_parent_field: ClassVar[str | None] = None
    tag_assignments = GenericRelation("tags.TagAssignment")

    def tag_parent(self) -> GenericTarget:
        """Return the canonical authority this owner declares for its tag assignments."""

        parent = getattr(self, self.tag_parent_field) if self.tag_parent_field else self
        if parent is None:
            raise ValidationError({"parent": "The tagged record has no authority parent."})
        return generic_target(parent, using=self._state.db)

    class Meta:
        """Abstract taggable composition."""

        abstract = True

    def apply_input_extensions(self, *, tags: Iterable[str] | None = None, **values: Any) -> None:
        """Make this row's tags exactly ``tags`` when given, then delegate the remaining values."""

        if tags is not None:
            assignment_model = type(self)._meta.get_field("tag_assignments").related_model
            assert assignment_model is not None and issubclass(assignment_model, TagAssignment)
            assignment_model.objects.set_for(self, tags)
        super().apply_input_extensions(**values)


def _assignments(model: type[models.Model]) -> TagAssignmentManager[Any]:
    """Return the manager of the tag edge composed beside ``model`` in its app."""

    assignment_model = apps.get_model(model._meta.app_label, "TagAssignment")
    assert issubclass(assignment_model, TagAssignment)
    return assignment_model.objects


