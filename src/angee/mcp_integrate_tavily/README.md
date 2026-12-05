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

The Tavily key is an encrypted `integrate.Credential`, not a Django setting.
The one connected Tavily integration is the deployment-level owner that selects
it. Credential access is audited and sealed behind the shared secret permission;
replacing the credential's secret rotates the key without restarting services.

To enable search:

1. Install and enable `angee.mcp_integrate_tavily` in the host.
2. In **Integrations → Credentials**, create a static-token credential containing
   the Tavily API key. Then add a **Tavily web search** integration using that
   credential. Leave exactly one Tavily integration connected; paused and
   disconnected rows are disabled.
3. Sync the built-in tool catalogue. Provisioning an in-process agent performs
   this sync, as does loading agent resources that select tools.
4. Select `web_search` on a general in-process agent.

Do not grant or select the tool before connecting the integration. Under the
[in-process runner's retry policy](../agents_runtime_pydantic/runner.py), any two
consecutive failures from this tool fail the whole turn. That includes two
unconfigured integration refusals, two queries containing `://`, two empty
results or two provider errors. The `://` refusal only avoids handing Tavily a
query containing a URL; it is not a security boundary, because bare domains and
encoded forms still pass. The tool remains registered without a connected
integration so catalogue sync does not delete its row or an agent's selection.

Search is excluded from the restricted in-process runtime because it is marked
open-world. A deployment that wants a person to inspect every query can mark the
catalogue row as requiring approval per call. The tool is also available at
`/mcp` to any bearer agent granted that catalogue tool. Platform administrators
hold `use` on every tool, so an agent whose service user has the administrator
role receives search without an explicit selection. A host that configures a
bearer verifier without `angee.agents` would otherwise offer every registered
tool to every authenticated bearer when `ANGEE_MCP_TOOL_ACCESS` is unset; this
addon requires `angee.agents`, whose access policy closes that unsafe host shape.

## Known risk: rendered Markdown loads remote images unless the deployment says otherwise

Agent replies in the chat load no remote image. Every other place that renders
Markdown goes through the shared
[Markdown renderer](../../../packages/ui/src/widgets/markdown-prose.tsx), and
by default that loads an image from any address.

That matters once an agent with this tool writes text that is stored and
rendered, as the knowledge contribution workflows do. A page in the search
results can tell the agent to write an image link whose address carries text
the agent has read. Anyone who then opens the stored page sends that text to
the address, with no click. The agent's own search queries are the other route
out, bounded only by the query length per call.

A deployment closes the first route with `ANGEE_UI.shell.remoteImages: false`
([Remote images](../../../docs/frontend/guidelines.md#remote-images)): images
from other origins are then withheld until the reader asks. That is one click
for every remote image in the document, the unwanted one included, with no
list of hosts. Left unset, the route is open. A deployment that cannot accept
either should not give this tool to an agent that reads content it would not
publish, or should mark the catalogue row as requiring approval per call.
