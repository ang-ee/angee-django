"""Shared console action outcomes and selection policy."""

from __future__ import annotations

from typing import Self, cast

import strawberry
from django.core.exceptions import ValidationError
from strawberry.scalars import JSON

MAX_ACTION_SELECTION = 100


@strawberry.type
class ActionResult:
    """A console action outcome with optional form errors and created record ID."""

    ok: bool
    message: str
    code: str | None = None
    validation_errors: JSON | None = None
    id: strawberry.ID | None = None

    @classmethod
    def from_validation_error(cls, error: ValidationError) -> Self:
        """Keep Django field names aligned with the schema's snake_case arguments."""

        return cls(
            ok=False,
            message="; ".join(error.messages),
            code=getattr(error, "code", None),
            validation_errors=cast(JSON | None, getattr(error, "message_dict", None)),
        )


@strawberry.type
class ActionQuery:
    """Collection action policy shared by console clients."""

    @strawberry.field
    def action_selection_limit(self) -> int:
        """Maximum number of records in a bulk action."""

        return MAX_ACTION_SELECTION
