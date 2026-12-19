"""Native host signal receivers with explicitly scoped registration."""

from __future__ import annotations

import math
from functools import partial
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.backends.signals import connection_created

WEB_STATEMENT_TIMEOUT_UID = "angee.server.web_statement_timeout"
PREPARED_STATEMENTS_MAX_UID = "angee.server.prepared_statements_max"


def web_statement_timeout_ms() -> int:
    """Read ``ANGEE_WEB_STATEMENT_TIMEOUT`` once, at boot, in milliseconds.

    The setting is seconds; 0 disables the bound. Anything that is not zero or a
    positive finite number fails at boot instead of on every connection.
    """

    raw = settings.ANGEE_WEB_STATEMENT_TIMEOUT
    try:
        seconds = float(raw)
    except TypeError, ValueError:
        raise ImproperlyConfigured(f"ANGEE_WEB_STATEMENT_TIMEOUT must be a number of seconds, not {raw!r}.") from None
    if seconds < 0 or not math.isfinite(seconds):
        raise ImproperlyConfigured(
            f"ANGEE_WEB_STATEMENT_TIMEOUT must be zero or a positive number of seconds, not {raw!r}."
        )
    return 0 if seconds == 0 else max(1, round(seconds * 1000))


def bound_web_statements(*, connection: Any, timeout_ms: int, **_signal: Any) -> None:
    """Bound each PostgreSQL statement a web-process connection runs.

    The bound caps every statement a request, subscription or mounted app
    issues; it applies per statement, not per request. Only
    :func:`angee.server.application` connects this receiver: Celery workers, migrations,
    imports and other management commands never import this entrypoint and keep
    the server's own timeout.
    """

    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('statement_timeout', %s, false)", [str(timeout_ms)])


def connect_web_statement_timeout() -> None:
    """Apply the request-process policy only when the ASGI host starts."""

    timeout_ms = web_statement_timeout_ms()
    if timeout_ms:
        connection_created.connect(
            partial(bound_web_statements, timeout_ms=timeout_ms),
            weak=False,
            dispatch_uid=WEB_STATEMENT_TIMEOUT_UID,
        )


def bound_prepared_statements(*, connection: Any, limit: int, **_signal: Any) -> None:
    """Cap the statements psycopg keeps prepared on a web-process connection that prepares any.

    ``prepared_max`` is not a hard bound. psycopg drops the least recently used
    prepared statement past it, and the oldest execution count past it, only when
    the connection runs a statement new to it, one for each; a statement prepared
    on a later execution is added without dropping any. A connection therefore
    holds up to twice ``prepared_max`` prepared statements. A connection whose
    options set no ``prepare_threshold`` prepares nothing and is left alone.
    """

    if connection.vendor == "postgresql" and connection.settings_dict["OPTIONS"].get("prepare_threshold") is not None:
        connection.connection.prepared_max = limit


def prepared_statements_max() -> int:
    """Read ``ANGEE_DB_PREPARED_STATEMENTS_MAX`` once, at boot: a whole number of statements, at least 1."""

    raw = settings.ANGEE_DB_PREPARED_STATEMENTS_MAX
    if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not str(raw).strip().isdecimal() or int(raw) < 1:
        raise ImproperlyConfigured(
            f"ANGEE_DB_PREPARED_STATEMENTS_MAX must be a whole number of statements, at least 1, not {raw!r}."
        )
    return int(raw)


def connect_prepared_statements_max() -> None:
    """Apply ``ANGEE_DB_PREPARED_STATEMENTS_MAX`` to each connection the ASGI host opens that prepares statements.

    ``ANGEE_DB_PREPARED_STATEMENTS`` decides whether a connection prepares any.
    Processes that do not serve HTTP (Celery workers, ``migrate``, other
    commands) keep psycopg's own ``prepared_max``.
    ``docs/stack.md`` (Prepared statements) says how to size it.
    """

    connection_created.connect(
        partial(bound_prepared_statements, limit=prepared_statements_max()),
        weak=False,
        dispatch_uid=PREPARED_STATEMENTS_MAX_UID,
    )
