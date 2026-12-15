"""The two abstract Django record types available to an addon."""

from django_compose.models import Composable

from angee.base.managers import AngeeManager, AngeeUnscopedManager
from angee.base.models.access import RecordAccessMixin
from angee.base.models.identity import PublicIdentity, SqidMixin
from angee.base.models.persistence import PersistenceMixin
from angee.base.models.timestamps import TimestampMixin


class AngeeModel(PersistenceMixin, PublicIdentity, RecordAccessMixin, Composable):
    """Use the native primary key and read through the model's REBAC policy."""

    objects = AngeeManager()
    _angee_base = AngeeUnscopedManager()

    class Meta:
        abstract = True
        base_manager_name = "_angee_base"


class AngeeDataModel(SqidMixin, TimestampMixin, AngeeModel):
    """Expose an opaque public ID and record creation and modification times."""

    class Meta(AngeeModel.Meta):
        abstract = True
