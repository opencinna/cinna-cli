# Live Sync — Acceptance Scenarios (live e2e)

The catalog of **real-usage scenarios** for an agent doing *integration* testing of
`cinna sync` and the Mutagen transport against a **live** environment — a real
platform backend and a real agent container. These are not unit tests; they exist to
catch what unit tests miss: the daemon being shared across agents, a suspended env
waking mid-handshake, conflicts that only appear when both sides edit the same file,
and backups that must never be silently dropped.

How to use: pick scenarios relevant to the change, run the **Steps** verbatim against
a live env, assert the **Expected**, and watch for the **Watch for** failure modes.
Prefer the multi-agent and conflict scenarios (6–11) on any change to the shim,
session lifecycle, or resolution — that's where the subtle bugs live.

## Preconditions

- A reachable platform (e.g. `http://localhost:8000` backend, `:5173` frontend) with
  an account workspace already set up (`cinna account setup …`), or a setup token for
  `cinna setup`.
- **Editable install** of the CLI under test:
  `python3 -c "import cinna,os;print(os.path.dirname(cinna.__file__))"` must point at
  this repo's `src/cinna`. Confirm `which cinna` and `which cinna-sync-ssh` both
  resolve, and `cinna sync --help` lists `status/conflicts/push/pull/resolve`.
- **At least one** synced agent; ideally **two** (to exercise the shared daemon).
- `mutagen` on `PATH`, at the platform-pinned version (`cinna setup` verifies this).

> Run `cinna` commands from inside the agent's workspace dir, or from the account root
> with `--agent <slug>`. `cinna sync status`/`conflicts` are read-only and safe to run
> alongside a live `cinna dev`; `push`/`pull`/`resolve` mutate sync state.

## Scenario catalog

### 1. Setup establishes a live session

- **Goal:** a fresh checkout is continuously synced.
- **Steps:**
  ```
  cinna setup <token>          # or: cinna agent sync "<Agent Name>"
  cinna sync status
  ```
- **Expected:** status shows session `cinna-<short-id>`, State `connected`, and a
  conflict count of 0. `mutagen sync list` shows the same session.
- **Watch for:** session not created; State stuck `disconnected`/`error`; the session
  name not matching `cinna-` + the first 8 hex of the agent id.

### 2. Edit → sync → run reaches the container

- **Goal:** a local edit is live in the container without an explicit push.
- **Steps:**
  ```
  printf 'print("live-v1")\n' > workspace/scripts/smoke.py
  cinna sync push                     # block until settled
  cinna exec python scripts/smoke.py
  ```
- **Expected:** `cinna sync push` reports "Sync settled (connected)."; exec prints
  `live-v1`. (Exec cwd is the workspace, `/app/workspace`.)
- **Watch for:** the file not present in the container (flush returned before settle);
  push hanging instead of blocking-then-exiting.

### 3. Remote change flows back with `pull`

- **Goal:** a backend/container-side change reaches local disk.
- **Steps:**
  ```
  cinna exec sh -c 'printf "remote-marker\n" > /app/workspace/scripts/from_remote.py'
  cinna sync pull
  cat workspace/scripts/from_remote.py
  ```
- **Expected:** `from_remote.py` appears locally with `remote-marker` after `pull`
  settles.
- **Watch for:** the file never arriving; `pull` failing on a parked conflict instead
  of settling.

### 4. `cinna sync status` reports pending + conflicts honestly

- **Goal:** the status surface reflects real Mutagen state.
- **Steps:** make a quick local edit, immediately run `cinna sync status`.
- **Expected:** a non-zero "Pending → remote" while the cycle is in flight, settling to
  0; conflict count matches `cinna sync conflicts`. When conflicts exist, status prints
  the yellow "your edits are NOT fully live" warning.
- **Watch for:** pending/conflict counts that disagree between `status` and
  `conflicts`; State collapsing watching/staging incorrectly.

### 5. `--agent` targets a child from the account root

