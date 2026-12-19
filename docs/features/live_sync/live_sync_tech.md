# Live Sync — Technical Reference

Implementation of [live_sync.md](live_sync.md). cinna-cli is a Python CLI; all
logic lives in `src/cinna/`, tests in `tests/`.

## File locations

- `src/cinna/sync_session.py` — the Mutagen wrapper: session lifecycle
  (`start`/`ensure_session`/`stop`), status mapping, `flush`, conflict listing and
  resolution, the SSH-shim directory materializer, and daemon env construction.
- `src/cinna/sync_ssh_shim.py` — `cinna-sync-ssh`, the SSH-style transport shim that
  bridges Mutagen to the platform `/sync-stream` WebSocket.
- `src/cinna/platform_compat.py` — everything that differs between Windows and POSIX,
  and the only module that checks the OS: file locks (`fcntl.flock` / `LockFileEx`),
  the `ssh` launcher, detached children, names and symlinks Windows cannot hold,
  archive path checks, deleting read-only files. Import-light for the shim. Rules and
  reasons: `docs/development/cross_platform.md`.
- `src/cinna/sync_scope.py` — the classes, the manifest's `sync` section, the pattern
  list, `Matcher` (Mutagen's ignore rules in Python) and the size guard.
- `src/cinna/sync_state.py` — per-agent lock, the `cinna dev` marker, `last_sync_at`.
- `src/cinna/sync_files.py` — `ls` / `get` / `put`, the scope editor, `free-space`, the
  checks behind `unsync --delete-files`.
- `src/cinna/sync_overview.py` — `sync sessions` / `stop`, `account synced-agents`.
- `src/cinna/mutagen_files.py` — reads Mutagen's session and archive files (protobuf,
  0.18): `has_old_session()`, `archive()`, `missing_locally()`.
- `src/cinna/mutagen_names.py` — binary, data directory, session name, saved-session
  lookup; import-light for the shim and the polled command.
- `src/cinna/mutagen_runtime.py` — detect/install Mutagen and gate startup on the
  platform's version pin.
- `src/cinna/sync.py` — tarball/zip extraction used **only** for the initial clone
  (`GET /workspace`); continuous sync is entirely Mutagen. `skip` is the clone's
  filter; `improve.py` and `account.py` extract without it.
- `src/cinna/sync_tui.py` — the Textual TUI attached by `cinna dev` (Sync / Details /
  Conflicts tabs).
- `src/cinna/main.py` — the `cinna sync` command group, plus `cinna dev` / `cinna
  redev` which drive the foreground session.
- Tests: `tests/test_sync_session.py` (lifecycle, status mapping, conflict
  extraction/resolution, retry-on-stale-daemon, retry-on-waking-env, flush),
  `tests/test_sync_ssh_shim.py` (argv parsing, agent-id extraction, ws-url derivation,
  credential resolution precedence), `tests/test_mutagen_runtime.py` (version parse,
  detect, version-pin gating), `tests/test_sync.py` (initial-clone extraction +
  path-traversal/symlink/size guards), `tests/test_sync_migration.py` (ignore flags,
  clone filter, migration order and every refusal),
  `tests/test_sync_session_real_mutagen.py` (the same against a real Mutagen with its
  own daemon and two local folders; skipped when Mutagen is missing),
  `tests/test_sync_lifecycle_real_mutagen.py` (pause, resume, scope changes, parallel
  commands and cleanup through the real shim and a real agent, with
  `tests/fake_core.py` as the platform), `tests/test_sync_scope.py`,
  `tests/test_sync_files.py`, `tests/test_not_syncing.py`,
  `tests/test_platform_compat.py`, `tests/test_sync_overview.py`, `tests/test_sync_tui.py`.

## Command surface

Each `cinna sync` verb → its handler in `src/cinna/main.py`:

