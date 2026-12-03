---
"@angee/metadata": minor
"@angee/app": minor
"@angee/ui": patch
---

A grantable relation's label comes from its model: each `grantable` entry of the
resource metadata carries the `label` declared beside the grant in
`rebac_grantable` (`RecordGrant` in `angee.base.permissions`), and `label` is now
required. `ResourceVocabulary.relations` is removed, with the app vocabulary's
validation of it: an app no longer relabels a relation, so several addons label
their own relations of one model in every app. `ManageAccessDialog` shows the
label as given; it no longer lower-cases a relation name in its place.
