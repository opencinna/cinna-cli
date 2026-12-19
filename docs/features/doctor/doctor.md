# Doctor — diagnose & repair stale sync state (`cinna doctor`)

## Purpose

`cinna doctor` is the one-shot **repair tool** for the per-machine state that
drifts as agents come and go: the per-user registry (`~/.cinna/agents.json`) and
the shared Mutagen daemon's sessions. It scans both, reports what is broken or
left over, and — after a few default-Yes confirmations — heals it: deleting
registry entries for vanished workspaces, terminating sessions that can never
recover, clearing healthy leftover sessions, and re-minting expired tokens it can
fix automatically.

## Why a dedicated command

Mutagen has **no "give up after N failures" knob**. A sync session that loses its
remote env (the container was suspended/deleted) or its local root (the
`workspace/` folder was deleted) does not stop — it retries forever, holding state
in the shared daemon. Likewise, deleting an agent's folder leaves a dangling
registry entry, and tokens expire on their own 7-day clock. None of this
self-heals, so `cinna doctor` is the explicit sweep that reconciles the registry
against the daemon and clears the wreckage.

## Mental model — two pieces of drifting state

- **The registry** (`~/.cinna/agents.json`) — one entry per synced agent
  (`agent_id → platform_url, cli_token, workspace_path, …`). The sync shim reads
  it on every transport call. Entries outlive the folders they point at.
- **The Mutagen daemon's sessions** — one `cinna-<short-id>` session per agent
  that has run `cinna dev`/`cinna setup`. The daemon is **shared across every tool
  on the machine** and persists across agents; doctor only ever looks at, reports,
  or terminates `cinna-*` sessions — never another consumer's.

Doctor's whole job is to make these two views agree, and to bin the leftovers
into "stalled" (broken, delete it), "active" (healthy, but tidy-able), and
"tokens" (expired, refresh if possible).

## What doctor checks (the finding categories)

Every entry in the registry is reconciled against the live session list, then
classified:

- **Workspace folder deleted** (`stale_folder`) — the entry's `workspace_path` is
  missing or its `.cinna/config.json` is gone. The entry is removed, plus any
  leftover session with it; if that session can't be ended, the entry stays and
  doctor exits 1. Covers a deleted folder with *or* without a lingering
  session.
- **Session halted, local root deleted** (`zombie_session`) — the agent dir is
  intact but its `workspace/` root was deleted out from under a live session
  (`halted-on-root-deletion`). The session is terminated; `cinna dev` recreates a
  clean one.
- **Session stuck on an unreachable remote** (`dead_remote`) — the session can't
  reach the remote env (not connected to beta, a `lastError`, a `connecting…`
  status, or any `error`). Terminated — it would otherwise retry forever.
- **Orphaned session** (`orphan_session`) — a `cinna-*` session with **no**
  registry entry at all. Terminated.
- **Session without the ignore list** (`unscoped_session`) — a working session created
  by cinna-cli 0.8.0 or older, which also syncs `credentials/`, `node_modules/` and
  caches. Replaced as [Live Sync](../live_sync/live_sync.md) describes: flush, new
  session, then the local `credentials/` copy is removed. The new session keeps
  running.
- **Expired token — account re-mint** (`token_remint`) — an expired CLI token on a
  workspace that lives under an account workspace. Re-minted automatically through
  the parent account token (no paste).
- **Account token expired** (`account_token_expired`) — the account token that
  would do those re-mints has itself expired. The blocked sub-agents are grouped
  into a single "run `cinna login`" finding instead of a pile of re-mints that
  would all 401. Report-only.
- **Expired token — manual refresh** (`token_report`) — an expired CLI token on a
  standalone workspace (no parent account). Only a pasted setup token can refresh
  it, so doctor reports it and never changes it.

- **Leftover local `credentials/` copy** — a registered cloud workspace still has
  `workspace/credentials/` from when it synced. Doctor lists each folder with its file
  names (never contents) and can remove it; see the guardrail below.

