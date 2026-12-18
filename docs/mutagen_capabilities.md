# Mutagen Capabilities — Verified Findings

> A reference of every Mutagen behavior cinna-cli currently depends on, with the exact commands to re-verify each one. The goal: when we bump Mutagen, run through this doc top to bottom and confirm nothing regressed.

**Currently pinned version:** Mutagen `0.18.1` (verified on macOS arm64; what is marked Windows, on Windows 11 x64).

The reproduction commands are written for a POSIX shell. On Windows, run `tests/test_sync_session_real_mutagen.py` and `tests/test_sync_lifecycle_real_mutagen.py`, which cover most of this with a real Mutagen.

All claims below were reproduced locally against that version. The reproduction commands assume the `mutagen` daemon is running (`mutagen daemon start`). They use temp dirs `/tmp/c-a` and `/tmp/c-b` as alpha/beta — clean them up between tests.

---

## 1. `mutagen sync list --template '{{json .}}'` output shape

**What we rely on:** the JSON state is a top-level **array of session objects** (even when listing a single session by name). Each object flattens both the session config (alpha, beta endpoints, ignore rules) and the runtime state (status, conflicts, stagingProgress) at the top level — `state` is **not** a nested object.

**Reproduce:**
```bash
mkdir -p /tmp/c-a /tmp/c-b && echo hi > /tmp/c-a/x.txt
mutagen sync create --name=cap-test /tmp/c-a /tmp/c-b
sleep 2
mutagen sync list --template '{{json .}}' cap-test
mutagen sync terminate cap-test
```

**Expected top-level keys (per session):**
- `identifier`, `version`, `creationTime`, `creatingVersion`, `name`
- `alpha`, `beta` — each contains `protocol`, `path`, `connected`, `scanned`, `directories`, `files`, `totalFileSize`, and during a transfer `stagingProgress`
- `status` — string, see §3
- `successfulCycles` — int counter (only emitted after first non-zero cycle)
- `paused` — bool
- `conflicts` — array, see §6

Each side also carries `scanProblems` and `transitionProblems` when there are any: arrays of `{path, error}` for what could not be read and written. Mutagen lists the first ten and counts the rest in `excludedScanProblems` / `excludedTransitionProblems`. They are read by `src/cinna/sync_session.py:problems()`.
- `lastError` — string (optional)

**Where we read it:** `src/cinna/sync_session.py:_list_sessions`, `_to_status`; `src/cinna/sync_tui.py:_parse_monitor_payload`.

---

## 2. `mutagen sync monitor` streams state on every change

**What we rely on:** `mutagen sync monitor --template '{{json .}}{{"\n"}}' <session>` is a long-running subprocess that writes one JSON-array record to stdout every time the daemon's session state changes — including progress ticks while a transfer is in flight. This is what lets the Sync tab show per-file paths in real time; polling at any practical interval misses fast files.

**Reproduce:**
```bash
mkdir -p /tmp/c-a /tmp/c-b
for i in $(seq 1 60); do dd if=/dev/urandom of=/tmp/c-a/file$i.bin bs=1M count=8 2>/dev/null; done
mutagen sync create --name=cap-monitor /tmp/c-a /tmp/c-b
( mutagen sync monitor --template '{{json .}}{{"\n"}}' cap-monitor & MPID=$!
  sleep 12; kill $MPID 2>/dev/null
) | head -20
mutagen sync terminate cap-monitor
rm -rf /tmp/c-a /tmp/c-b
```

**Expected:** multiple `[{...}]\n\n` payloads. During staging, you'll see `stagingProgress.path` change between records.

**Where we read it:** `src/cinna/sync_tui.py:_monitor_loop`.

**Known limit:** during very fast local-to-local syncs (60 files transferring in ~1 second on an SSD) the daemon coalesces updates and we observed roughly 1 distinct path emitted per 5–10 files. For cinna's actual use case (remote sync over network) each file takes long enough that monitor emits multiple progress records per file and we catch them all.

---

## 3. Side-suffixed `status` values

**What we rely on:** `status` can take side-suffixed values `staging-alpha`, `staging-beta`, `transitioning-alpha`, `transitioning-beta`. These mean "currently writing to that side" — alpha = local, beta = remote. The base prefix (`staging`/`transitioning`/`scanning`/`watching`/`reconciling`/`saving`) is the phase.

**Reproduce:** see §2 — during the transfer, watch the `status` field flip between `scanning` → `staging-beta` → `scanning` → `watching`.

**Why we normalize:** `_to_status` and `_state_pill` both call `base_status(raw)` (in `sync_session.py`) which strips the `-<side>` suffix before matching against the set of healthy states. The side suffix drives the "local→remote" / "remote→local" direction label shown in the Sync tab.

---

