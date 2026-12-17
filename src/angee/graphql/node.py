"""The identity every GraphQL record type shares."""

from __future__ import annotations

import strawberry


@strawberry.interface(name="Node")
class AngeeNode:
    """A record whose ``id`` is its public id, never the database key."""

    @strawberry.field(description="The public ID of this object.")
    def id(self) -> strawberry.ID:
        return strawberry.ID(self.public_id)
