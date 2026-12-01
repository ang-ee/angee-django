"""System checks for the agents addon's rowless settings contracts."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core import checks
from pydantic import ValidationError

from angee.agents.constants import InferenceDeploymentApproval
from angee.base.validators import get_type_adapter

SETTING = "ANGEE_INFERENCE_APPROVED_DEPLOYMENTS"


def check_approved_deployments(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Refuse an approval lock that is not ``None`` or roles mapped to ``InferenceDeploymentApproval`` entries.

    A malformed lock fails closed at run time; this check fails it at startup
    instead, naming the first entry refused.
    """

    del app_configs, kwargs
    try:
        get_type_adapter(dict[str, list[InferenceDeploymentApproval]] | None).validate_python(
            getattr(settings, SETTING, None),
        )
    except ValidationError as error:
        issue = error.errors(include_url=False, include_input=False)[0]
        location = ".".join(str(part) for part in issue["loc"][1:])
        return [checks.Error(
            f"{SETTING} is invalid at {location or 'its root'}: {issue['msg']}. Each role maps to a list of "
            "entries naming backend, native_model and endpoint, with optional model and provider pins.",
            obj=SETTING,
            id="agents.E001",
        )]
    return []