## 4. Per-side `stagingProgress`

**What we rely on:** when a side is staging, that side's object carries a `stagingProgress` block with these fields:
```json
{
  "path": "file36.bin",
  "receivedSize": 1638400,
  "expectedSize": 3145728,
  "receivedFiles": 17,
  "expectedFiles": 60,
  "totalReceivedSize": 53477376
}
```

`path` is the file currently being received on that side. `expectedSize` is the *current file's* total, not the session's. `totalReceivedSize` is the cumulative bytes since staging started.

**Reproduce:** §2 — watch any single record where `status` is `staging-beta`. `stagingProgress` will appear under `beta`.

**Where we use it:** `src/cinna/sync_tui.py:_emit_staging_events` (logs each new `path` once, deduped against the previous record); `_render_sync_tab` appends the live progress hint to the stats line.

---

## 5. Ignore semantics

**What we rely on:** ignores are fixed at `mutagen sync create` time, from `--ignore` flags. `mutagen sync create` does **not** read a `mutagen.yml` from the working directory or the sync root (only the global `~/.mutagen.yml`, or a file named with `--configuration-file`). cinna-cli up to 0.8.0 wrote one and relied on it, so its list was never applied.

**Currently passed** (`src/cinna/sync_scope.py:Scope.patterns`): the on-request and held-back paths, VCS folders, then on Windows `*.` and `* ` (see §5a), then `NEVER_SYNC` (`/credentials/`, `__pycache__/`, `node_modules/`, `.venv/`, `.cinna/`, `.mypy_cache/`, `.pytest_cache/`, `.DS_Store`), plus `--ignore-vcs`, `--sync-mode=two-way-safe`, on Windows without developer mode `--symlink-mode=ignore`, `--max-staging-file-size` and a label. Everything else is Mutagen's default.

**Pattern rules:** a leading `/` anchors to the sync root, a trailing `/` matches directories only (not a symlink to one), and a bare name matches at any depth.

**Reading them back:** `ignore.paths` in `mutagen sync list --template '{{json .}}'`. The key is absent when the session has no ignore patterns.

**Verified on 0.18.1:**
- An existing session's ignores cannot be changed; it has to be terminated and recreated. Terminating deletes nothing on either side.
- Deleting an ignored folder on one side does not reach the other. Under a session without the ignore, it does.
- Deleting a folder whose other copy still contains an ignored folder (`pkg/` with a remote `pkg/__pycache__/`) does not delete that copy: `pkg` becomes a conflict.
- The last matching pattern wins. An ignored folder is not entered, so `!a/b` needs `a/*`, not `a/`.
- A recreated session has no history: one-sided files are copied, different ones become conflicts, nothing is deleted.
- A file over `--max-staging-file-size` is refused only after that many bytes were transferred, and again on every cycle (read in the source, not measured).
- **Traffic for ignored files** (measured 2026-12-08 through the ssh shim, one ignored file written every 3 s, 60 s each): nothing changing, 0 bytes. Changes on a side that polls (Linux without `CAP_SYS_ADMIN`, so the agent containers; measured with `force-poll`), 0 bytes. Changes on a side with a recursive watcher (macOS), about 118 frames and 2.8 KB, because every file event starts a cycle.
- `sync flush` on a paused session exits 1 ("session is paused"); with open conflicts it exits 0.

**Reproduce:** `uv run pytest tests/test_sync_session_real_mutagen.py tests/test_sync_lifecycle_real_mutagen.py`.

### 5a. Names, links and files that one side cannot hold

**Verified on 0.18.1 with a Windows client and a Linux container:**
- **A name that ends in a dot or space is renamed, without a problem being reported.** Windows drops the last character, and Mutagen carries that back as a rename: `trail.` becomes `trail` in the container too. Ignoring `*.` and `* ` prevents it, also for names created later.
- **A relative symlink that cannot be created ends in a loop**: "A required privilege is not held by the client", and 4 to 5 sync cycles per second as long as the link exists. With `--symlink-mode=ignore` there is no loop, and links on either side stay untouched.
- A name with `:` or `?` is not created, is reported in `transitionProblems`, stays in the container and causes no loop.
- Of two names that differ only in case, one arrives. The other is reported, and both stay in the container.
- A file that a program has open without sharing is not written ("unable to swap file … Access is denied"), and is in `transitionProblems`. Closing it starts no new cycle; the next flush writes it.
- A new file made on Windows arrives with mode `600`. Editing an executable file there keeps the bit, renaming it removes it.

**On every system:**
- A symlink with an absolute target is not synced ("target is absolute").
- Between macOS or Linux and the container the executable bit is carried over, other mode bits are not.

**Where we use it:** `platform_compat.CHANGED_NAMES`, `platform_compat.symlinks_allowed()`, `sync_session._create_session()`, `sync_session.problems()`.

