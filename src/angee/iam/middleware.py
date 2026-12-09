"""IAM HTTP middleware."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from asgiref.sync import iscoroutinefunction, markcoroutinefunction, sync_to_async
from rebac import bearer_token
from rebac.actors import current_actor, enforcing, get_actor_resolver, set_current_actor


class BearerTokenCsrfExemptMiddleware:
    """Mark bearer-token requests as CSRF-exempt.

    Browser session requests remain protected by Django's CSRF middleware.
    Bearer clients present credentials explicitly through the Authorization
    header, so they follow the token-authentication CSRF shape.
    """

    def __init__(self, get_response: Callable[[Any], Any]) -> None:
        """Store the next middleware or view callable."""

        self.get_response = get_response

    def __call__(self, request: Any) -> Any:
        """Exempt syntactic Bearer requests before CSRF's view check runs."""

        if bearer_token(request):
            request._dont_enforce_csrf_checks = True
        return self.get_response(request)


class RequesterIdentityMiddleware:
    """Keep the signed-in requester as the ambient actor while REBAC enforcement is off.

    rebac's ``ActorMiddleware`` returns before resolving anyone when
    ``REBAC_ENABLED`` is False, although its Channels consumer still pins the
    connection's user. Owners that read the requester from ``current_actor()``
    (download tokens, decision requesters, follower projections) then act for
    nobody or raise ``NoActorResolvedError``. With enforcement off nothing is
    checked either way; this keeps only who is asking. With enforcement on the
    request passes through untouched and rebac's middleware owns the identity.
    Delete this once rebac's middleware keeps the identity with enforcement off.
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Callable[[Any], Any]) -> None:
        """Store the next callable and match its sync or async mode."""

        self.get_response = get_response
        self._async_mode = iscoroutinefunction(get_response)
        if self._async_mode:
            markcoroutinefunction(self)

    def __call__(self, request: Any) -> Any:
        """Run the request as its resolved requester when enforcement is off."""

        if self._async_mode:
            return self.__acall__(request)
        if enforcing():
            return self.get_response(request)
        with _acting(get_actor_resolver()(request)):
            return self.get_response(request)

    async def __acall__(self, request: Any) -> Any:
        """Resolve the lazy session user off the event loop, then run as it."""

        if enforcing():
            return await self.get_response(request)
        with _acting(await sync_to_async(get_actor_resolver())(request)):
            return await self.get_response(request)


@contextmanager
def _acting(actor: Any) -> Iterator[None]:
    """Bind ``actor`` as the ambient actor for one request and restore the previous one."""

    previous = current_actor()
    set_current_actor(actor)
    try:
        yield
    finally:
        set_current_actor(previous)
