"""Select native pytest paths and isolated addon hosts from an exact checkout diff."""

from __future__ import annotations

import argparse
import ast
import glob
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tomllib
from collections.abc import Sequence
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest
from django.core.exceptions import ImproperlyConfigured
from packaging.markers import Marker

GROUP = "angee.addons"
CONSUMER_HOST_LIMIT = 6
EMPTY_SHARED = "no shared pytest targets after standalone exclusion"
GRAPH_INPUTS = {
    "pyproject.toml", "uv.lock", "pytest.ini", "setup.cfg", "tox.ini",
    ".python-version", "settings.py", "settings.yaml",
    ".test_durations", ".test_durations_postgres", "tests/settings.py", "tests/settings.yaml",
}
# host.py loads the same base fixture plugin for every native addon suite.
NATIVE_RUNNER_INPUTS = {Path("src/angee/base/testing") / name for name in ("host.py", "fixtures.py")}
PERMISSION_INPUTS = {Path("permissions.zed"), Path("permissions.extends.zed")}
WORKSPACE_INPUTS = {Path("pyproject.toml"), Path("uv.lock")}
JS_INPUTS = {Path("package.json"), Path("pnpm-workspace.yaml"), Path("pnpm-lock.yaml")}
STACK_LOCK = Path(".github/ci/pnpm-lock.yaml")
# A selected stack replaces the profile's addons, so it composes the runtime provider
# that an addon it requires cannot run without: installed workflows need a scheduler
# (workflows.E003), and only the Celery workflow addon configures one.
STACK_RUNTIME_PROVIDERS = {"angee.workflows": "angee.workflows_celery"}
WEB_CODEGEN_INPUTS = {
    Path(f"packages/app/{name}") for name in (
        "bin/angee-web-codegen.mjs", "src/web-codegen.mjs", "src/web-codegen.d.mts",
        "src/web-codegen-cli.test.ts", "src/web-codegen-vite.test.ts", "src/codegen-groups.test.ts",
    )
}
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
TEMPLATE_READER = re.compile(r"""/\s*["']templates[/"']""")
# These project entrypoints are read by a shared helper, not every importing test.
PROJECT_ENTRYPOINT_TEMPLATES = frozenset(
    Path("templates/projects/web/template") / name for name in ("manage.py.jinja", "settings.py.jinja")
)
PROJECT_ENTRYPOINT_READER = "angee.base.testing.host.render_project_entrypoint"
APP_LOOKUP = re.compile(r"""\b(?:get_model|get_app_config)\(\s*["'](\w+)(?:\.\w+)?["']""")
MODEL_LABEL = re.compile(r"""["'](\w+)\.[A-Z]\w*["']""")


@dataclass(frozen=True)
class Selection:
    mode: Literal["full", "selected", "empty"]
    reason: str
    paths: tuple[str, ...] = ()

    @classmethod
    def reached(cls, paths: Sequence[str]) -> Selection:
        return cls("selected", "changed inputs reach these tests", tuple(sorted(set(paths)))) if paths else cls(
            "empty", "no collected tests reached",
        )


@dataclass(frozen=True)
class AppGraph:
    owners: dict[Path, str]
    dependencies: dict[str, list[str]]
    labels: dict[str, str]


def git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)


def absent_at(root: Path, base: str, path: Path) -> bool:
    entry = git(root, "ls-tree", base, "--", path.as_posix())
    return not entry.returncode and not entry.stdout


def metadata_input(path: Path) -> bool:
    """Known prose and agent adapters can change source contracts without reaching the application."""
    return (
        path.suffix == ".md"
        or (path.parts[0] == "templates" and path.name in {"AGENTS.md.jinja", "CLAUDE.md.jinja"})
        or path.parts[:2] == (".agents", "agents") and path.suffix == ".toml"
        or path.parts[:2] == (".agents", "skills") and path.parts[-2:] == ("agents", "openai.yaml")
        or path.as_posix() in {
            ".claude/agents", ".claude/commands", ".claude/settings.json", ".claude/skills",
            ".claude/workflows", ".codex/config.toml", ".mcp.json",
        }
    )


def changed_paths(root: Path, base: str | None, head: str | None) -> tuple[list[Path], str]:
    """Compare the exact checkout range, preserving known metadata removals for static checks."""
    if not base or not head:
        return [], "no pull-request comparison"
    if not COMMIT.fullmatch(base) or not COMMIT.fullmatch(head):
        return [], "expected exact base and head commit IDs"

    checked = git(root, "rev-parse", "HEAD")
    if checked.returncode or checked.stdout.strip().decode() != head:
        return [], "requested head differs from the checkout"
    diff = git(root, "diff", "--name-status", "-z", "--no-renames", base, head, "--")
    if diff.returncode:
        return [], "base or diff unavailable"
    fields = diff.stdout.rstrip(b"\0").split(b"\0") if diff.stdout else []
    paths = []
    fallback = ""
    for status, name in zip(fields[::2], fields[1::2], strict=True):
        path = Path(os.fsdecode(name))
        if metadata_input(path):
            paths.append(path)
        elif status not in {b"A", b"M"} or not (root / path).is_file():
            fallback = fallback or f"removed or replaced input: {path}"
        else:
            paths.append(path)
    return sorted(paths), fallback


def python_input(path: Path) -> bool:
    """Ignore prose and ordinary frontend sources; codegen documents are Python test inputs."""
    return not metadata_input(path) and (
        path.suffix not in {".ts", ".tsx", ".js", ".jsx", ".css"}
        or path.stem.split(".")[0] == "documents"
    )


def shared_input(path: Path) -> bool:
    return path.parts[0] != "templates" and (
        path.as_posix() in GRAPH_INPUTS or path in NATIVE_RUNNER_INPUTS
        or path.name == "pyproject.toml" or path.parts[0] in {".github", "scripts"}
    )


def shared_input_reason(changed: Sequence[Path]) -> str:
    return next((f"graph or runner input: {path}" for path in changed if shared_input(path)), "")


def addon_graph(root: Path, apps: Sequence[str]) -> AppGraph:
    from django_compose.components import inspect_apps, installed_components

    index = installed_components(GROUP)
    roots = list(apps)
    for name in sorted(index.providers.keys() - set(apps)):
        try:
            spec = find_spec(name)
        except ModuleNotFoundError:
            spec = None
        if spec is not None:
            roots.append(name)
        elif origin := index.distributions[index.providers[name]].origin:
            source = urlsplit(origin.url)
            if source.scheme == "file" and Path(url2pathname(source.path)).resolve().is_relative_to(root):
                # An unimportable local provider is a configuration defect,
                # even if it isn't part of the current shared test host.
                roots.append(name)
    result = inspect_apps(roots, group=GROUP)
    owners = {}
    for entry in result["app_entries"]:
        path = Path(entry["path"]).resolve()
        if path.is_relative_to(root):
            relative = path.relative_to(root)
            # Installed site-packages can sit inside the checkout's ignored virtualenv.
            if not any(part.startswith(".") for part in relative.parts):
                owners[relative] = entry["name"]
    labels = {entry["label"]: entry["name"] for entry in result["app_entries"]}
    return AppGraph(owners, result["dependencies"], labels)


