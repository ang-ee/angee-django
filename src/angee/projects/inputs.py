"""Data-only inputs for the project setup owner and its contributors."""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from angee.base.exceptions import django_validation_errors
from angee.scheduling.due import DueRule


class MilestoneTemplate(BaseModel):
    """A milestone's name is its stable identity within a setup template.

    A person setting a project up picks dates; a template phase carries a
    ``due_rule`` that resolves the target date in the new project.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    start_date: date | None = None
    target_date: date | None = None
    due_rule: DueRule | None = None

    @classmethod
    def values(cls, value: Any) -> dict[str, Any]:
        """Translate template errors into the standard model validation contract."""

        with django_validation_errors("milestones"):
            return cls.model_validate(value).model_dump()


class TaskOrder(BaseModel):
    """Visible neighbors around one board drop; Task owns their persisted scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    preceding: list[str]
    following: list[str]
