"""Angee permission, role, resource and web capabilities compose native owners."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest
import yaml
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django_compose.components import enabled_apps
from django_compose.declarations import model_declaration
from django_compose.model_composition import ModelComposition
from django_compose.models import Composable
from django_compose.rendering import render_models
from django_compose.serving import GENERATED_SENTINEL
from graphql import concat_ast, specified_rules, validate

from angee.base.build import PermissionIntegration
from angee.base.models.base import AngeeModel
from angee.base.models.roles import role_anchor
from angee.base.testing.host import render_project_entrypoint
from angee.base.testing.packages import write_addon_distribution
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import authored_documents
from angee.web.build import WebRuntime
from tests.conftest import addon_schema, make_addon


def _source_model(module, name, label, *, concrete=False, extends=None, inherits=None, **body):
    declaration = {"concrete": True} if concrete else {}
    if extends is not None:
        declaration["extends"] = extends
    if inherits is not None:
        declaration["inherits"] = inherits
    model = type(name, (Composable, models.Model), {
        "__module__": module.__name__,
        "Meta": type("Meta", (), {"abstract": True, "app_label": label}),
        **body,
    }, **declaration)
    setattr(module, name, model)
    return cast(type[models.Model], model)


def _web_runtime(configs, **options):
    """Select native fixture configs before asking the web owner for its projection."""

    closure = enabled_apps(tuple(config.name for config in configs), group="angee.addons")
    return WebRuntime(configs, dependencies=closure.dependencies, **options)


def test_web_runtime_projects_addon_web_packages_in_composed_order() -> None:
    """Addon web package declarations feed one generated web manifest."""

    first = make_addon(name="tests.first", web={"package": "@demo/first"})
    backend_only = make_addon(name="tests.backend")
    second = make_addon(name="tests.second", web={"package": "@demo/second"})

    manifest = _web_runtime((first, backend_only, second)).manifest_json()

    assert manifest.index('"package": "@demo/first"') < manifest.index('"package": "@demo/second"')
    assert "tests.backend" not in manifest
    # The composer holds no schema-name knowledge — the CLI discovers schemas
    # from the SDL on disk — so the manifest carries no schema list.
    assert '"schemas"' not in manifest


def test_web_runtime_projects_addon_web_root_relative_to_runtime(
    tmp_path: Path,
) -> None:
    """An addon's resolved Django path becomes a relocatable manifest web root."""

    addon = make_addon(name="tests.addon", path=tmp_path / "addon", web={"package": "@demo/addon"})

    manifest = json.loads(_web_runtime((addon,), runtime_dir=tmp_path / "runtime").manifest_json())

    assert manifest["addonPackages"] == [
        {
            "app": "tests.addon",
            "label": "addon",
            "dependsOn": [],
            "package": "@demo/addon",
            "root": "../../addon/web",
            "sourceRoot": "src",
        }
    ]


def test_web_runtime_projects_package_ancestry_through_backend_only_addons() -> None:
    """Each web package lists the web packages it depends on, transitively, by app name."""

    base = make_addon(name="tests.base", web={"package": "@demo/base"})
    bridge = make_addon(name="tests.bridge", depends_on=("tests.base",))
    product = make_addon(name="tests.product", depends_on=("tests.bridge",), web={"package": "@demo/product"})
    unrelated = make_addon(name="tests.unrelated", web={"package": "@demo/unrelated"})

    manifest = json.loads(_web_runtime((base, bridge, product, unrelated)).manifest_json())

    assert {entry["app"]: entry["dependsOn"] for entry in manifest["addonPackages"]} == {
        "tests.base": [],
        "tests.product": ["tests.base"],
        "tests.unrelated": [],
    }