- `cinna sync status` → `src/cinna/main.py:sync_status()`
- `cinna sync conflicts` → `src/cinna/main.py:sync_conflicts()`
- `cinna sync push` → `src/cinna/main.py:sync_push()`
- `cinna sync pull` → `src/cinna/main.py:sync_pull()`
- `cinna sync resolve` → `src/cinna/main.py:sync_resolve()`
- `cinna sync ls` / `get` / `put` → `src/cinna/main.py:sync_ls()` / `sync_get()` / `sync_put()`
- `cinna sync scope` → `src/cinna/main.py:sync_scope_cmd()`
- `cinna sync sessions` / `stop` → `src/cinna/main.py:sync_sessions()` / `sync_stop()`
- `cinna account synced-agents` → `src/cinna/main.py:account_synced_agents()`
- `cinna agent free-space` → `src/cinna/main.py:agent_free_space()`
- `cinna agent unsync --delete-files` → `src/cinna/account.py:run_agent_unsync()`

With `--json` the result is the last stdout line (`{"result": "ok", …}` or
`{"result": "error", "code", "detail"}`); progress lines may come before it.

Related foreground commands: `cinna dev` → `src/cinna/main.py:dev()`, `cinna redev`
→ `src/cinna/main.py:redev()` (both via `src/cinna/main.py:_run_dev_session()`).
Every `sync` subcommand resolves its target through
`src/cinna/main.py:_resolve_sync_target()` (current workspace, or an account-root
child via `--agent`).

## Key functions & flow

### Session lifecycle (`src/cinna/sync_session.py`)

- `session_name(agent_id)` — `cinna-<first 8 hex of agent id>`; one stable session
  per agent.
- `start(config, workspace_root)` — the foreground owner. Sets the `cinna dev` marker,
  then takes over a session on this folder with a pause and resume, so that the new
  tunnel announces `foreground`. A session on another or a replaced
  folder is terminated and created afresh.
- `ensure_session(config, workspace_root)` — the headless counterpart. Under
  `locked()`: `wake()`, then `_ensure_locked()` creates, resumes or re-scopes.
- `require_connected(config, workspace_root)` — called first under the lock by `start`,
  `ensure_session`, `free_space`, doctor's token and session repairs and `ensure_mutagen_ready()`. Raises
  `not_connected` when the folder's config is gone or names another agent, as after a
  `disconnect` that the command waited for. Takes over the token of the folder's config.
- `locked_to_remove(config)` — the same lock for commands that remove the config. They
  hold it until config and registry entry are gone.
- `sync_now()` — `ensure_session()` plus `flush()`. `sync_before_run()` wraps it for
  `exec` and `chat`: only when `has_saved_session()` finds the session in Mutagen's
  files, output on stderr, any failure raised.
- `wake(config, workspace_root)` — `POST …/wake`; re-mints a refused token through the
  account; a 404 means an older server.
- `_check_sizes()` — `measure_held()` (core's folder sizes through
  `sync_scope.choose_held()`) plus `big_local_files()`, saved to
  `.cinna/sync/held-back.json`.
  Used by `cinna sync push`/`pull` so a scripted builder reuses a live `cinna dev`
  session and leaves a detached one persisting in the daemon.
- `_create_session(config, workspace_root)` — builds the OpenSSH-style remote URL
  `cinna@cinna-agent-<agent_id>:/app/workspace` <!-- nocheck --> and runs
  `mutagen sync create --name … --sync-mode=two-way-safe --ignore-vcs` plus one
  `--ignore` per `Scope.patterns` entry, the `cinna-scope` label with
  `Scope.digest`, and `--max-staging-file-size`. Retries
  transparently on a stale daemon and on a still-waking env (see guardrails).
- `flush(config, timeout, workspace_root=None)` — `mutagen sync flush <session>`;
  blocks until the cycle settles. Parked conflicts do **not** fail the flush (they
  surface in the returned status); only a genuine transport/session error raises.
  A stderr in `_RECONNECTABLE_FLUSH_ERRORS` ("not currently able to synchronize",
  "synchronization failed while waiting for flush response") means the session
  lost its remote: `heal_session()`, then one more flush. `strict=True` raises on
  every non-zero exit.
