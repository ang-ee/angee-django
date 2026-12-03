"""Import a local Markdown directory into a writable Knowledge vault."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError, CommandParser
from rebac import PermissionDenied, actor_context, system_context

from angee.knowledge.import_markdown import import_markdown_directory


class Command(BaseCommand):
    help = "Reconcile a Markdown directory with Knowledge pages and report JSON counts."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("directory", type=Path, help="Root of the local Markdown directory.")
        parser.add_argument("--actor", required=True, help="Active user's login (the user model's USERNAME_FIELD).")
        parser.add_argument("--vault", required=True, help="Existing writable Knowledge vault public ID.")
        parser.add_argument("--source", required=True, help="Stable source name within the selected vault.")

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            with system_context(reason="knowledge.import_markdown.actor"):
                actor = get_user_model().objects.get_by_natural_key(options["actor"])
            if not actor.is_active:
                raise ValueError("The import actor must be active.")
            with actor_context(actor):
                vaults = apps.get_model("knowledge", "Vault").objects.untrashed()
                vault = vaults.from_public_id(options["vault"])
                if vault is None:
                    raise ValueError("The selected vault must exist, be readable and untrashed.")
                result = import_markdown_directory(vault, options["source"], options["directory"])
        except (ObjectDoesNotExist, OSError, PermissionDenied, ValueError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(json.dumps(asdict(result), sort_keys=True))
