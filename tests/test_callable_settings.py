"""Django checks and runtime callers share callable setting contracts."""

from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from angee.base.conf import check_callable_settings, get_callable, get_callables


def test_optional_callable_settings() -> None:
    assert get_callable("ANGEE_TEST_SINGLE") is None
    assert get_callables("ANGEE_TEST_MULTIPLE") == ()
    assert check_callable_settings(single=("ANGEE_TEST_SINGLE",), multiple=("ANGEE_TEST_MULTIPLE",)) == []
    with override_settings(ANGEE_TEST_SINGLE="", ANGEE_TEST_MULTIPLE=[]):
        assert get_callable("ANGEE_TEST_SINGLE") is None
        assert get_callables("ANGEE_TEST_MULTIPLE") == ()
        assert check_callable_settings(single=("ANGEE_TEST_SINGLE",), multiple=("ANGEE_TEST_MULTIPLE",)) == []


@pytest.mark.parametrize("sequence", [list, tuple])
def test_callable_settings_preserve_order_and_repeated_paths(sequence) -> None:
    paths = sequence(["builtins.sorted", "builtins.len", "builtins.sorted"])
    with override_settings(ANGEE_TEST_SINGLE="builtins.len", ANGEE_TEST_MULTIPLE=paths):
        assert get_callable("ANGEE_TEST_SINGLE") is len
        assert get_callables("ANGEE_TEST_MULTIPLE") == (sorted, len, sorted)
        assert check_callable_settings(single=("ANGEE_TEST_SINGLE",), multiple=("ANGEE_TEST_MULTIPLE",)) == []


@pytest.mark.parametrize("value", [
    None, [], ["builtins.len"], ("builtins.len", "builtins.sorted"), "builtins.MissingCallable", "builtins.Ellipsis",
])
def test_invalid_single_callable(value) -> None:
    with override_settings(ANGEE_TEST_SINGLE=value):
        with pytest.raises(ImproperlyConfigured, match="settings.ANGEE_TEST_SINGLE") as error:
            get_callable("ANGEE_TEST_SINGLE")
        [failure] = check_callable_settings(single=("ANGEE_TEST_SINGLE",))
        assert failure.id == "angee.E033"
        assert failure.msg == str(error.value)


@pytest.mark.parametrize("value", [None, "", "builtins.len", {"builtins.len"}, [""], [False]])
def test_invalid_ordered_callables(value) -> None:
    with override_settings(ANGEE_TEST_MULTIPLE=value):
        with pytest.raises(ImproperlyConfigured, match="settings.ANGEE_TEST_MULTIPLE") as error:
            get_callables("ANGEE_TEST_MULTIPLE")
        [failure] = check_callable_settings(multiple=("ANGEE_TEST_MULTIPLE",))
        assert failure.id == "angee.E033"
        assert failure.msg == str(error.value)


def test_checks_report_every_invalid_path_without_invoking_providers() -> None:
    with override_settings(
        ANGEE_TEST_SINGLE="builtins.MissingCallable",
        ANGEE_TEST_MULTIPLE=["builtins.len", "builtins.Ellipsis", "", "builtins.MissingCallable"],
    ):
        errors = check_callable_settings(single=("ANGEE_TEST_SINGLE",), multiple=("ANGEE_TEST_MULTIPLE",))
    assert [error.id for error in errors] == ["angee.E033"] * 4
    assert "MissingCallable" in errors[0].msg
    assert "not callable" in errors[1].msg
    assert "ANGEE_TEST_MULTIPLE" in errors[2].msg
    assert "MissingCallable" in errors[3].msg
