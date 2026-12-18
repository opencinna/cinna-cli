# Git Versioning — Technical Reference

Implementation of [git_versioning.md](git_versioning.md). cinna-cli is a Python
CLI; all logic lives in `src/cinna/`, tests in `tests/`.

## File locations

- `src/cinna/git_versioning.py` — the feature core: coordinates model, the link
  sequence, and the `commit/push/pull/status/log/checkout/unlink` wrappers.
- `src/cinna/client.py` — `PlatformClient.get_git_coordinates()` (the discovery
  endpoint).
- `src/cinna/config.py` — `GitLayout` dataclass, the Model-A layout helpers, and
  the registry git block.
- `src/cinna/main.py` — the `cinna git` command group.
- `src/cinna/bootstrap.py` — layout decision + auto-link during `cinna setup`.
- `src/cinna/account.py` — same for `cinna agent sync`, plus child-workspace
  discovery across the nested layout.
- `src/cinna/context.py` — the conditional `GIT_VERSIONING.md` guide shipped into
  each checkout and its pointer in `CLAUDE.md`.
- Tests: `tests/test_git_versioning.py` (link/commit/push/pull/checkout/unlink,
  restore, excludes, fileMode, multi-segment, CLI wiring),
  `tests/test_config.py` (registry git-block preserve/clear, `GitLayout`
  round-trip), `tests/test_account.py` (multi-segment subdir resolution, nested
  sync layout), `tests/test_context.py` (guide writing + conditional pointer),
  `tests/test_library.py` (the `cinna` remote kind: token injection, push/pull
  against a real smart-HTTP server, status wording).

## Command surface

Each `cinna git` verb → its handler in `src/cinna/main.py`:

- `cinna git link` → `src/cinna/main.py:git_link()`
- `cinna git status` → `src/cinna/main.py:git_status()`
- `cinna git commit` → `src/cinna/main.py:git_commit()`
- `cinna git push` → `src/cinna/main.py:git_push()`
- `cinna git pull` → `src/cinna/main.py:git_pull()`
- `cinna git log` → `src/cinna/main.py:git_log()`
- `cinna git checkout` → `src/cinna/main.py:git_checkout()`
- `cinna git unlink` → `src/cinna/main.py:git_unlink()`

All accept `--agent <ref>` via the shared `src/cinna/main.py:_git_agent_opt()` and
resolve the target through `src/cinna/main.py:_resolve_sync_target()` (current
workspace, or an account-root child).

## Key functions & flow

- `src/cinna/git_versioning.py:fetch_coordinates()` → `GitCoordinates.from_dict()`
  — parse the endpoint payload (tolerant of missing keys; `vcs_enabled` coerced).
- `src/cinna/git_versioning.py:link()` — the link sequence:
  1. `_relayout_agent_dir()` if the backend subdir differs from the local one (a
     pure local rename, no re-download).
  2. `git init` + `symbolic-ref HEAD refs/heads/<ref>` + `config core.fileMode
     false` + `remote add/set-url origin`.
  3. `sparse-checkout init --cone` + `set <subdir>` for subdir agents.
  4. `git fetch --depth=1 origin <ref>`, then `git reset --mixed FETCH_HEAD`
     (never `--hard`, so live in-flight files survive).
  5. `_restore_deleted_tracked()` — re-checkout every in-cone tracked file the
     workspace tarball didn't lay down (versioned `plugins/**`, `.gitkeep`,
     repo-root shared files) so the tree isn't left with phantom deletions.
  6. force the backend-owned `cinna.agent.json` + `.gitignore` to committed.
  7. `branch --set-upstream-to=origin/<ref>` + `_write_local_excludes()`.
  8. persist `config.git` and the registry git block; refresh `CLAUDE.md`.
- `src/cinna/git_versioning.py:commit()` — `git add -- <subdir>` (scoped, so a
  multi-agent clone commits one agent), then commit; returns False on no-op.
- `src/cinna/git_versioning.py:push()` — `git push origin <ref>`; maps
  non-fast-forward to a `pull --rebase` instruction; honors the `pull`-direction
  guard.
