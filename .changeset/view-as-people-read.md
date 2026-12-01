---
"@angee/app": minor
---

With a console schema, the identity read every route waits on is the console's `AngeeViewAsIdentity` alone: the
public read sent first only to learn whether a session existed is gone, and the view-as picker's people are a read of
their own, `AngeeViewablePeople`, that fills `useRuntimeViewAs().viewablePeople` when it answers.
`AuthIdentity.viewablePeople` is removed; read the people from `useRuntimeViewAs()`.