def test_nexus_aggregation_dependencies_reach_web_runtime() -> None:
    """Nexus alone selects every web package whose menu it includes."""

    configs = enabled_apps(("angee.nexus",), group="angee.addons").app_configs
    manifest = _web_runtime(configs).manifest
    nexus = next(entry for entry in manifest["addonPackages"] if entry["app"] == "angee.nexus")
    assert {"angee.messaging", "angee.parties", "angee.spaces", "angee.posts"} <= set(nexus["dependsOn"])


def _codegen_document_files(schema_name: str) -> tuple[str, ...]:
    """Return the files host codegen reads ``schema_name``'s documents from (``documentFiles``, web-codegen.mjs)."""

    return ("documents.public.ts",) if schema_name == "public" else ("documents.ts", f"documents.{schema_name}.ts")


_CODEGEN_RULES = tuple(
    rule
    for rule in specified_rules
    if not rule.__name__.startswith(("NoUnusedFragments", "NoUnusedVariables", "KnownDirectives"))
)
"""graphql-codegen's document rules: all specified rules but three, so a fragment another package spreads validates."""


def _web_addons() -> list[str]:
    """Return every installed addon that ships a web package."""

    return sorted(entry["app"] for entry in _web_runtime(apps.get_app_configs()).manifest["addonPackages"])


@pytest.mark.parametrize("root", _web_addons())
def test_authored_documents_validate_against_the_root_closure(root: str) -> None:
    """A host enabling ``root`` alone validates every authored document against its own schemas.

    Host codegen (``generateWebRuntime``) validates the documents of every enabled
    web package, found anywhere under its source root, as one document per schema,
    and a validation error fails the frontend build. A document naming a type only
    a dependent addon brings into the schema fails every host without that addon,
    as integrate's ``ConnectWithAccountFields`` would on a host composing no
    implementer of the interface, were integrate's ``types`` bucket not to register it.
    """

    closure = enabled_apps((root,), group="angee.addons")
    configs = {config.name: config for config in closure.app_configs}
    sources = [
        Path(configs[entry["app"]].path) / "web" / entry["sourceRoot"]
        for entry in _web_runtime(closure.app_configs).manifest["addonPackages"]
    ]
    schemas = GraphQLSchemas(closure.app_configs)
    for name in schemas.names():
        paths = sorted(
            path for source in sources for file in _codegen_document_files(name) for path in source.rglob(file)
        )
        if not paths:
            continue
        errors = validate(schemas.graphql_schema(name), concat_ast(authored_documents(*paths)), _CODEGEN_RULES)
        assert [str(error) for error in errors] == [], name


@pytest.mark.parametrize(("app", "package", "requires"), [
    ("angee.iam_integrate_oidc", "@angee/iam-integrate-oidc", {"angee.iam", "angee.integrate", "angee.parties"}),
    ("angee.iam_messaging", "@angee/iam-messaging", {"angee.iam"}),
])
def test_optional_sign_in_web_documents_follow_their_backend_addon(app: str, package: str, requires: set[str]) -> None:
    """An IAM-only host never scans operations belonging to an optional sign-in addon's schema.

    IAM's public schema has no operation of its own that those addons' pages
    send; each addon's public operations validate only against IAM's schema
    with that addon's contributions.
    """

    iam_configs = enabled_apps(("angee.iam",), group="angee.addons").app_configs
    addon_configs = enabled_apps((app,), group="angee.addons").app_configs
    iam_manifest = _web_runtime(iam_configs).manifest
    addon_manifest = _web_runtime(addon_configs).manifest

    assert package not in {entry["package"] for entry in iam_manifest["addonPackages"]}
    entry = next(entry for entry in addon_manifest["addonPackages"] if entry["app"] == app)
    assert entry["package"] == package
    assert requires <= set(entry["dependsOn"])
    addon_config = next(config for config in addon_configs if config.name == app)
    iam_schemas = import_module("angee.iam.schema").schemas
    iam_public = addon_schema(iam_schemas, "public")._schema
    composed_public = addon_schema(iam_schemas, "public", import_module(f"{app}.schema").schemas)._schema
    operations = authored_documents(Path(addon_config.path) / "web" / "src" / "documents.public.ts")
    assert operations
    assert all(validate(iam_public, operation) for operation in operations)
    assert [validate(composed_public, operation) for operation in operations] == [[]] * len(operations)


