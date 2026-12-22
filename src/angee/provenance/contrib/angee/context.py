"""Angee management and merge lifecycle attribution defaults."""

from __future__ import annotations

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from typing import Any

from django.db import models

from angee.provenance.context import ChangesetContext, changeset, current_changeset
from angee.provenance.querysets import model_history
from angee.server.management import PROCESS_COMMANDS as SERVER_COMMANDS


def management_context(
    command: str, argv: Sequence[str], options: Mapping[str, Any],
) -> ChangesetContext | nullcontext[None]:
    """Attribute command writes while servers, workers and tests own their boundaries."""

    del argv, options
    if command in SERVER_COMMANDS:
        return nullcontext()
    return changeset(fresh=True, activity="system", change_reason=f"manage.{command}", process=True)


@contextmanager
def merge_context(survivor: models.Model, *, join: bool = False) -> Generator[None]:
    """Preserve a whole fold's attribution, including an unchanged survivor.

    A merge's own boundary is its survivor even when the fold changes none of its
    columns, so a survivor with no history yet gets its baseline first: the revert
    reads the boundary from it (``ModelHistory.changeset_states``).
    """

    context = current_changeset() if join else None
    with changeset(
        fresh=context is None,
        activity="merge" if context is None else None,
        origin=survivor if context is None else None,
    ):
        if context is None and (history := model_history(type(survivor))) is not None and history.capture_enabled:
            history.record_baseline(survivor)
        yield
        if (context := current_changeset(required=True, record=True)) is not None:
            context.touched.append(type(survivor)._meta.label_lower)