- `migrate_session(config)` — replaces a session whose ignore list or `cinna-scope`
  label is out of date. Refuse a halted session; resume a paused one unless
  `_why_not_resume()` objects, and pause it again if the flush fails; strict flush (up to
  three, until `credentials_fingerprint()` is the same before and after); re-read the
  session (same identifier, both ends connected, no `lastError`); write the cleanup
  marker unless `_unsynced_credentials()` names something; terminate by identifier;
  `_create_session`; `finish_credentials_cleanup()`. Uses the session's own
  `alpha.path`, not the caller's folder.
- `_why_not_resume(session)` — compares the session's archive (what both sides last had)
  with the local folder. Checked by `_resume()` and `reconnect()` for paused sessions.
  Without a `cinna-root` label the folder's creation date decides whether it was
  replaced; on Linux, which has none, more than half of the files missing does.
- `_record_synced_copies()` — before a replacement ends the old session, saves the
  archive's SHA-1 of every file that leaves live sync. `sync_files._why_keep()` reads it.
- `finish_credentials_cleanup(config, workspace_root)` — the only place that deletes
  the local `credentials/` during a migration. Needs the marker, a session on this folder, nothing from
  `sessions_carrying_credentials()`, an unchanged fingerprint, and no git-tracked file. Also called by
  `start` / `ensure_session`, which is how an interrupted migration finishes.
- `clone_patterns(config, workspace_root, scope)` — asked by
  `src/cinna/bootstrap.py:clone_workspace()` before the clone. See the guardrail
  below.
- `reconnect(config, timeout=RECONNECT_TIMEOUT)` — `mutagen sync resume <session>`
  restarts a running session's loop (an immediate reconnect instead of Mutagen's
  backoff), then polls `status()` until `connected`, stopping early on
  `_auth_refused()` (HTTP 401/403 in `lastError`, as the shim reports a refused
  WebSocket upgrade).
- `heal_session(config, workspace_root)` — `reconnect()`; on an auth refusal in an
  account-managed workspace (`doctor._account_root_for()`), re-mint through
  `doctor._make_remint()`, put the new token into `config`, and reconnect again. Returns
  `(status, config)`. Callers pass `workspace_root` so the re-mint can happen:
  `main.sync_push()` / `sync_pull()` / `git_checkout()`,
  `account._establish_sync_session()`, `local_import._push_workspace()`,
  `dashboards.flush_local_changes()`.
- `stop(config)` / `terminate_named(name, config)` — terminate this agent's session /
  an arbitrary named session (the latter for `cinna doctor`, which has no per-agent
  config). `stop()` raises when Mutagen refuses; a missing session is fine.
- `end_session(config, folder)` — `stop()` with proof, before a caller deletes the config
  or files: raises `session_active` unless no session of the agent, and none that covers
  `folder`, is left. When Mutagen gives no answer, `mutagen_names.may_have_session()`
  reads its saved sessions, and what can't be read counts as a session.
- `list_all_sessions(config)` returns the whole daemon inventory.
- `run_foreground(config, workspace_root)` — attaches `src/cinna/sync_tui.py:run_tui()`
  and terminates the session on exit so sync doesn't outlive the TUI.

### What does not sync (`src/cinna/sync_session.py`, `src/cinna/sync_scope.py`)

- `problems(session)` — Mutagen's `scanProblems` and `transitionProblems` of both sides as
  rows (`side`, `kind`, `path`, `error`); the ones Mutagen only counts are one row with a
  `count`. `describe_problem()` makes the sentence for `sync status` and `doctor`.
