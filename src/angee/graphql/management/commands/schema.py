"""Check the compose snapshot without rewriting it."""

from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from angee.graphql.sdl import SchemaIntegration


class Command(BaseCommand):
    help = "Check generated GraphQL schemas against the serving schemas."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--check", action="store_true", required=True)

    def handle(self, **options: Any) -> str:
        root = Path(settings.COMPOSE_OUTPUT_DIR)
        expected = SchemaIntegration.artifacts()
        directory = root / SchemaIntegration.external_root
        existing = {
            path.relative_to(root)
            for pattern in ("*.graphql", "*.metadata.json")
            for path in directory.glob(pattern)
        }
        stale = existing.difference(expected)
        for path, data in expected.items():
            if not (root / path).is_file() or (root / path).read_bytes() != data:
                stale.add(path)
        if stale:
            names = ", ".join(map(str, sorted(stale)))
            raise CommandError(f"Stale GraphQL artifacts: {names}. Run manage.py compose.")
        return "schema --check: ok"
