# User messages from a CLI workspace (`messages_send`)

## Purpose

- A local coding agent working in a CLI workspace can prepare a message with files for another person on the same Cinna instance ("send this to Bob, he takes over the deployment").
- Nothing leaves until the workspace's user approves it in Cinna: the CLI only creates a *draft*.

## Mental model / core concepts

- **Message**: a brief from one person to another, kept by the Cinna server: a title and summary for the person, a Markdown body for that person's agent, and up to 20 files. The server can read it; it is not end-to-end encrypted.
- **Draft**: a message waiting for its owner's approval. The owner sends, edits or declines it on the web, in the desktop app or on mobile ("To approve" in the Inbox). Drafts expire after 7 days.
- **The tool**: `messages_send`, served by the workspace's local MCP proxy (`cinna mcp-proxy`) next to `knowledge_query` and `capabilities_search`. Its name, description and input come from the local agent kit's `messages.schema.json`.
- **Sender**: always the workspace's own user. In an account workspace that is the account user; in an agent workspace it is the user the agent's CLI token belongs to, and the draft names the agent as its source.
- **Local vs remote**: the files are read from the local folder and uploaded with the draft. The container is not involved, so a file must exist locally (sync it down first if it only lives in the container).
- **What the agent learns**: only that the draft is pending, or why it failed. Unlike a cloud agent, a CLI agent is not told later whether the user sent or declined it.
- **No reading**: there is no inbox command or tool. An agent sees a message only when its owner opens it with an agent elsewhere.

## User flows

1. The user asks the coding agent (Claude Code, opencode…) to send, share or forward something to a named person.
2. The agent calls `messages_send` with `to` (a name or email), `title`, `summary`, `body` and optional `files`.
3. The proxy checks the files, then creates the draft on the Cinna server. The agent reads one sentence: a message to that person (or, when the name matched several people or nobody, a note that the user will choose) is waiting for approval and nothing has been sent.
4. The user opens Cinna on the web, desktop or mobile, finds the draft under "To approve", and sends it (possibly after editing it or picking the recipient) or declines it.
5. The recipient is notified and finds it in their Inbox.

## Business rules

- **Explicit requests only.** The tool's own description and one line in both CLAUDE.md files say to call it only when the user asks to send, share or forward something to a person.
- **Every send is approved by a person.** The tool never sends; there is no setting that skips approval.
- **Offered only when the server can take it.** The proxy reads the server's discovery document once per process and offers the tool only when it advertises `messages` 2 or higher. Older servers simply don't get the tool; a call that arrives anyway answers `failed`.
- **Results are sentences, never tool errors.** Every outcome is `pending` (with the draft id) or `failed` with a sentence ending in "Nothing was sent." The agent must not call again for the same message after `pending`.
- **Files, checked locally before anything is read** (the server checks again):
  - Paths are relative to the workspace (an absolute path inside it is accepted); `..`, backslashes and paths outside the workspace are refused.
  - Symlinks (anywhere along the path) and folders are refused.
  - Secrets never leave: `.env*`, `*.pem`, `*.key`, `credentials/`, `.git`, `.claude`, `node_modules` and `.cinna` (the workspace's tokens), matched case-insensitively.
  - `app-data/` is refused except under `app-data/storage/`, where agents write results.
  - At most 20 files, 25 MiB each, 50 MiB in total; the same file twice is refused, as is a file nested under a same-named file (`Foo` + `foo/x`).
- **Names the recipient sees**: the path. In an agent workspace a leading `workspace/` is dropped, so names read as in the cloud (`app-data/storage/report.csv`), and a path may be given relative to `workspace/` as well.
- **Server refusals become instructions**: too many drafts waiting (ask the user to clear some), the recipient can't receive messages, sending to oneself, a refused file, files too large, a rejected sign-in, a server without CLI drafts.
- **Privacy**: the proxy's log names the tool, the file count and size, and the outcome. Message text, recipients and validation details from the server are never logged.
- **Timeout**: if the server does not answer in time, the draft may exist anyway; the agent is told not to retry and to have the user check their drafts.

## Architecture overview

    coding agent ──MCP stdio──▶ cinna mcp-proxy (agent or account mode)
                                   │  discovery: messages >= 2 ?
                                   │  messages_send.py: check input + files
                                   ▼
                     Cinna server: CLI draft route (multipart: payload + files)
                                   ▼
                     draft (pending) ──▶ owner approves on web / desktop / mobile ──▶ recipient's Inbox

## Integration points

- [MCP integration](../mcp_integration/mcp_integration.md): the proxy, its two modes and the generated `.mcp.json` / `opencode.json`.
- [Account workspace](../account_workspace/account_workspace.md): account mode uses the account token; the account CLAUDE.md names the tool.
- [Agent API](../agent_api/agent_api.md): `cinna api` keeps refusing the `messages` routes, so an agent can neither send nor read messages that way.
- Desktop and core own the rest of the feature: the approval card, the Inbox, Open with agent, and the cloud agents' own `messages_send`.

Implementation: [user_messages_tech.md](user_messages_tech.md). Live scenarios: [user_messages_acceptance.md](user_messages_acceptance.md).
