"""Shared pytest infrastructure for framework-core and source-addon tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from django.db import models
from rebac import ObjectRef, system_context, to_object_ref

from angee.agents.testing import models as agents_models  # noqa: F401 -- register shared FK targets
from angee.agents.testing.providers import StubInferenceBackend as StubInferenceBackend
from angee.base.testing.fixtures import installed_app_registry as installed_app_registry
from angee.base.testing.packages import addon_fixture_resources as addon_fixture_resources
from angee.base.testing.packages import make_addon as make_addon
from angee.base.testing.packages import write_addon_package as write_addon_package
from angee.checklists.testing import models as checklists_models  # noqa: F401 -- register checklist results
from angee.decisions.testing import models as decisions_models  # noqa: F401 -- register shared FK targets
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import assert_private_hasura_insert_access as assert_private_hasura_insert_access
from angee.graphql.testing.schemas import addon_schema as addon_schema
from angee.iam.testing import create_platform_admin as create_platform_admin
from angee.iam.testing import create_user as create_user
from angee.iam_integrate_oidc.models import CredentialOidc as AbstractCredentialOidc
from angee.iam_integrate_oidc.models import OAuthClientOidc as AbstractOAuthClientOidc
from angee.iam_messaging.testing import models as iam_messaging_models  # noqa: F401 -- register sign-in links
from angee.intake.models import Need as AbstractNeed
from angee.integrate.models import Credential as AbstractCredential
from angee.integrate.models import ExternalAccount as AbstractExternalAccount
from angee.integrate.models import OAuthClient as AbstractOAuthClient
from angee.integrate.models import Vendor as AbstractVendor
from angee.integrate.models import WebhookSubscription as AbstractWebhookSubscription
from angee.integrate.testing.integration import Integration
from angee.integrate.testing.records import current_stream as current_stream
from angee.integrate.testing.records import make_integration as make_integration
from angee.integrate_vcs.models import Repository as AbstractRepository
from angee.integrate_vcs.models import Source as AbstractSource
from angee.integrate_vcs.models import Template as AbstractTemplate
from angee.integrate_vcs.models import VcsBridge as AbstractVcsBridge
from angee.integrate_vcs.testing import StubVCSBackend as StubVCSBackend
from angee.knowledge.models import Link as AbstractLink
from angee.knowledge.models import MarkdownPage as AbstractMarkdownPage
from angee.knowledge.models import Page as AbstractPage
from angee.knowledge.models import RecordBinding as AbstractRecordBinding
from angee.knowledge.models import Vault as AbstractVault
from angee.knowledge.testing import vault_for as vault_for
from angee.knowledge_integrate_notion.models import NotionConnection as AbstractNotionConnection
from angee.messaging.testing import models as messaging_models  # noqa: F401 -- register messaging test models
from angee.messaging.testing.models import Channel
from angee.platform.models import Addon as AbstractAddon
from angee.platform.models import PlatformExplorer as AbstractPlatformExplorer
from angee.platform_integrate_vcs.models import AddonCatalog as AbstractAddonCatalog
from angee.platform_integrate_vcs.models import CatalogProvenance as AbstractCatalogProvenance
from angee.posts.models import Feed as AbstractFeed
from angee.posts.models import FeedFollow as AbstractFeedFollow
from angee.posts.models import PostMetrics as AbstractPostMetrics
from angee.posts.models import Quota as AbstractQuota
from angee.projects.models import DriveProjects, FolderProjects, VaultProjects
from angee.proposals.models import DriveProposalAccess, FileProposalAccess
from angee.spaces.models import VaultSpace
from angee.storage.models import Backend as AbstractStorageBackend
from angee.storage.models import Drive as AbstractDrive
from angee.storage.models import File as AbstractFile
from angee.storage.models import FileAttachment as AbstractFileAttachment
from angee.storage.models import Folder as AbstractFolder
from angee.storage.models import MimeType as AbstractMimeType
from angee.storage.models import StorageRole as AbstractStorageRole
from angee.storage_integrate.models import Mount as AbstractMount
from angee.storage_integrate.models import MountMode
from angee.workflows.triggers import RecordChangedOptIn, TriggerGrantTarget
from tests import (
    extraction_models,  # noqa: F401 -- register shared FK targets before database setup
    integrate_fixtures,  # noqa: F401 -- register discovery targets before database setup
)
from tests.extcontrib.models import Role
from tests.workflow_steps import child_graph as child_graph
from tests.workflow_steps import workflow_step_classes as workflow_step_classes

# Settings reloads in the suite compose through ProjectContract, which starts
# Sentry for a configured DSN; a developer's exported DSN never receives test errors.
os.environ.pop("SENTRY_DSN", None)


def standalone_relation(source: type[models.Model], name: str) -> models.Field:
    """Keep a test model's copied FK without claiming its source's reverse accessor."""

    field = source._meta.get_field(name)
    _, _, args, kwargs = field.deconstruct()
    return type(field)(*args, **(kwargs | {"related_name": "+"}))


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


@pytest.fixture
def activity_catalog(db: None) -> None:
    """Load projects' completion subtype and declare the activity types record tasks use."""

    del db
    with system_context(reason="tests.projects.activity_catalog"):
        Resource.objects.load_xref("angee.projects.activity_done", model=messaging_models.MessageSubtype)
        projects_models.ActivityType.objects.create(key="todo", name="To do", glyph="circle-check")
        projects_models.ActivityType.objects.create(key="call", name="Call", glyph="phone")


