"""Git-versioning integration for cinna agents (Model A).

This module turns a locally-synced agent into a real git working tree the
developer can ``commit`` / ``push`` / ``pull`` against the agent's external git
remote, using **their own** git/SSH credentials (the platform's deploy key
never reaches the CLI). It implements the cinna-cli half of the contract
documented in the "Git Versioning" section of ``docs/README.md`` (backend half:
cinna-core ``docs/agents/agent_git_versioning/``).

Two orthogonal layers coexist on the same folder and must not be conflated:

* **Mutagen (runtime)** keeps ``<agent>/workspace/`` mirrored to the running
  container in near-real-time. Mutagen already ignores ``.git``.
* **Git (preservation)** versions the same files against the remote repo. All
  git operations are local; they meet the backend only at the remote.

Layout (see ``config.compute_agent_layout``): the agent dir (``workspace_root``)
is the repo's ``<subdir>/`` node; its parent is the git working-tree root
(``clone_path``). For a repo-root agent (``subdir`` is None) the clone root and
the agent dir are the same directory.

Remote kinds (``auth_hint``): an **external** remote (``ssh`` / ``https`` /
anything else) authenticates with the developer's own git setup, as above. A
**cinna** remote (``auth_hint == "cinna"``) is a repository cinna-core hosts
for the team library; git authenticates to it with the CLI token the workspace
already holds, passed to the git child through environment-provided config
(:func:`remote_auth_env`) — never in argv, never in ``.git/config``, never
logged. ``cinna library`` (:mod:`cinna.library`) drives the same
:func:`run_git` with the account token.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path
from urllib.parse import urlsplit

import click
from rich.markup import escape

from cinna import console
from cinna.client import PlatformClient
from cinna.platform_compat import line_end_of
from cinna.config import (
    CinnaConfig,
    GitLayout,
    clone_root,
    save_config,
    upsert_agent_registry,
)

logger = logging.getLogger("cinna.git")


# ── Backend coordinates (GET /api/v1/cli/git-coordinates) ─────────────────


@dataclass
class GitCoordinates:
    vcs_enabled: bool = False
    repo_url: str | None = None
    subdir: str | None = None
    ref: str | None = None
    sync_direction: str | None = None
    last_synced_commit: str | None = None
    auth_hint: str | None = None

    @classmethod
    def from_dict(cls, data: dict) -> "GitCoordinates":
        if not isinstance(data, dict):
            return cls()
        known = {k: data.get(k) for k in cls.__dataclass_fields__}
        known["vcs_enabled"] = bool(known.get("vcs_enabled"))
        return cls(**known)

    @property
    def effective_ref(self) -> str:
        return self.ref or "main"

    def allows_push(self) -> bool:
        return (self.sync_direction or "bidirectional") in ("push", "bidirectional")

    def allows_pull(self) -> bool:
        return (self.sync_direction or "bidirectional") in ("pull", "bidirectional")

    @property
    def is_cinna(self) -> bool:
        """The repo is hosted by cinna-core: git authenticates with the CLI token."""
        return self.auth_hint == CINNA_AUTH_HINT


def fetch_coordinates(client: PlatformClient) -> GitCoordinates:
    """Fetch the agent's git coordinates from the backend."""
    return GitCoordinates.from_dict(client.get_git_coordinates())


# ── git subprocess plumbing ───────────────────────────────────────────────

#: ``auth_hint`` of a repository cinna-core hosts (the team library, or a cloud
#: agent whose git source points at one).
CINNA_AUTH_HINT = "cinna"


@dataclass(frozen=True)
class RemoteAuth:
    """A token for one cinna remote: what :func:`remote_auth_env` injects.

    ``url`` is any URL on the remote's origin (the clone URL will do); the
    header is scoped to ``<scheme>://<host>[:port]/`` so git never sends it
    anywhere else. ``repr`` hides the token so a stray log line cannot carry it.
    """

    url: str
    token: str

    def __repr__(self) -> str:
        return f"RemoteAuth(url={self.url!r}, token=<hidden>)"


def remote_auth_env(auth: RemoteAuth, base: dict | None = None) -> dict:
    """``base`` (default ``os.environ``) plus the token as env-provided git config.

    README §4.4 of the team-sharing plan: ``GIT_CONFIG_COUNT`` /
    ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n`` set
    ``http.<origin>/.extraHeader``, so the token is in neither argv nor
    ``.git/config``. Appended after any ``GIT_CONFIG_*`` entries the caller's
    environment already carries rather than replacing them. Needs git ≥ 2.31.
    ``GIT_TERMINAL_PROMPT=0`` turns a refused token into a failure instead of a
    username prompt that would hang a driver.
    """
    env = dict(os.environ if base is None else base)
    parts = urlsplit(auth.url)
    if not parts.scheme or not parts.netloc:
        raise click.ClickException(f"Not a usable remote URL: {auth.url}")
    try:
        n = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        n = 0
    env[f"GIT_CONFIG_KEY_{n}"] = f"http.{parts.scheme}://{parts.netloc}/.extraHeader"
    env[f"GIT_CONFIG_VALUE_{n}"] = f"Authorization: Bearer {auth.token}"
    env["GIT_CONFIG_COUNT"] = str(n + 1)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git_available() -> bool:
    return shutil.which("git") is not None


