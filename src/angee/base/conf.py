"""Load a project's deployment settings, then compose the project."""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from pathlib import Path
from types import ModuleType
from typing import Any

import django_yamlconf
import environ
from django.core.exceptions import ImproperlyConfigured
from django_compose import conf as compose_conf
from django_compose.autoreload import report_inputs
from django_compose.conf import expand_attribute_refs, fail_on_yamlconf_errors


def configure(namespace: MutableMapping[str, Any], *, settings_file: str | os.PathLike[str] | None = None) -> None:
    """Layer the deployment's settings over the settings module, then hand off to django-compose.

    Layers, later wins: the settings module, ``settings.yaml`` beside it, ``settings.yaml`` in the
    deployment directory (``ANGEE_PROJECT_DIR``, default: beside the settings module), the
    ``settings_file`` the host declares (relative to the deployment directory; must exist),
    ``YAMLCONF_CONFFILE``, then ``YAMLCONF_*`` environment variables. A ``.env`` file in the
    deployment directory is read into the environment first. ``ANGEE_*`` environment variables
    override addon defaults through django-compose.
    """

    source = Path(namespace["__file__"]).resolve().parent
    project = Path(os.environ.get("ANGEE_PROJECT_DIR") or source).resolve()
    env_file = project / ".env"
    if env_file.is_file():
        environ.Env.read_env(env_file)
    layers = [source / "settings.yaml", project / "settings.yaml"]
    if settings_file is not None:
        declared = project / settings_file
        if not declared.is_file():
            raise ImproperlyConfigured(
                f"The settings module declares settings_file {str(settings_file)!r}, but {declared} is not a file."
            )
        layers.append(declared)
    if final := os.environ.get("YAMLCONF_CONFFILE"):
        layers.append(Path(final))
    layers = list(dict.fromkeys(path.resolve() for path in layers))
    report_inputs(files=(*layers, env_file))

    target = ModuleType(str(namespace.get("__name__", "settings")))
    target.__dict__.update(namespace)
    with fail_on_yamlconf_errors():
        # Not django_yamlconf.load(): it also reads config files from every parent directory.
        attributes = django_yamlconf.bootstrap_attributes(str(project))
        django_yamlconf.add_attr_info(attributes, "SOURCE_DIR", str(source))
        internal = frozenset(attributes) - {"BASE_DIR"}
        loader, kwargs = django_yamlconf.get_loader("yaml")
        for path in layers:
            if path.is_file():
                django_yamlconf.load_conffile(attributes, target, loader, kwargs, str(path))
        django_yamlconf.load_envdefs(attributes, target)
        expand_attribute_refs(attributes)
        django_yamlconf.inject_attr(attributes, target)
    namespace.update(
        (name, value)
        for name, value in vars(target).items()
        if name == "_YAMLCONF_ATTRIBUTES" or (name.isupper() and not name.startswith("_") and name not in internal)
    )
    namespace.setdefault("BASE_DIR", project)
    namespace["COMPOSE_COMPONENT_GROUP"] = "angee.addons"
    namespace["COMPOSE_ENV_PREFIXES"] = ("ANGEE_",)
    compose_conf.configure(namespace)
