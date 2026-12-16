"""Reconcile the platform catalogue on the connection Django migrated."""

from django.apps import AppConfig
from django.db import connections, router
from rebac import system_context

from angee.platform.models import AddonManager


def reconcile_addons(*, sender: AppConfig, using: str, **kwargs: object) -> None:
    """Skip other databases and migrations that rolled back past the catalogue table."""

    try:
        model = sender.get_model("Addon")
    except LookupError:
        return
    if using != router.db_for_write(model) or not router.allow_migrate_model(using, model):
        return
    connection = connections[using]
    with connection.cursor() as cursor:
        if model._meta.db_table not in connection.introspection.table_names(cursor):
            return
    manager = model._default_manager.db_manager(using)
    assert isinstance(manager, AddonManager)
    with system_context(reason="platform.reconcile_addons"):
        manager.reconcile_loaded_registry()
