"""Foundation registry, permission and test-database fixtures requiring pytest and pytest-django."""

import gc
import os
import sys
from collections.abc import Generator, Iterator
from contextlib import chdir, contextmanager
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.apps import AppConfig, apps
from django.conf import settings
from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Manager, Model
from django.db.models.fields.related_descriptors import ReverseManyToOneDescriptor, ReverseOneToOneDescriptor
from django.db.models.signals import post_migrate
from django.test import override_settings
from pytest_django.plugin import DjangoDbBlocker
from rebac.backends import reset_backend

from angee.base.testing.host import SETTINGS_MODULE, TEST_APPS_INI
from angee.base.testing.packages import addon_fixture_resources as addon_fixture_resources
from angee.base.testing.permissions import composed_permissions as composed_permissions
from angee.base.testing.permissions import emit_permissions

type Rows = tuple[tuple[str, str, list[tuple[Any, ...]]], ...]


@contextmanager
def installed_app_registry_restored() -> Generator[None]:
    """Return Django's installed app registry to its state before the block.

    Django cannot unregister a model, so a model class a test creates on an installed
    app label would stay in ``apps.all_models`` for every later test in the process,
    where system checks, the deletion collector and resource-type lookups meet it in
    file order. A model from a module already imported when the block began was
    created by the block and is unregistered, with its auto-created through models; a
    module first imported in the block keeps its models registered, as its import does.
    Installed app configs the block adds, replaces or removes are put back, as
    are reverse descriptors installed on surviving models by removed relations.
    """

    registered = {label: dict(entries) for label, entries in apps.all_models.items()}
    descriptors = {
        model: {
            name: value for name, value in vars(model).items()
            if isinstance(value, ReverseManyToOneDescriptor | ReverseOneToOneDescriptor)
        }
        for entries in registered.values() for model in entries.values()
    }
    configs = dict(apps.app_configs)
    imported = set(sys.modules)
    try:
        yield
    finally:
        removed = set()
        restored = apps.app_configs != configs
        if restored:
            apps.app_configs.clear()
            apps.app_configs.update(configs)
        for label, entries in apps.all_models.items():
            kept = registered.get(label, {}) | {
                name: model
                for name, model in entries.items()
                if model.__module__ in sys.modules and model.__module__ not in imported
            }
            if entries != kept:
                removed.update(set(entries.values()) - set(kept.values()))
                entries.clear()
                entries.update(kept)
                restored = True
        for entries in apps.all_models.values():
            for model in entries.values():
                for name, value in tuple(vars(model).items()):
                    if isinstance(value, ReverseOneToOneDescriptor):
                        related_model = value.related.related_model
                    elif isinstance(value, ReverseManyToOneDescriptor):
                        related_model = value.rel.related_model
                    else:
                        continue
                    if related_model in removed:
                        previous = descriptors.get(model, {})
                        if name in previous:
                            setattr(model, name, previous[name])
                        else:
                            delattr(model, name)
        if restored:
            apps.clear_cache()


@pytest.fixture(autouse=True)
def installed_app_registry() -> Iterator[None]:
    """Give every test the installed app registry it started with."""

    with installed_app_registry_restored():
        yield


@pytest.fixture
def monkeypatch(installed_app_registry: None) -> Iterator[pytest.MonkeyPatch]:
    """Undo native monkeypatches before the installed model registry is restored."""

    with pytest.MonkeyPatch.context() as patch:
        yield patch


@contextmanager
def relationship_storage(mode: str) -> Generator[None]:
    """Run the block on REBAC's ``mode`` relationship storage, the session baseline carried there.

    ``mode`` is ``"denormalized"`` or ``"registry"``. The baseline's relationships
    (every install tier's grants) live in the storage the host configures, and
    ``REBAC_LOCAL_BACKEND_STORAGE`` only names the table REBAC reads: a bare switch
    reads the other table, where none of them is. When ``mode``
    is not the active storage, the block replaces that table with a copy of the active
    one through REBAC's own ``rebac migrate-storage --to <mode> --replace``, then
    selects it through ``override_settings``, whose ``setting_changed`` signal clears
    REBAC's settings cache; REBAC keys its compiled statements by the active table and
    the process backend is rebuilt on each side. On exit, also when the block raises,
    the setting is restored and that table gets back exactly the rows it held before
    the block (the copy and the block's own writes are gone), so later reads, in this
    test or a later one, find the baseline where the host keeps it. Inside a test's
    transaction the copy and the restore also roll back with the test. When ``mode``
    is already active the block runs unchanged and copies nothing.
    """

    from rebac.conf import app_settings
    from rebac.models import Relationship, RelationshipRegistry

    if mode == app_settings.REBAC_LOCAL_BACKEND_STORAGE:
        yield
        return
    table: type[Model] = RelationshipRegistry if mode == "registry" else Relationship
    rows: Manager[Model] = table._base_manager
    kept = list(rows.values())
    call_command("rebac", "migrate-storage", "--to", mode, "--replace", verbosity=0, stdout=StringIO())
    try:
        with override_settings(REBAC_LOCAL_BACKEND_STORAGE=mode):
            reset_backend()
            yield
    finally:
        reset_backend()
        rows.all().delete()
        rows.bulk_create(table(**row) for row in kept)