class OAuthClient(AbstractOAuthClientOidc, AbstractOAuthClient):
    """Concrete OAuth client used by source-addon tests.

    Composes the OIDC login extension (``OAuthClientOidc``) the way the composer
    folds it onto the real ``OAuthClient`` — so the one table carries both the OAuth
    substrate and the OIDC login fields on one concrete model.
    """

    class Meta(AbstractOAuthClient.Meta):
        """Django model options for the canonical test OAuth client."""

        abstract = False
        app_label = "integrate"
        db_table = "test_integrate_oauth_client"
        rebac_resource_type = "integrate/oauth_client"


class ExternalAccount(AbstractExternalAccount):
    """Concrete integration external account used by source-addon tests."""

    class Meta(AbstractExternalAccount.Meta):
        """Django model options for the canonical test external account."""

        abstract = False
        app_label = "integrate"
        db_table = "test_integrate_external_account"
        rebac_resource_type = "integrate/external_account"


class Credential(AbstractCredentialOidc, AbstractCredential):
    """Concrete integration credential used by source-addon tests."""

    class Meta(AbstractCredential.Meta):
        """Django model options for the canonical test credential."""

        abstract = False
        app_label = "integrate"
        db_table = "test_integrate_credential"
        rebac_resource_type = "integrate/credential"


class Vendor(AbstractVendor):
    """Concrete integration vendor catalogue row used by source-addon tests."""

    class Meta(AbstractVendor.Meta):
        """Django model options for the canonical test vendor."""

        abstract = False
        app_label = "integrate"
        db_table = "test_integrate_vendor"
        rebac_resource_type = "integrate/vendor"


class WebhookSubscription(AbstractWebhookSubscription):
    """Concrete integrate webhook subscription used by source-addon tests."""

    class Meta(AbstractWebhookSubscription.Meta):
        """Django model options for the canonical test webhook subscription."""

        abstract = False
        app_label = "integrate"
        db_table = "test_integrate_webhook_subscription"
        rebac_resource_type = "integrate/webhook_subscription"


class Vault(RecordChangedOptIn, VaultSpace, VaultProjects, AbstractVault):
    """Concrete knowledge vault carrying workflow, projects and spaces donors."""

    rebac_grantable = AbstractVault.rebac_grantable

    @classmethod
    def record_changed_grant_targets(cls, trigger):
        """The test source delegates its global role from workflow writers."""
        return (
            TriggerGrantTarget(
                ObjectRef("knowledge/role", "vault_viewer"),
                "member",
                "write",
                to_object_ref(trigger.workflow),
            ),
        )

    class Meta(AbstractVault.Meta):
        """Django model options for the canonical test vault."""

        abstract = False
        base_manager_name = "_angee_base"
        app_label = "knowledge"
        db_table = "test_knowledge_vault"
        rebac_resource_type = "knowledge/vault"


