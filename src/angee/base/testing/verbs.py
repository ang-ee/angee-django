"""Inspect addon-owned methods for Python API contract tests."""

from collections.abc import Iterable

from django.db.models import Manager, Model, QuerySet


def public_addon_verbs(cls: type, *, addon: str, base: type = object) -> set[str]:
    """Find public methods declared by addon classes in the given hierarchy."""
    return {
        name
        for owner in cls.__mro__
        if owner.__module__.startswith(f"{addon}.") and issubclass(owner, base)
        for name, member in vars(owner).items()
        if not name.startswith("_") and (callable(member) or isinstance(member, (classmethod, staticmethod)))
    }


def manager_and_queryset_verbs(models: Iterable[type[Model]], *, addon: str) -> dict[str, set[str]]:
    """Group addon methods by model and the bound default manager or queryset."""
    verbs = {}
    for model in sorted(models, key=lambda model: model.__name__):
        manager = model._default_manager
        for kind, cls, base in (
            ("manager", type(manager), Manager),
            ("queryset", type(manager.all()), QuerySet),
        ):
            if names := public_addon_verbs(cls, addon=addon, base=base):
                verbs[f"{model.__name__}.{kind}"] = names
    return verbs