- `check_unstorable(config, workspace_root)` — asks the container, in one exec of
  `_UNSTORABLE_SCRIPT`, for names and symlinks this computer cannot hold, because Mutagen
  does not list what it ignores. After a session is created or resumed and on
  `sync push` / `pull`. It returns at once where everything can be stored, and a failure
  never stops a sync.
- `sync_scope.load_unstorable()` / `save_unstorable()` / `describe_unstorable()` — the last
  answer, kept for `sync status`, `doctor` and `sync sessions`.

### Status mapping (`src/cinna/sync_session.py`)

- `status()` / `_to_status()` — map Mutagen's JSON onto the `SyncStatus` dataclass.
  `base_status()` strips the side suffix (`staging-beta` → `staging`); the watching/
  scanning/staging/… family collapses to `connected`. Pending counts come from
  `alpha.stagedChanges` / `beta.stagedChanges`; conflict count from `conflictCount`
  or `len(conflicts)`. `state == "missing"` when no session exists. `connecting-*`
  maps to `disconnected` even with a `lastError` (Mutagen is retrying), so only a
  session that isn't reconnecting reads as `error`.
- `_list_sessions()` — `mutagen sync list --template '{{json .}}'` (Mutagen 0.18.x has
  no `--json` flag); tolerant of `null`/list/dict shapes. `_find_session()` matches by
  `name`/`identifier` suffix.

### Conflicts (`src/cinna/sync_session.py`)

- `daemon_conflict_paths(config)` → `extract_conflict_paths(session)` — flatten the
  session's `conflicts[]` (`alphaChanges`/`betaChanges` paths, falling back to the
  conflict `root`). This is the authoritative source `cinna sync conflicts` uses, so
  it agrees with the status count.
- `src/cinna/main.py:_print_conflict_diffs()` — `cinna sync conflicts --diff`:
  `_remote_file_facts()` runs `_REMOTE_FACTS_SCRIPT` once through
  `PlatformClient.stream_exec` (`python3 -c <script> <paths…>`, quoted with
  `shlex.join`) and parses its single JSON stdout line into per-path
  `{exists, size, sha256, text?}`; `_local_file_facts()` computes the same for the
  local copy; `_conflict_verdict()` names identical / one-sided copies; text at or
  under `_CONFLICT_TEXT_LIMIT` gets a `difflib` unified diff capped at
  `_CONFLICT_DIFF_LINES`. A failed exec returns `None` and only the local side is
  printed.
- `src/cinna/main.py:_report_flush()` — the shared ending of `sync push` / `pull`:
  "Sync settled" only with zero conflicts; otherwise a warning naming the count,
  `cinna sync conflicts --diff`, and the `--force` direction.
- `resolve_conflicts(config, workspace_root, prefer, remote_delete=…)` — the
  delete-loser + `mutagen sync reset` recipe applied to all conflicted paths per
  round (`_REDEV_MAX_ROUNDS = 3` rounds for daemon settle): `prefer="remote"` moves
  each local copy into `.cinna/sync/resolve-backup/<ts>/`; `prefer="local"` calls
  `remote_delete(relpath)` (requires the callable) to remove the remote loser. Returns
  `resolved` / `remaining` / `backup_dir`.
- `resolve_startup_conflicts_favor_remote(...)` — the `cinna redev` variant; backs up
  to `.cinna/sync/redev-backup/<ts>/`.
- `_wait_until_settled(config, …)` — blocks until status is `watching` with evidence a
  cycle ran (`successfulCycles >= 1` or a populated `conflicts[]`); rejects a paused
  session; `require_cycle=False` after a `reset` (which can clear the cycle counter).
