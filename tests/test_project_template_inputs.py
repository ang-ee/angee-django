"""Native operator rendering of project inputs, including inherited stack mode."""

from __future__ import annotations

import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _repository_operator() -> str:
    """Return the installed Angee CLI, skipping without one that takes `--repository` (0.28.0)."""

    operator = shutil.which("angee")
    if operator is None:
        pytest.skip("Native stack rendering requires the Angee operator CLI.")
    usage = subprocess.run([operator, "init", "--help"], capture_output=True, text=True, timeout=30)
    if "--repository" not in usage.stdout + usage.stderr:
        pytest.skip("Rendering repositories needs an operator with --repository.")
    return operator


@pytest.mark.parametrize("framework", ["source", "baked", None])
def test_native_project_render_resolves_framework_source_inputs(tmp_path: Path, framework: str | None) -> None:
    """A local stack supplies its mode; a standalone project needs no stack input."""

    operator = shutil.which("angee")
    if operator is None:
        pytest.skip("Native project rendering requires the Angee operator CLI.")
    target = tmp_path / "project"
    arguments = [operator, "init", str(target), "--yes"]
    if framework is not None:
        arguments.extend([
            "--template", str(ROOT / "templates/stacks/local"),
            "--input", f"framework={framework}",
        ])
    else:
        # init accepts stacks; a minimal native chain renders the project with
        # its public inputs and no deployment-mode input inherited from a stack.
        template = tmp_path / "standalone"
        (template / "template").mkdir(parents=True)
        (template / "copier.yml").write_text(yaml.safe_dump({
            "_subdirectory": "template",
            "_templates_suffix": ".jinja",
            "_angee": {
                "schema": 1,
                "kind": "stack",
                "name": "standalone-project",
                "chain": [{
                    "template": str(ROOT / "templates/projects/web"),
                    "inputs": {"framework_source_path": "sources/angee"},
                }],
            },
        }))
        (template / "template/angee.yaml.jinja").write_text("version: 1\nkind: stack\nname: standalone-project\n")
        arguments.extend(["--template", str(template)])
    result = subprocess.run(arguments, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    instructions = (target / "AGENTS.md").read_text()
    assert "# Angee Project Host" in instructions
    assert "`INSTALLED_APPS` in `settings.yaml` is the roster" in instructions
    # A chained stack overlays its own root AGENTS.md, which carries the project body.
    assert ("# Angee Stack Root" in instructions) is (framework is not None)
    assert (target / "CLAUDE.md").readlink() == Path("AGENTS.md")
    settings = yaml.safe_load((target / "settings.yaml").read_text())
    project = tomllib.loads((target / "pyproject.toml").read_text())
    assert "ANGEE_ADDON_DIRS" not in settings
    assert settings["COMPOSE_OUTPUT_MODULE"] == "runtime"
    assert project["tool"]["uv"]["package"] is False
    assert "angee[postgres]>=3,<4" in project["project"]["dependencies"]
    if framework == "baked":
        assert "sources" not in project["tool"]["uv"]
    else:
        assert project["tool"]["uv"]["sources"]["angee"] == {"path": "sources/angee", "editable": True}


def test_native_staging_render_wires_repositories_and_their_deploy_keys(tmp_path: Path) -> None:
    """The operator renders a staging host from repositories alone, with no file edited after."""

    operator = _repository_operator()
    target = tmp_path / "staging"
    result = subprocess.run(
        [
            operator, "init", str(target), "--yes",
            "--template", str(ROOT / "templates/stacks/staging"),
            "--input", "project_name=shop",
            "--input", "ingress_domain=shop.example.com",
            "--input", "roots=shop.storefront,shop.checkout",
            "--input", "settings_file=workspaces/src/angee-shop/deploy/settings.yaml",
            "--repository", "git@github.com:acme/angee-shop.git",
            "--extra-source", "acme/angee-catalog@release/1",
        ],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    stack = yaml.safe_load((target / "angee.yaml").read_text())
    assert stack["template"]["active"] == "stacks/staging"
    assert stack["ingress"]["domain"] == "shop.example.com"
    # An addon repository given by SSH URL: a slot, and its own deploy key.
    assert stack["sources"]["angee-shop"] == {
        "kind": "git",
        "repo": "git@github.com:acme/angee-shop.git",
        "default_ref": "main",
        "cache_path": "sources/angee-shop",
        "slot": True,
        "auth": {"ssh_key_secret": "deploy-key-angee-shop"},
    }
    # An extra source given as owner/name@ref: GitHub over https, no key.
    assert stack["sources"]["angee-catalog"] == {
        "kind": "git",
        "repo": "https://github.com/acme/angee-catalog.git",
        "default_ref": "release/1",
        "cache_path": "sources/angee-catalog",
        "slot": True,
    }
    assert stack["secrets"]["deploy-key-angee-shop"] == {"required": True}
    assert "deploy-key-angee-catalog" not in stack["secrets"]
    assert stack["secrets"]["admin-password"]["generated"] is True
    assert stack["jobs"]["provision"]["depends_on"] == ["compose", "makemigrations", "postgres"]
    assert "storybook" not in stack["services"]
    django_env = stack["services"]["django"]["env"]
    assert django_env["YAMLCONF_DEBUG"] == "false"
    assert django_env["YAMLCONF_CONFFILE"] == "/app/workspaces/src/angee-shop/deploy/settings.yaml"

    # The host installs the addon repository from its slot and enables the named roots.
    project = tomllib.loads((target / "pyproject.toml").read_text())
    assert "angee-shop" in project["project"]["dependencies"]
    assert project["tool"]["uv"]["sources"]["angee-shop"] == {"path": "workspaces/src/angee-shop", "editable": True}
    assert "angee-catalog" not in project["tool"]["uv"]["sources"]
    settings = yaml.safe_load((target / "settings.yaml").read_text())
    assert settings["INSTALLED_APPS"][-2:] == ["shop.storefront", "shop.checkout"]
    workspace = yaml.safe_load((target / "pnpm-workspace.yaml").read_text())
    assert {
        "workspaces/src/angee-shop/src/*/*/web", "workspaces/src/angee-catalog/src/*/*/web",
    } <= set(workspace["packages"])
    assert (target / "templates").readlink() == Path("workspaces/src/angee/templates")
    # The keys to set before the first bring-up are the stack's declared deploy-key secrets.
    listed = subprocess.run(
        [operator, "--root", str(target), "secret", "list"], cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert "deploy-key-angee-shop" in listed.stdout
    assert "deploy-key-angee-catalog" not in listed.stdout


SETTINGS_FILE = "workspaces/src/angee-shop/deploy/settings.yaml"


def test_native_dev_render_replays_its_recorded_repositories(tmp_path: Path) -> None:
    """A dev stack rendered from repositories re-renders unchanged from the answers it recorded.

    `stack update --template` re-renders the recorded `template.active` (`stacks/dev`), which
    the operator looks up in the stack's own `.templates` first. A render-only stack has no
    framework slot yet, so its `templates` link resolves nothing and the update would replay
    the template registry's `stacks/dev`; the copy pins this checkout's.
    """

    operator = _repository_operator()
    target = tmp_path / "dev"
    result = subprocess.run(
        [
            operator, "init", str(target), "--yes",
            "--template", str(ROOT / "templates/stacks/dev"),
            "--input", "project_name=shop", "--input", "addon_namespace=shop",
            "--input", "sources_home=/srv/sources",
            "--input", "roots=shop.storefront,shop.checkout",
            "--input", f"settings_file={SETTINGS_FILE}",
            "--input", "postgres_mode=external", "--input", "postgres_db=shop", "--input", "postgres_user=shop",
            "--repository", "git@github.com:acme/angee-shop.git",
            "--extra-source", "acme/angee-catalog@release/1",
        ],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    stack = yaml.safe_load((target / "angee.yaml").read_text())
    # A dev stack fetches with its owner's SSH identity: a slot, and no deploy key.
    assert stack["sources"]["angee-shop"] == {
        "kind": "git",
        "repo": "git@github.com:acme/angee-shop.git",
        "default_ref": "main",
        "cache_path": "/srv/sources/angee-shop",
        "slot": True,
    }
    assert stack["sources"]["angee-catalog"]["default_ref"] == "release/1"
    assert not any(name.startswith("deploy-key-") for name in stack["secrets"])
    assert stack["secrets"]["db-password"] == {"required": True, "import": "env:PG_PASSWORD"}
    assert stack["services"]["django"]["env"]["YAMLCONF_CONFFILE"] == SETTINGS_FILE
    project = tomllib.loads((target / "pyproject.toml").read_text())
    assert project["tool"]["uv"]["sources"]["angee-shop"] == {"path": "workspaces/src/angee-shop", "editable": True}
    settings = yaml.safe_load((target / "settings.yaml").read_text())
    assert settings["INSTALLED_APPS"][-2:] == ["shop.storefront", "shop.checkout"]
    workspace = yaml.safe_load((target / "pnpm-workspace.yaml").read_text())
    assert "workspaces/src/angee-shop/e2e" in workspace["packages"]
    answers = yaml.safe_load((target / ".copier-answers.stack.yml").read_text())
    assert [entry["name"] for entry in answers["repositories"]] == ["angee-shop"]
    assert [entry["name"] for entry in answers["extra_sources"]] == ["angee-catalog"]

    shutil.copytree(ROOT / "templates", target / ".templates", symlinks=True)
    replay = subprocess.run(
        [operator, "--root", str(target), "stack", "update", "--template", "--dry-run"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert "stack template up to date" in replay.stdout, replay.stdout


def test_native_product_template_chains_the_dev_stack_with_every_input_preset(tmp_path: Path) -> None:
    """A product's own stack template chains `stacks/dev` with its inputs preset, so init asks nothing.

    The operator renders each entry of the top template's `_angee.chain` as one layer
    (`buildStackChainLayers`). Whether it also expands a chained template's own chain,
    `stacks/dev`'s `projects/web` host, decides whether the product's stack is complete.
    """

    operator = _repository_operator()
    product = tmp_path / "product"
    (product / "template").mkdir(parents=True)
    (product / "template" / "PRODUCT.md").write_text("The shop's development stack.\n")
    # A chain entry's list is rendered as given: the operator canonicalizes the top template's lists only.
    shop = {"name": "angee-shop", "ref": "", "repo": "git@github.com:acme/angee-shop.git", "ssh": True}
    (product / "copier.yml").write_text(yaml.safe_dump({
        "_subdirectory": "template",
        "_answers_file": ".copier-answers.product.yml",
        "_angee": {
            "schema": 1,
            "kind": "stack",
            "name": "shop-dev",
            "chain": [{
                "template": str(ROOT / "templates/stacks/dev"),
                "inputs": {
                    "project_name": "shop",
                    "addon_namespace": "shop",
                    "repositories": json.dumps([shop]),
                    "roots": "shop.storefront",
                    "settings_file": SETTINGS_FILE,
                },
            }],
        },
    }))
    target = tmp_path / "shop"
    result = subprocess.run(
        [operator, "init", str(target), "--yes", "--template", str(product)],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    # The chained dev stack renders its own files with the product's presets.
    stack = yaml.safe_load((target / "angee.yaml").read_text())
    assert stack["name"] == "shop"
    assert stack["sources"]["angee-shop"]["slot"] is True
    assert stack["services"]["django"]["env"]["YAMLCONF_CONFFILE"] == SETTINGS_FILE
    assert (target / "PRODUCT.md").is_file()
    if not (target / "manage.py").exists():
        pytest.xfail(
            "The operator renders a chained stack template as one layer: stacks/dev's own chain, "
            "the projects/web host, is not expanded (buildStackChainLayers)."
        )
    project = tomllib.loads((target / "pyproject.toml").read_text())
    assert "angee-shop" in project["project"]["dependencies"]
    settings = yaml.safe_load((target / "settings.yaml").read_text())
    assert settings["INSTALLED_APPS"][-1] == "shop.storefront"