#: ``GIT_CONFIG_COUNT`` (how the token reaches git) arrived in git 2.31.
MIN_TOKEN_GIT = (2, 31)


def require_token_capable_git() -> None:
    """Refuse before any cinna-remote operation when git cannot take the token.

    An older git silently ignores ``GIT_CONFIG_*`` and the request goes out
    unauthenticated; that 401 would read as a token problem, so say the real one.
    """
    if not git_available():
        raise click.ClickException(
            "git is not installed or not on PATH — install git (2.31 or newer)."
        )
    out = run_git(["--version"], Path.cwd()).stdout or ""
    m = re.search(r"(\d+)\.(\d+)", out)
    if m and (int(m.group(1)), int(m.group(2))) < MIN_TOKEN_GIT:
        raise click.ClickException(
            f"{out.strip()} is too old for cinna remotes: git 2.31 or newer is "
            "needed to pass the token without writing it to disk. Upgrade git."
        )


def run_git(
    args: list[str],
    cwd: Path,
    *,
    check: bool = False,
    capture: bool = True,
    auth: RemoteAuth | None = None,
    extra_env: dict | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess:
    """Run ``git <args>`` in ``cwd`` with the developer's own environment.

    Without ``auth`` there is no credential injection: the dev's git config,
    credential helpers and ``ssh-agent`` drive auth (the deploy key is
    host-side only). With ``auth`` (a cinna remote) the token travels in the
    child's environment only; the debug line logs argv, which never holds it.
    ``extra_env`` adds plain variables (``GIT_INDEX_FILE`` for a throwaway
    index).
    """
    cmd = ["git", *args]
    logger.debug(
        "exec: %s (cwd=%s%s)", " ".join(cmd), cwd, ", cinna auth" if auth else ""
    )
    env = remote_auth_env(auth) if auth else os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        check=check,
        **({"input": stdin} if stdin is not None else {}),
    )


def agent_remote_auth(config: CinnaConfig, workspace_root: Path, url: str) -> RemoteAuth:
    """The per-agent CLI token as a :class:`RemoteAuth`, re-minted when expired.

    An expired token is re-minted through the account workspace above the
    agent (the path ``cinna doctor`` uses); without one, the message names
    ``cinna set-token``, the per-agent refresh.
    """
    from cinna.auth import is_token_expired

    if is_token_expired(config.cli_token):
        try:
            from cinna.doctor import _make_remint

            _make_remint(config.agent_id, workspace_root)()
        except click.ClickException as exc:
            raise click.ClickException(
                "This agent's CLI token has expired and could not be re-minted "
                f"({exc.format_message()}).\nRefresh it with 'cinna set-token' "
                "from the agent's Local Development page."
            ) from exc
        from cinna.config import load_config

        config.cli_token = load_config(workspace_root).cli_token
    return RemoteAuth(url=url, token=config.cli_token)


def _layout_auth(config: CinnaConfig, workspace_root: Path) -> RemoteAuth | None:
    """Auth for the linked remote: a token for ``cinna``, ``None`` for external."""
    g = config.git
    if g is None or g.auth_hint != CINNA_AUTH_HINT or not g.repo_url:
        return None
    return agent_remote_auth(config, workspace_root, g.repo_url)


def auth_failure_hint(detail: str) -> str:
    """A sentence for git's ``401`` / ``403`` against a cinna remote, or ``""``."""
    if "403" in detail:
        return (
            "\n\nThe platform refused access to this repository (403): your "
            "account has no access to it, or only read access."
        )
    # With GIT_TERMINAL_PROMPT=0 a 401 surfaces as git failing to prompt.
    if any(
        s in detail
        for s in ("401", "Authentication failed", "could not read Username")
    ):
        return (
            "\n\nThe platform did not accept the CLI token (401). Refresh it "
            "('cinna set-token', or 'cinna account set-token' for an account "
            "workspace) and retry."
        )
    return ""


def _git_or_raise(args: list[str], cwd: Path, what: str) -> subprocess.CompletedProcess:
    result = run_git(args, cwd)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise click.ClickException(f"{what} failed:\n{detail}")
    return result


