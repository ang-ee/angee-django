"""Fixtures for the shared foundation, compiler and cross-addon contracts."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from angee.base.testing.fixtures import installed_app_registry as installed_app_registry
from angee.base.testing.packages import make_addon as make_addon
from angee.base.testing.packages import write_addon_package as write_addon_package
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import assert_private_hasura_insert_access as assert_private_hasura_insert_access
from angee.graphql.testing.schemas import addon_schema as addon_schema
from angee.iam.testing import create_platform_admin as create_platform_admin
from angee.iam.testing import create_user as create_user
from angee.integrate.testing.records import current_stream as current_stream
from angee.integrate.testing.records import make_integration as make_integration
from angee.knowledge.testing import vault_for as vault_for
from angee.projects.testing.fixtures import activity_catalog as activity_catalog
from tests.models import (
    Backend as Backend,
)
from tests.models import (
    Blob as Blob,
)
from tests.models import (
    Credential as Credential,
)
from tests.models import (
    Dashboard as Dashboard,
)
from tests.models import (
    DashboardWidget as DashboardWidget,
)
from tests.models import (
    Drive as Drive,
)
from tests.models import (
    ExternalAccount as ExternalAccount,
)
from tests.models import (
    Feed as Feed,
)
from tests.models import (
    FeedFollow as FeedFollow,
)
from tests.models import (
    File as File,
)
from tests.models import (
    Folder as Folder,
)
from tests.models import (
    Link as Link,
)
from tests.models import (
    MarkdownPage as MarkdownPage,
)
from tests.models import (
    MimeType as MimeType,
)
from tests.models import (
    NotionConnection as NotionConnection,
)
from tests.models import (
    OAuthClient as OAuthClient,
)
from tests.models import (
    Page as Page,
)
from tests.models import (
    PostMetrics as PostMetrics,
)
from tests.models import (
    Quota as Quota,
)
from tests.models import (
    RecordBinding as RecordBinding,
)
from tests.models import (
    Repository as Repository,
)
from tests.models import (
    Source as Source,
)
from tests.models import (
    Template as Template,
)
from tests.models import (
    Vault as Vault,
)
from tests.models import (
    VcsBridge as VcsBridge,
)
from tests.models import (
    Vendor as Vendor,
)
from tests.models import (
    WebhookSubscription as WebhookSubscription,
)
from tests.workflow_steps import child_graph as child_graph
from tests.workflow_steps import workflow_step_classes as workflow_step_classes

# Settings reloads in the suite compose through ProjectContract, which starts
# Sentry for a configured DSN; a developer's exported DSN never receives test errors.
os.environ.pop("SENTRY_DSN", None)


@pytest.fixture(scope="session", autouse=True)
def source_change_publishers() -> Iterator[None]:
    """Wire source-model feeds explicitly; these tests have no compiler receipt."""

    from angee.graphql.publishing import connect_change_publishers, disconnect_publishers

    connected = connect_change_publishers(GraphQLSchemas.from_discovery().render_publishers())
    try:
        yield
    finally:
        for model in connected:
            disconnect_publishers(model)
