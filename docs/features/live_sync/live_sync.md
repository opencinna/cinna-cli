# Live Sync (`cinna sync` + the Mutagen transport)

## Purpose

Keep a developer's local `workspace/` continuously mirrored to the agent's
**remote container** (`/app/workspace`) so every edit is *live* — the running
agent executes the code you just saved, with no local Docker, no build, no manual
push. **Mutagen** does the continuous bidirectional sync over a WebSocket tunnel
to the platform; the `cinna sync` command group lets a developer (or a headless
builder script) inspect that session, force a one-shot flush, and clear conflicts.

## Mental model — the remote container is the runtime

cinna-cli has no local runtime. The only place agent code *runs* is the remote
agent environment (a Docker container the platform manages). Live Sync is the
bridge:

- **Local `workspace/`** — the files you edit in your editor / coding agent.
- **Remote `/app/workspace`** — the same files inside the running container; this
  is where `cinna exec` and the platform's building/conversation modes execute.
- **Mutagen** — a long-lived daemon that watches both ends and propagates changes
  both directions in near-real-time (`two-way-safe` mode). Save a file locally →
  it appears in the container within a sync cycle; the backend regenerates a
  managed file (prompts) → it flows back to your disk.

"Dev == prod, not dev ≈ prod": because there is one runtime and Mutagen keeps the
two file trees identical (apart from the never-synced list below), what you test locally is exactly what ships.

The transport never uses real SSH. Mutagen expects an SSH-style transport, so the
CLI ships a tiny shim (`cinna-sync-ssh`) that translates Mutagen's
`ssh user@host mutagen-agent …` invocation into a WebSocket to the platform, which
then proxies to the container's `mutagen-agent`. The shim is what lets the platform
authenticate the tunnel and auto-wake a suspended environment.

## Core concepts

- **Sync session** — one Mutagen session per agent, named `cinna-<short-agent-id>`
  (first 8 hex chars of the agent id). Created by `cinna setup` / `cinna dev`,
  reused by the one-shot `cinna sync` verbs, paused when idle, torn down on
  `cinna disconnect` or when the `cinna dev` TUI exits.
- **Sync scope** — every workspace path is in one of three classes. **Auto** syncs
  live: everything not named below. **On request** is listed and fetched by command:
  `app-data/`, `logs/`, `databases/`, `uploads/`. **Never** is not synced, cloned or
  fetched: `credentials/`, `node_modules/`, `.venv/`, caches, `.DS_Store`.
- **Held back** — an auto path too big to sync live: a folder over 200 MB or a file
  over 100 MB.
- **`fetched/`** — one-time copies from `cinna sync get`, beside `workspace/`. Not
  synced and never committed.
- **Mutagen daemon** — a single shared, user-owned daemon process. It serves every
  agent the user has synced; its environment is captured **once** at start, which is
  why agent identity is never trusted from the daemon env (see below).
- **Alpha / beta** — Mutagen's two endpoints. Alpha = local `workspace/`, beta =
  remote `/app/workspace`. "Pending → remote" / "pending → local" are the staged
  changes for each direction.
- **Agent registry** (`~/.cinna/agents.json`) — the authoritative per-agent map of
  `agent_id → {platform_url, cli_token, workspace_path, …}`. The shim re-reads it on
  every invocation so a shared daemon can serve multiple agents concurrently and
  pick up token rotations immediately.
- **Conflict** — a path that diverged on both sides since the last reconciliation.
  In `two-way-safe` (Mutagen 0.18.x) a conflict is recorded in the session's
  `conflicts[]` JSON but **no** `.conflict.<side>` file is written to disk — both
  sides simply keep their own content until a human or a `resolve` command picks a
  winner.

## User flows

### Continuous sync (the default)

1. `cinna setup` (or `cinna dev`) creates the sync session; from then on edits flow
   both ways automatically. `cinna dev` attaches a live TUI (Sync / Details /
   Conflicts tabs) and terminates the session on exit.
