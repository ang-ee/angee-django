---
"@angee/ui": minor
"@angee/app": minor
---

A `shell#drawers-<edge>` child may declare `attach(tab)` instead of `render`: `DrawerRail` renders its tab, hands the
tab's button to `attach` and runs the detach it returns on unmount, and the tab opens no drawer. With an error-reporting
DSN, `@angee/app` starts Sentry's feedback form and adds a Feedback tab (`base.feedback`) to the console's right edge to
open it. Feedback names the signed-in person, and error events carry none.
