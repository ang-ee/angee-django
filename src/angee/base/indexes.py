"""Indexes that can be declared on abstract models."""

from collections.abc import Sequence
from typing import Any

from django.db import models


class PatternOpsIndex(models.Index):
    """Give each concrete table its own Django-generated prefix index name."""

    def __init__(self, *args: Any, opclasses: Sequence[str] = (), **kwargs: Any) -> None:
        # Django requires a name at construction for a normal opclass index.
        super().__init__(*args, **kwargs)
        if opclasses and len(opclasses) != len(self.fields):
            raise ValueError("Specify one operator class per indexed field.")
        self.opclasses = tuple(opclasses)
