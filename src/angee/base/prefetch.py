"""Use Django's prefetch protocol for model-computed relations."""

from collections.abc import Callable, Hashable, Iterable
from typing import Any, ClassVar

from django.db import models
from django.db.models.query import EmptyQuerySet
from rebac import to_subject_ref
from rebac.actors import is_sudo
from rebac.relation_loading import relation_actor

type Key = Callable[[Any], Hashable]
type Related = tuple[Iterable[Any], Key, Key]


class InstancePrefetch:
    """Declare a computed relation and populate it with Prefetch(..., to_attr=...)."""

    single: ClassVar[bool] = True
    name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    @staticmethod
    def reader(queryset: models.QuerySet[Any]) -> Any:
        return None if isinstance(queryset, EmptyQuerySet) else relation_actor(queryset)

    def related(self, instances: list[Any], queryset: models.QuerySet[Any]) -> Related:
        """Return related objects and the two functions Django uses to match them."""
        raise NotImplementedError

    def get_prefetch_querysets(
        self, instances: list[Any], querysets: list[models.QuerySet[Any]] | None = None,
    ) -> tuple[Iterable[Any], Key, Key, bool, str, bool]:
        if not querysets or len(querysets) != 1:
            raise ValueError(f"{self.name} needs exactly one prefetch queryset.")
        return (*self.related(instances, querysets[0]), self.single, self.name, False)


class ReaderBatch(InstancePrefetch):
    """Let a model populate per-instance answers for the queryset's reader."""

    def __init__(self, batch: str) -> None:
        self.batch = batch

    def related(self, instances: list[Any], queryset: models.QuerySet[Any]) -> Related:
        reader = self.reader(queryset)
        if instances and reader is not None:
            getattr(type(instances[0]), self.batch)(instances, reader)
        return (), id, id


class ReaderMemo:
    """Keep a computed value on its row, scoped to one reader and question."""

    def __init__(self, attribute: str) -> None:
        self.attribute = attribute

    def remember(self, row: Any, key: Hashable, actor: Any, value: Any) -> None:
        if actor is not None and not is_sudo() and value is not None:
            answers = vars(row).setdefault(self.attribute, {})
            answers[to_subject_ref(actor), key] = value

    def get(self, row: Any, key: Hashable, actor: Any) -> Any:
        if is_sudo() or actor is None:
            return None
        return vars(row).get(self.attribute, {}).get((to_subject_ref(actor), key))

    def forget(self, row: Any) -> None:
        vars(row).pop(self.attribute, None)


def prefetched(row: models.Model, to_attr: str, build: Callable[[], models.Prefetch]) -> Any:
    """Use the same owner-supplied prefetch for a single row and a list."""
    if to_attr not in vars(row):
        hint = build()
        if hint.to_attr != to_attr:
            raise ValueError(f"Expected a prefetch targeting {to_attr}.")
        models.prefetch_related_objects([row], hint)
    return getattr(row, to_attr)


def prefetched_objects(row: models.Model, relation: str) -> list[Any] | None:
    """Inspect a to-many prefetch without running the query on a miss."""
    related = getattr(row, "_prefetched_objects_cache", {}).get(relation)
    return None if related is None else related._result_cache
