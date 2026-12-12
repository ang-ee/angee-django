"""Changed-path selection composes native app dependencies with pytest's own paths."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import changed_path_selection
from scripts.changed_path_selection import (
    AppGraph,
    Selection,
    additive_addons,
    addon_graph,
    changed_paths,
    collected,
    isolated_suites,
    postgres_plan,
    select,
    selection_plan,
    web_plan,
    with_runtime_providers,
)
from scripts.postgres_selection import entries, groups, kept

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/changed_path_selection.py"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.test", *args], cwd=root, text=True,
    ).strip()


def commit(root: Path) -> str:
    git(root, "add", ".")
    git(root, "commit", "--no-gpg-sign", "-m", "inputs")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def framework():
    graph = addon_graph(ROOT, ())
    paths, shared, _, _ = collected(ROOT, ())
    return graph, tuple(paths), shared


@pytest.mark.parametrize(("changes", "expected_hosts"), [
    (["src/angee/uom/tests/test_uom.py"], ("angee.uom",)),
    (["docs/checks.md"], ()),
    ([], ()),
])
def test_changes_without_shared_inputs_exclude_shared_suites(framework, changes, expected_hosts) -> None:
    graph, paths, profiles = framework
    suites = isolated_suites(ROOT, graph.owners)
    assert suites[Path("src/angee/uom")] == "angee.uom"
    shared, hosts = select(
        ROOT, list(map(Path, changes)), paths,
        graph, isolated=suites, legacy=True, shared_tests=profiles,
    )
    assert shared.mode == "empty"
    assert hosts.paths == expected_hosts
    postgres = entries()
    chosen = kept(postgres, shared.paths)
    assert chosen == []
    assert groups(postgres, chosen, {}) == []


@pytest.mark.parametrize("entrypoint", ["manage.py", "settings.py"])
def test_legacy_template_readers_and_profile_references_survive(framework, entrypoint) -> None:
    graph, paths, profiles = framework
    template = Path("templates/projects/web/template") / f"{entrypoint}.jinja"
    shared, _ = select(ROOT, [template], paths, graph, legacy=True, shared_tests=profiles)
    assert {
        "tests/test_stack_templates.py", "tests/test_addon_templates.py", "tests/test_host_build.py",
    } <= set(shared.paths)
    assert "tests/test_composed_examples.py" not in kept(entries(), shared.paths)
    profile = Path("tests/native_intake_capture.py")
    shared, _ = select(ROOT, [profile], paths, graph, legacy=True, shared_tests=profiles)
    assert "tests/test_composed_intake.py" in shared.paths


def test_addon_frontend_edit_reaches_its_python_reader() -> None:
    graph = addon_graph(ROOT, ())
    suites = isolated_suites(ROOT, graph.owners)
    action = Path("src/angee/messaging_integrate_imap/web/src/ImportImapSampleAction.tsx")
    reader = Path("tests/test_messaging_imap.py")
    shared_tests = [Path("tests/test_composed_examples.py")]
    if (ROOT / reader).is_file():
        shared_tests.append(reader)
    shared, hosts = changed_path_selection.web_reader_paths(ROOT, [action], shared_tests, suites, graph.owners)

    if reader in shared_tests:
        assert shared == {reader}
        assert hosts == {}
    else:
        assert shared == set()
        assert hosts == {"angee.messaging_integrate_imap": [reader.as_posix()]}


def test_calendar_change_reaches_global_composition_readers(framework) -> None:
    graph, paths, profiles = framework
    change = Path("src/angee/calendar/models.py")
    shared, _ = select(ROOT, [change], paths, graph, legacy=True, shared_tests=profiles)
    assert "tests/test_registry_contracts.py" in shared.paths
    assert "tests/test_composed_examples.py" not in shared.paths


@pytest.mark.parametrize(("change", "mode"), [
    ("examples/src/example/notes/schema.py", "selected"),
    ("src/angee/storage/permissions.zed", "full"),
    ("tests/native_graphql_document_budgets.py", "selected"),
    ("examples/src/example/notes/tests/test_workflow_steps.py", "selected"),
])
def test_postgres_examples_profile_runs_for_its_inputs(framework, change: str, mode: str) -> None:
    graph, paths, profiles = framework
    shared, _ = select(ROOT, [Path(change)], paths, graph, legacy=True, shared_tests=profiles)
    assert shared.mode == mode
    postgres = entries()
    chosen = postgres if shared.mode == "full" else kept(postgres, shared.paths)
    assert "tests/test_composed_examples.py" in chosen


@pytest.mark.parametrize("path", [
    "uv.lock", ".python-version", "tests/conftest.py",
    "src/angee/storage/permissions.zed", "src/angee/projects/removed_module.py",
    "src/angee/checklists/testing/models.py", ".agents/tools/owner-map-guard.py",
])
def test_legacy_fallback_preserves_shared_inputs(framework, path: str) -> None:
    graph, paths, profiles = framework
    shared, _ = select(ROOT, [Path(path)], paths, graph, legacy=True, shared_tests=profiles)
    assert shared.mode == "full"
    assert shared.reason


@pytest.fixture()
def addon_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An isolated import graph with a prerequisite, leaf, consumer, and extra test-only importer."""
    owners = {}
    files = {}
    for name in ("base", "leaf", "consumer", "mixed"):
        folder = Path("fixture_addons") / name
        owners[folder] = f"fixture_addons.{name}"
        files[folder / "__init__.py"] = ""
        files[folder / "models.py"] = ""
        files[folder / "pytest.ini"] = "[pytest]\ntestpaths = tests\n"
        files[folder / "tests" / "__init__.py"] = ""
        files[folder / "tests" / "test_contract.py"] = "def test_contract(): pass\n"
    files[Path("fixture_addons/__init__.py")] = ""
    files[Path("fixture_addons/leaf/testing.py")] = "VALUE = 1\n"
    files[Path("fixture_addons/mixed/tests/test_contract.py")] = (
        "from fixture_addons.leaf.testing import VALUE\n\ndef test_contract(): assert VALUE == 1\n"
    )
    files[Path("tests/__init__.py")] = ""
    files[Path("tests/test_registry.py")] = (
        "def test_contract():\n    return apps.get_model('leaf_label', 'Record')\n"
    )
    files[Path("tests/test_profile.py")] = "def test_contract(): pass\n"
    for path, content in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    monkeypatch.syspath_prepend(str(tmp_path))
    graph = AppGraph(
        owners, {"fixture_addons.leaf": ["fixture_addons.base"], "fixture_addons.consumer": ["fixture_addons.leaf"]},
        {"leaf_label": "fixture_addons.leaf"},
    )
    paths = [path for path in files if path.name.startswith("test_")]
    try:
        yield tmp_path, graph, paths
    finally:
        # Django's AppConfig loader imports fixture modules. Grimp resolves through
        # that cache, so do not leave a previous temporary checkout's package loaded.
        for name in tuple(sys.modules):
            if name == "fixture_addons" or name.startswith("fixture_addons."):
                del sys.modules[name]