- `list_conflicts()` / `resolve_conflict()` / `group_conflicts()` — the legacy
  disk-walk for `*.conflict.<side>` files; retained only as the documented fallback
  (two-way-safe doesn't write them) and **not** wired into a live path.

### The SSH shim (`src/cinna/sync_ssh_shim.py`)

- `main()` — parse argv → host → agent id, resolve credentials, derive the ws URL,
  send the preamble, pump bytes.
- `_parse_argv(argv)` — OpenSSH-tolerant: strips value-taking flags (`-p`, `-i`, `-o`,
  `-l`, `-F`), honors `--`, returns `(host, remote_command_tokens)`.
- `_extract_agent_id(host)` — accepts `user@cinna-agent-<id>` or bare
  `cinna-agent-<id>`.
- `_ws_url(platform_url, agent_id)` — http→ws / https→wss; preserves a path prefix;
  builds `…/api/v1/cli/agents/<id>/sync-stream`.
- `_StdinReader` — reads stdin with `os.read` in a thread on every system, because Windows
  cannot connect a pipe to the event loop. Its queue is bounded, so a slow WebSocket still
  slows Mutagen down. `platform_compat.plain_reads()` prepares the pipe.
- `_use_saved_mutagen_path()` — sets `CINNA_MUTAGEN_BIN` from
  `~/.cinna/mutagen-ssh/mutagen-path` <!-- nocheck --> when the daemon's own value is
  missing or stale.
- `_resolve_credentials(agent_id)` — **registry first** (`config.lookup_agent_registry`,
  re-read every call so token rotations take effect), env fallback **only** when no
  registry entry, gated by a `CINNA_AGENT_ID == argv agent_id` match to prevent
  cross-agent leakage.
- `_pause_and_wait()` — on close `4408` / `4409`, start a detached
  `mutagen sync pause` and keep the pipes open until it lands (10 s at most).
- `_dev_is_gone()` — a foreground tunnel checks every 30 s and ends itself when the
  `cinna dev` marker is gone, no data passed for 30 s, no command holds the session
  lock, and Mutagen is `watching`. Mutagen then reconnects as background.
- `_sync_headers()` — leaves out `pause` while `has_old_session()` finds a session
  without the never-synced list.
- `_run(ws_url, token, preamble, agent_id)` — connect with `Authorization: Bearer
  <token>`, `X-Cinna-Sync-Caps: pause` and `X-Cinna-Sync-Mode`,
  send `{"remote_command": [...]}` as the first frame, then pump stdin→WS and
  WS→stdout concurrently, exiting on `FIRST_COMPLETED`.

### Mutagen runtime gating (`src/cinna/mutagen_runtime.py`)

- `src/cinna/sync_session.py:_run_mutagen()` — raises `MutagenNotFoundError` when the
  program is missing, and `query_sessions()` lets it through: it is not "the daemon did
  not answer". Callers that can do without (`clone_patterns()`, the git guard, the check of
  leftover `credentials/`) catch it. It is a `CinnaExit`, not an `OSError`.

- `detect_local_mutagen()` — `shutil.which("mutagen")` + `mutagen version`, parsed by
  `_parse_mutagen_version()`.
- `fetch_required_mutagen(client, agent_id)` — `GET /sync-runtime` → version + agent
  sha256 + platform API version.
- `ensure_mutagen_ready(...)` — install prompt if missing; on a **minor**-version
  mismatch refuse (interactive: confirm; non-interactive: raise
  `MutagenVersionMismatchError`); a **patch**-level mismatch only warns. On success,
  persists `mutagen_version` + `last_sync_runtime_check_at` to `.cinna/config.json`.

## Config & registry

- `src/cinna/sync_scope.py:Scope` — `patterns` is the one list behind the `--ignore`
  flags, core's `exclude=` and the extract filter. `NEVER_SYNC` comes last, so no
  re-include can win over it; `has_never_sync()` checks that order in the session JSON.
- `.cinna/sync/held-back.json` — the size guard's last verdict.
- `.cinna/sync/synced-copies.json` — `{path: SHA-1}` of files that left live sync.
- `~/.cinna/sync/` — per agent: `.lock`, `.dev` (the marker) and `.json`
  (`last_sync_at`).
- The old list: `mutagen.yml` is no
  longer written; existing files are left alone and have no effect.
