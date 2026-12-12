"""The checklist a model declares and the outcome vocabulary its results use."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from hashlib import sha256
from json import dumps

from django.db import models


class ChecklistStatus(models.TextChoices):
    """The closed outcome vocabulary of one checklist item, each named as a reader meets it."""

    PASSED = "passed", "Passed"
    RISK = "risk", "Worth a look"
    CONFLICT = "conflict", "Doesn't match"
    UNRESOLVED = "unresolved", "Not settled"
    NOT_CHECKED = "not_checked", "Not checked yet"
    NOT_APPLICABLE = "not_applicable", "Not applicable"


ATTENTION_STATUSES: tuple[ChecklistStatus, ...] = (
    ChecklistStatus.CONFLICT,
    ChecklistStatus.RISK,
    ChecklistStatus.UNRESOLVED,
)
"""The statuses needing attention, strongest first; a record and its categories take the strongest."""

PASSING_STATUSES: tuple[ChecklistStatus, ...] = (ChecklistStatus.PASSED, ChecklistStatus.NOT_APPLICABLE)
"""The statuses a content change turns unresolved, and the ones a blocking item needs."""

CHECKLIST_RULE_VERSION = 1
"""The status rule's version (``angee.checklists.managers.ChecklistStatuses``), part of every :attr:`Checklist.digest`.

Raise it with any change of what the rule answers for the same results, so
every stored checklist state is assessed again under the new rule.
"""

RESERVED_CATEGORY_KEYS = frozenset({"status", "next_blocking"})
"""Category keys the record's own ``checklist_status`` and ``checklist_next_blocking`` filters claim."""


@dataclass(frozen=True)
class ChecklistFinding:
    """An evaluated item and the exact readable records supporting it."""

    key: str
    status: str
    detail: str = ""
    evidence: Iterable[models.Model] = ()


@dataclass(frozen=True)
class ChecklistWait:
    """What one item waits on, as one reader meets it: something a person has to act on.

    ``record`` is what the reader opens to act or to look, such as an open
    question, or ``None`` when they may not read it. ``people`` names who is
    asked, as far as the reader may know. ``mine`` says the reader is one who
    may act.
    """

    record: models.Model | None = None
    people: tuple[str, ...] = ()
    mine: bool = False


@dataclass(frozen=True)
class ChecklistCategory:
    """One labelled group of items; a checklist's categories are ordered as declared."""

    key: str
    label: str


@dataclass(frozen=True)
class ChecklistItem:
    """One declared item: its key, its label and the category it belongs to.

    ``blocking`` marks the items a consumer's gate reads (a decision's
    ``validate_verdict``, a verb's blocker); the checklist itself never refuses.
    """

    key: str
    label: str
    category: str | None = None
    blocking: bool = False


@dataclass(frozen=True)
class Checklist:
    """A model's ordered categories and items, extended by composed donors through ``super()``."""

    categories: tuple[ChecklistCategory, ...] = ()
    items: tuple[ChecklistItem, ...] = ()
    supersessions: Mapping[str, tuple[str, ...]] = field(default_factory=dict, hash=False)
    _index: dict[str, ChecklistItem] = field(init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        """Index items by key; a duplicate is a declaration error the system check reports."""

        object.__setattr__(self, "_index", {item.key: item for item in self.items})

    def extend(
        self,
        *,
        categories: Iterable[ChecklistCategory] = (),
        items: Iterable[ChecklistItem] = (),
        supersessions: Mapping[str, tuple[str, ...]] | None = None,
    ) -> Checklist:
        """Append declarations and name the findings that replace retired attention.

        Superseded attention remains visible until every replacement has a
        readable result on the current revision.
        """
        if supersessions is not None and self.supersessions.keys() & supersessions.keys():
            raise ValueError("A retired checklist key has more than one supersession declaration.")
        return Checklist(
            categories=(*self.categories, *categories), items=(*self.items, *items),
            supersessions={**self.supersessions, **(supersessions or {})},
        )

    @property
    def keys(self) -> tuple[str, ...]:
        """The declared item keys, in declaration order."""

        return tuple(item.key for item in self.items)

    @cached_property
    def digest(self) -> str:
        """Fingerprint what the status rule reads of this declaration, and the rule's version.

        Categories, items and supersessions, under :data:`CHECKLIST_RULE_VERSION`:
        a stored checklist state assessed under another declaration or another
        rule carries another digest, so the state's owner knows to assess it
        again. Labels are left out: they name, and no status depends on them.
        """

        declaration = {
            "rule": CHECKLIST_RULE_VERSION,
            "categories": [category.key for category in self.categories],
            "items": [[item.key, item.category, item.blocking] for item in self.items],
            "supersessions": {key: list(keys) for key, keys in sorted(self.supersessions.items())},
        }
        return sha256(dumps(declaration, separators=(",", ":")).encode()).hexdigest()

    def item(self, key: str) -> ChecklistItem | None:
        """Return the declared item for ``key``, or ``None`` for an undeclared or retired key."""

        return self._index.get(key)

    def category_items(self, category: str) -> tuple[ChecklistItem, ...]:
        """Return the items of one category, in declaration order."""

        return tuple(item for item in self.items if item.category == category)

    def problems(self) -> list[str]:
        """Describe duplicate keys and unknown or reserved categories, for the system check."""

        problems: list[str] = []
        category_keys = [category.key for category in self.categories]
        for key in sorted({key for key in category_keys if category_keys.count(key) > 1}):
            problems.append(f"category {key!r} is declared more than once")
        for key in sorted(set(category_keys) & RESERVED_CATEGORY_KEYS):
            problems.append(f"category {key!r} is reserved")
        item_keys = [item.key for item in self.items]
        for key in sorted({key for key in item_keys if item_keys.count(key) > 1}):
            problems.append(f"item {key!r} is declared more than once")
        for item in self.items:
            if item.category is not None and item.category not in category_keys:
                problems.append(f"item {item.key!r} names the undeclared category {item.category!r}")
        for key, replacements in sorted(self.supersessions.items()):
            if key in item_keys:
                problems.append(f"superseded item {key!r} is still declared")
            if not replacements or len(set(replacements)) != len(replacements):
                problems.append(f"superseded item {key!r} requires distinct replacement keys")
            if missing := set(replacements) - set(item_keys):
                problems.append(f"superseded item {key!r} names undeclared replacements {sorted(missing)!r}")
        return problems