def test_iam_alone_serves_no_sign_in_link() -> None:
    """The sign-in link's redemption and issue action leave IAM's schemas with the link."""

    iam_schemas = import_module("angee.iam.schema").schemas
    public = addon_schema(iam_schemas, "public")._schema
    console = addon_schema(iam_schemas, "console")._schema
    assert "redeem_sign_in_link" not in public.mutation_type.fields
    assert not {"redeem_sign_in_link", "issue_user_sign_in_link"} & set(console.mutation_type.fields)


def test_web_runtime_carries_the_deployment_ui_layer() -> None:
    """``ANGEE_UI`` reaches the web runtime as the last layer; unknown keys fail composition."""

    addon = make_addon(name="tests.addon", web={"package": "@demo/addon"})
    ui = {
        "shell": {
            "brand": {"name": "Suite", "mark": "suite"},
            "theme": "suite.light",
            "remoteImages": False,
            "apps": {"payables": {"rail": ("accounting", "files"), "home": "accounting.bills", "railExpanded": False}},
            "hosts": {"payables.example.test": "payables", "work.example.test": "pm"},
        }
    }

    deployment = json.loads(_web_runtime((addon,), ui=ui).manifest_json())["deployment"]
    assert deployment["shell"]["remoteImages"] is False
    assert deployment["shell"]["apps"]["payables"]["rail"] == ["accounting", "files"]
    assert deployment["shell"]["hosts"] == {"payables.example.test": "payables", "work.example.test": "pm"}
    assert "deployment" not in json.loads(_web_runtime((addon,), ui={}).manifest_json())
    with pytest.raises(ImproperlyConfigured, match="unknown keys \\['rail'\\]"):
        _web_runtime((addon,), ui={"rail": {}})
    with pytest.raises(ImproperlyConfigured, match="unknown keys \\['perspectives'\\]"):
        _web_runtime((addon,), ui={"perspectives": {"pm": {"root": "pm"}}})
    with pytest.raises(ImproperlyConfigured, match="unknown keys \\['remoteImages'\\]"):
        _web_runtime((addon,), ui={"shell": {"remoteImages": False}, "remoteImages": False})
    with pytest.raises(ImproperlyConfigured, match="must be a mapping"):
        _web_runtime((addon,), ui=["shell"])


def test_web_runtime_transports_shell_values_for_the_shared_js_validator() -> None:
    """Python owns JSON transport; app boot and codegen share shell validation."""

    addon = make_addon(name="tests.addon", web={"package": "@demo/addon"})
    assert _web_runtime((addon,), ui={"shell": {"apps": {"ap": {"railExpanded": False}}}}).manifest[
        "deployment"
    ]["shell"]["apps"]["ap"]["railExpanded"] is False
    with pytest.raises(ImproperlyConfigured, match="only JSON values"):
        _web_runtime((addon,), ui={"shell": {"not_json": object()}})