class Page(RecordChangedOptIn, AbstractPage):
    """Concrete knowledge page used by source-addon tests."""

    @classmethod
    def record_changed_grant_targets(cls, trigger):
        """Page read follows the vault permission boundary in this fixture."""
        return (
            TriggerGrantTarget(
                ObjectRef("knowledge/role", "vault_viewer"),
                "member",
                "write",
                to_object_ref(trigger.workflow),
            ),
        )

    class Meta(AbstractPage.Meta):
        """Django model options for the canonical test page."""

        abstract = False
        base_manager_name = "_angee_base"
        app_label = "knowledge"
        db_table = "test_knowledge_page"
        rebac_resource_type = "knowledge/page"


class MarkdownPage(AbstractMarkdownPage, Page):
    """Concrete knowledge markdown child used by source-addon tests."""

    class Meta(AbstractMarkdownPage.Meta):
        """Django model options for the canonical test markdown page."""

        abstract = False
        base_manager_name = "_angee_base"
        app_label = "knowledge"
        db_table = "test_knowledge_markdown_page"
        rebac_resource_type = "knowledge/markdown_page"


class NotionConnection(AbstractNotionConnection, Integration):
    """Native Notion integration child for source-addon contract tests."""

    class Meta(AbstractNotionConnection.Meta):
        abstract = False
        app_label = "knowledge_integrate_notion"
        db_table = "test_knowledge_notion_connection"


class VcsBridge(AbstractVcsBridge, Integration):
    """Concrete VCS bridge used by source-addon tests.

    ``angee.integrate_vcs.schema`` binds the VCS console types at import time via
    ``apps.get_model``, so the concrete models live here (imported before any test
    module) rather than in a single test file — otherwise importing the schema from
    one test depends on another test having been collected first.
    """

    class Meta(AbstractVcsBridge.Meta):
        """Django model options for the canonical test VCS bridge."""

        abstract = False
        app_label = "integrate_vcs"
        db_table = "test_integrate_vcs_bridge"
        rebac_resource_type = "integrate_vcs/vcs_bridge"


class Mount(AbstractMount, Integration):
    """Concrete storage Mount used by source-addon tests.

    Like :class:`VcsBridge`, the concrete child must be registered before the
    addon's schema module binds ``apps.get_model`` at import time.  Its REBAC
    type follows the emitted runtime model so the ``integration_ptr`` relation
    in ``storage_integrate/permissions.zed`` resolves through the parent row.
    """

    class Meta(AbstractMount.Meta):
        """Django model options for the canonical test Mount."""

        abstract = False
        app_label = "storage_integrate"
        db_table = "test_storage_integrate_mount"
        rebac_resource_type = "storage_integrate/mount"


class Repository(AbstractRepository):
    """Concrete repository used by source-addon tests."""

    class Meta(AbstractRepository.Meta):
        """Django model options for the canonical test repository."""

        abstract = False
        app_label = "integrate_vcs"
        db_table = "test_integrate_repository"
        rebac_resource_type = "integrate_vcs/repository"


class Source(AbstractSource):
    """Concrete source used by source-addon tests."""

    class Meta(AbstractSource.Meta):
        """Django model options for the canonical test source."""

        abstract = False
        app_label = "integrate_vcs"
        db_table = "test_integrate_source"
        rebac_resource_type = "integrate_vcs/source"


class Template(AbstractTemplate):
    """Concrete template used by source-addon tests."""

    source_kind = "template"

    class Meta(AbstractTemplate.Meta):
        """Django model options for the canonical test template."""

        abstract = False
        app_label = "integrate_vcs"
        db_table = "test_integrate_template"
        rebac_resource_type = "integrate_vcs/template"


class Link(AbstractLink):
    """Concrete knowledge wikilink edge used by source-addon tests."""

    class Meta(AbstractLink.Meta):
        """Django model options for the canonical test link."""

        abstract = False
        app_label = "knowledge"
        db_table = "test_knowledge_link"
        rebac_resource_type = "knowledge/link"


class RecordBinding(AbstractRecordBinding):
    """Concrete knowledge record edge used by source-addon tests."""

    class Meta(AbstractRecordBinding.Meta):
        """Django model options for the canonical test record binding."""

        abstract = False
        app_label = "knowledge"
        db_table = "test_knowledge_record_binding"
        rebac_resource_type = "knowledge/record_binding"


