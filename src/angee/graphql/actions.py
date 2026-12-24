"""Shared GraphQL result type, guard, and target preflights for console domain actions.

In-band refusals preserve the error's declared ``DomainError`` / ``ValidationError``
code in nullable ``ActionResult.code``; errors without a code project ``None``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from typing import Any, ParamSpec, Self, TypeVar, cast

import strawberry
from django.core.exceptions import NON_FIELD_ERRORS, ImproperlyConfigured, ObjectDoesNotExist, ValidationError
from django.db import models, transaction
from rebac import PermissionDenied, RebacMixin, system_context
from rebac.managers import RebacQuerySet
from strawberry.scalars import JSON
from strawberry.utils.str_converters import to_camel_case
from strawberry_django.auth.utils import get_current_user

from angee.base.exceptions import DomainError, TransitionNotAllowed
from angee.base.permissions import require_rebac_queryset
from angee.graphql.ids import PublicID, instance_for_id, public_id_value
from angee.graphql.writes import instance_for_write
from graphql import GraphQLError

_ActionTarget = TypeVar("_ActionTarget", bound=models.Model)
_P = ParamSpec("_P")

logger = logging.getLogger(__name__)


class ActionTargetUnavailable(ValidationError):
    """A target preflight whose details stay in form errors under a generic banner."""


@strawberry.type
class ActionResult:
    """Outcome of a console domain action: a success flag and a human message.

    Returned by non-CRUD action mutations (sync, test, discover, open-document,
    …) so the client can surface a toast and refresh the affected record.

    On a guarded failure the action returns ``ok=False`` and may populate
    ``validation_errors`` — a field → messages map keyed by the argument names the
    form binds to (its arg descriptor ``name``s) — which a typed-args action form
    binds to its inputs, keeping the dialog open until ``ok=True``. Keys that match
    no argument surface at form level. Validation refusals remain in band even
    when also typed as ``DomainError``; other typed domain refusals propagate to
    the schema's stable-code GraphQL error projection.
    """

    ok: bool
    message: str
    code: str | None = None
    validation_errors: JSON | None = None
    id: strawberry.ID | None = None
    """Public id of the record the verb created, when the action creates one.

    A create-and-return verb (register a review, open a document) populates this so
    the client can route to or refresh the new record; a verb that only mutates an
    existing row leaves it ``None``.
    """

    @staticmethod
    def validation_error_map(
        error: ValidationError | None,
        *,
        camel_case_keys: bool = True,
    ) -> JSON | None:
        """Project field-keyed validation messages with caller-selected key casing."""

        # Django ValidationError has error_dict only for field-keyed errors.
        if error is None or not hasattr(error, "error_dict"):
            return None
        field_errors: dict[str, list[str]] = {}
        for field, messages in error.message_dict.items():
            key = field
            if camel_case_keys and field != NON_FIELD_ERRORS:
                key = to_camel_case(field)
            field_errors[key] = list(messages)
        return cast(JSON, field_errors) if field_errors else None

    @classmethod
    def from_error(cls, error: Exception, summary: str, *, camel_case_keys: bool = True) -> Self:
        """Return a failed result from a caught exception.

        A Django ``ValidationError`` carrying per-field messages (``error_dict``)
        becomes the in-band ``validation_errors`` map a typed-args action form binds
        to its inputs: field names default to camel case to match the GraphQL argument
        names the form binds to, and ``NON_FIELD_ERRORS`` (or any key that matches
        no argument) surfaces at form level. Other exceptions and validation errors
        with only non-field messages leave the map empty. ``DomainError`` and
        ``ValidationError`` codes are preserved when defined. ``message`` joins
        every validation message, and a settle toast is titled by it; a form that
        binds ``validation_errors``, and the record bar's toast, show each reason
        from the map and read ``message`` only when the map carries none. Target
        preflights and other exceptions keep the generic summary.
        """

        validation_errors = (
            cls.validation_error_map(error, camel_case_keys=camel_case_keys)
            if isinstance(error, ValidationError) else None
        )
        message = summary
        if isinstance(error, ValidationError) and not isinstance(error, ActionTargetUnavailable):
            message = "; ".join(error.messages) or summary
        return cls(
            ok=False,
            message=message,
            code=(error.code if isinstance(error, DomainError)
                  # Django ValidationError omits code on aggregate errors.
                  else getattr(error, "code", None) if isinstance(error, ValidationError) else None),
            validation_errors=validation_errors,
        )


@strawberry.input
class ActionSelectionInput:
    """One selected row and the revision the caller actually observed."""

    id: PublicID
    expected_revision: int


MAX_ACTION_SELECTION = 100


@strawberry.type
class ActionQuery:
    """Collection action policy shared by console clients."""

    @strawberry.field
    def action_selection_limit(self) -> int:
        """Publish the same bound every bulk action validates."""

        return MAX_ACTION_SELECTION


def validate_action_selection(selection: list[ActionSelectionInput]) -> None:
    """Validate one bound and identity rule before any row action starts.

    Empty, over-limit or duplicate selections are request validation errors
    (whole-request GraphQL errors), not per-row refusals. The server does not
    check selection membership in the client's listed collection; each verb
    checks its own actor scope, eligibility and observed revision.
    """

    if not 1 <= len(selection) <= MAX_ACTION_SELECTION or len({item.id for item in selection}) != len(selection):
        raise ValidationError({"selection": f"Select between 1 and {MAX_ACTION_SELECTION} distinct records."})


def many_actions(
    selection: list[ActionSelectionInput], run: Callable[[ActionSelectionInput], ActionResult],
) -> list[ActionResult]:
    """Compose single verbs in one transaction, retaining eligible-row successes.

    Refused rows roll back to their savepoint and are returned alongside successes
    in selection order. A whole-request failure rolls back all rows. Replays use
    each single verb's eligibility and revision contract, never skip stale checks.
    Over-limit or duplicate selections fail request validation with a whole-request
    GraphQL error. Membership in the client's listed collection is not checked.
    """

    validate_action_selection(selection)
    results: dict[str, ActionResult] = {}
    refused_errors = BASELINE_ACTION_ERRORS + (DomainError, PermissionDenied)
    with transaction.atomic():
        # Acquire row locks in one stable order even when callers select differently.
        for item in sorted(selection, key=lambda item: str(item.id)):
            try:
                with transaction.atomic():
                    result = run(item)
                    if not result.ok:
                        transaction.set_rollback(True)
            except refused_errors as error:
                result = ActionResult.from_error(error, "Action refused.")
            result.id = strawberry.ID(str(item.id))
            results[str(item.id)] = result
    return [results[str(item.id)] for item in selection]


BASELINE_ACTION_ERRORS: tuple[type[Exception], ...] = (
    ValidationError,
    TransitionNotAllowed,
    ObjectDoesNotExist,
)
"""Domain exceptions an action guard maps to an in-band :class:`ActionResult`.

