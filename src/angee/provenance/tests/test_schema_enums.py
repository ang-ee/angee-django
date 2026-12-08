"""Statement choices keep one GraphQL definition across addon import orders."""

import os
import subprocess
import sys
from textwrap import dedent

import pytest


@pytest.mark.parametrize("first", ("parties", "provenance"))
def test_statement_enums_survive_schema_composition(first: str) -> None:
    program = dedent("""
        import sys
        from importlib import import_module

        import django

        django.setup()

        from angee.graphql.testing.schemas import addon_schema
        from angee.provenance.statements import SourceKind, Statement

        first = import_module(f"angee.{sys.argv[1]}.schema")
        addon_schema(first.schemas, "console")
        choices = (SourceKind, Statement.StatementSnak, Statement.StatementRank, Statement.StatementStatus)
        definitions = [choice.__strawberry_definition__ for choice in choices]
        second = import_module(f"angee.{sys.argv[2]}.schema")
        for choice, definition in zip(choices, definitions, strict=True):
            assert choice.__strawberry_definition__ is definition, choice.__name__
        schema = addon_schema(first.schemas, "console", second.schemas)._schema
        for choice, definition in zip(choices, definitions, strict=True):
            emitted = schema.get_type(definition.name)
            assert set(emitted.values) == set(choice.__members__)
            for member in choice:
                assert emitted.values[member.name].description == str(member.label)
        assert schema.get_type("StatementSourceKind") is not None
        assert schema.get_type("SourceKind") is None
    """)
    second = "provenance" if first == "parties" else "parties"
    result = subprocess.run(
        [sys.executable, "-c", program, first, second],
        env=os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