class Backend(AbstractStorageBackend):
    """Concrete storage backend used by source-addon tests."""

    class Meta(AbstractStorageBackend.Meta):
        """Django model options for the canonical test storage backend."""

        abstract = False
        app_label = "storage"
        db_table = "test_storage_backend"
        rebac_resource_type = "storage/backend"


class Drive(DriveProjects, DriveProposalAccess, AbstractDrive):
    """Concrete storage drive used by source-addon tests."""

    rebac_grantable = AbstractDrive.rebac_grantable

    class Meta(AbstractDrive.Meta):
        """Django model options for the canonical test drive."""

        abstract = False
        app_label = "storage"
        db_table = "test_storage_drive"
        rebac_resource_type = "storage/drive"


class Folder(FolderProjects, AbstractFolder):
    """Concrete storage folder used by source-addon tests."""

    class Meta(AbstractFolder.Meta):
        """Django model options for the canonical test folder."""

        abstract = False
        app_label = "storage"
        db_table = "test_storage_folder"
        rebac_resource_type = "storage/folder"


class MimeType(AbstractMimeType):
    """Concrete MIME type used by source-addon tests."""

    class Meta(AbstractMimeType.Meta):
        """Django model options for the canonical test MIME type."""

        abstract = False
        app_label = "storage"
        db_table = "test_storage_mimetype"


class File(FileProposalAccess, AbstractFile):
    """Concrete storage file used by source-addon tests."""

    rebac_grantable = AbstractFile.rebac_grantable

    class Meta(AbstractFile.Meta):
        """Django model options for the canonical test file."""

        abstract = False
        app_label = "storage"
        db_table = "test_storage_file"
        rebac_resource_type = "storage/file"


class FileAttachment(AbstractFileAttachment):
    """Concrete polymorphic file edge used by storage tests."""

    class Meta(AbstractFileAttachment.Meta):
        """Django model options for the canonical test file attachment."""

        abstract = False
        app_label = "storage"
        db_table = "test_storage_file_attachment"
        rebac_resource_type = "storage/file_attachment"


class StorageRole(AbstractStorageRole):
    """Concrete table-less REBAC anchor for the ``storage/role`` namespace.

    The composer emits this anchor in the runtime; the bare test env must
    register it too so the const-backed ``admin`` arm of ``storage/role`` (reached
    for a non-member through ``storage/backend``/``storage/drive``'s
    ``manager->effective_member``) resolves to a deny instead of raising
    ``SchemaError``. ``managed = False`` — never a table, only a type anchor.
    """

    class Meta(AbstractStorageRole.Meta):
        """Django model options for the canonical test storage role anchor."""

        abstract = False
        managed = False
        app_label = "storage"
        rebac_resource_type = "storage/role"


class ExtcontribRole(Role):
    """Concrete tableless anchor for the source harness's extension example."""

    class Meta(Role.Meta):
        """Retain the example's REBAC namespace without creating a table."""

        abstract = False
        managed = False
        app_label = "extcontrib"
        rebac_resource_type = "extcontrib/role"


# Register the projects concretes only after their storage FK targets above.
# Proposal concretes depend on the project graph and register their role anchor.
# Every installed backing needs its concrete model before native database setup.
# The brand kit's logos point at the storage File registered above.
from angee.brandkit.testing import models as brandkit_models  # noqa: E402, F401
from angee.messaging_templates.testing import models as messaging_templates_models  # noqa: E402, F401
from angee.nexus.testing import models as nexus_models  # noqa: E402, F401
from angee.operator.testing import models as operator_models  # noqa: E402, F401
from angee.portfolio.testing import models as portfolio_models  # noqa: E402, F401
from angee.projects.testing import models as projects_models  # noqa: E402, F401
from angee.resources.testing.models import Resource  # noqa: E402
from angee.sequence.testing import models as sequence_models  # noqa: E402, F401
from angee.tags.testing import models as tags_models  # noqa: E402, F401
from angee.webforms.testing import models as webforms_models  # noqa: E402, F401
from tests import proposals_models  # noqa: E402, F401


class Need(AbstractNeed):
    """Canonical intake edges required by the merged party/task permission graph."""

    class Meta(AbstractNeed.Meta):
        abstract = False
        app_label = "intake"
        db_table = "test_intake_need"
        rebac_resource_type = "intake/need"


