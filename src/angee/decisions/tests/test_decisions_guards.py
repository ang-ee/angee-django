"""A declared decision method says what its caller needs through a guard beside it."""

from __future__ import annotations

import pytest
from django.core.exceptions import PermissionDenied
from django.db import models
from django.test.utils import isolate_apps
from rebac import actor_context
from tests.scopedemo.models import ProposalTarget

from angee.decisions.contracts import CallMethod, RecordActions
from angee.decisions.mixins import DecisionTargetMixin
from angee.iam.testing import create_user


def test_a_guard_is_asked_as_the_named_actor_with_the_calls_own_arguments(db: None) -> None:
    del db
    owner, other = create_user("guard-owner", audience="member"), create_user("guard-other", audience="member")
    with actor_context(owner):
        target, own = ProposalTarget.objects.create(name="Target"), ProposalTarget.objects.create(name="Own")
    with actor_context(other):
        foreign = ProposalTarget.objects.create(name="Foreign")

    def adopt(parent: ProposalTarget) -> RecordActions:
        return RecordActions(record=CallMethod(call="adopt", arguments={"parent": parent.sqid}))

    # The right is on the record the argument names, which a permission on the target could not say.
    adopt(own).guard(target, actor=owner)
    with pytest.raises(PermissionDenied, match="may not put a target under that one"):
        adopt(foreign).guard(target, actor=owner)
    # Whoever is ambient, the named actor is the one asked.
    with actor_context(owner):
        adopt(foreign).guard(target, actor=other)
    # A method without a guard, and an action that calls none, ask nothing.
    RecordActions(record=CallMethod(call="confirm")).guard(target, actor=other)
    RecordActions().guard(target, actor=other)
    target.refresh_from_db()
    assert target.parent_id is None and not target.confirmed


def test_the_check_names_a_guard_that_guards_nothing_is_no_method_or_takes_other_arguments() -> None:
    with isolate_apps():

        class Sound(DecisionTargetMixin, models.Model):
            decision_methods = ("release",)
            decision_guards = {"release": "check_release"}

            class Meta:
                app_label = "scopedemo"

            def release(self, to: str, *, note: str = "") -> None: ...

            def check_release(self, to: str, *, note: str = "") -> None: ...

        class Undeclared(Sound):
            decision_methods = ()

            class Meta:
                app_label = "scopedemo"

        class Absent(Sound):
            decision_guards = {"release": "check_releases"}

            class Meta:
                app_label = "scopedemo"

        class Mismatched(Sound):
            class Meta:
                app_label = "scopedemo"

            def check_release(self, to: str) -> None: ...  # type: ignore[override]

    def found(model: type[models.Model]) -> list[str]:
        return [error.id for error in model.check() if (error.id or "").startswith("decisions.")]

    assert [found(model) for model in (Sound, Undeclared, Absent, Mismatched)] == [
        [], ["decisions.E001"], ["decisions.E002"], ["decisions.E003"],
    ]
    assert found(ProposalTarget) == []