def addon_at(path: Path, owners: dict[Path, str]) -> tuple[Path, str] | None:
    return next(((parent, owners[parent]) for parent in path.parents if parent in owners), None)


def selectable(path: Path, apps: AppGraph) -> bool:
    # An addon's frontend may be read by its Python contracts or by consumer tests.
    return python_input(path) or (not metadata_input(path) and addon_at(path, apps.owners) is not None)


def addon_web_input(path: Path, owners: dict[Path, str]) -> bool:
    """Framework web inputs have native pnpm ownership and may have a concrete Python reader."""
    owner = addon_at(path, owners)
    return (
        owner is not None and path.relative_to(owner[0]).parts[0] == "web"
        and path.suffix not in {".py", ".pyi"}
        and not metadata_input(path)
    )


def web_reader_paths(
    root: Path, changes: Sequence[Path], shared: Sequence[Path], suites: dict[Path, str], owners: dict[Path, str],
) -> tuple[set[Path], dict[str, list[str]]]:
    """Reach tests naming a concrete web input, including recorder comparisons."""
    if not changes:
        return set(), {}
    shared_paths: set[Path] = set()
    addon_paths: dict[str, list[str]] = {}
    native_paths = {
        path.relative_to(root)
        for directory in suites
        if (tests := conventional_test_dir(root, directory))
        for path in (root / tests).rglob("test_*.py")
    }
    inputs = {
        path: owner for path in changes if (owner := addon_at(path, owners)) is not None
    }
    for test in sorted(set(shared) | native_paths):
        source = (root / test).read_text()
        for change, (directory, addon) in inputs.items():
            if not (
                change.as_posix() in source
                or test.is_relative_to(directory) and change.relative_to(directory).as_posix() in source
                or (
                    change.name != "package.json"
                    and re.search(rf"""['"]{re.escape(change.name)}['"]""", source)
                    and (test.is_relative_to(directory) or addon in source)
                )
                or (
                    change.name == "package.json"
                    and (
                        "*/web/package.json" in source
                        or (test.is_relative_to(directory) or addon in source) and re.search(
                            r"""['"]web(?:['"]\s*/\s*['"]|/)package\.json['"]""", source,
                        )
                    )
                )
            ):
                continue
            if (owner := addon_at(test, suites)) and test in native_paths:
                addon_paths.setdefault(owner[1], []).append(test.relative_to(owner[0]).as_posix())
            else:
                shared_paths.add(test)
            break
    return shared_paths, addon_paths


def module_name(path: Path, owners: dict[Path, str]) -> str:
    if (owner := addon_at(path, owners)) is not None:
        directory, addon = owner
        suffix = path.relative_to(directory).with_suffix("")
        return ".".join((addon, *suffix.parts)).removesuffix(".__init__")
    return ".".join(path.with_suffix("").parts).removesuffix(".__init__")


def reverse_addons(changed: set[str], dependencies: dict[str, list[str]]) -> set[str]:
    affected = set(changed)
    while (consumers := {app for app, needs in dependencies.items() if affected.intersection(needs)}) - affected:
        affected.update(consumers)
    return affected


def with_runtime_providers(stack: Selection, apps: AppGraph) -> Selection:
    """A selected stack also composes the runtime providers its addons' requirements need."""
    if stack.mode != "selected":
        return stack
    required, pending = set(), list(stack.paths)
    while pending:
        if (name := pending.pop()) not in required:
            required.add(name)
            pending.extend(apps.dependencies.get(name, ()))
    known = set(apps.dependencies) | set(apps.owners.values())
    providers = {
        provider for need, provider in STACK_RUNTIME_PROVIDERS.items() if need in required and provider in known
    }
    return Selection("selected", stack.reason, tuple(sorted(providers | set(stack.paths))))


def isolated_suites(root: Path, owners: dict[Path, str]) -> dict[Path, str]:
    """An addon-local pytest.ini declares and configures a standalone composed suite."""
    return {directory: addon for directory, addon in owners.items() if (root / directory / "pytest.ini").is_file()}



def suite_runner_inputs(suites: dict[Path, str]) -> dict[Path, str]:
    """The addon-local pytest configuration and initial conftest govern only that suite."""
    return {
        directory / name: addon
        for directory, addon in suites.items()
        for name in ("pytest.ini", "conftest.py")
    }


def uv_export(root: Path, extra: Sequence[str], *, prune: Sequence[str] = ()) -> dict:
    """Read uv's standard resolved install records without installing another environment."""

    result = subprocess.run(
        ["uv", "export", "--frozen", "--offline", "--format", "pylock.toml",
         *(arg for name in extra for arg in ("--extra", name)),
         *(arg for name in prune for arg in ("--prune", name))],
        cwd=root, capture_output=True, check=True, timeout=30,
    )
    return tomllib.loads(result.stdout.decode())


def global_entry_points(distribution: metadata.Distribution) -> bool:
    """Check plugin autoload and collisions with installed executable entry points."""

    if distribution.entry_points.select(group="pytest11"):
        return True
    scripts = {entry.name for entry in distribution.entry_points.select(group="console_scripts")}
    return bool(scripts) and any(
        entry.name in scripts and entry.dist.name != distribution.name
        for entry in metadata.entry_points(group="console_scripts")
    )


def global_install_effect(records: Sequence[dict], donor: Path | None, root: Path) -> bool:
    """Detect changed effective donor records and installation-wide Python hooks."""

    def active(record: dict) -> bool:
        return "marker" not in record or Marker(record["marker"]).evaluate(context="lock_file")

    donor_records = {
        record["name"]: record for record in tomllib.loads(donor.read_text())["packages"] if active(record)
    } if donor else {}
    for record in records:
        if not active(record):
            continue
        name = record["name"]
        if name in donor_records:
            prior = donor_records[name]
            if "directory" in record and "directory" in prior:
                actual = root / record["directory"]["path"]
                previous = donor.parent / prior["directory"]["path"]
                prior = {**prior, "directory": {**prior["directory"], "path": record["directory"]["path"]}}
                if actual.resolve() != previous.resolve():
                    return True
            if record != prior:
                return True
            continue
        distribution = metadata.distribution(name)
        if global_entry_points(distribution) or distribution.files is None:
            return True
        if any(
            len(path.parts) == 1 and (path.suffix == ".pth" or path.stem in {"sitecustomize", "usercustomize"})
            for path in distribution.files
        ):
            return True
    return False


