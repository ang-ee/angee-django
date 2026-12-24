"""GraphQL answers each refusal with the code clients match on and hides every other error."""

import logging

import pytest
import strawberry
from django.core.exceptions import BadRequest, ObjectDoesNotExist, PermissionDenied, ValidationError
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from rebac import MissingActorError

from angee.base.exceptions import DomainError, StaleRevisionError, TransitionNotAllowed
from angee.graphql.schema import AngeeSchema


class QuotaExceeded(DomainError):
    code = "QUOTA_EXCEEDED"


class PreviewOnly(DomainError):
    code = "PREVIEW_ONLY"
    kind = "denial"


class KeySpent(DomainError):
    code = "KEY_SPENT"

    def __init__(self, detail: str) -> None:
        Exception.__init__(self, detail)


def answer(error: BaseException) -> dict:
    @strawberry.type
    class Query:
        @strawberry.field
        def fail(self) -> str:
            raise error

    result = AngeeSchema(query=Query).execute_sync("{ fail }")
    (only,) = result.errors
    return only.formatted


REFUSED = "The requested operation was refused."


@pytest.mark.parametrize("error,message,extensions", [
    (MissingActorError(), "Authentication required.", {"code": "UNAUTHENTICATED", "kind": "denial"}),
    (PermissionDenied("actor 7 lacks note:edit"), "Permission denied.",
     {"code": "PERMISSION_DENIED", "kind": "denial"}),
    (QuotaExceeded(), "QUOTA_EXCEEDED", {"code": "QUOTA_EXCEEDED", "kind": "refusal"}),
    (QuotaExceeded("You are over your quota."), "You are over your quota.",
     {"code": "QUOTA_EXCEEDED", "kind": "refusal"}),
    (KeySpent("key 7 holds other content"), "KEY_SPENT", {"code": "KEY_SPENT", "kind": "refusal"}),
    (PreviewOnly(), "PREVIEW_ONLY", {"code": "PREVIEW_ONLY", "kind": "denial"}),
    (StaleRevisionError(expected=3, current=4), "STALE_REVISION",
     {"code": "STALE_REVISION", "kind": "refusal", "current_revision": 4}),
    (StaleRevisionError(expected=3, current=None), "STALE_REVISION",
     {"code": "STALE_REVISION", "kind": "refusal", "current_revision": None}),
    (TransitionNotAllowed("draft -> archived"), REFUSED, {"code": "BAD_USER_INPUT", "kind": "refusal"}),
    (ObjectDoesNotExist("Note 9"), REFUSED, {"code": "BAD_USER_INPUT", "kind": "refusal"}),
    (BadRequest("Pass either id or key."), "Pass either id or key.", {"code": "BAD_USER_INPUT", "kind": "refusal"}),
])
def test_refusals_carry_their_code(error, message, extensions):
    formatted = answer(error)
    assert formatted["message"] == message
    assert formatted["extensions"] == extensions


def test_validation_messages_keep_the_schema_field_names():
    formatted = answer(ValidationError({
        "due_date": ["Must be in the future."],
        "lines.0.amount": ["Required."],
        "__all__": ["Pick a project first."],
    }))
    assert formatted["extensions"]["code"] == "VALIDATION"
    assert formatted["extensions"]["validationErrors"] == {
        "due_date": ["Must be in the future."],
        "lines.0.amount": ["Required."],
    }
    assert formatted["extensions"]["formErrors"] == ["Pick a project first."]


def test_validation_without_fields_is_a_form_error():
    assert answer(ValidationError("Not ready."))["extensions"] == {
        "code": "VALIDATION", "kind": "refusal", "validationErrors": {}, "formErrors": ["Not ready."],
    }


def test_validation_wrapped_in_another_error_is_still_found():
    try:
        try:
            raise ValidationError({"name": "Required."})
        except ValidationError as cause:
            raise RuntimeError("save failed") from cause
    except RuntimeError as error:
        wrapped = error
    assert answer(wrapped)["extensions"]["validationErrors"] == {"name": ["Required."]}


def test_bug_raised_while_handling_a_validation_error_is_still_a_bug():
    try:
        try:
            raise ValidationError("Not ready.")
        except ValidationError:
            {}["missing"]
    except KeyError as error:
        bug = error
    assert answer(bug)["extensions"] == {"code": "INTERNAL", "kind": "internal"}


def test_pydantic_error_from_our_own_code_is_a_bug():
    class Reply(BaseModel):
        count: int

    try:
        Reply(count="many")
    except PydanticValidationError as error:
        bad_reply = error
    assert answer(bad_reply)["extensions"] == {"code": "INTERNAL", "kind": "internal"}


def test_bug_is_hidden_from_client_and_logged_without_its_value(caplog):
    with caplog.at_level(logging.ERROR, logger="angee.graphql.schema"):
        formatted = answer(RuntimeError("token=s3cret"))
    assert formatted["message"] == "An unexpected error occurred."
    assert formatted["extensions"] == {"code": "INTERNAL", "kind": "internal"}
    assert "RuntimeError" in caplog.text
    assert "s3cret" not in caplog.text


def test_query_errors_pass_through_unchanged():
    @strawberry.type
    class Query:
        ok: str = "yes"

    (error,) = AngeeSchema(query=Query).execute_sync("{ missing }").errors
    assert "missing" in error.message


@pytest.mark.parametrize("attributes", [{"code": ""}, {"code": "SEAT_DENIED", "kind": "denied"}])
def test_a_domain_error_without_a_code_or_with_an_unknown_kind_is_refused_at_definition(attributes):
    with pytest.raises(TypeError):
        type("Broken", (DomainError,), attributes)