- `.cinna/sync/credentials-cleanup.json` — the migration's marker: a fingerprint of
  names, sizes and mtimes under `workspace/credentials/`, never contents. Removed once
  the cleanup has decided.
- `.cinna/config.json` — `mutagen_version` and `last_sync_runtime_check_at` (the
  cached version-pin check), via `src/cinna/config.py:save_config()`.
- `~/.cinna/agents.json` (runtime state) — written by
  `src/cinna/config.py:upsert_agent_registry()` (`start`/`ensure_session` call it),
  read by `src/cinna/config.py:lookup_agent_registry()` from the shim. Holds
  `platform_url`, `cli_token`, `workspace_path`; `0600`.
- `~/.cinna/agents.lock` (runtime state) — held while `agents.json` is read, changed
  and written back, so that commands at the same time lose no entry. A damaged
  `agents.json` is the error `registry_unreadable` and is never overwritten.
- `.cinna/sync/unstorable.json` — what `sync_session.check_unstorable()` last found in
  the container that this computer cannot hold.
- `~/.cinna/mutagen-ssh/mutagen-path` — where `mutagen` is, for a shim whose daemon has
  neither `CINNA_MUTAGEN_BIN` nor the user's PATH.
- `~/.cinna/mutagen-ssh/ssh` — a symlink to the installed `cinna-sync-ssh` (on Windows a
  copy, `ssh.exe`; a running one is replaced by a later command), made by
  `src/cinna/sync_session.py:_ensure_ssh_shim_dir()`; `MUTAGEN_SSH_PATH` (set in
  `_mutagen_env()`) points at that **directory** (Mutagen searches it for an exe named
  `ssh`), not the binary.

## External contracts

- **Sync scope and lifecycle:** `POST /api/v1/cli/agents/{id}/wake`, and under
  `/workspace`: `GET ?exclude=`, `GET /entries`, `GET /archive`, `PUT /file`. Coded
  errors are `{"detail": {"code", "message"}}`; an uncoded 404 is an older server.
- **Endpoints:** `GET /api/v1/cli/agents/{id}/sync-runtime` (version pin) and
  `WSS /api/v1/cli/agents/{id}/sync-stream` (the Mutagen tunnel). The shim's first WS
  frame is `{"remote_command": ["mutagen-agent", …]}`; the platform proxies to the
  container's `/sync/exec` and byte-pumps both ways. See the "Sync Transport" section
  of `docs/README.md` for the full wire path.
- **Mutagen** (user-installed binary on `PATH`): invoked via
  `src/cinna/sync_session.py:_run_mutagen()` with the env from `_mutagen_env()`. Relied
  -on invariants: OpenSSH-style `host:path` parsing (not `ssh://`), so the remote URL's
  first `:` resolves correctly and the shim sees `cinna-agent-<id>` as the host;
  `--template '{{json .}}'` for JSON; `two-way-safe` does not write `.conflict.<side>`
  files; `sync reset` re-bases a session with no common ancestor so a one-sided
  survivor propagates.
- **The container path** `/app/workspace` <!-- nocheck --> is the fixed bind-mount;
  `mutagen-agent` resolves it absolutely (not relative to cwd).

## Edge cases & guardrails (preserve these)

- **Never resume or flush a session whose local folder was replaced.**
  `_must_not_run()` compares the `cinna-root` label with `workspace/.cinna/root-id` <!-- nocheck -->
  (never synced, gone with the folder) and counts halted sessions. Mutagen's own root
  checks miss a folder that was recreated with a few subfolders.
- **A half-done replacement leaves `~/.cinna/sync/<agent>.wanted`**, so that `exec` does
  not read "no session" as "nothing to sync".
- **`cinna dev` drops its marker under the session lock** and holds that lock until the
  session has ended. Otherwise the tunnel could end itself during the last flush.
