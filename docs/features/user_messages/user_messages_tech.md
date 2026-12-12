# User messages from a CLI workspace — Technical Reference

Business view: [user_messages.md](user_messages.md).

## File locations

- `src/cinna/messages_send.py` — the tool: discovery level, schema loading, input and file checks, the draft POST, refusal sentences.
- `src/cinna/protocols/messages.schema.json` — copy of the kit's schema (kit 1.44.0), loaded through `importlib.resources`.
- `src/cinna/mcp_proxy.py` — offers and dispatches the tool in both proxy modes.
- `src/cinna/context.py` — `MESSAGES_SEND_LINE`, the agent CLAUDE.md's line; `src/cinna/templates/ACCOUNT_CLAUDE.md.template` carries the same sentence.
- `tests/test_messages_send.py` — offering, posting, file refusals, core refusals, logging, CLAUDE.md lines.
- `tests/conftest.py:no_messages_discovery()` — autouse stub: no test reaches a real discovery document.

## Command surface

- No command. The tool is served by `cinna mcp-proxy` → `src/cinna/main.py:mcp_proxy()` → `src/cinna/mcp_proxy.py:run_mcp_proxy()`, which now passes `workspace_root` to the server it builds.
- No inbox-reading command exists, by design.

## Key functions & flow

- `src/cinna/mcp_proxy.py:create_mcp_server()` / `create_account_mcp_server()` — take `workspace_root` and an optional `MessagesAvailability`; `list_tools` appends `_messages_tools()`, `call_tool` routes `messages_send` to `_messages_call()`.
- `src/cinna/mcp_proxy.py:_messages_tools()` — `[messages_send]` only with a workspace root and `messages >= 2`; description and `inputSchema` verbatim from the schema, no `reply_to`.
- `src/cinna/mcp_proxy.py:_messages_call()` — `failed` when unavailable, else runs `messages_send.send()` on a worker thread.
- `src/cinna/mcp_proxy.py:_call_tool()` — registers `call_tool` with `validate_input=False`: the SDK would answer a schema mismatch with an MCP error, while the kit wants `failed`.
- `src/cinna/messages_send.py:MessagesAvailability.available()` — asks `fetch_messages_level()` until it gets a readable answer, then keeps it for the process.
- `src/cinna/messages_send.py:fetch_messages_level()` — `GET {origin}/.well-known/cinna-desktop` → `messages` (0 when absent, `None` when unreadable).
- `src/cinna/messages_send.py:load_tool_spec()` — the schema's `tools.messages_send` description and input.
- `src/cinna/messages_send.py:send()` — `message_payload()` (required text, unknown keys, title 200 / summary 500 characters, body 200 KB, `to` 320), `resolve_files()`, then `post_draft()`; any unexpected exception still becomes `failed`.
- `src/cinna/messages_send.py:resolve_files()` — path cleaning (`_clean_relative()`), the agent workspace's `workspace/` fallback and name stripping, `excluded_record()`, `_first_symlink()`, existence, folder, containment after resolving, case-insensitive duplicates, size limits, then a file nested under a same-named file (`Foo` + `foo/x`).
- `src/cinna/messages_send.py:excluded_record()` — core's `excluded_prefix()` rule with `app-data/storage/` allowed, plus `.cinna`.
- `src/cinna/messages_send.py:post_draft()` — multipart with `payload` as a filename-less part (multipart even without files) and one `files` part per file; 200/201 → `pending`, else `refusal_sentence()`.
- `src/cinna/messages_send.py:refusal_sentence()` — known codes from `_REFUSALS`, 401, a missing route (404/405 with FastAPI's default detail), 413, FastAPI 422 lists as `field: msg`, any other string detail, else the HTTP status.

## Config & registry

- Nothing written. Account mode reads the account token from `.cinna/account.json`; agent mode reads the agent's CLI token and id from `.cinna/config.json`.

## External contracts

- `GET /.well-known/cinna-desktop` — `messages` integer; 2 brings CLI drafts.
- `POST /api/v1/cli/account/messages/drafts` (account token) and `POST /api/v1/cli/agents/{agent_id}/messages/drafts` (agent token): multipart `payload` JSON `{to, title, summary, body}` + repeated `files` named by path; 201 `{status: "pending", draft_id, message}`.
- Error `detail` codes mapped: `too_many_drafts` (429), `not_owner_run` and `building_mode` (403), `recipient_self`, `recipient_unavailable`, `recipient_required`; file refusals arrive as sentences (400 "These files cannot be uploaded: …", 413 limits).
- Core's pending sentence is passed through unchanged: the CLI draft routes answer with their own wording (no "[Cinna]" follow-up, since a CLI agent gets no continuation).
- `GET …/messages/drafts/{id}` (`{draft_id, status}`) exists on both routes; the CLI does not call it.
- `mcp` below 2 (`pyproject.toml`): mcp 2 removed the low-level server's decorators the proxy uses.

## Edge cases & guardrails

- Never an MCP error for this tool: `send()` catches everything, and input validation is off (`_call_tool()`).
- Never log content: `post_draft()` logs only the status code on refusal (a 422 lists the message's fields); `send()` logs counts and sizes.
- Files are refused before any is opened; files are opened only while posting (`contextlib.ExitStack`).
- `app-data/storage/` is allowed only at the start of the name, as in core; in an account workspace a nested agent's `…/app-data/storage/` file is refused.
- An unreadable discovery answer is asked again on the next `list_tools`; most MCP clients list once, so a server down at start means no tool for that session.
- The bundled schema is the contract: a newer kit in `context/local-kit/` does not change the tool until the CLI's copy is updated.
