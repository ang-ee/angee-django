"""Native packaging identity, closure and release-cohort contracts."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
LIBRARIES = {"angee-integrate-iphone"}


def release():
    spec = importlib.util.spec_from_file_location("packaging_release", ROOT / "scripts/release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def members():
    return release().projects(ROOT)[1:]


def test_native_addon_members_reach_base_and_explicit_library_stays_outside_group():
    projects = {
        project["name"]: project
        for path in members()
        if (project := tomllib.loads((path / "pyproject.toml").read_text())["project"])
    }
    assert ROOT / "tests/blankchoices" in members()
    assert "django-angee" not in projects
    assert "angee-web" in projects
    for path in members():
        data = tomllib.loads((path / "pyproject.toml").read_text())
        project = data["project"]
        name = project["name"]
        if name in LIBRARIES:
            assert project["requires-python"] == ">=3.14" and project["license"]
            assert not project.get("entry-points", {}).get("angee.addons")
            assert not data.get("tool", {}).get("angee")
            continue
        # Naming and emitted entry points belong to the published backend's
        # native metadata contracts, not a second decoder in this repository.
        assert project["dynamic"] == ["entry-points"]
        assert "entry-points" not in project
        assert data["build-system"] == {
            "requires": ["hatch-angee>=1.1,<2"],
            "build-backend": "hatch_angee",
        }
        if name == "angee-base":
            assert project["requires-python"] == ">=3.14" and project["license"]
        else:
            assert "requires-python" not in project and "license" not in project
        pending = [name]
        visited = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            pending.extend(
                parsed.name
                for raw in projects[current].get("dependencies", ())
                if (parsed := Requirement(raw)).name in projects
                and (parsed.marker is None or parsed.marker.evaluate({"extra": ""}))
            )
        assert "angee-base" in visited, name
        facts = data.get("tool", {}).get("angee", {})
        assert "category" not in facts and not {"base", "mcp", "web"}.intersection(facts)


def test_meta_exact_pins_and_native_sources_match_actual_members():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    production = {path for path in members() if path.parent == ROOT / "src/angee"}
    requirements = {parsed.name: parsed for raw in data["project"]["dependencies"] if (parsed := Requirement(raw))}
    assert len(requirements) == len(production)
    for path in production:
        project = tomllib.loads((path / "pyproject.toml").read_text())["project"]
        assert str(requirements[project["name"]].specifier) == f"=={project['version']}"
    projects = {tomllib.loads((path / "pyproject.toml").read_text())["project"]["name"] for path in members()}
    sources = data["tool"]["uv"]["sources"]
    assert {name for name, source in sources.items() if source.get("workspace")} == projects
    assert "hatch-angee" not in projects
    assert not (ROOT / "tools/hatch-angee").exists()
    assert "addons" not in data.get("dependency-groups", {})
    assert not list((ROOT / "src").rglob(".gitignore"))
    assert not list((ROOT / "src").rglob("addon.toml"))


@pytest.mark.parametrize(("kind", "expected"), [("patch", "3.0.1"), ("major", "4.0.0")])
def test_native_release_bumps_only_cohort_and_updates_all_consumers(tmp_path, kind, expected):
    paths = {
        "": ("angee", "3.0.0", ["angee-base==3.0.0", "angee-web==3.0.0"]),
        "src/angee/base": ("angee-base", "3.0.0", []),
        "src/angee/web": ("angee-web", "3.0.0", ["angee-base>=3,<4"]),
        "examples/src/example/notes": ("example-notes", "0.9.0", ["angee-base>=3,<4"]),
        "tests/blankchoices": ("tests-blankchoices", "0.7.0", ["angee-web==3.0.0"]),
    }
    for relative, (name, version, requirements) in paths.items():
        directory = tmp_path / relative
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "pyproject.toml").write_text(
            f'[project]\nname={name!r}\nversion={version!r}\nrequires-python=">=3.14"\ndependencies={requirements!r}\n'
            "[tool.uv]\npackage=false\n"
        )
    target = tmp_path / "pyproject.toml"
    with target.open("a") as stream:
        stream.write("""
[tool.uv.workspace]
members=["src/angee/*","examples/src/example/*","tests/blankchoices"]
[tool.uv.sources]
angee-base={workspace=true}
angee-web={workspace=true}
[dependency-groups]
dev=["example-notes==0.9.0","tests-blankchoices==0.7.0"]
""")
        stream.write(
            "[tool.uv.sources.example-notes]\nworkspace=true\n[tool.uv.sources.tests-blankchoices]\nworkspace=true\n"
        )
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/release.py"), "--root", str(tmp_path), "--bump", kind],
        text=True,
        capture_output=True,
        env={**os.environ, "UV_OFFLINE": "1", "UV_CACHE_DIR": str(tmp_path / "cache")},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for relative, (name, version, _) in paths.items():
        project = tomllib.loads((tmp_path / relative / "pyproject.toml").read_text())["project"]
        is_cohort = not relative or relative.startswith("src/angee/")
        assert project["version"] == (expected if is_cohort else version)
        for raw in project.get("dependencies", []):
            parsed = Requirement(raw)
            if parsed.name in {"angee-base", "angee-web"}:
                assert expected in parsed.specifier
    assert (tmp_path / "uv.lock").is_file()
    assert not (tmp_path / ".venv").exists()


def test_workflow_wheel_runs_in_a_clean_celery_free_environment(tmp_path):
    """The native workflow-only lock closure composes and runs with no worker dependencies."""
    from angee.base.testing.host import scrubbed

    env = scrubbed(os.environ)
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "UV_PROJECT"):
        env.pop(name, None)
    venv = tmp_path / "venv"
    install = subprocess.run(
        [
            "uv", "sync", "--locked", "--package", "angee-workflows", "--no-default-groups",
            "--no-editable", "--python", sys.executable,
        ],
        cwd=ROOT,
        env={**env, "UV_PROJECT_ENVIRONMENT": str(venv)},
        capture_output=True, text=True, timeout=300,
    )
    assert install.returncode == 0, install.stdout + install.stderr

    host = tmp_path / "host"
    host.mkdir()
    script = """