SESSION_BASELINE = pytest.StashKey[Rows]()


def prime_content_types() -> None:
    """Warm Django's content-type cache for every installed model, as every test starts with it."""

    content_types = apps.get_model("contenttypes", "ContentType").objects
    content_types.clear_cache()
    content_types.get_for_models(*apps.get_models(), for_concrete_models=False)


def post_migrate_senders() -> list[AppConfig]:
    """The app configs a migrate or a flush sends ``post_migrate`` for, in sending order."""

    return [config for config in apps.get_app_configs() if config.models_module is not None]


def disable_autovacuum(*, sender: AppConfig, using: str, **kwargs: Any) -> None:
    """Switch autovacuum off on every table of a PostgreSQL test database once migrate has built it.

    A ``post_migrate`` receiver, connected by this plugin for every test database a
    session migrates (each alias, each xdist worker's, a reused one) and by a host
    running Django's test runner for its own. At the last app's turn, when every table
    exists, it sets ``autovacuum_enabled`` and ``toast.autovacuum_enabled`` off, in one
    transaction, on the tables the session's role owns that still lack them. The
    setting survives a flush's ``TRUNCATE``, so a flush's signal costs one catalog
    read. Other backends are left alone.

    Tests roll back, and a test that rolls back more than 50 rows of a table makes
    autovacuum due there. The vacuum lands during a later test, counts none of that
    test's uncommitted rows and records the table as empty (``reltuples = 0``). Until
    the next vacuum the planner estimates it at one row and plans every join over it as
    a nested loop, so reads of seconds take minutes. A table never vacuumed is
    estimated from its size instead.

    With vacuum off, statistics a test records stand until the session ends. A test
    that needs statistics ``ANALYZE``s the tables it filled, by name, inside its own
    transaction, and never the whole database: that would record every table at the
    rows it holds then, over the pages earlier tests left, and slow every later test.
    """

    connection = connections[using]
    if connection.vendor != "postgresql" or sender is not post_migrate_senders()[-1]:
        return
    with transaction.atomic(using=using), connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE c.relkind = 'r' AND n.nspname = ANY(current_schemas(false))"
            " AND pg_has_role(c.relowner, 'USAGE')"
            " AND NOT coalesce(c.reloptions @> '{autovacuum_enabled=false}', false) ORDER BY 1"
        )
        for (table,) in cursor.fetchall():
            cursor.execute(f"ALTER TABLE {table} SET (autovacuum_enabled = false, toast.autovacuum_enabled = false)")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_load_initial_conftests() -> Generator[None, None, None]:
    """Let pytest-django initialize the generated project from its own directory.

    Celery's Django fixup adds the working directory to the interpreter path.
    The addon directory can contain names such as http.py that hide standard
    library modules from pytest and its spawned children. Pytest retains its
    original invocation directory to locate configs and selected nodes.
    """

    if os.environ.get("DJANGO_SETTINGS_MODULE") == SETTINGS_MODULE:
        spec = find_spec(SETTINGS_MODULE)
        if spec is not None and spec.origin is not None:
            with chdir(Path(spec.origin).parent):
                yield
            return
    yield


def pytest_addoption(parser: pytest.Parser) -> None:
    """Recognize the addon's companion roots when pytest validates its configuration."""

    parser.addini(TEST_APPS_INI, "Companion app roots composed by the addon test host.")


def pytest_configure() -> None:
    """Switch autovacuum off on each test database the session migrates (:func:`disable_autovacuum`)."""

    post_migrate.connect(disable_autovacuum, dispatch_uid="angee.base.testing.disable_autovacuum")


def pytest_unconfigure() -> None:
    post_migrate.disconnect(dispatch_uid="angee.base.testing.disable_autovacuum")


