"""Django expressions for ordered JSON, text digests and totals over groups."""

from typing import Any

from django.db import models
from django.db.models.functions import SHA256


class JSONArraySubquery(models.Subquery):
    """Collect a correlated queryset's ordered `_item` JSON column into an array."""

    output_field = models.JSONField()
    template = "(SELECT COALESCE(jsonb_agg(items._item), '[]'::jsonb) FROM (%(subquery)s) items)"

    def as_sqlite(self, compiler: Any, connection: Any, **context: Any) -> Any:
        sql = "(SELECT json_group_array(json(items._item)) FROM (%(subquery)s) items)"
        return self.as_sql(compiler, connection, template=sql, **context)


class TextSHA256(SHA256):
    """Digest UTF-8 text with PostgreSQL's built-in binary hash."""

    def as_postgresql(self, compiler: Any, connection: Any, **context: Any) -> Any:
        sql = "encode(sha256(convert_to(%(expressions)s, 'UTF8')), 'hex')"
        return self.as_sql(compiler, connection, template=sql, **context)


class WindowSum(models.Window):
    """Sum an aggregate after grouping and before slicing."""
    template = "SUM(%(expression)s) OVER (%(window)s)"
