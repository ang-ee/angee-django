# Workflows on Celery

Enable `angee.workflows_celery` in the project's `INSTALLED_APPS` to deliver
workflows through the shared Jobs worker. The package enables workflow core and
Jobs through its declared dependencies and supplies the default
`ANGEE_WORKFLOW_SCHEDULER`. An explicitly authored scheduler takes precedence.

The Celery scheduler uses the Jobs settlement reserve and contributes the
`workflows.tick` beat entry every 15 seconds when selected. It recovers overdue
READY deliveries, oldest first in bounded batches. After 60 seconds it can
reserve a replacement under the run and step locks, skipping locked runs
before applying the batch limit. A reservation increments `dispatches` for
the current READY episode. Rearming, hand-back and claims clear that count.

`ANGEE_WORKFLOW_QUEUE` optionally routes step execution, the tick and wake
messages to a dedicated workflow worker, so a long general queue never holds a
run back. Cancellation messages use the general queue.

Existing deployments moving to this addon can keep queued `workflows.*` tasks.
The historical scheduler path `angee.workflows.delivery.CeleryScheduler` and
task imports from `angee.workflows.tasks` or `angee.workflows.delivery` resolve
to the same objects as the addon. New callers use `angee.workflows_celery`.
