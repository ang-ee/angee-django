"""Declare the periodic decision reminder sweep for Celery beat."""

from angee.decisions_celery.constants import REMIND_DUE_TASK

SETTINGS = {
    "CELERY_BEAT_SCHEDULE:append": {
        REMIND_DUE_TASK: {"task": REMIND_DUE_TASK, "schedule": 60.0, "options": {"expires": 60}},
    },
}
