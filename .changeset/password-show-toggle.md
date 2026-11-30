---
"@angee/ui": minor
---

The `password` widget's edit control (`PasswordEdit`) carries a toggle button
beside the masked input. Its accessible name is "Show <field label>" (the new
`password.show` message of the `ui` namespace, `Show {label}`), and its
`aria-pressed` state says whether the value is shown as typed. Every control
starts masked, and the field's `autoComplete` hint is kept either way. A host
that overrides `ui` messages can translate `password.show`; a test that counts
a password field's buttons meets one more.