def is_linked(clone: Path) -> bool:
    """True when ``clone`` is already a git working tree (has ``.git``)."""
    return (clone / ".git").exists()


def _prefix(subdir: str | None) -> str:
    """Path prefix for the agent within the clone (``"sub/"`` or ``""``)."""
    return f"{subdir}/" if subdir else ""


# ── credentials/ never goes through git ───────────────────────────────────


def _credentials_paths(subdir: str | None) -> list[str]:
    """The agent's ``credentials`` in both tree layouts (v2: under ``workspace/``;
    v3: at the agent root), relative to the clone."""
    prefix = _prefix(subdir)
    return [f"{prefix}workspace/credentials", f"{prefix}credentials"]


def _only_credentials(subdir: str | None) -> list[str]:
    # icase: on a case-insensitive disk ``Credentials/`` is the same folder.
    return [f":(icase,literal){p}" for p in _credentials_paths(subdir)]


def _but_credentials(subdir: str | None) -> list[str]:
    """The agent without ``credentials/``, and without ``fetched/`` (one-time copies
    from ``cinna sync get``)."""
    return [
        f":(literal){subdir}" if subdir else ".",
        f":(exclude,literal){_prefix(subdir)}fetched",
        *(f":(exclude,icase,literal){p}" for p in _credentials_paths(subdir)),
    ]


def _names(result: subprocess.CompletedProcess, what: str) -> list[str]:
    """Paths from a ``-z`` listing; raises when git could not list them."""
    if result.returncode != 0:
        raise click.ClickException(f"{what} failed:\n{(result.stderr or '').strip()}")
    return [p for p in (result.stdout or "").split("\0") if p]


def _git_path(clone: Path, name: str) -> Path:
    """Where git keeps ``name`` for this clone (``.git`` may be a file)."""
    out = run_git(["rev-parse", "--git-path", name], clone).stdout or ""
    return clone / (out.strip() or f".git/{name}")


def _stage_all_but_credentials(clone: Path, subdir: str | None) -> None:
    """``git add`` for the agent, leaving ``credentials/`` at its committed state.

    Two steps, because one ``git add`` with an exclude exits 1 when the excluded
    folder is also git-ignored.
    """
    paths = _but_credentials(subdir)
    _git_or_raise(["add", "-u", "--", *paths], clone, "git add")
    new = _names(
        run_git(
            ["ls-files", "--others", "--exclude-standard", "-z", "--", *paths], clone
        ),
        "git ls-files",
    )
    if new:
        added = run_git(
            ["--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul"],
            clone,
            stdin="\0".join(new),
        )
        if added.returncode != 0:
            raise click.ClickException(f"git add failed:\n{(added.stderr or '').strip()}")

    # Whatever a plain `git add` / `git rm` staged before this command.
    only = _only_credentials(subdir)
    staged = _names(
        run_git(["diff", "--cached", "--name-only", "--no-renames", "-z", "--", *only], clone),
        "git diff",
    )
    if not staged:
        return
    if _git_path(clone, "MERGE_HEAD").exists():
        # Unstaging here would undo the other side's change in the merge commit.
        raise click.ClickException(
            "This merge changes files in credentials/, which cinna never commits: "
            f"{', '.join(staged)}\nFinish the merge with plain git."
        )
    _git_or_raise(["reset", "-q", "HEAD", "--", *only], clone, "git reset")


def _warn_tracked_credentials(clone: Path, subdir: str | None) -> None:
    """Name the tracked files under ``credentials/``, once per set of files."""
    tracked = _names(
        run_git(["ls-files", "-z", "--", *_only_credentials(subdir)], clone),
        "git ls-files",
    )
    seen = _git_path(clone, "cinna-credentials-warned")
    names = "\n".join(tracked)
    if not tracked or (seen.is_file() and seen.read_text(encoding="utf-8") == names):
        return
    console.warn(
        "This repository tracks files in credentials/. cinna leaves them as "
        "committed and will not commit changes to them: "
        + ", ".join(escape(t) for t in tracked)
    )
    seen.write_text(names, encoding="utf-8")


def tracked_under(folder: Path) -> list[str] | None:
    """Git-tracked files in ``folder``; None when git could not tell.

    Asks from the folder and from its parent, so a repository (or submodule)
    starting at the folder itself counts too.
    """
    if not any((d / ".git").exists() for d in [folder, *folder.resolve().parents]):
        return []
    tracked: list[str] = []
    for cwd, spec in (
        (folder, "."),
        (folder.parent, f":(icase,literal){folder.name}"),
    ):
        try:
            result = run_git(["ls-files", "-z", "--", spec], cwd)
        except (OSError, UnicodeError):
            return None
        if result.returncode != 0:
            # Only the folder's own .git exists, so the parent is in no repository.
            if cwd != folder and not any(
                (d / ".git").exists() for d in folder.resolve().parents
            ):
                continue
            return None
        tracked += [p for p in result.stdout.split("\0") if p]
    return sorted(set(tracked))