- **Goal:** every sync verb works from the account workspace.
- **Steps:** from the account root, `cinna sync status --agent <slug>` and
  `cinna sync conflicts --agent <slug>`.
- **Expected:** both resolve the child workspace and report its session, identical to
  running them inside that agent's dir.
- **Watch for:** `--agent` failing to resolve a deeply nested agent dir; resolving the
  wrong agent.

### 6. Two agents live-sync concurrently on one daemon

- **Goal:** the shared Mutagen daemon serves two agents without cross-leaking
  credentials.
- **Setup:** sync a second agent (`cinna agent sync <id|name>`), both with active
  sessions.
- **Steps:** edit a file in each, `cinna sync push --agent A` and
  `cinna sync push --agent B`; then `cinna exec --agent A …` / `--agent B …` to read
  each back.
- **Expected:** each edit lands in its own container; `mutagen sync list` shows two
  distinct `cinna-*` sessions; neither push touches the other agent.
- **Watch for (the shim's reason for existing):** B's sync authenticating as A because
  the daemon's captured `CINNA_AGENT_ID` is stale — a 403, or B's files landing in A's
  container. The shim must resolve credentials from `~/.cinna/agents.json` keyed by the
  argv agent id, not the daemon env.

### 7. Two-sided edit parks a conflict (not a silent clobber)

- **Goal:** editing the same file on both sides produces a conflict, not data loss.
- **Steps:**
  ```
  # with sync briefly settled, change the SAME file on both ends close together:
  printf 'local-side\n'  > workspace/scripts/both.py
  cinna exec sh -c 'printf "remote-side\n" > /app/workspace/scripts/both.py'
  cinna sync status
  cinna sync conflicts
  ```
- **Expected:** status shows conflict count >= 1 with the "NOT fully live" warning;
  `cinna sync conflicts` lists `scripts/both.py` — a workspace-relative path. <!-- nocheck: illustrative workspace-relative path -->
  Both sides still hold their own content (no `.conflict.*` file is written — two-way-safe).
- **Watch for:** one side silently overwriting the other; `conflicts` showing nothing
  while `status` shows a count (the disk-walk vs daemon-JSON divergence).

### 8. `resolve --prefer local` keeps local, removes the remote loser

- **Goal:** local-wins resolution propagates the local version out.
- **Setup:** the parked conflict from #7.
- **Steps:**
  ```
  cinna sync resolve --prefer local
  cinna sync status
  cinna exec cat scripts/both.py
  ```
- **Expected:** "Resolved 1 conflict(s) in favor of local"; conflict count back to 0;
  the container now holds `local-side`.
- **Watch for:** the remote `rm` failing and the path landing in `remaining`; the
  conflict re-appearing after a couple of cycles (reset not converging).

### 9. `resolve --prefer remote` keeps remote, backs up local

- **Goal:** remote-wins resolution propagates the container version back AND preserves
  the local copy.
- **Steps:** re-create the conflict (#7), then
  ```
  cinna sync resolve --prefer remote
  cinna sync status
  cat workspace/scripts/both.py
  ls .cinna/sync/resolve-backup/*/scripts/
  ```
- **Expected:** conflict count 0; local file now holds `remote-side`; the displaced
  local copy exists under `.cinna/sync/resolve-backup/<ts>/scripts/both.py`, and the
  command printed "Local versions backed up to …".
- **Watch for (the no-silent-loss invariant):** the local version deleted with no
  backup; the backup dir reported but empty.

### 10. `push --force` / `pull --force` clear conflicts in their direction

- **Goal:** the one-shot flush verbs double as directional resolvers.
- **Steps:** create a conflict (#7), then `cinna sync push --force` (local wins) —
  re-create and run `cinna sync pull --force` (remote wins).
- **Expected:** `push --force` resolves toward local then settles; `pull --force`
  resolves toward remote (backing up local) then settles; both end at conflict count 0.
- **Watch for:** `--force` resolving the wrong direction; the flush failing instead of
  settling because a conflict was still parked.

### 11. `resolve` with no session fails loud

- **Goal:** resolving without a running session gives a clear instruction.
- **Steps:** `cinna disconnect` (or ensure no session), then
  `cinna sync resolve --prefer local`.
- **Expected:** a `ClickException` telling the user to start a session with
  `cinna dev` or `cinna sync push` first. Exit non-zero.
- **Watch for:** a stack trace or silent no-op instead of the guidance.

### 12. Suspended env auto-wakes on connect

- **Goal:** a cold agent environment is woken transparently.
- **Setup:** an agent whose env has been idle past the suspend grace (or freshly
  suspended in the UI).
- **Steps:** `cinna dev` (or `cinna sync push`).
- **Expected:** the CLI prints "Agent environment is not ready yet (waking up?).
  Retrying …" one or more times, then the session connects — no raw stack trace.
- **Watch for:** an immediate hard failure on the first `1013` close; the retry never
  terminating the half-registered session (so the retry can't recreate it).

### 13. Mutagen version pin is enforced

- **Goal:** a mismatched Mutagen can't start a silently-broken sync.
- **Steps:** with a Mutagen whose **minor** version differs from the platform pin
  (`GET …/sync-runtime`), run `cinna dev` non-interactively.
- **Expected:** startup is refused with a version-mismatch error. A patch-level-only
  difference instead just warns and proceeds.
- **Watch for:** a minor mismatch slipping through; a patch difference hard-blocking.

### 14. `credentials/` syncs in neither direction

- **Goal:** the backend-managed credentials dir is ignored by the live session.
- **Steps:** `mutagen sync list --long` shows `/credentials/` under the session's
  ignores; create a junk file under `workspace/credentials/` locally and
  `cinna sync push`.
- **Expected:** the junk file does NOT appear in the container; `cinna exec ls
  /app/workspace/credentials` shows only the backend-managed content, and none of it
  appears locally.
- **Watch for:** the local file syncing up and clobbering managed credentials; a
  conflict on a credentials file the user was told never to edit.

### 15. First push after `agent sync` reports no false conflicts

- **Goal:** edits made right after attaching an agent sync as plain changes — the
  regression where the first `sync push` reported the two edited files as
  conflicts although the remote copies were untouched originals.
- **Setup:** an agent not yet synced on this machine (`cinna agent unsync <slug>`
  first if needed), from the account root.
- **Steps:**
  ```
  cinna agent sync <agent>                 # prints "Sync session started"
  cinna sync status --agent <slug>         # State: connected (not "missing")
  echo "# edit" >> agents/<slug>/<subdir>/workspace/docs/WORKFLOW_PROMPT.md
  echo "x = 1"  >  agents/<slug>/<subdir>/workspace/scripts/new_file.py
  cinna sync push --agent <slug>
  cinna exec --agent <slug> tail -1 /app/workspace/docs/WORKFLOW_PROMPT.md
  ```
- **Expected:** `agent sync` ends with "Sync session started"; status shows a live
  session before any push; the push prints "Sync settled" with **0** conflicts; the
  remote file carries the edit.
- **Watch for:** `State: missing` right after `agent sync`; `2 conflict(s) remain` on
  the first push; `agent sync` failing outright when Mutagen cannot start (it must
  only warn and name `cinna sync push --agent <slug>`).

### 16. `sync conflicts --diff` shows what differs before choosing a winner

- **Goal:** decide `--prefer local|remote` from the facts, without `cinna exec cat`.
- **Setup:** a real conflict (#7): the same file edited on both sides, plus one
  file made identical on both sides after conflicting.
- **Steps:**
  ```
  cinna sync push --agent <slug>            # warns: N conflict(s) remain … --diff
  cinna sync conflicts --agent <slug> --diff
  ```
- **Expected:** the push does **not** print "Sync settled"; its warning names
  `cinna sync conflicts --diff`. The diff lists each path with local and remote
  size + sha256; a unified diff (`remote/<path>` → `local/<path>`) for the text file;
  "Identical content — resolving either way changes nothing." for the identical one.
  With the environment stopped, the remote side reads `unknown` under a warning and
  the command still exits 0.
- **Watch for:** a green "settled" line above the conflict warning; a path with a
  space reported missing on the remote; binary files dumped as text; the command
  failing when the container is asleep.

### 17. A rebuilt or restarted environment doesn't break the next push
- **Goal:** edit → push straight after `rebuild-env` / `restart-env`, the way a
  developer does after an `adapter_unsupported` remedy.
- **Setup:** an agent synced here with a connected session
  (`cinna sync status --agent <slug>` → `connected`).
- **Steps:**
  ```bash
  cinna agent rebuild-env <slug> --yes
  echo "probe $(date +%s)" > agents/<slug>/<slug>/workspace/files/sync-probe.txt
  cinna sync push --agent <slug>
  cinna exec --agent <slug> cat files/sync-probe.txt
  ```
  Then the fallback without the CLI hook: restart through the raw API
  (`AccountClient.restart_agent_env()` from a Python one-liner, or the web UI),
  confirm `cinna sync status` reads `disconnected` with an "unexpected EOF"
  last error, edit the probe again, and run `cinna sync push --agent <slug>`.
- **Expected:** the rebuild ends with "Sync session reconnected."; both pushes
  print "Sync settled (connected)"; `cinna exec` prints the new probe line.
- **Watch for (found live 2026-11-04):** `Sync flush failed: … session is not
  currently able to synchronize` right after the rebuild (Mutagen's reconnect
  backoff), and an expired child token turning every reconnect into
  `server rejected WebSocket connection: HTTP 403`. The flush now re-mints that
  token in an account workspace.

### 18. A session from 0.8.0 is replaced without loss

- **Goal:** the first run after the update stops `credentials/` syncing and deletes
  nothing in the container.
- **Setup:** a **test** agent whose session was created by cinna-cli 0.8.0
  (`mutagen sync list --long` shows no ignores) and whose local
  `workspace/credentials/` has files. Note `cinna exec ls credentials`.
- **Steps:** `cinna sync push --agent <slug>`; `cinna exec --agent <slug> ls
  credentials`; `mutagen sync list --long`. Then repeat the setup, suspend the
  network, and push again.
- **Expected:** "Replacing the sync session…", then "Removed the local copy …"; the
  container's listing is unchanged; the session lists the ignores. Offline: the push
  fails with "Nothing was changed", and the old session and local folder are still
  there.
  Once more with `cinna sync stop <identifier>` and an edit before the push: the edit
  arrives without a conflict. With the local `credentials/` deleted as well, the push
  refuses and the container keeps its files.
- **Watch for:** any file missing from the container's `credentials/`; the local
  folder removed although the flush failed; a second replacement on the next push.

### 19. An idle session pauses and the next command runs new code

- **Goal:** a forgotten session stops keeping the container awake, and nothing is lost.
- **Setup:** a synced test agent on a server with a short idle timeout.
- **Steps:** wait past the timeout; `cinna sync sessions`; edit `scripts/probe.py`; <!-- nocheck -->
  `cinna exec --agent <slug> python scripts/probe.py`. Then suspend the environment in
  the web UI, wait a minute, and check its state there.
- **Expected:** the session is `paused`; exec prints the new output with no conflict;
  the suspended environment stays suspended until the next command.
  After `kill -9` of an open `cinna dev`, the session also pauses, one timeout later.
- **Watch for:** the environment waking by itself; exec running the old file; a conflict
  on the edited file; an open, idle `cinna dev` being closed.

### 20. The first 0.9.0 run narrows a 0.8.1 session

- **Setup:** a test agent synced by 0.8.1, with files in `app-data/` and `logs/` on both
  sides. Note a checksum of both folders in the container.
- **Steps:** `cinna sync push --agent <slug>` twice; delete the local `logs/`; push again.
- **Expected:** "its scope changed" once only; both local folders are still there after
  the first push; the container's checksums never change.

### 21. Scope, size guard and on-request files

- **Steps:**
  ```bash
  cinna sync scope --auto app-data/memory/ && cinna sync push
  cinna exec sh -c 'mkdir -p files/big && head -c 300000000 /dev/zero | split -b 50m - files/big/p'
  cinna sync ls files/
  cinna sync get logs/ --since 7d
  cinna sync put t.csv app-data/in/ ; cinna sync put t.csv app-data/in/
  ```
  Create `files/big` while no session exists, then push.
- **Expected:** only `app-data/memory/` of `app-data/` syncs; `files/big/` is held back
  and named, the rest of `files/` syncs; `fetched/logs/` has recent files only; the
  second `put` fails with `file_exists`.
- **Watch for:** the session being replaced on every push.

### 22. Cleanup leaves the cloud agent whole

- **Steps:** `cinna agent free-space <slug> --json`, then edit a file and
  `cinna agent unsync <slug> --delete-files --yes --json`.
- **Expected:** files that exist only locally, and logs edited locally after `logs/` left
  live sync, are listed under `kept`; old logs the agent kept writing to go; the edit reaches
  the container before the local folder goes; the container's file list is unchanged
  otherwise. With an open conflict: exit 1, `unsynced_changes`, nothing deleted.

### 23. What this computer cannot hold or write is reported

- **Goal:** nothing is renamed, deleted or silently left out.
- **Setup:** a test agent synced from **Windows without developer mode**; note
  `cinna exec ls -la .`
- **Steps:**
  ```bash
  cinna exec sh -c 'echo x > trail. ; echo x > "a:b"; echo x > t.txt; ln -s t.txt link'
  cinna sync push
  cinna sync status
  cinna doctor --dry-run
  cinna sync sessions --json
  cinna exec ls -la .
  ```
  Then keep a synced file open in Word, change it in the container, push, close Word and
  push again.
- **Expected:** `status` and `doctor` name `trail.`, `link` and `a:b`, each with a reason;
  the JSON has them in `only_in_container` and `problems`; the container still has all
  four files under their names. The open file is named after the first push and has the
  new content after the second. On macOS and Linux everything syncs and nothing is listed.
- **Watch for:** `trail.` renamed to `trail` in the container; a `successfulCycles` that
  keeps growing while nothing changes (`mutagen sync list --long`); "settled" with no word
  about the open file.

### 24. Scripts and line ends from Windows

- **Steps:** create `run.sh` on Windows, once with LF and once with CRLF; push;
  `cinna exec sh run.sh`; `cinna exec ./run.sh`.
- **Expected:** with LF the first works and the second is refused (no executable bit).
  With CRLF the output has a `\r`. Sync changes neither file.

## Cross-cutting invariants (must hold across all scenarios)

- **No silent clobber / no silent loss** — a two-sided edit always parks a conflict;
  remote-wins always backs the local copy up; an unremovable loser is reported, never
  hidden.
- **One runtime, mirrored** — a settled `cinna sync push`/`pull` means local and
  `/app/workspace` are byte-identical for non-ignored paths; `cinna exec` runs exactly
  what was synced.
- **Agent isolation** — the shared daemon never lets one agent's sync use another
  agent's token or land in another agent's container.
- **Status truth** — `cinna sync conflicts` and the count in `cinna sync status` always
  agree (both sourced from daemon JSON).
- **Fail-loud** — version mismatch, missing session, and unreachable env surface clear,
  actionable errors, never a raw stack or a silent no-op.

## Cleanup

- Remove test files locally and let sync propagate the deletion, or
  `cinna exec rm -f /app/workspace/scripts/<file>` for remote-only artifacts; then
  `cinna sync push` to settle.
- Delete leftover `.cinna/sync/resolve-backup/` and `redev-backup/` dirs created during
  conflict scenarios.
- `cinna disconnect` (in-dir) or `cinna agent unsync <slug>` to drop the local checkout
  and terminate its session; `cinna doctor` to reconcile any orphaned `cinna-*`
  sessions left in the daemon.
- Verify `~/.cinna/agents.json` has no leftover/bogus entries — especially if a helper
  ran **outside** pytest's global-state isolation (it would write the real registry).
