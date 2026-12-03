"""Small fixtures shared by the IAM contract campaign."""

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections

from angee.iam.events import person_created
from angee.iam.testing import create_platform_admin

User = get_user_model()


@pytest.fixture
def iam_admin(db: None) -> Any:
    """Use the existing permission sync and a real, non-superuser role grant."""

    return create_platform_admin("campaign-admin", password=None)


@pytest.fixture
def person_events() -> Iterator[list[dict[str, Any]]]:
    """Observe the real signal without replacing its parties receiver."""

    events = []

    def receive(sender, instance, **kwargs):
        events.append({"sender": sender, "user": instance, "atomic": connection.in_atomic_block})

    person_created.connect(receive, weak=False)
    try:
        yield events
    finally:
        person_created.disconnect(receive)


@pytest.fixture
def legacy_person_emails(db: None) -> Iterator[None]:
    """Reproduce a pre-constraint table, restoring uniqueness even on failure."""

    constraint = next(c for c in User._meta.constraints if c.name == "iam_user_person_email_unique")
    with connection.schema_editor() as editor:
        editor.remove_constraint(User, constraint)
    try:
        yield
    finally:
        for pk in User._base_manager.values_list("pk", flat=True):
            User._base_manager.filter(pk=pk).update(email=f"restored-{pk}@example.com")
        with connection.schema_editor() as editor:
            editor.add_constraint(User, constraint)


def run_with_lock_timeout[T](call: Callable[[], T]) -> T:
    """Run the test worker on its own bounded PostgreSQL connection."""
    close_old_connections()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout TO '5s'")
        return call()
    finally:
        connections.close_all()


LOGIN = "mutation($username: String!, $password: String!) { login(username: $username, password: $password) { ok } }"


def login_refusals(result: Any) -> dict[str, str]:
    return {str(error.path[0]): error.message for error in result.errors or ()}
