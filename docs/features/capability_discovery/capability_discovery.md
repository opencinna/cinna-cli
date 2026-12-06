# Capability Discovery

## Purpose

Before Claude Code (or a person) builds an integration, skill or helper by hand,
`cinna capabilities search` shows what the account can already enable: plugins,
skills, connectors, knowledge articles and other agents. It is the search half
only; every result says how to enable it, and nothing is installed by searching.

## Mental model / core concepts

- **Capability row** — one search result. Kinds: `plugin`, `skill`, `mcp`
  (a connector), `knowledge` (an article), `agent`.
- **Agent sub-kinds** — an own agent (can be handed work), a catalog agent
  (can be installed), a discoverable agent (can be connected).
- **Source and trust** — where a row comes from (a directory, the catalog, the
  account) and how far the platform vouches for it; shown next to each row.
- **Installed state** — only in an agent workspace: `not_installed`,
  `installed`, or `installed_needs_setup` for that agent. In an account
  workspace the state is unknown (null) because no agent is in scope.
- **Enable hint** — the one line under each row telling the reader how to enable
  it from a terminal: a CLI command when one exists, otherwise a web page.
- **Search here, enable elsewhere** — in web and desktop chats the agent proposes
  a row and the user enables it from a card. A terminal has no card, so the CLI
  prints the way to enable instead of proposing.
- **Local vs remote** — nothing is stored locally; every search is a live call
  to the platform.

## User flows

1. Account workspace: run `cinna capabilities search "odoo"` from the account
   folder. The platform searches what the account can see and the CLI prints a
   table plus a numbered Enable list.
2. Agent workspace: run the same command inside a synced agent folder. The rows
   also show whether this agent already has each one.
3. Narrow it down: `--kinds skill,mcp` limits the kinds; `--limit 5` limits the
   rows (1 to 50).
4. Act on a row: run the printed command (for example installing a catalog
   skill, or delegating to an own agent from an account workspace) or open the
   printed web page (a plugin or connector is added on the agent's Addons tab).
5. Machine use: `--json` prints the platform's answer unchanged.
6. In Claude Code, the `capabilities_search` MCP tool returns the same rows as
   text, so the model can search without leaving the conversation.
7. Following the workspace guides, the building agent searches first, before it
   starts to build.

## Business rules

- Search only. The CLI never installs, proposes or enables anything.
- An agent workspace wins over the account workspace that usually encloses it
  (`<account>/agents/<name>`), because its rows carry this agent's state.
- Knowledge articles are searched only when `--kinds` names `knowledge`, or when
  kinds is omitted and the text is 3 or more characters. Each such search costs
  the platform one embedding call, so a knowledge-inclusive search is not free.
- The search text is 1 to 200 characters; the limit is 1 to 50. An unknown kind
  is a usage error (exit 2) that names the valid kinds.
- Fail loud: a server too old to know the feature answers with a clear
  "doesn't support capability search yet" error (exit 1), not an empty list. An
  agent token that belongs to a different agent is refused by the platform.
- When the platform cannot search knowledge it says so (a `knowledge_unavailable`
  warning, shown as a yellow note) so a missing kind is not read as "nothing
  exists".
- Enable hint rules: already installed → "already installed on this agent";
  installed but not configured → finish setup on the Addons tab; catalog skill →
  the skill install command with the package id; any other plugin, skill or
  connector → the agent's Addons tab; own agent in an account workspace → the
  delegation create command; anything else → the row's web page.
- The workspace guides tell the building agent to search before it builds. The
  per-agent guide's advisor row mirrors the platform's own design-patterns row
  word for word, with the CLI command in place of the platform's search tool.
  The account guide's "Advising the user" table deliberately stays as is.

## Architecture overview

    cinna capabilities search → capabilities.py:run_capabilities_search
        ├─ agent workspace   → PlatformClient (agent token) → POST /cli/agents/{id}/capabilities/search
        └─ account workspace → AccountClient → api-proxy → GET capabilities/search
        → table + Enable list   (or --json: platform payload as is)

    Claude Code → .mcp.json → cinna mcp-proxy → capabilities_search tool
        → same two paths → format_rows text

## Integration points

- [Agent addons](../agent_addons/agent_addons.md) — `cinna skills install` is
  the enable path for a catalog skill; the Addons tab is the path for plugins
  and connectors.
- [Durable delegation](../delegation/delegation.md) — `cinna delegation create`
  is the enable path for an own agent found from an account workspace.
- [Account workspace](../account_workspace/account_workspace.md) — the account
  token and api-proxy the account-side search rides.
- [MCP integration](../mcp_integration/mcp_integration.md) — the proxy that
  serves the `capabilities_search` tool.
