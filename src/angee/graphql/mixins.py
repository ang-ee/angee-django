"""Model policies for the GraphQL console."""

from __future__ import annotations

from typing import Any


class ImplementationChoicesMixin:
    """Own a model's offered implementations and additional metadata visibility."""

    @classmethod
    def include_impl_choice(cls, field_name: str, implementation: type[object]) -> bool:
        """Offer a registered implementation; this never authorizes record writes."""

        return True

    @classmethod
    def can_read_impl_choices(cls, field_name: str, actor: Any) -> bool:
        """Admit registry metadata only; this never authorizes record access."""

        return False