- **File dates do not prove an old copy.** The agent keeps writing its logs, so the
  container's file is newer than a local edit too. Only the recorded content counts.
- **Strip `MUTAGEN_PROMPTER` before running mutagen from the shim.** Mutagen sets it
  for its ssh child, and a `mutagen` that inherits it acts as a password prompter.
- **The shim must not exit before the pause lands**, or Mutagen reconnects first. A
  pausing Mutagen waits for a poll answer that cannot come, so the shim leaves once
  Mutagen writes to it again (after 1.5 s).
- **An auto path in an on-request folder needs `/a/*` plus `!/a/b` on every level.**
  Mutagen does not enter an ignored folder. `--ignore` is parsed as CSV, hence
  `_ignore_flag()`.
- **Files over the staging limit are ignored, not only capped.** Mutagen transfers up
  to the limit before it refuses, on every cycle.
- **`sync sessions` sets `MUTAGEN_DISABLE_AUTOSTART=1`.** A starting daemon resumes
  every saved session.
- **`start` and `ensure_session` both reuse.** `cinna sync push`/`pull` must not kill
  a live `cinna dev` session, and `cinna dev` must not drop a paused session's history.
  (`tests/test_sync_session.py:test_ensure_session_reuses_existing` /
  `test_ensure_session_creates_when_missing`.)
- **Never delete a never-synced path locally while a session without the list
  exists.** The deletion reaches the container. Hence the order in `migrate_session()`,
  and "no old session found" is never a reason to delete.
  (`tests/test_sync_migration.py`.)
- **A filtered clone under an old session is the same deletion.** When such a session
  is registered on the clone's folder, `clone_patterns()` terminates it if the
  folder is gone or empty (nothing left to flush), and otherwise leaves out only what
  that session ignores. Everything is extracted when the daemon cannot be asked.
  (`test_clone_into_a_deleted_folder_ends_the_old_session_first`,
  `test_clone_leaves_out_only_what_a_leftover_session_ignores`.)
- **Mutagen lists ten conflicts and counts the rest** in `excludedConflicts`
  (`excludedScanProblems` / `excludedTransitionProblems` for problems). An empty match
  in the list is no proof when that count is set.
- **Tests never reach the real daemon.** `tests/conftest.py:no_real_mutagen_daemon()`
  points `MUTAGEN_DATA_DIRECTORY` at an impossible path.
- **Stale-daemon retry.** A daemon started with a broken/old `MUTAGEN_SSH_PATH` fails
  `sync create` with "unable to locate command"; `_create_session` detects the marker,
  bounces the daemon once (`_restart_daemon`), and retries.
  (`test_start_retries_after_stale_daemon`.)
- **The daemon must not hold an agent's folder.** It keeps the folder of the command that
  started it, and Windows does not delete the current folder of a process. So there every
  `mutagen` command runs from the home folder (`src/cinna/platform_compat.py:mutagen_cwd()`).
  A daemon that an older cinna-cli started holds its folder until it ends.
  (`tests/test_platform_compat.py:test_mutagen_never_starts_in_an_agents_folder_on_windows`,
  `tests/test_sync_lifecycle_real_mutagen.py:test_the_daemon_does_not_hold_the_folder_it_was_started_from`.)
- **Waking-env retry.** A suspended env closes the WS with `1013` ("try again later");
  `_create_session` retries with `_WAKING_RETRY_DELAYS_SECONDS` backoff, terminating
  the half-registered session between attempts, then raises a friendly error.
  (`test_start_retries_when_agent_env_waking_then_succeeds`,
  `test_start_gives_up_with_friendly_error_after_max_waking_retries`.)
- **Shim never trusts daemon env for identity.** Registry-first with the
  `CINNA_AGENT_ID` match guard is what keeps concurrent multi-agent sync correct.
  (`test_resolve_credentials_registry_wins_over_env`,
  `test_resolve_credentials_env_fallback_when_registry_empty`,
  `test_resolve_credentials_unknown_agent_exits`.)