- `src/cinna/git_versioning.py:pull()` — `git pull --rebase origin <ref>`.
- Cinna remotes (`auth_hint == "cinna"`, `GitCoordinates.is_cinna`):
  - `src/cinna/git_versioning.py:RemoteAuth` — `(url, token)`; its `repr` hides
    the token.
  - `src/cinna/git_versioning.py:remote_auth_env()` — the token as
    `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_n` / `GIT_CONFIG_VALUE_n` setting
    `http.<scheme>://<host>/.extraHeader`, appended after any `GIT_CONFIG_*`
    already in the environment, plus `GIT_TERMINAL_PROMPT=0`.
  - `src/cinna/git_versioning.py:run_git()` — `auth=` injects it; `extra_env=`
    adds plain variables. The debug line logs argv only.
  - `src/cinna/git_versioning.py:agent_remote_auth()` — the per-agent token,
    re-minted via `src/cinna/doctor.py:_make_remint()` when locally expired.
  - `src/cinna/git_versioning.py:_layout_auth()` — what `push()` / `pull()` use:
    a `RemoteAuth` for a linked cinna remote, `None` for an external one.
  - `src/cinna/git_versioning.py:require_token_capable_git()` — refuses git
    older than 2.31 (no `GIT_CONFIG_COUNT`); called by `link()` for cinna.
  - `src/cinna/git_versioning.py:auth_failure_hint()` — the 401 / 403 sentence
    (a 401 under `GIT_TERMINAL_PROMPT=0` reads "could not read Username").
- `src/cinna/git_versioning.py:checkout_version()` — `git checkout <ref> --
  <subdir>/workspace` (HEAD untouched); `--reload` is handled in the command via
  `src/cinna/sync_session.py:ensure_session()` + `flush()`.
- `src/cinna/git_versioning.py:_restore_deleted_tracked()` — `ls-files --deleted`
  (no pathspec → whole sparse cone, skip-worktree siblings excluded) + batched
  `git checkout`.
- `src/cinna/git_versioning.py:_write_local_excludes()` — rewrites cinna's block in
  `.git/info/exclude` from the static artifact list plus the *actual* synced
  prompt-ref guides via `src/cinna/context.py:list_synced_prompt_refs()`.
- `src/cinna/git_versioning.py:unlink()` — clears `config.git.vcs_enabled` and the
  registry git block; leaves `.git`.

### `credentials/` guard (`src/cinna/git_versioning.py`)

- `_credentials_paths()` — the two protected paths for a subdir; `_only_credentials()`
  and `_but_credentials()` turn them into literal, case-insensitive pathspecs.
- `_stage_all_but_credentials()` — `git add -u`, then the untracked files by name, then
  `git reset HEAD` on whatever was staged there by hand. Two adds, because a single
  `git add` with an exclude exits 1 when the excluded folder is also ignored.
- `_warn_tracked_credentials()` — once per set of files, remembered in
  `cinna-credentials-warned` in the git dir.
- `pull()` — marks changed tracked credential files assume-unchanged for the rebase.
  The marks stay if the rebase stops on a conflict, so it can continue.
- `tracked_under()` — for the sync migration and `cinna doctor`: neither removes a
  local `credentials/` that git tracks. None means git could not tell.

## Layout helpers (`src/cinna/config.py`)

- `compute_agent_layout(parent, slug, subdir)` → `(clone_root, workspace_root,
  subdir)`. Always nests `<parent>/<slug>/<subdir>/`; `subdir` defaults to `slug`.
- `clone_root(config, workspace_root)` — the git working tree (from
  `config.git.clone_path`, else the workspace_root for a legacy flat agent).
- `src/cinna/bootstrap.py:resolve_clone_slug()` — bumps the clone-root name to
  `<slug>-<shorthash>` when `<slug>/` already holds a *different* agent.
- `src/cinna/bootstrap.py:workspace_agent_id_at()` /
  `src/cinna/bootstrap.py:short_agent_hash()` — collision detection helpers.
