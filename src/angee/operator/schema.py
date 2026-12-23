"""GraphQL bridge field for the local Angee operator daemon."""

from __future__ import annotations

from datetime import datetime

import strawberry
from rebac import ObjectRef, SubjectRef, current_actor
from rebac.backends import backend
from rebac.field_visibility import check_field_access

from angee.operator.daemon import OperatorDaemon

_CONNECTION = ObjectRef("operator/connection", "default")


def connection_reader() -> SubjectRef | None:
    """Return the current actor only if allowed to read the default operator connection."""
    actor = current_actor()
    if actor is None:
        return None
    access = check_field_access(backend(), subject=actor, action="read", resource=_CONNECTION)
    return actor if access.allowed else None


@strawberry.type
class OperatorConnectionInfo:
    """Browser-visible endpoint and bearer for the operator daemon."""

    endpoint: str
    token: str
    expires_at: datetime
    restart_job: str | None
    """Template-selected entry job for restarting the application dependency chain."""


@strawberry.type
class OperatorQuery:
    """Operator daemon bridge queries."""

    @strawberry.field
    def operator_connection(self) -> OperatorConnectionInfo | None:
        """Return the daemon connection for operator admins, else ``None``.

        ``None`` is the single "no access" shape: the actor lacks ``read`` on the
        operator connection (no operator-admin role / not a platform admin), or no
        token could be minted (the daemon is unconfigured or unreachable). The
        admin bearer stays server-side; the browser receives a short-lived, scoped
        token minted per actor, so a leaked browser token expires and never
        carries root access.
        """

        actor = connection_reader()
        if actor is None:
            return None
        daemon = OperatorDaemon.from_settings()
        token = daemon.mint_token(str(actor.object))
        if token is None:
            return None
        return OperatorConnectionInfo(
            endpoint=daemon.endpoint,
            token=token.token,
            expires_at=token.expires_at,
            restart_job=daemon.restart_job,
        )


schemas = {
    "console": {
        "query": [OperatorQuery],
        "types": [OperatorConnectionInfo],
    },
}
"""GraphQL contributions installed by the operator addon (console surface)."""