def _tracks_credentials(
    clone: Path, subdir: str | None, url: str, ref: str, auth: RemoteAuth | None
) -> bool:
    """Whether the repository has files in ``credentials/``, here or on the remote.

    The remote is read through a throwaway repository: nothing here changes.
    """
    only = _only_credentials(subdir)
    if is_linked(clone) and _names(run_git(["ls-files", "-z", "--", *only], clone), "git ls-files"):
        return True
    wanted = {p.casefold() + "/" for p in _credentials_paths(subdir)}
    with tempfile.TemporaryDirectory(prefix="cinna-git-") as tmp:
        bare = Path(tmp)
        _git_or_raise(["init", "-q", "--bare"], bare, "git init")
        fetch = run_git(["fetch", "-q", "--depth=1", url, ref], bare, auth=auth)
        if fetch.returncode != 0:
            detail = (fetch.stderr or "").strip()
            raise click.ClickException(
                f"git fetch failed:\n{detail}{auth_failure_hint(detail) if auth else ''}"
            )
        names = _names(
            run_git(["ls-tree", "-r", "-z", "--name-only", "FETCH_HEAD"], bare), "git ls-tree"
        )
    return any(n.casefold().startswith(w) for n in names for w in wanted)


def refuse_while_old_session(
    config: CinnaConfig,
    workspace_root: Path,
    subdir: str | None,
    url: str,
    ref: str,
    auth: RemoteAuth | None,
) -> None:
    """Stop before git writes or deletes tracked ``credentials/`` files that a sync
    session would carry into the container.

    Sessions from cinna-cli 0.8.0 and older do, paused and halted ones included.
    When the Mutagen daemon does not answer, only a repository with such files is
    refused. Without Mutagen, or without any saved session, nothing is.
    """
    from cinna import sync_session
    from cinna.errors import MutagenNotFoundError
    from cinna.mutagen_names import any_saved_session, mutagen_binary

    if shutil.which(mutagen_binary()) is None or not any_saved_session():
        return
    folder = workspace_root / "workspace" / "credentials"
    try:
        sessions = sync_session.query_sessions(config)
    except MutagenNotFoundError:  # CINNA_MUTAGEN_BIN names a file that does not run
        sessions = None
    if sessions is None:
        if _tracks_credentials(clone_root(config, workspace_root), subdir, url, ref, auth):
            raise click.ClickException(
                "This repository tracks files in credentials/, and the Mutagen daemon "
                "did not answer, so an old sync session could carry them into the "
                "container. Nothing was changed. Run 'cinna doctor', then try again."
            )
        return
    carriers = sync_session.sessions_carrying_credentials(config, folder, sessions)
    if carriers:
        names = ", ".join(s.get("name") or s.get("identifier", "?") for s in carriers)
        raise click.ClickException(
            f"An old sync session ({names}) still syncs credentials/, so git changes "
            "there would reach the container. Nothing was changed. Run 'cinna sync "
            "push' to replace it, or 'cinna doctor' if it is stuck, then "
            "try again."
        )


# ── Linking ───────────────────────────────────────────────────────────────


@dataclass
class LinkResult:
    workspace_root: Path
    clone: Path
    subdir: str | None
    ref: str
    relayout_moved: bool = False


def _relayout_agent_dir(
    clone: Path, old_subdir: str | None, new_subdir: str | None
) -> Path:
    """Move the agent dir so it sits at the backend's ``<subdir>`` within ``clone``.

    A pure local rename (no re-download): used when a folder set up before VCS
    guessed ``subdir`` from the agent slug but the backend assigned a different
    one. Returns the new ``workspace_root``. No-op when they already match.
    """
    old_dir = clone / old_subdir if old_subdir else clone
    new_dir = clone / new_subdir if new_subdir else clone
    if old_dir.resolve() == new_dir.resolve():
        return new_dir

    logger.info("Relayout: moving agent dir %s -> %s", old_dir, new_dir)
    if new_subdir is None:
        # Collapse a guessed subdir into the clone root (repo-root agent).
        for item in list(old_dir.iterdir()):
            shutil.move(str(item), str(clone / item.name))
        old_dir.rmdir()
        return clone

    new_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old_dir), str(new_dir))
    return new_dir