- `src/cinna/account.py:_iter_agent_dirs()` / `_find_agent_dirs_under()` — walk
  `agents/` to **arbitrary depth** (the backend subdir can be multi-segment, e.g.
  `agents/localhost/hello-testing`), pruning `workspace/`/`.git/`.

## Config & registry

`.cinna/config.json` carries `GitLayout` (`src/cinna/config.py`):
`clone_path`, `subdir`, `vcs_enabled`, `repo_url`, `ref`, `sync_direction`,
`auth_hint`, `last_synced_commit`. Loaded/saved by
`src/cinna/config.py:load_config()` / `save_config()` (nested dict, tolerant of
unknown keys).

The per-user registry (`~/.cinna/agents.json`, runtime state) gets an optional
`git` block alongside `workspace_path`. `src/cinna/config.py:upsert_agent_registry()`
uses a **preserve sentinel**: omitting `git` keeps any stored block (so sync
commands that re-write credentials don't wipe it), a dict sets it, and `None`
clears it (`cinna git unlink`). `workspace_path` stays the **agent dir** so
`cinna doctor` / `cinna list` resolve configs unchanged.

## External contracts

- **Endpoint:** `GET /api/v1/cli/git-coordinates` (CLI JWT; no `{id}` — agent
  derived from the token). 404 ⇒ treated as not-versioned. See the "Git
  Versioning → Backend contract" section of `docs/README.md` for the field shape,
  the canonical remote tree, the two-writer/ff-only model, and the cinna-core
  source pointers.
- **git** (the developer's own binary on `PATH`): invoked via
  `src/cinna/git_versioning.py:run_git()` with `os.environ` (their git config /
  credential helpers / `ssh-agent` drive auth) — plus, for `auth_hint: cinna`,
  the CLI token as env-provided config (git ≥ 2.31). The coordinates' `subdir`
  is null for a library repository, so the clone root is the agent dir. Relied-on invariants: cone-mode
  sparse-checkout includes repo-root files; `ls-files --deleted` skips
  skip-worktree (out-of-cone) entries; `reset --mixed` leaves the working tree.
- **Mutagen** — unchanged; the alpha endpoint stays `workspace_root/workspace`
  (`src/cinna/sync_session.py`). Linking does not touch Mutagen wiring.

## Edge cases & guardrails (preserve these)

- **`.gitignore` and `info/exclude` are not the guard** — neither covers tracked files
  and a repo can override the second. The pathspecs are.
  (`tests/test_git_versioning.py:test_commit_leaves_credentials_alone`,
  `test_pull_is_not_blocked_by_credentials`,
  `test_checkout_neither_restores_nor_deletes_credentials`)
- `reset --mixed`, **never `--hard`** — `--hard` would discard the live in-flight
  files. (`link()`)
- `_restore_deleted_tracked()` must run over the **whole cone**, not just the
  subdir — otherwise in-cone repo-root files stay phantom-deleted and block
  `git pull --rebase`. (`tests/test_git_versioning.py`)
- git's output and the files in `.git/info/` are read and written as UTF-8
  (`run_git()`, `_write_local_excludes()`); without that Windows uses its code page.
- `core.fileMode false` — set on every (re-)link so x-bit-only diffs don't appear.
- Registry **preserve sentinel** — any command re-upserting credentials
  (`src/cinna/sync_session.py:start()` / `ensure_session()`) must not drop a linked
  agent's git block. (`tests/test_config.py`)
- Multi-segment subdir resolution — `_iter_agent_dirs()` walks deep enough to find
  `.cinna/` for `--agent`. (`tests/test_account.py`)
- Token/secret never committed — `.cinna/` is in `.git/info/exclude`; verify with
  `git status` before committing. (`tests/test_git_versioning.py`)
- Cinna remote token only in the git child's environment — never argv, never
  `.git/config`, never logged. (`tests/test_library.py` — `TestRemoteAuthEnv`,
  `test_git_push_and_pull_on_cinna_remote`, `test_git_status_names_the_cinna_remote`)
