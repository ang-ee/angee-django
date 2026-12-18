"""The project launcher: django-compose's ``execute`` with a server ManagementUtility.

Enabled addons contribute command contexts through ``ANGEE_SERVER_COMMAND_CONTEXT``:
dotted factories called as ``factory(command, argv, options)`` after Django setup
and native parsing, entered in order around the winning command's ``execute``.
Administrative commands run under the project launcher's system context.
"""

from __future__ import annotations

from contextlib import ExitStack
from types import MappingProxyType
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.management import ManagementUtility
from django.utils.module_loading import import_string
from django_compose import management as compose_management
from rebac import system_context

PROCESS_COMMANDS = frozenset({"celery", "runserver", "serve", "test"})
"""Processes whose requests, tasks or tests establish their own contexts."""

BOOTSTRAP_COMMANDS = compose_management.MIGRATION_COMMANDS | {"check", "compose", "diffsettings"}
"""Commands that must run before the database or its audit table is available."""


class _Dispatch:
    """Enter configured contexts after native parsing, around command execution."""

    def __init__(self, command: Any) -> None:
        self.command = command

    def __getattr__(self, name: str) -> Any:
        return getattr(self.command, name)

    def run_from_argv(self, argv: list[str]) -> Any:
        """Adapt native execute after parsing, retaining the winning argv dispatcher.

        Custom run_from_argv implementations must call self.execute to participate.
        Factories receive command, original argv and read-only shallow-copied options.
        The native dispatcher continues to own parsing, errors and connection cleanup.
        """
        original_execute = self.command.execute
        missing = object()
        previous = vars(self.command).get("execute", missing)
        original_argv = tuple(argv)
        subcommand = original_argv[1]

        def execute(*args: Any, **options: Any) -> Any:
            with ExitStack() as stack:
                # Native runserver recovery fabricates ready flags, but not ready_event.
                if apps.ready_event.is_set():
                    parsed_options = MappingProxyType(options.copy())
                    for path in settings.ANGEE_SERVER_COMMAND_CONTEXT:
                        stack.enter_context(import_string(path)(subcommand, original_argv, parsed_options))
                    if subcommand not in PROCESS_COMMANDS and subcommand not in BOOTSTRAP_COMMANDS:
                        stack.enter_context(system_context(reason="manage.py"))
                return original_execute(*args, **options)

        self.command.execute = execute
        try:
            return self.command.run_from_argv(argv)
        finally:
            if previous is missing:
                del self.command.execute
            else:
                self.command.execute = previous


class ServerManagementUtility(ManagementUtility):
    """Use Django dispatch with Angee's post-parse command contexts."""

    def fetch_command(self, subcommand: str) -> Any:
        return _Dispatch(super().fetch_command(subcommand))


def execute(argv: list[str] | None = None) -> None:
    """Dispatch the trusted project CLI through the native Django launcher."""
    compose_management.execute(argv, utility_class=ServerManagementUtility)
