"""``initial_history`` authors each new history label's first migration, asking the host where history lives."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import django_compose

APPS = ("bootstrap_app", "other_app")
ENTRY = '''from django.db import models
from django_compose.models import Composable
class Entry(Composable, concrete=True):
    value = models.CharField(max_length=40)
    class Meta:
        abstract = True
'''
RUN = "call_command(Command(), wait_db=1)\n"
AUTHOR_BOOTSTRAP_APP = "call_command('makemigrations', 'bootstrap_app', interactive=False, verbosity=0)\n"
REFUSE = '''try:
    call_command(Command(), wait_db=1)
except CommandError as error:
    print("REFUSED", error)
else:
    raise SystemExit("authored over recorded history")
'''


def _app(tmp_path: Path, name: str, models: str = ENTRY) -> None:
    package = tmp_path / name
    package.mkdir(exist_ok=True)
    (package / "__init__.py").write_text("")
    (package / "models.py").write_text(models)


def _compose(tmp_path: Path, apps: tuple[str, ...], environment: dict[str, str], *, routing: str = "") -> None:
    """Write the host's settings for ``apps`` and compose it, as an install's chain does."""

    (tmp_path / "host_settings.py").write_text(f'''from pathlib import Path
from django_compose.conf import configure
SECRET_KEY = "initial-history"
INSTALLED_APPS = {list(apps)!r}
COMPOSE_OUTPUT_MODULE = "runtime"
COMPOSE_OUTPUT_DIR = Path({str(tmp_path / "runtime")!r})
DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3", "NAME": {str(tmp_path / "db.sqlite3")!r}}}}}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
{routing}configure(globals())
''')
    compose = "from django_compose.management import execute; execute(['manage.py', 'compose'])"
    built = subprocess.run(
        [sys.executable, "-c", compose], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr


def _host(tmp_path: Path, *, routed: bool = False) -> dict[str, str]:
    """Compose a two-app host on SQLite; return the environment its commands run in."""

    for name in APPS:
        _app(tmp_path, name)
    routing = ""
    if routed:
        # History the project routes outside the compiler's default runtime package.
        history = tmp_path / "history" / "bootstrap_app"
        history.mkdir(parents=True)
        (tmp_path / "history" / "__init__.py").write_text("")
        (history / "__init__.py").write_text("")
        routing = 'MIGRATION_MODULES = {"bootstrap_app": "history.bootstrap_app"}\n'
    environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("ANGEE_", "YAMLCONF_"))
        and name not in {"DATABASE_URL", "DJANGO_SETTINGS_MODULE", "PYTHONPATH", "DJANGO_COMPOSE_MODE"}
    }
    environment.update(
        DJANGO_SETTINGS_MODULE="host_settings",
        PYTHONPATH=os.pathsep.join((str(tmp_path), str(Path(django_compose.__file__).resolve().parent.parent))),
    )
    _compose(tmp_path, APPS, environment, routing=routing)
    return environment


def _run(tmp_path: Path, environment: dict[str, str], script: str) -> subprocess.CompletedProcess[str]:
    """Run ``script`` in a set-up serving process of the composed host."""

    prelude = '''import django
django.setup()
from django.core.management import call_command
from django.core.management.base import CommandError
from angee.base.management.commands.initial_history import Command
'''
    return subprocess.run(
        [sys.executable, "-c", prelude + script], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=60, check=False,
    )


def _ok(tmp_path: Path, environment: dict[str, str], script: str = RUN) -> str:
    result = _run(tmp_path, environment, script)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _history(tmp_path: Path) -> dict[str, bytes]:
    return {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in sorted(tmp_path.glob("**/migrations/*.py")) + sorted(tmp_path.glob("history/*/*.py"))
        if path.name != "__init__.py"
    }


def test_a_fresh_host_gets_every_label_written_once(tmp_path: Path) -> None:
    environment = _host(tmp_path)
    _ok(tmp_path, environment)
    authored = _history(tmp_path)
    assert set(authored) == {f"runtime/{label}/migrations/0001_initial.py" for label in APPS}
    # Every label has history now: a later chain authors nothing.
    assert "every history label has migrations; nothing to author" in _ok(tmp_path, environment)
    assert _history(tmp_path) == authored


def test_an_installed_addon_gets_only_its_initial_migration(tmp_path: Path) -> None:
    """A host with history and one new label: the new label alone is written."""

    environment = _host(tmp_path)
    _ok(tmp_path, environment)
    before = _history(tmp_path)
    _app(tmp_path, "new_app")
    _compose(tmp_path, (*APPS, "new_app"), environment)
    assert "authoring the initial migrations of new_app" in _ok(tmp_path, environment)
    after = _history(tmp_path)
    assert set(after) - set(before) == {"runtime/new_app/migrations/0001_initial.py"}
    assert {path: after[path] for path in before} == before


def test_changed_models_on_existing_labels_write_nothing(tmp_path: Path) -> None:
    """A model change on a label that has history is authored and reviewed by hand."""

    environment = _host(tmp_path)
    _ok(tmp_path, environment)
    before = _history(tmp_path)
    _app(tmp_path, "bootstrap_app", ENTRY.replace(
        "    value = models.CharField(max_length=40)\n",
        "    value = models.CharField(max_length=40)\n    note = models.CharField(max_length=40, default='')\n",
    ))
    _compose(tmp_path, APPS, environment)
    assert "every history label has migrations; nothing to author" in _ok(tmp_path, environment)
    assert _history(tmp_path) == before


def test_two_new_labels_with_a_dependency_are_written_in_one_call(tmp_path: Path) -> None:
    environment = _host(tmp_path)
    _ok(tmp_path, environment)
    before = _history(tmp_path)
    _app(tmp_path, "folder_app", ENTRY.replace("class Entry", "class Folder"))
    _app(tmp_path, "item_app", ENTRY.replace("class Entry", "class Item").replace(
        "    value = models.CharField(max_length=40)\n",
        "    value = models.CharField(max_length=40)\n"
        "    folder = models.ForeignKey('folder_app.Folder', on_delete=models.CASCADE)\n",
    ))
    _compose(tmp_path, (*APPS, "folder_app", "item_app"), environment)
    assert "authoring the initial migrations of folder_app, item_app" in _ok(tmp_path, environment)
    after = _history(tmp_path)
    assert set(after) - set(before) == {
        "runtime/folder_app/migrations/0001_initial.py", "runtime/item_app/migrations/0001_initial.py",
    }
    assert b"('folder_app', '0001_initial')" in after["runtime/item_app/migrations/0001_initial.py"]
    # The new history is consistent: it applies.
    _ok(tmp_path, environment, "call_command('migrate', interactive=False, verbosity=0)\n")


def test_a_new_label_with_recorded_history_is_refused_without_authoring(tmp_path: Path) -> None:
    """A label with no files whose database records applied migrations gets no new 0001."""

    environment = _host(tmp_path)
    _ok(tmp_path, environment, RUN + "call_command('migrate', interactive=False, verbosity=0)\n")
    (tmp_path / "runtime" / "other_app" / "migrations" / "0001_initial.py").unlink()
    before = _history(tmp_path)
    output = _ok(tmp_path, environment, REFUSE)
    assert "REFUSED initial_history: database 'default' records applied migrations for other_app," in output
    assert "Restore their committed migration files" in output
    assert "Nothing was authored." in output
    assert _history(tmp_path) == before


def test_a_fresh_host_over_a_database_with_history_is_refused(tmp_path: Path) -> None:
    environment = _host(tmp_path)
    _ok(tmp_path, environment, RUN + "call_command('migrate', interactive=False, verbosity=0)\n")
    for path in _history(tmp_path):
        (tmp_path / path).unlink()
    output = _ok(tmp_path, environment, REFUSE)
    assert "records applied migrations for bootstrap_app, other_app," in output
    assert _history(tmp_path) == {}


def test_a_history_whose_graph_is_broken_still_counts_as_history(tmp_path: Path) -> None:
    """The question is read from the files alone, so a dangling dependency answers instead of raising."""

    environment = _host(tmp_path)
    for label in APPS:
        migrations = tmp_path / "runtime" / label / "migrations"
        migrations.mkdir(parents=True, exist_ok=True)
        (migrations / "__init__.py").touch()
        (migrations / "0002_orphan.py").write_text(
            "from django.db import migrations\n"
            "class Migration(migrations.Migration):\n"
            f"    dependencies = [('{label}', '0001_initial')]\n"
            "    operations = []\n"
        )
    assert "every history label has migrations; nothing to author" in _ok(tmp_path, environment)
    assert not list((tmp_path / "runtime").glob("*/migrations/0001_initial.py"))


def test_history_routed_outside_the_runtime_package_counts(tmp_path: Path) -> None:
    """The host's MIGRATION_MODULES, not a path pattern, says where a label's history lives."""

    environment = _host(tmp_path, routed=True)
    _ok(tmp_path, environment, AUTHOR_BOOTSTRAP_APP)
    assert "history/bootstrap_app/0001_initial.py" in _history(tmp_path)
    assert "authoring the initial migrations of other_app" in _ok(tmp_path, environment)
    assert set(_history(tmp_path)) == {
        "history/bootstrap_app/0001_initial.py", "runtime/other_app/migrations/0001_initial.py",
    }
