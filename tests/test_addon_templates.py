"""Contracts of the Copier addon templates: one complete source addon and a consumer repository root.

The operator lists addon templates but does not render them, so these render
with the ``copier`` CLI when it is on the path and otherwise pin the template
sources: the question set, the rendered file set and the shapes that the
reference addons (``src/angee/tags``, ``examples/src/example/notes``)
establish.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ADDON_TEMPLATE = ROOT / "templates" / "addons" / "web"
REPOSITORY_TEMPLATE = ROOT / "templates" / "addons" / "repository"
PROJECT_TEMPLATE = ROOT / "templates" / "projects" / "web"
WEB_DIR = "{% if include_web %}web{% endif %}"
ADDON_FILES = {
    "__init__.py",
    "pyproject.toml",
    "models.py",
    "permissions.zed",
    "schema.py",
    "pytest.ini",
    "tests/__init__.py",
    "tests/test_{{ addon_id }}.py",
    "resources/demo/010_{{ addon_id }}.{{ model_name | lower }}.yaml",
}
WEB_FILES = {
    f"{WEB_DIR}/package.json",
    f"{WEB_DIR}/src/i18n.ts",
    f"{WEB_DIR}/src/index.test.ts",
    f"{WEB_DIR}/src/index.tsx",
    WEB_DIR + "/src/views/{{ model_name }}Page.tsx",
    f"{WEB_DIR}/tsconfig.json",
    f"{WEB_DIR}/vitest.config.ts",
}


def _template_files(template: Path) -> set[str]:
    source = template / "template"
    return {
        str(path.relative_to(source)).removesuffix(".jinja")
        for path in source.rglob("*")
        if path.is_file() or path.is_symlink()
    }


def test_addon_template_renders_one_complete_source_addon() -> None:
    copier = yaml.safe_load((ADDON_TEMPLATE / "copier.yml").read_text(encoding="utf-8"))
    assert copier["_angee"]["kind"] == "addon"
    assert copier["_subdirectory"] == "template"
    questions = {key for key in copier if not key.startswith("_")}
    assert questions == {
        "addon_id",
        "addon_name",
        "addon_title",
        "model_name",
        "route_path",
        "include_web",
        "package_name",
    }
    assert copier["package_name"]["when"] == "{{ include_web }}"
    assert _template_files(ADDON_TEMPLATE) == ADDON_FILES | WEB_FILES

    # The route claims the canonical `<label>.<Model>` label, never a bare model name.
    index = (ADDON_TEMPLATE / "template" / WEB_DIR / "src" / "index.tsx.jinja").read_text(encoding="utf-8")
    assert '"{{ addon_id }}.{{ model_name }}",' in index
    manifest = (ADDON_TEMPLATE / "template" / "pyproject.toml.jinja").read_text(encoding="utf-8")
    assert '"angee-base>=3,<4",' in manifest
    assert '{% if include_web %}\n  "angee-web>=3,<4",' in manifest
    model = (ADDON_TEMPLATE / "template" / "models.py.jinja").read_text(encoding="utf-8")
    for declaration in (
        "concrete=True",
        "sqid_prefix = ",
        'rebac_resource_type = "{{ addon_id }}/{{ model_name | lower }}"',
    ):
        assert declaration in model
    gate = (ADDON_TEMPLATE / "template" / "permissions.zed.jinja").read_text(encoding="utf-8")
    for arm in (
        "relation owner: auth/user // rebac:field=owner",
        "permission write__owner = transfer",
        "rebac:const=admin",
    ):
        assert arm in gate


def test_repository_template_renders_a_consumer_addon_root() -> None:
    copier = yaml.safe_load((REPOSITORY_TEMPLATE / "copier.yml").read_text(encoding="utf-8"))
    assert copier["_angee"]["kind"] == "addon"
    assert copier["_preserve_symlinks"] is True
    namespace_config = "src/{{ addon_namespace }}/tsconfig.base.json"
    assert _template_files(REPOSITORY_TEMPLATE) == {"AGENTS.md", "CLAUDE.md", namespace_config}
    assert json.loads((REPOSITORY_TEMPLATE / "template" / namespace_config).read_text()) == {
        "extends": "../../../angee/src/angee/tsconfig.base.json",
    }
    claude = REPOSITORY_TEMPLATE / "template" / "CLAUDE.md"
    assert claude.is_symlink() and claude.readlink() == Path("AGENTS.md")

    body = (REPOSITORY_TEMPLATE / "template" / "AGENTS.md.jinja").read_text(encoding="utf-8")
    assert len(body.splitlines()) <= 90
    instructions = " ".join(body.split())
    # Skills are reached by explicit path (`.agents/README.md`), never discovered by name.
    skill = "../angee/.agents/skills/{name}/SKILL.md"
    for contract in (
        "Declared seams only.",
        "No framework edits.",
        "No monkey-patching composed models.",
        "Product vocabulary stays in the addon.",
        "## Builder Role",
        "`../angee/.agents/skills/<skill>/SKILL.md`",
        "`../angee/src/angee/<addon>/skills/<guide>/SKILL.md`",
        "`../angee/src/angee/jobs/skills/jobs-tasks/SKILL.md`",
        f"1. [`angee-design`]({skill.format(name='angee-design')})",
        f"2. [`angee-addon`]({skill.format(name='angee-addon')})",
        "The addon-local test reads the emitted model through `apps.get_model`.",
        f"3. [`angee-models`]({skill.format(name='angee-models')}) + [`angee-permissions`]",
        f"4. [`angee-graphql`]({skill.format(name='angee-graphql')}) + [`angee-resources`]",
        f"5. [`angee-forms`]({skill.format(name='angee-forms')}) + [`angee-pages`]",
        f"[`angee-tests`]({skill.format(name='angee-tests')}) authors the tests beside each artifact",
        f"6. [`angee-project`]({skill.format(name='angee-project')})",
        f"7. [`angee-runtime`]({skill.format(name='angee-runtime')})",
        "8. Acceptance",
        f"[`slice`]({skill.format(name='slice')})",
        "[`docs/checks.md`](../angee/docs/checks.md)",
    ):
        assert contract in instructions
    for name in ("angee-permissions", "angee-resources", "angee-pages"):
        assert f"[`{name}`]({skill.format(name=name)})" in instructions
    assert "`testing/models.py`, fragment" not in instructions


def test_project_namespace_reuses_its_web_compiler_policy() -> None:
    source = PROJECT_TEMPLATE / "template/src/{{ addon_namespace }}/tsconfig.base.json.jinja"
    config = json.loads(source.read_text().replace("{{ web_path }}", "frontend"))

    assert config == {"extends": "../../frontend/tsconfig.json", "compilerOptions": {"types": []}}


def _render_addon(tmp_path: Path, *, include_web: bool) -> Path:
    """Render the addon template as ``acme.contacts`` into ``tmp_path/src/acme/contacts``."""

    copier = shutil.which("copier")
    if copier is None:
        pytest.skip("Rendering the addon template requires the copier CLI.")
    # Copier reads a template inside a git checkout at a git ref; copy it out to render the working tree.
    source = tmp_path / "template"
    shutil.copytree(ADDON_TEMPLATE, source, symlinks=True)
    target = tmp_path / "src" / "acme" / "contacts"
    result = subprocess.run(
        [
            copier,
            "copy",
            "--quiet",
            "--defaults",
            "--trust",
            "-d",
            "addon_id=contacts",
            "-d",
            "addon_name=acme.contacts",
            "-d",
            "addon_title=Contact Book",
            "-d",
            "model_name=Contact",
            "-d",
            "route_path=/contacts",
            "-d",
            f"include_web={str(include_web).lower()}",
            str(source),
            str(target),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return target


@pytest.mark.parametrize("include_web", [True, False])
def test_copier_renders_the_addon_template(tmp_path: Path, include_web: bool) -> None:
    """Rendered files parse: TOML manifest, YAML rows, JSON package, Python sources."""

    target = _render_addon(tmp_path, include_web=include_web)
    rendered = {str(path.relative_to(target)) for path in target.rglob("*") if path.is_file()}
    expected = {
        name.replace("{{ addon_id }}", "contacts").replace("{{ model_name | lower }}", "contact")
        for name in ADDON_FILES
    }
    if include_web:
        expected |= {name.replace(WEB_DIR, "web").replace("{{ model_name }}", "Contact") for name in WEB_FILES}
    assert rendered == expected

    test_module = (target / "tests/test_contacts.py").read_text(encoding="utf-8")
    assert 'Contact = apps.get_model("contacts", "Contact")' in test_module
    assert "class ContactVisibilityTests(TestCase)" in test_module

    manifest = tomllib.loads((target / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["project"]["name"] == "acme-contacts"
    assert manifest["project"]["dynamic"] == ["entry-points"]
    assert "entry-points" not in manifest["project"]
    assert ("angee-web>=3,<4" in manifest["project"]["dependencies"]) is include_web
    assert manifest["tool"]["angee"]["resources"]["demo"][0]["path"] == "demo/010_contacts.contact.yaml"
    rows = yaml.safe_load((target / "resources/demo/010_contacts.contact.yaml").read_text(encoding="utf-8"))
    assert rows["_meta"] == {"model": "contacts.Contact"}
    assert len(rows["rows"]) == 1
    for path in target.rglob("*.py"):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")
    if include_web:
        assert '"contacts.Contact",' in (target / "web/src/index.tsx").read_text(encoding="utf-8")
        assert json.loads((target / "web/tsconfig.json").read_text()) == {
            "extends": "../../tsconfig.base.json",
            "include": ["src"],
        }


def test_rendered_addon_runs_on_its_native_host(tmp_path: Path) -> None:
    """An installed scaffold composes its model and executes the emitted test."""

    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("Installing the rendered addon requires uv.")
    target = _render_addon(tmp_path, include_web=False)
    installed = tmp_path / "installed"
    built = subprocess.run(
        [uv, "pip", "install", "--no-deps", "--target", str(installed), str(target)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join((str(target.parents[1]), str(installed))),
    }
    environment.pop("DATABASE_URL", None)
    result = subprocess.run(
        [
            sys.executable, "-m", "angee.base.testing.host", "acme.contacts",
            "--hosts-dir", str(tmp_path / "hosts"), "-q",
        ],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=tmp_path,
        env=environment,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
