"""Model-owned admission for methods offered by decision proposals."""

from collections.abc import Callable, Mapping
from inspect import Parameter, signature
from typing import Any, ClassVar

from django.core import checks
from django.db import models


class DecisionTargetMixin(models.Model):
    """Opt into decision method calls without exposing undeclared model verbs."""

    decision_methods: ClassVar[tuple[str, ...]] = ()
    """Methods admitted for proposals; their signatures validate supplied arguments."""

    decision_guards: ClassVar[Mapping[str, str]] = {}
    """For a declared method, the name of the method that says whether its caller may call it.

    A guard takes its method's own arguments and only reads. It runs as the
    person who would call the method, the ambient actor, and refuses by
    raising ``PermissionDenied`` or ``ValidationError`` with a sentence
    written for that person. The method calls its guard too, so one rule
    decides the answer that is tested and the act. ``decisions.E001`` to
    ``E003`` reject a guard of an undeclared method, a guard that is no
    method, and one whose parameters differ from its method's.
    """

    class Meta:
        abstract = True

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """Add the guard declarations to Django's model checks."""

        return [*super().check(**kwargs), *cls._check_decision_guards()]

    @classmethod
    def _check_decision_guards(cls) -> list[checks.CheckMessage]:
        errors: list[checks.CheckMessage] = []
        for method, guard in sorted(cls.decision_guards.items()):
            if method not in cls.decision_methods:
                errors.append(checks.Error(
                    f"{cls._meta.label} declares a guard for {method!r}, which decision_methods does not name.",
                    obj=cls, id="decisions.E001",
                ))
                continue
            guarded, guarding = getattr(cls, method, None), getattr(cls, guard, None)
            if not callable(guarding):
                errors.append(checks.Error(
                    f"{cls._meta.label} names {guard!r} as the guard of {method!r}, which is no method.",
                    obj=cls, id="decisions.E002",
                ))
            elif callable(guarded) and _parameters(guarded) != _parameters(guarding):
                errors.append(checks.Error(
                    f"{cls._meta.label}.{guard} must take the parameters of {method!r}, the method it guards.",
                    obj=cls, id="decisions.E003",
                ))
        return errors


def _parameters(function: Callable[..., Any]) -> list[tuple[str, Any]]:
    """A callable's parameters as a call sees them: each name with its kind."""

    parameters: Mapping[str, Parameter] = signature(function).parameters
    return [(parameter.name, parameter.kind) for parameter in parameters.values()]
