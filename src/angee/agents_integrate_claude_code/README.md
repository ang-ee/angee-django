# Claude Code sessions

Reads Claude Code's files into recorded sessions. [Recorded sessions](../agents/README.md#recorded-sessions)
covers how files reach a recorder and what is stored.

Only these files are opened. The drive, or the zip, may be rooted at the Claude home, one
folder above it, or at `projects`:

| File | Becomes |
|---|---|
| `projects/<project>/<session>.jsonl` | One session |
| `projects/<project>/<session>/subagents/agent-*.jsonl` | A child of that session |
| `history.jsonl` | The prompts of sessions whose transcript is gone |
| `*.zip` | The files above, inside it |

An uploaded `<session>.jsonl` or `agent-*.jsonl` needs no folder. Zip files in the folders of a mounted
Claude home, such as plugins, are left alone, and so are settings and credentials.

The format is undocumented. A transcript is a tree: the parser keeps the branch that
ends at the current leaf, counts the usage of an answer once however many records it
spans, and passes over records it does not know. It reads a file in two passes, one line at a time.