def link(
    config: CinnaConfig,
    client: PlatformClient,
    workspace_root: Path,
    coords: GitCoordinates | None = None,
) -> LinkResult:
    """Run the Section-4 link sequence and persist the git layout.

    Idempotent-ish: re-running on an already-linked clone re-fetches and
    re-points the index, which is harmless. The caller is responsible for
    restarting any live Mutagen session if ``relayout_moved`` is True (the
    alpha endpoint changed).
    """
    if not git_available():
        raise click.ClickException(
            "git is not installed or not on PATH — install git to use "
            "cinna's git-versioning helpers."
        )
    if coords is None:
        coords = fetch_coordinates(client)
    if not coords.vcs_enabled:
        raise click.ClickException(
            "This agent is not git-versioned. Enable Git Versioning in the "
            "agent's settings on the platform first."
        )
    if not coords.repo_url:
        raise click.ClickException(
            "Backend reported the agent is git-versioned but returned no "
            "repo_url. Connect the git source from the platform UI first."
        )
    if config.git is None:
        # Legacy flat workspace predating the Model-A layout: never auto-convert.
        raise click.ClickException(
            "This agent is now git-versioned, but this local folder isn't laid "
            "out as a git working tree.\nRun 'cinna disconnect' here and re-sync "
            "(cinna setup / cinna agent sync) to get git support."
        )

    if coords.is_cinna:
        require_token_capable_git()
    refuse_while_old_session(
        config,
        workspace_root,
        coords.subdir or None,
        coords.repo_url,
        coords.effective_ref,
        agent_remote_auth(config, workspace_root, coords.repo_url) if coords.is_cinna else None,
    )

    clone = clone_root(config, workspace_root)
    clone.mkdir(parents=True, exist_ok=True)

    # Reconcile the on-disk subdir with the backend's canonical one.
    local_subdir = config.git.subdir
    new_subdir = coords.subdir or None
    relayout_moved = False
    if (local_subdir or None) != new_subdir:
        console.warn(
            f"Backend subdir '{new_subdir}' differs from the local layout "
            f"'{local_subdir}'. Relaying out the folder locally (no re-download)."
        )
        workspace_root = _relayout_agent_dir(clone, local_subdir, new_subdir)
        relayout_moved = True

    subdir = new_subdir
    prefix = _prefix(subdir)
    ref = coords.effective_ref

    auth = None
    if coords.is_cinna:
        require_token_capable_git()
        auth = agent_remote_auth(config, workspace_root, coords.repo_url)
    elif coords.auth_hint == "ssh":
        console.status(
            f"This repo uses SSH — ensure your own SSH key can access {coords.repo_url} "
            "(the platform's deploy key is not used locally)."
        )

    # 2. git init + branch + remote (idempotent)
    if not is_linked(clone):
        _git_or_raise(["init", "-q"], clone, "git init")
        # Put HEAD on the tracked branch up front so commits land on <ref>.
        run_git(["symbolic-ref", "HEAD", f"refs/heads/{ref}"], clone)
    # The workspace tarball doesn't preserve the executable bit and Mutagen syncs
    # with portable permissions, so the local clone must not track file-mode
    # changes — otherwise every `.sh`/`.py` whose x-bit got normalized shows up as
    # a spurious mode-only modification a commit would propagate.
    run_git(["config", "core.fileMode", "false"], clone)
    if run_git(["remote", "get-url", "origin"], clone).returncode != 0:
        _git_or_raise(
            ["remote", "add", "origin", coords.repo_url], clone, "git remote add"
        )
    else:
        run_git(["remote", "set-url", "origin", coords.repo_url], clone)

    # 3. sparse cone-checkout of just this agent's subdir (multi-agent repos)
    if subdir:
        run_git(["sparse-checkout", "init", "--cone"], clone)
        _git_or_raise(
            ["sparse-checkout", "set", subdir], clone, "git sparse-checkout set"
        )

    # 4. fetch with the developer's own credentials (the CLI token for cinna)
    fetch = run_git(["fetch", "--depth=1", "origin", ref], clone, auth=auth)
    if fetch.returncode != 0:
        detail = (fetch.stderr or fetch.stdout or "").strip()
        hint = auth_failure_hint(detail) if auth else ""
        if coords.auth_hint == "ssh" and (
            "Permission denied" in detail or "publickey" in detail
        ):
            hint = (
                "\n\nThis repo uses SSH; ensure your own SSH key has access to "
                f"{coords.repo_url}."
            )
        raise click.ClickException(f"git fetch failed:\n{detail}{hint}")

    # 6. point the index at the remote tree WITHOUT touching the working files —
    #    the backend's in-flight changes then show up as ordinary uncommitted
    #    edits, ready for the dev to review and commit. --mixed, never --hard.
    _git_or_raise(["reset", "--mixed", "FETCH_HEAD"], clone, "git reset")

    # The live `GET /workspace` tarball can be a *subset* of the committed tree
    # (the backend populates git and the live workspace by different paths — e.g.
    # `plugins/**`, empty-dir `.gitkeep` markers). Those committed-but-absent
    # files would otherwise show as mass deletions and a naive commit would wipe
    # them from the repo. Restore every tracked-but-missing file so the working
    # tree is the committed baseline + only the env's genuine in-flight edits.
    restored = _restore_deleted_tracked(clone)
    if restored:
        console.status(
            f"Restored {restored} file(s) tracked in the repo but absent from "
            "the live env (kept the repo intact; only real edits stay uncommitted)."
        )

    # Force the backend-owned files (manifest + .gitignore) to their committed
    # versions even if the live copy differs; the dev never hand-edits these.
    for f in (f"{prefix}cinna.agent.json", f"{prefix}.gitignore"):
        run_git(["checkout", "--", f], clone)

    run_git(["branch", f"--set-upstream-to=origin/{ref}", ref], clone)
    _write_local_excludes(clone, workspace_root, subdir)

    # 8. persist the layout (config + registry)
    config.git = GitLayout(
        clone_path=str(clone),
        subdir=subdir,
        vcs_enabled=True,
        repo_url=coords.repo_url,
        ref=ref,
        sync_direction=coords.sync_direction,
        auth_hint=coords.auth_hint,
        last_synced_commit=coords.last_synced_commit,
    )
    save_config(config, workspace_root)
    upsert_agent_registry(
        config.agent_id,
        config.platform_url,
        config.cli_token,
        workspace_root,
        frontend_url=config.frontend_url,
        git=asdict(config.git),
    )
    _refresh_claude_md(config, workspace_root)
    return LinkResult(
        workspace_root=workspace_root,
        clone=clone,
        subdir=subdir,
        ref=ref,
        relayout_moved=relayout_moved,
    )