def test_selects_changed_leaf_and_reverse_consumers_without_its_prerequisite(addon_repo) -> None:
    root, graph, paths = addon_repo
    profile = Path("tests/test_profile.py")
    shared, _ = select(
        root, [Path("fixture_addons/leaf/models.py")], paths, graph, shared_tests=[profile],
    )
    assert shared.mode == "selected"
    assert {
        "fixture_addons/leaf/tests/test_contract.py", "fixture_addons/consumer/tests/test_contract.py",
        "tests/test_registry.py", profile.as_posix(),
    } <= set(shared.paths)
    assert "fixture_addons/base/tests/test_contract.py" not in shared.paths


def test_test_helper_reaches_mixed_importer_without_a_runtime_edge(addon_repo) -> None:
    root, graph, paths = addon_repo
    shared, _ = select(root, [Path("fixture_addons/leaf/testing.py")], paths, graph)
    assert "fixture_addons/mixed/tests/test_contract.py" in shared.paths
    assert "fixture_addons/base/tests/test_contract.py" not in shared.paths


def test_active_addon_python_does_not_reach_unrelated_root_fixtures(addon_repo) -> None:
    root, graph, paths = addon_repo
    (root / "conftest.py").write_text("from fixture_addons.leaf import testing\n")
    addon = Path("fixture_addons/leaf")
    (root / addon / "apps.py").touch()
    for change in (addon / "apps.py", addon / "models.py"):
        shared, hosts = select(
            root, [change], paths, graph, isolated=graph.owners, legacy=True,
            shared_apps=frozenset({"fixture_addons.leaf"}),
        )
        assert shared.mode == "selected"
        assert "tests/test_registry.py" in shared.paths
        assert "tests/test_profile.py" not in shared.paths
        assert "fixture_addons.base" not in hosts.paths
        assert {"fixture_addons.leaf", "fixture_addons.consumer"} <= set(hosts.paths)


def test_changed_support_reaches_only_native_fixture_consumers(addon_repo) -> None:
    root, graph, paths = addon_repo
    leaf = Path("fixture_addons/leaf")
    consumer = Path("fixture_addons/consumer")
    support = leaf / "testing.py"
    (root / consumer / "pytest.ini").write_text(
        "[pytest]\ntestpaths = tests\naddopts = -p fixture_addons.leaf.testing\n",
    )
    shared_paths = [path for path in paths if path.parts[0] == "tests"]
    shared, hosts = select(root, [support], shared_paths, graph, isolated=graph.owners, legacy=True)

    assert shared.mode == "empty"
    assert hosts.paths == ("fixture_addons.consumer", "fixture_addons.leaf", "fixture_addons.mixed")

    (root / "conftest.py").write_text("from fixture_addons.leaf import testing\n")
    shared, _ = select(root, [support], shared_paths, graph, isolated=graph.owners, legacy=True)
    assert shared.mode == "full"


def test_owned_resource_and_inactive_permissions_select_actual_readers(addon_repo) -> None:
    root, graph, paths = addon_repo
    owner = Path("fixture_addons/leaf")
    for change in (owner / "resources/demo/010_record.yaml", owner / "permissions.extends.zed"):
        shared, _ = select(root, [change], paths, graph, shared_apps=frozenset())
        assert shared.mode == "selected"
        assert "tests/test_registry.py" in shared.paths
        assert "fixture_addons/base/tests/test_contract.py" not in shared.paths
    shared, _ = select(
        root, [owner / "permissions.extends.zed"], paths, graph, shared_apps=frozenset({"fixture_addons.leaf"}),
    )
    assert shared.mode == "full"