def additive_addons(
    root: Path, base: str | None, changes: Sequence[Path], graph: AppGraph, isolated: dict[Path, str],
    *, apps: Sequence[str], extra: Sequence[str], donor: Path | None,
) -> dict[Path, str]:
    """Prove that new standalone addon roots account for the entire native install delta."""

    if not base or Path("pyproject.toml") not in changes:
        return {}
    additions = {
        path: name for path, name in isolated.items()
        if path / "pyproject.toml" in changes and absent_at(root, base, path)
        and conventional_test_dir(root, path) is not None
    }
    new_apps = set(additions.values())
    if not additions or new_apps.intersection(apps) or reverse_addons(new_apps, graph.dependencies) != new_apps:
        return {}
    if any(
        path not in WORKSPACE_INPUTS | {Path("pnpm-lock.yaml"), STACK_LOCK} and not metadata_input(path)
        and addon_at(path, additions) is None
        for path in changes
    ) or git(root, "diff", "--quiet", "HEAD", "--").returncode:
        return {}

    from django_compose.components import installed_components

    try:
        index = installed_components(GROUP)
        distributions = {index.providers[name]: path for path, name in additions.items()}
        previous = tomllib.loads(git(root, "show", f"{base}:pyproject.toml").stdout.decode())
        current = tomllib.loads((root / "pyproject.toml").read_text())
        uv = current["tool"]["uv"]
        for name, path in distributions.items():
            distribution = index.distributions[name]
            if global_entry_points(distribution):
                return {}
            current["project"]["dependencies"].remove(f"{name}=={distribution.version}")
            if uv["sources"].pop(name) != {"workspace": True}:
                return {}
            if path.as_posix() in uv["workspace"]["members"]:
                uv["workspace"]["members"].remove(path.as_posix())
        if current != previous:
            return {}
        archive = git(root, "archive", base)
        archive.check_returncode()
        with TemporaryDirectory(prefix="angee-selection-") as directory:
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tree:
                tree.extractall(directory, filter="data")
            before = uv_export(Path(directory), extra)
        if uv_export(root, extra, prune=tuple(sorted(distributions))) != before:
            return {}
        after = uv_export(root, extra)
        records = after.pop("packages")
        for record in before.pop("packages"):
            records.remove(record)
        for name, path in distributions.items():
            records.remove({"name": name, "directory": {"path": path.as_posix(), "editable": True}})
        if after == before and not global_install_effect(records, donor, root):
            return additions
    except (ImportError, KeyError, ValueError, OSError, subprocess.SubprocessError, tarfile.TarError):
        pass
    return {}


def conventional_test_dir(root: Path, directory: Path) -> Path | None:
    """Recognize the one packaged layout whose test-only import edges we can prove."""
    from iniconfig import IniConfig, ParseError

    try:
        config = IniConfig(str(root / directory / "pytest.ini"))
    except (OSError, ParseError):
        return None
    tests = directory / "tests"
    if config.get("pytest", "testpaths") == "tests" and (root / tests / "__init__.py").is_file():
        return tests
    return None


def source_imports(source: str, reference: re.Pattern[str]) -> set[str]:
    """Read explicit Python imports and configured dotted module references."""
    loaded = set(reference.findall(source))
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            loaded.update((node.module, *(f"{node.module}.{alias.name}" for alias in node.names)))
        elif isinstance(node, ast.Import):
            loaded.update(alias.name for alias in node.names)
    return loaded


def ini_plugins(path: Path) -> set[str]:
    """Read explicit pytest plugin modules from the suite's native addopts."""
    from iniconfig import IniConfig, ParseError

    try:
        args = shlex.split(IniConfig(str(path)).get("pytest", "addopts", "") or "")
    except (OSError, ParseError, ValueError):
        return set()
    return {
        name for index, arg in enumerate(args)
        if arg.startswith("-p") and (name := arg[2:] or (args[index + 1] if index + 1 < len(args) else ""))
        and not name.startswith("no:")
    }


def import_reach(
    root: Path, apps: AppGraph, changed: Sequence[Path], tests: Sequence[Path], affected: set[str],
    *, python_inputs: bool, isolated: dict[Path, str],
) -> tuple[set[Path], set[str]] | None:
    """Use grimp for helper imports and the existing string/conftest edges for legacy suites."""
    try:
        import grimp
    except ImportError:
        return None

    owners = apps.owners
    packages = {addon.split(".")[0] for addon in owners.values()}
    if (root / "tests" / "__init__.py").is_file():
        packages.add("tests")
    if not packages:
        return None
    try:
        graph = grimp.build_graph(*sorted(packages), cache_dir=None)
    except (ImportError, ValueError, grimp.exceptions.GrimpException):
        return None
    modules = graph.modules
    changed_modules = {
        module_name(path, owners) for path in changed if path.suffix == ".py" and path.parts[0] != "templates"
    }
    if changed_modules - modules - {module_name(path, owners) for path in tests}:
        return None

    reference = re.compile(r"""["']((?:""" + "|".join(map(re.escape, sorted(packages))) + r""")(?:\.\w+)+)""")
    selected = {path for path in changed if path in tests}
    exact_reach = changed_modules.intersection(modules)
    for module in sorted(exact_reach):
        as_package = any(
            path.name == "__init__.py" and module_name(path, owners) == module for path in changed
        )
        exact_reach.update(graph.find_downstream_modules(module, as_package=as_package))
        if as_package:
            exact_reach.update(graph.find_descendants(module))
    reach = exact_reach | affected
    for module in affected.intersection(modules):
        reach.update(graph.find_downstream_modules(module, as_package=True))
        reach.update(graph.find_descendants(module))

    for directory, addon in isolated.items():
        conftests = [root / directory / "conftest.py"]
        if tests_dir := conventional_test_dir(root, directory):
            conftests.extend((root / tests_dir).rglob("conftest.py"))
        if exact_reach.intersection(ini_plugins(root / directory / "pytest.ini")) or any(
            conftest.is_file() and exact_reach.intersection(source_imports(conftest.read_text(), reference))
            for conftest in conftests
        ):
            reach.add(f"{addon}.conftest")
    root_conftest = root / "conftest.py"
    if python_inputs and root_conftest.is_file() and exact_reach.intersection(
        source_imports(root_conftest.read_text(), reference),
    ):
        selected.update(tests)
        reach.add("conftest")
        return selected, reach
    templates_changed = any(change.parts[0] == "templates" for change in changed)
    entrypoints_changed = bool(PROJECT_ENTRYPOINT_TEMPLATES.intersection(changed))
    for path in tests:
        module = module_name(path, owners)
        if module in reach or python_inputs and any(
            module_name(directory / "conftest.py", owners) in reach for directory in path.parents
        ):
            selected.add(path)
            continue
        source = (root / path).read_text()
        labels = APP_LOOKUP.findall(source) + MODEL_LABEL.findall(source)
        if any(apps.labels.get(label) in affected for label in labels):
            selected.add(path)
            continue
        if (templates_changed and TEMPLATE_READER.search(source)) or (
            entrypoints_changed and PROJECT_ENTRYPOINT_READER in source_imports(source, reference)
        ):
            selected.add(path)
            continue
        for name in reference.findall(source):
            while "." in name and name not in modules:
                name = name.rpartition(".")[0]
            if "." in name and any(
                item == name or (
                    item.startswith(f"{name}.")
                    # A production app reference alone is not a reference to its standalone tests.
                    and (".tests." not in item or name.endswith(".tests") or ".tests." in name)
                )
                for item in reach
            ):
                selected.add(path)
                break
    return selected, reach


