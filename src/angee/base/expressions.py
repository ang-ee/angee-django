"""Small Django expression bridges for the supported database backends."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any

from django.core.exceptions import EmptyResultSet
from django.core.serializers.json import DjangoJSONEncoder
from django.db import NotSupportedError, models
from django.db.models.functions import SHA256

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.db.models.sql.compiler import SQLCompiler, _AsSqlType


class ComparableInstant(models.Func):
    """Compare datetimes natively, normalizing SQLite's zero, three or six fractional digits to milliseconds."""

    arity = 1
    output_field = models.DateTimeField()
    template = "%(expressions)s"

    def as_sqlite(
        self,
        compiler: SQLCompiler,
        connection: BaseDatabaseWrapper,
        **extra_context: Any,
    ) -> _AsSqlType:
        return super().as_sql(
            compiler,
            connection,
            template="STRFTIME('%%%%Y-%%%%m-%%%%d %%%%H:%%%%M:%%%%f', %(expressions)s)",
            **extra_context,
        )


class InArray(models.Lookup):
    """``lhs`` is one of ``values``, bound as one parameter: ``filter(InArray(F("pk"), ids))``.

    Django's ``__in`` binds one parameter per value. A statement holding a list
    of thousands then pays, every time it runs, a placeholder per value that
    psycopg's client-side binding splits the statement at and PostgreSQL parses;
    server-side binding caps the list at 65,535 parameters. PostgreSQL tests
    ``= ANY`` of one array, the form it plans ``IN`` as; SQLite reads one JSON
    array through ``json_each``. ``None`` never matches and an empty list
    matches nothing, as with ``__in``.

    ``lhs`` is a single-valued, non-null column, such as a key, and ``values``
    are its raw values, not model instances. Unlike ``__in``, a negated
    ``InArray`` adds no ``IS NOT NULL`` arm and no multi-valued subquery, and
    REBAC does not bound a scoped read to its values (:func:`keys_in` keeps
    that bound for a short list). A prepared statement's generic plan does
    not know the array's length.
    """

    prepare_rhs = False

    def __init__(self, lhs: Any, values: Iterable[Any]) -> None:
        super().__init__(lhs, [value for value in values if value is not None])

    def _values(self, connection: BaseDatabaseWrapper) -> list[Any]:
        if not self.rhs:
            raise EmptyResultSet
        field = self.lhs.output_field
        return [field.get_db_prep_value(value, connection, prepared=False) for value in self.rhs]

    def as_sql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        raise NotSupportedError(f"InArray supports PostgreSQL and SQLite, not {connection.vendor}.")

    def as_postgresql(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        lhs, params = self.process_lhs(compiler, connection)
        return f"{lhs} = ANY(%s)", (*params, self._values(connection))

    def as_sqlite(self, compiler: SQLCompiler, connection: BaseDatabaseWrapper) -> _AsSqlType:
        lhs, params = self.process_lhs(compiler, connection)
        values = json.dumps(self._values(connection), cls=DjangoJSONEncoder)
        return f"{lhs} IN (SELECT value FROM json_each(%s))", (*params, values)


LITERAL_KEYS = 256
"""The longest key list a scoped read bounds itself to.

django-zed-rebac narrows an actor's read scope to the literal keys of an
``__in`` list up to this length; past it the read compiles its general scope.
"""


def keys_in(name: str, values: Sequence[Any]) -> models.Q:
    """``name`` is one of ``values``: ``__in`` while a scoped read bounds itself to them, :class:`InArray` past it.

    A short list keeps REBAC's literal-key bound and costs little to bind; a
    long one gains no bound and binds as one parameter.
    """

    if len(values) <= LITERAL_KEYS:
        return models.Q(**{f"{name}__in": values})
    return models.Q(InArray(models.F(name), values))


class JSONArraySubquery(models.Subquery):
    """Collect ordered JSON objects selected as ``_item``; no rows yield ``[]``.

    Django owns correlation and JSON object construction. Its ArraySubquery has
    no SQLite compiler, so this seam uses each backend's native JSON aggregate.
    """

    output_field = models.JSONField()
    template = "(SELECT COALESCE(jsonb_agg(_item), '[]'::jsonb) FROM (%(subquery)s) items)"

    def as_sqlite(
        self, compiler: SQLCompiler, connection: BaseDatabaseWrapper, **extra_context: Any,
    ) -> _AsSqlType:
        return super().as_sql(
            compiler,
            connection,
            template="json((SELECT json_group_array(json(_item)) FROM (%(subquery)s) items))",
            **extra_context,
        )


class TextSHA256(SHA256):
    """Django's text digest using PostgreSQL's built-in SHA256, without pgcrypto."""

    def as_postgresql(
        self, compiler: SQLCompiler, connection: BaseDatabaseWrapper, **extra_context: Any,
    ) -> _AsSqlType:
        return super().as_sql(
            compiler,
            connection,
            template="encode(sha256(convert_to(%(expressions)s, 'UTF8')), 'hex')",
            **extra_context,
        )


class WindowSum(models.Window):
    """Sum grouped aggregates before pagination, using Django's window compiler.

    Django's aggregate Sum rejects an aggregate input; this window sums the
    completed groups instead. Callers must establish that their counts are
    additive before using the result as a distinct population total.
    """

    template = "SUM(%(expression)s) OVER (%(window)s)"
