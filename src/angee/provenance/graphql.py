"""Optional provenance adapters over native GraphQL write and result contracts."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from functools import partial
from typing import Any

import strawberry
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, transaction
from rebac import PermissionDenied, current_actor, is_anonymous_actor
from rebac.resources import model_resource_type
from strawberry.extensions import SchemaExtension
from strawberry_django_hasura import WriteBackend

from angee.base.permissions import require_rebac_queryset
from angee.base.signals import bulk_updated, connect_for_models, publish_bulk_update
from angee.graphql.data.hasura import AngeeHasuraWriteBackend, CreationClaim
from angee.provenance.context import (
    ChangesetContext,
    changeset,
    changeset_model,
    changeset_model_label,
    require_changeset,
)


def _claimed_create(
    model: type[models.Model],
    idempotency_key: str,
    *,
    values: Any,
    create: Callable[[CreationClaim], Any],
) -> Any:
    """Insert once for one actor-scoped resource and replay its claimed row.

    An earlier creation under this actor's key is looked up first, without
    claiming, and replayed while the actor can read it: a retry returns what
    was created, whatever the actor may create now. Only a first attempt runs
    ``create``, which hands its insert the claim; the insert asks it once the
    create is decided and before anything is written. ``values`` is the
    request's input as sent, the one content the lookup and the claim both
    fingerprint, so a backend that fills values before it inserts still
    matches its retry. Anonymous callers share one actor, so their keys are
    refused.
    """

    with changeset(fresh=True), transaction.atomic():
        actor = current_actor()
        if not model_resource_type(model) or actor is None:
            raise ImproperlyConfigured("Idempotent resources require an actor-scoped queryset.")
        if is_anonymous_actor(actor):
            raise ValidationError({"idempotency_key": "Sign in to use an idempotency key."})
        claims = changeset_model().objects
        scope = f"graphql.create:{model._meta.label_lower}:{actor}"
        unavailable = ValidationError({"idempotency_key": "The claimed creation result is unavailable."})

        def readable(created: models.Model) -> Any:
            instance = require_rebac_queryset(model, actor=actor).filter(pk=created.pk).first()
            if instance is None:
                raise PermissionDenied("The claimed creation result is not readable.")
            return instance

        earlier = claims.replay_created(scope, idempotency_key, values=values, model=model, unavailable=unavailable)
        if earlier is not None:
            return readable(earlier)
        replayed: list[Any] = []

        def claim() -> Any:
            created = claims.claim_created(
                scope, idempotency_key, values=values, model=model, unavailable=unavailable,
            )
            if created is None:
                return None
            replayed.append(readable(created))
            return replayed[0]

        instance = create(claim)
        if not replayed:
            require_changeset().record_created(instance)
        return instance


class ClaimingWriteBackend:
    """Decorate native writes with actor-scoped creation claims and replay."""

    def __init__(self, model: type[models.Model], backend: WriteBackend) -> None:
        self.model = model
        self.backend = backend

    def __getattr__(self, name: str) -> Any:
        return getattr(self.backend, name)

    def create(
        self, info: strawberry.Info, data: dict[str, Any], *, idempotency_key: str | None = None,
    ) -> Any:
        """Create as the backend does; with a key, replay an earlier creation or claim this one.

        Without a key nothing happens ahead of the backend. With one, the
        request's input is the key's content; an Angee backend asks the claim
        at its own decision point, and any other backend's create runs once it
        is claimed.
        """

        if idempotency_key is None:
            return self.backend.create(info, data)
        backend = self.backend
        if isinstance(backend, AngeeHasuraWriteBackend):
            return _claimed_create(
                self.model, idempotency_key, values=data, create=lambda claim: backend.create(info, data, claim=claim),
            )

        def claim_first(claim: CreationClaim) -> Any:
            replay = claim()
            return replay if replay is not None else backend.create(info, data)

        return _claimed_create(self.model, idempotency_key, values=data, create=claim_first)


def write_backend(model: type[models.Model], backend: WriteBackend) -> tuple[WriteBackend, dict[str, Any]]:
    """Add the native root argument only alongside the backend that implements it."""

    return ClaimingWriteBackend(model, backend), {"idempotency_key": str | None}


class _ChangesetExtension(SchemaExtension):
    """Mark native handled errors on the operation's attribution boundary."""

    def _boundary(self) -> ChangesetContext:
        context = self.execution_context.context
        independent = getattr(context, "on_independent_write", None)
        return changeset(
            fresh=bool(getattr(context, "separate_write", False)),
            transactional=independent is not None,
            on_independent_write=independent,
        )

    def _mark_failed(self, mark_failed: Callable[[], None]) -> None:
        result = self.execution_context.result
        if self.execution_context.pre_execution_errors or result is not None and result.errors:
            mark_failed()


class ChangesetExtension(_ChangesetExtension):
    """Join transport attribution, or own a boundary for direct sync execution."""

    def on_operation(self) -> Iterator[None]:
        with self._boundary() as mark_failed:
            yield
            self._mark_failed(mark_failed)


class AsyncChangesetExtension(_ChangesetExtension):
    """Close direct async execution in the attribution owner's worker thread."""

    async def on_operation(self) -> AsyncIterator[None]:
        async with self._boundary() as mark_failed:
            yield
            self._mark_failed(mark_failed)


def schema_extension(*, sync: bool) -> type[SchemaExtension]:
    """Select the native operation hook for Strawberry's execution mode."""

    return ChangesetExtension if sync else AsyncChangesetExtension


def setup_graphql() -> None:
    """Bind changeset closure publication without changing storage behavior."""

    connect_for_models(
        bulk_updated, partial(publish_bulk_update, broadcast=False),
        applies=lambda model: model._meta.label_lower == changeset_model_label().lower(),
        dispatch_uid="provenance.changeset_closed",
    )