def companion_hosts(
    root: Path, changed: Sequence[Path], affected: set[str], apps: AppGraph, suites: dict[Path, str],
    test_dirs: dict[Path, Path | None],
) -> set[str]:
    """Reach hosts through companion app inputs. Imports govern standalone test inputs."""
    from django.apps import AppConfig

    from angee.base.testing.host import test_apps

    companions = {name: (name, root / directory) for directory, name in apps.owners.items()}
    test_paths = {root / directory: tests for directory, tests in test_dirs.items()}
    reached = set()
    for directory, addon in suites.items():
        for entry in test_apps(root / directory / "pytest.ini"):
            if entry not in companions:
                config = AppConfig.create(entry)
                companions[entry] = (config.name, Path(config.path).resolve())
            name, path = companions[entry]
            tests = test_paths.get(path)
            if name in affected or any(
                (root / change).is_relative_to(path) and (tests is None or not change.is_relative_to(tests))
                for change in changed
            ):
                reached.add(addon)
    return reached


def select(
    root: Path, changed: Sequence[Path], tests: Sequence[Path], apps: AppGraph, *, fallback: str = "",
    isolated: dict[Path, str] | None = None, legacy: bool = False, shared_tests: Sequence[Path] = (),
    added_apps: Sequence[str] = (), shared_apps: frozenset[str] | None = None,
    preflight: bool = False,
) -> tuple[Selection, Selection]:
    """Select shared-host pytest paths and standalone addon names using the same changed inputs."""
    isolated = isolated or {}
    changes = [path for path in changed if selectable(path, apps)]
    full_hosts = tuple(sorted(isolated.values()))
    fallback = fallback or shared_input_reason(changes)
    if fallback:
        return Selection("full", fallback), Selection("full", fallback, full_hosts)
    config_owners = suite_runner_inputs(isolated)
    owner_tests = {config_owners[path] for path in changes if path in config_owners}
    changes = [path for path in changes if path not in config_owners]
    if owner_tests and not changes and not added_apps:
        return Selection.reached(()), Selection.reached(sorted(owner_tests))
    if not changes and not added_apps:
        # Consumer contract suites can read frontend declarations directly.
        paths = [path.as_posix() for path in shared_tests] if not legacy and any(
            not metadata_input(path) for path in changed
        ) else []
        return Selection.reached(paths), Selection.reached(())

    test_dirs = {directory: conventional_test_dir(root, directory) for directory in isolated}
    source_apps = set(added_apps)
    broad_shared = ""
    broad_hosts = "custom isolated test layout" if None in test_dirs.values() else ""
    for path in changes:
        if (owner := addon_at(path, apps.owners)) is None:
            if path.parts[0] == "templates" and legacy:
                continue
            if path.parts[0] == "tests" and path.suffix == ".py" and path.name != "conftest.py":
                continue
            broad_shared = broad_hosts = f"shared or unowned input: {path}"
            continue
        directory, addon = owner
        relative = path.relative_to(directory)
        if (test_dir := test_dirs.get(directory)) and path.is_relative_to(test_dir):
            owner_tests.add(addon)
            if path.suffix != ".py":
                broad_shared = f"test data input: {path}"
            continue
        if relative.parts[0] in {"testing", "testing.py"} and path.suffix == ".py":
            continue
        if path not in tests:
            source_apps.add(addon)
        if (
            (relative in PERMISSION_INPUTS and (shared_apps is None or addon in shared_apps))
            or (relative not in PERMISSION_INPUTS and relative.parts[0] != "resources"
                and path.suffix != ".py" and python_input(path))
            or path.name == "conftest.py"
        ):
            broad_shared = f"shared-host input: {path}"

    affected = reverse_addons(source_apps, apps.dependencies)
    python_inputs = bool(added_apps) or any(map(python_input, changes))
    imports = import_reach(
        root, apps, changes, tests, affected, python_inputs=python_inputs, isolated=isolated,
    ) if not broad_shared or full_hosts else None
    reached, importers = imports or (set(), set())
    if imports is None and not broad_shared:
        broad_shared = "Python import graph could not account for a changed input"
    if legacy and python_inputs and source_apps.intersection(
        {"angee.base", "angee.server", "angee.graphql"}
    ):
        broad_shared = "shared framework owner changed"
    if source_apps or not legacy and not owner_tests:
        reached.update(shared_tests)
    selected = {path.as_posix() for path in reached}
    if not broad_shared and tests and set(tests) <= reached:
        broad_shared = "changed inputs reach the whole shared host"
    shared = Selection("full", broad_shared) if broad_shared else Selection.reached(sorted(selected))
    if preflight and shared.mode == "empty":
        dirs = tuple(test_dir for test_dir in test_dirs.values() if test_dir is not None)
        modules = tuple(module_name(directory / "__init__.py", apps.owners) for directory in dirs)
        if any(not any(path.is_relative_to(directory) for directory in dirs) for path in changes) or any(
            name in {"conftest", "tests"} or (
                (name.startswith("tests.") or ".tests." in name)
                and not any(name.startswith(f"{module}.") for module in modules)
            )
            for name in importers
        ):
            shared = Selection("selected", "native pytest paths after shared host setup")
    if added_apps and shared.mode != "full":
        shared = Selection(shared.mode, "verified additive addon inputs", shared.paths)

    # Test-helper imports can cross suite boundaries independently of native app requirements.
    owner_tests.update(addon for addon in full_hosts if any(name.startswith(f"{addon}.") for name in importers))
    if isolated and not broad_hosts:
        try:
            owner_tests.update(companion_hosts(root, changes, affected, apps, isolated, test_dirs))
        except (ImportError, ImproperlyConfigured):
            broad_hosts = "standalone test declarations unavailable"
    if imports is None and full_hosts:
        broad_hosts = "isolated test-support imports unavailable"
    elif any(module_name(path, apps.owners) in importers for path in NATIVE_RUNNER_INPUTS):
        broad_hosts = "a changed input reaches the native test runner"
    hosts = Selection("full", broad_hosts, full_hosts) if broad_hosts else Selection.reached(
        sorted(set(full_hosts) & (affected | owner_tests)),
    )
    if added_apps and hosts.mode == "selected":
        hosts = Selection("selected", "verified additive addon inputs", hosts.paths)
    return shared, hosts


def pnpm_projects(root: Path, projects: Sequence[Path] = ()) -> set[Path]:
    """Project pnpm's workspace package paths and native reverse selection."""

    result = subprocess.run(
        ["pnpm", *(arg for path in projects for arg in ("--filter", f"...{{./{path.as_posix()}}}")),
         "-r", "list", "--depth", "-1", "--lockfile-only", "--json"],
        cwd=root, capture_output=True, check=True, timeout=30,
    )
    return {
        path.relative_to(root) for package in json.loads(result.stdout)
        if (path := Path(package["path"]).resolve()).is_relative_to(root)
    }


