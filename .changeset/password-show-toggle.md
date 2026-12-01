---
"@angee/ui": minor
---

The `password` widget's edit control (`PasswordEdit`) carries a toggle button
beside the masked input. Its accessible name is "Show <field label>" (the new
`password.show` message of the `ui` namespace, `Show {label}`), and its
`aria-pressed` state says whether the value is shown as typed. Every control
starts masked and is masked again before a dialog form's submit event (a record
form's Save dispatches none, so a value shown there stays shown); the field's
`autoComplete` hint is kept either way, and the input is never spell-checked,
autocorrected or capitalised (`spellCheck={false}`, `autoCapitalize="none"`,
`autoCorrect="off"`). Pressing the toggle keeps focus in the field, so the field
is not committed. The email, URL, phone and password widgets' fallback labels
are `ui` messages (`widget.email`, `widget.url`, `widget.phone`,
`widget.password`). A host that overrides `ui` messages can translate them; a
test that counts a password field's buttons meets one more.
