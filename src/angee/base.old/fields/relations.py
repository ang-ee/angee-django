"""Native relation fields with foundation-owned collection behavior."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.db import DEFAULT_DB_ALIAS, models
from rebac.field_backing import canonical_model


class RetainedGenericRelation(GenericRelation):
    """Query retained edges without collecting them on the target's deletion."""

    def bulk_related_objects(
        self, objs: Sequence[models.Model], using: str = DEFAULT_DB_ALIAS,
    ) -> models.QuerySet[models.Model]:
        return models.QuerySet(model=self.related_model, using=using).none()


def generic_pointer_model(model: type[models.Model]) -> type[models.Model]:
    """Return the model a generic pointer stores for rows of ``model``.

    A gated row is named by its canonical REBAC model
    (:func:`rebac.field_backing.canonical_model`), so a multi-table child shares
    its typed parent's edges and the schema's target relations reach it. An
    ungated row, which no schema relation can name, keeps its own concrete
    model: Django's generic-pointer default. Only an edge that admits ungated
    rows (a chatter thread, an import record link) uses this; an edge whose
    schema authorizes its target stores :func:`rebac.generic_target` directly.
    """

    return canonical_model(model) or model._meta.concrete_model or model


def generic_pointer_target(record: models.Model) -> tuple[ContentType, Any]:
    """Return the content type and id a generic pointer stores for ``record``.

    :func:`rebac.generic_target`'s identity for a gated row, Django's own for an
    ungated one; see :func:`generic_pointer_model`.
    """

    return ContentType.objects.get_for_model(generic_pointer_model(type(record))), record.pk


def primary_key_lineage(model: type[models.Model]) -> Iterator[type[models.Model]]:
    """Yield ``model`` then each concrete MTI ancestor it shares its primary key with.

    Follows only the single primary-key ``parent_link`` at each level. A secondary MTI
    parent keeps its own primary key, so ``model``'s pk does not address that row and
    fanning an edge or grant onto its content type would corrupt; more than one concrete
    parent path is that ambiguous multiple-MTI shape and fails fast.
    """

    current: type[models.Model] | None = model
    while current is not None:
        yield current
        parents = current._meta.parents
        if len(parents) > 1:
            raise ValueError(
                f"{current._meta.label} has more than one concrete parent; a canonical "
                "record target is defined only along a single primary-key MTI chain."
            )
        pk = current._meta.pk
        current = pk.related_model if isinstance(pk, models.OneToOneField) and pk.remote_field.parent_link else None


def canonical_link_path(model: type[models.Model]) -> tuple[str, ...]:
    """Return the primary-key parent links from ``model`` up to its canonical REBAC model.

    A relation declared on the canonical model, such as the ``GenericRelation`` a
    polymorphic edge keys on through :func:`rebac.generic_target`, is reached from a
    multi-table child through these links: Django's generic relation would key the
    child's rows on the child's own content type, which no edge stores. Empty for a
    canonical model, a proxy of one, or an ungated model.
    """

    target = canonical_model(model)
    if target is None:
        return ()
    chain = list(primary_key_lineage(model._meta.concrete_model or model))
    if target not in chain:
        raise ValueError(f"{model._meta.label} does not share its primary key with {target._meta.label}.")
    links = []
    for step, parent in zip(chain, chain[1:], strict=False):
        if step is target:
            break
        link = step._meta.parents[parent]
        if link is None:
            raise ImproperlyConfigured(f"{step._meta.label} has no concrete parent link to {parent._meta.label}.")
        links.append(link.name)
    return tuple(links)