def additive_web_lock(root: Path, base: str, lock: Path, web_projects: set[Path]) -> bool:
    """Verify that native workspace importers are the only JS lock change."""

    import yaml

    try:
        previous = yaml.safe_load(git(root, "show", f"{base}:{lock.as_posix()}").stdout)
        current = yaml.safe_load((root / lock).read_text())
        importers = current["importers"]
        for path in web_projects:
            del importers[path.as_posix()]
        return previous == current
    except (KeyError, TypeError, OSError, yaml.YAMLError):
        return False


def web_plan(
    root: Path, changes: Sequence[Path], graph: AppGraph, isolated: dict[Path, str],
    *, base: str | None, fallback: str, additions: dict[Path, str], graph_fallback: str, framework: bool = False,
) -> tuple[Selection, Selection]:
    """Project independent package tests and native composed integration roots."""

    if fallback:
        return Selection("full", fallback), Selection("full", fallback)
    paths = [path for path in changes if not metadata_input(path)]
    global_js = JS_INPUTS.intersection(paths)
    if any(path.parts[0] == ".github" and path != STACK_LOCK for path in paths):
        global_js.add(Path(".github"))
    new_web = {
        directory / "web" for directory in graph.owners
        if base and directory / "web/package.json" in paths
        and absent_at(root, base, directory / "web")
    }
    package_paths = [
        path for path in paths
        if path.parts[0] == "packages" or (
            "web" in path.parts and addon_at(path, graph.owners) is not None
            and (root / "pnpm-workspace.yaml").is_file()
        )
    ]
    package_targets: set[Path] = set()
    reached: set[Path] = set()
    try:
        if package_paths or (new_web and Path("pnpm-lock.yaml") in global_js):
            projects = pnpm_projects(root)
            if (
                base and new_web and new_web <= projects and Path("pnpm-lock.yaml") in global_js
                and additive_web_lock(root, base, Path("pnpm-lock.yaml"), new_web)
            ):
                global_js.remove(Path("pnpm-lock.yaml"))
            for path in package_paths:
                owner = next((parent for parent in path.parents if parent in projects), None)
                if owner is None or not owner.parts:
                    global_js.add(path)
                    break
                package_targets.add(owner)
            if package_targets and not global_js:
                reached = pnpm_projects(root, sorted(package_targets))
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        reason = "native pnpm workspace unavailable"
        return Selection("full", reason), Selection("full", reason)
    if global_js:
        reason = f"shared JS or workflow input: {min(global_js)}"
        return Selection("full", reason), Selection("full", reason)
    packages = Selection.reached([path.as_posix() for path in reached if path.parts[:1] == ("packages",)])
    if STACK_LOCK in paths and not (
        base and new_web and additive_web_lock(
            root, base, STACK_LOCK, {Path("workspaces/src") / root.name / path for path in new_web},
        )
    ):
        return packages, Selection("full", f"shared rendered lock input: {STACK_LOCK}")
    roots = {name for path, name in additions.items() if (root / path / "web/package.json").is_file()}
    source_apps = set()
    runtime_inputs = False
    config_owners = suite_runner_inputs(isolated)
    for path in paths:
        if (
            path.parts[0] in {"templates", "scripts"}
            or path.as_posix() in {"settings.py", "settings.yaml", ".python-version"}
        ):
            return packages, Selection("full", f"shared composition input: {path}")
        if path in config_owners or addon_at(path, additions) is not None or path in WORKSPACE_INPUTS:
            continue
        owner = addon_at(path, graph.owners)
        if owner is None and path.parts[0] == "src":
            return packages, Selection("full", graph_fallback or f"unowned composition input: {path}")
        if owner:
            directory, name = owner
            test_dir = conventional_test_dir(root, directory) if directory in isolated else None
            if (
                (test_dir and path.is_relative_to(test_dir))
                or path.relative_to(directory).parts[0] in {"tests", "testing", "testing.py"}
            ):
                continue
            source_apps.add(name)
            runtime_inputs |= python_input(path) and not (framework and addon_web_input(path, graph.owners))
    if graph_fallback and (source_apps or reached or any(path.parts[0] == "src" for path in paths)):
        return packages, Selection("full", graph_fallback)
    affected = reverse_addons(source_apps, graph.dependencies)
    local = set(graph.owners.values())
    external = {name for name in graph.dependencies.keys() - local if name.startswith("angee.")}
    if framework and runtime_inputs and not external:
        return packages, Selection("full", "existing runtime input with no native external addon graph")
    resource_candidates = set(additions.values()) | (affected if runtime_inputs else set())
    resource_roots = set()
    if resource_candidates:
        from django_compose.components import installed_components

        from angee.base.addons import addon_facts

        try:
            index = installed_components(GROUP)
            resource_roots = {
                name for name in resource_candidates if addon_facts(name, "angee.resources", index=index)
            }
        except (ImportError, ImproperlyConfigured):
            return packages, Selection("full", "native resource declarations unavailable")
    roots.update(
        name for directory, name in graph.owners.items()
        if (name in affected and (root / directory / "web/package.json").is_file())
        or any(path.is_relative_to(directory) for path in reached)
    )
    roots.update(affected & external)
    roots.update(resource_roots)
    if resource_roots and packages.mode != "empty":
        return packages, Selection("full", "package and resource inputs both affect composition", tuple(sorted(roots)))
    return packages, Selection.reached(sorted(roots))


