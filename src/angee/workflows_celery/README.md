# Workflows on Celery

Enable `angee.workflows_celery` in the project's `INSTALLED_APPS` to deliver
workflows through [Jobs](../jobs/README.md). The package enables workflow core and
Jobs through its declared dependencies and supplies the default
`ANGEE_WORKFLOW_SCHEDULER`. An explicitly authored scheduler takes precedence.

The Celery scheduler uses the Jobs settlement reserve and contributes the
`workflows.tick` beat entry every 15 seconds when selected. Each tick runs
lifecycle recovery before redispatching up to 25 overdue READY deliveries,
oldest first. A full batch logs the number still overdue after reservation.
At four ticks per minute the ceilings are 100 redispatches and 40 schedule
pages per minute. Contention or slow recovery can reduce those rates.
After 60 seconds the scheduler can reserve a replacement under the run and step locks, skipping locked runs
before applying the batch limit. A reservation increments `dispatches` for
the current READY episode. Rearming, hand-back and claims clear that count.

The [Jobs router](../jobs/README.md#kinds-and-publication) sends execution
and the three wakes to `ANGEE_WORKFLOW_QUEUE` and sends tick and deferred
cancellation to `ANGEE_CONTROL_QUEUE`. Each setting falls back independently
to `celery`. On dispatch and redispatch the scheduler can override the
execution queue for [bulk steps](../workflows/README.md).
Keep execution and wakes on prefork.

Deferred cancellation shares the [workflow lock budget](../workflows/README.md)
through the entire run tree and cleanup. On contention Celery retries with
the same requester on the same queue, increasing the delay to at most
15 seconds. Each delivery checks authorization again. Cancellation remains
best effort if a worker dies or a retry cannot be published. Follow the
[queue drain procedure](../jobs/README.md#upgrading-a-stack) before rollback.

Existing deployments moving to this addon can keep queued `workflows.*` tasks.
The historical scheduler path `angee.workflows.delivery.CeleryScheduler` and
task imports from `angee.workflows.tasks` or `angee.workflows.delivery` resolve
to the same objects as the addon. New callers use `angee.workflows_celery`.
