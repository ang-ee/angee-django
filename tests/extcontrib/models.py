"""Example owners of record-derived decision access and donor aspects."""

from typing import cast

from django.db import models

from angee.base.fields.relations import RetainedGenericRelation
from angee.base.models.base import AngeeDataModel
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.provenance.statements import (
    Aspect,
    SourceKind,
    StatementQuerySet,
    StatementRecords,
    StatementsMixin,
)


class Record(AngeeDataModel):
    """A concerned record exposing retained links through a typed query path."""

    sqid_prefix = "xrc_"
    name = models.CharField(max_length=100)
    decision_records = RetainedGenericRelation("decisions.DecisionRecord", related_query_name="extcontrib_record")

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_extcontrib_record"
        rebac_resource_type = "extcontrib/record"


class ClaimedStatementQuerySet(StatementQuerySet):
    """The subject source's own statement queryset, which donors must not displace."""


class ClaimedSource(StatementsMixin, AngeeDataModel):
    """The subject source: it declares the statement table's options and its own aspect."""

    sqid_prefix = "xcl_"
    name = models.CharField(max_length=100)
    statements = StatementRecords(
        aspects={"identity": Aspect(fields=("name",))},
        sqid_prefix="xcs_",
        historical_queryset=ClaimedStatementQuerySet,
    )

    class Meta(AngeeDataModel.Meta):
        abstract = True


class ClaimedBilling(models.Model):
    """A consumer donor contributing a tax aspect to the claimed record, as arp does for parties.

    Composed by hand below in the composer's base order (donors before the
    source); a declared ``extends`` would make the composer discover it.
    """

    vat = models.CharField(max_length=32, blank=True, default="")
    registry = models.CharField(max_length=32, blank=True, default="")
    statements = StatementRecords(
        aspects={
            "tax": Aspect(
                fields=("vat",),
                precedence=cast(tuple[SourceKind, ...], (SourceKind.PERSON, SourceKind.SYSTEM_OF_RECORD)),
            ),
            # People never state the registry entry: only a system of record or an import does.
            "registry": Aspect(
                fields=("registry",),
                precedence=cast(tuple[SourceKind, ...], (SourceKind.SYSTEM_OF_RECORD, SourceKind.IMPORT)),
            ),
        },
    )

    class Meta:
        abstract = True


class Claimed(ClaimedBilling, ClaimedSource):
    """A statement subject composed from a source and a consumer donor."""

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_extcontrib_claimed"
        rebac_resource_type = "extcontrib/claimed"


class Disposable(StatementsMixin, AngeeDataModel):
    """A subject whose owner lets its statements leave with it once it is ``spent``.

    Another disposable's statements may name it as their ``partner``. A spent
    disposable lets people's citations of it follow its own ``partner``.
    """

    sqid_prefix = "xdp_"
    system_write_reasons = ("tests.statement.teardown",)
    """The audited scope its edge-teardown stand-in purges under, with no actor."""
    spent = models.BooleanField(default=False)
    name = models.CharField(max_length=100, blank=True, default="")
    partner = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    statements = StatementRecords(
        aspects={"identity": Aspect(fields=("name",)), "partner": Aspect(fields=("partner",))},
        sqid_prefix="xds_",
    )

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_extcontrib_disposable"
        rebac_resource_type = "extcontrib/disposable"

    def statement_purge_blocker(self) -> str | None:
        return None if self.spent else super().statement_purge_blocker()

    def statement_recite_blocker(self, to: models.Model) -> str | None:
        if self.spent and to.pk == self.partner_id and isinstance(to, Disposable):
            return None
        return super().statement_recite_blocker(to)


class Stated(StatementsMixin, HistoryMixin, AngeeDataModel):
    """A subject whose ``status`` shares a stance column's name, recording person stances only once stated.

    Its statements admit through ``comment``, which also holds a ``stater`` who cannot write the row.
    """

    sqid_prefix = "xst_"
    person_stances_once_stated = True
    statement_write_permission = "comment"
    status = models.CharField(max_length=20, blank=True, default="")
    note = models.CharField(max_length=40, blank=True, default="")
    statements = StatementRecords(
        aspects={
            "state": Aspect(
                fields=("status", "note"),
                precedence=cast(tuple[SourceKind, ...], (SourceKind.PERSON, SourceKind.SYSTEM_OF_RECORD)),
            ),
        },
        sqid_prefix="xss_",
    )

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_extcontrib_stated"
        rebac_resource_type = "extcontrib/stated"
