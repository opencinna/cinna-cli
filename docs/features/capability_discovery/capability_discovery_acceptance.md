# Capability Discovery — Acceptance Scenarios (live e2e)

Real-usage scenarios against a **live** local core. Unit tests pin the wire
shapes with mocked HTTP; these check what only a live run shows: real ranking,
real installed state, the proxy path, and the old-server message.

## Preconditions

- Local core at `http://localhost:8000`, web at `http://localhost:5173`.
- An account workspace (`cinna login` / `cinna account setup …`); call it
  `$ACCT`.
- One agent `AGENT` synced: `cinna agent sync AGENT`, then `cd` into the printed
  path (call it `$AGENT_WS`). Ideally `AGENT` has one catalog skill installed
  (`cinna skills install AGENT <package-uuid>`).
- The skills catalog and plugin directory hold something matching "odoo" (or use
  any query that returns rows on your core).
- Editable install: `which cinna` resolves into this repo's `src/cinna`.
- Scenario 4 costs core one embedding call each (Gemini, on core's server key).
  Keep knowledge-inclusive runs few.

## Scenario catalog

### 1. Account search without knowledge

**Goal** — find what the account can already enable.
**Setup** — `cd $ACCT` (not inside an agent folder).
**Steps**
```
cinna capabilities search "odoo" --kinds plugin,skill,mcp,agent --limit 10
```
**Expected** — exit 0; table titled "Capabilities for this account matching
'odoo'"; columns `#`, Capability, Kind, Source (trust), and no State column;
then an `Enable` list with one numbered line per row. Plugin or connector rows
point at `http://localhost:5173/agent/<agent-id>#addons`; a catalog skill row
reads `cinna skills install <agent> <package uuid>`; an own-agent row reads
`cinna delegation create --target <id> --id <key> …`.
**Watch for** — a State column in account mode; wrapped or truncated commands in
the Enable list; knowledge rows appearing despite an explicit kinds list.

### 2. Agent search shows installed state

**Goal** — see what this agent already has.
**Setup** — `cd $AGENT_WS`, with a catalog skill installed on AGENT.
**Steps**
```
cinna capabilities search "odoo" --kinds skill,plugin,mcp
```
**Expected** — title names the agent; a State column; the installed skill row
shows `installed` and its Enable line is "already installed on this agent"; an
uninstalled catalog skill shows `not_installed` with the skill install command
naming the agent (shell-quoted when needed).
**Watch for** — account-mode wording inside an agent folder nested in `$ACCT`
(the agent workspace must win); `installed_needs_setup` rows lacking the
"finish its setup" hint.

### 3. `--json` passthrough

**Goal** — a script reads the platform's own payload.
**Steps**
```
cinna capabilities search "odoo" --kinds skill --json | python3 -c "import json,sys; d=json.load(sys.stdin); print(sorted(d), d['count'])"
```
Run once from `$ACCT` and once from `$AGENT_WS`.
**Expected** — keys `count, data, policy, warnings`; stdout is only JSON; `installed_state`
is null in every account row and set in every agent row.
**Watch for** — table text mixed into stdout; a re-shaped payload.

### 4. Knowledge-inclusive search (costs an embedding call)

**Goal** — knowledge articles are searched when asked for.
**Steps**
```
cinna capabilities search "odoo invoices" --kinds knowledge,skill
```
**Expected** — knowledge rows (if any exist) show kind `knowledge`; their Enable
line reads "read it at http://localhost:5173/…/knowledge/<id>". If core cannot
embed, a yellow "Knowledge search is unavailable on this server" note appears
and other rows still print.
**Watch for** — a silent empty result when knowledge is unavailable.

### 5. Unknown kind and bad limit

**Steps**
```
cinna capabilities search "odoo" --kinds plugin,widget; echo $?
cinna capabilities search "odoo" --limit 99; echo $?
```
**Expected** — both exit 2; the first message names the valid kinds (plugin,
skill, mcp, knowledge, agent) and no request reaches core (check core logs).
**Watch for** — a server 422 leaking through instead of the local message.

### 6. Old core

**Goal** — a clear message when the server lacks the route.
**Setup** — a core without the capability search route (an older build or a
second instance), or temporarily point a scratch workspace's platform URL at one.
**Steps**
```
cinna capabilities search "odoo"; echo $?
cinna capabilities search "odoo" --json; echo $?
```
Run from both workspace kinds.
**Expected** — exit 1; "This server doesn't support capability search yet…";
with `--json` the error code is `capability_search_unsupported`.
**Watch for** — different wording per workspace kind; a raw 404.

### 6b. Older core, newer kinds

**Setup** — a core older than 1.37 (has the search route, no knowledge/agent
kinds). Do not run this against a live core: knowledge searches cost embeddings.
**Steps**
```
cinna capabilities search "odoo" --kinds plugin,knowledge --json; echo $?
```
Run from both workspace kinds.
**Expected** — exit 1; "This server does not support kinds knowledge; supported
here: plugin, skill, mcp"; with `--json` the code is `capability_kinds_unsupported`.
**Watch for** — a silent retry without the kind; a raw 422.

### 7. Expired agent token

**Setup** — `cd $AGENT_WS`; invalidate the agent CLI token (revoke it in the web
app, or let it expire).
**Steps**
```
cinna capabilities search "odoo"; echo $?
```
**Expected** — exit 1 with an authentication error, not "unsupported".
**Watch for** — an expired token mistaken for an old core.

### 8. mcp-proxy tool in the account workspace

**Goal** — Claude Code can search through `.mcp.json`.
**Setup** — `cd $ACCT`; confirm `.mcp.json` lists the proxy server
(`platform-knowledge`).
**Steps** — start the server command from `.mcp.json` over stdio with an MCP
client (or open Claude Code in `$ACCT` and check `/mcp`), list tools, then call
`capabilities_search` with `{"q": "odoo", "kinds": ["skill"], "limit": 5}`, and
again with `{"q": "odoo", "kinds": ["widget"]}`.
**Expected** — both `knowledge_query` and `capabilities_search` are listed; the
first call returns numbered text blocks (title and kind, `ref:`, `source:`,
`summary:`, `enable:`); the second returns text starting `Error: Unknown kind
'widget'` and the call does not raise. Repeat in `$AGENT_WS` (server
`agent-knowledge`): blocks also carry a `state:` line.
**Watch for** — a tool error instead of text; the tool missing in one mode.

## Cross-cutting invariants

- Searching never changes anything: no install, no file written, no registry
  change (`git status` in the workspace stays clean).
- The same query returns the same rows in the table, `--json` and the MCP tool.
- Every row has an Enable line; none is empty.
- Credentials and tokens never appear in output.

## Cleanup

- Nothing to remove for search. Uninstall any skill you installed for scenario 2
  with `cinna skills uninstall AGENT <name>`, restore any revoked token, and
  point scratch workspaces back at the local core.
