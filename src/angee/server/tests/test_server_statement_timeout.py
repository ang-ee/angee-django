"""PostgreSQL connection policy at the web entrypoint."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created

from angee.server.signals import (
    PREPARED_STATEMENTS_MAX_UID,
    WEB_STATEMENT_TIMEOUT_UID,
    connect_prepared_statements_max,
    connect_web_statement_timeout,
)
from angee.server.tests.support import run_python as run_in_a_fresh_interpreter


def test_only_the_asgi_entrypoint_applies_the_web_connection_policy() -> None:
    """A process that sets Django up with the serving addon installed, as a worker or a command does, applies
    neither policy to a connection it opens; once the ASGI entrypoint is imported, a connection gets both."""

    run_in_a_fresh_interpreter(r'''
from types import SimpleNamespace
from django.conf import settings
settings.configure(
    INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth', 'rebac', 'angee.base', 'angee.server'],
    SECRET_KEY='web-connection-policy', ANGEE_MERGE_GUARDS=[],
    ANGEE_WEB_STATEMENT_TIMEOUT=60, ANGEE_DB_PREPARED_STATEMENTS_MAX=300,
)
import django
django.setup()
from django.db.backends.signals import connection_created

def open_connection():
    statements = []
    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *exc_info):
            return None
        def execute(self, sql, params):
            statements.append((sql, params))
    driver = SimpleNamespace(prepared_max=100)
    connection_created.send(sender=None, connection=SimpleNamespace(
        vendor='postgresql', cursor=Cursor, connection=driver,
        settings_dict={'OPTIONS': {'server_side_binding': True, 'prepare_threshold': 1}},
    ))
    return statements, driver.prepared_max

assert open_connection() == ([], 100), 'the serving addon alone applied a connection policy'
import angee.server.asgi
assert open_connection() == ([("SELECT set_config('statement_timeout', %s, false)", ['60000'])], 300)
''')


def test_the_web_statement_timeout_bounds_postgresql_connections(settings: Any) -> None:
    """Once connected, the timeout reaches each PostgreSQL connection and no other; zero connects nothing."""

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
    # An earlier import of the ASGI application in this process may have connected the receiver.
    connection_created.disconnect(dispatch_uid=WEB_STATEMENT_TIMEOUT_UID)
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


def test_the_prepared_statements_cap_reaches_the_connections_that_prepare(settings: Any) -> None:
    """Once connected, ``ANGEE_DB_PREPARED_STATEMENTS_MAX`` reaches each PostgreSQL connection that prepares."""

    def open_connection(vendor: str = "postgresql", **options: object) -> Any:
        driver = SimpleNamespace(prepared_max=100)
        connection_created.send(
            sender=None,
            connection=SimpleNamespace(vendor=vendor, settings_dict={"OPTIONS": options}, connection=driver),
        )
        return driver.prepared_max

    prepares = {"server_side_binding": True, "prepare_threshold": 1}
    settings.ANGEE_DB_PREPARED_STATEMENTS_MAX = "300"  # an environment value
    # An earlier import of the ASGI application in this process may have connected the receiver.
    connection_created.disconnect(dispatch_uid=PREPARED_STATEMENTS_MAX_UID)
    try:
        connect_prepared_statements_max()
        assert open_connection(**prepares) == 300
        assert open_connection() == 100  # a connection that prepares nothing is left alone
        assert open_connection("sqlite", **prepares) == 100
    finally:
        connection_created.disconnect(dispatch_uid=PREPARED_STATEMENTS_MAX_UID)


@pytest.mark.parametrize("value", [0, -3, "0", "abc", "2.5", "²", 2.5, True, None])
def test_an_invalid_prepared_statements_max_fails_at_boot(settings: Any, value: object) -> None:
    """A cap that is not a whole number of at least one stops the web app from starting, not a request."""

    settings.ANGEE_DB_PREPARED_STATEMENTS_MAX = value
    with pytest.raises(ImproperlyConfigured, match="ANGEE_DB_PREPARED_STATEMENTS_MAX"):
        connect_prepared_statements_max()


@pytest.mark.parametrize("value", ["60s", "-5", "nan", None])
def test_an_invalid_web_statement_timeout_fails_at_boot(settings: Any, value: object) -> None:
    """A malformed or negative timeout stops the web app from starting, not every request."""

    settings.ANGEE_WEB_STATEMENT_TIMEOUT = value
    with pytest.raises(ImproperlyConfigured, match="ANGEE_WEB_STATEMENT_TIMEOUT"):
        connect_web_statement_timeout()
