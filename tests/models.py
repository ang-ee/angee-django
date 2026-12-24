"""Concrete shared test graph, registered during Django model population."""

from __future__ import annotations

from rebac import to_object_ref

from angee.agents.testing import models as agents_models  # noqa: F401 -- register concrete source-test models during Django population
from angee.brandkit.testing import models as brandkit_models  # noqa: F401 -- register source-test models
from angee.dashboards.models import Dashboard as AbstractDashboard
from angee.dashboards.models import DashboardWidget as AbstractDashboardWidget
from angee.decisions.testing import models as decisions_models  # noqa: F401 -- register concrete source-test models during Django population
from angee.iam_integrate_oidc.models import CredentialOidc as AbstractCredentialOidc
from angee.iam_integrate_oidc.models import OAuthClientOidc as AbstractOAuthClientOidc
from angee.integrate.models import Credential as AbstractCredential
from angee.integrate.models import ExternalAccount as AbstractExternalAccount
from angee.integrate.models import HttpApiConnection as AbstractHttpApiConnection
from angee.integrate.models import OAuthClient as AbstractOAuthClient
from angee.integrate.models import Vendor as AbstractVendor
from angee.integrate.models import WebhookSubscription as AbstractWebhookSubscription
from angee.integrate.testing.integration import Integration
from angee.integrate_vcs.models import Repository as AbstractRepository
from angee.integrate_vcs.models import Source as AbstractSource
from angee.integrate_vcs.models import Template as AbstractTemplate
from angee.integrate_vcs.models import VcsBridge as AbstractVcsBridge
from angee.knowledge.models import Link as AbstractLink
from angee.knowledge.models import MarkdownPage as AbstractMarkdownPage
from angee.knowledge.models import Page as AbstractPage
from angee.knowledge.models import RecordBinding as AbstractRecordBinding
from angee.knowledge.models import Vault as AbstractVault
from angee.knowledge_integrate_notion.models import NotionConnection as AbstractNotionConnection
from angee.knowledge_messaging.models import Page as PageComments
from angee.messaging.testing import models as messaging_models  # noqa: F401 -- register concrete source-test models during Django population
from angee.messaging.testing.models import Channel
from angee.messaging_templates.testing import models as messaging_templates_models  # noqa: F401 -- register source-test models
from angee.portfolio.testing import models as portfolio_models  # noqa: F401 -- register source-test models
from angee.posts.models import Feed as AbstractFeed
from angee.posts.models import FeedFollow as AbstractFeedFollow
from angee.posts.models import PostMetrics as AbstractPostMetrics
from angee.posts.models import Quota as AbstractQuota
from angee.projects.models import DriveProjects, FolderProjects, VaultProjects
from angee.projects.testing import models as projects_models  # noqa: F401 -- register source-test models
from angee.proposals.models import DriveProposalAccess, FileProposalAccess
from angee.spaces.models import VaultSpace
from angee.storage.models import Backend as AbstractStorageBackend
from angee.storage.models import Blob as AbstractBlob
from angee.storage.models import Drive as AbstractDrive
from angee.storage.models import File as AbstractFile
from angee.storage.models import Folder as AbstractFolder
from angee.storage.models import MimeType as AbstractMimeType
from angee.tags.testing import models as tags_models  # noqa: F401 -- register source-test models
from angee.workflows.triggers import DelegationTarget, RecordChangedOptIn
from tests import (
    extraction_models,  # noqa: F401 -- register shared FK targets before database setup
    proposals_models,  # noqa: F401 -- register source-test models
)  # noqa: F401 -- register concrete source-test models during Django population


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
        """The source delegates viewer shares on the workflow owner's existing vaults."""
        owner = trigger.workflow.owner
        return tuple(
            DelegationTarget(to_object_ref(vault), "viewer", "share")
            for vault in cls.objects.with_actor(owner).filter(owner=owner).order_by("pk")
        )

    class Meta(AbstractVault.Meta):
        """Django model options for the canonical test vault."""

        abstract = False
        base_manager_name = "_angee_base"
        app_label = "knowledge"
        db_table = "test_knowledge_vault"
        rebac_resource_type = "knowledge/vault"




class Page(RecordChangedOptIn, PageComments, AbstractPage):
    """Concrete knowledge page carrying the comments donor, used by source-addon tests."""

    @classmethod
    def record_changed_grant_targets(cls, trigger):
        """Pages inherit the same explicit vault shares as their source."""
        return Vault.record_changed_grant_targets(trigger)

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


class HttpApiConnection(AbstractHttpApiConnection, Integration):
    """HTTP API connection child, so the integrate console schema composes."""

    class Meta(AbstractHttpApiConnection.Meta):
        abstract = False
        app_label = "integrate"
        db_table = "test_integrate_http_api_connection"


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


class Dashboard(AbstractDashboard):
    """Concrete dashboard used by the shared schema closure tests."""

    class Meta(AbstractDashboard.Meta):
        abstract = False
        app_label = "dashboards"
        db_table = "test_dashboards_dashboard"


class DashboardWidget(AbstractDashboardWidget):
    """Concrete widget bound to the shared dashboard fixture model."""

    class Meta(AbstractDashboardWidget.Meta):
        abstract = False
        app_label = "dashboards"
        db_table = "test_dashboards_widget"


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


class Blob(AbstractBlob):
    """Concrete byte identity for the source suite's file foreign key."""

    class Meta(AbstractBlob.Meta):
        abstract = False
        app_label = "storage"
        db_table = "test_storage_blob"


class File(FileProposalAccess, AbstractFile):
    """Concrete storage file used by source-addon tests."""

    rebac_grantable = AbstractFile.rebac_grantable

    class Meta(AbstractFile.Meta):
        """Django model options for the canonical test file."""

        abstract = False
        app_label = "storage"
        db_table = "test_storage_file"
        rebac_resource_type = "storage/file"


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
