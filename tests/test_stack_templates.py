"""Regression coverage for operator stack templates.

Every stack template (``stacks/dev`` = process or docker mode, ``stacks/local`` and
``stacks/staging`` = docker mode) renders from ONE shared manifest body
(``stacks/_shared/stack-body.yaml.jinja``): each ``angee.yaml.jinja`` is a thin
``{% set %}`` header that includes it. The mini-renderer below inlines that include,
then evaluates the template constructs the operator's pongo2 engine handles —
``{% set %}``, nested conditionals and loops over a JSON list or a split string — so
the contract tests pin whatever the templates compute, never a value re-derived here.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from celery.concurrency import get_implementation
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from uvicorn._types import ASGIReceiveCallable, ASGISendCallable, ASGISendEvent, HTTPRequestEvent, HTTPScope, Scope

from angee.base.testing.host import render_project_entrypoint

ROOT = Path(__file__).resolve().parents[1]
ROOT_GITIGNORE = ROOT / ".gitignore"
LOCAL_COPIER = ROOT / "templates" / "stacks" / "local" / "copier.yml"
LOCAL_TEMPLATE = ROOT / "templates" / "stacks" / "local" / "template" / "angee.yaml.jinja"
LOCAL_STACK_GITIGNORE = ROOT / "templates" / "stacks" / "local" / "template" / ".gitignore.jinja"
LOCAL_AGENTS_TEMPLATE = ROOT / "templates" / "stacks" / "local" / "template" / "AGENTS.md.jinja"
LOCAL_CLAUDE_TEMPLATE = ROOT / "templates" / "stacks" / "local" / "template" / "CLAUDE.md"
DEV_COPIER = ROOT / "templates" / "stacks" / "dev" / "copier.yml"
DEV_TEMPLATE = ROOT / "templates" / "stacks" / "dev" / "template" / "angee.yaml.jinja"
DEV_PNPM_WORKSPACE = DEV_TEMPLATE.with_name("pnpm-workspace.yaml.jinja")
DEV_AGENTS_TEMPLATE = DEV_TEMPLATE.with_name("AGENTS.md.jinja")
DEV_CLAUDE_TEMPLATE = DEV_TEMPLATE.with_name("CLAUDE.md")
DEV_STACK_GITIGNORE = DEV_TEMPLATE.with_name(".gitignore.jinja")
DEV_PACKAGE_TEMPLATE = DEV_TEMPLATE.with_name("package.json.jinja")
DEV_TEMPLATES_SYMLINK = DEV_TEMPLATE.with_name("templates")
STAGING_COPIER = ROOT / "templates" / "stacks" / "staging" / "copier.yml"
STAGING_TEMPLATE = ROOT / "templates" / "stacks" / "staging" / "template" / "angee.yaml.jinja"
STAGING_PNPM_WORKSPACE = STAGING_TEMPLATE.with_name("pnpm-workspace.yaml.jinja")
STAGING_AGENTS_TEMPLATE = STAGING_TEMPLATE.with_name("AGENTS.md.jinja")
STAGING_CLAUDE_TEMPLATE = STAGING_TEMPLATE.with_name("CLAUDE.md")
STAGING_STACK_GITIGNORE = STAGING_TEMPLATE.with_name(".gitignore.jinja")
STAGING_PACKAGE_TEMPLATE = STAGING_TEMPLATE.with_name("package.json.jinja")
STAGING_TEMPLATES_SYMLINK = STAGING_TEMPLATE.with_name("templates")
SHARED_BODY = ROOT / "templates" / "stacks" / "_shared" / "stack-body.yaml.jinja"
WORKFLOW_CAPACITY_VALIDATOR = SHARED_BODY.with_name("celery-workflow-concurrency-validator.jinja")
SHARED_PNPM_WORKSPACE = SHARED_BODY.with_name("pnpm-workspace.yaml.jinja")
SRC_WORKSPACE_COPIER = ROOT / "templates" / "workspaces" / "src" / "copier.yml"
SHARED_AGENTS = ROOT / "templates" / "stacks" / "_shared" / "AGENTS.md.jinja"
PROJECT_COPIER = ROOT / "templates" / "projects" / "web" / "copier.yml"
PROJECT_AGENTS_TEMPLATE = ROOT / "templates" / "projects" / "web" / "template" / "AGENTS.md.jinja"
PROJECT_CLAUDE_TEMPLATE = PROJECT_AGENTS_TEMPLATE.with_name("CLAUDE.md")
PROJECT_SHARED_AGENTS = ROOT / "templates" / "projects" / "_shared" / "AGENTS.md.jinja"
PNPM_LOCK = ROOT / "pnpm-lock.yaml"
PROJECT_GITIGNORE = ROOT / "templates" / "projects" / "web" / "template" / ".gitignore.jinja"
PROJECT_PYPROJECT_TEMPLATE = ROOT / "templates" / "projects" / "web" / "template" / "pyproject.toml.jinja"
PROJECT_SETTINGS_TEMPLATE = ROOT / "templates" / "projects" / "web" / "template" / "settings.yaml.jinja"

CELERY_SERVICES = ("celery-worker", "celery-control", "celery-beat", "celery-agents")
SHARED_SERVICES = {"operator", "postgres", "redis", "django", *CELERY_SERVICES}
DJANGO_READY = {
    "cmd": [
        "uv", "run", "--no-sync", "python", "-c",
        "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/health/ready', timeout=2).close()",
    ],
    "interval": "1s",
    "timeout": "3s",
    "start_period": "1s",
    "retries": 900,
}
# The slim node image has neither wget nor curl, so the container probes with node.
FRONTEND_READY = {
    "cmd": [
        "node",
        "-e",
        "require('net').connect(5173, '127.0.0.1')"
        ".on('connect', () => process.exit(0)).on('error', () => process.exit(1))",
    ],
    "interval": "1s",
    "timeout": "3s",
    "start_period": "1s",
    "retries": 900,
}


def _command_texts(stack: dict[str, Any]) -> list[str]:
    """Return flattened rendered job/service commands for polling assertions."""

    commands: list[str] = []
    for section in ("jobs", "services"):
        for component in stack.get(section, {}).values():
            command = component.get("command")
            if command is None:
                continue
            commands.append(command if isinstance(command, str) else " ".join(map(str, command)))
    return commands


def _rendered_caddyfile(frontend: dict[str, Any], *, edge_cidrs: str = "192.0.2.0/24 198.51.100.0/24") -> str:
    """Return the Caddyfile emitted by the rendered service command."""

    command = frontend["command"][-1]
    caddyfile = command.partition("<<'CADDY'\n")[2].partition("\nCADDY")[0]
    assert caddyfile
    return caddyfile.replace("EDGE_PROXY_CIDRS", edge_cidrs)


# --- the mini-renderer ---------------------------------------------------------

_INCLUDE = re.compile(r'{%\s*include\s+"([^"]+)"(?:\s+with\s+(\w+)="([^"]*)")?\s*%}')
_JINJA_TAG = re.compile(r"{%\s*(.*?)\s*%}")
_CONDITIONAL_TAG = re.compile(r"{%\s*(if\s+.*?|elif\s+.*?|else|endif)\s*%}")


def _render_stack_manifest(
    manifest_path: Path,
    variables: dict[str, str],
) -> dict[str, Any]:
    """Render a wrapper manifest + its shared body into a YAML contract dict.

    Runs the template passes in dependency order: inline the shared-body include,
    strip comments, bind ``{% set %}`` variables, expand the item loops, evaluate
    nested/inline conditionals and the queue worker's ``{{ var|split:…|length * n }}``
    product, then substitute the remaining
    ``{{ var }}`` interpolations. Every render refuses a blank line in a frontend
    ``env:`` block, which parsing would hide.
    """

    text = _inline_includes(manifest_path)
    text = _strip_jinja_comments(text)
    text = _render_jinja_set_tags(text, variables)
    text = _render_item_loops(text, variables)
    text = _render_conditionals(text, variables)
    text = _render_length_products(text, variables)
    for key, value in variables.items():
        text = text.replace(f"{{{{ {key} }}}}", value)
        text = text.replace(f"{{{{ {key}|to_json }}}}", json.dumps(value))
    assert "{{" not in text, text
    assert "{%" not in text, text
    blank_env_lines = _frontend_env_blank_lines(text)
    assert not blank_env_lines, blank_env_lines
    rendered = yaml.safe_load(text)
    assert isinstance(rendered, dict)
    return rendered


def _frontend_env_blank_lines(text: str) -> list[str]:
    """Return ``name:line`` for each blank line in or after a frontend service's or job's ``env:``.

    A conditional guard at the start of a line leaves one behind when it renders nothing.
    A block mapping's end mark is the next key's line, so trailing blank lines count.
    """

    lines = text.splitlines()
    return [
        f"{name.value}:{line + 1}"
        for section, components in yaml.compose(text).value
        if section.value in ("services", "jobs")
        for name, component in components.value
        if name.value.startswith("frontend")
        for key, env in component.value
        if key.value == "env"
        for line in range(key.start_mark.line + 1, env.end_mark.line)
        if not lines[line].strip()
    ]


_LENGTH_PRODUCT = re.compile(r'{{\s*(\w+)\|split:"([^"]*)"\|length\s*\*\s*(\d+)\s*}}')


def _render_length_products(text: str, variables: dict[str, str]) -> str:
    """Evaluate pongo2 ``{{ var|split:"sep"|length * n }}``: ``var``'s item count times ``n``."""

    return _LENGTH_PRODUCT.sub(
        lambda match: str(len(variables.get(match.group(1), "").split(match.group(2))) * int(match.group(3))),
        text,
    )


def _inline_includes(manifest_path: Path) -> str:
    """Splice each ``{% include "rel" %}`` with the file at ``rel`` from the template root.

    Copier resolves an include name against the template root — the directory
    holding ``copier.yml`` — NEVER the including file's own directory or the
    ``_subdirectory`` copy root; ``_angee.include_root`` only widens where an
    include may read. Resolving any other way here would pin the wrong contract.
    """

    base = _template_root(manifest_path)
    active: set[Path] = set()

    def inline(path: Path) -> str:
        resolved = path.resolve()
        if resolved in active:
            raise AssertionError(f"recursive template include: {resolved}")
        active.add(resolved)
        text = resolved.read_text(encoding="utf-8")

        def repl(match: re.Match[str]) -> str:
            included = inline(base / match.group(1))
            if match.group(2):
                included = re.sub(rf"\b{match.group(2)}\b", f'"{match.group(3)}"', included)
            return included

        rendered = _INCLUDE.sub(repl, text)
        active.remove(resolved)
        return rendered

    return inline(manifest_path)


def _template_root(manifest_path: Path) -> Path:
    """Return the template root: the nearest ancestor holding ``copier.yml``."""

    for ancestor in manifest_path.parents:
        if (ancestor / "copier.yml").exists():
            return ancestor
    raise AssertionError(f"no template root above {manifest_path}")


def _strip_jinja_comments(text: str) -> str:
    """Drop `{# … #}` comments, enforcing pongo2's single-line-comment constraint.

    pongo2 (the operator's renderer) rejects a comment spanning lines ("Newline not
    permitted in a single-line comment"), so a multi-line comment in a template is a
    render-breaking bug this renderer must refuse to paper over.
    """

    for match in re.finditer(r"{#.*?#}", text, flags=re.DOTALL):
        assert "\n" not in match.group(0), f"multi-line jinja comment breaks pongo2: {match.group(0)[:80]}..."
    return re.sub(r"{#.*?#}", "", text)


def _render_jinja_set_tags(text: str, variables: dict[str, str]) -> str:
    """Evaluate the wrapper header's `{% set %}` lines, binding into ``variables``.

    Handles both the plain ``{% set x = "v" %}`` line and the single-line
    ``{% if … %}{% set x = … %}{% elif … %}…{% else %}…{% endif %}`` source-path
    conditionals, so the mode, the address strings, and the derived source paths /
    ``uv_project`` flag all come straight from the template's own expressions. Text
    after a line's tags stays: a one-line wrapper sets a flag and includes its body there.
    """

    output: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("{%") and "{% set " in stripped:
            _apply_set_line(stripped, variables)
            if (rest := _JINJA_TAG.sub("", line)).strip():
                output.append(rest)
            continue
        output.append(line)
    return "\n".join(output)


def _apply_set_line(line: str, variables: dict[str, str]) -> None:
    """Walk one `{% if/elif/else/set/endif %}` line as a mini branch evaluator."""

    frames: list[dict[str, bool]] = []
    for body in _JINJA_TAG.findall(line):
        if body.startswith("if "):
            parent = _parent_active(frames)
            active = parent and _eval_condition(body[len("if ") :], variables)
            frames.append({"active": active, "matched": active, "parent": parent})
        elif body.startswith("elif "):
            frame = frames[-1]
            active = frame["parent"] and not frame["matched"] and _eval_condition(body[len("elif ") :], variables)
            frame["active"] = active
            frame["matched"] = frame["matched"] or active
        elif body == "else":
            frame = frames[-1]
            frame["active"] = frame["parent"] and not frame["matched"]
            frame["matched"] = True
        elif body == "endif":
            frames.pop()
        elif body.startswith("set ") and _parent_active(frames):
            name, _, expr = body[len("set ") :].partition("=")
            variables[name.strip()] = _eval_expr(expr, variables)
    assert not frames


def _render_conditionals(text: str, variables: dict[str, str]) -> str:
    """Evaluate nested conditional blocks, including inline boundary tags."""

    frames: list[dict[str, bool]] = []
    output: list[str] = []
    cursor = 0
    for match in _CONDITIONAL_TAG.finditer(text):
        if _parent_active(frames):
            output.append(text[cursor : match.start()])
        body = match.group(1)
        if body.startswith("if "):
            parent = _parent_active(frames)
            active = parent and _eval_condition(body[len("if ") :], variables)
            frames.append({"active": active, "matched": active, "parent": parent})
        elif body.startswith("elif "):
            frame = frames[-1]
            active = frame["parent"] and not frame["matched"] and _eval_condition(body[len("elif ") :], variables)
            frame["active"] = active
            frame["matched"] = frame["matched"] or active
        elif body == "else":
            frame = frames[-1]
            frame["active"] = frame["parent"] and not frame["matched"]
            frame["matched"] = True
        else:
            frames.pop()
        cursor = match.end()
    if _parent_active(frames):
        output.append(text[cursor:])
    assert not frames
    return "".join(output)


def _parent_active(frames: list[dict[str, bool]]) -> bool:
    return all(frame["active"] for frame in frames)


_ITEM_LOOP = re.compile(
    r'{%\s*for\s+(\w+)\s+in\s+(\w+)(?:\|split:"([^"]*)")?\s*%}'
    r'((?:(?!{%\s*for\s).)*?){%\s*endfor\s*%}',
    flags=re.DOTALL,
)


