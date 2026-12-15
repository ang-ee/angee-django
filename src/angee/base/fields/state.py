"""Choice fields for recorded state and semantic presentation tones."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from enum import Enum
from typing import Any, Literal, Protocol, cast, overload

from django.db import models
from django.db.models.query_utils import DeferredAttribute
from django.utils.functional import Promise
from django_choices_field import TextChoicesField

StatusDisplay = Literal["pill", "dot", "text"]


def enum_member_for(choices_enum: Any, value: Any) -> Any | None:
    """Resolve a TextChoices member, its GraphQL name, or its stored value."""
    if isinstance(value, choices_enum):
        return value
    raw = value.value if isinstance(value, Enum) else value
    name = str(raw).strip() if raw is not None else ""
    if not name:
        return None
    member = choices_enum.__members__.get(name)
    if member is not None:
        return member
    try:
        return choices_enum(raw)
    except (TypeError, ValueError):
        return None


class StateAssignmentGuard(Protocol):
    """The declaration that adjudicates assignments to a guarded column."""

    def assign(
        self, instance: models.Model, field: StateField, value: Any, load: Callable[[], Any],
    ) -> None: ...

    def hydrate(self, instances: Sequence[models.Model], field: StateField) -> AbstractContextManager[None]: ...


class StateAttribute(DeferredAttribute):
    """Delegate a guarded write while retaining Django's deferred loading."""

    def __set__(self, instance: models.Model, value: Any) -> None:
        field = cast(StateField, self.field)
        guard = field.transition_guard
        if guard is None:
            instance.__dict__[field.attname] = value
            return
        guard.assign(instance, field, value, lambda: self.__get__(instance, type(instance)))

    def fetch_many(self, instances: Sequence[models.Model]) -> None:
        field = cast(StateField, self.field)
        guard = field.transition_guard
        # Django's FETCH_PEERS writes through the descriptor without calling refresh_from_db.
        scope = guard.hydrate(instances, field) if guard is not None else nullcontext()
        with scope:
            super().fetch_many(instances)


class StateField[C: models.TextChoices | None](TextChoicesField[C]):
    """An indexed TextChoices column with optional status presentation."""

    descriptor_class = StateAttribute
    transition_guard: StateAssignmentGuard | None = None
    angee_widget = "select"

    @overload
    def __init__[E: models.TextChoices](
        self: StateField[E], *, choices_enum: type[E], null: Literal[False] = False,
        status_display: StatusDisplay | None = None, **kwargs: Any,
    ) -> None: ...

    @overload
    def __init__[E: models.TextChoices](
        self: StateField[E | None], *, choices_enum: type[E], null: Literal[True],
        status_display: StatusDisplay | None = None, **kwargs: Any,
    ) -> None: ...

    @overload
    def __init__(
        self: StateField[models.TextChoices], *, choices: Sequence[tuple[str | None, str | Promise]],
        choices_enum: None = None, null: Literal[False] = False,
        status_display: StatusDisplay | None = None, **kwargs: Any,
    ) -> None: ...

    @overload
    def __init__(
        self: StateField[models.TextChoices | None], *, choices: Sequence[tuple[str | None, str | Promise]],
        choices_enum: None = None, null: Literal[True],
        status_display: StatusDisplay | None = None, **kwargs: Any,
    ) -> None: ...

    def __init__(
        self, *, choices_enum: type[models.TextChoices] | None = None, null: bool = False,
        status_display: StatusDisplay | None = None, **kwargs: Any,
    ) -> None:
        self.angee_status_display = status_display
        kwargs.setdefault("db_index", True)
        super().__init__(choices_enum=choices_enum, null=null, **kwargs)

    def deconstruct(self) -> tuple[str, str, Sequence[Any], dict[str, Any]]:
        name, path, args, kwargs = super().deconstruct()
        kwargs["db_index"] = self.db_index
        return name, path, args, kwargs

    def to_python(self, value: Any) -> Any:
        member = enum_member_for(self.choices_enum, value)
        if member is not None:
            return member
        return super().to_python(value.value if isinstance(value, Enum) else value)

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        value = self.to_python(super().pre_save(model_instance, add))
        setattr(model_instance, self.attname, value)
        return value


class ToneField(StateField):
    """A state field rendered using the palette named by its stored value."""

    angee_widget = "tone"
