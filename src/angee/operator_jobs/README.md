# Operator Workers

Open **Operator → Workers** at `/operator/workers`. The console checks read access
to the default operator connection before every sample or cache lookup. The
page shows coverage against the web process's layout, worker replies, named
queues, aggregate work and recent failures. Beat shows the last recorded
scheduling attempt. A scheduling attempt cannot prove publication or recovery.

## Enable the page

1. Upgrade the framework cohort, including `angee-operator-jobs`. First verify
   [worker coverage](../jobs/README.md#worker-coverage) through a staged lane
   change. Older workers or a missing rendered layout leave coverage unknown.
   Stacks predating the layout need `angee stack update --template` and upgraded
   workers for that prerequisite.
2. New projects using the `full` web profile include `angee.operator_jobs`.
   On an existing host add it to `INSTALLED_APPS` in the project's
   `settings.yaml`. A host depending on individual distributions also requires
   `angee-operator-jobs`. Composition brings in Operator, Jobs and Web and
   registers the console query and web fragment. Leave the installer backend
   unchanged. No migration or additional stack re-render is required for the page.
3. Refresh the host's dependency locks for the new distribution and workspace
   package. On a dev stack, author the JS lock at the stack root with
   `pnpm install --lockfile-only --no-frozen-lockfile`. Apply the
   [whole-application restart](../../../docs/howto/getstarted.md#restart-the-running-stack)
   so dependencies, composition, generated documents and the frontend agree.
   Use a shared Django default cache across web processes.

## Reading a sample

Opening the page, pressing Refresh and each 30-second visible-tab poll request a
sample. A fresh result is reused for 15 seconds. A concurrent reader sees the
last sample and the collection indicator. After 15 seconds the verdict expires,
and cached data expires after five minutes. A deadline gives unknown. A missing
reply means **Not answering** unless the operator reports that service stopping
or a running restart is at that service. Restart links to the service record.
Logs opens the console drawer where you select the service.

For deployment decisions run the [CLI check against the current render](../jobs/README.md#worker-coverage).
It bypasses this cache and can detect a web process and workers still sharing
the previous layout. Row identifiers remain CLI-only.

## Collection limits

An authorized request can wait up to eight seconds for collection. One token
holds a 30-second deployment lease scoped by broker, database, layout and
routing. An unreachable broker during a Kombu pidbox publish can cause
unbounded retries after connection. The detached daemon thread can outlive the
lease. A different process may collect after expiry, but each web process
admits at most one live collector. No scheduled collector runs when the page
is closed.