def _render_item_loops(text: str, variables: dict[str, str]) -> str:
    """Expand ``{% for item in var %}`` over a JSON list and ``var|split:"sep"`` over a string.

    The operator hands a ``type: json`` input to pongo2 as a list of mappings, so a
    template reads ``{{ item.key }}`` and tests ``{% if item.key %}``; a comma list
    is split in the template and its empty item guarded by ``{% if item %}``.
    Inner loops expand first so their enclosing loop keeps its full body.
    Conditions stay for the conditional pass.
    """

    def literal(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else ""
        return str(value)

    def render(body: str, name: str, item: Any, index: int) -> str:
        body = body.replace("forloop.First", '"true"' if not index else '""')
        body = body.replace("forloop.Counter", str(index + 1)).replace("forloop.Parentloop.", "forloop.")

        def value_of(key: str | None) -> str:
            return literal(item[key] if key else item)

        def expression(match: re.Match[str]) -> str:
            value = value_of(match.group(1))
            return value.replace(match.group(2), "") if match.group(2) is not None else value

        body = body.replace("{{ " + name + "|trim }}", literal(item).strip())
        body = body.replace(
            "{{ " + name + '|trim|to_json|slice:"1:-1" }}',
            json.dumps(literal(item).strip())[1:-1],
        )
        body = re.sub(rf'{{{{\s*{name}(?:\.(\w+))?(?:\|cut:"([^"]*)")?\s*}}}}', expression, body)
        return re.sub(
            r"{%.*?%}",
            lambda tag: re.sub(rf"\b{name}(?:\.(\w+))?\b", lambda m: f'"{value_of(m.group(1))}"', tag.group(0)),
            body,
        )

    def expand(match: re.Match[str]) -> str:
        name, source, separator, body = match.groups()
        raw = variables.get(source, "")
        items: list[Any] = raw.split(separator) if separator is not None else json.loads(raw or "[]")
        return "".join(render(body, name, item, index) for index, item in enumerate(items))

    text, count = _ITEM_LOOP.subn(expand, text)
    while count:
        text, count = _ITEM_LOOP.subn(expand, text)
    return text


def _eval_condition(condition: str, variables: dict[str, str]) -> bool:
    condition = condition.strip()
    if " or " in condition:
        return any(_eval_condition(part, variables) for part in condition.split(" or "))
    # pongo2 `and`: every conjunct must be truthy. Split before the == check so a
    # conjunct can itself be an equality test.
    if " and " in condition:
        return all(_eval_condition(part, variables) for part in condition.split(" and "))
    if condition.startswith("not "):
        return not _eval_condition(condition.removeprefix("not "), variables)
    left, ne, right = condition.partition("!=")
    if ne:
        return _eval_operand(left, variables) != _eval_operand(right, variables)
    left, comparison, right = condition.partition(" > ")
    if comparison:
        return int(_eval_operand(left, variables)) > int(_eval_operand(right, variables))
    left, comparison, right = condition.partition(" < ")
    if comparison:
        return int(_eval_operand(left, variables)) < int(_eval_operand(right, variables))
    left, eq, right = condition.partition("==")
    if not eq:
        # Bare-flag condition (`{% if uv_project %}`): pongo2 truthiness — a
        # non-empty string is true.
        return bool(_eval_operand(left, variables))
    return _eval_operand(left, variables) == _eval_operand(right, variables)


def _eval_operand(operand: str, variables: dict[str, str]) -> str:
    operand = operand.strip().removeprefix("(").removesuffix(")").strip()
    base, sep, filter_name = operand.partition("|")
    value = _eval_expr(base, variables)
    if sep and filter_name.strip() == "first":
        return value[:1]
    if sep and filter_name.strip() == "trim":
        return value.strip()
    return value


def _eval_expr(expr: str, variables: dict[str, str]) -> str:
    """Evaluate a ``{% set %}`` value: a literal, a variable, or pongo2 ``|add:`` concatenation."""

    return "".join(_eval_atom(atom, variables) for atom in expr.split("|add:"))


def _eval_atom(atom: str, variables: dict[str, str]) -> str:
    atom = atom.strip()
    if atom.startswith('"') and atom.endswith('"'):
        return atom[1:-1]
    if atom.lstrip("-").isdigit():
        return atom
    return variables.get(atom, "")


# --- per-template renderers ----------------------------------------------------


def _render_local_stack(
    *,
    framework: str = "source",
    celery_queues: str = "",
    celery_workflow_concurrency: int = 0,
    enable_celery: bool = True,
    serve_mode: str = "development",
    serve_workers: int = 2,
    db_pool_max_size: int = 2,
    db_pool_timeout: int = 5,
    sentry_dsn: str = "",
    sentry_web_dsn: str = "",
    operator_home: str = "",
) -> dict[str, Any]:
    """Render the docker-mode local stack enough for YAML contract tests."""

    variables = {
        "caddy_image": "caddy:2.9-alpine",
        "celery_agents_concurrency": "8",
        "celery_bulk_concurrency": "0",
        "celery_lane_routing": "true",
        "celery_staged_lane": "none",
        "celery_queues": celery_queues,
        "celery_concurrency": "2",
        "celery_workflow_concurrency": str(celery_workflow_concurrency),
        "enable_celery": "true" if enable_celery else "",
        "django_image": "ghcr.io/ang-ee/django-angee-base:latest",
        "django_port": "8000",
        "framework": framework,
        "instance_name": "angee-local",
        "operator_home": operator_home,
        "operator_port": "9000",
        "operator_image": "ghcr.io/ang-ee/angee-operator:latest",
        "process_compose_port": "8090",
        "runtime_mode": "docker",
        "serve_mode": serve_mode,
        "serve_workers": str(serve_workers),
        "db_pool_max_size": str(db_pool_max_size),
        "db_pool_timeout": str(db_pool_timeout),
        "sentry_dsn": sentry_dsn,
        "sentry_web_dsn": sentry_web_dsn,
        "ui_port": "5173",
        "web_image": "ghcr.io/ang-ee/angee-web:latest",
        "web_path": "web",
    }
    return _render_stack_manifest(LOCAL_TEMPLATE, variables)


def _render_dev_stack(
    *,
    project_path: str = ".",
    django_port: int = 8000,
    ui_port: int = 5173,
    framework_path: str = "workspaces/src/angee",
    addons_profile: str = "base",
    include_arp: bool = False,
    arp_repo: str = "https://github.com/ang-ee/angee-arp.git",
    work_state_source: str = "",
    work_state_repo: str = "",
    work_state_ref: str = "main",
    sources_home: str = "",
    repositories: tuple[dict[str, Any], ...] = (),
    extra_sources: tuple[dict[str, Any], ...] = (),
    vcs: str = "git",
    slot_mode: str = "worktree",
    celery_queues: str = "",
    celery_workflow_concurrency: int = 0,
    celery_agents_concurrency: int = 8,
    celery_bulk_concurrency: int = 0,
    celery_lane_routing: bool = True,
    celery_staged_lane: str = "none",
    enable_celery: bool = True,
    enable_ollama: bool = False,
    ollama_port: str = "11434",
    ingress_domain: str = "localhost",
    ingress_aliases: str = "",
    admin_username: str = "admin",
    admin_email: str = "admin@example.com",
    _runtime_mode: str = "process",
    postgres_mode: str = "bundled",
    postgres_host: str = "127.0.0.1",
    postgres_db: str = "angee",
    postgres_user: str = "angee",
    postgres_port: int = 5433,
    redis_mode: str = "bundled",
    redis_host: str = "127.0.0.1",
    redis_port: int = 6379,
    redis_db: int = 0,
    redis_broker_db: int = 1,
    sentry_dsn: str = "",
    sentry_web_dsn: str = "",
    serve_mode: str = "development",
    serve_workers: int = 2,
    db_pool_max_size: int = 2,
    db_pool_timeout: int = 5,
    operator_home: str = "",
) -> dict[str, Any]:
    """Render the process-mode framework-dev stack enough for YAML contract tests.

    ``project_path`` / ``framework_path`` model what the TEMPLATE receives: the
    operator (copierx.ResolvePathInputs) rewrites relative ``type: path`` inputs to
    be ANGEE_ROOT-relative in every render flow before the template runs. The
    project host IS the stack root (ANGEE_ROOT=.), so the default "." arrives as
    "." and the framework default arrives as the src workspace slot path; absolute
    inputs pass through verbatim.
    """

    variables = {
        "addons_profile": addons_profile,
        "admin_email": admin_email,
        "admin_username": admin_username,
        "include_arp": "true" if include_arp else "",
        "arp_repo": arp_repo,
        "celery_agents_concurrency": str(celery_agents_concurrency),
        "celery_bulk_concurrency": str(celery_bulk_concurrency),
        "celery_lane_routing": "true" if celery_lane_routing else "",
        "celery_staged_lane": celery_staged_lane,
        "celery_queues": celery_queues,
        "celery_concurrency": "2",
        "celery_workflow_concurrency": str(celery_workflow_concurrency),
        "enable_celery": "true" if enable_celery else "",
        "caddy_image": "caddy:2.9-alpine",
        "django_image": "ghcr.io/ang-ee/django-angee-base:latest",
        "django_port": str(django_port),
        "edge_port": "80",
        "enable_ollama": "true" if enable_ollama else "",
        "extra_sources": json.dumps(list(extra_sources)),
        "framework_path": framework_path,
        "ingress_domain": ingress_domain,
        "ingress_aliases": ingress_aliases,
        "mailpit_smtp_port": "1025",
        "mailpit_ui_port": "8025",
        "node_image": "node:22-bookworm-slim",
        "ollama_port": ollama_port,
        "operator_home": operator_home,
        "operator_port": "9000",
        "operator_image": "ghcr.io/ang-ee/angee-operator:latest",
        "playwright_image": "mcr.microsoft.com/playwright:v1.65.0-noble",
        "playwright_mcp_image": "mcr.microsoft.com/playwright/mcp:v0.0.76",
        "postgres_mode": postgres_mode,
        "postgres_host": postgres_host,
        "postgres_db": postgres_db,
        "postgres_user": postgres_user,
        "postgres_port": str(postgres_port),
        "process_compose_port": "8080",
        "project_name": "app",
        "project_path": project_path,
        "redis_mode": redis_mode,
        "redis_host": redis_host,
        "redis_port": str(redis_port),
        "redis_db": str(redis_db),
        "redis_broker_db": str(redis_broker_db),
        "repositories": json.dumps(list(repositories)),
        "sentry_dsn": sentry_dsn,
        "sentry_web_dsn": sentry_web_dsn,
        "runtime_mode": _runtime_mode,
        "serve_mode": serve_mode,
        "serve_workers": str(serve_workers),
        "db_pool_max_size": str(db_pool_max_size),
        "db_pool_timeout": str(db_pool_timeout),
        "sources_home": sources_home,
        "slot_mode": slot_mode,
        "storybook_port": "6006",
        "ui_port": str(ui_port),
        "vcs": vcs,
        "web_path": "web",
        "work_state_source": work_state_source,
        "work_state_repo": work_state_repo,
        "work_state_ref": work_state_ref,
    }
    return _render_stack_manifest(DEV_TEMPLATE, variables)


def _render_dev_docker_stack(
    *,
    celery_queues: str = "",
    celery_workflow_concurrency: int = 0,
    enable_celery: bool = True,
    ingress_domain: str = "localhost",
    ingress_aliases: str = "",
    operator_home: str = "",
    vcs: str = "git",
    slot_mode: str = "worktree",
) -> dict[str, Any]:
    """Render the Docker-mode framework-dev stack with every dev input present."""

    return _render_dev_stack(
        celery_queues=celery_queues,
        celery_workflow_concurrency=celery_workflow_concurrency,
        enable_celery=enable_celery,
        ingress_domain=ingress_domain,
        ingress_aliases=ingress_aliases,
        operator_home=operator_home,
        vcs=vcs,
        slot_mode=slot_mode,
        _runtime_mode="docker",
    )


def _repository(repo: str, *, ref: str = "") -> dict[str, Any]:
    """Return one entry as the operator canonicalizes ``--repository`` / ``--extra-source``."""

    name = repo.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git")
    return {"name": name, "ref": ref, "repo": repo, "ssh": repo.startswith(("git@", "ssh://"))}


def _render_staging_stack(
    *,
    repositories: tuple[dict[str, Any], ...] = (),
    extra_sources: tuple[dict[str, Any], ...] = (),
    deploy_keys: bool = True,
    ingress_domain: str = "staging.example.com",
    ingress_aliases: str = "",
    celery_queues: str = "",
    celery_workflow_concurrency: int = 0,
    enable_celery: bool = True,
    operator_home: str = "",
    sentry_web_dsn: str = "",
    serve_workers: int = 2,
) -> dict[str, Any]:
    """Render the staging stack with the inputs its copier.yml declares, and no others."""

    variables = {
        "admin_email": "admin@example.com",
        "admin_username": "admin",
        "angee_ref": "",
        "angee_arp_ref": "",
        "caddy_image": "caddy:2.9-alpine",
        "celery_agents_concurrency": "8",
        "celery_bulk_concurrency": "0",
        "celery_lane_routing": "true",
        "celery_staged_lane": "none",
        "celery_queues": celery_queues,
        "celery_concurrency": "2",
        "celery_workflow_concurrency": str(celery_workflow_concurrency),
        "db_pool_max_size": "2",
        "db_pool_timeout": "5",
        "deploy_keys": "true" if deploy_keys else "",
        "django_image": "ghcr.io/ang-ee/django-angee-base:latest",
        "django_port": "8000",
        "edge_port": "80",
        "enable_celery": "true" if enable_celery else "",
        "extra_sources": json.dumps(list(extra_sources)),
        "ingress_aliases": ingress_aliases,
        "ingress_domain": ingress_domain,
        "node_image": "node:22-bookworm-slim",
        "operator_home": operator_home,
        "operator_image": "ghcr.io/ang-ee/angee-operator:latest",
        "operator_port": "9000",
        "process_compose_port": "8080",
        "project_name": "app",
        "repositories": json.dumps(list(repositories)),
        "sentry_dsn": "",
        "sentry_web_dsn": sentry_web_dsn,
        "serve_workers": str(serve_workers),
        "ui_port": "5173",
        "web_path": "web",
    }
    declared = yaml.safe_load(STAGING_COPIER.read_text(encoding="utf-8"))
    questions = {name for name in declared if not name.startswith("_")}
    # Inputs the chained project consumes and the stack body never reads.
    project_only = {
        "addon_namespace", "roots", "settings_file", "appearance_theme_id", "appearance_color_scheme",
        "appearance_options",
    }
    assert set(variables) == questions - project_only
    return _render_stack_manifest(STAGING_TEMPLATE, variables)


def _render_project_settings(
    *,
    addon_installer_backend: str = "local",
    include_operator_installer: bool = False,
    addons_profile: str = "base",
    framework_workspace: bool = False,
    include_arp: bool = False,
    framework_source_path: str = "",
    framework: str = "source",
    roots: str = "",
) -> dict[str, Any]:
    """Render project settings enough for stack-owned contract tests."""

    variables = {
        "framework_source_path": framework_source_path,
        "framework": framework,
        "framework_workspace": "true" if framework_workspace else "",
        "include_arp": "true" if include_arp else "",
        "include_operator_installer": "true" if include_operator_installer else "",
        "addon_installer_backend": addon_installer_backend,
        "addons_profile": addons_profile,
        "addon_namespace": "angee_local",
        "project_name": "angee-local",
        "project_title": "Angee",
        "roots": roots,
    }
    text = PROJECT_SETTINGS_TEMPLATE.read_text(encoding="utf-8")
    text = _render_conditionals(_render_item_loops(text, variables), variables)
    for key, value in variables.items():
        text = text.replace(f"{{{{ {key} }}}}", value)
    assert "{{" not in text
    assert "{%" not in text
    rendered = yaml.safe_load(text)
    assert isinstance(rendered, dict)
    return rendered


def _render_project_pyproject(
    *,
    addons_profile: str = "base",
    framework_source_path: str = "",
    framework: str = "source",
    framework_workspace: bool = False,
    include_arp: bool = False,
    repositories: tuple[dict[str, Any], ...] = (),
) -> tuple[str, dict[str, Any]]:
    """Render the project Python manifest enough for dependency contract tests."""

    variables = {
        "addons_profile": addons_profile,
        "framework": framework,
        "framework_source_path": framework_source_path,
        "framework_workspace": "true" if framework_workspace else "",
        "include_arp": "true" if include_arp else "",
        "repositories": json.dumps(list(repositories)),
        "project_name": "angee-local",
    }
    text = PROJECT_PYPROJECT_TEMPLATE.read_text(encoding="utf-8")
    text = _render_conditionals(_render_item_loops(text, variables), variables)
    for key, value in variables.items():
        text = text.replace(f"{{{{ {key} }}}}", value)
    assert "{{" not in text
    assert "{%" not in text
    return text, tomllib.loads(text)

# --- shared-body contract ------------------------------------------------------


def test_every_stack_renders_from_one_shared_body() -> None:
    """Every wrapper includes the single shared manifest body and shares its services."""

    assert SHARED_BODY.exists()
    # Copier resolves includes from the template root that holds copier.yml, never
    # the including file's dir or the `_subdirectory` copy root — so EVERY template
    # names `../_shared/`, the root's sibling; `_angee.include_root` lets them read it.
    for template, copier_path in (
        (DEV_TEMPLATE, DEV_COPIER), (LOCAL_TEMPLATE, LOCAL_COPIER), (STAGING_TEMPLATE, STAGING_COPIER),
    ):
        assert '{% include "../_shared/stack-body.yaml.jinja" %}' in template.read_text(encoding="utf-8")
        assert (_template_root(template) / "../_shared/stack-body.yaml.jinja").resolve() == SHARED_BODY
        include_root = yaml.safe_load(copier_path.read_text(encoding="utf-8"))["_angee"]["include_root"]
        assert SHARED_BODY.is_relative_to((copier_path.parent / include_root).resolve())

    for stack in (_render_dev_stack(), _render_dev_docker_stack(), _render_local_stack(), _render_staging_stack()):
        assert SHARED_SERVICES <= set(stack["services"])
        assert "template" not in stack  # The operator records it after rendering.


def test_every_stack_renders_shared_root_agent_instructions() -> None:
    """Every stack root renders the shared agent instructions, ending with the project host body."""

    # The stack overlay overwrites the project's root AGENTS.md, so the stack contract
    # ends by including the project host body the project template renders on its own.
    assert SHARED_AGENTS.read_text(encoding="utf-8").rstrip().endswith(
        '{% include "../../projects/_shared/AGENTS.md.jinja" %}'
    )
    assert _inline_includes(DEV_AGENTS_TEMPLATE).count("# Angee Project Host") == 1

    for agents_template, restart_job in (
        (DEV_AGENTS_TEMPLATE, "deps"), (LOCAL_AGENTS_TEMPLATE, "py-sync"), (STAGING_AGENTS_TEMPLATE, "deps"),
    ):
        include = f'{{% include "../_shared/AGENTS.md.jinja" with restart_job="{restart_job}" %}}'
        assert agents_template.read_text(encoding="utf-8").strip() == include

    for claude_template in (DEV_CLAUDE_TEMPLATE, LOCAL_CLAUDE_TEMPLATE, STAGING_CLAUDE_TEMPLATE):
        assert claude_template.is_symlink()
        assert claude_template.readlink() == Path("AGENTS.md")

    for copier_path in (DEV_COPIER, LOCAL_COPIER, STAGING_COPIER):
        copier = yaml.safe_load(copier_path.read_text(encoding="utf-8"))
        assert copier["_preserve_symlinks"] is True


def test_project_template_renders_root_agent_instructions() -> None:
    """A project root renders the shared project host body through one include."""

    body = PROJECT_SHARED_AGENTS.read_text(encoding="utf-8")
    assert "{% include" not in body  # included from two template roots: no nested include
    assert PROJECT_AGENTS_TEMPLATE.read_text(encoding="utf-8").strip() == '{% include "../_shared/AGENTS.md.jinja" %}'
    assert _inline_includes(PROJECT_AGENTS_TEMPLATE).strip() == body.strip()
    assert PROJECT_CLAUDE_TEMPLATE.is_symlink()
    assert PROJECT_CLAUDE_TEMPLATE.readlink() == Path("AGENTS.md")
    copier = yaml.safe_load(PROJECT_COPIER.read_text(encoding="utf-8"))
    assert copier["_preserve_symlinks"] is True
    assert PROJECT_SHARED_AGENTS.is_relative_to((PROJECT_COPIER.parent / copier["_angee"]["include_root"]).resolve())


# --- local (docker) contracts --------------------------------------------------


def test_local_stack_copier_contract() -> None:
    manifest = yaml.safe_load(LOCAL_COPIER.read_text(encoding="utf-8"))

    # frontend_mode / base_image are gone; framework + django_image replace them.
    assert "frontend_mode" not in manifest
    assert "base_image" not in manifest
    assert manifest["framework"]["default"] == "source"
    assert manifest["framework"]["choices"] == ["source", "baked"]
    assert manifest["django_image"]["default"] == "ghcr.io/ang-ee/django-angee-base:latest"
    assert manifest["caddy_image"]["default"] == "caddy:2.9-alpine"
    # 8090 ≠ the dev stack's 8080: side-by-side stacks must not share the
    # process-compose control port (a shared port lets one stack's down stop the other).
    assert manifest["process_compose_port"]["default"] == 8090


def test_local_django_source_mode_shares_one_held_environment() -> None:
    """Services consume the environment prepared once by the held py-sync job."""
    stack = _render_local_stack(framework="source")
    django = stack["services"]["django"]
    assert django["image"] == "ghcr.io/ang-ee/django-angee-base:latest"
    assert "uv sync" not in django["command"][-1]
    assert "exec uv run --no-sync python manage.py serve --host 0.0.0.0 --port 8000" in django["command"][-1]
    assert stack["jobs"]["py-sync"]["holds"] == ["django", *CELERY_SERVICES]
    assert stack["jobs"]["compose"]["holds"] == ["django", *CELERY_SERVICES]
    assert "exec uv sync --locked" in stack["jobs"]["py-sync"]["command"][-1]
    assert stack["jobs"]["provision"]["command"][-3:] == ["provision", "--wait-db", "60"]
    assert stack["jobs"]["provision"]["depends_on"] == ["compose", "postgres"]
    assert django["ready"] == DJANGO_READY
    assert stack["sources"]["framework"]["path"] == "sources/angee"
    for service_name in ("django", "celery-worker"):
        service = stack["services"][service_name]
        assert "PYTHONPATH" not in service["env"]
        assert "uv sync" not in " ".join(service["command"])
    assert stack["services"]["celery-worker"]["after"] == ["provision", "redis"]


def test_local_django_baked_mode_uses_the_shared_environment() -> None:
    stack = _render_local_stack(framework="baked")
    assert "framework" not in stack["sources"]
    assert "uv sync" not in " ".join(stack["services"]["django"]["command"])
    assert stack["jobs"]["provision"]["command"][-3:] == ["provision", "--wait-db", "60"]
    command = stack["jobs"]["frontend-build"]["command"][-1]
    assert '\"packages/*\",\"src/angee/*/web\"' in command
    assert "sources/angee" not in command


def test_local_project_uses_installed_metadata_for_addon_discovery() -> None:
    """Source checkouts become native distributions; settings contain only enabled roots."""
    for framework in ("source", "baked"):
        command = _render_local_stack(framework=framework)["jobs"]["frontend-build"]["command"][-1]
        subprocess.run(["sh", "-n", "-c", command], check=True, timeout=10)
        assert command.index("pnpm config set packages") < command.index(
            "if [ ! -f /opt/angee-project/pnpm-lock.yaml ]"
        )
        assert "pnpm install --lockfile-only --no-frozen-lockfile --lockfile-dir /opt/angee-project" in command
        assert "pnpm install --frozen-lockfile --lockfile-dir /opt/angee-project" in command
        assert "codegen" not in command
        settings = _render_project_settings(framework=framework, framework_source_path="sources/angee")
        assert "ANGEE_ADDON_DIRS" not in settings
        assert settings["COMPOSE_OUTPUT_DIR"] == "{BASE_DIR}/runtime"
        assert settings["COMPOSE_OUTPUT_MODULE"] == "runtime"


def test_local_stack_renders_single_caddy_frontend_ingress() -> None:
    stack = _render_local_stack()

    assert "vite" not in stack["services"]
    assert set(stack["jobs"]) == {"py-sync", "compose", "provision", "operator-schema", "frontend-build"}
    assert "frontend-build" not in stack["services"]
    assert "caddy" in stack["services"]
    assert "ports" not in stack["services"]["django"]
    assert stack["services"]["django"]["env"]["ANGEE_BUILTIN_MCP_URL"] == "http://django:8000/mcp"
    assert stack["persist"]["pgdata"]["subpath"] == "./data/pgdata"
    assert stack["services"]["postgres"]["mounts"] == ["bind://./data/pgdata:/var/lib/postgresql/data"]
    assert "redis" in stack["services"]
    assert stack["services"]["django"]["env"]["REDIS_URL"] == "redis://redis:6379/0"
    assert stack["services"]["django"]["env"]["CELERY_BROKER_URL"] == "redis://redis:6379/1"
    assert stack["services"]["celery-worker"]["command"][:7] == [
        "uv",
        "run",
        "--no-sync",
        "python",
        "manage.py",
        "celery",
        "worker",
    ]

    caddy = stack["services"]["caddy"]
    assert caddy["ports"] == ["5173:80"]
    assert caddy["after"] == ["frontend-build"]
    assert stack["services"]["django"]["after"] == ["provision", "caddy"]
    assert caddy["ready"] == {"http": {"port": 80, "path": "/"}}
    assert set(caddy["after"]) <= set(stack["services"]) | set(stack["jobs"])
    caddyfile_command = caddy["command"][-1]
    assert caddyfile_command.lstrip().startswith("cat >/etc/caddy/Caddyfile")
    assert "reverse_proxy django:8000" in caddyfile_command
    assert "uri strip_prefix /operator" in caddyfile_command
    assert "reverse_proxy operator:9000" in caddyfile_command
    assert "root * /srv/project/web/dist" in caddyfile_command
    assert "try_files {path} /index.html" in caddyfile_command

    frontend_command = stack["jobs"]["frontend-build"]["command"][-1]
    frontend_build = stack["jobs"]["frontend-build"]
    assert frontend_build["depends_on"] == ["compose", "operator-schema"]
    assert "../angee-project/sources/angee/packages/*" in frontend_command
    assert "../angee-project/sources/angee/src/angee/*/web" in frontend_command
    assert "../angee-project/src/*/*/web" in frontend_command
    assert frontend_build["mounts"] == ["source://app:/opt/angee-project"]
    assert "fs.cpSync" not in frontend_command
    assert "fs.symlinkSync" not in frontend_command
    assert "--filter ./../angee-project/web --fail-if-no-match run build" in frontend_command
    assert "tail -f /dev/null" not in frontend_command
    assert "runtime/schemas" not in frontend_command


def test_static_ingress_imports_the_composed_standalone_pages_ahead_of_django() -> None:
    """Every static ingress answers the composer's page routes first, from the one site root the app shares."""

    from angee.web.build import WebRuntime

    # The file the composer publishes, under the project's composed output in the ingress mount.
    snippet = next(path for path in WebRuntime((), dependencies={}).render_sources() if path.suffix == ".caddy")
    runtime = _render_project_settings()["COMPOSE_OUTPUT_DIR"].replace("{BASE_DIR}", "/srv/project")
    # A glob import only warns when nothing matches, so an ingress ahead of its composer still starts.
    imported = "/srv/project/runtime/web/pages.cadd?"
    assert fnmatch.fnmatchcase(f"{runtime}/{snippet.as_posix()}", imported)
    for stack in (
        _render_local_stack(),
        _render_staging_stack(),
        _render_dev_stack(_runtime_mode="docker", serve_mode="production"),
    ):
        frontend = stack["services"]["frontend" if "frontend" in stack["services"] else "caddy"]
        assert frontend["mounts"] == ["source://app:/srv/project"]
        site = _rendered_caddyfile(frontend).partition(":80 {")[2]
        root, pages, django, app = (
            site.index(directive)
            for directive in (
                "root * /srv/project/web/dist", f"import {imported}\n", "handle @django", "handle {",
            )
        )
        # The imported routes carry no root of their own: the site declares it once, ahead of every handler.
        assert root < pages < django < app
        assert site.count("root *") == 1


def test_static_ingress_caches_for_good_only_what_the_build_names_by_content() -> None:
    """The long-lived cache header reaches only an existing file under ``assets/`` whose name carries a hash."""

    for stack in (
        _render_local_stack(),
        _render_staging_stack(),
        _render_dev_stack(_runtime_mode="docker", serve_mode="production"),
    ):
        frontend = stack["services"]["frontend" if "frontend" in stack["services"] else "caddy"]
        lines = [line.strip() for line in _rendered_caddyfile(frontend).splitlines()]
        start = lines.index("@hashed {")
        # ``file``: a missing asset falls back to the app document, which must never be kept for a year.
        conditions = lines[start + 1 : lines.index("}", start)]
        assert conditions == [
            r"path_regexp ^/assets/.+-[A-Za-z0-9_-]{8}(\.[A-Za-z0-9]+)+$",
            r"not path_regexp -[a-z0-9_-]{8}(\.[A-Za-z0-9]+)+$",
            "not path *.html",
            "file",
        ]
        assert 'header @hashed Cache-Control "public, max-age=31536000, immutable"' in lines
        named, word = (re.compile(condition.rpartition("path_regexp ")[2]) for condition in conditions[:2])

        def kept(path: str) -> bool:
            return bool(named.search(path)) and not word.search(path) and not path.endswith(".html")

        # Vite writes all it emits under assets/ as <name>-<hash>.<ext>, the emission of a selected named asset too.
        # A precompressed sidecar is its source's name with one more extension, hashed exactly when its source is.
        for path in (
            "/assets/open-C37wqrGN.js", "/assets/index-BX1a2b3c.css", "/assets/inter-latin-400-normal-C38fXH4l.woff2",
            "/assets/en-D4_x-9Qa.json", "/assets/icon & mark-Zy98_-Ab.svg", "/assets/app-AbCd1234.js.map",
            "/assets/open-C37wqrGN.js.br", "/assets/open-C37wqrGN.js.gz",
        ):
            assert kept(path), path
        for path in (
            # Documents and the build's own manifests.
            "/", "/index.html", "/site.page.html", "/.vite/angee-pages.json", "/.vite/manifest.json",
            # A file rewritten in place under a stable name, at the root or under assets/: a sheet, a named asset.
            "/themes.css", "/assets/themes.css", "/runtime/web/themes.css", "/assets/icon.svg", "/favicon.svg",
            # A hand-named file whose tail is a word or a date, and a hash-shaped name outside assets/.
            "/assets/logo-inverted.svg", "/assets/chunk-settings.js", "/assets/report-20240115.pdf",
            "/assets/app-AbCd123.js", "/static/app-AbCd1234.js", "/pages/assets/app-AbCd1234.js",
            "/index.html.br", "/site.page.html.gz",
            # A real hash without an upper-case letter: not kept, the price of never keeping a word.
            "/assets/low-abcd1234.js",
            # A document is revalidated, whatever its name.
            "/assets/page-AbCd1234.html",
        ):
            assert not kept(path), path


def test_static_ingress_revalidates_documents_and_keeps_only_hashed_assets() -> None:
    """Documents answer the declared ``Cache-Control``; no response can carry it and the long-lived one."""

    from angee.web.build import INGRESS_DOCUMENT_CACHE_CONTROL

    assert INGRESS_DOCUMENT_CACHE_CONTROL == "no-cache"
    for stack in (
        _render_local_stack(),
        _render_staging_stack(),
        _render_dev_stack(_runtime_mode="docker", serve_mode="production"),
    ):
        frontend = stack["services"]["frontend" if "frontend" in stack["services"] else "caddy"]
        lines = [line.strip() for line in _rendered_caddyfile(frontend).splitlines()]
        start = lines.index("@document {")
        # A document: the root or an HTML file, or any path with no file, which falls back to the app document.
        assert lines[start + 1 : start + 6] == ["not {", "not path / *.html", "file", "}", "}"]
        assert lines[start + 6] == f"header @document Cache-Control {INGRESS_DOCUMENT_CACHE_CONTROL}"
        # Inside the app's own handler, ahead of its fallback: at the site level it would mark what Django answers.
        assert lines.index("handle {") < start < lines.index("try_files {path} /index.html")
        # The kept files exclude both arms of that rule (``not path *.html`` and ``file``), so the two never meet.
        hashed = lines[lines.index("@hashed {") + 1 : lines.index("}", lines.index("@hashed {"))]
        assert {"not path *.html", "file"} <= set(hashed)
        assert sorted(line for line in lines if "Cache-Control" in line) == sorted([
            'header @hashed Cache-Control "public, max-age=31536000, immutable"',
            f"header @document Cache-Control {INGRESS_DOCUMENT_CACHE_CONTROL}",
        ])


def test_static_ingress_serves_precompressed_sidecars_in_the_declared_order() -> None:
    """The template's own file server and the composed page routes read sidecars alike, brotli first."""

    from angee.web.build import INGRESS_PRECOMPRESSED

    assert INGRESS_PRECOMPRESSED == ("br", "zstd", "gzip")
    for stack in (
        _render_local_stack(),
        _render_staging_stack(),
        _render_dev_stack(_runtime_mode="docker", serve_mode="production"),
    ):
        frontend = stack["services"]["frontend" if "frontend" in stack["services"] else "caddy"]
        lines = [line.strip() for line in _rendered_caddyfile(frontend).splitlines()]
        # Its one file server: the app's, which also answers every built file by its own name.
        assert [line for line in lines if line.startswith("file_server")] == ["file_server {"]
        assert lines[lines.index("file_server {") + 1] == f"precompressed {' '.join(INGRESS_PRECOMPRESSED)}"
        # On-the-fly compression stays for a file without a sidecar.
        assert "encode zstd gzip" in lines


def test_static_ingress_sends_django_exactly_the_declared_paths() -> None:
    """The template cannot read Python, so its ``@django`` matcher is pinned to the list the page rule reads."""

    from angee.web.build import INGRESS_DJANGO_PATHS

    for stack in (
        _render_local_stack(),
        _render_staging_stack(),
        _render_dev_stack(_runtime_mode="docker", serve_mode="production"),
    ):
        frontend = stack["services"]["frontend" if "frontend" in stack["services"] else "caddy"]
        matchers = [
            line.strip() for line in _rendered_caddyfile(frontend).splitlines() if line.strip().startswith("@django ")
        ]
        assert matchers == [f"@django path {' '.join(INGRESS_DJANGO_PATHS)}"]


def test_local_stack_uses_operator_backed_addon_installer() -> None:
    """Containerized local stacks edit project files through the host operator."""

    manifest = yaml.safe_load(LOCAL_COPIER.read_text(encoding="utf-8"))
    chain_inputs = manifest["_angee"]["chain"][0]["inputs"]
    stack = _render_local_stack()

    assert chain_inputs["addon_installer_backend"] == "operator"
    assert chain_inputs["include_operator_installer"] is True
    assert "operator-token" in stack["secrets"]
    assert stack["services"]["django"]["env"]["ANGEE_OPERATOR_TOKEN"] == "${secret.operator-token}"
    # Docker mode containerizes the daemon: the token rides argv via the secret
    # substitution (compose env-file interpolation), and the stack root mounts at
    # its host-identical path so in-container compose writes agree with the host.
    operator = stack["services"]["operator"]
    assert operator["runtime"] == "container"
    assert operator["command"][-2:] == ["--token", "${secret.operator-token}"]
    assert "bind://.:${stack.root}" in operator["mounts"]
    assert "bind:///var/run/docker.sock:/var/run/docker.sock" in operator["mounts"]
    assert operator["ports"] == ["127.0.0.1:${ports.operator}:9000"]
    # Without an operator home the container carries no SSH material.
    assert "env" not in operator
    assert not any(".ssh" in mount for mount in operator["mounts"])


@pytest.mark.parametrize("render", ["local", "dev"])
def test_docker_operator_reads_the_stack_owner_ssh_at_its_home(render: str) -> None:
    """An operator home gives the daemon that literal HOME and its .ssh, read-only, at the same path."""

    home = "/home/deploy"
    stack = (
        _render_local_stack(operator_home=home) if render == "local" else _render_dev_docker_stack(operator_home=home)
    )
    operator = stack["services"]["operator"]

    assert operator["env"] == {"HOME": home}
    assert f"bind://{home}/.ssh:{home}/.ssh:ro" in operator["mounts"]
    assert "bind://.:${stack.root}" in operator["mounts"]


def test_operator_home_defaults_to_the_rendering_users_home() -> None:
    """Docker stacks give the operator SSH by default: a path input defaulting to ``~``, asked only for Docker."""

    for template in (LOCAL_TEMPLATE, DEV_TEMPLATE):
        questions = yaml.safe_load((template.parent.parent / "copier.yml").read_text())
        assert questions["operator_home"]["type"] == "path"
        assert questions["operator_home"]["default"] == "~"
        assert 'operator_home|first != "/"' in questions["operator_home"]["validator"]
    local = yaml.safe_load((LOCAL_TEMPLATE.parent.parent / "copier.yml").read_text())
    assert "when" not in local["operator_home"]  # the local stack always runs Docker
    dev = yaml.safe_load((DEV_TEMPLATE.parent.parent / "copier.yml").read_text())
    for declared in (dev["operator_home"], dev["_angee"]["inputs"]["operator_home"]):
        assert declared["when"] == "{{ runtime_mode == 'docker' }}"
        assert declared["default"] == "~"


def test_project_template_can_render_operator_addon_installer_settings() -> None:
    """The local stack can opt into the operator installer bridge at project render time."""

    settings = _render_project_settings(addon_installer_backend="operator", include_operator_installer=True)

    assert "angee.platform_integrate_operator" in settings["INSTALLED_APPS"]
    assert settings["ANGEE_ADDON_INSTALLER_BACKEND"] == "operator"


def test_project_template_names_browser_cookies_per_project() -> None:
    """Concurrent localhost projects must not share Django's cookie namespace."""

    settings = _render_project_settings()

    assert settings["SESSION_COOKIE_NAME"] == "angee-local_sessionid"
    assert settings["CSRF_COOKIE_NAME"] == "angee-local_csrftoken"


def test_project_template_defaults_to_local_addon_installer() -> None:
    """Plain generated projects keep the dev/local writer unless a stack opts in."""

    settings = _render_project_settings(addon_installer_backend="local", include_operator_installer=False)

    assert "angee.platform_integrate_operator" not in settings["INSTALLED_APPS"]
    assert "ANGEE_ADDON_INSTALLER_BACKEND" not in settings


def test_project_web_host_leaves_home_and_confinement_to_the_composed_shell() -> None:
    """App roots declare their home and ``ANGEE_UI.shell`` selects the app; the rendered host passes neither."""

    project = ROOT / "templates" / "projects" / "web"
    answers = yaml.safe_load((project / "copier.yml").read_text())
    template = (project / "template" / "{{ web_path }}" / "src" / "main.tsx.jinja").read_text()

    assert not {"home", "confine_to"} & answers.keys()
    assert "home:" not in template
    assert "confineTo" not in template


def test_project_web_host_route_owns_the_sign_in_url_and_mounts_the_default_page() -> None:
    """``auth.login`` spells the sign-in URL once; a fragment's hero brands ``IamLoginPage`` at runtime."""

    project = ROOT / "templates" / "projects" / "web"
    template = (project / "template" / "{{ web_path }}" / "src" / "main.tsx.jinja").read_text()

    assert 'name: "auth.login"' in template
    assert "component: IamLoginPage" in template
    assert "loginPath" not in template


def test_project_python_dependencies_use_native_package_metadata() -> None:
    """Fresh hosts install static meta requirements; explicit jobs compose runtime."""

    for overrides in ({}, {"addons_profile": "full", "framework_source_path": "workspaces/src/angee"}):
        rendered, project = _render_project_pyproject(**overrides)
        assert project["project"]["dependencies"]
        assert "dynamic" not in project["project"]
        assert "dependency-groups" not in project
        assert "hatch" not in project.get("tool", {})
        assert "cache-keys" not in project.get("tool", {}).get("uv", {})
        assert "angee-runtime" not in rendered
    _rendered, source = _render_project_pyproject(framework_source_path="workspaces/src/angee")
    assert source["tool"]["uv"]["sources"]["angee"] == {
        "path": "workspaces/src/angee", "editable": True,
    }


def test_project_template_addon_profiles_and_workspace_dirs() -> None:
    """Profiles select enabled roots; native package metadata supplies availability."""

    base = _render_project_settings()
    assert "example.notes" not in base["INSTALLED_APPS"]
    assert "angee.messaging_integrate_whatsapp" not in base["INSTALLED_APPS"]
    assert "angee.knowledge_integrate_notion" not in base["INSTALLED_APPS"]
    assert "angee.proposals_work" not in base["INSTALLED_APPS"]
    assert "angee.workflows_celery" not in base["INSTALLED_APPS"]
    assert "angee.workflows_messaging" not in base["INSTALLED_APPS"]
    assert "angee.webforms" not in base["INSTALLED_APPS"]
    assert "angee.webforms_messaging" not in base["INSTALLED_APPS"]
    assert "angee.iam_messaging" not in base["INSTALLED_APPS"]
    assert "ANGEE_ADDON_DIRS" not in base
    assert base["ANGEE_DATA_DIR"] == "{BASE_DIR}/data"

    full = _render_project_settings(addons_profile="full", framework_workspace=True)
    for app in (
        "angee.spaces",
        "angee.tags",
        "angee.brandkit",
        "angee.messaging_templates",
        "angee.iam_messaging",
        "angee.decisions_messaging",
        "angee.checklists",
        "angee.agents",
        "angee.knowledge",
        "angee.knowledge_integrate_notion",
        "angee.workflows_celery",
        "angee.workflows_messaging",
        "angee.work",
        "angee.intake",
        "angee.webforms",
        "angee.webforms_messaging",
        "angee.money",
        "angee.proposals",
        "angee.proposals_work",
        "angee.portfolio",
        "angee.storage_integrate_iphone",
        # Top-level bridge web fragments: CI typechecks them against the full profile's documents.
        "angee.messaging_integrate_whatsapp",
        "angee.messaging_integrate_telegram",
        "angee.messaging_integrate_discord",
        "example.notes",
    ):
        assert app in full["INSTALLED_APPS"]
    assert "angee.integrate_iphone" not in full["INSTALLED_APPS"]
    assert "ANGEE_ADDON_DIRS" not in full
    base_ws = _render_project_settings(framework_workspace=True)
    assert "ANGEE_ADDON_DIRS" not in base_ws
    arp = _render_project_settings(framework_workspace=True, include_arp=True)
    assert "ANGEE_ADDON_DIRS" not in arp
    assert not any(app.startswith("arp.") for app in arp["INSTALLED_APPS"])


FRAMEWORK_WEB_FRAGMENTS_OUTSIDE_FULL = {
    "angee.pm": "a deployment's choice: it rearranges the rail into one suite app, and authors no GraphQL documents",
}
"""Framework addons with a web fragment the ``full`` profile leaves out, each with why."""


def test_full_profile_composes_every_framework_web_fragment() -> None:
    """CI composes the ``full`` profile and typechecks every framework web fragment against its documents.

    Codegen emits a fragment's typed ``graphql()`` documents only when the composed
    host includes its addon, listed or required by a listed one; a fragment left out
    typechecks against ``graphql()``'s ``unknown`` fallback and fails CI. So every
    ``src/angee/<addon>/web`` is composed by the profile CI renders (the dev stack's
    chained answers), or exempt with a reason.
    """

    addons = ROOT / "src" / "angee"
    projects = {
        path.parent.name: tomllib.loads(path.read_text())["project"] for path in addons.glob("*/pyproject.toml")
    }
    app_of = {canonicalize_name(project["name"]): f"angee.{directory}" for directory, project in projects.items()}
    requires = {
        f"angee.{directory}": {
            app_of[name]
            for requirement in project.get("dependencies", ())
            if (name := canonicalize_name(Requirement(requirement).name)) in app_of
        }
        for directory, project in projects.items()
    }
    full = _render_project_settings(
        addons_profile="full",
        framework_workspace=True,
        include_operator_installer=True,
        addon_installer_backend="operator",
    )
    composed = set(full["INSTALLED_APPS"])
    pending = list(composed)
    while pending:
        for required in requires.get(pending.pop(), set()) - composed:
            composed.add(required)
            pending.append(required)
    fragments = {f"angee.{path.parent.parent.name}" for path in addons.glob("*/web/package.json")}

    assert sorted(fragments - composed - FRAMEWORK_WEB_FRAGMENTS_OUTSIDE_FULL.keys()) == []
    # An exemption names a fragment that exists and the profile still leaves out.
    assert sorted(FRAMEWORK_WEB_FRAGMENTS_OUTSIDE_FULL.keys() - (fragments - composed)) == []


STALE_MANAGE_PY = textwrap.dedent("""\
    import os
    import sys

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "angee.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)
    """)
"""A manage.py rendered before the framework owned the entrypoint: no attribution boundary."""


def _run_probe_command(tmp_path: Path, manage_source: str) -> subprocess.CompletedProcess[str]:
    """Run a one-shot command that captures a write through the given ``manage.py`` body."""

    (tmp_path / "manage.py").write_text(manage_source)
    addon_dir = tmp_path / "src"
    commands = addon_dir / "captureprobe" / "management" / "commands"
    commands.mkdir(parents=True)
    for package in (commands, commands.parent, commands.parent.parent):
        (package / "__init__.py").touch()
    (commands / "captureprobe.py").write_text(
        textwrap.dedent("""\
        from django.apps import apps
        from django.core.management.base import BaseCommand
        from rebac import system_context

        class Command(BaseCommand):
            requires_system_checks = []

            def handle(self, *args, **options):
                with system_context(reason="captureprobe.write"):
                    apps.get_model("notes", "Note").objects.create(title="Command write")
        """)
    )
    script = textwrap.dedent("""\
        import runpy
        import sys
        from pathlib import Path
        from django.apps import apps
        from django.conf import settings
        from django.core.management import call_command
        from tests.composed_host import boot

        root, target = map(Path, sys.argv[1:])
        boot(root, target / "runtime", [target / "src"], root_apps=["example.notes", "captureprobe"])
        settings.MIGRATION_MODULES = {config.label: None for config in apps.get_app_configs()}
        call_command("migrate", run_syncdb=True, interactive=False, verbosity=0, skip_checks=True)
        call_command("rebac", "sync", verbosity=0)
        sys.argv = [str(target / "manage.py"), "captureprobe"]
        runpy.run_path(sys.argv[0], run_name="__main__")
        Changeset = apps.get_model(settings.ANGEE_CHANGESET_MODEL)
        context = Changeset._base_manager.get()
        history = apps.get_model("notes", "Note").history.get()
        assert history.changeset_id == context.pk
        assert history.history_change_reason == context.change_reason == "manage.captureprobe"
        assert context.actor_ref == ""
        assert context.activity == "system"
        assert context.state == "closed"
        assert context.outcome == "success"
        """)
    env = dict(os.environ)
    env.pop("DJANGO_SETTINGS_MODULE", None)
    return subprocess.run(
        [sys.executable, "-c", script, str(ROOT), str(tmp_path)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_rendered_management_command_closes_its_changeset(tmp_path: Path) -> None:
    """A real one-shot command attributes its captured write through rendered manage.py."""

    rendered = render_project_entrypoint(ROOT, "manage.py", project_name="probe")
    assert "from angee.server.management import execute" in rendered
    result = _run_probe_command(tmp_path, rendered)
    assert result.returncode == 0, f"rendered management command failed:\n{result.stdout}\n{result.stderr}"


def test_unwrapped_management_command_refuses_unattributed_write(tmp_path: Path) -> None:
    """A command bypassing the native context boundary cannot capture an unattributed write."""

    result = _run_probe_command(tmp_path, STALE_MANAGE_PY)
    assert result.returncode != 0
    assert "ChangesetRequired" in result.stderr
    assert "A captured write requires an open changeset." in result.stderr


# --- dev (process) contracts ---------------------------------------------------


def test_dev_stack_declares_generated_graphql_type_dependencies() -> None:
    rendered = (
        DEV_PACKAGE_TEMPLATE.read_text(encoding="utf-8")
        .replace("{{ project_name }}", "example")
        .replace("{{ web_path }}", "web")
    )
    package = json.loads(rendered)
    assert package["dependencies"] == {
        "@angee/ui": "workspace:*",
        "@graphql-typed-document-node/core": "^3.2.0",
    }


def test_dev_stack_has_explicit_lifecycle_job_graph() -> None:
    """SDL producers precede Vite; only provision waits for the database."""
    for render in (_render_dev_stack, _render_dev_docker_stack):
        stack = render(celery_queues="reports")
        jobs = stack["jobs"]
        assert set(jobs) == {
            "deps", "declaration-check", "py-sync", "compose", "makemigrations", "provision", "operator-schema",
        }
        assert jobs["py-sync"]["holds"] == ["django", *CELERY_SERVICES, "celery-queues"]
        assert jobs["compose"]["holds"] == ["django", *CELERY_SERVICES, "celery-queues"]
        assert jobs["declaration-check"]["depends_on"] == ["deps"] and "holds" not in jobs["declaration-check"]
        assert jobs["py-sync"]["depends_on"] == ["declaration-check"]
        check = jobs["declaration-check"]["command"][-1]
        assert check.index("uv sync --locked --check") < check.index("manage.py compose --check") < check.index(
            "exec uv run --no-sync python manage.py check --tag resources --fail-level ERROR"
        )
        subprocess.run(["sh", "-n", "-c", check], check=True)
        assert jobs["compose"]["command"] == ["uv", "run", "--no-sync", "python", "manage.py", "compose", "--if-stale"]
        assert jobs["compose"]["depends_on"] == ["py-sync"]
        assert jobs["provision"]["command"] == [
            "uv", "run", "--no-sync", "python", "manage.py", "provision", "--wait-db", "60",
        ]
        assert jobs["provision"]["depends_on"] == (
            ["compose", "makemigrations", "postgres"] if jobs["provision"]["runtime"] == "container"
            else ["compose", "makemigrations"]
        )
        assert jobs["operator-schema"]["depends_on"] == ["operator", "compose"]
        assert "--frozen-lockfile" in " ".join(jobs["deps"]["command"])
        assert {"deps", "compose", "operator-schema"} <= set(stack["services"]["frontend"]["after"])
        assert stack["services"]["django"]["after"] == ["provision"]
        assert stack["services"]["celery-worker"]["after"][0] == "provision"
        sync = jobs["py-sync"]
        assert sync["env"]["ANGEE_DEPENDENCY_ACTION"] == "${inputs.action | default('sync')}"
        assert sync["env"]["ANGEE_DEPENDENCY_REQUIREMENT"] == "${inputs.requirement | default('')}"
        command = sync["command"][-1]
        assert command.index("exec uv sync --locked") < command.index("angee.platform_integrate_operator.preflight")
        subprocess.run(["sh", "-n", "-c", command], check=True)


def test_dev_stack_mounts_postgres_data_from_stack_root() -> None:
    stack = _render_dev_stack()

    assert stack["persist"]["pgdata"]["subpath"] == "./data/pgdata"
    assert stack["persist"]["app-data"]["subpath"] == "./data"
    assert stack["services"]["postgres"]["mounts"] == ["bind://./data/pgdata:/var/lib/postgresql/data"]
    assert stack["services"]["postgres"]["ports"] == ["${ports.postgres}:5432"]


@pytest.mark.parametrize(
    ("runtime_mode", "host", "port"),
    [("process", "127.0.0.1", 5433), ("docker", "host.docker.internal", 5544)],
)
def test_dev_stack_external_postgres_uses_server_without_stack_resources(
    runtime_mode: str, host: str, port: int
) -> None:
    stack = _render_dev_stack(
        _runtime_mode=runtime_mode,
        postgres_mode="external",
        postgres_host=host,
        postgres_port=port,
        postgres_user="app_role",
        postgres_db="app_db",
        celery_queues="reports,imports",
    )
    bundled = _render_dev_stack(_runtime_mode=runtime_mode, celery_queues="reports,imports")

    assert "postgres" not in stack["services"]
    assert "postgres" not in stack["ports"]
    assert "pgdata" not in stack["persist"]
    assert stack["secrets"]["db-password"] == {"required": True}
    assert "${ports.postgres}" not in json.dumps(stack)
    assert stack["jobs"]["provision"]["depends_on"] == ["compose", "makemigrations"]
    assert stack["services"]["redis"] == bundled["services"]["redis"]
    assert stack["ports"].get("redis") == bundled["ports"].get("redis")

    database_nodes = {
        (section, name): node["env"]
        for section in ("services", "jobs")
        for name, node in stack[section].items()
        if "DATABASE_URL" in (node.get("env") or {})
    }
    bundled_nodes = {
        (section, name)
        for section in ("services", "jobs")
        for name, node in bundled[section].items()
        if "DATABASE_URL" in (node.get("env") or {})
    }
    assert set(database_nodes) == bundled_nodes
    for (section, name), env in database_nodes.items():
        assert (
            env["DATABASE_URL"]
            == f"postgres://app_role:${{secret.db-password}}@{host}:{port}/app_db?connect_timeout=5&tcp_user_timeout=10000"
        )
        for key in ("REDIS_URL", "CACHE_URL", "CELERY_BROKER_URL"):
            assert env[key] == bundled[section][name]["env"][key]


@pytest.mark.parametrize("runtime_mode", ["process", "docker"])
def test_dev_stack_bundled_postgres_custom_role_and_database_agree(runtime_mode: str) -> None:
    stack = _render_dev_stack(
        _runtime_mode=runtime_mode,
        postgres_user="app_role",
        postgres_db="app_db",
        postgres_host="db.example.test",
        postgres_port=5544,
    )

    assert stack["services"]["postgres"]["env"] == {
        "POSTGRES_USER": "app_role",
        "POSTGRES_DB": "app_db",
        "POSTGRES_PASSWORD": "${secret.db-password}",
    }
    address = "127.0.0.1:${ports.postgres}" if runtime_mode == "process" else "postgres:5432"
    assert stack["services"]["django"]["env"]["DATABASE_URL"] == (
        f"postgres://app_role:${{secret.db-password}}@{address}/app_db?connect_timeout=5&tcp_user_timeout=10000"
    )
    assert stack["secrets"]["db-password"] == {"generated": True, "length": 32}
    assert "pgdata" in stack["persist"]
    if runtime_mode == "process":
        assert stack["ports"]["postgres"]["value"] == 5544


@pytest.mark.parametrize(
    ("runtime_mode", "host", "port"),
    [("process", "127.0.0.1", 6379), ("docker", "host.docker.internal", 6380)],
)
def test_dev_stack_external_redis_uses_server_without_stack_resources(runtime_mode: str, host: str, port: int) -> None:
    stack = _render_dev_stack(
        _runtime_mode=runtime_mode,
        redis_mode="external",
        redis_host=host,
        redis_port=port,
        redis_db=4,
        redis_broker_db=5,
        celery_queues="reports,imports",
    )
    bundled = _render_dev_stack(_runtime_mode=runtime_mode, celery_queues="reports,imports")

    assert "redis" not in stack["services"]
    assert "redis" not in stack["ports"]
    assert "${ports.redis}" not in json.dumps(stack)
    assert stack["services"]["postgres"] == bundled["services"]["postgres"]
    for name, node in {**stack["services"], **stack["jobs"]}.items():
        assert "redis" not in (node.get("after") or []), name
    redis_nodes = [
        node["env"]
        for section in ("services", "jobs")
        for node in stack[section].values()
        if "REDIS_URL" in (node.get("env") or {})
    ]
    assert len(redis_nodes) == len(
        [
            node
            for section in ("services", "jobs")
            for node in bundled[section].values()
            if "REDIS_URL" in (node.get("env") or {})
        ]
    )
    for env in redis_nodes:
        assert env["REDIS_URL"] == env["CACHE_URL"] == f"redis://{host}:{port}/4"
        assert env["CELERY_BROKER_URL"] == f"redis://{host}:{port}/5"


@pytest.mark.parametrize("runtime_mode", ["process", "docker"])
def test_dev_stack_bundled_redis_custom_databases(runtime_mode: str) -> None:
    stack = _render_dev_stack(_runtime_mode=runtime_mode, redis_db=2, redis_broker_db=3)

    address = "127.0.0.1:${ports.redis}" if runtime_mode == "process" else "redis:6379"
    assert "redis" in stack["services"]
    assert stack["services"]["django"]["env"]["REDIS_URL"] == f"redis://{address}/2"
    assert stack["services"]["django"]["env"]["CELERY_BROKER_URL"] == f"redis://{address}/3"


def test_dev_stack_external_postgres_and_redis_together() -> None:
    stack = _render_dev_stack(
        postgres_mode="external",
        postgres_user="app_role",
        postgres_db="app_db",
        redis_mode="external",
        redis_db=6,
        redis_broker_db=7,
    )

    assert {"postgres", "redis"}.isdisjoint(stack["services"])
    assert {"postgres", "redis"}.isdisjoint(stack["ports"])
    env = stack["services"]["django"]["env"]
    assert (
        env["DATABASE_URL"]
        == "postgres://app_role:${secret.db-password}@127.0.0.1:5433/app_db?connect_timeout=5&tcp_user_timeout=10000"
    )
    assert env["REDIS_URL"] == "redis://127.0.0.1:6379/6"
    assert env["CELERY_BROKER_URL"] == "redis://127.0.0.1:6379/7"


def test_dev_stack_runs_redis_and_celery_services() -> None:
    stack = _render_dev_stack()

    assert "redis" in stack["services"]
    assert stack["services"]["redis"]["ports"] == ["${ports.redis}:6379"]
    assert stack["services"]["django"]["env"]["REDIS_URL"] == "redis://127.0.0.1:${ports.redis}/0"
    assert stack["services"]["django"]["env"]["CELERY_BROKER_URL"] == "redis://127.0.0.1:${ports.redis}/1"
    assert stack["services"]["celery-worker"]["env"]["CELERY_BROKER_URL"] == "redis://127.0.0.1:${ports.redis}/1"
    assert "celery" in stack["services"]["celery-worker"]["command"]
    assert "worker" in stack["services"]["celery-worker"]["command"]


def test_dev_stack_ollama_is_opt_in_and_persistent() -> None:
    """The large shared Ollama service leaves no manifest entries until enabled."""

    manifest = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    assert manifest["enable_ollama"] == {
        "type": "bool",
        "default": False,
        "help": (
            "Run the shared Ollama container for local inference. Models are pulled manually "
            "and persist under the dev stack."
        ),
    }
    assert manifest["ollama_port"]["type"] == "int"
    assert manifest["ollama_port"]["default"] == 11434

    disabled = _render_dev_stack()
    assert "ollama" not in disabled["ports"]
    assert "ollama" not in disabled["persist"]
    assert "ollama" not in disabled["services"]
    assert "ollama" not in _render_local_stack()["services"]

    enabled = _render_dev_stack(enable_ollama=True, ollama_port="11435")
    assert enabled["ports"]["ollama"] == {"value": 11435, "export_env": "OLLAMA_PORT"}
    assert enabled["persist"]["ollama"] == {"subpath": "./data/ollama", "scope": "stack"}
    assert enabled["services"]["ollama"] == {
        "runtime": "container",
        "image": "ollama/ollama",
        "mounts": ["bind://./data/ollama:/root/.ollama"],
        "ports": ["${ports.ollama}:11434"],
    }


def test_dev_stack_keeps_the_process_only_frontend_services() -> None:
    stack = _render_dev_stack()

    assert "process_compose" in stack["ports"]
    assert "frontend" in stack["services"]
    assert "storybook" in stack["services"]
    assert "caddy" not in stack["services"]
    assert stack["services"]["frontend"]["command"] == ["pnpm", "--dir", "web", "dev"]
    assert stack["services"]["frontend"]["after"] == ["django", "operator", "deps", "compose", "operator-schema"]

    # Storybook runs in the STACK workspace (deps installed the monorepo
    # storybook package as a member) — a private install inside a slot would fork
    # dependency identities for every linked framework package.
    storybook = stack["services"]["storybook"]
    assert storybook["workdir"] == "source://app"
    assert "pnpm install" not in storybook["command"][-1]
    assert "exec pnpm --filter @angee/storybook dev --no-open" in storybook["command"][-1]


def test_dev_stack_runs_bare_uv_against_the_project_root_pyproject() -> None:
    """The project host IS the stack root; its pyproject owns framework resolution.

    The chained projects/web pyproject resolves the editable angee meta-distribution
    from the framework slot (postgres extra baked into the dep) and pins uv's cache to the
    stack-owned caches/uv — so every uv invocation is bare: no ``--project``, no
    ``--extra``, no UV_CACHE_DIR override, in any layout. Provision uses a shell
    only to dispatch the one-process prebuilt provision command.
    """

    stack = _render_dev_stack()  # operator-rewritten defaults

    assert stack["sources"]["app"]["path"] == "."
    assert stack["sources"]["framework"]["path"] == "workspaces/src/angee"
    provision = stack["jobs"]["provision"]
    assert provision["workdir"] == "source://app"
    assert provision["command"][:2] == ["uv", "run"]
    assert "--project" not in provision["command"][-1]
    assert "--extra" not in provision["command"][-1]
    assert "UV_CACHE_DIR" not in provision.get("env", {})

    for node in (
        stack["jobs"]["operator-schema"],
        stack["services"]["django"],
        stack["services"]["celery-worker"],
    ):
        assert node["workdir"] == "source://app"
        assert node["command"][:2] == ["uv", "run"]
        assert "--project" not in node["command"]
        assert "--extra" not in node["command"]
        assert "UV_CACHE_DIR" not in node.get("env", {})


def test_dev_stack_declares_the_framework_sources_and_the_src_workspace() -> None:
    """`angee dev` owns the whole bring-up: the manifest carries the source records
    and the src workspace declaration the two-command contract materializes."""

    stack = _render_dev_stack()

    assert set(stack["sources"]) == {"app", "framework", "angee"}
    assert stack["sources"]["angee"] == {
        "kind": "git",
        "repo": "https://github.com/ang-ee/angee-django.git",
        "default_ref": "main",
        "cache_path": "sources/angee",
    }

    assert stack["workspaces"]["src"] == {"template": "workspaces/src"}

    full = _render_dev_stack(addons_profile="full")
    assert set(full["sources"]) == {
        "app",
        "framework",
        "angee",
        "angee-messaging-bridges",
    }
    assert full["sources"]["angee-messaging-bridges"] == {
        "kind": "git",
        "repo": "https://github.com/ang-ee/angee-messaging-bridges.git",
        "default_ref": "main",
        "cache_path": "sources/angee-messaging-bridges",
    }

    # arpee is its own opt-in (a separate product repo): absent from base AND
    # full profiles, declared only by include_arp.
    arp = _render_dev_stack(include_arp=True)
    assert set(arp["sources"]) == {"app", "framework", "angee", "angee-arp"}
    assert arp["sources"]["angee-arp"]["repo"] == "https://github.com/ang-ee/angee-arp.git"
    assert arp["sources"]["angee-arp"]["cache_path"] == "sources/angee-arp"
    # The ARP clone URL is an answer, so a deployment's SSH remote
    # survives a stack update instead of reverting to the https default.
    ssh = _render_dev_stack(include_arp=True, arp_repo="git@github-example:org/repo.git")
    assert ssh["sources"]["angee-arp"]["repo"] == "git@github-example:org/repo.git"
    questions = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    assert questions["arp_repo"]["default"] == "https://github.com/ang-ee/angee-arp.git"
    assert questions["arp_repo"]["when"] == "{{ include_arp }}"

    # work_state_source names the .work slot's source; work_state_repo declares it.
    # Both set: the git source is rendered (location template-owned) AND bound.
    wired = _render_dev_stack(
        work_state_source="work-angee",
        work_state_repo="git@github.com:ang-ee/work-angee.git",
    )
    assert wired["workspaces"]["src"]["inputs"] == {"work_state_source": "work-angee"}
    # ...and every OTHER src-template workspace inherits the binding through the
    # stack's workspace_defaults, so `ws create --template src` needs no --input.
    # The same block always carries the stack's name as the workspace branch
    # prefix, so every workspace branch is `<stack>/<workspace>`.
    assert wired["workspace_defaults"] == {
        "workspaces/src": {"inputs": {"branch_prefix": "app", "work_state_source": "work-angee"}}
    }
    assert wired["sources"]["work-angee"] == {
        "kind": "git",
        "repo": "git@github.com:ang-ee/work-angee.git",
        "default_ref": "main",
        "cache_path": "sources/work/work-angee",
    }

    # work_state_ref overrides the source's default_ref.
    pinned = _render_dev_stack(
        work_state_source="work-angee",
        work_state_repo="git@github.com:ang-ee/work-angee.git",
        work_state_ref="trunk",
    )
    assert pinned["sources"]["work-angee"]["default_ref"] == "trunk"

    # Name only (repo left empty): the workspace binds the name, but the template
    # declares no source — the operator resolves it from a hand-declared source.
    name_only = _render_dev_stack(work_state_source="work-angee")
    assert name_only["workspaces"]["src"]["inputs"] == {"work_state_source": "work-angee"}
    assert name_only["workspace_defaults"] == {
        "workspaces/src": {"inputs": {"branch_prefix": "app", "work_state_source": "work-angee"}}
    }
    assert "work-angee" not in name_only["sources"]

    # Repo only (no name): nothing to key the source on, so no work-state wiring.
    repo_only = _render_dev_stack(work_state_repo="git@github.com:ang-ee/work-angee.git")
    assert "inputs" not in repo_only["workspaces"]["src"]
    # No work-state binding, but the branch-prefix default is unconditional.
    assert repo_only["workspace_defaults"] == {"workspaces/src": {"inputs": {"branch_prefix": "app"}}}
    assert set(repo_only["sources"]) == {"app", "framework", "angee"}

    # The local docker instance keeps its own source story (framework checkout at
    # sources/angee) — no framework git-source block, no workspace cut.
    local = _render_local_stack()
    assert set(local["sources"]) == {"app", "framework"}
    assert "workspaces" not in local
    assert "workspace_defaults" not in local


def test_dev_stack_shares_one_machine_wide_cache_per_repository() -> None:
    """sources_home moves every git cache to `<home>/<repository>` so all stacks
    on a machine cut worktrees from one clone; empty keeps per-stack caches.
    The stack name is always rendered as the workspace branch prefix so the
    shared cache never sees two stacks fighting over one branch name."""

    bare = _render_dev_stack()
    assert bare["sources"]["angee"]["cache_path"] == "sources/angee"
    assert bare["workspace_defaults"] == {"workspaces/src": {"inputs": {"branch_prefix": "app"}}}

    shared = _render_dev_stack(
        sources_home="/home/dev/sources",
        addons_profile="full",
        include_arp=True,
        work_state_source="work-angee",
        work_state_repo="git@github.com:ang-ee/work-angee.git",
    )
    assert shared["sources"]["angee"]["cache_path"] == "/home/dev/sources/angee-django"
    assert shared["sources"]["angee-messaging-bridges"]["cache_path"] == ("/home/dev/sources/angee-messaging-bridges")
    assert shared["sources"]["angee-arp"]["cache_path"] == "/home/dev/sources/angee-arp"
    assert shared["sources"]["work-angee"]["cache_path"] == "/home/dev/sources/work-angee"
    assert shared["workspace_defaults"]["workspaces/src"]["inputs"]["branch_prefix"] == "app"

    copier = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    assert copier["sources_home"]["type"] == "str"
    assert copier["sources_home"]["default"] == ""


@pytest.mark.parametrize("render", [_render_dev_stack, _render_dev_docker_stack])
def test_dev_stack_renders_vcs_and_slot_mode_only_when_they_name_jj(render: Any) -> None:
    """`vcs` and `slot_mode` default to what the stack rendered before they existed.

    `git` and `worktree` render no key: the manifest's `vcs` defaults to git in the
    operator, and the src template's own `slot_mode` default is worktree, so an
    existing stack re-renders unchanged and an operator older than `vcs` still
    loads it. `vcs: jj` makes every slot that names no mode (the src workspace's
    `.work`) a jj workspace; `slot_mode: jj` reaches the src template's code slots
    through workspace_defaults, so every src workspace, the declared one included,
    takes it without a per-workspace input.
    """

    bare = {"workspaces/src": {"inputs": {"branch_prefix": "app"}}}
    unset = render(vcs="", slot_mode="")
    for default in (render(), render(vcs="git", slot_mode="worktree")):
        assert default == unset
        assert "vcs" not in default
        assert default["workspace_defaults"] == bare
        assert default["workspaces"]["src"] == {"template": "workspaces/src"}

    vcs_only = render(vcs="jj")
    assert vcs_only["vcs"] == "jj"
    assert vcs_only["workspace_defaults"] == bare

    slot_only = render(slot_mode="jj")
    assert "vcs" not in slot_only
    assert slot_only["workspace_defaults"] == {
        "workspaces/src": {"inputs": {"branch_prefix": "app", "slot_mode": "jj"}}
    }
    assert slot_only["workspaces"]["src"] == {"template": "workspaces/src"}

    both = render(vcs="jj", slot_mode="jj")
    assert both["vcs"] == "jj"
    assert both["workspace_defaults"] == slot_only["workspace_defaults"]
    # Apart from the two keys, a jj stack is the git stack.
    assert {key: value for key, value in both.items() if key not in {"vcs", "workspace_defaults"}} == {
        key: value for key, value in unset.items() if key != "workspace_defaults"
    }


def test_dev_stack_slot_mode_sits_beside_the_work_state_binding() -> None:
    """slot_mode joins workspace_defaults; the declared src workspace binds only work state."""

    wired = _render_dev_stack(
        work_state_source="work-angee",
        work_state_repo="git@github.com:ang-ee/work-angee.git",
        vcs="jj",
        slot_mode="jj",
    )
    assert wired["vcs"] == "jj"
    assert wired["workspace_defaults"] == {
        "workspaces/src": {"inputs": {"branch_prefix": "app", "work_state_source": "work-angee", "slot_mode": "jj"}}
    }
    assert wired["workspaces"]["src"] == {"template": "workspaces/src", "inputs": {"work_state_source": "work-angee"}}
    # The work-state source stays a plain git source: vcs makes its slot a jj
    # workspace of the cache; the source record itself names no VCS.
    assert wired["sources"]["work-angee"] == {
        "kind": "git",
        "repo": "git@github.com:ang-ee/work-angee.git",
        "default_ref": "main",
        "cache_path": "sources/work/work-angee",
    }


def test_vcs_and_slot_mode_are_dev_stack_questions_matching_the_src_template() -> None:
    """Only the framework-dev stack asks; its slot_mode choices are the src template's."""

    dev = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    src = yaml.safe_load(SRC_WORKSPACE_COPIER.read_text(encoding="utf-8"))

    assert {key: dev["vcs"][key] for key in ("type", "default", "choices")} == {
        "type": "str",
        "default": "git",
        "choices": ["git", "jj"],
    }
    assert {key: dev["slot_mode"][key] for key in ("type", "default", "choices")} == src["slot_mode"]
    assert src["_angee"]["inputs"]["slot_mode"]["default"] == dev["slot_mode"]["default"] == "worktree"

    # The local instance declares no git source and no workspace, so neither
    # input would govern anything it renders.
    local = yaml.safe_load(LOCAL_COPIER.read_text(encoding="utf-8"))
    assert "vcs" not in local
    assert "slot_mode" not in local
    assert "vcs" not in _render_local_stack()


def test_dev_stack_docker_mode_is_containerized_framework_dev() -> None:
    """Docker mode keeps the framework roster with containerized lifecycle jobs."""

    stack = _render_dev_docker_stack()

    assert set(stack["sources"]) == {"app", "framework", "angee"}
    assert stack["sources"]["angee"]["kind"] == "git"
    assert stack["sources"]["framework"]["path"] == "workspaces/src/angee"
    assert stack["workspaces"]["src"] == {"template": "workspaces/src"}

    assert set(stack["jobs"]) == {
        "deps", "declaration-check", "py-sync", "compose", "makemigrations", "provision", "operator-schema",
    }
    operator_svc = stack["services"]["operator"]
    assert operator_svc["runtime"] == "container"
    assert operator_svc["image"] == "ghcr.io/ang-ee/angee-operator:latest"
    assert operator_svc["ports"] == ["${ports.operator}:9000"]
    assert "bind://.:${stack.root}" in operator_svc["mounts"]
    assert stack["services"]["django"]["env"]["ANGEE_OPERATOR_URL"] == "http://operator:9000"
    for name in ("django", "celery-worker", "frontend", "storybook"):
        assert stack["services"][name]["runtime"] == "container"

    django = stack["services"]["django"]
    django_command = django["command"][-1]
    assert "python manage.py runserver 0.0.0.0:8000" in django_command
    assert "angee provision" not in django_command
    assert "operator_schema" not in django_command
    assert stack["jobs"]["provision"]["depends_on"] == ["compose", "makemigrations", "postgres"]
    assert stack["jobs"]["operator-schema"]["depends_on"] == ["operator", "compose"]
    assert "codegen" not in stack["jobs"]
    assert (
        django["env"]["DATABASE_URL"]
        == "postgres://angee:${secret.db-password}@postgres:5432/angee?connect_timeout=5&tcp_user_timeout=10000"
    )
    assert django["env"]["ANGEE_OPERATOR_URL"] == "http://operator:9000"
    assert django["ready"] == DJANGO_READY
    assert django["after"] == ["provision"]
    celery_worker = stack["services"]["celery-worker"]
    assert celery_worker["command"][:7] == ["uv", "run", "--no-sync", "python", "manage.py", "celery", "worker"]
    assert celery_worker["after"] == ["provision", "redis"]

    frontend = stack["services"]["frontend"]
    assert frontend["image"] == "node:22-bookworm-slim"
    assert frontend["mounts"] == ["source://app:/app"]
    assert frontend["env"]["ANGEE_DJANGO_URL"] == "http://django:8000"
    frontend_command = frontend["command"][-1]
    assert frontend_command.startswith("corepack enable pnpm && exec pnpm --dir web dev")
    assert "pnpm install" not in frontend_command
    assert "runtime/schemas" not in frontend_command
    assert "codegen" not in frontend_command
    assert frontend["ready"] == FRONTEND_READY
    assert frontend["after"] == ["django", "deps", "compose", "operator-schema"]
    assert frontend["ports"] == ["${ports.ui}:5173"]
    assert "ANGEE_UI_ALLOWED_HOSTS" not in frontend["env"]

    storybook = stack["services"]["storybook"]
    assert storybook["image"] == "node:22-bookworm-slim"
    # Each container enables its own corepack shim — the frontend container's
    # `corepack enable` does not reach sibling containers.
    assert storybook["command"][-1].startswith("corepack enable pnpm;")
    assert "exec pnpm --filter @angee/storybook dev --no-open --host 0.0.0.0" in storybook["command"][-1]
    assert storybook["after"] == ["deps"]
    assert storybook["ports"] == ["${ports.storybook}:6006"]

    assert stack["ingress"] == {
        "type": "caddy",
        "routing": "path",
        "tls": "off",
        "domain": "localhost",
        "port": 80,
        "verify": "operator:9000",
    }
    # Like staging, a dev stack bootstraps its first administrator from a generated secret.
    assert stack["secrets"]["admin-password"] == {"generated": True, "length": 32}
    assert "ports" not in stack["services"]["postgres"]
    assert "ports" not in stack["services"]["redis"]
    assert stack["ports"]["ui"] == {"value": 5173, "export_env": "ANGEE_UI_PORT"}
    assert stack["ports"]["storybook"] == {"value": 6006, "export_env": "STORYBOOK_PORT"}


def test_readiness_is_owned_by_long_running_http_and_django_services() -> None:
    """Rendered commands delegate dependency waits to manifest readiness probes."""

    process = _render_dev_stack(celery_queues="whatsapp")
    framework = _render_dev_docker_stack(celery_queues="whatsapp")
    instance = _render_local_stack(celery_queues="whatsapp")

    for stack in (process, framework, instance):
        for command in _command_texts(stack):
            assert "waiting for" not in command.lower()
            assert "until [ -s" not in command
        for service in stack["services"].values():
            command = service.get("command", [])
            command_text = command if isinstance(command, str) else " ".join(map(str, command))
            assert "django_migrations" not in command_text

    assert process["services"]["django"]["ready"] == {
        "http": {"port": 8000, "path": "/health/ready"},
        **{key: value for key, value in DJANGO_READY.items() if key != "cmd"},
    }
    assert _render_dev_stack(django_port=9321)["services"]["django"]["ready"]["http"]["port"] == 9321
    for stack in (framework, instance):
        assert "manage.py" not in " ".join(stack["services"]["django"]["ready"]["cmd"])
    assert {name for name, service in framework["services"].items() if "ready" in service} == {
        "django",
        "frontend",
    }
    assert {name for name, service in instance["services"].items() if "ready" in service} == {
        "django",
        "caddy",
    }

    assert framework["services"]["django"]["ready"] == DJANGO_READY
    assert framework["services"]["frontend"]["ready"] == FRONTEND_READY
    assert instance["services"]["django"]["ready"] == DJANGO_READY

    for name in ("celery-worker", "celery-queues"):
        assert framework["services"][name]["after"] == ["provision", "redis"]
        assert instance["services"][name]["after"] == ["provision", "redis"]
    assert framework["services"]["frontend"]["after"] == ["django", "deps", "compose", "operator-schema"]
    assert framework["services"]["storybook"]["after"] == ["deps"]
    for name in ("playwright-server", "playwright-mcp"):
        assert framework["services"][name]["after"] == ["frontend"]
    assert instance["jobs"]["frontend-build"]["depends_on"] == ["compose", "operator-schema"]
    assert instance["services"]["caddy"]["after"] == ["frontend-build"]
    assert instance["services"]["django"]["after"] == ["provision", "caddy"]


def test_dev_stack_ingress_aliases_serve_further_hosts() -> None:
    """Alias host names join the edge site and the UI's allowed hosts."""

    stack = _render_dev_docker_stack(ingress_domain="dev.example.com", ingress_aliases="ap.example.com,crm.example.com")

    assert stack["ingress"]["domain"] == "dev.example.com"
    assert stack["ingress"]["aliases"] == ["ap.example.com", "crm.example.com"]
    frontend = stack["services"]["frontend"]
    assert frontend["env"]["ANGEE_UI_ALLOWED_HOSTS"] == "dev.example.com,ap.example.com,crm.example.com"
    assert stack["services"]["django"]["env"]["ANGEE_PUBLIC_ORIGIN"] == "https://dev.example.com"


def test_dev_stack_hostname_mode_secures_the_ux_ingress() -> None:
    """A public dev hostname routes the Docker UX through automatic edge TLS."""

    stack = _render_dev_docker_stack(ingress_domain="dev.example.com")

    assert stack["ingress"] == {
        "type": "caddy",
        "routing": "path",
        "tls": "auto",
        "domain": "dev.example.com",
        "verify": "operator:9000",
    }
    frontend = stack["services"]["frontend"]
    assert frontend["route"] == {"port": 5173, "path": "/", "auth": "none"}
    assert "ports" not in frontend
    assert frontend["env"]["ANGEE_UI_ALLOWED_HOSTS"] == "dev.example.com"
    assert stack["services"]["django"]["env"]["ANGEE_PUBLIC_ORIGIN"] == "https://dev.example.com"
    localhost_stack = _render_dev_docker_stack()
    assert "ANGEE_PUBLIC_ORIGIN" not in localhost_stack["services"]["django"]["env"]
    assert stack["services"]["playwright-server"]["route"] == {
        "port": 3100,
        "auth": "forward",
    }
    assert stack["services"]["playwright-mcp"]["route"] == {
        "port": 8931,
        "auth": "forward",
    }


def test_dev_stack_docker_mode_playwright_services_are_edge_routed() -> None:
    """Docker-mode Playwright endpoints are route-only and forward-authenticated."""

    stack = _render_dev_docker_stack()
    server = stack["services"]["playwright-server"]
    mcp = stack["services"]["playwright-mcp"]

    assert server["runtime"] == "container"
    assert server["image"] == "mcr.microsoft.com/playwright:v1.65.0-noble"
    assert server["route"] == {"port": 3100, "auth": "forward"}
    assert "ports" not in server
    assert server["workdir"] == "/app"
    assert server["mounts"] == ["source://app:/app"]
    assert server["command"] == [
        "./workspaces/src/angee/packages/e2e/node_modules/.bin/playwright",
        "run-server",
        "--host",
        "0.0.0.0",
        "--port",
        "3100",
    ]
    assert server["after"] == ["frontend"]

    assert mcp["runtime"] == "container"
    assert mcp["image"] == "mcr.microsoft.com/playwright/mcp:v0.0.76"
    assert mcp["route"] == {"port": 8931, "auth": "forward"}
    assert "ports" not in mcp
    assert mcp["mounts"] == ["bind://./data/playwright:/data/profile"]
    assert mcp["command"] == [
        "--headless",
        "--browser",
        "chromium",
        "--no-sandbox",
        "--host",
        "0.0.0.0",
        "--port",
        "8931",
        # The edge bearer is the gate; the MCP host check would reject the
        # ingress domain Host header on this route-only, never-published port.
        "--allowed-hosts",
        "*",
        "--user-data-dir",
        "/data/profile",
    ]
    assert stack["persist"]["playwright-profile"] == {
        "subpath": "./data/playwright",
        "scope": "stack",
    }

    workspace = _inline_includes(DEV_PNPM_WORKSPACE)
    framework_globs = (
        '  - "workspaces/src/angee/packages/*"',
        '  - "workspaces/src/angee/src/angee/*/web"',
    )
    full_profile_globs = (
        '  - "workspaces/src/angee/examples/src/*/*/web"',
        '  - "workspaces/src/angee/examples/e2e"',
    )
    guard_index = workspace.index('{% if addons_profile == "full" %}')
    assert all(workspace.index(glob) < guard_index for glob in framework_globs)
    assert all(workspace.index(glob) > guard_index for glob in full_profile_globs)


def test_dev_stack_chains_the_project_host_with_the_framework_slot() -> None:
    """The dev chain renders the host at the stack root wired to the src slots."""

    manifest = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    chain = manifest["_angee"]["chain"][0]

    assert chain["template"] == "../../projects/web"
    inputs = chain["inputs"]
    assert inputs["framework_source_path"] == "${inputs.framework_path}"
    assert inputs["addons_profile"] == "${inputs.addons_profile}"
    assert inputs["framework_workspace"] is True
    assert inputs["addon_installer_backend"] == "operator"
    assert inputs["include_operator_installer"] is True

    assert manifest["framework_path"]["default"] == "workspaces/src/angee"
    assert manifest["project_path"]["default"] == "."
    assert manifest["addons_profile"]["choices"] == ["base", "full"]
    assert manifest["addons_profile"]["default"] == "base"
    assert manifest["work_state_source"]["default"] == ""
    assert manifest["work_state_repo"]["default"] == ""
    assert manifest["work_state_ref"]["default"] == "main"

    defaults = {
        "runtime_mode": "process",
        "django_image": "ghcr.io/ang-ee/django-angee-base:latest",
        "node_image": "node:22-bookworm-slim",
        "playwright_image": "mcr.microsoft.com/playwright:v1.65.0-noble",
        "playwright_mcp_image": "mcr.microsoft.com/playwright/mcp:v0.0.76",
        "ingress_domain": "localhost",
    }
    for name, default in defaults.items():
        assert manifest[name]["type"] == "str"
        assert manifest[name]["default"] == default
        assert manifest["_angee"]["inputs"][name]["default"] == default
    assert manifest["runtime_mode"]["choices"] == ["process", "docker"]
    assert manifest["_angee"]["inputs"]["runtime_mode"]["choices"] == ["process", "docker"]
    assert "ensure" not in manifest["_angee"]

    # The stack root's `templates` symlink resolves name-based template refs from
    # the framework source slot (the `framework_path` default). Copier emits the
    # link verbatim, so it names that default rather than the source cache, whose
    # location moves with `sources_home`.
    assert DEV_TEMPLATES_SYMLINK.is_symlink()
    assert str(DEV_TEMPLATES_SYMLINK.readlink()) == manifest["framework_path"]["default"] + "/templates"


def test_uv_caches_are_stack_owned() -> None:
    """Every stack pins uv's cache inside the stack.

    The dev stack needs no override — the rendered project pyproject pins
    ``cache-dir = "caches/uv"`` which uv resolves against the job CWD (the stack
    root). The docker instance overrides UV_CACHE_DIR to the container path of
    the same stack-owned dir.
    """

    dev = _render_dev_stack()
    for name in ("django", "celery-worker"):
        assert "UV_CACHE_DIR" not in dev["services"][name]["env"]

    dev_docker = _render_dev_docker_stack()
    local = _render_local_stack()
    for stack, cache_path in ((dev_docker, "/app/caches/uv"), (local, "/opt/angee-project/caches/uv")):
        for name in ("django", "celery-worker"):
            assert stack["services"][name]["env"]["UV_CACHE_DIR"] == cache_path

    for gitignore_path in (LOCAL_STACK_GITIGNORE, DEV_STACK_GITIGNORE):
        assert "/caches/" in gitignore_path.read_text(encoding="utf-8")


def test_development_rendering_keeps_existing_serve_paths() -> None:
    for runtime in ("process", "docker"):
        stack = _render_dev_stack(_runtime_mode=runtime)
        assert "runserver" in " ".join(stack["services"]["django"]["command"])
        assert "frontend-build" not in stack["jobs"]
        assert "ANGEE_DB_POOL" not in stack["services"]["django"]["env"]
        assert "--workers" not in " ".join(stack["services"]["django"]["command"])
    local = _render_local_stack()
    assert local["services"]["django"]["runtime"] == "container"
    assert "--workers 1" in " ".join(local["services"]["django"]["command"])
    assert "ANGEE_DB_POOL" not in local["services"]["django"]["env"]
    assert local["services"]["caddy"]["after"] == ["frontend-build"]
    assert "/mcp /mcp/*" in local["services"]["caddy"]["command"][-1]
    assert "/acp/*" in local["services"]["caddy"]["command"][-1]


def test_serve_modes_cover_both_flavors_and_runtimes() -> None:
    """Production uses Docker; development retains both framework runtimes."""

    dev_copier = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    local_copier = yaml.safe_load(LOCAL_COPIER.read_text(encoding="utf-8"))
    for copier in (dev_copier, local_copier):
        assert copier["serve_mode"]["default"] == "development"
        assert copier["serve_mode"]["choices"] == ["development", "production"]
        assert copier["db_pool_max_size"]["default"] == 2
        assert copier["db_pool_timeout"]["default"] == 5
    assert dev_copier["runtime_mode"]["choices"] == ["process", "docker"]
    assert "runtime_mode" not in local_copier
    assert 'serve_mode == "production" and runtime_mode == "process"' in dev_copier["serve_mode"]["validator"]
    assert "Production serving requires runtime_mode: docker." in dev_copier["serve_mode"]["validator"]
    assert dev_copier["_angee"]["inputs"]["serve_mode"] == dev_copier["serve_mode"]
    assert dev_copier["_angee"]["inputs"]["serve_workers"] == dev_copier["serve_workers"]
    assert dev_copier["_angee"]["inputs"]["db_pool_max_size"] == dev_copier["db_pool_max_size"]
    assert dev_copier["_angee"]["inputs"]["db_pool_timeout"] == dev_copier["db_pool_timeout"]

    cases = (
        ("framework", "process", "development"),
        ("framework", "docker", "development"),
        ("framework", "docker", "production"),
        ("instance", "docker", "development"),
        ("instance", "docker", "production"),
    )
    for flavor, runtime_mode, serve_mode in cases:
        stack = (
            _render_dev_stack(_runtime_mode=runtime_mode, serve_mode=serve_mode)
            if flavor == "framework"
            else _render_local_stack(serve_mode=serve_mode)
        )
        django = stack["services"]["django"]
        command = " ".join(django["command"])
        assert "ANGEE_SERVE_MODE" not in django["env"]
        sync_command = stack["jobs"]["py-sync"]["command"][-1]
        assert "exec uv sync --locked" in sync_command
        # Only an instance installs non-editable: a framework stack's web build reads fragments from its slots.
        assert ("--no-editable" in sync_command) == (serve_mode == "production" and flavor == "instance")
        assert stack["jobs"]["compose"]["command"][-2:] == ["compose", "--if-stale"]
        if serve_mode == "production":
            assert "manage.py serve" in command
            assert "--workers 2 --production" in command
            assert "runserver" not in command
            assert django["env"]["ANGEE_DB_POOL"] == "true"
            assert django["env"]["ANGEE_DB_POOL_MAX_SIZE"] == "2"
            assert django["env"]["ANGEE_DB_POOL_TIMEOUT"] == "5"
            assert "ANGEE_DB_POOL" not in stack["services"]["celery-worker"]["env"]
            assert "ANGEE_DB_POOL" not in stack["jobs"]["provision"]["env"]
            frontend = stack["services"]["frontend" if flavor == "framework" else "caddy"]
            caddyfile = frontend["command"][-1]
            assert "file_server" in caddyfile
            assert "try_files {path} /index.html" in caddyfile
            assert "/mcp /mcp/*" in caddyfile
            assert "/acp/*" in caddyfile
            assert "@operator_graphql path /operator/graphql /operator/graphql/*" in caddyfile
            assert "uri strip_prefix /operator" in caddyfile
            assert "@operator_logs" not in caddyfile
            assert caddyfile.index("handle @operator_graphql") < caddyfile.index("handle {")
            assert "/operator/*" not in caddyfile
            assert frontend["after"][0] == "frontend-build"
            assert django["after"] == ["provision", "frontend" if flavor == "framework" else "caddy"]
            assert "--allowed-origin http://localhost:5173" in " ".join(stack["services"]["operator"]["command"])
            assert '--forwarded-allow-ips "$$TRUSTED_PROXY_CIDR"' in command
            if flavor == "framework":
                assert stack["jobs"]["frontend-build"]["depends_on"] == ["deps", "compose", "operator-schema"]
                assert "pnpm --dir web build" in " ".join(stack["jobs"]["frontend-build"]["command"])
        elif flavor == "framework":
            assert "runserver" in command
            assert "frontend-build" not in stack["jobs"]


def test_process_render_is_development_even_when_serve_validator_is_bypassed() -> None:
    assert _render_dev_stack(_runtime_mode="process", serve_mode="production") == _render_dev_stack(
        _runtime_mode="process",
        serve_mode="development",
    )


@pytest.mark.parametrize("application", ("angee.server.application", "custom.asgi.application"))
def test_production_serve_workers_use_configured_app_cpu_count_and_reject_one(
    monkeypatch: pytest.MonkeyPatch, settings: Any, application: str,
) -> None:
    from django.core.management.base import CommandError

    from angee.server.management.commands import serve

    settings.ASGI_APPLICATION = application
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(serve.os, "cpu_count", lambda: 8)
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.append({"app": app, **kwargs}))
    options = {
        "require_provisioned": False, "workers": 0, "production": True, "host": "0.0.0.0",
        "port": 8000, "forwarded_allow_ips": "10.0.0.2",
    }
    serve.Command().handle(**options)
    module, _, attribute = application.rpartition(".")
    assert started[0]["app"] == f"{module}:{attribute}"
    assert started[0]["workers"] == 8
    assert started[0]["forwarded_allow_ips"] == "10.0.0.2"
    with pytest.raises(CommandError, match="at least two"):
        serve.Command().handle(**{**options, "workers": 1})


def test_production_pool_inputs_reach_only_django() -> None:
    stack = _render_dev_stack(
        _runtime_mode="docker",
        serve_mode="production",
        db_pool_max_size=3,
        db_pool_timeout=7,
    )
    assert stack["services"]["django"]["env"]["ANGEE_DB_POOL_MAX_SIZE"] == "3"
    assert stack["services"]["django"]["env"]["ANGEE_DB_POOL_TIMEOUT"] == "7"
    assert all("ANGEE_DB_POOL" not in job["env"] for job in stack["jobs"].values() if "env" in job)
    assert "ANGEE_DB_POOL" not in stack["services"]["celery-worker"]["env"]


def test_public_production_frontend_routes_after_operator_graphql() -> None:
    stack = _render_dev_stack(
        _runtime_mode="docker",
        serve_mode="production",
        ingress_domain="app.example.test",
    )
    frontend = stack["services"]["frontend"]
    assert frontend["route"] == {"port": 80, "path": "/", "auth": "none"}
    assert "ports" not in frontend
    assert "--allowed-origin https://app.example.test" in " ".join(stack["services"]["operator"]["command"])
    assert stack["services"]["django"]["env"]["ANGEE_PUBLIC_ORIGIN"] == "https://app.example.test"
    command = frontend["command"][-1]
    assert command.index("handle @operator_graphql") < command.index("handle {")
    assert "reverse_proxy django:8000" in command
    caddyfile = _rendered_caddyfile(frontend)
    assert "trusted_proxies static 192.0.2.0/24 198.51.100.0/24\n    trusted_proxies_strict" in caddyfile
    assert "until EDGE_IP=$$(getent hosts edge" in command
    assert "EDGE_PROXY_CIDRS=$$(ip -4 route | awk" in command
    assert 'sed -i "s|EDGE_PROXY_CIDRS|$$EDGE_PROXY_CIDRS|"' in command
    assert "header_up X-Forwarded-For {client_ip}" in caddyfile
    assert "header_up X-Forwarded-Proto" not in caddyfile


def test_forwarded_headers_reach_django_without_client_spoofing() -> None:
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    stack = _render_dev_stack(
        _runtime_mode="docker",
        serve_mode="production",
        ingress_domain="app.example.test",
    )
    command = stack["services"]["django"]["command"][-1]
    assert 'socket.gethostbyname("frontend")' in command
    assert 'open("/proc/net/route")' in command
    match = re.search(r'--forwarded-allow-ips "([^"]+)"', command)
    assert match is not None
    assert match.group(1) == "$$TRUSTED_PROXY_CIDR"
    trusted = match.group(1).replace("$$TRUSTED_PROXY_CIDR", "192.0.2.0/24")
    caddyfile = _rendered_caddyfile(stack["services"]["frontend"])
    assert "trusted_proxies_strict" in caddyfile
    assert "header_up X-Forwarded-For {client_ip}" in caddyfile

    seen: list[tuple[tuple[str, int] | None, str]] = []

    async def app(scope: Scope, _receive: ASGIReceiveCallable, _send: ASGISendCallable) -> None:
        if scope["type"] != "lifespan":
            seen.append((scope["client"], scope["scheme"]))

    async def receive() -> HTTPRequestEvent:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message: ASGISendEvent) -> None:
        pass

    middleware = ProxyHeadersMiddleware(app, trusted_hosts=trusted)
    for peer, forwarded_for, forwarded_proto in (
        ("192.0.2.20", "203.0.113.8", "https"),
        ("192.0.2.21", "198.51.100.9, 203.0.113.8", "https"),
        ("198.51.100.9", "198.51.100.9", "https"),
    ):
        scope: HTTPScope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "root_path": "",
            "server": None,
            "client": (peer, 4123),
            "scheme": "http",
            "headers": [
                (b"x-forwarded-for", forwarded_for.encode()),
                (b"x-forwarded-proto", forwarded_proto.encode()),
            ],
        }
        asyncio.run(middleware(scope, receive, send))
    assert seen == [
        (("203.0.113.8", 0), "https"),
        (("203.0.113.8", 0), "https"),
        (("198.51.100.9", 4123), "http"),
    ]


