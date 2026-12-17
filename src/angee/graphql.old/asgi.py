"""ASGI subscription routes and the read-scope warm for prebuilt GraphQL deployments."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from threading import Thread
from typing import cast

from asgiref.typing import ASGI3Application
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from django.urls import re_path

from angee.base.addons import addon_contribution, addon_modules
from angee.graphql.access import warm_read_scopes
from angee.graphql.consumers import AngeeGraphQLWSConsumer
from angee.graphql.middleware import WebsocketOriginValidator
from angee.graphql.schema import GraphQLSchemas

logger = logging.getLogger(__name__)


def protocols() -> dict[str, ASGI3Application]:
    """Contribute the single Channels WebSocket owner to ``angee.server.asgi``."""

    return {"websocket": websocket_application()}


def lifespans() -> list[Callable[[], AbstractAsyncContextManager[None]]]:
    """Warm the console's read scopes in each serving worker unless ``ANGEE_GRAPHQL_WARM_READ_SCOPES`` is off."""

    return [warming_read_scopes] if settings.ANGEE_GRAPHQL_WARM_READ_SCOPES else []


@asynccontextmanager
async def warming_read_scopes() -> AsyncIterator[None]:
    """Start the warm in a daemon thread: the worker's startup and first requests never wait for it."""

    Thread(target=_warm_console_read_scopes, name="angee-graphql-warm-read-scopes", daemon=True).start()
    yield


def _warm_console_read_scopes() -> None:
    """Warm the console schema's resources, logging any failure; reads then compile on first use."""

    try:
        schemas = GraphQLSchemas.from_discovery()
        if "console" in schemas.names():
            warm_read_scopes(schemas.resources("console"))
    except Exception:
        logger.exception("Warming the console's REBAC read scopes failed; each read compiles its own scope.")
    finally:
        connections.close_all()


def websocket_urlpatterns() -> list[object]:
    """Return GraphQL WebSocket URL routes for installed schemas."""

    schemas = GraphQLSchemas.from_discovery()
    return [
        re_path(
            rf"^graphql/{re.escape(name)}/$",
            AngeeGraphQLWSConsumer.as_asgi(schema=schemas.build(name)),
        )
        for name in schemas.names()
    ]


def websocket_application() -> ASGI3Application:
    """Compose installed WebSocket routes with native Channels auth and origin policy."""

    from channels.auth import AuthMiddlewareStack
    from channels.routing import URLRouter

    patterns: list[object] = []
    wrappers: list[object] = []
    for _config, module in addon_modules("asgi"):
        patterns.extend(addon_contribution(module, "websocket_urlpatterns"))
        wrappers.extend(addon_contribution(module, "websocket_middleware", allow_callable=False))
    application = cast(ASGI3Application, URLRouter(patterns))
    for wrapper in reversed(wrappers):
        if not callable(wrapper):
            raise ImproperlyConfigured("asgi.websocket_middleware must contain callables")
        application = wrapper(application)
    return WebsocketOriginValidator(AuthMiddlewareStack(application))
