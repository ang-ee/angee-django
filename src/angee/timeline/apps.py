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
        from django.apps import apps
        from django.db.models.signals import pre_delete, pre_save

        from angee.base.changes import bulk_updated, change_published, connect_observers
        from angee.base.models.base import AngeeModel
        from angee.timeline.events import (
            before_delete,
            before_save,
            kinds_for,
            queue_change,
            queue_updates,
        )

        checks.register(check_settings, checks.Tags.models)

        for model in apps.get_models():
            if not (kinds := kinds_for(model)):
                continue
            change_published.connect(queue_change, sender=model, dispatch_uid="timeline.invalidate")
            # A kind with explicit publication publishes its own changes; only the others observe writes.
            if any(not kind.explicit_publication for kind in kinds):
                connect_observers(model)
                pre_save.connect(before_save, sender=model, dispatch_uid="timeline.before_save")
                pre_delete.connect(before_delete, sender=model, dispatch_uid="timeline.before_delete")
            if issubclass(model, AngeeModel) and model.change_batch_targets is not None:
                bulk_updated.connect(queue_updates, sender=model, dispatch_uid="timeline.batch")