def test_provision_delegates_capability_steps_to_native_hooks() -> None:
    """The stack schedules provision; resources and IAM own their hook policies."""
    for mode in ("development", "production"):
        command = _render_dev_stack(_runtime_mode="docker", serve_mode=mode)["jobs"]["provision"]["command"]
        assert command == ["uv", "run", "--no-sync", "python", "manage.py", "provision", "--wait-db", "60"]


def test_localhost_production_frontend_needs_no_edge_lookup() -> None:
    stack = _render_dev_stack(_runtime_mode="docker", serve_mode="production")
    command = stack["services"]["frontend"]["command"][-1]
    assert "getent hosts edge" not in command
    assert "trusted_proxies" not in command
    assert "header_up X-Forwarded-For {client_ip}" in command


def test_stack_root_installs_with_the_framework_pnpm() -> None:
    """A container job's Corepack takes pnpm from the stack root's packageManager, the framework's own.

    Without it Corepack downloads the latest pnpm, whose patch parser refused the
    framework's patched dependencies (pnpm 12 on the first staging boot).
    """

    framework = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["packageManager"]
    rendered = json.loads(
        DEV_PACKAGE_TEMPLATE.read_text(encoding="utf-8").replace("{{ project_name }}", "example")
    )
    assert rendered["packageManager"] == framework
    include = '{% include "../dev/template/package.json.jinja" %}'
    assert STAGING_PACKAGE_TEMPLATE.read_text(encoding="utf-8").strip() == include