class Collection:
    """Ask pytest for its unsplit collection and the node-ID prefix of each file."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.shared_paths: set[str] = set()
        self.apps: set[str] = set()

    @pytest.hookimpl(tryfirst=True)
    def pytest_configure(self, config: pytest.Config) -> None:
        # Keep the native arguments and plugins; disable distribution in this probe.
        config.option.numprocesses = 0
        config.option.splits = None

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        from django.apps import apps

        self.files = {str(item.path): item.nodeid.partition("::")[0] for item in session.items}
        self.shared_paths = {str(item.path) for item in session.items if item.get_closest_marker("shared_inputs")}
        self.apps = {app.name for app in apps.get_app_configs()} if apps.ready else set()


def collected(
    root: Path, args: Sequence[str], *, setup_django: bool = False,
) -> tuple[dict[Path, str], list[Path], frozenset[str], bool]:
    command = [
        sys.executable, str(Path(__file__).resolve()), "_collect", "django" if setup_django else "pytest", *args,
    ]
    environ = {**os.environ, "PYTHONPATH": os.pathsep.join(map(os.path.abspath, sys.path))}
    result = subprocess.run(command, cwd=root, env=environ, capture_output=True, text=True, check=False)
    if result.returncode not in {pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED}:
        sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)
    data = json.loads(result.stdout)
    return (
        {Path(path).relative_to(root): node for path, node in data["files"].items()},
        [Path(path).relative_to(root) for path in data["shared_paths"]],
        frozenset(data["apps"]),
        data["excluded"],
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    """Carry the shared scope through native pytest, including xdist workers."""

    parser.addoption("--angee-isolated-root", action="append", default=[], help=argparse.SUPPRESS)


def collection_path(config: pytest.Config, target: str, *, pyargs: bool) -> Path | None:
    path: str | None = target.partition("::")[0]
    if pyargs:
        from _pytest.main import search_pypath

        path = search_pypath(
            path, consider_namespace_packages=config.getini("consider_namespace_packages"),
        )
    return (config.invocation_params.dir / path).resolve() if path is not None else None


def eligible_targets(
    config: pytest.Config, targets: Sequence[str], *, pyargs: bool, roots: Sequence[Path],
) -> list[str]:
    return [
        target for target in targets
        if (path := collection_path(config, target, pyargs=pyargs)) is None
        or not any(path.is_relative_to(root) for root in roots)
    ]


def conftest_anchor(config: pytest.Config, target: str, *, pyargs: bool, roots: Sequence[Path]) -> str:
    """Avoid pytest's early test* subdirectory expansion for an excluded addon."""

    path = collection_path(config, target, pyargs=pyargs)
    if path is None:
        return target
    anchor = path
    while any(root.parent == anchor and root.name.startswith("test") for root in roots):
        # A file anchor loads its ancestor conftests without scanning siblings.
        file = next((child for child in sorted(anchor.iterdir()) if child.is_file()), None)
        if file is not None:
            return str(file)
        anchor = anchor.parent
    return str(anchor) if anchor != path else target


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    options = early_config.known_args_namespace
    roots = tuple(map(Path, options.angee_isolated_root))
    if roots:
        targets, _ = early_config._decide_args(
            args=options.file_or_dir, pyargs=options.pyargs, testpaths=early_config.getini("testpaths"),
            invocation_dir=early_config.invocation_params.dir, rootpath=early_config.rootpath, warn=False,
        )
        allowed = eligible_targets(early_config, targets, pyargs=options.pyargs, roots=roots)
        if not allowed:
            pytest.exit(EMPTY_SHARED, returncode=0)
        options.file_or_dir = [
            conftest_anchor(early_config, target, pyargs=options.pyargs, roots=roots) for target in allowed
        ]


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> int | None:
    roots = tuple(map(Path, config.getoption("angee_isolated_root")))
    if not roots:
        return None
    config.args[:] = eligible_targets(config, config.args, pyargs=config.option.pyargs, roots=roots)
    return None if config.args else pytest.ExitCode.OK


def shared_pytest_args(root: Path, args: Sequence[str], suites: dict[Path, str]) -> list[str]:
    """Exclude native standalone addon suite roots before pytest loads their conftests."""

    options = [
        arg for path in sorted(suites) for arg in
        (f"--angee-isolated-root={root / path}", f"--ignore={root / path}")
    ]
    return ["-p", Path(__file__).stem, *options, *args] if options else list(args)


def shared_targets(root: Path, args: Sequence[str], excluded: Sequence[Path]) -> list[str]:
    return [
        arg for arg in args if not any(
            (root / arg.partition("::")[0]).resolve().is_relative_to(directory) for directory in excluded
        )
    ]


def explicit_shared_files(root: Path, args: Sequence[str], suites: dict[Path, str]) -> list[str] | None:
    """Bound preflight only when pytest's targets are explicit existing Python files."""
    from _pytest.config import get_config
    from _pytest.config.findpaths import determine_setup

    if os.environ.get("PYTEST_ADDOPTS") or os.environ.get("PYTEST_PLUGINS"):
        return None
    config = get_config()
    config.pluginmanager.import_plugin("pytest_django.plugin")
    config._parser.addini("addopts", "Extra pytest options", "args")
    parse = config._parser.parse_known_and_unknown_args
    try:
        options, unknown = parse(args)
        if unknown or options.inifilename or options.rootdir or options.override_ini:
            return None
        rootdir, _, ini, _ = determine_setup(
            inifile=None, override_ini=None, args=[str(root / x) for x in options.file_or_dir],
            rootdir_cmd_arg=None, invocation_dir=root,
        )
        config._inicfg = ini
        options, unknown = parse([*config.getini("addopts"), *args])
        if (
            unknown or options.inifilename or options.rootdir or options.pyargs
            or any(not name.startswith("no:") for name in options.plugins or ())
            or any(key.partition("=")[0] != "strict_markers" for key in options.override_ini or ())
        ):
            return None
        paths = options.file_or_dir
        if not paths and rootdir == root:
            paths = config.getini("testpaths")
    except (pytest.UsageError, ValueError):
        return None
    files = [target.partition("::")[0] for target in paths]
    if not files or not all(
        not glob.has_magic(name) and (root / name).suffix == ".py" and (root / name).is_file()
        for name in files
    ):
        return None
    return shared_targets(root, files, [root / path for path in suites])


class FullReport:
    def __init__(self, reason: str) -> None:
        self.reason = reason

    @pytest.hookimpl()
    def pytest_cmdline_main(self) -> None:
        print(json.dumps(asdict(Selection("full", self.reason))), flush=True)


def run_pytest(args: Sequence[str], plugins: Sequence[object] = ()) -> tuple[int, bool]:
    """Run native pytest and recognize an intentionally excluded shared invocation."""

    original = sys.path.copy()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        return pytest.main(list(args), plugins=list(plugins)), False
    except pytest.exit.Exception as error:
        if error.returncode != 0 or str(error) != EMPTY_SHARED:
            raise
        return pytest.ExitCode.OK, True
    finally:
        sys.path[:] = original


@dataclass(frozen=True)
class Inputs:
    changes: Sequence[Path]
    python: Sequence[Path]
    graph: AppGraph
    suites: dict[Path, str]
    additions: dict[Path, str]
    comparison_fallback: str
    graph_fallback: str
    population_fallback: str = ""

    @property
    def fallback(self) -> str:
        return (
            self.comparison_fallback or self.graph_fallback or self.population_fallback
            or shared_input_reason(self.python)
        )


def unchanged_manifest(root: Path, base: str | None, path: Path) -> bool:
    if not base or path.name != "pyproject.toml":
        return False
    previous = git(root, "show", f"{base}:{path.as_posix()}")
    if previous.returncode:
        return False
    try:
        return tomllib.loads(previous.stdout.decode()) == tomllib.loads((root / path).read_text())
    except (OSError, ValueError):
        return False