def make_mount(
    slug: str,
    *,
    drive: Any,
    root: Path,
    mode: MountMode = MountMode.REFERENCE,
    config: dict[str, Any] | None = None,
    **attrs: Any,
) -> Mount:
    """Create a connected local-folder Mount child for source-addon tests."""

    mount_config = {"root": str(root), **dict(config or {})}
    return cast(
        Mount,
        make_integration(
            slug,
            backend_class="local_folder",
            model=Mount,
            drive=drive,
            mode=mode,
            config=mount_config,
            display_name=attrs.pop("display_name", slug.replace("-", " ").title()),
            **attrs,
        ),
    )


class Addon(AbstractCatalogProvenance, AbstractAddon):
    """Concrete platform reflection row used by source-addon tests.

    Folds the ``platform_integrate_vcs`` provenance extension (``vcs_source`` /
    ``vcs_path``) onto the one table, the way the composer folds ``CatalogProvenance``
    onto the emitted ``platform.Addon`` — so the marketplace tier reads its fields off
    one concrete row.
    """

    class Meta(AbstractAddon.Meta):
        """Django model options for the canonical test platform addon row."""

        abstract = False
        app_label = "platform"
        db_table = "test_platform_addon"
        rebac_resource_type = "platform/addon"


class PlatformExplorer(AbstractPlatformExplorer):
    """Concrete table-less REBAC anchor for the platform explorer surface."""

    class Meta(AbstractPlatformExplorer.Meta):
        """Django model options for the canonical test platform explorer anchor."""

        abstract = False
        managed = False
        app_label = "platform"
        rebac_resource_type = "platform/explorer"


class AddonCatalog(AbstractAddonCatalog):
    """Concrete addon-source dispatch binding for source-addon tests.

    Table-less (``managed = False``): its ``source_kind`` registers the ``addon`` kind
    with integrate's ``Source`` dispatch, and its manager reconciles discovered rows
    into the ``platform.Addon`` table above.
    """

    source_kind = "addon"

    class Meta(AbstractAddonCatalog.Meta):
        """Django model options for the canonical test addon catalog binding."""

        abstract = False
        managed = False
        app_label = "platform_integrate_vcs"
        rebac_resource_type = "platform_integrate_vcs/catalog"


class Feed(AbstractFeed, Channel):
    """Concrete public-content feed used by posts tests.

    A ``messaging.Channel`` child, folded the way the composer emits
    ``Feed(AbstractFeed, Channel)``. Lives in conftest (like ``VcsBridge``) because
    ``angee.posts.schema`` binds its console types at import time via ``apps.get_model``.
    """

    class Meta(AbstractFeed.Meta):
        """Django model options for the canonical test feed."""

        abstract = False
        app_label = "posts"
        db_table = "test_posts_feed"
        rebac_resource_type = "posts/feed"


class FeedFollow(AbstractFeedFollow):
    """Concrete following/timeline edge used by posts tests."""

    class Meta(AbstractFeedFollow.Meta):
        """Django model options for the canonical test feed follow."""

        abstract = False
        app_label = "posts"
        db_table = "test_posts_feed_follow"
        rebac_resource_type = "posts/feed_follow"


class PostMetrics(AbstractPostMetrics):
    """Concrete rolled-up engagement counters used by posts tests."""

    class Meta(AbstractPostMetrics.Meta):
        """Django model options for the canonical test post metrics."""

        abstract = False
        app_label = "posts"
        db_table = "test_posts_post_metrics"
        rebac_resource_type = "posts/post_metrics"


class Quota(AbstractQuota):
    """Concrete per-integration API-unit ledger used by posts tests."""

    class Meta(AbstractQuota.Meta):
        """Django model options for the canonical test quota."""

        abstract = False
        app_label = "posts"
        db_table = "test_posts_quota"
        rebac_resource_type = "posts/quota"


def catalogue_package(name: str, *, depends_on: tuple[str, ...] = (), description: str = "") -> dict[str, Any]:
    """One already-projected catalogue value for isolated marketplace tests."""

    return {
        "name": name,
        "namespace": name.split(".", 1)[0],
        "distribution": name.replace(".", "-").replace("_", "-"),
        "description": description,
        "keywords": (),
        "category": "",
        "depends_on": depends_on,
        "requirements": tuple(dependency.replace(".", "-").replace("_", "-") for dependency in depends_on),
    }