An action resolver raises these naturally from the model, manager, or transition it
delegates to; :func:`action_guard` owns the uniform projection to
:meth:`ActionResult.from_error` (the in-band ``validation_errors`` path) so each
resolver body does not repeat the same try/except. An addon extends the set per
action with ``action_guard(..., errors=(MyDomainError,))``.
"""


def action_guard(
    summary: str,
    *,
    errors: tuple[type[Exception], ...] = (),
    camel_case_keys: bool = True,
    result_type: type[ActionResult] = ActionResult,
) -> Callable[[Callable[_P, ActionResult]], Callable[_P, ActionResult]]:
    """Decorate an action resolver so domain errors return an in-band ``ActionResult``.

    Runs the resolver body; a raised baseline domain error
    (:data:`BASELINE_ACTION_ERRORS`) — plus any addon-local ``errors`` — is mapped
    through :meth:`ActionResult.from_error` with ``summary`` as the fallback banner, so
    the body raises naturally and one owner projects the failure (a Django
    ``ValidationError`` carrying ``error_dict`` becomes the field-keyed in-band
    ``validation_errors`` map a typed-args form binds). Any other exception
    propagates as a GraphQL error. Validation errors always remain in band,
    including typed domain refusals. Other ``DomainError`` refusals propagate
    to the schema's stable-code projection, even when included in ``errors``.
    ``@wraps`` preserves the resolver signature so a
    Strawberry field decorated with it keeps its introspected arguments. Every
    expected refusal is returned without logging its traceback or submitted values;
    unexpected exceptions admitted by an addon's broad catch are logged at ERROR.
    ``camel_case_keys=False`` preserves authored field names for JSON form payloads.
    A typed result subclass keeps its own nullable fields on guarded refusals.
    """

    caught = BASELINE_ACTION_ERRORS + tuple(errors)

    def decorate(resolver: Callable[_P, ActionResult]) -> Callable[_P, ActionResult]:
        @wraps(resolver)
        def guarded(*args: _P.args, **kwargs: _P.kwargs) -> ActionResult:
            try:
                return resolver(*args, **kwargs)
            except ValidationError as error:
                return result_type.from_error(error, summary, camel_case_keys=camel_case_keys)
            except DomainError:
                raise
            except caught as error:
                if not isinstance(error, (*BASELINE_ACTION_ERRORS, PermissionDenied)):
                    logger.exception("GraphQL action %s failed", resolver.__name__)
                return result_type.from_error(error, summary, camel_case_keys=camel_case_keys)

        return guarded

    return decorate


def session_user(info: strawberry.Info) -> Any:
    """Return a signed-in session user, or deny contexts without authentication.

    Strawberry owns HTTP and WebSocket request resolution. Its missing-user
    exceptions represent an unauthenticated context at this action boundary.
    IAM and self-service resolvers compose this same gate.
    """

    try:
        user = get_current_user(info)
    except (AttributeError, KeyError, ValueError) as error:
        raise PermissionDenied("Authentication required.") from error
    if not (user is not None and user.is_authenticated):
        raise PermissionDenied("Authentication required.")
    return user


def authorized_action_target(
    info: strawberry.Info,
    model: type[_ActionTarget],
    id: PublicID,
    permission: str,
) -> _ActionTarget:
    """Return the actor-authorized row a domain action targets.

    The one owner of the action preflight ceremony (session gate → actor-scoped
    lookup → per-row permission check) that every in-band ``ActionResult`` verb
    repeats:

    1. An unauthenticated session raises ``rebac.PermissionDenied`` — a GraphQL
       error through the shared ``session_user`` gate, so the client
       re-authenticates instead of toasting.
    2. The row resolves through the actor's write-scoped queryset: a row the actor cannot
       reach reads as plain not-found, never an existence oracle.
    3. The resolved row must grant the per-row REBAC ``permission`` (e.g.
       ``"write"``, ``"write__status"``).

    Not-found and denied raise the non-field ``ActionTargetUnavailable`` shape
    :func:`action_guard` maps to an in-band :class:`ActionResult`: the verb's
    guard ``summary`` banners the toast while the specific reason rides
    ``validation_errors[NON_FIELD_ERRORS]``. The returned row stays bound to the
    actor, so the model write that follows runs under REBAC — this is the
    *actor-scoped* sibling of :func:`resolve_action_target`, which is *elevated*
    and leaves authorization to the caller.
    """

    session_user(info)
    instance = instance_for_write(model, id)
    return _require_action_permission(instance, model, id, permission)


def authorized_permission_target(
    info: strawberry.Info,
    model: type[_ActionTarget],
    id: PublicID,
    permission: str,
    *,
    queryset: RebacQuerySet[_ActionTarget] | None = None,
    shape: Callable[[models.QuerySet[_ActionTarget]], models.QuerySet[_ActionTarget]] | None = None,
) -> _ActionTarget:
    """Resolve a target through the exact requested permission scope.

    ``shape`` lets the verb's owner shape the lookup: keep rows another verb
    owns out of it, a row shaped away reading as not found; or read what the
    verb needs of the row in the same statement, an annotation.
    """

    user = session_user(info)
    rows = require_rebac_queryset(model, actor=user) if queryset is None else queryset.with_actor(user)
    scoped: models.QuerySet[_ActionTarget] = rows.with_action(permission)
    if shape is not None:
        scoped = shape(scoped)
    instance = instance_for_id(model, id, queryset=scoped)
    return _require_action_permission(instance, model, id, permission)


def _require_action_permission(
    instance: _ActionTarget | None,
    model: type[_ActionTarget],
    id: PublicID,
    permission: str,
) -> _ActionTarget:
    """Preserve the shared not-found and row-permission result contract."""

    if instance is None:
        raise ActionTargetUnavailable({NON_FIELD_ERRORS: [
            f"{model._meta.object_name} {public_id_value(id)!r} was not found.",
        ]})
    if not isinstance(instance, RebacMixin):
        raise ImproperlyConfigured(f"{model._meta.label} requires RebacMixin for an authorized action.")
    if not instance.has_access(permission):
        raise ActionTargetUnavailable({NON_FIELD_ERRORS: [
            f"You are not allowed to modify this {model._meta.verbose_name}.",
        ]})
    return instance


def resolve_action_target(
    model: type[_ActionTarget],
    id: PublicID,
    *,
    reason: str,
    queryset: models.QuerySet[_ActionTarget] | None = None,
    select_related: tuple[str, ...] = (),
) -> _ActionTarget:
    """Return an elevated action target addressed by one GraphQL public id.

    The caller owns actor authorization, usually with field ``permission_classes``
    (an operator/admin verb where the actor's role, not the row, authorizes).
    This helper owns the repeated action-write lookup shape: build the requested
    queryset, enter ``system_context`` for the row read, and raise a stable
    not-found error instead of leaking ``None`` into the action body. A missing
    row raises a ``BAD_USER_INPUT`` GraphQL error, matching the role-gated surface.

    For a domain verb authorized by the row itself (the ceremony
    session gate → actor-scoped lookup → per-row check, returning in-band
    failures), use :func:`authorized_action_target` instead.
    """

    active_queryset = queryset if queryset is not None else model._default_manager.all()

    if select_related:
        active_queryset = active_queryset.select_related(*select_related)
    with system_context(reason=reason):
        instance = instance_for_id(model, id, queryset=active_queryset)
    if instance is None:
        raise GraphQLError(
            f"{model._meta.object_name} {public_id_value(id)!r} was not found.",
            extensions={"code": "BAD_USER_INPUT"},
        )
    return cast(_ActionTarget, instance)


@contextmanager
def action_target(
    model: type[_ActionTarget],
    id: PublicID,
    *,
    reason: str,
    queryset: models.QuerySet[_ActionTarget] | None = None,
    select_related: tuple[str, ...] = (),
) -> Iterator[_ActionTarget]:
    """Yield a resolved action target inside the matching elevated context."""

    target = resolve_action_target(
        model,
        id,
        reason=reason,
        queryset=queryset,
        select_related=select_related,
    )
    with system_context(reason=reason):
        yield target