def population_signature(source: bytes) -> str:
    """Compare executable app population declarations independent of post-provision work."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, ast.FunctionDef) and member.name == "compose_provision":
                    member.body = []
    return ast.dump(tree)


def population_reason(root: Path, base: str | None, changes: Sequence[Path], graph: AppGraph) -> str:
    """Unproven app identity, dependency, ready or signal changes run all Python hosts."""
    for path in changes:
        owner = addon_at(path, graph.owners)
        if owner is None or path != owner[0] / "apps.py":
            continue
        if base:
            previous = git(root, "show", f"{base}:{path.as_posix()}")
            if previous.returncode == 0:
                try:
                    if population_signature(previous.stdout) == population_signature((root / path).read_bytes()):
                        continue
                except (OSError, SyntaxError, ValueError):
                    pass
        return f"app population may change (registration, dependencies, ready, signals or imports): {path}"
    return ""


def inputs(
    root: Path, base: str | None, head: str | None, *,
    apps: Sequence[str], extra: Sequence[str], donor: Path | None,
) -> Inputs:
    changes, fallback = changed_paths(root, base, head)
    changes = [path for path in changes if not unchanged_manifest(root, base, path)]
    if not fallback and all(map(metadata_input, changes)):
        return Inputs(changes, (), AppGraph({}, {}, {}), {}, {}, "", "")
    graph, graph_fallback = installed_graph(root, apps)
    suites = isolated_suites(root, graph.owners)
    if graph_fallback:
        suites = {
            path.parent.relative_to(root): ".".join(path.parent.relative_to(root / "src").parts)
            for path in sorted(root.glob("src/*/*/pytest.ini"))
        }
    additions = {} if fallback or graph_fallback else additive_addons(
        root, base, changes, graph, suites, apps=apps, extra=extra, donor=donor,
    )
    python = [
        path for path in changes
        if path not in JS_INPUTS | {STACK_LOCK} and path.parts[0] != "packages"
        and (not additions or (path not in WORKSPACE_INPUTS and addon_at(path, additions) is None))
    ]
    return Inputs(
        changes, python, graph, suites, additions, fallback, graph_fallback,
        population_reason(root, base, python, graph),
    )


def run_selected(
    pytest_args: Sequence[str], *, root: Path, base: str | None, head: str | None, apps: Sequence[str] = (),
    extra: Sequence[str] = (), donor: Path | None = None,
) -> int:
    """Run the caller's native pytest invocation with a visible changed-path selection."""
    from django.apps import apps as registry

    callers = Path.cwd()
    root = root.resolve()
    import_path = list(sys.path)
    os.chdir(root)
    sys.path.insert(0, str(root))
    try:
        plan = inputs(root, base, head, apps=apps, extra=extra, donor=donor)
        fallback = plan.fallback
        configs = suite_runner_inputs(plan.suites)
        if not fallback and all(path in configs or metadata_input(path) for path in plan.changes):
            print(json.dumps(asdict(Selection.reached(()))), flush=True)
            return 0
        args = shared_pytest_args(root, pytest_args, plan.suites)
        if registry.ready and "DJANGO_SETTINGS_MODULE" not in os.environ:
            fallback = fallback or "caller Django settings are local to its interpreter"
        if fallback:
            status, empty = run_pytest(args, [FullReport(fallback)])
            if empty:
                print(json.dumps(asdict(Selection("empty", EMPTY_SHARED))), flush=True)
            return status

        tests, shared_tests, shared_apps, excluded = collected(root, args, setup_django=registry.ready)
        if excluded:
            print(json.dumps(asdict(Selection("empty", EMPTY_SHARED))), flush=True)
            return 0
        selection, _ = select(
            root, plan.python, tuple(tests), plan.graph, isolated=plan.suites, shared_tests=shared_tests,
            shared_apps=shared_apps, added_apps=tuple(plan.additions.values()),
        )
        if selection.mode == "full":
            selection = Selection("full", selection.reason, tuple(sorted(path.as_posix() for path in tests)))
        print(json.dumps(asdict(selection)), flush=True)
        if selection.mode == "empty":
            return 0
        included = set(selection.paths)
        options = [
            arg for path, node in tests.items() if path.as_posix() not in included
            for arg in ("--deselect", f"{node}::")
        ]
        status, _ = run_pytest([*options, *args])
    finally:
        sys.path[:] = import_path
        os.chdir(callers)
    # A successfully collected nonempty selection may have no items in a particular shard.
    return 0 if status == pytest.ExitCode.NO_TESTS_COLLECTED and included and "--splits" in pytest_args else status


def installed_graph(root: Path, apps: Sequence[str]) -> tuple[AppGraph, str]:
    try:
        return addon_graph(root, apps), ""
    except (ImportError, ImproperlyConfigured) as error:
        return AppGraph({}, {}, {}), f"native app graph unavailable: {error}"


def quality_plan(
    changes: Sequence[Path], fallback: str, suites: dict[Path, str], *,
    framework: bool, owners: dict[Path, str] | None = None,
) -> Selection:
    if fallback:
        return Selection("full", fallback, ("lint", "python", "source"))
    substantive = [path for path in changes if not metadata_input(path)]
    if not substantive:
        tags = {"metadata"} if changes else set()
        if any(path.parts[0] == "templates" for path in changes):
            tags.add("template-metadata")
        return Selection.reached(sorted(tags))
    configs = suite_runner_inputs(suites)
    if any(
        path.suffix in {".py", ".pyi"}
        or (
            path not in configs and python_input(path)
            and not (framework and addon_web_input(path, owners or {}))
            and path not in JS_INPUTS | {STACK_LOCK} and path.parts[0] != "packages"
        )
        for path in substantive
    ):
        if framework and all(
            path.match("test_*.py") and any(path.is_relative_to(directory / "tests") for directory in suites)
            for path in substantive
        ):
            return Selection.reached(("lint", "source"))
        return Selection.reached(("lint", "python", "source"))
    return Selection.reached(("source",))


def shard_matrix(splits: int, addons: dict[str, list[str]], limit: int) -> list[dict]:
    """Reuse the backend's bounded jobs for isolated suites, one owner per suite."""
    workers = max(splits, min(limit, len(addons)))
    assignments = list(sorted(addons.items()))
    return [
        {"group": group, "addons": dict(assignments[group - 1::workers])}
        for group in range(1, workers + 1)
    ]


def postgres_plan(
    root: Path, shared: Selection, hosts: Selection, suites: dict[Path, str],
    addon_readers: dict[str, list[str]] | None = None,
) -> tuple[list[str], int, list[dict]]:
    """Keep manifest node IDs intact and assign standalone contracts to their pytest owner."""
    from scripts.postgres_selection import GROUPS, entries, groups, kept

    shared_entries = []
    addon_entries: dict[str, list[str]] = {}
    for entry in entries(root / ".github/postgres-selection.txt"):
        path = Path(entry.partition("::")[0])
        owner = addon_at(path, suites)
        if owner is None:
            shared_entries.append(entry)
        else:
            directory, addon = owner
            relative = entry.removeprefix(f"{directory.as_posix()}/")
            if addon in hosts.paths or kept([relative], (addon_readers or {}).get(addon, [])):
                addon_entries.setdefault(addon, []).append(relative)
    selected = shared_entries if shared.mode == "full" else kept(shared_entries, shared.paths)
    durations = json.loads((root / ".test_durations_postgres").read_text())
    splits = len(groups(shared_entries, selected, durations)) if durations else int(bool(selected))
    return selected, splits, shard_matrix(splits, addon_entries, GROUPS)