def test_playwright_image_matches_e2e_lock_version() -> None:
    lock = yaml.safe_load(PNPM_LOCK.read_text(encoding="utf-8"))
    version = lock["importers"]["packages/e2e"]["devDependencies"]["@playwright/test"]["version"]
    image = f"mcr.microsoft.com/playwright:v{version}-noble"
    copier = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    assert copier["playwright_image"]["default"] == image
    assert copier["_angee"]["inputs"]["playwright_image"]["default"] == image


def test_every_stack_leases_its_process_compose_control_port() -> None:
    """All three cells declare ports.process_compose — the operator daemon is a
    runtime:local service in every mode, and a stack without an explicit lease
    falls back to the proccompose backend's shared default port, letting one
    stack's `angee down` tear down its neighbor's local processes (observed live:
    a docker-mode scratch stack stopped the resident dev stack's django/vite)."""

    assert _render_dev_stack()["ports"]["process_compose"]["value"] == 8080
    assert _render_dev_docker_stack()["ports"]["process_compose"]["value"] == 8080
    assert _render_local_stack()["ports"]["process_compose"]["value"] == 8090


def test_secret_key_is_mode_invariant() -> None:
    """Both modes declare the secret-key secret and run Django on it.

    Encrypted-at-rest fields (angee EncryptedField) derive their Fernet key
    from SECRET_KEY, so re-rendering a stack from process to docker (or back)
    must never rotate the effective key: both modes declare the same generated
    `secret-key` (the env-file backend reuses the existing .env value) and pin
    YAMLCONF_SECRET_KEY on every Django-running node.
    """

    dev = _render_dev_stack()
    dev_docker = _render_dev_docker_stack()
    local = _render_local_stack()
    assert "secret-key" in dev["secrets"]
    assert "secret-key" in dev_docker["secrets"]
    assert "secret-key" in local["secrets"]
    for stack in (dev, dev_docker, local):
        for name in ("django", "celery-worker"):
            assert stack["services"][name]["env"]["YAMLCONF_SECRET_KEY"] == "${secret.secret-key}"
    assert dev["jobs"]["provision"]["env"]["YAMLCONF_SECRET_KEY"] == "${secret.secret-key}"


