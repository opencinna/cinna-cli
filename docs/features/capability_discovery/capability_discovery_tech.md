# Capability Discovery — Technical Details

## File locations

- `src/cinna/capabilities.py` — kinds, input checks, workspace resolution, the
  two transports, enable hints, rendering, the command body.
- `src/cinna/client.py` — `PlatformClient.search_capabilities()` (agent route),
  `AccountClient.search_capabilities()` (api-proxy route).
- `src/cinna/errors.py` — `CapabilitySearchUnsupportedError`.
- `src/cinna/main.py` — the `capabilities` group.
- `src/cinna/mcp_proxy.py` — the `capabilities_search` tool in both modes.
- `src/cinna/context.py:_format_mcp_tools()` — lists the tool in the generated
  per-agent guide.
- `src/cinna/templates/CLAUDE.md.template` — §1 advisor row, §10 command row,
  §11 step 1, MCP tools section.
- `src/cinna/templates/ACCOUNT_CLAUDE.md.template` — Workflow step 1, the Addons
  command row, the `.mcp.json` mentions.
- Tests: `tests/test_capabilities.py` (client, hints, rendering, command,
  mcp-proxy tool, template pins).

## Command surface

- `cinna capabilities search QUERY [--kinds LIST] [--limit 1-50] [--json]` →
  `src/cinna/main.py:capabilities_search()` → `run_capabilities_search()`.

## Key functions & flow

- `src/cinna/capabilities.py:run_capabilities_search()` — checks the text,
  parses kinds, searches under a spinner, then prints JSON verbatim or the
  table. The table has `#`, Capability (title plus summary clipped to 120
  characters), Kind (sub-kind appended for agents), Source with trust, and State
  in agent mode only. A numbered Enable list follows, printed unwrapped so a
  command or URL copies as one line. Warnings print first; an empty result
  prints a dim "No capabilities match".
- `src/cinna/capabilities.py:parse_kinds()` — accepts a comma string or a list
  (the MCP tool), lowercases, dedupes, rejects unknown kinds with exit 2;
  empty means "server default".
- `src/cinna/capabilities.py:check_query()` — 1 to 200 characters after strip; `check_limit()` — 1 to 50 (the MCP tool input is untrusted).
- `src/cinna/capabilities.py:search_here()` — resolution order: agent workspace
  root first, then the account root; neither means the usual "not in a
  workspace" error. Returns the payload and a `SearchContext` (mode, frontend
  URL, agent id and name).
- `src/cinna/capabilities.py:search_agent()` / `search_account()` — the two
  transports; the mcp-proxy calls these directly.
- `src/cinna/capabilities.py:enable_hint()` — the per-row hint rules; agent name
  is shell-quoted (`shlex.quote`); the Addons URL uses a `<agent-id>` placeholder in
  an account workspace.
- `src/cinna/capabilities.py:format_rows()` — plain-text blocks for a model:
  title, kind, ref, source, summary, needed credentials, state, enable line;
  warnings first.
- `src/cinna/mcp_proxy.py:_capabilities_tool()` / `_capabilities_call()` — one
  tool definition and one call path for both modes; the two `call_tool`
  handlers pass a closure over `search_agent` or `search_account`.

## Config & registry

- Reads only: `.cinna/config.json` (agent id, name, platform and frontend URLs,
  agent CLI token) or `.cinna/account.json` (account token, URLs). Writes
  nothing; `~/.cinna/agents.json` is untouched.

## External contracts

- Agent workspace: `POST /api/v1/cli/agents/{agent_id}/capabilities/search`, agent
  CLI token, body `q`, optional `kinds` (list) and `limit`. Rows carry
  `installed_state`. A 403 means the token belongs to another agent and surfaces
  as a platform error.
- Account workspace: `POST /api/v1/cli/account/api-proxy` carrying a GET of
  `capabilities/search` with query `q`, `kinds` (comma-joined) and `limit` (string).
  `installed_state` is null.
- Response `CapabilitySearchPublic`: `data`, `count`, `policy`, `warnings`.
  `--json` prints it unchanged. Row fields used: `kind`, `ref`, `title`,
  `summary`, `source` (type, name, trust), `installed_state`, `actions`,
  `web_url`, `agent` (sub_kind, agent_id), `requires.credentials`.
- Row refs: `knowledge:<uuid>`; `agent:<id>` (own, action delegate);
  `catalog-agent:<bundle_id>` (action install_agent); `agent-connector:<id>`
  (action connect); catalog skills carry a `core-catalog:<uuid>` ref whose id is
  the package id passed to the skill install command.
- Knowledge rows cost core one embedding call per search; included only when
  named in kinds or when kinds is omitted and the text has 3+ characters.

## Edge cases & guardrails

- Old core: a 404 from the agent route, or a 404 from the proxy that carries the
  proxy marker header, raises `CapabilitySearchUnsupportedError` (exit 1, code
  `capability_search_unsupported`). Enforced in both client methods; one code
  for both workspaces.
- Older core and newer kinds: a 422 whose body mentions `kinds`, when the user
  named `knowledge` or `agent` (core 1.37+), raises `CapabilityKindsUnsupportedError`
  (exit 1, code `capability_kinds_unsupported`, "This server does not support
  kinds <list>; supported here: plugin, skill, mcp"). Both client methods; the
  proxy mirrors core's 422. No silent retry without those kinds. A 422 with no
  such kind requested stays a `PlatformError`.
- Hatch refusal: a proxy answer without the marker header (the api-proxy itself
  refused) stays a `PlatformError`, never "unsupported"; a proxied 4xx keeps
  core's detail.
- Nested workspaces: `search_here()` tries the agent root first so an agent
  folder inside an account folder reports installed state.
- MCP tool refusals (bad kind, empty q, old core, expired token) are returned as
  `Error: …` text, not raised; unexpected exceptions are logged and re-raised.
- Template pin: the §1 advisor row is compared word for word with the platform's
  row (CLI verb swapped in); see the template tests in `tests/test_capabilities.py`.