2. Save a file → Mutagen mirrors it into the container → `cinna exec …` runs the new
   version. No explicit push.
3. `cinna sync status` (read-only, safe alongside a live `cinna dev`) shows the
   session state, pending counts each direction, conflict count, any last error, and
   each path Mutagen could not read or write on either side, with its reason.

### Idle sessions

1. A session with no file changes and no `cinna exec` for the server's timeout
   (15 minutes by default) is closed by the platform, and the CLI pauses it. The
   container can then be suspended. Suspending it in the web UI pauses the session
   too; nothing wakes it behind your back.
2. Edits made while paused wait. The next `cinna sync push` / `pull`, `cinna exec`,
   `cinna chat`, `cinna dashboards` read or `cinna dev` wakes the container, resumes
   and flushes. The pause keeps the sync history, so they arrive as plain changes.
3. An open `cinna dev` is not closed for being idle. If its container is suspended,
   it shows Paused; `r` wakes the container and resumes. If `cinna dev` is killed, its
   session counts as a background one after 30 to 60 quiet seconds, so it can go idle.
4. `cinna sync sessions` lists every Mutagen session on the machine, and
   `cinna sync stop <identifier>` pauses one. Listing never starts the Mutagen daemon.

### Runtime data on request

- `cinna sync ls logs/` shows remote files with sizes and dates; nothing is
  downloaded. `cinna sync get logs/ --since 7d` copies them into `fetched/`, up to
  50 MB unless `--max-size` says more. `cinna sync put test.csv app-data/in/` uploads
  test data, and needs `--force` to overwrite.
- Or look in place with `cinna exec`.

### Changing the scope

- `cinna sync scope` shows it. `--auto <path>` and `--on-request <path>` edit the
  `sync` section of `workspace/cinna-agent.json` and create the file when missing.
- A change, made here or arriving through sync, applies at the next sync command,
  which replaces the session once.

### Freeing disk space

- `cinna agent free-space <agent>` removes `fetched/` and old local copies of paths
  that do not sync. `cinna agent unsync <agent> --delete-files` removes the whole
  local copy. `cinna account synced-agents --sizes` shows what each agent takes.

### Inspecting conflicts

- `cinna sync conflicts` lists the paths Mutagen has parked, sourced from the daemon
  JSON so the list agrees with the count `cinna sync status` reports. It is
  read-only: it names the files but changes nothing.
