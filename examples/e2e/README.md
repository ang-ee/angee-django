# @angee-example/notes-e2e

The reference Playwright e2e suite for the notes example — the worked example a
consumer copies for their own product suite. It composes the in-repo
`@angee/e2e` harness and runs against a live, seeded Angee stack with
`example.notes` composed (the framework-dev stack's `full` addon profile).

[Checks](../../docs/checks.md) owns the stack-root commands and prerequisites.
[End-to-End Testing](../../docs/frontend/e2e.md) describes harness usage and the
shared database: a test run does not allocate or reset its own database.

The suite is run manually against a live stack; it is not part of any repo CI.

## Manual browser check for the minimal Notes example

Use a disposable test workspace with the current addon distributions installed.
The example loads IAM authentication and selects only the Notes screens through
`ANGEE_WEB_ADDONS`. Other hosts include every installed web addon by default.

From the test workspace root, with the Python environment activated, run

```sh
pnpm --filter '@angee-example/notes-host...' install --frozen-lockfile
pnpm --dir packages/metadata exec tsc --build tsconfig.build.json
cd examples/project
python manage.py compose
python manage.py schema --check
python manage.py makemigrations --noinput
python manage.py provision
python manage.py createsuperuser
pnpm --dir web build
python manage.py runserver 127.0.0.1:8000 --noreload
```

Run installation only in the test workspace. A stack owns installation for
its source slots. For an existing provisioned test account, skip account creation.

In another terminal at the test workspace root, serve the built app with
`pnpm --dir examples/project/web exec vite preview --host 127.0.0.1 --port 5173 --strictPort`.

Open `http://127.0.0.1:5173/notes` and sign in. Create a note, reopen it from
the list, edit the title and save. Reload to confirm the new title persists.
Sign out and revisit `/notes` to confirm it prompts you to sign in again.
