from __future__ import annotations

from django.core.management.base import CommandError
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET
from django_compose.provision import require_provisioned


@require_GET
def readiness(request: HttpRequest) -> JsonResponse:
    """Answer the stack's readiness probe: whether the database is provisioned."""
    del request
    try:
        require_provisioned(using="default", timeout=0)
    except CommandError as error:
        return JsonResponse({"ready": False, "error": str(error)}, status=503)
    return JsonResponse({"ready": True})