def framework_testpaths(root: Path) -> list[str]:
    config = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    return config["testpaths"]


def validate_framework_suites(root: Path, suites: dict[Path, str]) -> None:
    """An addon test directory must have a native host or be covered by shared pytest."""
    undeclared = [
        path.relative_to(root) for path in sorted(root.glob("src/angee/*/tests"))
        if path.is_dir() and path.parent.relative_to(root) not in suites
    ]
    if undeclared:
        shared = tuple(map(Path, framework_testpaths(root)))
        missing = [directory for directory in undeclared if not any(directory.is_relative_to(path) for path in shared)]
        if missing:
            locations = ", ".join(path.as_posix() for path in missing)
            raise ValueError(f"test suite requires native addon ownership or shared pytest testpaths: {locations}")


def selection_plan(
    root: Path, base: str | None, head: str | None, *, framework: bool,
    apps: Sequence[str], extra: Sequence[str], donor: Path | None, pytest_args: Sequence[str],
) -> tuple[dict[str, Selection], dict]:
    plan = inputs(root, base, head, apps=apps, extra=extra, donor=donor)
    if framework and (plan.fallback or not all(map(metadata_input, plan.changes))):
        validate_framework_suites(root, plan.suites)
    packages, stack = web_plan(
        root, plan.changes, plan.graph, plan.suites, base=base, fallback=plan.comparison_fallback,
        additions=plan.additions, graph_fallback=plan.graph_fallback, framework=framework,
    )
    if not plan.additions and WORKSPACE_INPUTS.intersection(plan.python):
        stack = Selection("full", "unverified Python workspace change", stack.paths)
    if stack.mode == "full" and base:
        new_roots = {
            name for directory, name in plan.graph.owners.items()
            if directory / "pyproject.toml" in plan.changes and absent_at(root, base, directory)
        }
        stack = Selection("full", stack.reason, tuple(sorted(new_roots | set(stack.paths))))
    stack = with_runtime_providers(stack, plan.graph)
    configs = suite_runner_inputs(plan.suites)
    changed = any(path not in configs and selectable(path, plan.graph) for path in plan.python)
    tests = {}
    shared_tests = []
    shared_apps = None
    excluded = False
    if framework and not plan.fallback and (changed or plan.additions):
        args = shared_pytest_args(root, pytest_args, plan.suites)
        tests, shared_tests, shared_apps, excluded = collected(root, args)
    web_inputs = [
        path for path in plan.python
        if framework and addon_web_input(path, plan.graph.owners)
    ]
    shared, hosts = select(
        root, [path for path in plan.python if path not in web_inputs], tuple(tests), plan.graph,
        fallback=plan.fallback, isolated=plan.suites, legacy=True, shared_tests=shared_tests,
        shared_apps=shared_apps, added_apps=tuple(plan.additions.values()), preflight=not framework,
    )
    shared_readers, addon_readers = web_reader_paths(root, web_inputs, tuple(tests), plan.suites, plan.graph.owners)
    if shared.mode != "full" and shared_readers:
        shared = Selection.reached([*shared.paths, *(path.as_posix() for path in shared_readers)])
    sqlite_addons = {**addon_readers, **{addon: [] for addon in hosts.paths}}
    if excluded:
        shared = Selection("empty", EMPTY_SHARED)
    splits = 0
    host_limit = CONSUMER_HOST_LIMIT
    if framework:
        from scripts.postgres_selection import GROUPS
        from scripts.postgres_selection import groups as duration_groups

        host_limit = GROUPS

        if shared.mode == "full":
            roots = shared_targets(root, framework_testpaths(root), [root / path for path in plan.suites])
            shared = Selection("full", shared.reason, tuple(roots))
            splits = GROUPS
        elif shared.mode == "selected":
            durations = json.loads((root / ".test_durations").read_text())
            paths = [path.as_posix() for path in tests]
            splits = len(duration_groups(paths, shared.paths, durations)) if durations else 1
    substantive = {path for path in plan.changes if not metadata_input(path)}
    codegen_only = (
        framework and not plan.comparison_fallback and bool(substantive) and substantive <= WEB_CODEGEN_INPUTS
    )
    dispatch = {
        "sqlite": {"splits": splits, "matrix": shard_matrix(splits, sqlite_addons, host_limit)},
        "fragment_tests": not codegen_only,
    }
    if framework:
        pg_tests, pg_splits, pg_matrix = postgres_plan(root, shared, hosts, plan.suites, addon_readers)
        dispatch["postgres"] = {"tests": pg_tests, "splits": pg_splits, "matrix": pg_matrix}
    else:
        # Collection remains deferred until the generated PostgreSQL host is ready.
        files = explicit_shared_files(root, pytest_args, plan.suites) if shared.mode != "empty" else []
        if files == [] and shared.mode != "empty":
            shared = Selection("empty", EMPTY_SHARED)
        dispatch["consumer_splits"] = CONSUMER_HOST_LIMIT if files is None else min(
            CONSUMER_HOST_LIMIT, len({(root / path).resolve() for path in files}),
        )
    return {
        "shared": shared,
        "hosts": Selection.reached(sqlite_addons) if addon_readers and hosts.mode != "full" else hosts,
        "packages": packages, "stack": stack,
        "quality": quality_plan(
            plan.changes, plan.comparison_fallback, plan.suites, framework=framework, owners=plan.graph.owners,
        ),
    }, dispatch


def main(argv: Sequence[str]) -> int:
    if argv[:1] == ["_collect"]:
        sys.path.insert(0, str(Path.cwd()))
        probe = Collection()
        with redirect_stdout(sys.stderr):
            if argv[1] == "django":
                import django

                django.setup()
            status, excluded = run_pytest(["--collect-only", *argv[2:]], [probe])
        if status in {pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED}:
            print(json.dumps({
                "files": probe.files, "shared_paths": sorted(probe.shared_paths), "apps": sorted(probe.apps),
                "excluded": excluded,
            }))
        return status
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=("framework", "plan", "pytest"))
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--app", action="append", default=[])
    parser.add_argument("--extra", action="append", default=[])
    parser.add_argument("--donor", type=Path)
    options, pytest_args = parser.parse_known_args(argv)
    pytest_args = pytest_args[1:] if pytest_args[:1] == ["--"] else pytest_args
    if options.command != "pytest":
        framework = options.command == "framework"
        root = options.root.resolve()
        sys.path.insert(0, str(root))
        plan, dispatch = selection_plan(
            root, options.base, options.head, framework=framework,
            apps=options.app, extra=options.extra, donor=options.donor, pytest_args=pytest_args,
        )
        data = {name: asdict(selection) for name, selection in plan.items()}
        print(json.dumps({**data, **dispatch}))
        return 0
    return run_selected(
        pytest_args,
        root=options.root, base=options.base, head=options.head, apps=options.app,
        extra=options.extra, donor=options.donor,
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