# CLI-only artifacts that must NEVER be committed — they don't exist on the
# backend, so the committed ``.gitignore`` (which ``link`` restores) won't mention
# them. ``.cinna/`` in particular holds the long-lived CLI token. These are
# written to ``.git/info/exclude`` (local, per-clone, not committed) as a hard
# guarantee independent of the backend gitignore. Patterns without a leading
# slash match at any depth, so one block covers every agent in a multi-agent
# clone. Mirrors ``context.generate_gitignore`` + ``bootstrap.GENERATED_WORKSPACE_FILES``.
_LOCAL_EXCLUDES = (
    ".cinna/",
    ".claude/settings.local.json",
    "CLAUDE.md",
    "CHAT_TESTING.md",
    "GIT_VERSIONING.md",
    "BUILDING_AGENT.md",
    "WEBAPP_BUILDING.md",
    "COMPLEX_AGENT_DESIGN.md",
    "REST_API_BUILDING.md",
    "AGENT_DESIGN_PATTERNS.md",
    ".mcp.json",
    "opencode.json",
    "cinna.log",
    "mutagen.yml",
    "*.conflict.*",  # Mutagen conflict copies (doc §7)
    "**/workspace/credentials",  # v3's agent-root credentials: see the writer
)

_EXCLUDE_MARKER = "# cinna: local-only artifacts (never commit)"


def _restore_deleted_tracked(clone: Path) -> int:
    """Restore tracked files that exist in the index but are missing on disk.

    After ``reset --mixed`` the index holds the full committed tree, but link only
    laid down the agent's workspace tarball — so two classes of committed file are
    missing on disk and read as phantom deletions:

    * **Inside the subdir** — versioned ``plugins/**`` (installed via the UI /
      remote plugin repos but kept in git so they survive if that connection is
      lost) and empty-dir ``.gitkeep`` markers the tarball omits.
    * **At the repo root** — shared files like ``README.md`` / a top-level
      ``.gitignore`` that cone-mode sparse-checkout includes but the tarball
      (workspace-only) never wrote. Left deleted, these keep the working tree
      permanently dirty and block ``git pull --rebase``.

    Restoring every *in-cone* deleted file (``ls-files --deleted`` already skips
    out-of-cone siblings via skip-worktree) keeps the repo intact and the tree
    clean, leaving only genuinely-modified files as in-flight edits. Returns the
    number of files restored.
    """
    res = run_git(["ls-files", "--deleted", "-z"], clone)
    paths = [p for p in (res.stdout or "").split("\0") if p]
    # Batch the checkout so a large plugin tree doesn't overflow argv limits.
    for i in range(0, len(paths), 400):
        run_git(["checkout", "--", *paths[i : i + 400]], clone)
    return len(paths)


