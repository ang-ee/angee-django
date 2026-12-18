"""Base field types and exceptions that need no model of their own."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_color_field_accepts_only_hex_colours(project: Path) -> None:
    from django.core.exceptions import ValidationError

    from angee.base.fields import ColorField

    field = ColorField(blank=True)
    assert field.max_length == 7
    assert field.clean("#1a2B3c", None) == "#1a2B3c"
    with pytest.raises(ValidationError):
        field.clean("red", None)


def test_model_label_field_stores_the_canonical_label(project: Path) -> None:
    from django.apps import apps
    from django.core.exceptions import ValidationError

    from angee.base.fields import ModelLabelField

    field = ModelLabelField()
    assert field.clean("notes.note", None) == "notes.Note"
    assert ModelLabelField.get_model("notes.Note") is apps.get_model("notes", "Note")
    with pytest.raises(ValidationError):
        field.clean("notes.Missing", None)


def test_domain_error_requires_a_code_and_validation_errors_render_with_fields(project: Path) -> None:
    from django.core.exceptions import ValidationError

    from angee.base.exceptions import DomainError, exception_text

    class QuotaExceeded(DomainError):
        code = "QUOTA_EXCEEDED"

    assert str(QuotaExceeded()) == "QUOTA_EXCEEDED"
    with pytest.raises(TypeError):
        type("Nameless", (DomainError,), {})
    assert exception_text(ValidationError({"title": ["Too long."]})) == "title: Too long."
    assert exception_text(ValueError("plain")) == "plain"
