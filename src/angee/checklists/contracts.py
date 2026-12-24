"""The checklist a model declares and the outcome vocabulary its results use."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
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

CHECKLIST_RULE_VERSION = 2
"""The version of the stored answer's rule, part of every :attr:`Checklist.digest`.

The answer a stored checklist state keeps for a record's results
(``angee.checklists.managers._state_fields``): the status rule's statuses
(``angee.checklists.managers.ChecklistStatuses``), ``complete``, and what the
selection leaves ``unapplied`` (:class:`Unapplied`). Raise it with any change of
what that answer is for the same results, so every stored checklist state is
assessed again, at the next provision (``manage.py checklist_states``).
"""

SWITCHED_OFF = "switched_off"
"""The first code of the mark of an item its record's selection switches off."""
SWITCHED_ON = "switched_on"
"""The first code of the mark of an item switched on again before its check could run at the token."""
MARK_CODES: Mapping[str, str] = {
    SWITCHED_OFF: "Switched off: the check did not run.",
    SWITCHED_ON: "Switched on: checked once the current check run ends.",
}
"""The codes only a selection's marks carry, first, with what each means.

``ChecklistMixin.checklist`` declares them for every item of every model; a
donor that declares one again is a declaration problem (:meth:`Checklist.problems`),
and a finding carrying one is refused.
"""



class Unapplied(StrEnum):
    """What an item whose latest result does not follow its record's selection needs (``ChecklistState.unapplied``)."""

    OFF = "off"
    """Switched off, without its mark at the token: the selection marks it, whatever runs are open."""
    ON = "on"
    """Switched on, its latest result still its ``switched_off`` mark: the selection restores its result at the
    token or marks it ``switched_on``, whatever runs are open."""
    CHECK = "check"
    """Switched on, its ``switched_on`` mark standing: only its check settles it, in the run started once none is
    open at the token."""


RESERVED_CATEGORY_KEYS = frozenset({"status", "next_blocking"})
"""Category keys the record's own ``checklist_status`` and ``checklist_next_blocking`` filters claim."""

_CODE_FORMAT = re.compile(r"[a-z][a-z0-9_]*")
"""A finding code's spelling: one lowercase word, digits and underscores after its first letter."""