def test_python_nodes_share_runtime_environment_and_restart_entry() -> None:
    """Every Python job/service receives the shared operator and application environment."""

    for stack, restart_job in (
        (_render_dev_stack(), "deps"),
        (_render_dev_docker_stack(), "deps"),
        (_render_local_stack(), "py-sync"),
    ):
        nodes = [
            stack["jobs"]["provision"],
            stack["jobs"]["operator-schema"],
            stack["services"]["django"],
            stack["services"]["celery-worker"],
        ]
        for node in nodes:
            assert node["env"]["ANGEE_OPERATOR_RESTART_JOB"] == restart_job
            assert node["env"]["ANGEE_OPERATOR_TOKEN"] == "${secret.operator-token}"
            assert node["env"]["YAMLCONF_SECRET_KEY"] == "${secret.secret-key}"


def test_stack_agent_instructions_name_the_rendered_restart_job() -> None:
    """The root AGENTS.md restart command runs the job the manifest declares as the restart entry."""

    for agents_template, stack in (
        (DEV_AGENTS_TEMPLATE, _render_dev_stack()),
        (LOCAL_AGENTS_TEMPLATE, _render_local_stack()),
    ):
        match = re.search(r'with restart_job="([^"]+)"', agents_template.read_text(encoding="utf-8"))
        assert match is not None, agents_template
        restart_job = match.group(1)
        assert restart_job in stack["jobs"]
        assert stack["services"]["django"]["env"]["ANGEE_OPERATOR_RESTART_JOB"] == restart_job


