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
   Use a shared Django default cache across web processes. At startup,
   `serve` warns about LocMemCache with multiple workers because each process
   would sample independently. DummyCache always triggers a warning because
   it retains neither leases nor samples, leaving the page at **Unknown**.

## Reading a sample

Opening the page, pressing Refresh and each 30-second visible-tab poll request
a sample and the latest operation. These reads are request-driven because
neither source publishes those observations. Service state streams over the
daemon subscription. The console translates coverage, worker classifications,
in-flight counts and beat states from stable enum codes. If a newer server
sends an unfamiliar code, the page shows **Unknown** and keeps any count
or age. Findings retain the English diagnostics from Jobs.

A fresh result is reused for 15 seconds. Only a fresh missing reply can show
**Draining or stopping**, and only while the service is stopping or a running
restart is at that service. At 15 seconds the verdict expires and missing
replies show **Not answering (stale)**. Cached data expires after five minutes.
Restart links to the service record. Logs opens the console drawer where you
select the service.

For deployment decisions run the [CLI check against the current render](../jobs/README.md#worker-coverage).
It bypasses this cache and can detect a web process and workers still sharing
the previous layout. Row identifiers remain CLI-only.

## Collection limits

Budget one pooled database connection for collection. An autocommit request
returns its checkout before waiting up to eight seconds. A caller inside a
transaction keeps its own connection. The collector returns its connection
when it exits, including after a deadline.

A token holds a 30-second lease scoped by broker, database, layout and routing.
Concurrent readers see the last sample and **Collecting**. A deadline gives
**Unknown**. If the thread is still running, its lease stays until expiry.
The page shows the age of a live collector in the responding process even
after lease expiry. Kombu pidbox publish can retry indefinitely after a lost
connection. Another process may collect after expiry, but each process admits
at most one live collector. There is no scheduled collector.

Django's token check and delete are separate cache calls. With an eight-second
wait and negligible cache latency, a stall of about 22 seconds or more between
them could delete a successor's lease, allowing one extra overlapping
collection per such stall. A missed delete leaves a lease only until its TTL.
Rolling versions share the lease and keep separate, versioned sample keys so
new readers never load an older deployment's serialized GraphQL classes.
