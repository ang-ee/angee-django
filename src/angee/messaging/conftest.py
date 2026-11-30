"""Load addon attribution support after the native test host fixture."""

from angee.base.testing.permissions import explicit_grants as campaign_access
from angee.iam.testing import stable_user_factory as campaign_user
from angee.projects.testing.fixtures import activity_catalog as activity_catalog

__all__ = ["campaign_access", "campaign_user"]

pytest_plugins = ("angee.provenance.testing.fixtures",)
