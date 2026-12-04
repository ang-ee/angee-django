# Celery reminders for decisions

Add `angee.decisions_celery` to the host's `INSTALLED_APPS` to run scheduled
[decision reminders](../decisions/README.md) on Celery. The addon requires
decisions and jobs. [Decision mail](../decisions_messaging/README.md) enables
this addon through its own package requirements.

The `decisions.remind_due` task runs every 60 seconds and expires after one tick.
It calls `Decision.objects.remind_due` with the tick's instant. The manager owns
selection, stamping and the reminder signal. The historical
`angee.decisions.tasks.remind_due` import resolves to the same task.