- `cinna sync conflicts --diff` compares each conflicted path across the two sides
  — size and sha256 for both copies, a unified diff (remote → local) for text, and
  the one conclusion the facts support ("identical content", "only the local copy
  exists"). Picking a winner no longer takes a manual `cinna exec cat` per file.
  The remote side is read in one exec; if the environment cannot answer, the local
  side is still shown and the gap is stated.

### One-shot flush (headless / scripted)

- `cinna sync push` — ensure a session exists, force one bidirectional sync cycle,
  and **block until it settles**. For a scripted builder that edits files and then
  needs them live before running a command. Reuses a live `cinna dev` session or
  creates a detached one that persists in the daemon.
- `cinna sync pull` — the mirror: force a cycle and wait, typically after the backend
  regenerated managed files.
- Both accept `--force`, which clears conflicts *in their direction* before flushing:
  `push --force` = local wins, `pull --force` = remote wins.
- A flush that ends with conflicts **did not settle** and never says so: it warns
  with the count, points at `cinna sync conflicts --diff`, and names the `--force`
  direction. "Sync settled" is printed only over zero conflicts.

### Attaching an agent from the account workspace

- `cinna agent sync <agent>` starts the session and flushes it once, right after the
  clone, so the first reconciliation happens while both sides are still identical.
  Mutagen judges later edits against that agreed state. A session first created by
  a later `cinna sync push` had no agreed state, so every file edited in between
  looked changed on both sides — a first push used to report the builder's own
  edits as conflicts against untouched remote originals. See
  [Agent Management](../agent_management/agent_management.md).

### Resolving conflicts

- `cinna sync resolve --prefer local|remote` clears every parked conflict in one
  command. `local` deletes the remote losing copies (via `cinna exec rm`) so your
  edits propagate out; `remote` backs up your local copies under `.cinna/sync/` and
  lets the container's version propagate back. It replaces the manual
  kill/delete/restart dance.

## Business rules / guardrails

- **Continuous, bidirectional, two-way-safe.** Mutagen never silently overwrites a
  two-sided change — it parks it as a conflict. Edits are not "live" while a file is
  conflicted; the status/conflicts surfaces say so loudly.
- **`push`/`pull` are one-shot flushes, not directional transports.** The underlying
  `mutagen sync flush` is always bidirectional; the only thing that differs between
  `push` and `pull` is the `--force` conflict-resolution direction. A plain
  `cinna sync push` with no conflicts and a plain `cinna sync pull` do the same flush.
- **`--force` / `resolve` are fail-loud, never silent.** A losing local copy is
  **backed up** (never deleted) under `.cinna/sync/resolve-backup/<ts>/` (or
  `redev-backup/` for `cinna redev`); a remote loser is removed via `cinna exec rm`,
  and any path that could not be removed is reported in `remaining`.
- **Agent identity comes from argv + registry, never the daemon env.** The shared
  daemon's captured env may name a *different* agent; the shim derives the agent id
  from the argv host (`cinna-agent-<id>`) and resolves credentials from
  `~/.cinna/agents.json`, so two agents live-sync concurrently without cross-leaking
  tokens.
- **Mutagen version is pinned.** The platform advertises a required Mutagen version
  (`GET /sync-runtime`); the CLI refuses to start on a mismatched **minor** version
  (a patch-level difference only warns), because wire-protocol bumps can break sync
  silently.
- **`exec` and `chat` never run old code silently.** When this machine has a sync
  session for the agent, they sync first, and a failed sync stops them. `--no-sync`
  skips it. So does a file the container could not write. Open conflicts only warn (on
  stderr). Without a session Mutagen is not
  touched.
- **The manifest only adjusts the defaults.** Paths are relative, without `..` or
  globs, and the most specific one wins. "Never" paths cannot be listed. One invalid
  entry means the defaults apply, with a warning; never "sync everything". A running
  session keeps its scope until the manifest is valid again.
- **A deleted or recreated `workspace/` never empties the container.** A session is tied
  to the folder it was created on. If that folder was deleted, even if it exists again,
  the next command starts a fresh session, which copies the files back.
- **One folder per agent.** When the agent syncs from another folder, commands here
  fail and name it. `cinna dev` moves the sync here.
- **Quitting `cinna dev` loses nothing.** It syncs once more and ends the session. If
  that is not possible (the container is suspended), the session stays paused.
- **A scope change deletes nothing.** The old session is flushed and replaced. A path
  that stops syncing stays on both sides. A path that starts syncing is copied where
  it is missing, and becomes a conflict where both sides differ. So an old local copy
  can bring back a file that was deleted in the container.
- **The size guard runs before a session is created or resumed.** It names the
  smallest path that explains the size and syncs the rest. A held-back folder is
  released only under 100 MB (a file under 50 MB), so hovering at the limit changes
  nothing, and only once no old local copy is left, which would undo a cleanup in the
  container. `free-space` removes such copies. A folder named under `auto` is included whatever its size; single files
  over 100 MB never sync live.
  - It does not watch a running session: a folder that grows meanwhile syncs until
    the next pause. If it grew while paused, the old session finishes syncing it once
    before it is held back, because only a completed sync keeps your other edits free
    of false conflicts.
- **Cleanup deletes only what the container has or had.** `free-space` removes a local
  file when the container has the same content, no session covers the path, and git
  does not track it. A file that differs goes only if it is still exactly what both
  sides had when its folder left live sync, such as an old log the agent kept writing
  to. Without a record of that it is kept and listed; a folder that stopped syncing
  while no session existed has none. `unsync --delete-files` applies the same rule and refuses with
  `unsynced_changes` on a failed flush, a conflict, a file that exists only here,
  unpushed commits or a nested git repository, and refuses while `cinna dev` is open.
- **One command at a time per agent.** Commands that create, resume or replace a
  session wait for each other.
- **Older servers.** No idle pause; the tunnel wakes the container as before. The
  first clone downloads everything and filters on extract, with the same result.
  `ls` / `get` / `put` say "needs a newer server", and the size guard is skipped with
  a warning. A container with an older core needs `cinna agent rebuild-env`, which the
  warning names. `sync scope` works with both.
- **What this computer cannot hold stays in the container.** On macOS and Linux that is
  nothing. On Windows, it is a name that ends in a dot or space, and, without Windows
  developer mode, every symlink. Both are
  ignored by Mutagen on both sides, so nothing is renamed or deleted in the container,
  also for names created later. Without the rule Windows drops the last character and
  Mutagen carries that over as a rename, and a symlink that cannot be created makes
  Mutagen retry without end.
  - The container is asked for such paths when a session is created or resumed and on
    `sync push` / `pull`. `sync status` and `doctor` show the last answer.
  - Switching developer mode on or off replaces the session, as a scope change does.
    An administrator's right to create symlinks does not count, because the daemon may
    run without it.
  - A file in the container that is replaced by a symlink is no longer synced.
- **What could not be read or written is said, on every system.** `sync status` and
  `doctor` list each path with its side and the reason; `sync sessions --json` has them in
  `problems`. `push`, `pull` and `exec` warn.
- **A file that is open in a program (Windows) can keep its old content here.** Commands
  warn, and `sync status` names the file. Closing it is not enough: the container's
  version arrives with the next sync command.
- **Names that differ only in case** (`Read.txt` and `read.txt`) are one file on Windows
  and on most Macs. One of them arrives, the other is reported, and both stay in the
  container.
- **The executable bit travels between macOS or Linux and the container. Windows has
  none.** A script created there arrives without it, and renaming an executable script
  there removes it. Editing one keeps it. Use `sh run.sh`, not `./run.sh`.
- **Line ends are never changed.** A `.sh` file saved with CRLF, as Windows editors and git
  for Windows may do, fails in the container.
- **Nothing starts sync after a restart of the computer.** The next command that syncs
  resumes the session and carries over the edits made meanwhile.
- **Known limit: local changes to ignored files keep a session open on a Mac.**
  Mutagen's macOS watcher starts a small sync cycle for every file event, ignored or
  not. Changes to ignored files in the container cause no traffic.
- **Some paths never sync, in either direction.** The workspace's top-level
  `credentials/` (backend-managed, regenerated in the container on every env
  restart), and at any depth `node_modules/`, `.venv/`, `.cinna/`, `__pycache__/`,
  `.mypy_cache/`, `.pytest_cache/` and `.DS_Store`, plus VCS folders. The initial
  clone leaves the same paths out (except VCS folders). The list is fixed; a
  `mutagen.yml` in the workspace has no effect. Reach `credentials/` with
  `cinna exec`.
- **Deleting a folder can park a conflict.** When the container's copy of the
  deleted folder still holds an ignored one (typically `__pycache__/`), Mutagen
  refuses to remove it and reports a conflict on the folder.
  `cinna sync resolve --prefer local` removes it.
- **Sessions from before the list are replaced on first use.** Up to cinna-cli
  0.8.0 the list was never applied. `cinna dev`, `sync push`/`pull` (and every
  other command that ensures a session) and `cinna doctor` flush such a session,
  terminate it, create a new one, check the new one has the list, and only then
  remove the local `workspace/credentials/`. Nothing is deleted in the container.
  - A session from then that cannot finish the flush (halted, disconnected) is left
    as it was and the command fails with the reason.
  - The platform never pauses such a session for being idle. One paused by
    `cinna sync stop` or by hand is resumed, flushed and replaced, so edits made
    meanwhile arrive as plain changes. It is not resumed when something it syncs but
    the current scope does not (`credentials/`, or `app-data/` for a 0.8.1 session)
    was deleted locally since, when `workspace/` was replaced, or when its history
    cannot be read: the container would lose files. The command then says why.
    Put the files back, or let `cinna doctor` end the session.
  - Open conflicts do not block it; the new session reports them again. The local
    `credentials/` stays, with a warning, when the container may not have all of
    it: a conflict or problem inside it, more conflicts than Mutagen lists, or
    files that changed after the flush. It also stays when git tracks files in it.
  - If the new session cannot be created, `credentials/` stays and the next run
    finishes the job.
  - Without an old session to flush there is no proof the container has the same
    files, so an existing local `credentials/` stays. It no longer syncs;
    [Doctor](../doctor/doctor.md) offers to remove it.
- **Transparent recovery.** A stale shared daemon (wrong `MUTAGEN_SSH_PATH`) is
  bounced and retried once; a still-waking environment (WebSocket close `1013`) is
  retried with backoff before a friendly "environment still waking" error.
- **A replaced container reconnects at once.** Restarting or rebuilding the
  environment kills the remote Mutagen agent ("unexpected EOF"). Mutagen only
  retries on its own backoff, and until then a flush fails with "session is not
  currently able to synchronize". Every flush (`sync push`/`pull`, the flush
  before a `cinna dashboards` read, `agent sync`, `agent import`, `git checkout
  --reload`) now forces a reconnect (`mutagen sync resume`), waits up to 90 s for
  it, and flushes again. If the sync tunnel refuses the token (HTTP 401/403) in an
  account-managed workspace, the agent's token is re-minted through the account,
  as `cinna doctor` does, and the reconnect is tried once more. A session that
  still can't connect fails with one sentence naming its state and last error.
  `cinna agent restart-env` / `rebuild-env` reconnect this machine's session
  themselves once the environment is back. While Mutagen reconnects, `status`
  reads `disconnected`, not `error`.