- **Paths that do not sync** — what Mutagen could not read or write on either side (on
  Windows, often a file that a program has open), and what the container has that this
  computer cannot hold (Windows: some names, and symlinks). Report-only, with the reason;
  see [Live Sync](../live_sync/live_sync.md).

Alongside the broken findings, doctor also surfaces every **healthy, still-running
`cinna-*` session** as the "active" inventory — tagged with the agent name and
on-disk folder it serves — so the user always sees the daemon's full picture.

## User flows

### Just look (no changes)
1. `cinna doctor --dry-run` scans and prints every table — stalled state, active
   sessions, account-re-mintable tokens, and manual-only items — then stops with
   "Dry run — nothing changed." Nothing on disk, in the registry, or in the daemon
   is touched.

### Repair interactively
1. `cinna doctor` scans and prints the same report.
2. It then walks **three ordered, separately-confirmed steps**, each defaulting to
   **Yes** (press Enter to accept):
   1. **Delete stalled sessions?** — one prompt clears *all* the broken findings
      (deleted workspaces, halted/dead/orphaned sessions).
   2. **Terminate active sessions?** — clears the healthy leftover sessions; they
      are recreated on the next `cinna dev`, so this just frees the shared daemon.
   3. **Refresh expired tokens?** — re-mints the account-managed expired tokens.
   Sessions without the ignore list, when there are any, get their own prompt between
   the first two steps.
3. Standalone expired tokens are printed at the end as "manual action needed" with
   the exact `cinna set-token <token>` to run per agent.
4. Leftover `credentials/` copies get the last prompt, which defaults to **No**.
5. A summary reports how many fixes were applied and how many sessions terminated.

### Non-interactive
1. `cinna doctor --yes` (or `-y`) accepts every prompt automatically, except the
   one for leftover `credentials/` copies, which stay. Useful in scripts or after a known-good diagnosis.

### Healthy machine
1. With nothing wrong and no leftover sessions, `cinna doctor` prints "Everything
   looks healthy — no stale sync state found." and exits.

### Without Mutagen
1. Doctor cannot see the sync sessions then, so it never calls the machine healthy. It
   says that they were not checked, and still does the rest: deleted workspaces, tokens,
   the version check.
2. Last comes the same hint as in `cinna dev`: how to install Mutagen, or that
   `CINNA_MUTAGEN_BIN` points to the wrong place. The exit code is 1, also with
   `--dry-run`.

## Business rules / guardrails

- **Idle paused sessions are left alone.** They cost nothing and the next command
  resumes them. Ending one would turn edits that wait for it into conflicts. A paused
  session from 0.8.0 or older is replaced like a running one. If it cannot be resumed
  safely (a local deletion would reach the container) or replaced, doctor ends it:
  that deletes nothing, but edits made while it was paused may show as conflicts.