def _write_local_excludes(
    clone: Path, workspace_root: Path | None = None, subdir: str | None = None
) -> None:
    """Refresh cinna's CLI-only artifacts in ``.git/info/exclude`` (idempotent).

    Combines the static artifact list with the *actual* generated prompt-reference
    docs present in this checkout (``WEBAPP_BUILDING.md``, ``REST_API_BUILDING.md``,
    …) so a new guide the CLI adds later is excluded without editing this list.
    Rewrites cinna's managed block on every call so upgrades take effect.
    """
    agent_root = re.sub(r"([\\*?\[\] ])", r"\\\1", _prefix(subdir))
    patterns = [*_LOCAL_EXCLUDES, f"/{agent_root}credentials", f"/{agent_root}fetched/"]
    if workspace_root is not None:
        try:
            from cinna.context import list_synced_prompt_refs

            patterns += list_synced_prompt_refs(workspace_root)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not enumerate synced prompt refs: %s", exc)
    # De-dupe while keeping order stable.
    seen: set[str] = set()
    patterns = [p for p in patterns if not (p in seen or seen.add(p))]

    exclude = clone / ".git" / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        line_end = line_end_of(exclude)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        idx = existing.find(_EXCLUDE_MARKER)
        if idx != -1:  # drop our previously-written block (kept at EOF)
            existing = existing[:idx]
        head = existing.rstrip("\n")
        block = "\n".join([_EXCLUDE_MARKER, *patterns])
        out = (head + "\n\n" if head else "") + block + "\n"
        exclude.write_text(out, encoding="utf-8", newline=line_end)
    except OSError as exc:
        logger.debug("Could not write .git/info/exclude: %s", exc)


# ── Developer workflow wrappers (thin, fail-loud) ─────────────────────────


def _require_linked(config: CinnaConfig, workspace_root: Path) -> tuple[Path, str | None, str]:
    """Return ``(clone, subdir, ref)`` or raise if the agent isn't linked."""
    if config.git is None or not config.git.vcs_enabled:
        raise click.ClickException(
            "This agent isn't linked to git yet. Run 'cinna git link' first."
        )
    clone = clone_root(config, workspace_root)
    if not is_linked(clone):
        raise click.ClickException(
            f"No git working tree found at {clone}. Run 'cinna git link' to "
            "recreate it."
        )
    return clone, config.git.subdir, config.git.ref or "main"


def status(config: CinnaConfig, workspace_root: Path) -> str:
    """``git status`` (short) of what ``commit`` would take: the agent's subdir
    without ``credentials/``."""
    clone, subdir, _ = _require_linked(config, workspace_root)
    args = ["status", "--short", "--branch", "--", *_but_credentials(subdir)]
    result = run_git(args, clone)
    return (result.stdout or "").rstrip()


def commit(config: CinnaConfig, workspace_root: Path, message: str) -> bool:
    """Stage the agent's subdir and commit. Returns False when nothing changed.

    Honors the committed ``.gitignore``. ``credentials/`` is left out whatever
    that file says: no addition, change or deletion, tracked or not.
    """
    clone, subdir, _ = _require_linked(config, workspace_root)
    _stage_all_but_credentials(clone, subdir)
    _warn_tracked_credentials(clone, subdir)

    diff = run_git(["diff", "--cached", "--quiet"], clone)
    if diff.returncode == 0:
        return False  # nothing staged

    _git_or_raise(["commit", "-m", message], clone, "git commit")
    return True


def push(config: CinnaConfig, workspace_root: Path) -> None:
    """Push the agent's branch to the remote (fast-forward only, fail-loud)."""
    clone, _, ref = _require_linked(config, workspace_root)
    if config.git and not GitCoordinates(
        sync_direction=config.git.sync_direction
    ).allows_push():
        raise click.ClickException(
            "This agent's git source is pull-only (sync_direction=pull); local "
            "pushes are rejected. Edit on the platform side instead."
        )
    auth = _layout_auth(config, workspace_root)
    result = run_git(["push", "origin", ref], clone, auth=auth)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if auth and ("non-fast-forward" in detail or "[rejected]" in detail):
            raise click.ClickException(
                "Push rejected — the remote advanced (someone, or the backend, "
                "pushed first).\nReconcile with 'cinna git pull', then "
                "'cinna git push' again. Never force-push a shared agent ref."
            )
        if "non-fast-forward" in detail or "[rejected]" in detail:
            raise click.ClickException(
                "Push rejected — the remote advanced (someone, or the backend, "
                f"pushed first).\nReconcile with:\n\n  git -C {clone} pull --rebase "
                f"origin {ref}\n\nthen 'cinna git push' again. Never force-push a "
                "shared agent ref."
            )
        raise click.ClickException(
            f"git push failed:\n{detail}{auth_failure_hint(detail) if auth else ''}"
        )


