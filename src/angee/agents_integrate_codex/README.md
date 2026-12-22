# Codex sessions

Reads Codex's rollout files into recorded sessions. [Recorded sessions](../agents/README.md#recorded-sessions)
covers how files reach a recorder and what is stored.

Only `rollout-<time>-<thread>.jsonl` files are opened, plain or zstd-compressed (`.jsonl.zst`), in any folder:
mount `~/.codex/sessions`, or upload single files or a zip. Codex compresses a finished rollout in place; it stays
the same session.

- A thread another thread started becomes its child. When its file begins with a copy of the parent's history, that
  copy is left out.
- Codex's automatic approval reviews are not conversations: each repeats part of the thread it judges. They are
  passed over.
- Instructions and environment facts that Codex adds to a prompt are left out. Encrypted reasoning cannot be read.
- Rollouts hold no title.

The format is undocumented, so records the parser does not know are passed over.