def test_dev_stack_keeps_absolute_source_paths_verbatim() -> None:
    """Absolute copier inputs are kept as-is (neither `../`-prefixed nor collapsed)."""

    stack = _render_dev_stack(project_path="/srv/project", framework_path="/opt/angee")

    assert stack["sources"]["app"]["path"] == "/srv/project"
    assert stack["sources"]["framework"]["path"] == "/opt/angee"
    # The rendered pyproject (whose framework_source_path follows framework_path)
    # owns resolution even for an external checkout — commands stay bare `uv run`.
    assert stack["jobs"]["provision"]["command"][:2] == ["uv", "run"]
    assert "--project" not in stack["jobs"]["provision"]["command"][-1]


def test_dev_stack_keeps_stack_answers_separate_from_workspace_answers() -> None:
    for path in (DEV_COPIER, STAGING_COPIER, LOCAL_COPIER):
        assert yaml.safe_load(path.read_text(encoding="utf-8"))["_answers_file"] == ".copier-answers.stack.yml"
    for path in (PROJECT_COPIER, SRC_WORKSPACE_COPIER):
        assert yaml.safe_load(path.read_text(encoding="utf-8"))["_answers_file"] == ".copier-answers.yml"


def test_dev_stack_prunes_dead_playwright_inputs() -> None:
    """Playwright returns as Docker-mode services, never host-port/browser inputs."""

    manifest = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))

    assert "playwright_port" not in manifest
    assert "playwright_browser" not in manifest
    assert "process_compose_port" in manifest


def test_stack_answer_files_are_ignored_where_stacks_overlay_project_roots() -> None:
    for path in (ROOT_GITIGNORE, PROJECT_GITIGNORE, LOCAL_STACK_GITIGNORE, DEV_STACK_GITIGNORE):
        assert "/.copier-answers.stack.yml" in path.read_text(encoding="utf-8")


def test_dev_stack_local_processes_do_not_depend_on_container_services() -> None:
    stack = _render_dev_stack()

    container_services = {name for name, service in stack["services"].items() if service.get("runtime") == "container"}
    local_processes = stack.get("jobs", {}) | {
        name: service for name, service in stack["services"].items() if service.get("runtime") == "local"
    }

    for name, process in local_processes.items():
        dependencies = set(process.get("depends_on", [])) | set(process.get("after", []))
        assert not dependencies & container_services, name


@pytest.mark.parametrize(
    "render",
    [_render_dev_stack, _render_dev_docker_stack, _render_local_stack, _render_staging_stack],
)
@pytest.mark.parametrize("optional_workers", [False, True])
def test_celery_shutdown_by_role(render, optional_workers: bool) -> None:
    stack = render(celery_queues="reports", celery_workflow_concurrency=2) if optional_workers else render()
    services = stack["services"]
    grace = {
        "celery-worker": "60s",
        "celery-control": "30s",
        "celery-beat": "10s",
        "celery-agents": "60s",
    }
    if optional_workers:
        grace.update({"celery-workflows": "60s", "celery-queues": "70s"})
    for name, service in services.items():
        if name in grace and render is _render_dev_stack:
            assert service["stop_parent_only"] is True
        else:
            assert "stop_parent_only" not in service
    assert {name: svc["stop_grace_period"] for name, svc in services.items() if name.startswith("celery-")} == grace


def test_celery_queues_share_one_queue_worker_in_both_modes() -> None:
    """`celery_queues` renders one `celery-queues` worker that consumes every entry.

    The queue worker inherits the celery block's env/command owner (no duplicated
    stack facts) and isolates long-lived addon tasks on a threads pool: `-Q <queues>`
    is the routing contract an addon like messaging_integrate_whatsapp dispatches to.
    A live session holds one thread, so the pool keeps 8 threads per queue while the
    app loads once. A blank input (the default) renders no extra service.
    """

    for render in (_render_dev_stack, _render_dev_docker_stack, _render_local_stack):
        stack = render()
        assert {name for name in stack["services"] if name.startswith("celery-")} == set(CELERY_SERVICES)

    dev = _render_dev_stack(celery_queues="whatsapp")
    dev_service = dev["services"]["celery-queues"]
    assert dev_service["runtime"] == "local"
    command = dev_service["command"]
    assert command[command.index("-Q") + 1] == "whatsapp"
    assert command[command.index("--pool") + 1] == "threads"
    assert command[command.index("--concurrency") + 1] == "8"
    # Queue workers never embed beat: one scheduler per stack.
    assert "--beat" not in command
    assert dev_service["env"] == {
        **dev["services"]["celery-worker"]["env"],
        "ANGEE_JOB_ROLE": "queues",
        "ANGEE_JOBS_STOP_GRACE": "70",
    }

    dev_docker = _render_dev_docker_stack(celery_queues="whatsapp")
    dev_docker_service = dev_docker["services"]["celery-queues"]
    assert dev_docker_service["runtime"] == "container"
    assert dev_docker_service["command"] == command
    assert dev_docker_service["env"] == {
        **dev_docker["services"]["celery-worker"]["env"],
        "ANGEE_JOB_ROLE": "queues",
        "ANGEE_JOBS_STOP_GRACE": "70",
    }

    local = _render_local_stack(celery_queues="whatsapp")
    local_service = local["services"]["celery-queues"]
    assert local_service["runtime"] == "container"
    assert local_service["command"] == command
    assert local_service["image"] == local["services"]["celery-worker"]["image"]

    # More queues join the same worker with 8 threads each; the shared worker stays untouched.
    five = _render_dev_stack(celery_queues="whatsapp,telegram,signal,matrix,discord")
    assert {name for name in five["services"] if name.startswith("celery-")} == {*CELERY_SERVICES, "celery-queues"}
    command = five["services"]["celery-queues"]["command"]
    assert command[command.index("-Q") + 1] == "whatsapp,telegram,signal,matrix,discord"
    assert command[command.index("--concurrency") + 1] == "40"


_BACKEND_DSN = "https://backend@sentry.example.invalid/1"
_WEB_DSN = "https://web@sentry.example.invalid/2"


def _env_nodes(stack: dict[str, Any], key: str) -> dict[str, dict[str, str]]:
    """Every service or job whose environment carries ``key``, by name."""

    return {
        name: node["env"]
        for section in ("services", "jobs")
        for name, node in stack[section].items()
        if key in (node.get("env") or {})
    }


@pytest.mark.parametrize(
    "stack",
    [
        pytest.param(lambda: _render_dev_stack(), id="dev-process"),
        pytest.param(lambda: _render_dev_stack(_runtime_mode="docker"), id="dev-docker"),
        pytest.param(lambda: _render_dev_stack(_runtime_mode="docker", serve_mode="production"), id="dev-production"),
        pytest.param(lambda: _render_local_stack(serve_mode="production"), id="local"),
    ],
)
def test_empty_sentry_dsns_render_no_error_reporting(stack: Any) -> None:
    rendered = json.dumps(stack())

    assert "SENTRY" not in rendered


_PUBLIC_INGRESS = "site.example.test"
_LOCALHOST_ORIGIN = "http://localhost:5173"


@pytest.mark.parametrize("sentry", ["", _WEB_DSN])
@pytest.mark.parametrize(
    ("render", "section", "service", "origin"),
    [
        pytest.param(
            lambda **inputs: _render_dev_stack(**inputs), "services", "frontend", _LOCALHOST_ORIGIN, id="dev-process",
        ),
        pytest.param(
            lambda **inputs: _render_dev_stack(ingress_domain=_PUBLIC_INGRESS, **inputs),
            "services", "frontend", f"https://{_PUBLIC_INGRESS}", id="dev-process-public",
        ),
        pytest.param(
            lambda **inputs: _render_dev_stack(_runtime_mode="docker", **inputs),
            "services", "frontend", None, id="dev-docker",
        ),
        pytest.param(
            lambda **inputs: _render_dev_stack(_runtime_mode="docker", ingress_domain=_PUBLIC_INGRESS, **inputs),
            "services", "frontend", f"https://{_PUBLIC_INGRESS}", id="dev-docker-public",
        ),
        pytest.param(
            lambda **inputs: _render_dev_stack(_runtime_mode="docker", serve_mode="production", **inputs),
            "jobs", "frontend-build", None, id="framework-build",
        ),
        # Staging on localhost may serve without DEBUG, where an http origin is refused (angee.E051).
        pytest.param(
            lambda **inputs: _render_staging_stack(ingress_domain="localhost", **inputs),
            "jobs", "frontend-build", None, id="framework-build-staging-localhost",
        ),
        pytest.param(
            lambda **inputs: _render_staging_stack(ingress_domain=_PUBLIC_INGRESS, **inputs),
            "jobs", "frontend-build", f"https://{_PUBLIC_INGRESS}", id="framework-build-staging",
        ),
        # No shipped instance wrapper renders a public ingress: local pins localhost.
        pytest.param(
            lambda **inputs: _render_local_stack(serve_mode="production", **inputs),
            "jobs", "frontend-build", None, id="instance-build-local",
        ),
    ],
)
def test_public_origin_reaches_python_and_one_frontend_independently_of_sentry(
    render: Any, section: str, service: str, origin: str | None, sentry: str,
) -> None:
    # The renderer also refuses a blank line in each frontend env block for every origin/Sentry pair.
    stack = render(sentry_web_dsn=sentry)
    assert ("VITE_SENTRY_DSN" in (stack[section][service].get("env") or {})) == bool(sentry)
    carriers = _env_nodes(stack, "ANGEE_PUBLIC_ORIGIN")
    if origin is None:
        assert not carriers
    else:
        # Python and the frontend that writes the static head; never the operator, storybook or static frontend.
        assert set(carriers) == {*_env_nodes(stack, "DATABASE_URL"), service}
        assert {environment["ANGEE_PUBLIC_ORIGIN"] for environment in carriers.values()} == {origin}


@pytest.mark.parametrize(
    ("render", "environment"),
    [
        (lambda **inputs: _render_dev_stack(**inputs), "development"),
        (lambda **inputs: _render_dev_stack(_runtime_mode="docker", **inputs), "development"),
        (lambda **inputs: _render_dev_stack(_runtime_mode="docker", serve_mode="production", **inputs), "production"),
        (lambda **inputs: _render_local_stack(serve_mode="production", **inputs), "production"),
    ],
    ids=["dev-process", "dev-docker", "dev-production", "local"],
)
def test_sentry_dsns_reach_python_processes_and_the_spa(render: Any, environment: str) -> None:
    stack = render(sentry_dsn=_BACKEND_DSN, sentry_web_dsn=_WEB_DSN)

    python_nodes = _env_nodes(stack, "DATABASE_URL")
    assert python_nodes
    for name, env in python_nodes.items():
        assert (env["SENTRY_DSN"], env["SENTRY_ENVIRONMENT"]) == (_BACKEND_DSN, environment), name
        assert "VITE_SENTRY_DSN" not in env, name

    web_nodes = _env_nodes(stack, "VITE_SENTRY_DSN")
    assert web_nodes
    assert set(web_nodes).isdisjoint(python_nodes)
    for name, env in web_nodes.items():
        assert (env["VITE_SENTRY_DSN"], env["VITE_SENTRY_ENVIRONMENT"]) == (_WEB_DSN, environment), name
        assert "SENTRY_DSN" not in env, name


def test_each_sentry_dsn_is_independent() -> None:
    backend_only = _render_dev_stack(sentry_dsn=_BACKEND_DSN)
    web_only = _render_dev_stack(sentry_web_dsn=_WEB_DSN)

    assert _env_nodes(backend_only, "SENTRY_DSN") and not _env_nodes(backend_only, "VITE_SENTRY_DSN")
    assert _env_nodes(web_only, "VITE_SENTRY_DSN") and not _env_nodes(web_only, "SENTRY_DSN")


def test_stack_install_roots_compose_the_shared_pnpm_policy() -> None:
    workspace = yaml.safe_load((ROOT / "pnpm-workspace.yaml").read_text())
    assert workspace["globalPnpmfile"] == "packages/scripts/pnpm-policy.cjs"
    template = _inline_includes(DEV_PNPM_WORKSPACE)
    assert "globalPnpmfile: workspaces/src/angee/packages/scripts/pnpm-policy.cjs" in template
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY packages ./packages" in dockerfile
    assert "COPY package.json pnpm-workspace.yaml pnpm-lock.yaml ./" in dockerfile
    for surface in [workspace, yaml.safe_load(template[template.index("allowBuilds:"):])]:
        assert "overrides" not in surface
        assert "packageExtensions" not in surface
        assert "patchedDependencies" not in surface
    for serve_mode in ["development", "production"]:
        stack = _render_local_stack(serve_mode=serve_mode)
        command = stack["jobs"]["frontend-build"]["command"][-1]
        assert "pnpm config set packages" in command
        assert "--json --location project" in command
        assert "> pnpm-workspace.yaml" not in command


@pytest.mark.parametrize("render", [_render_dev_stack, _render_dev_docker_stack])
@pytest.mark.parametrize("state", ["cold", "warm", "author-fails", "drift"])
def test_js_dependencies_author_only_an_absent_lock_and_fail_closed(tmp_path: Path, render, state: str) -> None:
    command = render()["jobs"]["deps"]["command"][-1]
    output = tmp_path / "calls"
    pnpm = tmp_path / "pnpm"
    pnpm.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >>"$PROBE_OUTPUT"\n'
        'if [ "$2" = --lockfile-only ]; then\n'
        '  [ "$PROBE_STATE" != author-fails ] || exit 7\n'
        '  : >pnpm-lock.yaml\n'
        'fi\n'
        '[ "$PROBE_STATE" != drift ] || exit 9\n'
    )
    pnpm.chmod(0o755)
    corepack = tmp_path / "corepack"
    corepack.write_text("#!/bin/sh\nexit 0\n")
    corepack.chmod(0o755)
    retained = state in {"warm", "drift"}
    lockfile = tmp_path / "pnpm-lock.yaml"
    if retained:
        lockfile.write_text("existing lock")
    result = subprocess.run(
        ["/bin/sh", "-c", command], cwd=tmp_path,
        env={"PATH": str(tmp_path), "PROBE_OUTPUT": str(output), "PROBE_STATE": state},
        capture_output=True, text=True, check=False,
    )
    expected = [] if retained else ["install --lockfile-only --no-frozen-lockfile"]
    if state != "author-fails":
        expected.append("install --frozen-lockfile")
    assert output.read_text().splitlines() == expected
    assert result.returncode == {"author-fails": 7, "drift": 9}.get(state, 0), result.stderr
    if retained:
        assert lockfile.read_text() == "existing lock"


