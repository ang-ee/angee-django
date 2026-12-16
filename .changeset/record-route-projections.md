---
"@angee/app": minor
---

A parameterized child route that declares another `recordModel` shows that model's record inside its parent's page: the chatter attaches it as that record, and resource collections, mounts and menu show paths no longer count it as the parent's record route, so a collection with such a child is no longer refused for having two record routes. A collection still has exactly one record route of its own model.
