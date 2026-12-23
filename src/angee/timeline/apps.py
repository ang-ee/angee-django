"""Register kind source models with the shared model-change seam."""

from functools import partial

from django.apps import AppConfig
from django.core import checks

from angee.base.conf import check_callable_settings

check_settings = partial(check_callable_settings, multiple=("ANGEE_TIMELINE_KINDS",))


class TimelineConfig(AppConfig):
    default = True
    name = "angee.timeline"

    def ready(self) -> None:
        from angee.base.signals import connect_for_models
        from django.db.models import Model
        from django.db.models.signals import pre_delete, pre_save

        from angee.base.changes import bulk_updated, change_published, connect_observers
        from angee.base.models.base import AngeeModel
        from angee.timeline.events import before_delete, before_save, kinds_for, queue_change, queue_updates

        checks.register(check_settings, checks.Tags.models)

        def observes_writes(model: type[Model]) -> bool:
            return any(not kind.explicit_publication for kind in kinds_for(model))

        connect_for_models(
            change_published, queue_change, applies=lambda model: bool(kinds_for(model)),
            dispatch_uid="timeline.invalidate",
        )
        connect_for_models(
            pre_save, before_save, applies=observes_writes, prepare=connect_observers,
            dispatch_uid="timeline.before_save",
        )
        connect_for_models(
            pre_delete, before_delete, applies=observes_writes, dispatch_uid="timeline.before_delete",
        )
        connect_for_models(
            bulk_updated, queue_updates,
            applies=lambda model: bool(kinds_for(model))
            and issubclass(model, AngeeModel) and model.change_batch_targets is not None,
            dispatch_uid="timeline.batch",
        )