- **Without Mutagen a command that needs it says how to install it** and exits 1, or
  names a wrong `CINNA_MUTAGEN_BIN`. `exec` and `chat` need it only when this machine
  has a session for the agent. `cinna sync sessions` gives an empty list when there is no
  such program, and `cinna list` shows no sync state. `cinna disconnect` and
  `disconnect-all` need it only for a folder that has a session, and keep that folder.

## Architecture overview

```
cinna sync <verb> ──► sync_session.py ──► mutagen CLI ──► Mutagen daemon (shared)
                                                              │ MUTAGEN_SSH_PATH
                                                              ▼
                                                   ~/.cinna/mutagen-ssh/ssh (symlink;
                                                              │   Windows: a copy, ssh.exe)
                                                              ▼
                                                       cinna-sync-ssh shim
                                                              │ WebSocket (JWT)
                                                              ▼
                                       platform /sync-stream ─► container mutagen-agent
                                       local workspace/  ◄──────►  /app/workspace
```

## Integration points

- **Git Versioning** ([../git_versioning/git_versioning.md](../git_versioning/git_versioning.md)) —
  the orthogonal second layer on the same folder. Mutagen ignores `.git`;
  `cinna git pull` / `link` refuse while a session from 0.8.0 or older exists;
  `cinna git checkout --reload` rides this sync to make a restored version live.
- **Remote Exec** — `cinna exec` runs commands in the same `/app/workspace` Mutagen
  mirrors into, so a synced edit is immediately executable; local-wins conflict
  resolution also deletes remote losers through `cinna exec rm`.
- **Doctor** — `cinna doctor` reconciles the registry against the Mutagen daemon and
  terminates stalled/orphaned `cinna-*` sessions; it lists paths that do not sync, and replaces sessions that lack
  the never-synced list.
- **Account workspace** — every `cinna sync` subcommand takes `--agent <ref>` to
  target a synced child from the account root, like `cinna exec --agent`.

Implementation: see [live_sync_tech.md](live_sync_tech.md). Real-usage e2e test
scenarios: see [live_sync_acceptance.md](live_sync_acceptance.md).
