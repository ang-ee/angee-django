"""``initial_history`` authors a new host's history once and asks the composed host where history lives."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import django_compose

APPS = ("bootstrap_app", "other_app")
AUTHOR_BOOTSTRAP_APP = "call_command('makemigrations', 'bootstrap_app', interactive=False, verbosity=0)\n"


def _host(tmp_path: Path, *, routed: bool = False) -> dict[str, str]:
    """Compose a two-app host on SQLite; return the environment its commands run in."""

    for name in APPS:
        package = tmp_path / name
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "models.py").write_text('''from django.db import models
from django_compose.models import Composable
class Entry(Composable, concrete=True):
    value = models.CharField(max_length=40)
    class Meta:
        abstract = True
''')
    routing = ""
    if routed:
        # History the project routes outside the compiler's default runtime package.
        history = tmp_path / "history" / "bootstrap_app"
        history.mkdir(parents=True)
        (tmp_path / "history" / "__init__.py").write_text("")
        (history / "__init__.py").write_text("")
        routing = 'MIGRATION_MODULES = {"bootstrap_app": "history.bootstrap_app"}\n'
    (tmp_path / "host_settings.py").write_text(f'''from pathlib import Path
from django_compose.conf import configure
SECRET_KEY = "initial-history"
INSTALLED_APPS = {list(APPS)!r}
COMPOSE_OUTPUT_MODULE = "runtime"
COMPOSE_OUTPUT_DIR = Path({str(tmp_path / "runtime")!r})
DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3", "NAME": {str(tmp_path / "db.sqlite3")!r}}}}}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
{routing}configure(globals())
''')
    environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("ANGEE_", "YAMLCONF_"))
        and name not in {"DATABASE_URL", "DJANGO_SETTINGS_MODULE", "PYTHONPATH", "DJANGO_COMPOSE_MODE"}
    }
    environment.update(
        DJANGO_SETTINGS_MODULE="host_settings",
        PYTHONPATH=os.pathsep.join((str(tmp_path), str(Path(django_compose.__file__).resolve().parent.parent))),
    )
    compose = "from django_compose.management import execute; execute(['manage.py', 'compose'])"
    built = subprocess.run(
        [sys.executable, "-c", compose], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr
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


def _history(tmp_path: Path) -> dict[Path, bytes]:
    return {
        path: path.read_bytes()
        for path in sorted(tmp_path.glob("**/migrations/*.py")) + sorted(tmp_path.glob("history/*/*.py"))
        if path.name != "__init__.py"
    }


def test_a_new_host_gets_its_initial_history_once(tmp_path: Path) -> None:
    environment = _host(tmp_path)
    first = _run(tmp_path, environment, "call_command(Command(), wait_db=1)\n")
    assert first.returncode == 0, first.stdout + first.stderr
    authored = _history(tmp_path)
    assert {path.relative_to(tmp_path).as_posix() for path in authored} == {
        f"runtime/{label}/migrations/0001_initial.py" for label in APPS
    }
    # A host that has history is left as it is, whichever label holds it.
    again = _run(tmp_path, environment, "call_command(Command(), wait_db=1)\n")
    assert again.returncode == 0, again.stdout + again.stderr
    assert "history exists for bootstrap_app, other_app; nothing to author" in again.stdout
    assert _history(tmp_path) == authored


def test_a_host_with_any_history_authors_nothing(tmp_path: Path) -> None:
    environment = _host(tmp_path)
    partial = _run(tmp_path, environment, AUTHOR_BOOTSTRAP_APP)
    assert partial.returncode == 0, partial.stdout + partial.stderr
    before = _history(tmp_path)
    result = _run(tmp_path, environment, "call_command(Command(), wait_db=1)\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "history exists for bootstrap_app; nothing to author" in result.stdout
    assert _history(tmp_path) == before


def test_a_history_whose_graph_is_broken_still_counts_as_history(tmp_path: Path) -> None:
    """The question is read from the files alone, so a dangling dependency answers instead of raising."""

    environment = _host(tmp_path)
    migrations = tmp_path / "runtime" / "bootstrap_app" / "migrations"
    migrations.mkdir(parents=True, exist_ok=True)
    (migrations / "__init__.py").touch()
    (migrations / "0002_orphan.py").write_text(
        "from django.db import migrations\n"
        "class Migration(migrations.Migration):\n"
        "    dependencies = [('bootstrap_app', '0001_initial')]\n"
        "    operations = []\n"
    )
    result = _run(tmp_path, environment, "call_command(Command(), wait_db=1)\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "history exists for bootstrap_app; nothing to author" in result.stdout
    assert not (tmp_path / "runtime" / "bootstrap_app" / "migrations" / "0001_initial.py").exists()


def test_history_routed_outside_the_runtime_package_counts(tmp_path: Path) -> None:
    """The host's MIGRATION_MODULES, not a path pattern, says where history lives."""

    environment = _host(tmp_path, routed=True)
    authored = _run(tmp_path, environment, AUTHOR_BOOTSTRAP_APP)
    assert authored.returncode == 0, authored.stdout + authored.stderr
    assert (tmp_path / "history" / "bootstrap_app" / "0001_initial.py").is_file()
    assert not list((tmp_path / "runtime").glob("*/migrations/0*.py"))
    result = _run(tmp_path, environment, "call_command(Command(), wait_db=1)\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "history exists for bootstrap_app; nothing to author" in result.stdout
    assert not list((tmp_path / "runtime").glob("*/migrations/0*.py"))


def test_a_database_that_records_history_is_refused_without_authoring(tmp_path: Path) -> None:
    """A host with no history files over a database that applied an earlier history authors no new 0001."""

    environment = _host(tmp_path)
    script = "call_command(Command(), wait_db=1)\ncall_command('migrate', interactive=False, verbosity=0)\n"
    applied = _run(tmp_path, environment, script)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    for path in _history(tmp_path):
        path.unlink()
    result = _run(tmp_path, environment, '''try:
    call_command(Command(), wait_db=1)
except CommandError as error:
    print("REFUSED", error)
else:
    raise SystemExit("authored over recorded history")
''')
    assert result.returncode == 0, result.stdout + result.stderr
    refusal = "REFUSED initial_history: database 'default' records applied migrations for bootstrap_app, other_app"
    assert refusal in result.stdout
    assert "Restore the host's committed history" in result.stdout
    assert _history(tmp_path) == {}
