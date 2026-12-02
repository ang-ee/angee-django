"""Native operator rendering of project inputs, including inherited stack mode."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _native_operator() -> str:
    operator = shutil.which("angee")
    if operator is None:
        pytest.skip("Native stack rendering requires the Angee operator CLI.")
    return operator


@pytest.mark.parametrize("framework", ["source", "baked", None])
def test_native_project_render_resolves_framework_source_inputs(tmp_path: Path, framework: str | None) -> None:
    """A local stack supplies its mode; a standalone project needs no stack input."""

    operator = _native_operator()
    target = tmp_path / "project"
    arguments = [operator, "init", str(target), "--yes"]
    if framework is not None:
        template = ROOT / "templates/stacks/local"
        arguments.extend(["--input", f"framework={framework}"])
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
    if framework is not None:
        stack = yaml.safe_load((target / "angee.yaml").read_text())
        assert stack["template"] == {"active": str(template), "answers_file": ".copier-answers.stack.yml"}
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

    operator = _native_operator()
    target = tmp_path / "staging"
    template = ROOT / "templates/stacks/staging"
    result = subprocess.run(
        [
            operator, "init", str(target), "--yes",
            "--template", str(template),
            "--input", "project_name=shop",
            "--input", "ingress_domain=shop.example.com",
            "--input", "roots=shop.storefront,shop.checkout",
            "--input", "settings_file=workspaces/src/angee-shop/deploy/settings.yaml",
            "--input", "angee_ref=release/framework", "--input", "angee_arp_ref=release/arpee",
            "--repository", "git@github.com:acme/angee-shop.git",
            "--extra-source", "acme/angee-catalog@release/1",
        ],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    stack = yaml.safe_load((target / "angee.yaml").read_text())
    assert stack["template"] == {"active": str(template), "answers_file": ".copier-answers.stack.yml"}
    assert stack["workspace_defaults"]["workspaces/src"]["inputs"] == {
        "branch_prefix": "shop", "angee_ref": "release/framework", "angee_arp_ref": "release/arpee",
    }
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
    assert "YAMLCONF_CONFFILE" not in django_env
    # The host's settings.py declares the product layer, so every entrypoint loads it.
    assert 'settings_file="workspaces/src/angee-shop/deploy/settings.yaml"' in (target / "settings.py").read_text()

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
    """A render-only dev stack replays its explicit template path and recorded repository inputs."""

    operator = _native_operator()
    target = tmp_path / "dev"
    template = ROOT / "templates/stacks/dev"
    result = subprocess.run(
        [
            operator, "init", str(target), "--yes",
            "--template", str(template),
            "--input", "project_name=shop", "--input", "addon_namespace=shop",
            "--input", "sources_home=/srv/sources",
            "--input", "roots=shop.storefront,shop.checkout",
            "--input", f"settings_file={SETTINGS_FILE}",
            "--input", "angee_ref=release/framework", "--input", "angee_arp_ref=release/arpee",
            "--input", "postgres_mode=external", "--input", "postgres_db=shop", "--input", "postgres_user=shop",
            "--repository", "git@github.com:acme/angee-shop.git",
            "--extra-source", "acme/angee-catalog@release/1",
        ],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    stack = yaml.safe_load((target / "angee.yaml").read_text())
    assert stack["template"] == {"active": str(template), "answers_file": ".copier-answers.stack.yml"}
    assert stack["workspace_defaults"]["workspaces/src"]["inputs"] == {
        "branch_prefix": "shop", "angee_ref": "release/framework", "angee_arp_ref": "release/arpee",
    }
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
    # External PostgreSQL: the password is set once with `angee secret set`; no import by default.
    assert stack["secrets"]["db-password"] == {"required": True}
    assert f'settings_file="{SETTINGS_FILE}"' in (target / "settings.py").read_text()
    project = tomllib.loads((target / "pyproject.toml").read_text())
    assert project["tool"]["uv"]["sources"]["angee-shop"] == {"path": "workspaces/src/angee-shop", "editable": True}
    settings = yaml.safe_load((target / "settings.yaml").read_text())
    assert settings["INSTALLED_APPS"][-2:] == ["shop.storefront", "shop.checkout"]
    workspace = yaml.safe_load((target / "pnpm-workspace.yaml").read_text())
    assert "workspaces/src/angee-shop/e2e" in workspace["packages"]
    answers = yaml.safe_load((target / stack["template"]["answers_file"]).read_text())
    assert (answers["angee_ref"], answers["angee_arp_ref"]) == ("release/framework", "release/arpee")
    assert [entry["name"] for entry in answers["repositories"]] == ["angee-shop"]
    assert [entry["name"] for entry in answers["extra_sources"]] == ["angee-catalog"]

    replay = subprocess.run(
        [operator, "--root", str(target), "stack", "update", "--template", "--dry-run"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert "stack template up to date" in replay.stdout, replay.stdout
    # `--repository` on the update replaces the recorded list: the render changes.
    replaced = subprocess.run(
        [operator, "--root", str(target), "stack", "update", "--template", "--dry-run",
         "--repository", "git@github.com:acme/angee-store.git"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert replaced.returncode == 0, replaced.stdout + replaced.stderr
    assert "stack template up to date" not in replaced.stdout, replaced.stdout
    assert "pyproject.toml" in replaced.stdout, replaced.stdout


@pytest.mark.parametrize(
    ("runtime_mode", "runtime_url", "runtime_host", "runtime_port"),
    [
        ("process", "smtp://127.0.0.1:${ports.mailpit_smtp}", "127.0.0.1", 12025),
        ("docker", "smtp://mailpit:1025", "mailpit", 1025),
    ],
)
def test_native_dev_mailpit_reaches_the_host_transport(
    tmp_path: Path, runtime_mode: str, runtime_url: str, runtime_host: str, runtime_port: int,
) -> None:
    operator = _native_operator()
    target = tmp_path / "dev"
    result = subprocess.run(
        [
            operator, "init", str(target), "--yes", "--template", str(ROOT / "templates/stacks/dev"),
            "--input", f"runtime_mode={runtime_mode}", "--input", "mailpit_smtp_port=11025",
            "--input", "mailpit_ui_port=18025", "--input", "settings_file=product.yaml",
        ],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    stack = yaml.safe_load((target / "angee.yaml").read_text())
    assert stack["ports"]["mailpit_smtp"]["value"] == 11025
    assert stack["ports"]["mailpit_ui"]["value"] == 18025
    assert stack["services"]["mailpit"] == {
        "runtime": "container",
        "image": "axllent/mailpit:v1.33.1",
        "ports": ["127.0.0.1:${ports.mailpit_smtp}:1025", "127.0.0.1:${ports.mailpit_ui}:8025"],
    }
    for service in ("django", "celery-worker"):
        assert stack["services"][service]["env"]["ANGEE_MAILPIT_SMTP_URL"] == runtime_url

    environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("ANGEE_", "YAMLCONF_")) and name not in {"DATABASE_URL", "PYTHONPATH"}
    }
    environment.update(DJANGO_SETTINGS_MODULE="settings", DJANGO_COMPOSE_MODE="write")
    script = (
        "import sys\n"
        "from django.core.mail import mailers\n"
        "from django.core.mail.backends.smtp import EmailBackend\n"
        "transport = mailers['transport']\n"
        "assert isinstance(transport, EmailBackend)\n"
        "assert (transport.host, transport.port) == (sys.argv[1], int(sys.argv[2]))\n"
    )

    def check_transport(host: str, port: int) -> None:
        configured = subprocess.run(
            [sys.executable, "-c", script, host, str(port)],
            cwd=target, env=environment, capture_output=True, text=True, timeout=60,
        )
        assert configured.returncode == 0, configured.stdout + configured.stderr

    product_settings = target / "product.yaml"
    product_settings.write_text("DEFAULT_FROM_EMAIL: shop@localhost\n")
    check_transport("127.0.0.1", 11025)
    environment["ANGEE_MAILPIT_SMTP_URL"] = runtime_url.replace("${ports.mailpit_smtp}", str(runtime_port))
    check_transport(runtime_host, runtime_port)
    product_settings.write_text(yaml.safe_dump({
        "MAILERS": {"transport": {
            "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "OPTIONS": {"host": "smtp.example.test", "port": 2525},
        }},
    }))
    check_transport("smtp.example.test", 2525)
