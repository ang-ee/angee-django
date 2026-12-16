"""GraphQL schema contributions for Angee tags.

Exposed on the admin console. :class:`Tag` and :class:`TagCategory` get ordinary
CRUD, and a tag's ``category`` is written by the category's public id; the polymorphic
:class:`TagAssignment` edge is **not** an ordinary resource insert, so it is
written through the authored ``tag`` / ``untag`` mutations and read through the
authored ``tag_assignments`` query — all thin dispatchers into
:class:`~angee.tags.models.TagAssignmentManager`, which writes under the calling
actor: the edge's gates enforce the tagged record owner's declared tag authority,
whoever curates the vocabulary.

Owners of taggable models compose :class:`TaggedNode` onto their console node
type to read a row's tags as a batched, actor-scoped relation list, and
:func:`tags_input_extensions` onto that resource's insert and set inputs, so a
record form edits ``tags`` like any field and the row's save writes them
(:class:`~angee.tags.models.TaggedModel`).
"""

from __future__ import annotations

from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.db import models
from rebac import current_actor
from rebac.graphql.strawberry_django import optimize
from strawberry import auto
from strawberry.types import get_object_definition
from strawberry_django.fields.field import StrawberryDjangoField
from strawberry_django.queryset import run_type_get_queryset

from angee.base.querysets import require_rebac_queryset
from angee.base.fields.relations import canonical_link_path
from angee.graphql.data.hasura import (
    AngeeHasuraWriteBackend,
    declared_hasura_resource_fields,
    declared_hasura_write_relation_fields,
    hasura_model_resource,
)
from angee.graphql.ids import PublicID
from angee.graphql.node import AngeeNode
from angee.tags.models import Tag as TagModel
from angee.tags.models import TagAssignmentQuerySet

Tag = apps.get_model("tags", "Tag")
TagAssignment = apps.get_model("tags", "TagAssignment")
TagCategory = apps.get_model("tags", "TagCategory")


@strawberry_django.type(TagCategory)
class TagCategoryType(AngeeNode):
    """Admin projection of one tag category: its name, order and per-record maximum."""

    name: auto
    description: auto
    position: auto
    max_per_record: auto
    is_archived: auto
    created_at: auto
    updated_at: auto


@strawberry_django.type(Tag)
class TagType(AngeeNode):
    """Admin projection of one tag in the vocabulary, with its category as a display node."""

    name: auto
    color: auto
    attention: auto
    category: TagCategoryType | None
    is_archived: auto
    created_at: auto
    updated_at: auto


@strawberry_django.type(TagAssignment)
class TagAssignmentType(AngeeNode):
    """Admin projection of one polymorphic tag edge, with its target addressed publicly."""

    tag: TagType
    created_at: auto

    @strawberry_django.field(only=["content_type_id", "object_id"])
    def target_type(self) -> str:
        """Return the target row's REBAC resource type (e.g. ``parties/party``)."""

        return cast(Any, self).record_ref.resource_type

    @strawberry_django.field(only=["content_type_id", "object_id"])
    def target_id(self) -> PublicID:
        """Return the target row's public id."""

        return PublicID(cast(Any, self).record_public_id)


_TAG_EDGES_ATTR = "_angee_tag_edges"
"""Where the batched prefetch parks each row's readable tag edges."""


def _tag_edges_prefetch(info: strawberry.Info) -> models.Prefetch:
    """Prefetch each selected row's readable tag edges with their tags, once per page.

    Both querysets are actor-scoped, so an edge whose tag or record the actor
    cannot read never reaches the row, and the inner tag queryset carries the
    selected ``TagType`` hints. The REBAC optimizer stamps and rescopes the outer lookup.
    A multi-table child's edges key on its canonical ancestor, which declares
    ``tag_assignments``, so the lookup climbs the child's parent links to it.
    """

    actor = current_actor()
    field = cast(StrawberryDjangoField, info._field)
    tags: models.QuerySet[TagModel] = require_rebac_queryset(Tag, actor=actor).with_action("read")
    tags = optimize(run_type_get_queryset(tags, field.django_type, info), info)
    assignments = cast("TagAssignmentQuerySet[Any]", require_rebac_queryset(TagAssignment, actor=actor))
    edges = (
        assignments.with_action("read")
        .scoped()
        .by_tag()
        .prefetch_related(
            models.Prefetch("tag", queryset=tags),
        )
    )
    links = canonical_link_path(field.origin_django_type.model) if field.origin_django_type else ()
    return models.Prefetch("__".join((*links, "tag_assignments")), queryset=edges, to_attr=_TAG_EDGES_ATTR)


