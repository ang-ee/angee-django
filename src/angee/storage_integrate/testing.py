"""Fixtures for storage mounts on the host's emitted model graph."""

from pathlib import Path
from typing import Any

from django.apps import apps

from angee.integrate.testing.records import make_integration
from angee.storage_integrate.models import MountMode


def make_mount(
    slug: str,
    *,
    drive: Any,
    root: Path,
    mode: MountMode = MountMode.REFERENCE,
    config: dict[str, Any] | None = None,
    **attrs: Any,
) -> Any:
    """Create a connected local-folder Mount child for addon-host tests."""

    mount_config = {"root": str(root), **dict(config or {})}
    return make_integration(
        slug,
        backend_class="local_folder",
        model=apps.get_model("storage_integrate", "Mount"),
        drive=drive,
        mode=mode,
        config=mount_config,
        display_name=attrs.pop("display_name", slug.replace("-", " ").title()),
        **attrs,
    )