def test_py_sync_cold_bootstrap_needs_only_native_uv(tmp_path: Path) -> None:
    """The sync branch works before any Angee or Django package is importable."""
    command = _render_dev_stack()["jobs"]["py-sync"]["command"]
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$PROBE_OUTPUT\"\n")
    uv.chmod(0o755)
    output = tmp_path / "argv"
    result = subprocess.run(command, cwd=tmp_path, executable="/bin/sh",
        env={"PATH": str(tmp_path), "ANGEE_DEPENDENCY_ACTION": "sync", "PROBE_OUTPUT": str(output)},
        capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert output.read_text().splitlines() == ["sync", "--locked"]


def test_project_template_delegates_native_bootstrap() -> None:
    launcher = render_project_entrypoint(ROOT, "manage.py", project_name="host-probe")
    assert "from angee.server.management import execute" in launcher
    assert 'os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")' in launcher
    assert 'angee.management' not in launcher
    settings_module = render_project_entrypoint(ROOT, "settings.py")
    assert settings_module == "from angee.base.conf import configure\n\nconfigure(globals())\n"


def test_python_jobs_and_services_share_the_selected_platform_environment() -> None:
    """Docker reuses one writable Linux env; process mode retains its host env."""
    for render in (_render_dev_stack, _render_dev_docker_stack, _render_local_stack):
        stack = render(celery_queues="reports")
        jobs = stack["jobs"]
        nodes = [jobs[name] for name in ("py-sync", "compose", "provision", "operator-schema")]
        nodes += [stack["services"][name] for name in ("django", "celery-worker", "celery-queues")]
        docker = nodes[0]["runtime"] == "container"
        project = Path(nodes[0]["workdir"])
        expected = str(project / "data" / ".venv-linux") if docker else ".venv"
        for node in nodes:
            assert node["env"]["UV_PROJECT_ENVIRONMENT"] == expected
            if docker:
                assert f"bind://./data:{project}/data" in node["mounts"]
                assert Path(expected).relative_to(project / "data") == Path(".venv-linux")
                assert Path(expected) != project / ".venv"
            else:
                assert node["workdir"] == "source://app"
                assert "mounts" not in node
        command = jobs["py-sync"]["command"][-1]
        dollar = "$$" if docker else "$"
        assert (
            f'exec "{dollar}UV_PROJECT_ENVIRONMENT/bin/python" -m angee.platform_integrate_operator.preflight'
            in command
        )
        assert "exec .venv/bin/python" not in command
        assert "exec uv sync --locked" in command


@pytest.mark.parametrize(
    "render", [_render_dev_stack, _render_dev_docker_stack, _render_local_stack, _render_staging_stack],
)
def test_worker_free_hosts_have_no_celery_services_or_dependency_holds(render) -> None:
    stack = render(enable_celery=False, celery_queues="reports,workflows", celery_workflow_concurrency=3)
    assert not any(name.startswith("celery-") for name in stack["services"])
    assert stack["jobs"]["py-sync"]["holds"] == ["django"]
    assert stack["jobs"]["compose"]["holds"] == ["django"]
    for node in [*stack["services"].values(), *stack["jobs"].values()]:
        assert not {"ANGEE_CONTROL_QUEUE", "ANGEE_JOB_ROLE", "ANGEE_JOB_LAYOUT"}.intersection(node.get("env", {}))
    assert "ANGEE_WORKFLOW_QUEUE" not in stack["services"]["django"]["env"]
    assert "ANGEE_WORKFLOW_QUEUE" not in stack["jobs"]["compose"]["env"]


# --- staging contracts ---------------------------------------------------------

OMELAS = _repository("git@github.com:phro-gg/angee-omelas.git")
ARP = _repository("git@github.com:ang-ee/angee-arp.git", ref="release/1")
BRIDGES = _repository("https://github.com/ang-ee/angee-messaging-bridges.git")


def test_staging_stack_asks_only_what_a_deployment_decides() -> None:
    """Staging fixes the dev stack's mode questions and chains the same project host."""

    manifest = yaml.safe_load(STAGING_COPIER.read_text(encoding="utf-8"))
    assert manifest["_angee"]["name"] == "staging"
    assert "inputs" not in manifest["_angee"]
    fixed = {
        "runtime_mode", "serve_mode", "addons_profile", "include_arp", "arp_repo", "vcs", "slot_mode",
        "sources_home", "framework_path", "project_path", "postgres_mode", "redis_mode", "enable_ollama",
        "storybook_port", "playwright_image", "playwright_mcp_image", "work_state_source",
    }
    assert not fixed & set(manifest)
    for name in ("repositories", "extra_sources"):
        assert (manifest[name]["type"], manifest[name]["default"]) == ("json", "[]")
    assert (manifest["deploy_keys"]["type"], manifest["deploy_keys"]["default"]) == ("bool", True)

    (chain,) = manifest["_angee"]["chain"]
    assert chain["template"] == "../../projects/web"
    project = yaml.safe_load(PROJECT_COPIER.read_text(encoding="utf-8"))
    assert set(chain["inputs"]) <= {name for name in project if not name.startswith("_")}
    for name in ("project_name", "addon_namespace", "repositories", "roots", "appearance_theme_id"):
        assert chain["inputs"][name] == f"${{inputs.{name}}}"
    assert chain["inputs"]["framework_workspace"] is True
    assert (project["repositories"]["type"], project["repositories"]["default"]) == ("json", "[]")
    # The project resolves the framework from the slot the wrapper names as the stack's framework source.
    stack = _render_staging_stack()
    assert chain["inputs"]["framework_source_path"] == stack["sources"]["framework"]["path"] == "workspaces/src/angee"
    assert str(STAGING_TEMPLATES_SYMLINK.readlink()) == "workspaces/src/angee/templates"


def test_staging_stack_is_the_containerized_dev_shape_with_production_serving() -> None:
    """One wrapper sets what a deployment does not choose; the body renders the rest."""

    stack = _render_staging_stack()
    assert set(stack["sources"]) == {"app", "framework", "angee"}
    assert stack["workspaces"]["src"] == {"template": "workspaces/src"}
    assert "vcs" not in stack
    assert stack["ingress"] == {
        "type": "caddy", "routing": "path", "tls": "auto", "domain": "staging.example.com", "verify": "operator:9000",
    }

    services = stack["services"]
    assert set(services) == SHARED_SERVICES | {"frontend"}
    assert all(service["runtime"] == "container" for service in services.values())
    assert "manage.py serve" in services["django"]["command"][-1]
    assert services["django"]["command"][-1].endswith("--workers 2 --production")
    assert services["django"]["after"] == ["provision", "frontend"]
    assert services["frontend"]["image"] == "caddy:2.9-alpine"
    assert services["frontend"]["route"] == {"port": 80, "path": "/", "auth": "none"}
    assert "ports" not in services["frontend"]
    # The operator's host port stays on loopback; the edge and the SPA reach it over the compose network.
    assert services["operator"]["ports"] == ["127.0.0.1:${ports.operator}:9000"]
    assert "--allowed-origin" in services["operator"]["command"]

    jobs = stack["jobs"]
    assert set(jobs) == {
        "deps", "declaration-check", "py-sync", "compose", "makemigrations", "provision", "operator-schema",
        "frontend-build",
    }
    # Editable: the frontend build reads each fragment, its tsconfig chain and its pnpm dependencies from the slot.
    assert "--no-editable" not in jobs["py-sync"]["command"][-1]
    assert jobs["frontend-build"]["depends_on"] == ["deps", "compose", "operator-schema"]
    assert stack["ports"]["ui"] == {"value": 5173, "export_env": "ANGEE_UI_PORT"}


def test_dev_tools_render_only_for_framework_development() -> None:
    """Storybook and the Playwright services follow the dev wrapper's flag, not the flavor."""

    dev_tools = {"storybook", "playwright-server", "playwright-mcp"}
    assert dev_tools <= set(_render_dev_docker_stack()["services"])
    for stack in (_render_staging_stack(), _render_local_stack()):
        assert not dev_tools & set(stack["services"])
        assert "storybook" not in stack["ports"]
        assert "mailpit" not in stack["services"]
        assert {"mailpit_smtp", "mailpit_ui"}.isdisjoint(stack["ports"])
        assert "ANGEE_MAILPIT_SMTP_URL" not in stack["services"]["django"]["env"]
        assert "playwright-profile" not in stack["persist"]


def test_first_admin_and_authored_history_follow_their_wrapper_flags() -> None:
    """Every stack bootstraps a first administrator; staging always authors its history, dev only a new host's."""

    staging = _render_staging_stack()
    local = _render_local_stack()
    # Dev declares the same generated secret and hands provision the same values as staging,
    # so a fresh dev stack has a user to sign in with without demo data.
    for stack in (staging, local, _render_dev_stack(), _render_dev_docker_stack()):
        assert stack["secrets"]["admin-password"] == {"generated": True, "length": 32}
        env = stack["jobs"]["provision"]["env"]
        assert env["YAMLCONF_ANGEE_BOOTSTRAP_ADMIN_USERNAME"] == "admin"
        assert env["YAMLCONF_ANGEE_BOOTSTRAP_ADMIN_EMAIL"] == "admin@example.com"
        assert env["YAMLCONF_ANGEE_BOOTSTRAP_ADMIN_PASSWORD"] == "${secret.admin-password}"
    renamed = _render_dev_stack(admin_username="root", admin_email="root@example.test")["jobs"]["provision"]["env"]
    assert renamed["YAMLCONF_ANGEE_BOOTSTRAP_ADMIN_USERNAME"] == "root"
    assert renamed["YAMLCONF_ANGEE_BOOTSTRAP_ADMIN_EMAIL"] == "root@example.test"
    # Only provision receives the bootstrap values.
    dev = _render_dev_stack()
    assert {name for name, env in _env_nodes(dev, "YAMLCONF_ANGEE_BOOTSTRAP_ADMIN_PASSWORD").items()} == {"provision"}

    # Dev and staging author the history provision then checks with one job, after compose and
    # before provision: it adopts a database whose history has no files, then writes every pending
    # migration. Like provision it waits for the database, and in Docker on the bundled server.
    # The local stack carries reviewed history and authors none.
    assert "makemigrations" not in local["jobs"]
    assert "makemigrations" not in local["jobs"]["provision"]["depends_on"]
    for stack, depends_on in (
        (staging, ["compose", "postgres"]),
        (_render_dev_stack(), ["compose"]),
        (_render_dev_docker_stack(), ["compose", "postgres"]),
        (_render_dev_stack(_runtime_mode="docker", postgres_mode="external"), ["compose"]),
    ):
        job = stack["jobs"]["makemigrations"]
        assert "initial-history" not in stack["jobs"]
        assert job["command"] == [
            "uv", "run", "--no-sync", "python", "manage.py",
            "makemigrations", "--adopt", "--no-header", "--wait-db", "60",
        ]
        assert job["depends_on"] == depends_on
        assert job["holds"] == stack["jobs"]["compose"]["holds"]
        assert job["env"] == stack["jobs"]["compose"]["env"]
        assert stack["jobs"]["provision"]["depends_on"][:2] == ["compose", "makemigrations"]
        assert stack["jobs"]["provision"]["command"][-2:] == job["command"][-2:]


def test_dev_public_origin_is_its_localhost_ui_address_in_process_mode() -> None:
    """A process-mode dev host's request-less links use its UI address; Docker or a public domain decide otherwise."""

    from angee.base.origins import public_origin

    for stack, origin in (
        (_render_dev_stack(), "http://localhost:5173"),
        (_render_dev_stack(ui_port=6173), "http://localhost:6173"),
        (_render_dev_stack(ingress_domain="dev.example.com"), "https://dev.example.com"),
    ):
        assert {env["ANGEE_PUBLIC_ORIGIN"] for env in _env_nodes(stack, "DATABASE_URL").values()} == {origin}
    # The host's settings.yaml keeps DEBUG on, the only mode an http origin is valid in.
    assert _render_project_settings()["DEBUG"] is True
    assert public_origin("http://localhost:5173", debug=True) == "http://localhost:5173"
    assert public_origin("http://localhost:5173", debug=False) is None
    # A Docker stack on localhost may be reached by another host name, so it claims none;
    # its operator still allows the localhost UI address for a production SPA.
    for stack in (
        _render_dev_docker_stack(),
        _render_dev_stack(_runtime_mode="docker", serve_mode="production"),
        _render_staging_stack(ingress_domain="localhost"),
        _render_local_stack(serve_mode="production"),
    ):
        assert not _env_nodes(stack, "ANGEE_PUBLIC_ORIGIN")
    production = _render_dev_stack(_runtime_mode="docker", serve_mode="production")
    allowed = production["services"]["operator"]["command"]
    assert allowed[allowed.index("--allowed-origin") + 1] == "http://localhost:5173"


def test_repositories_become_sources_with_a_slot_and_their_own_deploy_key() -> None:
    """Each entry is one git source the src workspace gets a slot for; SSH ones name a key."""

    stack = _render_staging_stack(repositories=(OMELAS,), extra_sources=(ARP, BRIDGES))
    assert stack["sources"]["angee-omelas"] == {
        "kind": "git",
        "repo": "git@github.com:phro-gg/angee-omelas.git",
        "default_ref": "main",
        "cache_path": "sources/angee-omelas",
        "slot": True,
        "auth": {"ssh_key_secret": "deploy-key-angee-omelas"},
    }
    assert stack["sources"]["angee-arp"] == {
        "kind": "git",
        "repo": "git@github.com:ang-ee/angee-arp.git",
        "default_ref": "release/1",
        "cache_path": "sources/angee-arp",
        "slot": True,
        "auth": {"ssh_key_secret": "deploy-key-angee-arp"},
    }
    assert stack["sources"]["angee-messaging-bridges"] == {
        "kind": "git",
        "repo": "https://github.com/ang-ee/angee-messaging-bridges.git",
        "default_ref": "main",
        "cache_path": "sources/angee-messaging-bridges",
        "slot": True,
    }
    keys = {name: spec for name, spec in stack["secrets"].items() if name.startswith("deploy-key-")}
    assert keys == {"deploy-key-angee-omelas": {"required": True}, "deploy-key-angee-arp": {"required": True}}
    # The workspace stays declared once: the operator cuts one slot per marked source.
    assert stack["workspaces"]["src"] == {"template": "workspaces/src"}

    # A host whose own SSH identity reads every repository asks for no keys.
    ambient = _render_staging_stack(repositories=(OMELAS,), extra_sources=(ARP,), deploy_keys=False)
    assert "auth" not in ambient["sources"]["angee-omelas"] and "auth" not in ambient["sources"]["angee-arp"]
    assert not any(name.startswith("deploy-key-") for name in ambient["secrets"])


def _render_js_workspace(template: Path, **inputs: str) -> dict[str, Any]:
    """Render a stack's ``pnpm-workspace.yaml``: its wrapper's flags, then the shared body."""

    variables = {"web_path": "web", **inputs}
    text = _render_jinja_set_tags(_strip_jinja_comments(_inline_includes(template)), variables)
    text = _render_conditionals(_render_item_loops(text, variables), variables)
    rendered = yaml.safe_load(text.replace("{{ web_path }}", variables["web_path"]))
    assert isinstance(rendered, dict)
    return rendered


def test_staging_root_files_are_the_dev_ones_without_the_development_tools() -> None:
    """Staging renders the dev stack's root files through one include each; its JS workspace has no e2e."""

    for staging_file, dev_file in (
        (STAGING_PACKAGE_TEMPLATE, DEV_PACKAGE_TEMPLATE),
        (STAGING_STACK_GITIGNORE, DEV_STACK_GITIGNORE),
    ):
        include = f'{{% include "../dev/template/{dev_file.name}" %}}'
        assert staging_file.read_text(encoding="utf-8").strip() == include
        assert _inline_includes(staging_file).strip() == dev_file.read_text(encoding="utf-8").strip()

    # The JS workspace body is shared; staging includes it as it is, setting no flag.
    include = '{% include "../_shared/pnpm-workspace.yaml.jinja" %}\n'
    assert STAGING_PNPM_WORKSPACE.read_text(encoding="utf-8") == include
    workspace = _render_js_workspace(
        STAGING_PNPM_WORKSPACE, repositories=json.dumps([OMELAS]), extra_sources=json.dumps([ARP]),
    )
    assert workspace["packages"] == [
        "web",
        "src/*/*/web",
        "workspaces/src/angee/packages/*",
        "workspaces/src/angee/src/angee/*/web",
        "workspaces/src/angee-omelas/src/*/*/web",
        "workspaces/src/angee-arp/src/*/*/web",
    ]
    assert workspace["globalPnpmfile"] == "workspaces/src/angee/packages/scripts/pnpm-policy.cjs"


# --- a consumer product's repositories in the dev stack -----------------------

SHOP = _repository("https://github.com/acme/angee-shop.git")
SHOP_SSH = _repository("git@github.com:acme/angee-shop.git", ref="feature/x")
CATALOG = _repository("https://github.com/acme/angee-catalog.git")


def test_dev_stack_takes_a_products_inputs_as_staging_does() -> None:
    """One grammar for both framework stacks, held equal while copier-go cannot include a shared copy.

    copier-go reads `!include` in `copier.yml` only inside the template's own directory, so `_shared` cannot
    own the questions; this test keeps the copies equal until include-root support removes them.
    """

    dev = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    staging = yaml.safe_load(STAGING_COPIER.read_text(encoding="utf-8"))
    project = yaml.safe_load(PROJECT_COPIER.read_text(encoding="utf-8"))
    for name in ("repositories", "extra_sources", "roots", "settings_file", "admin_username", "admin_email"):
        assert dev[name] == staging[name]
    assert (dev["repositories"]["type"], dev["repositories"]["default"]) == ("json", "[]")
    # A developer's own SSH identity reaches every repository: dev asks for no deploy keys.
    assert "deploy_keys" not in dev

    (chain,) = dev["_angee"]["chain"]
    (staging_chain,) = staging["_angee"]["chain"]
    for name in ("repositories", "roots", "settings_file"):
        assert chain["inputs"][name] == staging_chain["inputs"][name] == f"${{inputs.{name}}}"
        assert project[name]["type"] == dev[name]["type"]
    # Extra sources are only checked out: neither stack hands them to the host.
    assert "extra_sources" not in chain["inputs"]
    assert "extra_sources" not in staging_chain["inputs"]


def test_dev_stack_renders_each_repository_as_a_slotted_source_in_the_shared_cache() -> None:
    """A repository is a git source the src workspace cuts a slot for, cached under sources_home."""

    stack = _render_dev_stack(
        sources_home="/home/dev/sources", include_arp=True, slot_mode="jj",
        repositories=(SHOP,), extra_sources=(CATALOG,),
    )
    assert stack["sources"]["angee-shop"] == {
        "kind": "git",
        "repo": "https://github.com/acme/angee-shop.git",
        "default_ref": "main",
        "cache_path": "/home/dev/sources/angee-shop",
        "slot": True,
    }
    assert stack["sources"]["angee-catalog"]["slot"] is True
    assert stack["sources"]["angee-catalog"]["cache_path"] == "/home/dev/sources/angee-catalog"
    assert stack["sources"]["angee-arp"]["cache_path"] == "/home/dev/sources/angee-arp"
    # The workspace stays declared once: the src template's source_slot cuts one slot per
    # marked source, in the slot_mode workspace_defaults gives every src workspace.
    assert stack["workspaces"]["src"] == {"template": "workspaces/src"}
    assert stack["workspace_defaults"]["workspaces/src"]["inputs"]["slot_mode"] == "jj"
    src = yaml.safe_load(SRC_WORKSPACE_COPIER.read_text(encoding="utf-8"))
    assert src["_angee"]["source_slot"]["mode"] == "${inputs.slot_mode}"

    # An SSH repository keeps its ref and is fetched with the owner's identity: no key.
    ssh = _render_dev_stack(repositories=(SHOP_SSH,))
    assert ssh["sources"]["angee-shop"] == {
        "kind": "git",
        "repo": "git@github.com:acme/angee-shop.git",
        "default_ref": "feature/x",
        "cache_path": "sources/angee-shop",
        "slot": True,
    }
    assert not any(name.startswith("deploy-key-") for name in ssh["secrets"])


def test_dev_js_workspace_adds_each_repository_web_fragments_and_e2e() -> None:
    """The dev wrapper is the shared body with dev_tools set: each repository's e2e package joins."""

    # One line and no newline: with no repository, dev renders the shared body byte for byte.
    assert _strip_jinja_comments(_inline_includes(DEV_PNPM_WORKSPACE)) == _strip_jinja_comments(
        '{% set dev_tools = "true" %}' + SHARED_PNPM_WORKSPACE.read_text(encoding="utf-8")
    )
    workspace = _render_js_workspace(
        DEV_PNPM_WORKSPACE, include_arp="true", repositories=json.dumps([SHOP]), extra_sources=json.dumps([CATALOG]),
    )
    assert workspace["packages"] == [
        "web",
        "src/*/*/web",
        "workspaces/src/angee/packages/*",
        "workspaces/src/angee/src/angee/*/web",
        "workspaces/src/angee-arp/src/arp/*/web",
        "workspaces/src/angee-shop/src/*/*/web",
        # A consumer's e2e package lives at its repository root (docs/frontend/e2e.md);
        # a repository without one leaves the glob matching nothing.
        "workspaces/src/angee-shop/e2e",
        "workspaces/src/angee-catalog/src/*/*/web",
    ]


def test_dev_chain_installs_each_repository_and_enables_only_the_named_roots() -> None:
    """With dev's fixed chain values and the inputs it passes through, the host requires each repository
    and enables exactly the roots. The pass-through itself is pinned by
    `test_dev_stack_takes_a_products_inputs_as_staging_does`."""

    (chain,) = yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))["_angee"]["chain"]
    fixed = chain["inputs"]
    assert (fixed["framework_workspace"], fixed["addon_installer_backend"], fixed["include_operator_installer"]) == (
        True, "operator", True,
    )
    _text, pyproject = _render_project_pyproject(
        framework_source_path="workspaces/src/angee",
        framework_workspace=fixed["framework_workspace"],
        include_arp=True,
        repositories=(SHOP,),
    )
    assert pyproject["project"]["dependencies"] == ["angee[postgres]>=3,<4", "arp>=1,<2", "angee-shop"]
    assert pyproject["tool"]["uv"]["sources"]["angee-shop"] == {"path": "workspaces/src/angee-shop", "editable": True}

    host = {
        "addon_installer_backend": fixed["addon_installer_backend"],
        "include_operator_installer": fixed["include_operator_installer"],
    }
    roster = _render_project_settings(**host)["INSTALLED_APPS"]
    # The roots follow the profile's roster; nothing else the repository ships is enabled.
    assert _render_project_settings(**host, roots="shop.storefront, shop.checkout")["INSTALLED_APPS"] == [
        *roster, "shop.storefront", "shop.checkout",
    ]


def _python_nodes(stack: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return every job and service that runs the host's Python environment."""

    return {
        name: node
        for section in ("jobs", "services")
        for name, node in stack[section].items()
        if "UV_PROJECT_ENVIRONMENT" in (node.get("env") or {})
    }


def test_a_hand_run_entrypoint_loads_the_products_settings_file(tmp_path: Path) -> None:
    """The host's settings.py declares settings_file, so a process without the operator's environment loads it."""

    product = "workspaces/src/angee-shop/deploy/settings.yaml"
    settings_module = render_project_entrypoint(ROOT, "settings.py", settings_file=product)
    assert settings_module == (
        f'from angee.base.conf import configure\n\nconfigure(globals(), settings_file="{product}")\n'
    )
    # The stacks no longer carry the layer in their processes' environment.
    for stack in (_render_dev_stack(), _render_dev_docker_stack(), _render_staging_stack()):
        assert "YAMLCONF_CONFFILE" not in json.dumps(stack)

    host = tmp_path / "host"
    (host / product).parent.mkdir(parents=True)
    settings = _render_project_settings(addon_installer_backend="operator", include_operator_installer=True)
    (host / "settings.yaml").write_text(yaml.safe_dump(settings))
    (host / "settings.py").write_text(settings_module)
    (host / product).write_text("SESSION_COOKIE_NAME: shop_session\nDEFAULT_FROM_EMAIL: Shop <shop@example.com>\n")
    # As `uv run python manage.py <command>` from the stack root loads settings: none of the operator's
    # variables; configure-time loading needs only the build-mode marker, not a composed runtime.
    environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("ANGEE_", "YAMLCONF_"))
        and name not in {"DATABASE_URL", "DJANGO_SETTINGS_MODULE", "PYTHONPATH", "DJANGO_COMPOSE_MODE"}
    }
    environment.update(DJANGO_SETTINGS_MODULE="settings", DJANGO_COMPOSE_MODE="write", PYTHONPATH=str(host))
    result = subprocess.run(
        [sys.executable, "-c", "from django.conf import settings\nprint(settings.SESSION_COOKIE_NAME)\n"
         "print(settings.DEFAULT_FROM_EMAIL)\n"],
        cwd=host, env=environment, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-2:] == ["shop_session", "Shop <shop@example.com>"]
    assert settings["SESSION_COOKIE_NAME"] != "shop_session"