def pull(config: CinnaConfig, workspace_root: Path) -> None:
    """Rebase-pull the remote into the local working tree.

    Changes to tracked ``credentials/`` files can never be committed here, so
    they must not count as "unstaged changes", which a rebase refuses. They are
    marked assume-unchanged for the pull. Git still refuses to overwrite one that
    the remote changed too.
    """
    clone, subdir, ref = _require_linked(config, workspace_root)
    auth = _layout_auth(config, workspace_root)
    url = (run_git(["remote", "get-url", "origin"], clone).stdout or "").strip()
    refuse_while_old_session(config, workspace_root, subdir, url, ref, auth)
    changed = _names(
        run_git(["diff", "--name-only", "-z", "--", *_only_credentials(subdir)], clone),
        "git diff",
    )

    def mark(flag: str) -> None:
        if changed:
            run_git(["update-index", "-z", flag, "--stdin"], clone, stdin="\0".join(changed) + "\0")

    mark("--assume-unchanged")
    try:
        result = run_git(["pull", "--rebase", "origin", ref], clone, auth=auth)
    finally:
        # A rebase that stopped on a conflict needs the marks to continue.
        if not any(_git_path(clone, d).exists() for d in ("rebase-merge", "rebase-apply")):
            mark("--no-assume-unchanged")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        hint = auth_failure_hint(detail) if auth else ""
        if hint:
            raise click.ClickException(f"git pull failed:\n{detail}{hint}")
        raise click.ClickException(
            f"git pull --rebase failed:\n{detail}\n\nResolve the conflict in "
            f"{clone}, finish the rebase, and re-run."
        )


def checkout_version(
    config: CinnaConfig,
    workspace_root: Path,
    ref_or_commit: str,
    *,
    include_manifest: bool = False,
) -> list[str]:
    """Restore a past version's workspace files into the tree WITHOUT moving HEAD.

    The restored ``workspace/**`` files become ordinary uncommitted changes;
    Mutagen then mirrors them into the running container, so the live agent
    picks up that version's prompts/scripts immediately (debug / rollback,
    no commit required). With ``include_manifest`` the backend-owned
    ``cinna.agent.json`` is restored too — but note Mutagen does not sync the
    manifest (it lives outside ``workspace/``), so a manifest reload still needs
    the backend (UI "Pull" or the GitOps webhook).

    ``credentials/`` is neither restored nor changed.

    Returns the list of restored top-level paths.
    """
    clone, subdir, _ = _require_linked(config, workspace_root)
    prefix = _prefix(subdir)
    targets = [f"{prefix}workspace"]
    if include_manifest:
        targets.append(f"{prefix}cinna.agent.json")

    restored: list[str] = []
    for target in targets:
        paths = [target, *_but_credentials(subdir)[1:]]
        result = run_git(["checkout", ref_or_commit, "--", *paths], clone)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            # A missing manifest at that ref is non-fatal.
            if target.endswith("cinna.agent.json"):
                logger.debug("manifest not present at %s: %s", ref_or_commit, detail)
                continue
            raise click.ClickException(
                f"git checkout {ref_or_commit} -- {target} failed:\n{detail}"
            )
        restored.append(target)
    return restored


def log_oneline(config: CinnaConfig, workspace_root: Path, limit: int = 15) -> str:
    """Recent commits touching the agent's subdir (for ``cinna git checkout`` UX)."""
    clone, subdir, _ = _require_linked(config, workspace_root)
    args = ["log", f"-n{limit}", "--oneline", "--no-decorate"]
    if subdir:
        args += ["--", subdir]
    return (run_git(args, clone).stdout or "").rstrip()


def unlink(config: CinnaConfig, workspace_root: Path) -> None:
    """Stop offering git helpers for this agent. Leaves ``.git`` in place.

    Flips the local link flag off (preserving the recorded layout so a later
    ``cinna git link`` reuses the same clone) and drops the registry git block.
    Never deletes the developer's repository or history.
    """
    if config.git is not None:
        config.git.vcs_enabled = False
        save_config(config, workspace_root)
    upsert_agent_registry(
        config.agent_id,
        config.platform_url,
        config.cli_token,
        workspace_root,
        frontend_url=config.frontend_url,
        git=None,
    )
    _refresh_claude_md(config, workspace_root)


def _refresh_claude_md(config: CinnaConfig, workspace_root: Path) -> None:
    """Re-render CLAUDE.md so its git-versioning pointer matches the new state.

    Best-effort: a regeneration failure must never fail a link/unlink (the guide
    pointer is advisory). Lazily imported to keep this module free of a static
    dependency on the context/template layer.
    """
    try:
        from cinna.context import regenerate_claude_md

        regenerate_claude_md(config, workspace_root)
    except Exception as exc:  # noqa: BLE001
        logger.debug("CLAUDE.md refresh after git link/unlink failed: %s", exc)
