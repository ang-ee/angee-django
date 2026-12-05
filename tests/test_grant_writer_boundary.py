"""Every framework grant path delegates native tuple mutation to one boundary."""

import ast
from pathlib import Path

import pytest


def native_mutations(source: str) -> set[str]:
    """Recognize direct imports, module aliases and backend method calls."""

    tree = ast.parse(source)
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                root = item.name.split(".")[0]
                aliases[item.asname or root] = item.name if item.asname else root
        elif isinstance(node, ast.ImportFrom):
            aliases.update((item.asname or item.name, f"{node.module}.{item.name}") for item in node.names)

    def name(node):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{name(node.value)}.{node.attr}"
        if isinstance(node, ast.Call):
            return f"{name(node.func)}()"
        return ""

    return {
        target for node in ast.walk(tree) if isinstance(node, ast.Call)
        if (target := name(node.func)).rsplit(".", 1)[-1] in {
            "write_relationships", "delete_relationship", "delete_relationships",
        } or target in {f"rebac.{module}.{verb}" for module in ("roles", "memberships")
                        for verb in ("grant", "revoke", "imply")}
    }


@pytest.mark.parametrize("source", [
    "from rebac import write_relationships as write; write(rows)",
    "import rebac; rebac.write_relationships(rows)",
    "from rebac import backend; backend().write_relationships(rows)",
    "from rebac import backend; engine = backend(); engine.delete_relationships(rows)",
    "from rebac import roles; roles.grant(subject, role)",
    "import rebac.roles as roles; roles.imply(parent, child)",
    "from rebac.memberships import revoke as remove; remove(subject, role)",
])
def test_boundary_recognizes_native_mutation_spellings(source):
    assert native_mutations(source)


def test_only_the_shared_writer_calls_native_grant_mutators():
    root = Path(__file__).resolve().parents[1] / "src" / "angee"
    violations = []
    for path in sorted(root.rglob("*.py")):
        if {"tests", "testing", "compose_migrations"}.intersection(path.parts) or path == root / "base" / "grants.py":
            continue
        if names := native_mutations(path.read_text()):
            violations.append((str(path.relative_to(root)), sorted(names)))
    assert not violations, violations