from importlib import metadata, util
from pathlib import Path
import sys
import sysconfig

site = Path(sysconfig.get_path("purelib")).resolve()
installed = {item.metadata["Name"].lower().replace("_", "-") for item in metadata.distributions()}
assert "angee-workflows" in installed
assert installed.isdisjoint({
    "angee-jobs", "angee-workflows-celery", "angee-decisions-celery", "celery",
    "kombu", "billiard", "django-celery-beat", "pytest",
}), installed
for name in ("angee.base", "angee.workflows", "angee.decisions"):
    spec = util.find_spec(name)
    paths = tuple(spec.submodule_search_locations)
    assert paths and all(Path(path).resolve().is_relative_to(site) for path in paths), (name, paths)
for name in (
    "angee.jobs", "angee.workflows_celery", "angee.decisions_celery", "celery",
    "kombu", "billiard", "django_celery_beat",
):
    assert util.find_spec(name) is None, name
assert not any(Path(path).resolve().is_relative_to(Path(sys.argv[1])) for path in sys.path)

from angee.base.testing.host import compose, host_environ, sqlite_database, write
import os

host = Path.cwd()
write(host, ("angee.workflows",), sqlite_database(host / "db.sqlite3"))
with (host / "settings.yaml").open("a") as settings:
    settings.write(
        "\\nANGEE_WORKFLOW_SCHEDULER: angee.workflows.testing.scheduling.FakeScheduler\\n"
        "ANGEE_WORKFLOW_STEP_CLASSES:\\n  smoke_step: smoke_step.SmokeStep\\n"
    )
(host / "smoke_step.py").write_text('''
from datetime import timedelta
from angee.workflows.steps import RetryPolicy, Retryable, Step


class SmokeStep(Step[None, None, None]):
    key = "smoke_step"
    retry = RetryPolicy(max_attempts=2, backoff=timedelta())

    def run(self, ctx):
        if ctx.attempt.number == 1:
            raise Retryable("retry on the workflow clock")
        if not ctx.state:
            return ctx.wait(until=ctx.now, state={"ready": True})
        return ctx.done(ctx.input)
''')
env = host_environ(host, os.environ)
env.pop("CELERY_BROKER_URL", None)
compose(host, env, if_stale=False, timeout=90)
os.environ.update(env)

import django
django.setup()

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import transaction
from rebac import SubjectRef, system_context
from rebac.roles import grant

from angee.provenance.context import changeset
from angee.provenance.testing import load_statement_sources
from angee.workflows.execution import executor
from angee.workflows.testing.scheduling import FakeScheduler

assert not apps.is_installed("angee.jobs")
assert not hasattr(settings, "CELERY_BEAT_SCHEDULE")
settings.MIGRATION_MODULES = {app.label: None for app in apps.get_app_configs()}
call_command("migrate", run_syncdb=True, interactive=False, skip_checks=True, verbosity=0)
call_command("rebac", "sync", verbosity=0)
Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")
StepRun = apps.get_model("workflows", "StepRun")
StepAttempt = apps.get_model("workflows", "StepAttempt")

with changeset(fresh=True, process=True):
    load_statement_sources()
    with system_context(reason="package smoke actor"):
        actor = get_user_model().objects.create_user(username="workflow-package-smoke", audience="member")
        grant(actor=actor, role="angee/role:admin")
    workflow = Workflow.objects.install_definition(
        key="package-smoke", name="Package smoke", actor=actor, publish=True,
        draft={"nodes": {"entry": {"step": "smoke_step"}}, "results": [{"from": "entry"}]},
    )
    with transaction.atomic():
        run = WorkflowRun.objects.start(workflow, actor=actor, input={"value": 42})
        step = StepRun.system_queryset().get(run=run)
        assert not FakeScheduler.deliveries
    assert FakeScheduler.deliveries.pop(0) == ("execute", (step.pk,))
    assert executor.execute(step.pk)
    step.refresh_from_db()
    assert step.status == "waiting"
    assert executor.wake() == 1
    assert FakeScheduler.deliveries.pop(0) == ("execute", (step.pk,))
    assert executor.execute(step.pk)
    step.refresh_from_db()
    assert step.status == "waiting"
    assert executor.wake() == 1
    assert FakeScheduler.deliveries.pop(0) == ("execute", (step.pk,))
    assert executor.execute(step.pk)
    run = WorkflowRun.system_queryset().get(pk=run.pk)
    assert run.status == "succeeded" and run.output == {"value": 42}, (run.status, run.error)
    assert StepAttempt.system_queryset().filter(step_run=step).count() == 3
    assert FakeScheduler.deliveries.pop(0) == ("wake_run", (run.pk,))

    other = WorkflowRun.objects.start(workflow, actor=actor)
    FakeScheduler.deliveries.clear()
    with transaction.atomic():
        other.cancel_on_commit(actor)
        assert not FakeScheduler.deliveries
    name, (run_id, requester) = FakeScheduler.deliveries.pop(0)
    assert name == "cancel" and run_id == other.pk
    executor.cancel(run_id, actor=SubjectRef.parse(requester))
    assert WorkflowRun.system_queryset().get(pk=other.pk).status == "canceled"
"""
    result = subprocess.run(
        [str(venv / "bin/python"), "-c", script, str(ROOT)],
        cwd=host, env=env, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