def database_rows(connection: BaseDatabaseWrapper) -> Rows:
    """Return each table a flush clears that holds rows, with an ``INSERT`` statement and its parameters."""

    quote = connection.ops.quote_name
    rows = []
    with connection.cursor() as cursor:
        for table in sorted(connection.introspection.django_table_names(only_existing=True, include_views=False)):
            cursor.execute(f"SELECT * FROM {quote(table)}")
            if values := cursor.fetchall():
                columns = [column[0] for column in cursor.description]
                rows.append((
                    quote(table),
                    f"INSERT INTO {quote(table)} ({', '.join(map(quote, columns))}) "
                    f"VALUES ({', '.join(['%s'] * len(columns))})",
                    values,
                ))
    return tuple(rows)


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest,
) -> Generator[None, Any, Any]:
    """Record the default database as each ``django_db_setup`` layer returns.

    The outermost layer returns last, so the record that stands is the whole session
    baseline, including the rows a host's extension of the fixture loads. The objects
    still alive by then are frozen, so later full collections scan only what tests allocate.
    """

    value = yield
    if fixturedef.argname == "django_db_setup":
        with request.getfixturevalue("django_db_blocker").unblock():
            request.config.stash[SESSION_BASELINE] = database_rows(connections[DEFAULT_DB_ALIAS])
        gc.collect()
        gc.freeze()
    return value


@contextmanager
def _preserve_permission_inputs() -> Generator[None]:
    """Restore app-local schema paths, including inherited and absent declarations."""

    missing = object()
    paths = [(config, vars(config).get("rebac_schema", missing)) for config in apps.get_app_configs()]
    try:
        yield
    finally:
        for config, path in paths:
            if path is missing:
                vars(config).pop("rebac_schema", None)
            else:
                vars(config)["rebac_schema"] = path


@pytest.fixture(scope="session", autouse=True)
def composed_permission_inputs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep a session copy of native declarations for a source host."""

    if not apps.ready or not apps.is_installed("rebac") or getattr(settings, "COMPOSE_SNAPSHOT", None) is not None:
        yield
        return
    with _preserve_permission_inputs():
        emit_permissions(apps.get_app_configs(), tmp_path_factory.mktemp("permissions"))
        yield


@pytest.fixture(scope="session")
def django_db_setup(
    django_db_setup: None,
    django_db_blocker: DjangoDbBlocker,
    composed_permission_inputs: None,
    pytestconfig: pytest.Config,
) -> Iterator[None]:
    """Synchronize the session's permission baseline once and restore its rows after transactional flushes.

    Native Django database setup owns table creation. REBAC synchronizes the bound
    inputs with a forced overwrite: a disposable or reused test database has no
    local policy to preserve. A host extends this fixture to load its own baseline
    rows; once its outermost layer returns, every row of the default database is the
    recorded baseline. Tests roll back to it. A transactional test's flush empties
    every table and re-sends ``post_migrate``. At the first app's turn every recorded
    table is emptied again and refilled with the recorded rows, keys included, so the
    later turns' receivers find the rows they converge instead of rebuilding them. At
    the last app's turn the recorded rows are restored once more, undoing what those
    receivers still write (audit rows, reflections the baseline recorded stale), and
    Django's content-type cache and REBAC's process backend start again from them.
    """

    if not apps.ready or not apps.is_installed("rebac"):
        yield
        return
    configs = post_migrate_senders()
    first, last = configs[0], configs[-1]

    def restore(*, sender: AppConfig, using: str, **kwargs: Any) -> None:
        if using != DEFAULT_DB_ALIAS:
            return
        connection, recorded = connections[using], pytestconfig.stash[SESSION_BASELINE]
        with transaction.atomic(using=using), connection.cursor() as cursor:
            for table, _, _ in recorded:
                cursor.execute(f"DELETE FROM {table}")
            for _, statement, values in recorded:
                cursor.executemany(statement, values)
        if sender is last:
            if apps.is_installed("django.contrib.contenttypes"):
                prime_content_types()
            reset_backend()

    with django_db_blocker.unblock():
        call_command("rebac", "sync", "--force-overwrite", "--yes", verbosity=0)
        if apps.is_installed("django.contrib.contenttypes"):
            prime_content_types()
    for sender in (first, last):
        post_migrate.connect(restore, sender=sender, weak=False)
    try:
        yield
    finally:
        for sender in (first, last):
            post_migrate.disconnect(restore, sender=sender)


@pytest.fixture(autouse=True)
def restore_composed_permission_bindings() -> Iterator[None]:
    """Restore generated permission paths and REBAC's backend after each test.

    A test may install its own schema on the process backend
    (``rebac.testing.install_schema``); the next test reads the stored baseline again.
    """

    if not apps.ready or not apps.is_installed("rebac"):
        yield
        return

    try:
        with _preserve_permission_inputs():
            yield
    finally:
        reset_backend()
