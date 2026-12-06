"""Shared concrete probes for the base persistence contracts.

Django's installed, unmigrated test app owns their tables; permission tests use
the native db fixture and local schema backend. Their complete in-memory policy
needs no synchronization of unrelated addon schemas.
"""

import pytest
from django.conf import settings
from django.db import models
from rebac.backends import reset_backend
from rebac.schema import parse_zed
from rebac.testing import install_schema

from angee.base.managers import AngeeUnscopedManager
from angee.base.models.base import AngeeModel
from angee.base.models.locks import ImmutableFieldsMixin, OptimisticLockMixin
from angee.base.models.ownership import ItemOwnershipMixin, OwnerMixin, OwnerQuerySet
from angee.base.models.timestamps import TimestampMixin
from angee.base.models.trash import TrashMixin, TrashQuerySet
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet


class RevisionRow(OptimisticLockMixin):
    title = models.CharField(max_length=40, default="original")
    other = models.CharField(max_length=40, default="retained")

    class Meta:
        app_label = "scopedemo"


class RevisionChild(RevisionRow):
    child_id = models.IntegerField(primary_key=True)
    detail = models.CharField(max_length=40, default="child")

    class Meta:
        app_label = "scopedemo"


class RenamedRevisionRow(OptimisticLockMixin):
    """A row whose ``revision`` name is taken counts its saves under another field."""

    revision = None
    save_count = models.PositiveIntegerField(default=1, editable=False)
    REVISION_FIELD = "save_count"
    title = models.CharField(max_length=40, default="original")

    class Meta:
        app_label = "scopedemo"


class OwnershipContainer(ItemOwnershipMixin):
    class Meta:
        app_label = "scopedemo"


class OwnedRows(OwnerQuerySet, AngeeHistoryQuerySet):
    """Compose release with the framework's ordinary queryset mechanics."""


class OwnedRow(OwnerMixin, HistoryMixin, AngeeModel):
    owner_container = "container"
    container = models.ForeignKey(OwnershipContainer, null=True, on_delete=models.CASCADE)
    title = models.CharField(max_length=40, default="owned")
    objects = OwnedRows.as_manager()

    class Meta:
        app_label = "scopedemo"
        rebac_resource_type = "scopedemo/owned_row"
        base_manager_name = "_angee_base"


class ReceiptRow(ImmutableFieldsMixin):
    objects = AngeeUnscopedManager()
    immutable_fields = ("identity", "recipient_id", "external_id")
    identity = models.CharField(max_length=40)
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    external_id = models.CharField(max_length=40, blank=True, default="")
    title = models.CharField(max_length=40, default="original")

    class Meta:
        app_label = "scopedemo"
        base_manager_name = "objects"


class TrashRow(TrashMixin, TimestampMixin):
    title = models.CharField(max_length=40, default="kept")
    objects = TrashQuerySet.as_manager()

    class Meta:
        app_label = "scopedemo"


OWNERSHIP_SCHEMA = """
definition auth/user {}
definition auth/group {
    relation member: auth/user
}
definition scopedemo/owned_row {
    relation owner: auth/user // rebac:field=owner
    permission read = owner
    permission create = authenticated
    permission write = owner
    permission delete = owner
    permission transfer = owner
    permission write__owner = transfer
}
"""


@pytest.fixture
def ownership_tables(db):
    install_schema(parse_zed(OWNERSHIP_SCHEMA))
    try:
        yield
    finally:
        reset_backend()
