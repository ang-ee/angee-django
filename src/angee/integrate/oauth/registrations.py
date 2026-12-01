"""Public registration readiness within Strawberry's operation lifetime.

Provider presets belong to the composed implementation registry. This snapshot
contains configured OAuth registrations by slug, read with their readiness facts
alone (``OAuthClient.readiness_fields``), never their secret material.
"""

from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from typing import Any

from django.apps import apps
from rebac import system_context
from strawberry.extensions import SchemaExtension

_ready: ContextVar[dict[str, Mapping[str, Any]] | None] = ContextVar(
    "integrate.ready_oauth_registrations", default=None,
)


def ready_registrations() -> Mapping[str, Any]:
    """Evaluate the registration owner's readiness on its preferred public rows, by slug."""

    model = apps.get_model("integrate", "OAuthClient")
    with system_context(reason="integrate.oauth.public_readiness"):
        return {row.slug: row for row in model.objects.ready_registrations()}


def operation_registrations() -> Mapping[str, Any]:
    """Reuse the operation's readiness snapshot; callers outside GraphQL get a fresh public read."""

    operation = _ready.get()
    if operation is None:
        return ready_registrations()
    if "ready" not in operation:
        operation["ready"] = ready_registrations()
    return operation["ready"]


class OAuthRegistrationExtension(SchemaExtension):
    """Keep cached readiness local to one GraphQL operation."""

    def on_operation(self) -> Iterator[None]:
        token = _ready.set({})
        try:
            yield
        finally:
            _ready.reset(token)