class _TemplateHost:
    """A subprocess host running the project template's launcher and settings bootstrap.

    ``angee.base.conf.configure`` reads the host's ``settings.yaml`` and, through
    ``ANGEE_PROJECT_DIR``, the overlay in ``project_dir``, as a stack loads them.
    """

    def __init__(self, root: Path, *installed_apps: str, project_dir: Path | None = None) -> None:
        source = Path(__file__).resolve().parents[1]
        root.mkdir()
        (root / "settings.py").write_text(render_project_entrypoint(source, "settings.py"))
        (root / "manage.py").write_text(
            render_project_entrypoint(source, "manage.py", project_name="compose-probe"),
        )
        self.root = root
        self.authored = {
            "SECRET_KEY": "compose-probe",
            "COMPOSE_OUTPUT_DIR": str(root / "runtime"),
            "COMPOSE_OUTPUT_MODULE": "runtime",
            "INSTALLED_APPS": list(installed_apps),
            "DATABASES": {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        }
        self.environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("ANGEE_", "COMPOSE_", "YAMLCONF_", "SENTRY_"))
            and key not in {"DJANGO_SETTINGS_MODULE", "DJANGO_COMPOSE_MODE", "DATABASE_URL", "PYTHONPATH"}
        }
        self.environment["ANGEE_PROJECT_DIR"] = str(project_dir or root)

    def write_settings(self, **values: Any) -> None:
        """Author the host's ``settings.yaml``: the compiler inputs plus ``values``."""

        (self.root / "settings.yaml").write_text(yaml.safe_dump({**self.authored, **values}))

    def compose(self, *arguments: str) -> str:
        """Run ``manage.py compose`` and return its output."""

        result = subprocess.run(
            [sys.executable, str(self.root / "manage.py"), "compose", *arguments],
            cwd=self.root, env=self.environment, capture_output=True, text=True, timeout=120, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout


@pytest.mark.parametrize("overlay", ["host", "deployment"])
def test_if_stale_recomposes_when_only_the_deployment_ui_layer_changes(tmp_path: Path, overlay: str) -> None:
    """``ANGEE_UI`` is a snapshot input, so ``compose --if-stale`` sees a settings-file change alone.

    ``ANGEE_UI`` sits in the host's own ``settings.yaml`` (a process stack's
    ``ANGEE_PROJECT_DIR``) or in a deployment directory's overlay.
    """

    deployment = tmp_path / "deployment"
    host = _TemplateHost(tmp_path / "host", "angee.web", project_dir=deployment if overlay == "deployment" else None)

    def deploy(hosts: dict[str, str]) -> None:
        ui = {"ANGEE_UI": {"shell": {"apps": {"payables": {"rail": ["accounting"]}}, "hosts": hosts}}}
        if overlay == "host":
            host.write_settings(**ui)
        else:
            host.write_settings()
            deployment.mkdir(exist_ok=True)
            (deployment / "settings.yaml").write_text(yaml.safe_dump(ui))

    def deployed_hosts() -> dict[str, str]:
        manifest = json.loads((host.root / "runtime/web/manifest.json").read_text())
        return cast(dict[str, str], manifest["deployment"]["shell"]["hosts"])

    deploy({"old.example.test": "payables"})
    assert "Composition generated." in host.compose()
    assert "Composition is current." in host.compose("--if-stale")

    deploy({"new.example.test": "payables"})
    assert "Composition generated." in host.compose("--if-stale")
    assert deployed_hosts() == {"new.example.test": "payables"}
    assert "Composition is current." in host.compose("--check")


def test_if_stale_tracks_asset_declarations_but_not_image_bytes(tmp_path: Path) -> None:
    host = _TemplateHost(tmp_path / "host", "site_probe")
    addon = host.root / "site_probe"
    addon.mkdir()
    (addon / "__init__.py").touch()
    write_addon_distribution(addon, "site_probe", depends_on=("angee.web",))
    web = addon / "web"
    web.mkdir()
    package = {"name": "@example/site", "angee": {"assets": {"site.image": "./preview.png"}}}
    (web / "package.json").write_text(json.dumps(package))
    (web / "preview.png").write_bytes(b"first image")
    host.write_settings()
    assert "Composition generated." in host.compose()
    assert "Composition is current." in host.compose("--if-stale")
    (web / "preview.png").write_bytes(b"changed image")
    assert "Composition is current." in host.compose("--if-stale")
    package["angee"]["assets"]["site.image"] = "./replacement.png"
    (web / "package.json").write_text(json.dumps(package))
    assert "Composition generated." in host.compose("--if-stale")
    manifest = json.loads((host.root / "runtime/web/manifest.json").read_text())
    entry = next(entry for entry in manifest["addonPackages"] if entry["app"] == "site_probe")
    assert entry["assets"] == {"site.image": "./replacement.png"}
    assert "Composition is current." in host.compose("--check")


def test_compose_publishes_the_page_ingress_snippet_and_follows_page_declarations(tmp_path: Path) -> None:
    """``runtime/web/pages.caddy`` is a published artifact: importable without pages, recomposed with one."""

    host = _TemplateHost(tmp_path / "host", "site_probe")
    addon = host.root / "site_probe"
    addon.mkdir()
    (addon / "__init__.py").touch()
    write_addon_distribution(addon, "site_probe", depends_on=("angee.web",))
    (addon / "web/src").mkdir(parents=True)
    (addon / "web/src/form.html").write_text("<!doctype html>")
    package: dict[str, Any] = {"name": "@example/site"}
    (addon / "web/package.json").write_text(json.dumps(package))
    host.write_settings()
    assert "Composition generated." in host.compose()
    snippet = host.root / "runtime/web/pages.caddy"
    assert snippet.read_text() == f"{GENERATED_SENTINEL}\n"
    package["angee"] = {
        "pages": {"site.form": {"entry": "./src/form.html", "paths": ["/forms/w/*"], "accept": "text/html"}},
    }
    (addon / "web/package.json").write_text(json.dumps(package))
    assert "Composition generated." in host.compose("--if-stale")
    assert "rewrite * /site.form.html" in snippet.read_text()
    manifest = json.loads((host.root / "runtime/web/manifest.json").read_text())
    entry = next(entry for entry in manifest["addonPackages"] if entry["app"] == "site_probe")
    assert entry["pages"] == package["angee"]["pages"]
    assert "Composition is current." in host.compose("--check")


@pytest.mark.parametrize(
    ("setting", "override"),
    [
        ("STRAWBERRY_DJANGO", {"TYPE_DESCRIPTION_FROM_MODEL_DOCSTRING": True}),
        ("ANGEE_GRAPHQL_RESOURCE_FILTERS", ["host_filters.resource_filters"]),
    ],
)
def test_if_stale_recomposes_when_only_a_schema_setting_changes(tmp_path: Path, setting: str, override: Any) -> None:
    """GraphQL declares the settings its SDL follows, so a host override alone recomposes."""

    host = _TemplateHost(tmp_path / "host", "angee.tags")
    (host.root / "host_filters.py").write_text("def resource_filters(model):\n    return {}\n")
    host.write_settings()
    assert "Composition generated." in host.compose()
    assert "Composition is current." in host.compose("--if-stale")

    host.write_settings(**{setting: override})
    assert "Composition generated." in host.compose("--if-stale")
    assert "Composition is current." in host.compose("--if-stale")


def test_web_runtime_projects_external_codegen_entries() -> None:
    """An addon's web_codegen declaration projects into the manifest."""

    daemon = make_addon(
        name="tests.daemon",
        web={
            "package": "@demo/daemon",
            "codegen": {
                "schema": "operator",
                "sdl": "schema/operator.graphql",
                "documents": "documents.daemon.ts",
                "types": True,
            },
        },
    )

    manifest = _web_runtime((daemon,)).manifest_json()

    assert '"schema": "operator"' in manifest
    assert '"package": "@demo/daemon"' in manifest
    assert '"sdl": "schema/operator.graphql"' in manifest
    assert '"documents": "documents.daemon.ts"' in manifest
    assert '"app": "tests.daemon"' in manifest


def test_web_runtime_rejects_codegen_without_web_package() -> None:
    """An external codegen entry requires its addon to ship a web package."""

    daemon = make_addon(
        name="tests.daemon",
        web={
            "codegen": {"schema": "operator", "sdl": "s.graphql", "documents": "d.ts"},
        },
    )

    with pytest.raises(ImproperlyConfigured, match=r"name must be a valid npm package name"):
        _web_runtime((daemon,))


def test_web_runtime_rejects_duplicate_addon_web_packages() -> None:
    """Two addons cannot claim the same web package identity."""

    first = make_addon(name="tests.first", web={"package": "@demo/shared"})
    second = make_addon(name="tests.second", web={"package": "@demo/shared"})

    with pytest.raises(ImproperlyConfigured, match=r"Duplicate web/package.json name"):
        _web_runtime((first, second))


def test_web_runtime_rejects_invalid_package_names() -> None:
    """The web package contract fails before a broken manifest is emitted."""

    broken = make_addon(name="tests.broken", web={"package": "../broken"})

    with pytest.raises(ImproperlyConfigured, match="valid npm package name"):
        _web_runtime((broken,))


def test_role_anchor_emits_the_hand_rolled_runtime_source(tmp_path: Path, monkeypatch) -> None:
    """A ``role_anchor`` model composes into the same concrete runtime an addon shipped by hand."""

    module = ModuleType("tests.role_anchor_probe")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    probe = role_anchor("tests/role", name="ProbeRole", module=module.__name__)
    module.ProbeRole = probe

    composition = ModelComposition({"tests": (probe,)}, {})
    source = render_models(composition, "tests", declarations={
        probe: model_declaration(composition, probe, (PermissionIntegration(),)),
    })

    assert "from tests.role_anchor_probe import ProbeRole as _SourceProbeRole" in source
    assert "class ProbeRole(_SourceProbeRole):" in source
    assert "class Meta(_SourceProbeRole.Meta):" in source
    assert "abstract = False" in source
    assert "rebac_resource_type = 'tests/role'" in source


def test_tailwind_sources_resolve_workspace_package_links(tmp_path: Path) -> None:
    """The watcher sees real package source directories, not dependency symlinks."""
    runtime = tmp_path / "runtime"
    for package in ("app", "ui"):
        source = tmp_path / "slot" / "packages" / package
        (source / "src").mkdir(parents=True)
        link = tmp_path / "web" / "node_modules" / "@angee" / package
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(source, target_is_directory=True)
    css = _web_runtime((), runtime_dir=runtime).tailwind_sources_css()
    assert '@source "../../slot/packages/ui/src";' in css
    assert '@source "../../slot/packages/app/src";' in css
    assert "node_modules" not in css
    assert css == _web_runtime((), runtime_dir=runtime).tailwind_sources_css()


def test_resources_catalogue_hook_preserves_source_local_markers(monkeypatch):
    """Native model declarations retain catalogue tiers without granting them to an MTI child."""

    from angee.resources.build import CatalogueIntegration
    from angee.resources.mixins import ResourceLoadMixin

    module = ModuleType("tests.catalogue_emission")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    parent = type("CatalogueThing", (ResourceLoadMixin, AngeeModel), {
        "__module__": module.__name__, "catalogue": True,
        "catalogue_tier": "install", "catalogue_tiers": ("install", "demo"),
        "Meta": type("Meta", (), {"abstract": True, "app_label": "catalogue"}),
    }, concrete=True)
    module.CatalogueThing = parent
    child = _source_model(module, "CatalogueChild", "catalogue", inherits="catalogue.CatalogueThing")
    composition = ModelComposition({"catalogue": (parent, child)}, {})
    source = render_models(composition, "catalogue", declarations={
        model: model_declaration(composition, model, (CatalogueIntegration(),))
        for model in composition.ordered_models
    })
    parent_body = source[source.index("class CatalogueThing"):source.index("class CatalogueChild")]
    child_body = source[source.index("class CatalogueChild"):]
    assert "catalogue = True" in parent_body
    assert "catalogue_tier = 'install'" in parent_body
    assert "catalogue_tiers = ('install', 'demo')" in parent_body
    assert "catalogue = True" not in child_body
    assert "catalogue_tier" not in child_body
