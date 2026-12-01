"""Native package metadata for addon catalogue fixtures."""

from typing import Any


def catalogue_package(name: str, *, depends_on: tuple[str, ...] = (), description: str = "") -> dict[str, Any]:
    """One already-projected catalogue value for isolated marketplace tests."""

    return {
        "name": name,
        "namespace": name.split(".", 1)[0],
        "distribution": name.replace(".", "-").replace("_", "-"),
        "description": description,
        "keywords": (),
        "category": "",
        "depends_on": depends_on,
        "requirements": tuple(dependency.replace(".", "-").replace("_", "-") for dependency in depends_on),
    }
