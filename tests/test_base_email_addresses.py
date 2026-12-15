"""How an email address is trimmed and the case its local part compares by: the names every keying owner reads."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from django.core.exceptions import ValidationError
from django.db import models
from hypothesis import given, settings
from hypothesis import strategies as st

from angee.base.fields.email import EmailField


def _every_code_point() -> Iterator[str]:
    return map(chr, range(0x110000))


def test_email_field_keeps_djangos_migration_definition() -> None:
    field = EmailField(blank=True)
    assert field.deconstruct() == models.EmailField(blank=True).deconstruct()
    assert isinstance(field.clone(), EmailField)
    assert field.normalize(" JOSÉ@EXAMPLE.TEST ") == "josé@example.test"


def test_an_address_is_trimmed_of_ascii_whitespace_and_no_other() -> None:
    """The ASCII characters ``str.isspace`` holds, derived in the source and pinned here; a non-ASCII space stays."""

    assert "".join(char for char in map(chr, range(128)) if not EmailField.trim(char)) == (
        "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f "
    )
    assert EmailField.trim("\u00a0kate@example.test\u3000") == "\u00a0kate@example.test\u3000"


def test_an_address_any_other_space_still_pads_once_trimmed_is_refused_under_the_owners_key() -> None:
    """Every non-ASCII space at either end, after the ASCII trim, is refused under the caller's key with one wording
    and code; ASCII padding and a space inside the address are not this refusal's."""

    spaces = [character for character in _every_code_point() if character.isspace() and not character.isascii()]
    assert len(spaces) == 19
    for space in spaces:
        for padded in (f"{space}kate@example.test", f"kate@example.test{space}", f" {space}kate@example.test\t"):
            with pytest.raises(ValidationError) as refused:
                EmailField.require_unpadded_address(padded, key="value")
            assert refused.value.message_dict == {"value": ["An email address has no space at either end."]}
            assert [error.code for error in refused.value.error_dict["value"]] == ["invalid"]
    for kept in (" \tkate@example.test\n", "kate@example.test", "kate\u3000x@example.test", ""):
        EmailField.require_unpadded_address(kept, key="email")


def test_the_local_part_keeps_exactly_the_characters_whose_lower_case_would_be_ascii_or_of_another_length() -> None:
    """The kept set is computed from ``str.lower``, never listed: today it is the Kelvin sign and ``İ``.

    A later Unicode version that widens or narrows the set fails here, where the change is seen.
    """

    kept = {
        character for character in _every_code_point()
        if character.lower() != character and EmailField.normalize_local_part(character) == character
    }
    assert kept == {"\u212a", "İ"}


def test_the_local_part_is_lower_cased_run_by_run_so_a_final_sigma_reads_its_neighbours() -> None:
    """Each run between kept characters is lower-cased as one string: ``ΟΔΟΣ`` is ``οδος``, as ``str.lower`` gives it,
    and a run that ends at a kept character ends there."""

    assert EmailField.normalize_local_part("ΟΔΟΣ") == "οδος"
    assert EmailField.normalize_local_part("οδος") == "οδος"
    assert EmailField.normalize_local_part("οδοσ") == "οδοσ"
    assert EmailField.normalize_local_part("ΣΑΣ") == "σας"
    assert EmailField.normalize_local_part("ΟΔΟΣ.Χ") == "οδοσ.χ"
    assert EmailField.normalize_local_part("ΟΔΟΣ\u212aATE") == "οδος\u212aate"
    assert EmailField.normalize_local_part("\u212aATE") == "\u212aate"
    assert EmailField.normalize_local_part("İLKER") == "İlker"
    assert EmailField.normalize_local_part("JOSÉ") == "josé"
    assert EmailField.normalize_local_part("\u212bNGSTRÖM") == "ångström"
    assert EmailField.normalize_local_part("\u2126HM") == "ωhm"
    assert EmailField.normalize_local_part("STRAẞE") == "straße"


def test_every_character_str_lower_returns_is_its_own_key() -> None:
    """A key stored as ``str.lower`` gave it is its own key, code point by code point: what lets an owner that stores
    keys unversioned (iam's account email) compose the rule without a data step. A change that breaks it fails here."""

    moved = [character for character in _every_code_point()
             if EmailField.normalize_local_part(character.lower()) != character.lower()]
    assert moved == []


@settings(deadline=None, max_examples=500)
@given(st.text(alphabet=st.sampled_from(
    "aAkK\u212aİiΣσςΟΔÉéßẞ\u0301.'-+1 "
) | st.characters(), max_size=16))
def test_a_value_str_lower_returned_is_its_own_key_and_without_kept_characters_the_rule_is_str_lower(text: str) -> None:
    """Over strings: ``str.lower``'s output keys as itself, and a value with no kept character keys as ``str.lower``
    gives it, its final sigmas included."""

    assert EmailField.normalize_local_part(text.lower()) == text.lower()
    if "\u212a" not in text and "İ" not in text:
        assert EmailField.normalize_local_part(text) == text.lower()
