# User messages from a CLI workspace — Acceptance Scenarios (live e2e)

Business view: [user_messages.md](user_messages.md). Technical view: [user_messages_tech.md](user_messages_tech.md).

## Preconditions

- A local or staging Cinna server whose `/.well-known/cinna-desktop` says `"messages": 2`.
- Two users on it: A (owns the workspace) and B (recipient). Credentials loaded only inside the command that needs them; never printed.
- An account workspace signed in as A (`.cinna/account.json`), and ideally an agent workspace synced from it.
- The editable install: `which cinna` → this repo's `src/cinna`. The tool env must have `mcp` below 2 (`uv tool install -e <repo> --force` after the pin).
- No model is needed: drive the proxy with JSON-RPC over stdio.

A minimal driver (Python, run from the workspace): start `cinna mcp-proxy` with `CINNA_ACCOUNT_CONFIG=.cinna/account.json`, send one JSON line per request and read one per answer:

```
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"messages_send","arguments":{"to":"<B's email>","title":"Probe","summary":"Decline me.","body":"# Probe","files":["probe/note.md","app-data/storage/result.csv"]}}}
```

## Scenario catalog

### 1. The tool is offered and creates a pending draft (W6)

- **Goal**: a coding agent in a CLI workspace prepares a message for B.
- **Setup**: `probe/note.md` and `app-data/storage/result.csv` in the account workspace.
- **Steps**: run the driver above.
- **Expected**: `tools/list` has `knowledge_query`, `capabilities_search`, `messages_send`. The call answers `isError: false`, `{"status":"pending","draft_id":…}`, and the message names B and says nothing has been sent and that the outcome won't be reported here (no "[Cinna]"). As A, `GET /api/v1/messages/drafts?status=pending` lists the draft with `source: "cli"`, `source_label: "Cinna CLI"`, `recipient_state: "resolved"`; `GET /api/v1/messages/drafts/{id}` lists `app-data/storage/result.csv` and `probe/note.md`.
- **Watch for**: names losing their folders, the payload sent urlencoded, the draft resolving the wrong person.

### 2. Approve or decline it elsewhere

- **Steps**: decline the draft from scenario 1 (`POST /api/v1/messages/drafts/{id}/decline` as A, or in the desktop app's "To approve"); or send it from desktop/web.
- **Expected**: decline → 200, status `declined`; `GET /api/v1/cli/account/messages/drafts/{id}` with the account token says `declined`. Sent → B's Inbox has it with both files.
- **Watch for**: anything delivered before approval.

### 3. Refused files never reach the server

- **Steps**: call with `files: ["credentials/x.json"]`, `["w6-probe/../../x"]`, `["sub/app-data/storage/r.csv"]`, a symlink, a folder.
- **Expected**: `failed`, a sentence naming the path and ending "Nothing was sent."; no new draft in A's pending list.
- **Watch for**: `.cinna/` or `.ENV` slipping through; an MCP error instead of `failed`.

### 4. Agent workspace names files as in the cloud

- **Setup**: an agent workspace with `workspace/app-data/storage/report.csv`.
- **Steps**: start the proxy there (`CINNA_CONFIG=.cinna/config.json`) and call with `files: ["workspace/app-data/storage/report.csv"]`.
- **Expected**: `pending`; the draft's file is named `app-data/storage/report.csv` and its `source_label` is the agent's name.

### 5. Server-side refusals read as instructions

- **Steps**: call with `to` = A's own email; then create drafts until the pending cap (50) answers 429.
- **Expected**: "The user can't send a message to themself…" and "Too many messages are waiting for the user's approval…", both `failed`.
- **Cleanup**: decline every probe draft.

### 6. Older servers and `cinna api`

- **Steps**: point a workspace at a server whose discovery has `messages: 1` (or none); list tools. Run `cinna api GET messages/drafts`.
- **Expected**: no `messages_send`; `cinna api` answers "blocked by platform policy".

## Cross-cutting invariants

- Nothing is ever sent without a person approving it.
- The tool never returns an MCP error.
- `cinna.log` never contains the title, summary, body, recipient or a 422 body.
- No inbox-reading command or tool exists.

## Cleanup

- Decline every probe draft (as A: `POST /api/v1/messages/drafts/{id}/decline`).
- Delete the probe files (`probe/`, `app-data/` if you created it) from the workspace. Never edit `.cinna/account.json` or `CLAUDE.md`.
