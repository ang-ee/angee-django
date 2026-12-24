---
"@angee/app": minor
"@angee/ui": minor
---

A parameterized child route that declares another `recordModel` shows that model's record inside its parent's page: the chatter attaches it as that record, and resource collections, mounts and menu show paths no longer count it as the parent's record route, so a collection with such a child is no longer refused for having two record routes. A collection still has exactly one record route of its own model. `isRecordRoute` (route-paths) is that one rule, reading the parent's inherited model; the app's route tree stamps it on each child as `staticData.recordRoute`, which `useRouteRecordId` and the routed record controller read in `@angee/ui` (a router built without the stamp keeps the trailing-parameter reading).
