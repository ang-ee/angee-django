"""Read native timeline occurrence probes and their query boundaries."""

from typing import Any

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context

from angee.base.testing.queries import statement_startswith
from angee.provenance.context import changeset
from angee.timeline.reading import Timeline


def assert_occurs(kind: Any, record: Any, expected: bool, actor: Any) -> None:
    """A warm record predicate costs one SELECT, even under an unrelated actor."""
    kind.occurs(record)  # Warm native content-type identities.
    with actor_context(actor or AnonymousUser()), CaptureQueriesContext(connection) as queries:
        assert kind.occurs(record) is expected
    assert len(queries) == 1, [query["sql"] for query in queries]
    sql = queries[0]["sql"]
    assert statement_startswith(sql, "SELECT 1 ") and "LIMIT 1" in sql
    assert "rebac_" not in sql.lower()


def assert_branch_omitted(kind: Any, record: Any, actor: Any, source_model: Any) -> None:
    """Keep a history branch so absence is checked in an actual page statement."""
    with system_context(reason="test.timeline.occurrence_history"), changeset(fresh=True):
        record.save()

    with override_settings(ANGEE_TIMELINE_KINDS=[
        "angee.provenance.timeline.timeline_kinds", f"{type(kind).__module__}.timeline_kinds",
    ]):
        with CaptureQueriesContext(connection) as queries:
            timeline = Timeline(record, actor)
            page = timeline.page()
        sql, = (query["sql"] for query in queries if '"timeline_source"' in query["sql"])
        assert f'"{source_model._meta.db_table}"' not in sql
        assert kind.id not in timeline.sources
        assert next(summary.count for summary in page.kinds if summary.id == kind.id) == 0
        assert all(entry.kind != kind.id and not entry.children for entry in page.entries)
        assert page.needs_me == timeline.attention() == 0
