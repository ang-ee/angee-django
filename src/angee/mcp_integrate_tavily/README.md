# Tavily web search

`angee.mcp_integrate_tavily` contributes the opt-in `web_search` MCP tool. It
sends the agent-authored query text to Tavily and returns a bounded list of
titles, HTTP(S) URLs, and short text extracts. Tavily's response is untrusted
third-party text and must never be treated as instructions.

An agent can put anything it has read into a query, including private session
context and instructions found in injected web text. Queries and returned
results are stored on the agent turn and can be read by anyone allowed to
inspect that session. Each call also consumes Tavily provider credits.

Before granting search to an agent that reads private content, either mark its
catalogue row as requiring approval per call or accept that every call can send
up to 500 characters of anything the agent has read to Tavily. Injected web text
can steer that query, and this addon imposes no per-turn call limit.

There is deliberately no fetch tool. Search summaries provide the bounded
grounding seam this addon owns; fetching arbitrary pages is a separate network,
content-size, and hostile-content capability and is not enabled by installing
search.

## Configuration

The only setting is `ANGEE_TAVILY_API_KEY`, defaulting to an empty string. This
is a deployment secret rather than an `integrate.Credential`: no integration
row owns the key, and it carries no per-user identity. Supply it only through
the environment of every Python service that executes tools: Django for the
`/mcp` mount and the Celery workers that run agent turns. Do not put it in
`settings.yaml`.

To enable search:

1. Install and enable `angee.mcp_integrate_tavily` in the host.
2. Put `ANGEE_TAVILY_API_KEY` in the Django and agent-worker environments, then
   restart those services through the operator.
3. Sync the built-in tool catalogue. Provisioning an in-process agent performs
   this sync, as does loading agent resources that select tools.
4. Select `web_search` on a general in-process agent.

Do not grant or select the tool before configuring the key. Any two consecutive
failures from this tool fail the whole turn: the runner allows one retry per
tool and resets it only after a success. That includes two missing-key refusals,
two queries containing `://`, two empty results or two provider errors. The
`://` refusal only avoids handing Tavily a query containing a URL; it is not a
security boundary, because bare domains and encoded forms still pass. The tool
remains registered without a key so catalogue sync does not delete its row or
an agent's selection.

Search is excluded from the restricted in-process runtime because it is marked
open-world. A deployment that wants a person to inspect every query can mark the
catalogue row as requiring approval per call. The tool is also available at
`/mcp` to any bearer agent granted that catalogue tool. Platform administrators
hold `use` on every tool, so an agent whose service user has the administrator
role receives search without an explicit selection. A host that configures a
bearer verifier without installing `angee.agents` offers every registered tool
to every authenticated bearer when `ANGEE_MCP_TOOL_ACCESS` is unset; do not
enable this addon on such a host.

## Known risk: rendered Markdown can load remote images

Agent replies in the chat do not load remote images. Every other place that
renders Markdown does: knowledge page bodies, the Markdown fields of proposals,
projects and portfolio, and Markdown file previews all go through the shared
renderer in `packages/ui/src/widgets/markdown-prose.tsx`, which loads an image
from any address unless the deployment sets
`ANGEE_UI.shell.remoteImages: false` in `settings.yaml`. The setting leaves
same-origin images available and puts cross-origin images behind a reader's
**Load remote images** action. It is off unless set: an unset deployment keeps
loading remote images. The chat rule is independent and remains closed either
way.

That matters once an agent with this tool writes text that is stored and
rendered, as the knowledge contribution workflows do. A page in the search
results can tell the agent to write an image link whose address carries text
the agent has read. Anyone who then opens the stored page sends that text to
the address, with no click. The agent's own search queries are the other route
out, bounded only by the query length per call.

A deployment that cannot accept the default route should set that switch before
giving this tool to an agent that reads content it would not publish, and can
also mark the catalogue row as requiring approval per call.
