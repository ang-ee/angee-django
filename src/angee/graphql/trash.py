"""Shared console mutations for trashable records."""

from __future__ import annotations

from typing import cast

import strawberry
from django.core.exceptions import NON_FIELD_ERRORS, ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import transaction
from rebac.resources import model_for_resource_type
from strawberry.scalars import JSON

from angee.base.models.identity import instance_from_public_id
from angee.base.models.trash import TrashMixin
from angee.graphql.actions import ActionResult


@strawberry.type
class TrashMutation:
    """Move a confirmed record to the trash or restore it."""

    @strawberry.mutation
    def trash_record(self, target_type: str, target_id: strawberry.ID, confirm: bool, reason: str = "") -> ActionResult:
        """Move one record to the trash with an optional reason."""

        return _change_trash(target_type, target_id, confirm, reason=reason)

    @strawberry.mutation
    def restore_record(self, target_type: str, target_id: strawberry.ID, confirm: bool) -> ActionResult:
        """Restore one record from the trash."""

        return _change_trash(target_type, target_id, confirm, reason=None)


def _change_trash(target_type: str, target_id: str, confirm: bool, *, reason: str | None) -> ActionResult:
    """A restore has no reason. Both verbs use the current actor's delete scope."""

    failure = "Restoring the record failed." if reason is None else "Moving the record to the trash failed."
    try:
        if not confirm:
            raise ValidationError({"confirm": "Confirm the change to apply it."})
        model = model_for_resource_type(target_type)
        if model is None or not issubclass(model, TrashMixin):
            raise ValidationError({"target_type": f"Records of type {target_type!r} cannot be trashed."})
        # Multi-table children share the permission and state of the row storing the flag.
        owner = cast(type[TrashMixin], model._meta.get_field("is_trashed").model)
        with transaction.atomic():
            rows = owner.objects.including_trashed().with_action("delete").trash_targets().select_for_update()
            record = instance_from_public_id(owner, target_id, queryset=rows)
            if record is None:
                message = f"{owner._meta.object_name} {target_id!r} was not found."
                return ActionResult(
                    ok=False, message=failure, validation_errors=cast(JSON, {NON_FIELD_ERRORS: [message]}),
                )
            if reason is None:
                record.restore()
                return ActionResult(ok=True, message="Restored from the trash.")
            record.trash(reason=reason)
            return ActionResult(ok=True, message="Moved to the trash.")
    except ValidationError as error:
        return ActionResult.from_validation_error(error)
    except (PermissionDenied, ObjectDoesNotExist):
        return ActionResult(ok=False, message=failure)
