---
"@angee/app": minor
"@angee/ui": minor
---

A parameterized child route that declares another `recordModel` shows that model's record inside its parent's page: the chatter attaches it as that record, and resource collections, mounts and menu show paths no longer count it as the parent's record route, so a collection with such a child is no longer refused for having two record routes. A collection still has exactly one record route of its own model. `isRecordRoute` (route-paths) is that one rule, reading the parent's inherited model; the app's route tree stamps every route it builds, index routes included, as `staticData.recordRoute` (a top-level route by its own trailing parameter), which `useRouteRecordId` and the routed record controller read in `@angee/ui`. Only test and story routers built without the stamp keep the trailing-parameter reading. `normalizeRoutePath` and `trailingRouteParamName` move to `@angee/ui/runtime/route-href`, beside `routeParameterName`, as the one route-path parser for both packages.
