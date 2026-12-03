---
"@angee/ui": patch
---

`resolveSchemaReference` follows a pointer through nested definitions (`#/$defs/schema_0/$defs/Item`), as a
workflow's composed input schema writes them, so the Run workflow form opens for such a workflow instead of failing
with "unsupported reference". Pointers that leave the definitions are still refused.
