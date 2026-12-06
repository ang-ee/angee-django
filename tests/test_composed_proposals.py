"""Proposals remains independent of the optional Work integration."""

from pathlib import Path

import pytest

from tests.composed_host import run_composed_tests


def test_proposals_with_work_but_without_its_bridge(tmp_path: Path, subtests: pytest.Subtests) -> None:
    run_composed_tests(
        tmp_path,
        subtests,
        app=("angee.proposals", "angee.work"),
        sqlite=("angee.proposals.tests.test_proposals_calls_notes.CallWithWorkTests",),
    )