- **Each session is judged by its identifier, not its name.** Mutagen allows several
  sessions under one name (an unsafe paused 0.8.0 session next to a newer one).
  Doctor reports each one with its identifier and offers the fix that fits it: the
  unsafe one is ended, the others are replaced or left alone. A replacement is not
  done while a paused sibling that could carry a local deletion still exists ("end it
  first"). The refusal a command prints names each such session by identifier.
- **`cinna-*` scope only.** The daemon is shared; doctor never reports or
  terminates a session whose name doesn't start with `cinna-`. Another tool's
  sessions are invisible to it.
- **Report on every run.** The full report (including the active-session
  inventory) prints on every invocation — `--dry-run`, interactive, and `--yes`.
- **Default-Yes, but always confirmed (unless `--yes`).** Each of the three steps
  prompts with Yes as the default; declining a step applies nothing for that step
  and says so. `--dry-run` overrides everything and changes nothing.
- **A session without the ignore list is replaced or left alone.** If it cannot finish
  its last flush, or the prompt is declined, doctor does not terminate it in the
  active-session step either. One that is already broken (halted, unreachable) is
  terminated like any other; its local `credentials/` then stays.
- **Removing a local `credentials/` copy must never reach a container.** A folder is
  offered only when the Mutagen daemon answered and no session could carry the
  deletion: none of this agent's, and none rooted at, above or inside the folder,
  unless it ignores `credentials/`. Paused, halted and disconnected sessions count.
  With no session at all it is safe: a later one has no history, so it does not read
  the missing folder as a deletion.
  - The folder is moved out of `workspace/`, the sessions are checked again, and only
    then is it deleted. If such a session appeared, it is put back.
  - A folder with git-tracked files is reported, not offered.
  - Never a Local Agent Kit folder, never through a symlink.
- **Terminate before re-mint.** Session teardown runs before token re-mint so a
  healed agent ends with a fresh token and no dangling session, ready for the next
  `cinna dev`.
- **Re-mint is identity-guarded.** A re-mint that returns a token for a *different*
  agent aborts loudly rather than overwriting the wrong workspace's token.
- **Account-token expiry is grouped, not retried.** When the account token is
  expired, doctor probes it once per account root and emits a single renew-the-
  account finding — it does not fire per-agent re-mints that would all 401.
- **Standalone expired tokens are never auto-fixed.** With no parent account to
  mint from, the only remedy is a human pasting a fresh setup token via
  `cinna set-token`; doctor reports, never changes.
- **Daemon-down is non-fatal.** If the Mutagen daemon is down or Mutagen is
  missing, the session list comes back empty and doctor still does its
  registry-only work (stale folders, token findings).
- **A damaged registry stops doctor.** It is the error `registry_unreadable`, and the file
  stays as it is. Doctor does not repair it: which agents it held is not known.
- **The upgrade command fits the system.** When cinna-cli is behind the platform's pin,
  Windows also gets the Python version to use and the advice to stop every cinna process
  first.
- **On Windows the repairs were not tested**, only the report (`--dry-run`).
- **Fail-soft per finding.** Applying one fix that errors logs that finding's
  error and continues with the rest — one bad re-mint doesn't abort the sweep.

## Architecture overview

```
cinna doctor [--dry-run] [--yes]
      │
      ▼
doctor.run_doctor
      ├── doctor.diagnose ──────────► reconcile registry ↔ daemon
      │      ├── list_agent_registry          (~/.cinna/agents.json)
      │      ├── sync_session.list_all_sessions (Mutagen daemon)
      │      ├── _probe_token_statuses         (GET /sync-runtime per agent)
      │      └── _probe_account_token          (GET /account/agents, per account root)
      │            → Findings: stale / zombie / dead / orphan / unscoped / token_*
      │
      └── repair (skipped on --dry-run)
             1. delete stalled  → sync_session.terminate_named + remove_agent_registry
             –  replace unscoped→ sync_session.migrate_session
             2. terminate active→ sync_session.terminate_named
             3. refresh tokens  → AccountClient.mint_agent_token (POST /account/agents/{id}/mint)
```

## Integration points

- **Live Sync** (`../live_sync/live_sync.md`) —
  doctor reconciles exactly the Mutagen sessions and `cinna-<short-id>` naming that
  live sync creates; the sessions it terminates are recreated by `cinna dev`.
- **Account workspace** — re-mints ride the account token via
  `cinna agent sync`'s mint path; an expired account token is healed with
  `cinna login`.
- **Git Versioning** ([../git_versioning/git_versioning.md](../git_versioning/git_versioning.md)) —
  doctor keys on the agent dir (`workspace_path`) and never disturbs a linked
  agent's registry git block when it leaves an entry in place.
- **Token refresh** — standalone agents are pointed at `cinna set-token`; the
  registry/token fields doctor writes are the same ones `cinna setup` and
  `cinna dev` maintain.

Implementation: see [doctor_tech.md](doctor_tech.md). Real-usage e2e test
scenarios: see [doctor_acceptance.md](doctor_acceptance.md).
