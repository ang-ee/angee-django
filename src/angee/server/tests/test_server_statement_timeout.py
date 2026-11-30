"""PostgreSQL statement-timeout policy at the web entrypoint."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created

from angee.server.signals import WEB_STATEMENT_TIMEOUT_UID, connect_web_statement_timeout


def test_only_the_web_entrypoint_bounds_postgresql_statements(settings: Any) -> None:
    """Web-process PostgreSQL connections carry the timeout; workers and commands keep the server's."""

    statements: list[tuple[str, list[str]]] = []

    class Cursor:
        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

        def execute(self, sql: str, params: list[str]) -> None:
            statements.append((sql, params))

    def open_connection(vendor: str = "postgresql") -> None:
        connection_created.send(sender=None, connection=SimpleNamespace(vendor=vendor, cursor=Cursor))

    settings.ANGEE_WEB_STATEMENT_TIMEOUT = 60
    connection_created.disconnect(dispatch_uid=WEB_STATEMENT_TIMEOUT_UID)
    open_connection()  # a worker or command does not register the ASGI receiver
    assert statements == []
    try:
        connect_web_statement_timeout()
        open_connection()
        open_connection("sqlite")
    finally:
        connection_created.disconnect(dispatch_uid=WEB_STATEMENT_TIMEOUT_UID)
    assert statements == [("SELECT set_config('statement_timeout', %s, false)", ["60000"])]

    statements.clear()
    settings.ANGEE_WEB_STATEMENT_TIMEOUT = "0"  # a deployment disabling the bound
    try:
        connect_web_statement_timeout()
        open_connection()
    finally:
        connection_created.disconnect(dispatch_uid=WEB_STATEMENT_TIMEOUT_UID)
    assert statements == []


@pytest.mark.parametrize("value", ["60s", "-5", "nan", None])
def test_an_invalid_web_statement_timeout_fails_at_boot(settings: Any, value: object) -> None:
    """A malformed or negative timeout stops the web app from starting, not every request."""

    settings.ANGEE_WEB_STATEMENT_TIMEOUT = value
    with pytest.raises(ImproperlyConfigured, match="ANGEE_WEB_STATEMENT_TIMEOUT"):
        connect_web_statement_timeout()