def _prefetched_tag_edges(row: models.Model) -> Any:
    """Return the edges the batched prefetch parked on ``row``'s canonical ancestor, if it ran."""

    owner: models.Model | None = row
    for link in canonical_link_path(type(row)):
        owner = owner._state.fields_cache.get(link) if owner is not None else None
    return getattr(owner, _TAG_EDGES_ATTR, None) if owner is not None else None


@strawberry.type
class TaggedNode:
    """Project a model's tags as a relation list on its node type.

    Compose alongside the node base, e.g. ``class FileType(TaggedNode, AngeeNode)``,
    or through a console ``type_extensions`` donor when the node type is shared
    with another schema; the model composes :class:`~angee.tags.models.TaggedModel`.
    With :func:`tags_input_extensions` on the resource's inputs, resource metadata
    projects ``tags`` as a writable ``list`` relation to ``tags.Tag``, which a
    form edits as its standard to-many chips field and saves with the row.
    """

    @strawberry_django.field(prefetch_related=[_tag_edges_prefetch])
    def tags(self) -> list[TagType]:
        """Return the actor-readable tags on this row, in the tag vocabulary's order."""

        row = cast(Any, self)
        edges = _prefetched_tag_edges(row)
        if edges is None:
            # An unoptimized root (a mutation payload, a hand-resolved row): one
            # actor-scoped read for this row alone.
            edges = TagAssignment.objects.for_record(row).by_tag().rebac_select_related("tag")
        return cast(list[TagType], [edge.tag for edge in edges])


@strawberry.input
class TagsInput:
    """The wanted tags of a written row, by public id; omitted, its tags stay as they are."""

    tags: list[PublicID] | None = strawberry.UNSET


def tags_input_extensions(resource: Any) -> list[type]:
    """Return ``tags`` donors for ``resource``'s insert and set inputs, for an owner's ``input_extensions``.

    The write backend hands the value to the written row's
    :meth:`~angee.tags.models.TaggedModel.apply_input_extensions` in the row's
    transaction, and resource metadata marks the field writable.
    """

    donors: list[type] = []
    for surface, accepted in (
        (resource.insert_input_type, resource.insertable_fields),
        (resource.set_input_type, resource.updatable_fields),
    ):
        # A resource that takes no inserts (or no updates) has no such input to extend.
        if surface is None or not accepted:
            continue
        name = get_object_definition(surface, strict=True).name
        donors.append(
            strawberry.input(name=name, extend=True)(
                type(
                    f"{name}_tags",
                    (TagsInput,),
                    {
                        "__doc__": f"The ``tags`` a ``{name}`` write saves with its row.",
                    },
                )
            )
        )
    return donors


def _donor_axes(model: type[models.Model]) -> dict[str, tuple[str, ...]]:
    """Return the query and write axes ``model``'s donors declare, keyed as ``hasura_model_resource`` takes them.

    A consumer's same-row donor (a company scope, say) declares each axis it
    supports through ``hasura_<axis>_fields``; the resources below compose them
    beside their own fields.
    """

    return {
        axis: declared_hasura_resource_fields(model, f"hasura_{axis}_fields")
        for axis in ("filterable", "sortable", "aggregatable", "groupable", "insertable", "updatable")
    }


_TAG_AXES = _donor_axes(Tag)
_TAG_BASE_WRITABLE_FIELDS = ("name", "color", "attention", "category", "is_archived")

