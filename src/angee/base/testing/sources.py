"""Source selection shared by the framework's static checks."""

import ast
from collections.abc import Iterator
from pathlib import Path


def production_sources(root: Path) -> Iterator[tuple[Path, ast.Module]]:
    """Parse active Python sources outside migrations, tests and addon test support."""

    if not root.is_dir():
        raise FileNotFoundError(root)
    for path in sorted(root.rglob("*.py")):
        if (
            {"migrations", "runtime_migrations", "tests", "testing"}.intersection(path.relative_to(root).parts)
            or path.stem in {"tests", "testing", "conftest"}
            or path.stem.startswith("test_")
        ):
            continue
        yield path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
