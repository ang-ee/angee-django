"""View-as: a platform admin serves a GraphQL request as another person, read-only."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden, JsonResponse
from django.urls import Resolver404, resolve
from rebac import actor_context
from rebac.actors import is_sudo

from angee.graphql.views import graphql_endpoint
from angee.iam.schema import ViewAsReadOnlyExtension, schemas

logger = logging.getLogger(__name__)

# A preview is safe only where the read-only guard runs, so any other schema is refused.
GUARDED_SCHEMAS = frozenset(name for name, bucket in schemas.items() if ViewAsReadOnlyExtension in bucket["extensions"])


@dataclass
class ViewAs:
    """Who is really signed in and whom they view as, bound to one request as ``request.view_as``."""

    real_user: Any
    target: Any
    operations: list[str] = field(default_factory=list)


class ViewAsMiddleware:
    """Serve a GraphQL request carrying ``X-Angee-View-As: <public id>`` as that person.

    Only schemas with IAM's read-only guard preview; any other path with the header is refused.
    The real user must be signed in and admitted by ``User.objects.admit_view_as``. The request
    runs as the target inside a transaction that is always rolled back.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        target_id = request.headers.get("X-Angee-View-As")
        if target_id is None:
            return self.get_response(request)
        if not self._previews(request):
            return HttpResponseForbidden("View-as previews guarded GraphQL schemas only.")
        real_user = request.user
        target = None
        if real_user.is_authenticated and not is_sudo():
            target = get_user_model().objects.admit_view_as(real_user, target_id)
        if target is None:
            logger.warning(
                "View-as denied: real_actor=%s target=%s path=%s",
                real_user.public_id if real_user.is_authenticated else None,
                target_id,
                request.path,
            )
            refusal = {"message": "View-as is not permitted.", "extensions": {"code": "FORBIDDEN", "kind": "denial"}}
            return JsonResponse({"errors": [refusal]}, status=403)
        preview = ViewAs(real_user=real_user, target=target)
        request.view_as = preview
        request.user = target
        try:
            with actor_context(target), transaction.atomic():
                try:
                    return self.get_response(request)
                finally:
                    transaction.set_rollback(True)
        finally:
            request.user = real_user
            del request.view_as
            logger.info(
                "View-as request: real_actor=%s target=%s path=%s operations=%s",
                real_user.public_id,
                target.public_id,
                request.path,
                tuple(preview.operations),
            )

    @staticmethod
    def _previews(request: HttpRequest) -> bool:
        try:
            match = resolve(request.path_info)
        except Resolver404:
            return False
        return match.func is graphql_endpoint and match.kwargs["schema_name"] in GUARDED_SCHEMAS