_TAG_RESOURCE = hasura_model_resource(
    TagType,
    model=Tag,
    name="tags",
    get_queryset=lambda info: Tag.objects.canonical(),
    filterable=["id", "name", "attention", "category", "is_archived", *_TAG_AXES["filterable"]],
    sortable=["name", "created_at", "updated_at", *_TAG_AXES["sortable"]],
    aggregatable=["id", *_TAG_AXES["aggregatable"]],
    groupable=["attention", "category", "is_archived", *_TAG_AXES["groupable"]],
    insertable=[*_TAG_BASE_WRITABLE_FIELDS, *_TAG_AXES["insertable"]],
    updatable=[*_TAG_BASE_WRITABLE_FIELDS, *_TAG_AXES["updatable"]],
    write_backend=AngeeHasuraWriteBackend(
        Tag,
        public_id_fields=("category", *declared_hasura_write_relation_fields(Tag)),
    ),
    id_column="sqid",
)

_TAG_CATEGORY_AXES = _donor_axes(TagCategory)
_TAG_CATEGORY_BASE_WRITABLE_FIELDS = ("name", "description", "position", "max_per_record", "is_archived")

_TAG_CATEGORY_RESOURCE = hasura_model_resource(
    TagCategoryType,
    model=TagCategory,
    name="tag_categories",
    filterable=["id", "name", "is_archived", *_TAG_CATEGORY_AXES["filterable"]],
    sortable=["position", "name", "created_at", "updated_at", *_TAG_CATEGORY_AXES["sortable"]],
    aggregatable=["id", *_TAG_CATEGORY_AXES["aggregatable"]],
    groupable=["is_archived", *_TAG_CATEGORY_AXES["groupable"]],
    insertable=[*_TAG_CATEGORY_BASE_WRITABLE_FIELDS, *_TAG_CATEGORY_AXES["insertable"]],
    updatable=[*_TAG_CATEGORY_BASE_WRITABLE_FIELDS, *_TAG_CATEGORY_AXES["updatable"]],
    write_backend=AngeeHasuraWriteBackend(
        TagCategory,
        public_id_fields=declared_hasura_write_relation_fields(TagCategory),
    ),
    id_column="sqid",
)


@strawberry.type
class TagQuery:
    """Reads for a target row's tag assignments."""

    @strawberry.field(name="tag_assignments")
    def tag_assignments(self, target_type: str, target_id: PublicID) -> list[TagAssignmentType]:
        """Return the tag assignments on one target row the actor reads, with their tags."""

        rows = TagAssignment.objects.for_target(target_type, str(target_id)).rebac_select_related("tag")
        return cast(list[TagAssignmentType], list(rows))


@strawberry.type
class TagMutation:
    """Authored writes for the polymorphic tag edge (not an ordinary resource insert)."""

    @strawberry.mutation(name="tag")
    def tag(self, target_type: str, target_id: PublicID, tag_ids: list[PublicID]) -> list[TagAssignmentType]:
        """Attach each tag idempotently under the target owner's declared tag authority."""

        assignments = TagAssignment.objects.attach(target_type, str(target_id), [str(tag_id) for tag_id in tag_ids])
        return cast(list[TagAssignmentType], assignments)

    @strawberry.mutation(name="untag")
    def untag(self, target_type: str, target_id: PublicID, tag_ids: list[PublicID]) -> bool:
        """Detach each tag under the target owner's declared tag authority."""

        TagAssignment.objects.detach(target_type, str(target_id), [str(tag_id) for tag_id in tag_ids])
        return True


schemas = {
    "console": {
        "query": [TagQuery, _TAG_RESOURCE.query, _TAG_CATEGORY_RESOURCE.query],
        "mutation": [TagMutation, _TAG_RESOURCE.mutation, _TAG_CATEGORY_RESOURCE.mutation],
        "types": [
            TagType,
            TagCategoryType,
            TagAssignmentType,
            *_TAG_RESOURCE.types,
            *_TAG_CATEGORY_RESOURCE.types,
        ],
    },
}
