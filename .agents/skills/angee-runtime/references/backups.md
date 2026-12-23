# Database backups on a stack

Procedures for backing up a stack's PostgreSQL database before risky data work,
verifying a dump and pruning old ones. Neither the `angee` CLI nor a framework
addon owns database backups today, so the owner is PostgreSQL's native
`pg_dump`/`pg_restore` in custom format, with a manifest beside each dump. Run
every command from the stack root (`$ANGEE_ROOT`) with the URL the stack's services
get as `DATABASE_URL`, exported for the shell: a shell does not inherit the service
environment. The shell rules, planner statistics after a restore or a bulk change,
and large data upgrades stay in the skill's data-health reference.

**Ask before deleting.** Before deleting a dump, a manifest or any other file on the
user's machine, list each file with its size and date and say what stays, then wait
for the user's explicit go-ahead. A full disk is no exception.

## When to back up

Take a dump before a change the application cannot revert:

- a data-upgrade migration or a batched backfill
  ([Project migration history](../../../../docs/composer.md#project-migration-history));
- a merge, such as an account merge, which keeps no history to revert;
- a history retirement or reset, a deliberate permission overwrite and any bulk
  delete or rewrite from a shell;
- a restore over an existing database: dump the current one first.

A dump covers the database only. Files in the stack's storage directories and its
secrets need their own copy when the change touches them.

## Check the disk first

A full disk stops PostgreSQL mid-write, and a dump that shares the server's
filesystem competes with the write-ahead log. Keep a floor of free space the server
always has (`FLOOR`, in bytes; size it to the machine, for example
`FLOOR=$(( 10 * 1073741824 ))`), and stop instead of starting below it:

```sh
free_bytes() { df -Pk "$1" | awk 'NR == 2 { printf "%d\n", $4 * 1024 }'; }
require_free() {  # <directory> <bytes needed>
  [ "$(free_bytes "$1")" -ge "$2" ] || {
    echo "stop: $1 has under $(( $2 / 1073741824 )) GiB free" >&2; return 1; }
}
db_bytes=$(psql "$DATABASE_URL" -Atc 'SELECT pg_database_size(current_database())')
```

- **Before a dump**, `mkdir -p backups && require_free backups $(( db_bytes + FLOOR ))`. A
  custom-format dump is compressed and smaller than the database, so its size is a
  safe bound.
- **Before a long migration**, check the filesystem that holds the server's data
  directory (the stack's `data/pgdata` for its own server; `SHOW data_directory`
  names it otherwise) against a few times the touched tables' size, indexes
  included (`pg_total_relation_size`), plus `FLOOR`.
- **During a long migration**, keep the check running and interrupt the migration
  when it fails. A batched, non-atomic data-upgrade template resumes when rerun:

  ```sh
  uv run --no-sync python manage.py migrate <label> <migration> & pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    require_free "<data directory>" "$FLOOR" || { kill -INT "$pid"; break; }
    sleep 30
  done
  wait "$pid"
  ```

  Free space, with the user's go-ahead for anything deleted, then rerun the same
  command.

## Take a dump

Name each dump by its database, UTC time and a purpose label, under the stack's
gitignored `backups/` directory: `<database>-<YYYYMMDDTHHMMSSZ>-<label>.dump`,
where the label names the change the dump precedes (`pre-<purpose>`). A routine
dump may omit the label. Write to a
partial name and rename it only when `pg_dump` succeeds, so an interrupted dump
never looks complete:

```sh
label=pre-<purpose>
stamp=$(date -u +%Y%m%dT%H%M%SZ)
db=$(psql "$DATABASE_URL" -Atc 'SELECT current_database()')
dump="backups/$db-$stamp-$label.dump"
mkdir -p backups
pg_dump --format=custom --dbname="$DATABASE_URL" --file="$dump.partial" && mv "$dump.partial" "$dump"
```

`pg_dump` must be at least the server's major version: compare
`pg_dump --version` with `SHOW server_version`. When the host has no matching
client, run the `pg_dump` of the server's own container and redirect its output to
the file. Record a manifest beside the dump:

```sh
{
  echo "database=$db"
  echo "dump=$(basename "$dump")"
  echo "created_utc=$stamp"
  echo "label=$label"
  echo "server_version=$(psql "$DATABASE_URL" -Atc 'SHOW server_version')"
  echo "pg_dump=$(pg_dump --version)"
  echo "tables=$(psql "$DATABASE_URL" -Atc "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_toast'")"
  echo "toc_tables=$(pg_restore --list "$dump" | awk '$4 == "TABLE" && $5 != "DATA"' | wc -l | tr -d ' ')"
  echo "sha256=$(shasum -a 256 "$dump" | cut -d ' ' -f 1)"
} > "${dump%.dump}.manifest"
```

## Verify a dump

1. **Read its table of contents.** `pg_restore --list <dump>` fails on a truncated
   or damaged header; `toc_tables` equals `tables` in the manifest. The listing
   reads the table of contents only, not the data.
2. **Match the checksum** with the manifest's `sha256` before every restore and
   after every copy.
3. **Restore it into a scratch database** when the change is large or the dump is
   the only copy before it, and the disk allows: `createdb` a database named for the
   check, `pg_restore --exit-on-error --jobs=4 --dbname=<scratch> <dump>`, compare its
   table count with the manifest, then drop the scratch database the check created.
   A restored database needs `VACUUM (ANALYZE)` before it is measured (planner
   statistics, in the data-health reference).

## Retention

- **Keep the pivotal dumps:** the latest dump before each change not yet verified
  and accepted, and every labelled dump the user asks to keep.
- **Prune routine dumps** that a newer verified dump supersedes, and a dump with its
  manifest, never one without the other. Propose the list and wait for the go-ahead
  (above).
- **Never recompress a custom-format dump.** `pg_dump --format=custom` already
  compresses its data, so gzip or zstd on top saves almost nothing and needs room
  for a second copy. To make dumps smaller, choose the method when dumping
  (`--compress`, for example `zstd` where the client supports it).
