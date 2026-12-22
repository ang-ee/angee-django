"""Decisions' system checks, registered by ``DecisionsConfig.ready()``."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core import checks
from pydantic import TypeAdapter, ValidationError

from angee.decisions.contracts import DecisionKind

SETTING = "ANGEE_DECISIONS_KINDS"


def check_kinds(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Refuse an ``ANGEE_DECISIONS_KINDS`` that is not a mapping of decision kinds to their declarations.

    Each key is a ``Decision.kind`` exactly as its asker asks it, and each value a
    :class:`~angee.decisions.contracts.DecisionKind` (a non-blank ``label`` and an
    optional ``description``), so a misspelt declaration fails at start-up instead
    of on a card.
    """

    del app_configs, kwargs
    try:
        TypeAdapter(dict[str, DecisionKind]).validate_python(settings.ANGEE_DECISIONS_KINDS)
    except ValidationError as error:
        problem = error.errors()[0]
        where = ".".join(str(part) for part in problem["loc"])
        return [checks.Error(
            f"{SETTING} maps each decision kind to {{\"label\": ..., \"description\": ...}}: "
            f"{where or 'the setting'}: {problem['msg']}.",
            obj=SETTING,
            id="decisions.E005",
        )]
    return []