def test_external_postgres_requires_its_password_as_a_set_secret() -> None:
    """External mode requires db-password, set once with `angee secret set db-password --stdin`;
    no environment variable is imported, since one would reach every process the stack starts."""

    external = _render_dev_stack(postgres_mode="external", postgres_user="shop", postgres_db="shop")
    assert external["secrets"]["db-password"] == {"required": True}
    assert "import" not in json.dumps(external["secrets"])
    assert "postgres_password_env" not in yaml.safe_load(DEV_COPIER.read_text(encoding="utf-8"))
    for stack in (_render_dev_stack(), _render_dev_docker_stack(), _render_staging_stack(), _render_local_stack()):
        assert stack["secrets"]["db-password"] == {"generated": True, "length": 32}


def test_project_installs_each_repository_from_its_slot_and_appends_named_roots() -> None:
    """The host requires a repository's distribution by name; the roster takes the named roots."""

    _text, project = _render_project_pyproject(
        framework_source_path="workspaces/src/angee", framework_workspace=True, repositories=(OMELAS,),
    )
    assert project["project"]["dependencies"] == ["angee[postgres]>=3,<4", "angee-omelas"]
    assert project["tool"]["uv"]["sources"] == {
        "angee": {"path": "workspaces/src/angee", "editable": True},
        "angee-omelas": {"path": "workspaces/src/angee-omelas", "editable": True},
    }
    # Outside a framework workspace no repository name is ever requested from an index.
    _text, plain = _render_project_pyproject(framework_source_path="sources/angee", repositories=(OMELAS,))
    assert plain["project"]["dependencies"] == ["angee[postgres]>=3,<4"]
    assert set(plain["tool"]["uv"]["sources"]) == {"angee"}

    base = _render_project_settings()["INSTALLED_APPS"]
    assert _render_project_settings(roots="omelas.operations, omelas.seeds")["INSTALLED_APPS"] == [
        *base, "omelas.operations", "omelas.seeds",
    ]


def test_public_production_hosts_turn_off_the_development_settings() -> None:
    """Behind a public name, production rendering overrides the project's DEBUG and wildcard hosts."""

    staging = _render_staging_stack(ingress_aliases="a.example.com, b.example.com")
    nodes = (staging["services"]["django"], staging["services"]["celery-worker"], staging["jobs"]["provision"])
    for node in nodes:
        assert node["env"]["YAMLCONF_DEBUG"] == "false"
        assert json.loads(node["env"]["YAMLCONF_ALLOWED_HOSTS"]) == [
            "staging.example.com", "a.example.com", "b.example.com", "django", "localhost", "127.0.0.1",
        ]
    dev_public = _render_dev_stack(_runtime_mode="docker", serve_mode="production", ingress_domain="dev.example.com")
    assert json.loads(dev_public["services"]["django"]["env"]["YAMLCONF_ALLOWED_HOSTS"]) == [
        "dev.example.com", "django", "localhost", "127.0.0.1",
    ]

    # Development serving and a localhost stack keep the project's development defaults.
    for stack in (
        _render_dev_stack(),
        _render_dev_docker_stack(ingress_domain="dev.example.com"),
        _render_dev_stack(_runtime_mode="docker", serve_mode="production"),
        _render_local_stack(serve_mode="production"),
        _render_staging_stack(ingress_domain="localhost"),
    ):
        env = stack["services"]["django"]["env"]
        assert "YAMLCONF_DEBUG" not in env and "YAMLCONF_ALLOWED_HOSTS" not in env


def test_py_sync_authors_a_missing_python_lock_once() -> None:
    """A freshly rendered host has no uv.lock; py-sync authors it before the locked sync."""

    for stack in (_render_dev_stack(), _render_dev_docker_stack(), _render_local_stack(), _render_staging_stack()):
        command = stack["jobs"]["py-sync"]["command"][-1]
        subprocess.run(["sh", "-n", "-c", command], check=True, timeout=10)
        assert command.index("if [ ! -f uv.lock ]; then uv lock || exit; fi;") < command.index("exec uv sync --locked")


def test_a_product_settings_file_is_a_relative_layer_the_host_declares() -> None:
    """Each template takes settings_file as a path relative to the root; the project's settings.py declares it."""

    for path in (STAGING_COPIER, DEV_COPIER, PROJECT_COPIER):
        question = yaml.safe_load(path.read_text(encoding="utf-8"))["settings_file"]
        assert question["default"] == ""
        assert 'settings_file|first == "/"' in question["validator"]


@pytest.mark.parametrize(
    "render", [_render_dev_stack, _render_dev_docker_stack, _render_local_stack, _render_staging_stack],
)
def test_control_worker_and_single_beat_share_the_python_lifecycle(render) -> None:
    # Source-only template checks collect this module without Django settings.
    from angee.jobs.celery import app as celery_app

    stack = render()
    services, jobs = stack["services"], stack["jobs"]
    general = services["celery-worker"]
    control = services["celery-control"]
    beat = services["celery-beat"]
    assert [name for name in services if "beat" in services[name].get("command", [])] == ["celery-beat"]
    assert beat["command"] == ["uv", "run", "--no-sync", "python", "manage.py", "celery", "beat", "--loglevel=INFO"]
    assert beat["restart"] == "always"
    command = control["command"]
    assert command[:7] == [*beat["command"][:6], "worker"]
    assert command[command.index("-Q") + 1] == "control"
    assert get_implementation(command[command.index("--pool") + 1]) is get_implementation("threads")
    concurrency = command[command.index("--concurrency") + 1]
    assert concurrency == "2"
    assert celery_app.conf.broker_pool_limit > int(concurrency)
    assert "--disable-prefetch" in command
    shared = general["command"]
    assert shared[shared.index("-Q") + 1] == "celery,workflows,bulk"
    assert "--beat" not in shared and "-B" not in shared
    for key in ("runtime", "image", "workdir", "mounts", "after"):
        assert control.get(key) == beat.get(key) == general.get(key)
    assert control["env"] == {**general["env"], "ANGEE_JOB_ROLE": "control", "ANGEE_JOBS_STOP_GRACE": "30"}
    common = {k: v for k, v in general["env"].items() if k not in ("ANGEE_JOB_LAYOUT", "ANGEE_JOB_ROLE")}
    assert beat["env"] == {**common, "ANGEE_JOBS_STOP_GRACE": "10"}
    for name in ("py-sync", "compose", "makemigrations"):
        if name in jobs:
            assert jobs[name]["holds"] == ["django", *CELERY_SERVICES]
    for node in [*services.values(), *jobs.values()]:
        if "CELERY_BROKER_URL" in node.get("env", {}):
            assert node["env"]["ANGEE_CONTROL_QUEUE"] == "control"


@pytest.mark.parametrize(
    "render",
    [_render_dev_stack, _render_dev_docker_stack, _render_local_stack, _render_staging_stack],
)
def test_the_shared_celery_worker_runs_a_bounded_prefork_pool(render) -> None:
    """Celery's own default is one child per CPU, each loading the whole app; the shared worker takes two."""

    stack = render(celery_queues="reports")
    worker = " ".join(stack["services"]["celery-worker"]["command"])
    assert "--concurrency 2" in worker
    queues = " ".join(stack["services"]["celery-queues"]["command"])
    assert "--pool threads --concurrency 8" in queues
    for path in (DEV_COPIER, LOCAL_COPIER, STAGING_COPIER):
        question = yaml.safe_load(path.read_text(encoding="utf-8"))["celery_concurrency"]
        assert (question["type"], question["default"]) == ("int", 2)


@pytest.mark.parametrize(
    "render", [_render_dev_stack, _render_dev_docker_stack, _render_local_stack, _render_staging_stack],
)
@pytest.mark.parametrize("queues", ["", 'reports,priority "jobs";queue'])
def test_workflow_worker_has_isolated_capacity_and_shares_the_python_lifecycle(render, queues: str) -> None:
    stack = render(celery_queues=queues, celery_workflow_concurrency=3)
    services, jobs = stack["services"], stack["jobs"]
    general = services["celery-worker"]
    workflow = services["celery-workflows"]
    assert workflow["after"] == general["after"]
    assert workflow["after"][0] == "provision"
    assert workflow["env"] == {**general["env"], "ANGEE_JOB_ROLE": "workflows"}
    for key in ("runtime", "image", "workdir", "mounts", "stop_grace_period"):
        assert workflow.get(key) == general.get(key)

    roles = list(CELERY_SERVICES)
    if queues:
        roles.append("celery-queues")
    roles.append("celery-workflows")
    assert {name for name in services if name.startswith("celery-")} == set(roles)
    assert jobs["py-sync"]["holds"] == jobs["compose"]["holds"] == ["django", *roles]
    for node in [services[name] for name in ["django", *roles]] + [
        jobs[name] for name in ("py-sync", "compose", "provision", "operator-schema")
    ]:
        assert node["env"]["ANGEE_WORKFLOW_QUEUE"] == "workflows"

    commands = {name: services[name]["command"] for name in roles}
    for name, command in commands.items():
        assert "--beat" not in command and "-B" not in command
        if name == "celery-beat":
            continue
        assert command[:7] == ["uv", "run", "--no-sync", "python", "manage.py", "celery", "worker"]
        assert command[command.index("--hostname") + 1] == f"{name}@%h"
    general_command = commands["celery-worker"]
    assert "-X" not in general_command
    assert general_command[general_command.index("-Q") + 1] == "celery,bulk"
    workflow_command = commands["celery-workflows"]
    assert workflow_command[workflow_command.index("-Q") + 1] == "workflows"
    pool = workflow_command[workflow_command.index("--pool") + 1]
    assert get_implementation(pool) is get_implementation("prefork")
    assert workflow_command[workflow_command.index("--concurrency") + 1] == "3"
    if queues:
        queue_command = commands["celery-queues"]
        assert queue_command[queue_command.index("-Q") + 1] == queues


@pytest.mark.parametrize(
    "render", [_render_dev_stack, _render_dev_docker_stack, _render_local_stack, _render_staging_stack],
)
def test_default_workflow_capacity_preserves_extra_queues(render) -> None:
    stack = render(celery_queues=" reports , imports ")
    services, jobs = stack["services"], stack["jobs"]
    assert "celery-workflows" not in services
    assert jobs["py-sync"]["holds"] == jobs["compose"]["holds"] == ["django", *CELERY_SERVICES, "celery-queues"]
    assert "ANGEE_WORKFLOW_QUEUE" not in services["django"]["env"]
    assert "ANGEE_WORKFLOW_QUEUE" not in services["celery-worker"]["env"]
    assert "ANGEE_WORKFLOW_QUEUE" not in jobs["compose"]["env"]
    command = services["celery-worker"]["command"]
    assert command[command.index("-Q") + 1] == "celery,workflows,bulk"
    assert "-Q reports,imports --pool threads --concurrency 16" in " ".join(services["celery-queues"]["command"])


@pytest.mark.parametrize("path", [DEV_COPIER, LOCAL_COPIER, STAGING_COPIER])
def test_lane_inputs_and_capacity_bounds(path):
    questions = yaml.safe_load(path.read_text(encoding="utf-8"))
    routing = questions["celery_lane_routing"]
    assert routing["type"] == "bool" and routing["default"] is False
    staged = questions["celery_staged_lane"]
    assert staged["default"] == "none"
    assert set(staged["choices"]) == {"none", "agents", "bulk", "workflows"}
    for lane, default in (("agents", 8), ("bulk", 0)):
        key = f"celery_{lane}_concurrency"
        question = questions[key]
        assert (question["type"], question["default"]) == ("int", default)
        for value in (-1, 0, 1, 8, 9):
            error = _render_conditionals(question["validator"], {key: str(value)}).strip()
            assert bool(error) == (value < 0 or (lane == "agents" and value > 8))


@pytest.mark.parametrize("mode", ["process", "docker"])
def test_step_four_answers_keep_lane_routing_off(mode):
    questions = yaml.safe_load(DEV_COPIER.read_text())
    # Replay the old capacity answer. The new questions have no saved answers.
    answers = {"celery_workflow_concurrency": 2}
    for key in ("celery_agents_concurrency", "celery_bulk_concurrency", "celery_lane_routing"):
        answers[key] = questions[key]["default"]
    services = _render_dev_stack(_runtime_mode=mode, **answers)["services"]
    assert "celery-agents" in services and "celery-workflows" in services
    env = services["django"]["env"]
    assert not {"ANGEE_AGENT_QUEUE", "ANGEE_WORKFLOW_QUEUE", "ANGEE_BULK_QUEUE"}.intersection(env)
    command = services["celery-worker"]["command"]
    assert command[command.index("-Q") + 1] == "celery,workflows,agents,bulk"


@pytest.mark.parametrize("mode", ["process", "docker"])
@pytest.mark.parametrize("staged", ["agents", "bulk", "workflows"])
def test_staging_one_lane_keeps_the_others_routed(mode, staged):
    services = _render_dev_stack(
        _runtime_mode=mode, celery_workflow_concurrency=2, celery_bulk_concurrency=1, celery_staged_lane=staged
    )["services"]
    env = services["django"]["env"]
    assert "celery-" + staged in services
    assert {env[key] for key in ("ANGEE_AGENT_QUEUE", "ANGEE_WORKFLOW_QUEUE", "ANGEE_BULK_QUEUE") if key in env} == (
        {"agents", "workflows", "bulk"} - {staged}
    )
    command = services["celery-worker"]["command"]
    assert command[command.index("-Q") + 1] == f"celery,{staged}"


def _worker_queues(stack: dict[str, Any]) -> set[str]:
    subscriptions = set()
    for name, service in stack["services"].items():
        if name.startswith("celery-") and name != "celery-beat":
            command = service["command"]
            subscriptions.update(command[command.index("-Q") + 1].split(","))
    return subscriptions


@pytest.mark.parametrize("mode", ["process", "docker"])
@pytest.mark.parametrize("routing", [True, False])
@pytest.mark.parametrize("workflows", [0, 2])
@pytest.mark.parametrize("agents", [0, 8])
@pytest.mark.parametrize("bulk", [0, 1])
@pytest.mark.parametrize("staged", ["none", "agents", "bulk", "workflows"])
def test_lane_coverage_and_worker_compatibility(settings, mode, routing, workflows, agents, bulk, staged):
    from angee.jobs.lanes import Layout, check_lanes, check_worker

    stack = _render_dev_stack(
        _runtime_mode=mode,
        celery_workflow_concurrency=workflows,
        celery_agents_concurrency=agents,
        celery_bulk_concurrency=bulk,
        celery_lane_routing=routing,
        celery_staged_lane=staged,
        celery_queues=" chat , calls ",
    )
    services = stack["services"]
    capacities = {"workflows": workflows, "agents": agents, "bulk": bulk}
    enabled = {lane for lane, count in capacities.items() if count}
    routed = enabled - {staged} if routing else set()
    roles = {"worker", "control", "beat", "queues", *enabled}
    names = {f"celery-{role}" for role in roles}
    assert {name for name in services if name.startswith("celery-")} == names
    for name in ("py-sync", "compose", "makemigrations"):
        if name in stack["jobs"]:
            assert set(stack["jobs"][name]["holds"]) == {"django", *names}

    lanes = {"ANGEE_WORKFLOW_QUEUE": "workflows", "ANGEE_AGENT_QUEUE": "agents", "ANGEE_BULK_QUEUE": "bulk"}
    subscriptions = _worker_queues(stack)
    producer = services["django"]["env"]
    layout = producer["ANGEE_JOB_LAYOUT"]
    assert Layout.parse(layout) is not None
    entries = layout.split(";")
    expected_layout = {}
    for key in (*lanes, "ANGEE_CONTROL_QUEUE", "ANGEE_JOB_QUEUES"):
        setattr(settings, key, producer.get(key, ""))
    assert check_lanes() == []
    for node in [*services.values(), *stack["jobs"].values()]:
        env = node.get("env", {})
        if "CELERY_BROKER_URL" in env:
            assert env["ANGEE_CONTROL_QUEUE"] == "control"
            assert set(env["ANGEE_JOB_QUEUES"].split(",")) == subscriptions
            if node is services["celery-beat"]:
                assert "ANGEE_JOB_LAYOUT" not in env and "ANGEE_JOB_ROLE" not in env
            else:
                assert env["ANGEE_JOB_LAYOUT"] == layout
            assert {k: env[k] for k in lanes if k in env} == {k: v for k, v in lanes.items() if v in routed}

    for role in roles:
        service = services[f"celery-{role}"]
        assert service.get("stop_parent_only", False) is (mode == "process")
        grace = service["env"]["ANGEE_JOBS_STOP_GRACE"]
        assert service["stop_grace_period"] == f"{grace}s"
        assert int(grace) == {"beat": 10, "control": 30, "queues": 70}.get(role, 60)
        if role == "beat":
            continue
        command = service["command"]
        assert "-X" not in command
        queues = command[command.index("-Q") + 1].split(",")
        if role == "worker":
            assert queues == ["celery", *(lane for lane in capacities if lane not in routed)]
        else:
            assert queues == (["chat", "calls"] if role == "queues" else [role])
        if role in capacities:
            assert int(command[command.index("--concurrency") + 1]) == capacities[role]
        if role in ("agents", "bulk"):
            assert "--disable-prefetch" in command
        assert service["env"]["ANGEE_JOB_ROLE"] == role
        pool = command[command.index("--pool") + 1]
        expected_layout[role] = f"{pool}:{','.join(queues)}"
        expected = "threads" if role in ("agents", "control", "queues") else "prefork"
        assert get_implementation(pool) is get_implementation(expected)
        settings.ANGEE_JOBS_STOP_GRACE = grace
        check_worker(expected, queues)
    assert len(entries) == len(expected_layout)
    assert dict(entry.split("=", 1) for entry in entries) == expected_layout


@pytest.mark.parametrize("path", [DEV_COPIER, LOCAL_COPIER, STAGING_COPIER])
def test_workflow_capacity_question_rejects_invalid_queues(path: Path) -> None:
    question = yaml.safe_load(path.read_text(encoding="utf-8"))["celery_workflow_concurrency"]
    assert (question["type"], question["default"]) == ("int", 0)
    include = _INCLUDE.fullmatch(question["validator"])
    assert include is not None
    assert (path.parent / include[1]).resolve() == WORKFLOW_CAPACITY_VALIDATOR
    validator = WORKFLOW_CAPACITY_VALIDATOR.read_text(encoding="utf-8")
    for enabled, concurrency, queues, error in (
        (True, -1, "", "nonnegative"),
        (True, 0, "reports, control ", "Remove control"),
        (True, 2, "control", "Remove control"),
        (True, 0, "control-preview", ""),
        (False, 0, "control", ""),
        (True, 2, "workflows,reports", "Remove workflows"),
        (True, 2, "reports, workflows ,imports", "Remove workflows"),
        (True, 2, "reports,workflows-preview", ""),
        (True, 0, "reports,workflows", "Remove workflows"),
        (True, 0, " celery ", "Remove celery"),
        (True, 0, "agents", "Remove agents"),
        (True, 0, "reports, bulk", "Remove bulk"),
        (True, 0, "reports, reports ", "duplicate"),
        (True, 0, "reports,more,reports", "duplicate"),
        (True, 0, "reports, ", "empty"),
        (True, 0, "reports,", "empty"),
        (True, 0, ",reports", "empty"),
        (True, 0, "one,,two", "empty"),
        (True, 0, " ", "empty"),
        (True, 0, "", ""),
        (False, 2, "reports,workflows", ""),
    ):
        variables = {
            "enable_celery": "true" if enabled else "",
            "celery_workflow_concurrency": str(concurrency),
            "celery_queues": queues,
        }
        message = _render_conditionals(_render_item_loops(validator, variables), variables).strip()
        assert error in message if error else not message


@pytest.mark.parametrize(
    "render",
    [_render_dev_stack, _render_dev_docker_stack, _render_staging_stack, _render_local_stack],
)
@pytest.mark.parametrize("capacity", [0, 2])
def test_job_queues_cover_existing_worker_subscriptions(render, capacity):
    stack = render(celery_queues=" reports , imports ", celery_workflow_concurrency=capacity)
    subscriptions = _worker_queues(stack)
    for node in [*stack["services"].values(), *stack["jobs"].values()]:
        if "CELERY_BROKER_URL" in node.get("env", {}):
            assert set(node["env"]["ANGEE_JOB_QUEUES"].split(",")) == subscriptions
    assert "ANGEE_JOB_QUEUES" not in render(enable_celery=False)["services"]["django"]["env"]


def test_production_django_serves_two_workers_unless_cpu_count_is_chosen() -> None:
    """Each serve worker loads the whole app with nothing shared, so one per CPU is the explicit 0."""

    for path in (DEV_COPIER, LOCAL_COPIER, STAGING_COPIER):
        question = yaml.safe_load(path.read_text(encoding="utf-8"))["serve_workers"]
        assert (question["type"], question["default"]) == ("int", 2)
        assert "serve_workers != 0 and serve_workers < 2" in question["validator"]
    for stack in (
        _render_dev_stack(_runtime_mode="docker", serve_mode="production", serve_workers=0),
        _render_local_stack(serve_mode="production", serve_workers=0),
        _render_staging_stack(serve_workers=0),
    ):
        assert " ".join(stack["services"]["django"]["command"]).endswith("--workers 0 --production")


def test_caddy_script_opens_without_a_blank_line_whatever_the_ingress() -> None:
    """The operator re-saves the manifest; a block scalar opening with a blank line comes back unparsable."""

    for stack in (
        _render_staging_stack(ingress_domain="localhost"),
        _render_staging_stack(),
        _render_dev_stack(_runtime_mode="docker", serve_mode="production"),
        _render_local_stack(),
    ):
        frontend = stack["services"]["frontend" if "frontend" in stack["services"] else "caddy"]
        script = frontend["command"][-1]
        assert script == script.lstrip("\n"), script[:80]
        assert "cat >/etc/caddy/Caddyfile" in script
