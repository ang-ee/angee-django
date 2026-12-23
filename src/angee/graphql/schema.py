"""Assemble a named GraphQL schema from the installed apps' contributions.

An addon contributes by defining ``schemas`` in its ``schema`` module: a mapping
of schema name to lists of queries, mutations, types, extensions and Hasura
resources. A resource contributes its roots, types and frontend metadata together.
Only addons are asked: an unrelated app may have a ``schema`` module of its own.
"""

from __future__ import annotations

import logging
import traceback
from importlib import import_module
from typing import Any

import strawberry
from django.apps import apps
from django.conf import settings
from django.core.exceptions import (
    NON_FIELD_ERRORS,
    BadRequest,
    ImproperlyConfigured,
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.utils.module_loading import module_has_submodule
from django_compose.components import installed_components
from rebac import NoActorError
from strawberry.tools import merge_types
from strawberry.types import ExecutionContext
from strawberry_django_hasura import hasura_config

from angee.base.exceptions import DomainError, StaleRevisionError, TransitionNotAllowed
from angee.graphql.actions import ActionQuery
from angee.graphql.impl import ConsoleImplChoicesQuery
from angee.graphql.related_counts import RelatedCountQuery
from angee.graphql.trash import TrashMutation
from graphql import GraphQLError

logger = logging.getLogger(__name__)


class AngeeSchema(strawberry.Schema):
    def process_errors(self, errors: list[GraphQLError], execution_context: ExecutionContext | None = None) -> None:
        """Give each refusal its code and kind; hide and log every other error.

        ``kind`` tells clients how to treat an answer without knowing its code: ``refusal``
        (show it, the write was refused), ``denial`` (show it, the user may not), or
        ``internal`` (a bug, nothing to show).

        Strawberry calls this for every phase before the response is built. It replaces
        Strawberry's own logging, which prints the request text and so any secret written
        inline in it.
        """

        for error in errors:
            original = error.original_error
            if original is None or isinstance(original, GraphQLError):
                # graphql-core's parse and validation errors, or an authored GraphQLError.
                continue
            refusal = self._refusal(original)
            if refusal is None:
                logger.error(
                    "Unexpected GraphQL error (%s) at %s.\n%s",
                    type(original).__name__,
                    error.path,
                    "".join(traceback.format_tb(original.__traceback__)),
                )
                error.message = "An unexpected error occurred."
                error.extensions = {"code": "INTERNAL", "kind": "internal"}
                # Exception values can hold secrets; only the class, path and frames are logged.
                error.original_error = None
            else:
                error.message, error.extensions = refusal

    def _refusal(self, error: BaseException) -> tuple[str, dict[str, Any]] | None:
        """The message and extensions a client sees for an expected refusal, or ``None`` for a bug."""

        if isinstance(error, NoActorError):
            return "Authentication required.", {"code": "UNAUTHENTICATED", "kind": "denial"}
        if isinstance(error, PermissionDenied):
            return "Permission denied.", {"code": "PERMISSION_DENIED", "kind": "denial"}
        if isinstance(error, DomainError):
            extensions: dict[str, Any] = {"code": error.code, "kind": error.kind}
            if isinstance(error, StaleRevisionError):
                extensions["current_revision"] = error.current
            return error.message or error.code, extensions
        if isinstance(error, TransitionNotAllowed | ObjectDoesNotExist):
            return "The requested operation was refused.", {"code": "BAD_USER_INPUT", "kind": "refusal"}
        if isinstance(error, BadRequest):
            return str(error), {"code": "BAD_USER_INPUT", "kind": "refusal"}
        # Only an explicit ``raise ... from``: an error raised while handling one is a bug, not a refusal.
        cause: BaseException | None = error
        while cause is not None and not isinstance(cause, ValidationError):
            cause = cause.__cause__
        if cause is None:
            return None
        return " ".join(cause.messages), {"code": "VALIDATION", "kind": "refusal", **_validation_messages(cause)}


def _validation_messages(error: ValidationError) -> dict[str, Any]:
    """Messages keyed by field name, which the schema keeps verbatim, so a form shows each under its input."""

    if not hasattr(error, "error_dict"):
        return {"validationErrors": {}, "formErrors": list(error.messages)}
    messages = error.message_dict
    form = messages.pop(NON_FIELD_ERRORS, [])
    return {"validationErrors": messages, "formErrors": form}


def schema_parts() -> dict[str, dict[str, list[Any]]]:
    """Collect schema contributions once per discovery, in installed app order."""
    addons = installed_components(settings.COMPOSE_COMPONENT_GROUP).providers
    result: dict[str, dict[str, list[Any]]] = {}
    for config in apps.get_app_configs():
        if config.name not in addons or not module_has_submodule(config.module, "schema"):
            continue
        contributions = getattr(import_module(f"{config.name}.schema"), "schemas", {})
        for name, contributed in contributions.items():
            if not isinstance(name, str) or not name.isidentifier():
                raise ImproperlyConfigured(f"{config.name} declares invalid GraphQL schema name {name!r}.")
            parts = result.setdefault(name, {
                "query": [], "mutation": [], "types": [], "extensions": [], "resources": [],
            })
            for key, values in contributed.items():
                if key not in parts:
                    raise ImproperlyConfigured(f"{config.name} contributes unsupported {key!r} to schema {name!r}.")
                parts[key].extend(values)
    for parts in result.values():
        for resource in parts["resources"]:
            parts["query"].append(resource.query)
            parts["mutation"].append(resource.mutation)
            parts["types"].extend((resource.node_type, *resource.types))

    # Extend only the endpoints declared by this host's addons.
    for name in ("public", "console"):
        if name in result:
            result[name]["mutation"].append(TrashMutation)
    if "console" in result:
        result["console"]["query"].extend((ActionQuery, RelatedCountQuery, ConsoleImplChoicesQuery))
    return result


def build_schema(name: str, *, parts: dict[str, list[Any]] | None = None) -> AngeeSchema:
    """Build the same named schema for HTTP serving and the compose snapshot."""
    if parts is None:
        parts = schema_parts().get(name)
    if not parts or not parts["query"]:
        raise ImproperlyConfigured(f"No enabled addon contributes a query to the {name!r} GraphQL schema.")
    return AngeeSchema(
        query=merge_types("Query", tuple(parts["query"])),
        mutation=merge_types("Mutation", tuple(parts["mutation"])) if parts["mutation"] else None,
        types=parts["types"],
        extensions=parts["extensions"],
        config=hasura_config(),
    )
