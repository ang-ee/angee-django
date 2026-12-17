"""Expose an Angee model through the Hasura GraphQL convention.

``strawberry-django-hasura`` builds the API (``notes``, ``notes_by_pk``,
``insert_notes_one``, ``update_notes_by_pk``, ``delete_notes_by_pk``). This
module supplies the two things it leaves to the application: which rows a
request may read, and how a write is applied.
"""

from __future__ import annotations

from typing import Any

import strawberry
from django.db import models, transaction
from strawberry_django_hasura import hasura_resource
from strawberry_django_hasura.resource import HasuraResource


class AngeeHasuraWriteBackend:
    """Apply Hasura writes through the model, as the request's user.

    The model owns validation and permission: ``full_clean`` validates and the
    record's own ``save`` and ``delete`` refuse a write the actor may not make.
    A row the actor cannot read does not exist for an update or delete.
    """

    def __init__(self, model: type[models.Model]) -> None:
        self.model = model

    @transaction.atomic
    def create(self, info: strawberry.Info, data: dict[str, Any]) -> models.Model:
        instance = self.model(**data)
        instance.full_clean()
        instance.save()
        return instance

    @transaction.atomic
    def update(self, info: strawberry.Info, pk: str, data: dict[str, Any]) -> models.Model:
        instance = self.model.objects.with_public_id(pk).get()
        for name, value in data.items():
            setattr(instance, name, value)
        instance.full_clean()
        instance.save()
        return instance

    @transaction.atomic
    def delete(self, info: strawberry.Info, pk: str) -> models.Model | None:
        instance = self.model.objects.with_public_id(pk).first()
        if instance is None:
            return None
        deleted_pk = instance.pk
        instance.delete()
        instance.pk = deleted_pk  # the response still names the deleted row
        return instance


def hasura_model_resource(
    node: type,
    *,
    model: type[models.Model],
    name: str,
    write_backend: AngeeHasuraWriteBackend | None = None,
    **options: Any,
) -> HasuraResource:
    """Build the Hasura API for ``model``, read through its permission-scoped manager.

    ``options`` are ``hasura_resource``'s own: ``filterable``, ``sortable``,
    ``aggregatable``, ``writable`` and the rest.
    """

    return hasura_resource(
        node,
        model=model,
        name=name,
        id_column="sqid",
        get_queryset=lambda info: model.objects.all(),
        write_backend=write_backend or AngeeHasuraWriteBackend(model),
        **options,
    )