@dataclass(frozen=True)
class ChecklistFinding:
    """An evaluated item and the exact readable records supporting it.

    ``codes`` name why the item has its status, for a program to count and
    branch on, as :attr:`Checklist.codes` declares them for the item; ``detail``
    says it to a person. No status depends on them.
    """

    key: str
    status: str
    detail: str = ""
    evidence: Iterable[models.Model] = ()
    codes: tuple[str, ...] = ()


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
    ``description`` says what the item checks and how, in plain words for a
    person deciding whether to run it; it names, like the label, and no status
    depends on it.
    """

    key: str
    label: str
    category: str | None = None
    blocking: bool = False
    description: str = ""


@dataclass(frozen=True)
class Checklist:
    """A model's ordered categories and items, extended by composed donors through ``super()``.

    ``codes`` is the vocabulary of finding codes, by item key: the codes a
    finding for that item may carry. Under ``None`` are the codes a finding for
    any item may carry, for a rule that answers every item the same way.
    ``code_meanings`` says what each code means to a person, under the same
    keys, for the codes declared with one (:meth:`extend`).
    ``logic_versions`` is the version of each contributor's check logic, by the
    contributing addon's app label; the record's content token covers their
    :attr:`logic_digest`.
    """

    categories: tuple[ChecklistCategory, ...] = ()
    items: tuple[ChecklistItem, ...] = ()
    supersessions: Mapping[str, tuple[str, ...]] = field(default_factory=dict, hash=False)
    codes: Mapping[str | None, tuple[str, ...]] = field(default_factory=dict, hash=False)
    code_meanings: Mapping[str | None, Mapping[str, str]] = field(default_factory=dict, hash=False)
    logic_versions: Mapping[str, int] = field(default_factory=dict, hash=False)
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
        codes: Mapping[str | None, Iterable[str] | Mapping[str, str]] | None = None,
        logic_versions: Mapping[str, int] | None = None,
    ) -> Checklist:
        """Append declarations and name the findings that replace retired attention.

        Superseded attention remains visible until every replacement has a
        readable result on the current revision. ``codes`` appends to each
        named item's codes, whichever donor declared the item, and ``None``
        appends to the codes of every item; a mapping declares its codes with
        what each means (``{"over_limit": "Above the approval limit."}``).
        ``logic_versions`` declares the version of the donor's own check logic
        under its app label, once.
        """
        if supersessions is not None and self.supersessions.keys() & supersessions.keys():
            raise ValueError("A retired checklist key has more than one supersession declaration.")
        if logic_versions is not None and self.logic_versions.keys() & logic_versions.keys():
            raise ValueError("A checklist contributor declares its logic version more than once.")
        merged = dict(self.codes)
        meanings = {key: dict(declared) for key, declared in self.code_meanings.items()}
        for key, added in (codes or {}).items():
            merged[key] = (*merged.get(key, ()), *added)
            if isinstance(added, Mapping):
                meanings[key] = {**meanings.get(key, {}), **added}
        return Checklist(
            categories=(*self.categories, *categories), items=(*self.items, *items),
            supersessions={**self.supersessions, **(supersessions or {})}, codes=merged, code_meanings=meanings,
            logic_versions={**self.logic_versions, **(logic_versions or {})},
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
        again. Labels and codes are left out: they name, and no status depends on them;
        logic versions have :attr:`logic_digest`.
        """

        declaration = {
            "rule": CHECKLIST_RULE_VERSION,
            "categories": [category.key for category in self.categories],
            "items": [[item.key, item.category, item.blocking] for item in self.items],
            "supersessions": {key: list(keys) for key, keys in sorted(self.supersessions.items())},
        }
        return sha256(dumps(declaration, separators=(",", ":")).encode()).hexdigest()

    @cached_property
    def logic_digest(self) -> str:
        """Fingerprint the declared check-logic versions, for the record's content token to cover.

        A model whose checklist declares versions composes it into its
        ``checklist_revision_expression()``. A contributor that raises its
        version then changes every record's token, so the results read stale
        and the refresh that reaches the change checks them again; the earlier
        results stay as history. A closed record reads its results as recorded
        whatever its token, so only the records still checked are checked
        again. Left out of :attr:`digest`: a version changes what the checks
        find, not what the status rule reads.
        """

        return sha256(dumps(dict(self.logic_versions), sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def item(self, key: str) -> ChecklistItem | None:
        """Return the declared item for ``key``, or ``None`` for an undeclared or retired key."""

        return self._index.get(key)

    def category_items(self, category: str) -> tuple[ChecklistItem, ...]:
        """Return the items of one category, in declaration order."""

        return tuple(item for item in self.items if item.category == category)

    def item_codes(self, key: str) -> tuple[str, ...]:
        """Return the codes a finding for item ``key`` may carry: those of every item, then the item's own."""

        return (*self.codes.get(None, ()), *self.codes.get(key, ()))

    def code_meaning(self, key: str, code: str) -> str:
        """Return what ``code`` means on a finding for item ``key``: the item's own meaning, else every item's.

        Empty for a code declared without one.
        """

        return self.code_meanings.get(key, {}).get(code) or self.code_meanings.get(None, {}).get(code, "")

    def problems(self) -> list[str]:
        """Describe duplicate keys, unknown or reserved categories and misdeclared codes, for the system check."""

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
        every_item = self.codes.get(None, ())
        for coded, codes in sorted(self.codes.items(), key=lambda declared: declared[0] or ""):
            owner = "every item" if coded is None else f"item {coded!r}"
            if coded is not None and coded not in item_keys:
                problems.append(f"codes name the undeclared item {coded!r}")
            for code in dict.fromkeys(codes):
                if not (isinstance(code, str) and _CODE_FORMAT.fullmatch(code)):
                    problems.append(f"code {code!r} of {owner} is not a lowercase identifier")
            declared = codes if coded is None else (*every_item, *codes)
            for code in dict.fromkeys(code for code in codes if declared.count(code) > 1 and code not in MARK_CODES):
                problems.append(f"code {code!r} is declared more than once for {owner}")
            for code, meaning in self.code_meanings.get(coded, {}).items():
                if not (isinstance(meaning, str) and meaning.strip()):
                    problems.append(f"code {code!r} of {owner} has an empty meaning")
        for code in MARK_CODES:
            if every_item.count(code) > 1 or any(code in codes for coded, codes in self.codes.items() if coded):
                problems.append(f"code {code!r} is reserved for the selection's marks, which ChecklistMixin declares")
        for name, version in sorted(self.logic_versions.items(), key=lambda declared: str(declared[0])):
            if not (isinstance(name, str) and _CODE_FORMAT.fullmatch(name)):
                problems.append(f"logic version name {name!r} is not an app label")
            if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                problems.append(f"logic version {version!r} of {name!r} is not a positive integer")
        return problems
