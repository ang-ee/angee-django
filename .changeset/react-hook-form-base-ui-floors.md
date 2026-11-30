---
"@angee/app": patch
"@angee/ui": patch
---

`@angee/app` and `@angee/ui` require `react-hook-form` `^7.92.0`, and `@angee/ui`
requires `@base-ui/react` `^1.9.0`; the earlier ranges admitted releases these
packages do not work with. React Hook Form 7.92.0 replaces a field array's errors
with its resolver's answer after a row operation, which a record form's lines rely
on to drop a server's reasons when a line is added, duplicated, removed or moved.
Base UI 1.9.0 accepts a readonly array as a multiple combobox's value, which the
resource search box passes; on 1.8.0 and earlier `@angee/ui` does not typecheck.