**Available sync modes** (`mutagen sync create --help`):
- `two-way-safe` (cinna default) — both sides authoritative, conflicts halt
- `two-way-resolved` — alpha wins on conflict (no manual intervention)
- `one-way-safe` — alpha authoritative, beta cannot diverge
- `one-way-replica` — alpha mirrored to beta exactly, beta overwritten

**Available scan modes**: `full` and `accelerated` (Mutagen's default, and what cinna sessions use). `accelerated` uses filesystem watches and short-circuits unchanged directories; `full` is slower but more accurate for cases where watches misbehave (network filesystems, container bind mounts).

---

## 6. Conflict JSON shape

**What we rely on:** when both sides modify the same file under `two-way-safe`, mutagen records a conflict in the session's `conflicts[]` array.

**Shape:**
```json
{
  "root": "shared.txt",
  "alphaChanges": [
    {"path": "shared.txt",
     "old": {"kind": "file", "digest": "c9e870..."},
     "new": {"kind": "file", "digest": "534ec1..."}}
  ],
  "betaChanges": [
    {"path": "shared.txt",
     "old": {"kind": "file", "digest": "c9e870..."},
     "new": {"kind": "file", "digest": "e52d59..."}}
  ]
}
```

Some conflict kinds (directory/file disagreement, asymmetric delete) only populate `root`; the per-side change arrays may be empty.

The array holds at most 10 conflicts; `excludedConflicts` counts the rest (verified on 0.18.1 with 15).

**Reproduce:**
```bash
mkdir -p /tmp/c-a /tmp/c-b && echo "orig" > /tmp/c-a/shared.txt
mutagen sync create --name=cap-conflict --sync-mode=two-way-safe /tmp/c-a /tmp/c-b
sleep 2
mutagen sync pause cap-conflict
echo "LOCAL"  > /tmp/c-a/shared.txt
echo "REMOTE" > /tmp/c-b/shared.txt
mutagen sync resume cap-conflict
sleep 2
mutagen sync list --template '{{json .}}' cap-conflict
mutagen sync terminate cap-conflict
rm -rf /tmp/c-a /tmp/c-b
```

**Where we read it:** `src/cinna/sync_tui.py:_extract_conflicts`.

---

## 7. ⚠ `two-way-safe` does NOT write `.conflict.<side>.<ts>` files

**What we rely on:** in mutagen 0.18.1's `two-way-safe` mode, when a conflict occurs, mutagen records it in `conflicts[]` JSON but **leaves both sides' canonical files untouched**. No `.conflict.alpha.<ts>` or `.conflict.beta.<ts>` files are written.

This contradicts older docs / forum posts about mutagen that describe conflict-marker files. We verified empirically that it does not happen in 0.18.1 two-way-safe.

**Implication:** populating the Conflicts tab from a disk walk (`*.conflict.*`) returns an empty list even when conflicts exist. The tab must source from JSON, not the filesystem.

**Reproduce:** §6, then check `ls -la /tmp/c-a /tmp/c-b` after the conflict appears — only `shared.txt` is present on each side.

**Implication for the CLI:** `cinna sync conflicts` therefore sources from the daemon JSON (`src/cinna/sync_session.py:daemon_conflict_paths` → `extract_conflict_paths`), the same `conflicts[]` array `cinna sync status` counts — so the two agree. The fs-walk `list_conflicts` is retained only as the fallback below.

**If a future mutagen starts writing those files again:** `src/cinna/sync_session.py:list_conflicts` already walks for `*.conflict.<side>.<ts>` and is the path to surface them. Neither the `cinna sync conflicts` CLI nor the TUI uses it today (both source from JSON: `daemon_conflict_paths` / `_extract_conflicts` respectively).

---

## 8. Per-file conflict resolution via delete + `mutagen sync reset`

**What we rely on:** `mutagen sync reset <session>` clears the session's sync history (the common-ancestor record) without recreating the session. On the next scan, mutagen has no notion of what changed since when.

By itself this does nothing useful for conflicts — both sides still have divergent content, so mutagen re-detects the conflict. But combined with deleting the *losing* side's file first, it forces propagation:

| User picks | Action                                              | Effect                                                                                  |
|------------|-----------------------------------------------------|------------------------------------------------------------------------------------------|
| REMOTE     | `rm <alpha file>` then `mutagen sync reset <s>`     | Alpha empty, beta has content, no ancestor → mutagen propagates beta → alpha.            |
| LOCAL      | `rm <beta file>` then `mutagen sync reset <s>`      | Beta empty, alpha has content, no ancestor → mutagen propagates alpha → beta.            |

**Reproduce — Take REMOTE:**
```bash
# Set up conflict as in §6, then:
rm /tmp/c-a/shared.txt
mutagen sync reset cap-conflict
sleep 3
cat /tmp/c-a/shared.txt /tmp/c-b/shared.txt   # both = REMOTE
mutagen sync list --template '{{json .}}' cap-conflict | python3 -c 'import json,sys; print(len(json.load(sys.stdin)[0].get("conflicts",[])))'
# → 0
```

**Reproduce — Take LOCAL:** symmetric — `rm /tmp/c-b/shared.txt` instead.

**Multi-conflict safety**: deleting one conflict file + reset only converges that one path. Other conflicts in the same session remain because both their sides still hold content. Verified by setting up two conflicts (`x.txt` and `y.txt`), resolving one with delete+reset, and observing the other untouched in the post-reset JSON.

**Why we don't switch sync mode:** `two-way-resolved` would auto-resolve in alpha's favor, but its effect is session-wide — every conflict would resolve the same way. There's no per-file mode flag. The delete + reset approach is per-file.

**Where we use it:** `src/cinna/sync_tui.py:_resolve_selected`. For the beta-side delete cinna shells out to `cinna exec rm -f -- <path>` since beta lives on the remote agent. Also `src/cinna/sync_session.py:resolve_startup_conflicts_favor_remote` (`cinna redev`), which batches the recipe: moves every conflicted local path into a backup dir, then issues one `mutagen sync reset` so all remote versions propagate back at once. The multi-conflict caveat above doesn't bite there because *all* losers are removed before the single reset.

---

## 9. The SSH-shim contract

**What we rely on:** mutagen invokes its SSH transport via the binary named `ssh` found in `$MUTAGEN_SSH_PATH`. `MUTAGEN_SSH_PATH` is a **directory** (not a binary path); mutagen searches it for an executable literally named `ssh`, or `ssh.exe` on Windows, where a script or a `.cmd` is not found. The daemon captures its environment at startup, so any change to `MUTAGEN_SSH_PATH` requires restarting `mutagen daemon`.

The remote URL must use OpenSSH-style `user@host:/path`, not `ssh://`. Mutagen's URL parser distinguishes the two and treats `ssh://` as a different transport.

On Windows, `mutagen-agents.tar.gz` has to stay next to `mutagen.exe`. The daemon keeps the launcher it started running for as long as the tunnel is open, and Windows replaces no running program.

**Where we use it:** `src/cinna/sync_session.py:_ensure_ssh_shim_dir`, `src/cinna/platform_compat.py:install_ssh_launcher`, `_mutagen_env`, `_restart_daemon`, and the failure marker constants `_STALE_DAEMON_MARKERS` that trigger an automatic daemon restart on `sync create`.

---

## 10. `mutagen daemon` is shared across sessions

**What we rely on:** a single `mutagen daemon` instance manages all sessions on the host, regardless of which user / project created them. `mutagen daemon stop` terminates ALL sessions across all projects; they auto-resume on the next `mutagen sync list` (or any subcommand that talks to the daemon).

**Implication:** when cinna restarts the daemon to refresh stale env (`_restart_daemon`), other consumers of mutagen on the same machine experience a brief pause in their syncs. The pause is silent — they don't get a notification.

**Reproduce:**
```bash
mutagen sync list           # note any non-cinna sessions
mutagen daemon stop
mutagen daemon start
mutagen sync list           # same sessions reappear, all paused for a moment
```

---

## 11. `mutagen sync flush` blocks until the cycle completes

**What we rely on:** `mutagen sync flush <session>` forces an immediate synchronization cycle and **blocks until that cycle finishes** (or errors), rather than returning immediately like most subcommands. This is what lets the one-shot `cinna sync push` / `cinna sync pull` verbs flush local↔remote and exit only once settled — no separate `_wait_until_settled` poll is needed after a flush.

**Conflicts:** a flush with parked conflicts can exit non-zero on some versions while still having flushed the non-conflicting changes. `src/cinna/sync_session.py:flush` therefore treats a non-zero exit whose stderr mentions "conflict" as success (the conflicts are surfaced via `status().conflict_count`), and hard-fails only on other (transport/session) errors.

**Where we use it:** `src/cinna/sync_session.py:flush`, driven by `cinna sync push` / `cinna sync pull`.

**Reproduce:**
```bash
# with a live session that has pending local changes:
mutagen sync flush <session>   # returns only after the cycle settles
echo $?                        # 0 when clean
```

---

## When to revisit this doc

- Bumping `mutagen` past `0.18.1` (any minor or major version).
- Adding a UI feature that needs a Mutagen behavior we haven't documented.
- After any user-reported sync bug that turns out to be a Mutagen-version-specific behavior change.

Walking through §1–§8 with the reproduction commands takes ~5 minutes and catches the breaking changes that have historically bit us.
