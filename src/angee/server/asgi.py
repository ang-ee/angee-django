"""Bootstrap Django, then serve it with enabled addons' ASGI contributions.

An enabled addon's ``asgi`` module may export, as a value or a factory:

- ``http_mounts``: ``(prefix, application)`` pairs. A prefix is an absolute
  path without a trailing slash (except ``/``). The mounted application gets
  the original path with the prefix added to ``root_path``; a request for
  exactly the prefix reaches it as its root, with no redirect.
- ``lifespans``: factories of async context managers, entered in order at
  startup and exited in reverse at shutdown.

Two addons claiming one prefix fail at startup. Other HTTP goes to Django.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from typing import cast

from asgiref.typing import ASGI3Application, ASGIReceiveCallable, ASGISendCallable, Scope
from django.core.asgi import get_asgi_application
from django.core.exceptions import ImproperlyConfigured

from angee.base.addons import addon_contribution, addon_modules
from angee.server.signals import connect_web_statement_timeout

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
django_application = cast(ASGI3Application, get_asgi_application())
connect_web_statement_timeout()

type _Lifespan = Callable[[], AbstractAsyncContextManager[object]]


class _Application:
    """Dispatch HTTP to an addon mount or Django, and run the addons' lifespans."""

    def __init__(self) -> None:
        self.http = django_application
        self.mounts: dict[str, ASGI3Application] = {}
        self.lifespans: list[_Lifespan] = []
        owners: dict[str, str] = {}
        for config, module in addon_modules("asgi"):
            for prefix, handler in addon_contribution(module, "http_mounts"):
                if (
                    not isinstance(prefix, str)
                    or not prefix.startswith("/")
                    or (prefix != "/" and prefix.endswith("/"))
                ):
                    raise ImproperlyConfigured(f"{config.name}: invalid HTTP mount {prefix!r}")
                if prefix in owners:
                    raise ImproperlyConfigured(
                        f"HTTP mount {prefix!r} is claimed by {owners[prefix]} and {config.name}"
                    )
                owners[prefix] = config.name
                self.mounts[prefix] = handler
            self.lifespans.extend(addon_contribution(module, "lifespans"))
        self.prefixes = sorted(self.mounts, key=lambda prefix: (-len(prefix), prefix))

    async def __call__(self, scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
        elif scope["type"] == "http":
            await self._http(scope, receive, send)
        else:
            raise ValueError(f"Unsupported ASGI scope type: {scope['type']!r}")

    async def _http(self, scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        root = scope.get("root_path", "")
        relative = scope["path"].removeprefix(root)
        for prefix in self.prefixes:
            if prefix == "/" or relative == prefix or relative.startswith(prefix + "/"):
                mounted = scope.copy()
                mounted["root_path"] = root + ("" if prefix == "/" else prefix)
                if relative == prefix != "/":
                    # The exact prefix is the application's root, as ``prefix/`` would be.
                    mounted["path"] = scope["path"] + "/"
                    if raw_path := scope.get("raw_path"):
                        mounted["raw_path"] = raw_path + b"/"
                await self.mounts[prefix](mounted, receive, send)
                return
        await self.http(scope, receive, send)

    async def _lifespan(self, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if (await receive())["type"] != "lifespan.startup":
            raise ValueError("Expected lifespan.startup")
        started = False
        try:
            async with AsyncExitStack() as stack:
                for factory in self.lifespans:
                    await stack.enter_async_context(factory())
                started = True
                await send({"type": "lifespan.startup.complete"})
                if (await receive())["type"] != "lifespan.shutdown":
                    raise ValueError("Expected lifespan.shutdown")
        except Exception as error:
            failed = "lifespan.shutdown.failed" if started else "lifespan.startup.failed"
            await send({"type": failed, "message": str(error)})
        else:
            await send({"type": "lifespan.shutdown.complete"})


application = _Application()
