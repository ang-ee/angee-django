"""Collect integration joins in native composed SQLite and PostgreSQL hosts."""
from tests.composed_host import run_composed_tests


def test_framework_integration(tmp_path, subtests):
    labels = ("tests.native_framework_integration",)
    run_composed_tests(
        tmp_path, subtests, app=("angee.posts", "angee.knowledge", "angee.projects", "angee.mcp"),
        sqlite=labels, postgresql=labels,
    )
