"""Temporary imports for shared permission fixture callers."""

from angee.base.testing.permissions import explicit_grants as campaign_access
from angee.iam.testing import stable_user_factory as campaign_user
from angee.provenance.testing import relationship_snapshot as relationship_snapshot

__all__ = ["campaign_access", "campaign_user", "relationship_snapshot"]