- **`MUTAGEN_SSH_PATH` is a directory, not a binary.** Pointing it at the shim exe
  yields "unable to identify 'ssh' command"; `_ensure_ssh_shim_dir` materializes a dir
  holding an `ssh` launcher. (`test_mutagen_env_points_at_shim_dir_not_file`.)
- **Conflicts come from daemon JSON, not disk.** `two-way-safe` writes no
  `.conflict.*` files, so `cinna sync conflicts` must source from `conflicts[]` to
  match the status count. (`test_daemon_conflict_paths_sources_from_json`.)
- **Losers are backed up, never deleted.** Remote-wins resolution moves local copies
  to `.cinna/sync/…-backup/<ts>/`; unremovable losers land in `remaining`.
  (`test_resolve_conflicts_prefer_local_failed_delete_stays_remaining`.)
- **Version pin gates startup.** Minor-version mismatch blocks; patch-level only warns.
  (`test_ensure_minor_mismatch_blocks_non_interactive`,
  `test_ensure_patch_mismatch_allowed`.)
- **Initial-clone extraction is hardened.** `src/cinna/sync.py` rejects path traversal,
  symlinks, and files over 100 MB, and on Windows drives (`D:x`), backslashes and names
  that cannot be stored. (`tests/test_sync.py`, `tests/test_not_syncing.py`.)
- **Ignore rules for this computer stay out of `exclude=`.** `Scope.excludes()` drops
  `platform_compat.CHANGED_NAMES`; the extraction skips those names.
  (`tests/test_not_syncing.py:test_the_scope_ignores_changed_names_and_does_not_tell_the_server`.)
- **Symlinks must not reach Mutagen where they cannot be created**, or it retries 4 to 5
  times a second without end. `_create_session()` passes `--symlink-mode=ignore`, and
  `Scope.digest` includes the right, so a change of developer mode replaces the session.
  (`tests/test_sync_lifecycle_real_mutagen.py:test_symlinks_stay_in_the_container_when_they_cannot_be_created`,
  `test_a_changed_symlink_right_replaces_the_session`.)
- **The launcher is replaced in one step, and never written through.** The daemon may start
  it at any moment, and on macOS and Linux it is a link to the installed
  `cinna-sync-ssh`: writing into it would overwrite the install. A running `ssh.exe` can
  be neither overwritten nor renamed, so the old copy stays until a later command.
  (`tests/test_platform_compat.py`; `scripts/check_upgrade.py` covers upgrades.)
- **`sync sessions --json` is additive.** `problems` (`side`, `kind`, `path`, `error`, and
  `count` for those Mutagen does not list) and `only_in_container` (`path`, `reason`).
- **The session starts on the fresh clone.** `src/cinna/account.py:_establish_sync_session()`
  runs `ensure_session` + `flush` at the end of `run_agent_sync()`, before any edit,
  so Mutagen has a common ancestor; without it `two-way-safe` treats every file
  edited before the first push as a both-sides conflict. Failure is a warning, never
  a failed sync. (`tests/test_account.py:test_agent_sync_starts_the_sync_session_on_the_fresh_clone`,
  `test_establish_sync_session_failure_names_the_push_to_run_first`.)
- **Never "settled" over conflicts.** `_report_flush()` prints the green line only
  when `conflict_count == 0`. (`tests/test_main.py:test_sync_push_with_conflicts_never_reads_settled`.)
- **`--diff` reads the remote side in one exec and degrades to local-only.** Paths
  travel as separate argv entries through `shlex.join`, so a space never splits one;
  a non-zero exit, an `error` event or unparseable stdout yields `None` rather than a
  crash. (`tests/test_main.py:test_sync_conflicts_diff_compares_both_copies`,
  `test_remote_file_facts_reads_one_json_line_from_exec`,
  `test_remote_file_facts_is_none_when_the_exec_fails`.)