@pytest.mark.parametrize("scope", ["recursive", "explicit", "all excluded", "selected all excluded", "xdist"])
def test_shared_execution_excludes_standalone_before_initial_conftests(tmp_path, scope) -> None:
    source = tmp_path / "src/arp"
    standalone = source / "test_standalone"
    standalone.mkdir(parents=True)
    (standalone / "conftest.py").write_text("raise AssertionError('standalone conftest imported')\n")
    (standalone / "test_poison.py").write_text("raise AssertionError('standalone tests imported')\n")
    config = standalone / "pytest.ini"
    config.write_text("[pytest]\ntestpaths = .\n")
    legacy = source / "test_legacy.py"
    legacy.write_text("def test_shared(): pass\n")
    targets = [str(source)] if scope in {"recursive", "xdist"} else [str(standalone)]
    if scope == "explicit":
        targets.append(str(legacy))
    workers = ["-n", "2"] if scope == "xdist" else []
    launcher = """
import sys
from pathlib import Path

sys.path.insert(0, sys.argv.pop(1))
from changed_path_selection import AppGraph, Inputs, run_selected
import changed_path_selection

root = Path.cwd()
suites = {Path("src/arp/test_standalone"): "arp.test_standalone"}
fallback = sys.argv.pop(1)
changed_path_selection.inputs = lambda *args, **kwargs: Inputs(
    [], [], AppGraph(suites, {}, {}), suites, {}, fallback, "",
)
raise SystemExit(run_selected(sys.argv[1:], root=root, base=None, head=None))
"""
    result = subprocess.run([
        sys.executable, "-c", launcher, str(SCRIPT.parent),
        "" if scope == "selected all excluded" else "no comparison",
        "-c", str(config), "--rootdir", str(tmp_path), "--confcutdir", str(tmp_path),
        "--deselect", str(standalone / "test_poison.py"),
        "-p", "no:django", "-p", "no:randomly", "-q", *workers, *targets,
    ], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    expected = "empty" if scope.endswith("excluded") else "full"
    assert json.loads(result.stdout.splitlines()[0])["mode"] == expected
    assert ("1 passed" in result.stdout) == (expected == "full")


def test_isolated_test_helper_can_reach_a_legacy_consumer_before_collection(addon_repo) -> None:
    root, graph, _ = addon_repo
    test = Path("fixture_addons/leaf/tests/test_contract.py")
    (root / "fixture_addons/mixed/pytest.ini").unlink()
    suites = isolated_suites(root, graph.owners)
    shared, _ = select(root, [test], [], graph, isolated=suites, preflight=True)
    assert shared.mode == "empty"
    (root / "fixture_addons/mixed/tests/test_contract.py").write_text(
        "from fixture_addons.leaf.tests import test_contract\n"
    )
    shared, hosts = select(root, [test], [], graph, isolated=suites, preflight=True)
    assert shared.mode == "selected"
    assert hosts.paths == ("fixture_addons.leaf",)


def test_companion_reaches_test_host_without_selecting_forward_prerequisites(addon_repo) -> None:
    root, graph, paths = addon_repo
    isolated = isolated_suites(root, graph.owners)
    config = root / "fixture_addons/base/pytest.ini"
    config.write_text(config.read_text() + "angee_test_apps = fixture_addons.leaf\n")
    _, hosts = select(
        root, [Path("fixture_addons/leaf/models.py")], paths, graph, isolated=isolated,
    )
    assert hosts.paths == tuple(sorted(isolated.values()))
    _, hosts = select(
        root, [Path("fixture_addons/base/tests/test_contract.py")], paths, graph, isolated=isolated,
    )
    assert hosts.paths == ("fixture_addons.base",)

    leaf_test = Path("fixture_addons/leaf/tests/test_contract.py")
    _, hosts = select(root, [leaf_test], paths, graph, isolated=isolated)
    assert hosts.paths == ("fixture_addons.leaf",)

    (root / "fixture_addons/base/tests/test_contract.py").write_text(
        "from fixture_addons.leaf.tests import test_contract\n"
    )
    _, hosts = select(root, [leaf_test], paths, graph, isolated=isolated)
    assert hosts.paths == ("fixture_addons.base", "fixture_addons.leaf")


@pytest.mark.parametrize("suffix", ["", ".tests"])
def test_declared_companion_config_reaches_python_and_permission_changes(addon_repo, suffix: str) -> None:
    root, graph, paths = addon_repo
    (root / "fixture_addons/mixed/tests/test_contract.py").write_text("def test_contract(): pass\n")
    name = f"fixture_addons.leaf{suffix}.chatter"
    companion = Path(*name.split("."))
    (root / companion).mkdir()
    (root / companion / "__init__.py").touch()
    config = companion / "apps.py"
    permissions = companion / "permissions.extends.zed"
    (root / config).write_text(
        "from django.apps import AppConfig\n"
        "class ChatterConfig(AppConfig):\n"
        f"    name = {name!r}\n"
    )
    (root / permissions).touch()
    suites = isolated_suites(root, graph.owners)
    suite_config = root / "fixture_addons/base/pytest.ini"
    original = suite_config.read_text()
    for entry in (name, f"{name}.apps.ChatterConfig"):
        suite_config.write_text(original + f"angee_test_apps = {entry}\n")
        for change in (permissions, config):
            _, hosts = select(root, [change], paths, graph, isolated=suites)
            assert hosts.mode == "selected"
            assert "fixture_addons.base" in hosts.paths
            assert "fixture_addons.mixed" not in hosts.paths

    suite_config.write_text(original + "angee_test_apps = fixture_addons.missing\n")
    _, hosts = select(root, [permissions], paths, graph, isolated=suites)
    assert hosts.mode == "full"
    assert hosts.reason == "standalone test declarations unavailable"


@pytest.mark.parametrize("config", ["pytest.ini", "conftest.py"])
def test_standalone_runner_configuration_selects_only_its_host(addon_repo, config) -> None:
    root, graph, paths = addon_repo
    addon = Path("fixture_addons/leaf")
    changed = [addon / config]
    suites = isolated_suites(root, graph.owners)

    shared, hosts = select(root, changed, paths, graph, isolated=suites, legacy=True)
    assert shared.mode == "empty"
    assert hosts.paths == ("fixture_addons.leaf",)
    packages, stack = web_plan(
        root, changed, graph, suites,
        base=None, fallback="", additions={}, graph_fallback="", framework=True,
    )
    assert packages.mode == stack.mode == "empty"


def test_companion_root_change_does_not_collect_unrelated_shared_tests(addon_repo, monkeypatch) -> None:
    root, graph, _ = addon_repo
    git(root, "init")
    (root / ".github").mkdir()
    (root / ".github/postgres-selection.txt").touch()
    (root / ".test_durations_postgres").write_text("{}")
    base = commit(root)
    config = root / "fixture_addons/leaf/pytest.ini"
    config.write_text(config.read_text() + "angee_test_apps = fixture_addons.mixed\n")
    head = commit(root)

    def unexpected_collection(*args):
        pytest.fail("addon runner settings do not reach shared collection")

    monkeypatch.setattr(changed_path_selection, "installed_graph", lambda root, apps: (graph, ""))
    monkeypatch.setattr(changed_path_selection, "collected", unexpected_collection)
    plan, dispatch = selection_plan(root, base, head, framework=True, apps=(), extra=(), donor=None, pytest_args=())

    assert plan["hosts"].paths == ("fixture_addons.leaf",)
    assert plan["shared"].mode == plan["stack"].mode == "empty"
    assert plan["quality"].paths == ("source",)
    assert dispatch["sqlite"] == {"splits": 0, "matrix": [{"group": 1, "addons": {"fixture_addons.leaf": []}}]}


def test_standalone_assertion_edits_keep_lint_without_production_typing() -> None:
    addon = Path("src/angee/leaf")
    suites = {addon: "angee.leaf"}
    checks = changed_path_selection.quality_plan
    assertion = addon / "tests/test_contract.py"

    assert checks([assertion], "", suites, framework=True).paths == ("lint", "source")
    for change in (addon / "models.py", addon / "tests/conftest.py", Path("unowned.py")):
        assert checks([assertion, change], "", suites, framework=True).paths == ("lint", "python", "source")
    assert checks([assertion], "unavailable base", suites, framework=True).paths == ("lint", "python", "source")


def test_framework_requires_native_or_shared_suite_enrollment(tmp_path, monkeypatch) -> None:
    library = Path("src/angee/leaf")
    suite = tmp_path / library / "tests"
    suite.mkdir(parents=True)
    (suite / "test_contract.py").write_text("def test_contract(): pass\n")
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.pytest.ini_options]\ntestpaths = ["tests", "src/angee/leaf/tests"]\n')
    changed_path_selection.validate_framework_suites(tmp_path, {})

    config.write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    (suite.parent / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    monkeypatch.setattr(
        changed_path_selection, "installed_graph", lambda root, apps: (AppGraph({}, {}, {}), ""),
    )
    with pytest.raises(ValueError, match="native addon ownership or shared pytest testpaths: src/angee/leaf/tests"):
        selection_plan(tmp_path, None, None, framework=True, apps=(), extra=(), donor=None, pytest_args=())

    native = isolated_suites(tmp_path, {library: "angee.leaf"})
    changed_path_selection.validate_framework_suites(tmp_path, native)
    (suite.parent / "pytest.ini").unlink()
    with pytest.raises(ValueError, match="src/angee/leaf/tests"):
        changed_path_selection.validate_framework_suites(tmp_path, isolated_suites(tmp_path, {library: "angee.leaf"}))


def test_framework_preserves_native_suite_fallback_when_discovery_fails(tmp_path, monkeypatch) -> None:
    addon = tmp_path / "src/angee/leaf"
    (addon / "tests").mkdir(parents=True)
    (addon / "tests/test_contract.py").touch()
    (addon / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_shared.py").touch()
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/postgres-selection.txt").touch()
    (tmp_path / ".test_durations_postgres").write_text("{}")
    git(tmp_path, "init")
    base = commit(tmp_path)
    (addon / "models.py").touch()
    head = commit(tmp_path)
    reason = "native app graph unavailable: discovery failed"
    monkeypatch.setattr(
        changed_path_selection, "installed_graph", lambda root, apps: (AppGraph({}, {}, {}), reason),
    )

    plan, dispatch = selection_plan(tmp_path, base, head, framework=True, apps=(), extra=(), donor=None, pytest_args=())

    assert plan["shared"] == Selection("full", reason, ("tests",))
    assert plan["hosts"] == Selection("full", reason, ("angee.leaf",))
    assert dispatch["sqlite"]["matrix"][0]["addons"] == {"angee.leaf": []}


@pytest.mark.parametrize("path", ["pytest.ini", "tests/settings.py", "settings.yaml"])
def test_shared_runner_settings_keep_global_coverage(addon_repo, path) -> None:
    root, graph, paths = addon_repo
    shared, hosts = select(root, [Path(path)], paths, graph, isolated=isolated_suites(root, graph.owners))
    assert shared.mode == hosts.mode == "full"


def test_package_edit_reaches_native_reverse_fragments(tmp_path, monkeypatch) -> None:
    library = Path("packages/library")
    consumer = Path("src/angee/consumer")
    web = consumer / "web"
    monkeypatch.setattr(changed_path_selection, "pnpm_projects", lambda root, projects=(): {library, web})
    graph = AppGraph({consumer: "angee.consumer"}, {}, {})
    packages, stack = web_plan(
        tmp_path, [library / "src/index.ts"], graph, {},
        base=None, fallback="", additions={}, graph_fallback="",
    )
    assert packages.paths == (library.as_posix(),)
    assert stack.paths == ("angee.consumer",)


@pytest.mark.parametrize("package_edit", [False, True])
def test_new_resource_owner_reaches_composed_validation(addon_repo, monkeypatch, package_edit) -> None:
    root, graph, _ = addon_repo
    directory = Path("fixture_addons/leaf")
    addon = graph.owners[directory]
    monkeypatch.setattr(
        "angee.base.addons.addon_facts", lambda name, capability, index: {"demo": []} if name == addon else {},
    )
    package = Path("packages/library")
    monkeypatch.setattr(changed_path_selection, "pnpm_projects", lambda root, projects=(): {package})
    changes = [directory / "resources/demo/010_record.yaml"]
    if package_edit:
        changes.append(package / "src/index.ts")
    packages, stack = web_plan(
        root, changes, graph, {},
        base=None, fallback="", additions={directory: addon}, graph_fallback="",
    )
    assert packages.mode == ("selected" if package_edit else "empty")
    assert stack.mode == ("full" if package_edit else "selected")
    assert stack.paths == (addon,)


def test_selected_stack_composes_the_scheduler_its_workflows_need() -> None:
    graph = AppGraph(
        {Path("src/angee/integrate"): "angee.integrate"},
        {
            "angee.workflows": [],
            "angee.workflows_celery": ["angee.workflows"],
            "angee.workflows_integrate": ["angee.workflows", "angee.integrate"],
            "angee.integrate": [],
        },
        {},
    )
    reached = Selection(
        "selected", "changed inputs reach these tests", ("angee.integrate", "angee.workflows_integrate"),
    )
    assert with_runtime_providers(reached, graph).paths == (
        "angee.integrate", "angee.workflows_celery", "angee.workflows_integrate",
    )
    # A stack that composes no workflows needs no scheduler.
    plain = Selection("selected", "changed inputs reach these tests", ("angee.integrate",))
    assert with_runtime_providers(plain, graph) == plain
    # A full stack keeps its profile's addons, and an unknown provider is never invented.
    full = Selection("full", "shared input", ("angee.workflows_integrate",))
    assert with_runtime_providers(full, graph) == full
    without_celery = AppGraph({}, {"angee.workflows": [], "angee.workflows_integrate": ["angee.workflows"]}, {})
    lone = Selection("selected", "changed inputs reach these tests", ("angee.workflows_integrate",))
    assert with_runtime_providers(lone, without_celery) == lone


def test_full_stack_keeps_known_new_addons_without_inventing_manual_roots(tmp_path, monkeypatch) -> None:
    git(tmp_path, "init")
    removed = tmp_path / "removed.py"
    removed.touch()
    base = commit(tmp_path)
    removed.unlink()
    new = Path("src/arp/new")
    (tmp_path / new).mkdir(parents=True)
    (tmp_path / new / "pyproject.toml").touch()
    head = commit(tmp_path)
    graph = AppGraph({new: "arp.new", Path("src/arp/optional"): "arp.optional"}, {}, {})
    monkeypatch.setattr(changed_path_selection, "installed_graph", lambda root, apps: (graph, ""))
    for baseline, expected in ((base, ("arp.new",)), (None, ())):
        plan, _ = selection_plan(
            tmp_path, baseline, head, framework=False, apps=(), extra=(), donor=None, pytest_args=(),
        )
        assert plan["stack"].mode == "full"
        assert plan["stack"].paths == expected


@pytest.mark.parametrize("existing_drift", [False, True])
def test_additive_rendered_lock_reaches_only_new_stack_project(tmp_path, existing_drift) -> None:
    git(tmp_path, "init")
    lock = Path(".github/ci/pnpm-lock.yaml")
    (tmp_path / lock).parent.mkdir(parents=True)
    (tmp_path / lock).write_text("importers:\n  .: {}\n")
    base = commit(tmp_path)
    addon = Path("src/arp/new")
    web = addon / "web"
    (tmp_path / web).mkdir(parents=True)
    project = web / "package.json"
    (tmp_path / project).write_text("{}\n")
    existing = "{ changed: true }" if existing_drift else "{}"
    importer = Path("workspaces/src") / tmp_path.name / web
    (tmp_path / lock).write_text(f"importers:\n  .: {existing}\n  {importer.as_posix()}: {{}}\n")
    additions = {addon: "arp.new"}
    packages, stack = web_plan(
        tmp_path, [lock, project], AppGraph(additions, {}, {}), additions,
        base=base, fallback="", additions=additions, graph_fallback="",
    )
    assert packages.mode == "empty"
    assert stack.mode == ("full" if existing_drift else "selected")
    assert stack.paths == (() if existing_drift else ("arp.new",))


@pytest.mark.parametrize("delta", ["local", "plugin", "prior changed", "unattributed", "script collision"])
def test_additive_workspace_requires_native_attribution(tmp_path, monkeypatch, delta) -> None:
    git(tmp_path, "init")
    manifest = tmp_path / "pyproject.toml"
    definition = """
[project]
dependencies = {requirements}
[tool.uv.sources]
{sources}
[tool.uv.workspace]
members = {members}
"""
    manifest.write_text(definition.format(requirements="[]", sources="", members="[]"))
    base = commit(tmp_path)
    owner = Path("src/demo/new")
    (tmp_path / owner / "tests").mkdir(parents=True)
    (tmp_path / owner / "tests/__init__.py").touch()
    (tmp_path / owner / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    (tmp_path / owner / "pyproject.toml").touch()
    manifest.write_text(definition.format(
        requirements='["demo-new==1"]', sources="demo-new = { workspace = true }", members='["src/demo/new"]',
    ))
    commit(tmp_path)
    distribution = SimpleNamespace(
        name="demo-new", version="1", entry_points=SimpleNamespace(
            select=lambda group: [SimpleNamespace(name="pytest")]
            if delta == "script collision" and group == "console_scripts" else [],
        ),
    )
    monkeypatch.setattr("django_compose.components.installed_components", lambda group: SimpleNamespace(
        providers={"demo.new": "demo-new"}, distributions={"demo-new": distribution},
    ))
    packages = [{"name": "prior", "version": "1"}]
    new = {"name": "demo-new", "directory": {"path": owner.as_posix(), "editable": True}}
    plugin = {"name": "new-plugin"}

    def export(root, extra, *, prune=()):
        if root != tmp_path:
            return {"packages": packages.copy()}
        if prune:
            assert prune == ("demo-new",)
            return {"packages": [*packages, plugin] if delta == "unattributed" else packages.copy()}
        prior = [{"name": "prior", "version": "2"}] if delta == "prior changed" else packages
        return {"packages": [*prior, new, *([plugin] if delta == "plugin" else [])]}

    monkeypatch.setattr(changed_path_selection, "uv_export", export)
    monkeypatch.setattr(changed_path_selection.metadata, "distribution", lambda name: SimpleNamespace(
        entry_points=SimpleNamespace(select=lambda group: (True,) if group == "pytest11" else ()), files=(),
    ))
    suites = {owner: "demo.new"}
    graph = AppGraph(suites, {}, {})
    result = additive_addons(
        tmp_path, base, [Path("pyproject.toml"), owner / "pyproject.toml"], graph, suites,
        apps=(), extra=(), donor=None,
    )
    assert result == (suites if delta == "local" else {})


def test_migration_template_namespace_does_not_break_the_native_module_graph(addon_repo) -> None:
    root, graph, paths = addon_repo
    migration = Path("fixture_addons/leaf/compose_migrations/preflight.py")
    (root / migration.parent).mkdir()
    (root / migration).touch()
    source = Path("fixture_addons/leaf/models.py")
    shared, _ = select(root, [source], paths, graph)
    assert shared.mode == "selected"
    shared, _ = select(root, [migration], paths, graph)
    assert shared.mode == "full"


def test_custom_native_layout_broadens_host_selection(addon_repo) -> None:
    root, graph, paths = addon_repo
    (root / "fixture_addons/consumer/pytest.ini").write_text("[pytest]\ntestpaths = checks\n")
    shared, hosts = select(
        root, [Path("fixture_addons/leaf/tests/test_contract.py")], paths, graph, isolated=graph.owners,
    )
    assert shared.paths == ("fixture_addons/leaf/tests/test_contract.py",)
    assert hosts.mode == "full"
    assert hosts.reason == "custom isolated test layout"


@pytest.mark.parametrize("conftest", ["conftest.py", "tests/conftest.py", "tests/nested/conftest.py"])
def test_declared_isolated_plugin_reaches_its_host_without_a_runtime_edge(addon_repo, conftest: str) -> None:
    root, graph, paths = addon_repo
    fixtures = Path("fixture_addons/leaf/host_fixtures.py")
    (root / fixtures).write_text("import pytest\n")
    (root / "fixture_addons/mixed/tests/test_contract.py").write_text("def test_contract(): pass\n")
    plugin = root / "fixture_addons/mixed" / conftest
    plugin.parent.mkdir(parents=True, exist_ok=True)
    plugin.write_text("pytest_plugins = ('fixture_addons.leaf.host_fixtures',)\n")
    _, hosts = select(root, [fixtures], paths, graph, isolated=graph.owners)
    assert "fixture_addons.mixed" in hosts.paths
    assert "fixture_addons.base" not in hosts.paths

    source = Path("fixture_addons/leaf/models.py")
    _, hosts = select(root, [source], paths, graph, isolated=graph.owners)
    assert "fixture_addons.mixed" not in hosts.paths


@pytest.mark.parametrize("path", ["src/angee/base/testing/host.py", "src/angee/base/testing/fixtures.py"])
def test_universal_native_runner_inputs_reach_every_suite(addon_repo, path: str) -> None:
    root, graph, paths = addon_repo
    shared, hosts = select(root, [Path(path)], paths, graph, isolated=graph.owners)
    assert shared.mode == hosts.mode == "full"
    assert set(hosts.paths) == set(graph.owners.values())


def test_helper_imported_by_the_native_runner_reaches_every_suite(addon_repo, monkeypatch) -> None:
    root, graph, paths = addon_repo
    leaf = Path("fixture_addons/leaf")
    plugin = Path("fixture_addons/base/testing.py")
    (root / plugin).write_text("from fixture_addons.leaf.testing import VALUE\n")
    monkeypatch.setattr(changed_path_selection, "NATIVE_RUNNER_INPUTS", {plugin})

    _, hosts = select(root, [leaf / "testing.py"], paths, graph, isolated=graph.owners)

    assert hosts.mode == "full"
    assert hosts.reason == "a changed input reaches the native test runner"
    assert set(hosts.paths) == set(graph.owners.values())


@pytest.mark.parametrize("name", ["permissions.extends.zed", "sample.edi.xml", "invoice.pdf", "documents.console.ts"])
def test_non_python_addon_inputs_broaden_the_shared_host(addon_repo, name: str) -> None:
    root, graph, paths = addon_repo
    shared, hosts = select(
        root, [Path("fixture_addons/leaf") / name], paths, graph, isolated=graph.owners,
    )
    assert shared.mode == "full"
    assert hosts.paths == ("fixture_addons.consumer", "fixture_addons.leaf", "fixture_addons.mixed")


def test_explicit_shared_reader_runs_for_frontend_changes_but_prose_is_empty(addon_repo) -> None:
    root, graph, paths = addon_repo
    profile = Path("tests/test_profile.py")
    shared, _ = select(root, [Path("web/widget.tsx")], paths, graph, shared_tests=[profile])
    assert shared.paths == (profile.as_posix(),)
    shared, hosts = select(root, [Path("docs/checks.md")], paths, graph, shared_tests=[profile])
    assert shared.mode == hosts.mode == "empty"


def test_exact_diff_handles_missing_baselines_and_deletions(tmp_path: Path) -> None:
    git(tmp_path, "init")
    module = tmp_path / "test_demo.py"
    module.write_text("def test_demo(): pass\n")
    base = commit(tmp_path)
    module.write_text("def test_demo(): assert True\n")
    head = commit(tmp_path)
    assert changed_paths(tmp_path, base, head) == ([Path(module.name)], "")
    assert "base" in changed_paths(tmp_path, "1" * 40, head)[1]
    assert "head" in changed_paths(tmp_path, base, base)[1]
    module.unlink()
    assert "removed" in changed_paths(tmp_path, base, commit(tmp_path))[1]


@pytest.mark.parametrize("metadata", [
    ".agents/agents/react-reviewer.toml", "templates/stacks/_shared/AGENTS.md.jinja", "docs/obsolete.md",
])
def test_removing_metadata_keeps_only_static_contracts(tmp_path, monkeypatch, metadata) -> None:
    git(tmp_path, "init")
    old = tmp_path / metadata
    old.parent.mkdir(parents=True)
    old.write_text("instructions")
    base = commit(tmp_path)
    old.unlink()
    head = commit(tmp_path)

    def unexpected_graph(*args):
        pytest.fail("metadata-only selection must not inspect the application graph")

    monkeypatch.setattr(changed_path_selection, "installed_graph", unexpected_graph)
    plan, _ = selection_plan(
        tmp_path, base, head, framework=False, apps=(), extra=(), donor=None, pytest_args=(),
    )
    expected = ("metadata", "template-metadata") if metadata.startswith("templates/") else ("metadata",)
    assert plan["quality"].paths == expected
    assert all(plan[key].mode == "empty" for key in ("shared", "hosts", "packages", "stack"))


def test_codegen_change_checks_generated_types_without_fragment_ui_tests(tmp_path, monkeypatch) -> None:
    git(tmp_path, "init")
    app = Path("packages/app")
    codegen = app / "src/web-codegen.mjs"
    (tmp_path / codegen).parent.mkdir(parents=True)
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/postgres-selection.txt").touch()
    (tmp_path / ".test_durations_postgres").write_text("{}")
    (tmp_path / codegen).write_text("first")
    base = commit(tmp_path)
    (tmp_path / codegen).write_text("second")
    head = commit(tmp_path)
    addon = Path("src/angee/consumer")
    monkeypatch.setattr(changed_path_selection, "pnpm_projects", lambda root, projects=(): {app, addon / "web"})
    monkeypatch.setattr(
        changed_path_selection, "installed_graph", lambda root, apps: (AppGraph({addon: "angee.consumer"}, {}, {}), ""),
    )

    plan, dispatch = selection_plan(
        tmp_path, base, head, framework=True, apps=(), extra=(), donor=None, pytest_args=(),
    )
    assert plan["quality"].paths == ("source",)
    assert plan["packages"].paths == (app.as_posix(),)
    assert plan["stack"].paths == ("angee.consumer",)
    assert not dispatch["fragment_tests"]
    ui = tmp_path / app / "src/button.tsx"
    ui.touch()
    mixed_head = commit(tmp_path)
    plan, dispatch = selection_plan(
        tmp_path, base, mixed_head, framework=True, apps=(), extra=(), donor=None, pytest_args=(),
    )
    assert dispatch["fragment_tests"]
    assert plan["stack"].paths == ("angee.consumer",)


@pytest.mark.parametrize("web_file", ["package.json", "src/fixtures.recorded.json"])
def test_web_input_selects_its_python_reader_and_native_frontend_jobs(addon_repo, monkeypatch, web_file) -> None:
    root, graph, _ = addon_repo
    addon = Path("fixture_addons/leaf")
    asset = addon / "web" / web_file
    (root / asset.parent).mkdir(parents=True)
    (root / asset).write_text("{}")
    (root / "pnpm-workspace.yaml").touch()
    (root / ".github/ci").mkdir(parents=True)
    (root / ".github/postgres-selection.txt").touch()
    (root / ".test_durations").write_text("{}")
    (root / ".test_durations_postgres").write_text("{}")
    reader = addon / "tests/test_reader.py"
    (root / reader).write_text(f"ASSET = '{asset.as_posix()}'\n")
    shared_reader, unrelated = Path("tests/test_manifest.py"), Path("tests/test_profile.py")
    (root / shared_reader).write_text(
        "from fixture_addons.leaf import models\n"
        "MANIFEST = Path(models.__file__).parent / 'web' / 'package.json'\n",
    )
    git(root, "init")
    base = commit(root)
    (root / asset).write_text('{"changed": true}')
    if web_file == "package.json":
        # The two existing-tool lockfiles in PR 625 still own full frontend checks.
        (root / "pnpm-lock.yaml").touch()
        (root / ".github/ci/pnpm-lock.yaml").touch()
    head = commit(root)

    monkeypatch.setattr(changed_path_selection, "installed_graph", lambda root, apps: (graph, ""))
    monkeypatch.setattr(
        changed_path_selection, "collected",
        lambda root, args: ({shared_reader: "", unrelated: ""}, [], None, False),
    )
    monkeypatch.setattr(changed_path_selection, "pnpm_projects", lambda root, projects=(): {addon / "web"})

    plan, dispatch = selection_plan(root, base, head, framework=True, apps=(), extra=(), donor=None, pytest_args=())

    manifest = web_file == "package.json"
    assert plan["quality"].paths == ("source",)
    assert plan["shared"].paths == ((shared_reader.as_posix(),) if manifest else ())
    assert plan["hosts"].paths == ("fixture_addons.leaf",)
    assert plan["stack"].mode == ("full" if manifest else "selected")
    assert plan["packages"].mode == ("full" if manifest else "empty")
    assert dispatch["sqlite"]["matrix"][0]["addons"] == {"fixture_addons.leaf": ["tests/test_reader.py"]}
    assert dispatch["postgres"]["matrix"] == []


@pytest.mark.parametrize("population_edit", ["provision", "provision_import", "requires_apps", "ready", "signal"])
def test_parties_provision_diff_keeps_app_population_unchanged(addon_repo, monkeypatch, population_edit) -> None:
    root, graph, paths = addon_repo
    addon = Path("fixture_addons/leaf")
    config = root / addon / "apps.py"
    config.write_text(
        "class PartiesConfig(AppConfig):\n"
        "    name = 'fixture_addons.leaf'\n"
        "    def compose_provision(self, context):\n"
        "        context.call('renormalize_handles')\n"
        "    def ready(self):\n"
        "        signals.connect()\n",
    )
    (root / ".github").mkdir()
    (root / ".github/postgres-selection.txt").touch()
    (root / ".test_durations").write_text("{}")
    (root / ".test_durations_postgres").write_text("{}")
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    git(root, "init")
    base = commit(root)
    old = config.read_text()
    if population_edit in {"provision", "provision_import"}:
        new = old.replace(
            "        context.call('renormalize_handles')",
            "        for repair in ('renormalize_handles', 'renormalize_organization_domains'):\n"
            "            context.call(repair)",
        )
        if population_edit == "provision_import":
            new = "from fixture_addons.leaf.management import KeyRepairIncomplete\n" + new
    elif population_edit == "requires_apps":
        new = old.replace("    def ready", "    requires_apps = ('fixture_addons.base',)\n    def ready")
    elif population_edit == "ready":
        new = old.replace("signals.connect()", "signals.connect(weak=False)")
    else:
        new = "signals.connect()\n" + old
    config.write_text(new)
    head = commit(root)
    monkeypatch.setattr(changed_path_selection, "installed_graph", lambda root, apps: (graph, ""))
    monkeypatch.setattr(
        changed_path_selection, "collected", lambda root, args: ({path: "" for path in paths}, [], None, False),
    )

    plan, _ = selection_plan(root, base, head, framework=True, apps=(), extra=(), donor=None, pytest_args=())

    if population_edit == "provision":
        assert plan["shared"].mode == "selected"
        assert "tests/test_registry.py" in plan["shared"].paths
        assert "tests/test_profile.py" not in plan["shared"].paths
    else:
        assert plan["shared"].mode == plan["hosts"].mode == "full"
        assert "app population may change" in plan["shared"].reason


def test_runner_change_in_stacked_history_keeps_first_parent_plan_full(addon_repo, monkeypatch) -> None:
    root, graph, paths = addon_repo
    (root / ".github/workflows").mkdir(parents=True)
    runner = root / ".github/workflows/reusable-checks.yml"
    runner.touch()
    (root / ".github/postgres-selection.txt").touch()
    (root / ".test_durations").write_text("{}")
    (root / ".test_durations_postgres").write_text("{}")
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    git(root, "init")
    base = commit(root)
    runner.write_text("name: Checks\n")
    lower = commit(root)
    (root / "fixture_addons/leaf/models.py").write_text("RECURRENCE = 1\n")
    head = commit(root)
    monkeypatch.setattr(changed_path_selection, "installed_graph", lambda root, apps: (graph, ""))
    monkeypatch.setattr(
        changed_path_selection, "collected", lambda root, args: ({path: "" for path in paths}, [], None, False),
    )

    stacked, _ = selection_plan(root, base, head, framework=True, apps=(), extra=(), donor=None, pytest_args=())
    rebased, _ = selection_plan(root, lower, head, framework=True, apps=(), extra=(), donor=None, pytest_args=())

    assert stacked["shared"].mode == stacked["stack"].mode == "full"
    assert "reusable-checks.yml" in stacked["shared"].reason
    assert rebased["shared"].mode == "selected"


def test_consumer_deferred_selection_can_use_all_six_shards(addon_repo, monkeypatch) -> None:
    root, graph, _ = addon_repo
    git(root, "init")
    base = commit(root)
    (root / "fixture_addons/leaf/models.py").write_text("VARIABLE = 1\n")
    head = commit(root)
    monkeypatch.setattr(changed_path_selection, "installed_graph", lambda root, apps: (graph, ""))

    plan, dispatch = selection_plan(root, base, head, framework=False, apps=(), extra=(), donor=None, pytest_args=())

    assert plan["shared"].mode == "selected"
    assert plan["shared"].paths == ()
    assert dispatch["consumer_splits"] == 6


@pytest.mark.parametrize(("testpaths", "args", "splits"), [
    (["tests/test_profile.py"], (), 1),
    (["fixture_addons/leaf/tests/test_contract.py"], (), 0),
    (["tests"], (), 6),
    (["tests"], ("tests/test_profile.py", "tests/test_registry.py"), 2),
    (["tests/test_profile.py"], ("--custom-collector",), 6),
    (["tests/test_profile.py"], ("-o", "testpaths=tests"), 6),
])
def test_consumer_preflight_bounds_only_explicit_shared_files(addon_repo, monkeypatch, testpaths, args, splits) -> None:
    root, graph, _ = addon_repo
    (root / "pyproject.toml").write_text(
        f"[tool.pytest.ini_options]\ntestpaths = {json.dumps(testpaths)}\n"
        'addopts = "-ra --strict-markers --import-mode=importlib --nomigrations -p no:randomly"\n'
    )
    git(root, "init")
    base = commit(root)
    (root / "fixture_addons/leaf/models.py").write_text("VARIABLE = 1\n")
    head = commit(root)
    monkeypatch.setattr(changed_path_selection, "installed_graph", lambda root, apps: (graph, ""))

    plan, dispatch = selection_plan(root, base, head, framework=False, apps=(), extra=(), donor=None, pytest_args=args)

    assert dispatch["consumer_splits"] == splits
    assert plan["shared"].mode == ("selected" if splits else "empty")
    assert "fixture_addons.leaf" in plan["hosts"].paths


def test_consumer_native_hosts_keep_six_workers(addon_repo, monkeypatch) -> None:
    root, graph, _ = addon_repo
    suites = {Path(f"addons/addon{index}"): f"addon{index}" for index in range(8)}
    for path in suites:
        (root / path).mkdir(parents=True)
        (root / path / "pytest.ini").touch()
    monkeypatch.setattr(
        changed_path_selection, "installed_graph",
        lambda root, apps: (AppGraph(graph.owners | suites, {}, {}), ""),
    )
    _, dispatch = selection_plan(root, None, None, framework=False, apps=(), extra=(), donor=None, pytest_args=())

    shards = dispatch["sqlite"]["matrix"]
    assert len(shards) == 6
    assigned = [addon for shard in shards for addon in shard["addons"]]
    assert sorted(assigned) == sorted(set(graph.owners.values()) | set(suites.values()))


def test_postgres_dispatch_preserves_backend_nodes_and_excludes_unreached_hosts(tmp_path) -> None:
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/postgres-selection.txt").write_text(
        "tests/test_shared.py\n"
        "src/angee/leaf/tests/test_races.py::test_database[case with spaces]\n"
        "src/angee/other/tests/test_other.py\n"
    )
    (tmp_path / ".test_durations_postgres").write_text("{}")
    suites = {Path(f"src/angee/{name}"): f"angee.{name}" for name in ("leaf", "other")}
    tests, splits, matrix = postgres_plan(
        tmp_path, Selection.reached(()), Selection.reached(("angee.leaf",)), suites,
    )
    assert tests == []
    assert splits == 0
    assert matrix == [{"group": 1, "addons": {"angee.leaf": ["tests/test_races.py::test_database[case with spaces]"]}}]
    tests, splits, matrix = postgres_plan(
        tmp_path, Selection("full", "manual"), Selection("full", "manual", tuple(suites.values())), suites,
    )
    assert tests == ["tests/test_shared.py"]
    assert splits == 1
    assert matrix[1] == {"group": 2, "addons": {"angee.other": ["tests/test_other.py"]}}


def test_plan_finds_the_caller_test_package_from_outside_its_root(tmp_path: Path) -> None:
    root = tmp_path / "consumer"
    tests = root / "tests"
    tests.mkdir(parents=True)
    (tests / "__init__.py").touch()
    module = tests / "test_caller_contract.py"
    module.write_text("def test_contract(): pass\n")
    git(root, "init")
    base = commit(root)
    module.write_text("def test_contract(): assert True\n")
    head = commit(root)

    run = subprocess.run(
        [sys.executable, str(SCRIPT), "plan", "--root", "consumer", "--base", base, "--head", head],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    )
    assert json.loads(run.stdout)["shared"]["mode"] == "selected"


def test_cli_preserves_pytest_patterns_and_skips_an_intentionally_empty_selection(tmp_path: Path) -> None:
    git(tmp_path, "init")
    (tmp_path / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    docs = tmp_path / "README.md"
    docs.write_text("before\n")
    base = commit(tmp_path)
    (tmp_path / "testWithoutUnderscore.py").write_text("def test_selected(): pass\n")
    head = commit(tmp_path)
    command = [
        sys.executable, str(SCRIPT), "pytest", "--root", str(tmp_path), "--base", base, "--head", head,
        "--", "-p", "no:django", "-o", "python_files=test*.py", "-q",
    ]
    run = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    record = json.loads(run.stdout.splitlines()[0])
    assert record["paths"] == ["testWithoutUnderscore.py"]
    assert "1 passed" in run.stdout
    docs.write_text("after\n")
    command[command.index(base)] = head
    command[command.index("--head") + 1] = commit(tmp_path)
    run = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    record = json.loads(run.stdout)
    assert record["mode"] == "empty"
    assert record["paths"] == []


@pytest.mark.parametrize("shard", [[], ["--splits", "1", "--group", "1"]])
def test_unknown_input_keeps_native_no_tests_collected_for_required_full_run(tmp_path: Path, shard) -> None:
    git(tmp_path, "init")
    (tmp_path / "test_empty.py").write_text("# An empty pytest module.\n")
    base = commit(tmp_path)
    (tmp_path / "mystery.xml").write_text("<unknown/>\n")
    head = commit(tmp_path)
    run = subprocess.run([
        sys.executable, str(SCRIPT), "pytest", "--root", str(tmp_path), "--base", base, "--head", head,
        "--", "-p", "no:django", "-p", "no:randomly", "-q", *shard, "test_empty.py",
    ], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert run.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, run.stdout + run.stderr
    assert json.loads(run.stdout.splitlines()[0]) == {
        "mode": "full", "reason": "shared or unowned input: mystery.xml", "paths": [],
    }


def test_consumer_full_fallback_runs_pytest_once(tmp_path, monkeypatch) -> None:
    def native_pytest(args, plugins):
        assert len(plugins) == 1
        return pytest.ExitCode.TESTS_FAILED, False

    def duplicate_collection(*args, **kwargs):
        pytest.fail("full fallback must use the original pytest result")

    monkeypatch.setattr(changed_path_selection, "run_pytest", native_pytest)
    monkeypatch.setattr(changed_path_selection, "collected", duplicate_collection)

    assert changed_path_selection.run_selected([], root=tmp_path, base=None, head=None) == pytest.ExitCode.TESTS_FAILED


def test_consumer_collects_with_callers_prepopulated_registry_and_import_paths(tmp_path: Path) -> None:
    git(tmp_path, "init")
    tests, plugins = tmp_path / "tests", tmp_path / "plugins"
    tests.mkdir()
    plugins.mkdir()
    (tests / "__init__.py").touch()
    (plugins / "uses_registry.py").write_text("from django.apps import apps\nassert apps.ready\n")
    (tmp_path / "review_settings.py").write_text("SECRET_KEY = 'test'\nINSTALLED_APPS = []\n")
    module = tests / "test_contract.py"
    module.write_text("def test_contract(): pass\n")
    (tests / "test_other.py").write_text("def test_other(): pass\n")
    base = commit(tmp_path)
    module.write_text("def test_contract(): assert True\n")
    head = commit(tmp_path)
    launcher = """
import os
import sys
from pathlib import Path

import django

script_dir, base, head = sys.argv[1:]
sys.path[:0] = [script_dir, str(Path.cwd() / "plugins")]
os.environ["DJANGO_SETTINGS_MODULE"] = "review_settings"
django.setup()

from changed_path_selection import run_selected

raise SystemExit(run_selected(
    ["-p", "django", "-p", "uses_registry", "-p", "no:randomly", "-q"],
    root=Path.cwd(), base=base, head=head, apps=("django.contrib.contenttypes",),
))
"""
    command = [sys.executable, "-c", launcher, str(SCRIPT.parent)]
    for diff, mode, count in (([base, head], "selected", 1), (["", ""], "full", 2)):
        run = subprocess.run([*command, *diff], cwd=tmp_path, capture_output=True, text=True, check=False)
        assert run.returncode == 0, run.stdout + run.stderr
        assert json.loads(run.stdout.splitlines()[0])["mode"] == mode, run.stdout
        assert f"{count} passed" in run.stdout
