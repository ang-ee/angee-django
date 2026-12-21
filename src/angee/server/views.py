from __future__ import annotations

from django.conf import settings
from django.core.management.base import CommandError
from django.http import HttpRequest, JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.http import require_GET
from django_compose.provision import require_provisioned


@require_GET
def csrf_token(request: HttpRequest) -> JsonResponse:
    """Bootstrap browser requests and let the client follow Django's cookie rotation at login."""
    readable = not (settings.CSRF_USE_SESSIONS or settings.CSRF_COOKIE_HTTPONLY)
    return JsonResponse({"token": get_token(request), "cookieName": settings.CSRF_COOKIE_NAME if readable else None})


@require_GET
def readiness(request: HttpRequest) -> JsonResponse:
    """Answer the stack's readiness probe: whether the database is provisioned."""
    del request
    try:
        require_provisioned(using="default", timeout=0)
    except CommandError as error:
        return JsonResponse({"ready": False, "error": str(error)}, status=503)
    return JsonResponse({"ready": True})
