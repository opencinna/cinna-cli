"""Thin wrapper around the Mutagen CLI.

Each workspace gets one Mutagen session named `cinna-<short-agent-id>` that
continuously syncs `./workspace` against the remote agent env via the
`cinna-sync-ssh` shim.
"""

import contextlib
import hashlib
import json
import logging
import os
import shlex
import shutil
import stat
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import click

from cinna.config import (
    CinnaConfig,
    GLOBAL_STATE_DIR,
    config_dir,
    load_config,
    upsert_agent_registry,
    workspace_dir,
)
from cinna import console, mutagen_files, platform_compat, sync_scope, sync_state
from cinna.errors import (
    EXIT_ERROR,
    CinnaExit,
    ConfigNotFoundError,
    MutagenNotFoundError,
    NotConnectedError,
    mutagen_start_error,
)
from cinna.mutagen_names import (  # session_name is re-exported
    MUTAGEN_PATH_FILE,
    any_saved_session,
    has_saved_session,
    may_have_session,
    mutagen_binary,
    session_name,
)
from cinna.sync_scope import MAX_FILE_SIZE, NEVER_SYNC, Scope, human_size

logger = logging.getLogger("cinna.sync_session")


@dataclass
class SyncStatus:
    session_name: str
    state: str  # "connected", "disconnected", "paused", "error", "unknown"
    pending_to_remote: int = 0
    pending_to_local: int = 0
    conflict_count: int = 0
    last_error: str | None = None
    raw: dict = field(default_factory=dict)

    @property
    def exists(self) -> bool:
        return self.state != "missing"


MUTAGEN_SSH_DIR = GLOBAL_STATE_DIR / "mutagen-ssh"


def _ensure_ssh_shim_dir() -> Path:
    """A directory whose `ssh` is the installed `cinna-sync-ssh`, and next to it the
    path of `mutagen` for the shim.

    Mutagen's `MUTAGEN_SSH_PATH` is a directory search path — it looks for an
    executable literally named `ssh` (`ssh.exe`) inside. Pointing it directly at the
    shim binary does not work; Mutagen reports "unable to locate command".

    Refreshed on each call so both stay in step with the current cinna install.
    """
    entry_point = platform_compat.ssh_entry_point()
    if entry_point is None:
        raise click.ClickException("cinna-sync-ssh was not found. Reinstall cinna-cli.")
    MUTAGEN_SSH_DIR.mkdir(parents=True, exist_ok=True)
    mutagen = shutil.which(mutagen_binary())
    if mutagen:
        _save_mutagen_path(os.path.abspath(mutagen))
    platform_compat.install_ssh_launcher(MUTAGEN_SSH_DIR, entry_point)
    return MUTAGEN_SSH_DIR


def _save_mutagen_path(mutagen: str) -> None:
    path = MUTAGEN_SSH_DIR / MUTAGEN_PATH_FILE
    try:
        if platform_compat.when_free(lambda: path.read_text("utf-8")) == mutagen:
            return
    except FileNotFoundError:
        pass
    tmp = path.with_name(f"{MUTAGEN_PATH_FILE}.{os.getpid()}.tmp")
    tmp.write_text(mutagen, "utf-8")
    platform_compat.when_free(lambda: tmp.replace(path))


def _mutagen_env(config: CinnaConfig) -> dict[str, str]:
    """Env vars Mutagen and the shim need.

    `MUTAGEN_SSH_PATH` points at our shim directory. The `CINNA_*` vars are
    kept as a fast-path hint for the shim; the authoritative source is the
    per-user `~/.cinna/agents.json` registry, which the shim consults on
    every invocation so a shared Mutagen daemon can serve multiple agents.
    """
    env = os.environ.copy()
    env["MUTAGEN_SSH_PATH"] = str(_ensure_ssh_shim_dir())
    env["CINNA_AGENT_ID"] = config.agent_id
    env["CINNA_CLI_TOKEN"] = config.cli_token
    env["CINNA_PLATFORM_URL"] = config.platform_url
    return env


def _run_mutagen(
    args: list[str],
    config: CinnaConfig,
    cwd: Path | None = None,
    check: bool = False,
    capture: bool = True,
) -> subprocess.CompletedProcess:
    """Run `mutagen <args>` with the right env. Raises ``MutagenNotFoundError`` when
    there is no such program."""
    cmd = [mutagen_binary(), *args]
    folder = platform_compat.mutagen_cwd(cwd)
    logger.debug("exec: %s (cwd=%s)", " ".join(cmd), folder)
    env = _mutagen_env(config)
    try:
        return subprocess.run(
            cmd,
            cwd=folder,
            env=env,
            capture_output=capture,
            text=True,
            encoding="utf-8",
            check=check,
        )
    except OSError as exc:
        raise mutagen_start_error(exc) from exc


def ensure_daemon_running(config: CinnaConfig) -> None:
    """Start the Mutagen daemon if it isn't already."""
    result = _run_mutagen(["daemon", "start"], config)
    if result.returncode != 0 and "already running" not in (result.stderr or ""):
        raise click.ClickException(
            f"Failed to start Mutagen daemon:\n{result.stderr.strip()}"
        )


# Mutagen's daemon captures its env at startup. If the user had a daemon running
# from an older cinna-cli (broken MUTAGEN_SSH_PATH) or from another Mutagen
# consumer, the env it uses to spawn `ssh` will be stale and `sync create`
# fails with one of these messages. Detecting the leaf string lets us restart
# the daemon once and retry transparently.
_STALE_DAEMON_MARKERS = (
    "unable to locate command",
    "unable to identify 'ssh' command",
)


def _looks_like_stale_daemon_error(stderr: str) -> bool:
    text = stderr or ""
    return any(marker in text for marker in _STALE_DAEMON_MARKERS)


# The backend closes the sync-stream WebSocket with code 1013 ("try again later")
# while it auto-activates a suspended agent environment. The shim surfaces this
# as a "received 1013 (try again later)" line and Mutagen reports it as a
# handshake EOF. Detect it so we can retry transparently instead of dumping the
# raw stack on the user.
_AGENT_ENV_WAKING_MARKERS = (
    "received 1013",
    "(try again later)",
    "received 4409",  # suspended again between our wake and the connection
)


def _looks_like_agent_env_waking(stderr: str, stdout: str = "") -> bool:
    text = (stderr or "") + "\n" + (stdout or "")
    return any(marker in text for marker in _AGENT_ENV_WAKING_MARKERS)


# Two retries spaced 5s apart give the backend ~10s to finish auto-activation
# before we give up. Auto-activation polls for "running" status with a 120s
# deadline server-side, but the WS handshake fails fast — each client retry
# re-triggers ensure_environment_running and re-polls.
_WAKING_RETRY_DELAYS_SECONDS = (5, 5)


def _restart_daemon(config: CinnaConfig) -> None:
    """Bounce the Mutagen daemon so it picks up our env on next spawn.

    Warning: this terminates any other Mutagen sessions the daemon is managing,
    not just cinna's. They will auto-resume on the next `mutagen sync list` /
    `cinna sync start`, but in-flight syncs pause briefly.
    """
    logger.info("Restarting Mutagen daemon to refresh its environment")
    console.warn("Restarting Mutagen daemon to pick up updated SSH transport…")
    _run_mutagen(["daemon", "stop"], config)
    start_result = _run_mutagen(["daemon", "start"], config)
    if start_result.returncode != 0 and "already running" not in (start_result.stderr or ""):
        raise click.ClickException(
            f"Failed to restart Mutagen daemon:\n{start_result.stderr.strip()}"
        )


def _list_sessions(config: CinnaConfig) -> list[dict]:
    """Return parsed session list from Mutagen.

    Mutagen 0.18.x has no ``--json`` flag; we render via a Go template that
    pipes the payload through ``json``. The top-level value is a list.
    """
    result = _run_mutagen(["sync", "list", "--template", "{{json .}}"], config)
    if result.returncode != 0:
        logger.debug("mutagen sync list failed: %s", result.stderr)
        return []
    stdout = (result.stdout or "").strip()
    if not stdout or stdout == "null":
        return []
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        logger.warning("Could not parse mutagen JSON: %s", exc)
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get("sessions") or [data]
    return []


def _named_sessions(config: CinnaConfig) -> list[dict]:
    """This agent's sessions. Normally one; Mutagen allows duplicate names."""
    target = session_name(config.agent_id)
    return [
        s
        for s in _list_sessions(config)
        if s.get("name") == target or s.get("identifier", "").endswith(target)
    ]


def _find_session(config: CinnaConfig) -> dict | None:
    return next(iter(_named_sessions(config)), None)


ROOT_LABEL = "cinna-root"


def _root_id(workspace: Path, create: bool = False) -> str | None:
    """The id of this very ``workspace/`` folder. It lives in ``workspace/.cinna/``,
    which never syncs, so it goes when the folder does."""
    path = workspace / ".cinna" / "root-id"
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        if not create:
            return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(uuid.uuid4().hex, encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def _must_not_run(session: dict) -> bool:
    """Whether resuming or flushing it could empty the container: its local folder
    was deleted, and perhaps created again, so what is missing there reads as
    deletions. A fresh session has no history and deletes nothing."""
    if (session.get("status") or "").lower().startswith("halted"):
        return True
    wanted = (session.get("labels") or {}).get(ROOT_LABEL)
    if wanted:
        return _root_id(_local_dir(session)) != wanted
    return _newer_than_session(session) is True


def _newer_than_session(session: dict) -> bool | None:
    """For a session from before the label: whether its local folder was created
    after it. None when unknown (Linux has no creation date)."""
    try:
        born = _local_dir(session).stat().st_birthtime
        created = datetime.strptime(session["creationTime"][:19], "%Y-%m-%dT%H:%M:%S")
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        return None
    return born > created.replace(tzinfo=timezone.utc).timestamp() + 5


def _why_not_resume(session: dict) -> str | None:
    """Why resuming this paused session could delete files in the container that
    nobody meant to delete there, or None.

    A session with an out-of-date scope syncs paths the current scope leaves out
    (``credentials/`` for one from 0.8.0 or older, ``app-data/`` for one from
    0.8.1). A local cleanup of such a path, which no longer syncs as far as the user
    knows, would arrive as a deletion. Its archive says what was there.
    """
    local = _local_dir(session)
    if _must_not_run(session):
        return f"{local} was deleted or replaced after the session was created"
    unlabelled = not (session.get("labels") or {}).get(ROOT_LABEL)
    if not unlabelled and has_never_sync(session) and scope_label(session) == sync_scope.load(
        local.parent
    ).digest:
        return None
    try:
        synced = mutagen_files.archive(session["identifier"])
        gone = mutagen_files.missing_locally(synced, local)
    except (OSError, ValueError, KeyError) as exc:
        return f"its history could not be read, so a local deletion cannot be ruled out ({exc})"
    if "" in gone:
        return f"{local} is missing"
    if scope_label(session) != sync_scope.load(local.parent).digest:
        scope = sync_scope.load(local.parent)
        lost = [p for p in gone if sync_scope.never_synced(p, True) or scope.ignored(p, True)
                or scope.ignored(p, False)]
        if lost:
            return (
                f"{lost[0]} was deleted here since, and it no longer syncs live, but this "
                "older session would still delete it in the container"
            )
    if unlabelled and _newer_than_session(session) is None:
        files = [p for p, _digest in synced.files() if not sync_scope.never_synced(p, False)]
        lost_paths = set(gone)
        missing = [p for p in files if lost_paths & {p, *map(str, PurePosixPath(p).parents)}]
        if len(missing) * 2 > len(files):
            return f"most of its files are missing in {local}, which would delete them in the container"
    return None


def _refuse_unsafe_resume(config: CinnaConfig, sessions: list[dict]) -> None:
    """Refuse when any of the sessions could carry a local deletion. Names each such
    session by its identifier: 'cinna doctor' offers an end for each of them."""
    unsafe = [(s, r) for s in sessions if s.get("paused") and (r := _why_not_resume(s))]
    if unsafe:
        what = "\n".join(
            f"  {s.get('identifier', '?')}: {reason}" for s, reason in unsafe
        )
        many = len(unsafe) > 1
        raise click.ClickException(
            f"Sync session {session_name(config.agent_id)} is paused and was not "
            f"resumed:\n{what}\nNothing was changed. Put the files back and try "
            f"again, or let 'cinna doctor' end the session{'s' if many else ''}: that "
            "deletes nothing, but edits made while it was paused can come back as "
            "conflicts."
        )


def _terminate_for_fresh(config: CinnaConfig, sessions: list[dict]) -> None:
    """End sessions that are about to be replaced. Deletes nothing on either side."""
    sync_state.set_wanted(config.agent_id, True)
    result = _run_mutagen(["sync", "terminate", *(s["identifier"] for s in sessions)], config)
    if result.returncode != 0:
        raise click.ClickException(
            f"Could not end the old sync session:\n{(result.stderr or '').strip()}"
        )


def _register(config: CinnaConfig, workspace_root: Path) -> None:
    """Let the SSH shim resolve this agent's credentials, even under a daemon
    started earlier for a different agent."""
    upsert_agent_registry(
        config.agent_id,
        config.platform_url,
        config.cli_token,
        workspace_root,
        frontend_url=config.frontend_url,
    )


def locked(config: CinnaConfig):
    """One command at a time may create, resume or replace this agent's session."""
    return sync_state.session_lock(
        config.agent_id,
        on_wait=lambda: console.status("Waiting for another cinna command on this agent…"),
    )


@contextlib.contextmanager
def locked_to_remove(config: CinnaConfig):
    """``locked()`` for a command that removes the agent's config or files. Hold it until
    the config is gone: a command that waits for it checks ``require_connected()``."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(locked(config))
        except TimeoutError:
            raise CinnaExit(
                EXIT_ERROR, "session_active",
                "Nothing was deleted: another cinna command is still working on this agent.",
            ) from None
        yield


def require_connected(config: CinnaConfig, workspace_root: Path) -> None:
    """Raise unless the folder still belongs to this agent. Call it under ``locked()``,
    before anything that registers the agent or creates a session: the config was read
    before the wait, and a ``disconnect`` may have come first. Without a config nobody
    would end the new session, and deleting the folder later would empty the container.

    Puts the token of the folder's config into ``config``: it may have been connected
    again, and ``agent unsync`` revokes the old token.
    """
    try:
        current = load_config(workspace_root)
    except ConfigNotFoundError:
        raise NotConnectedError(
            workspace_root, config.agent_name, "it was disconnected or moved"
        ) from None
    except (OSError, ValueError, TypeError) as exc:
        raise CinnaExit(
            EXIT_ERROR, "config_unreadable",
            f"The config in {config_dir(workspace_root)} can't be read: {exc}",
        ) from exc
    if current.agent_id != config.agent_id:
        raise NotConnectedError(
            workspace_root, config.agent_name, f"{current.agent_name} was set up there"
        )
    for name in ("platform_url", "frontend_url", "cli_token", "cli_token_id"):
        setattr(config, name, getattr(current, name))


def wake(config: CinnaConfig, workspace_root: Path | None = None) -> None:
    """Start the agent's environment and wait for it. The tunnel of a client that
    can pause never does that, so every command that needs it calls this first.

    An expired token is re-minted through the account, as in ``heal_session``. A
    server without the route (404) wakes on connect, as it always did.
    """
    from cinna.client import PlatformClient
    from cinna.errors import AuthenticationError, PlatformError

    def call() -> None:
        with PlatformClient(config) as client:
            if not client.wake(config.agent_id):
                logger.info("no wake route on this server; the tunnel wakes it")

    try:
        call()
    except (AuthenticationError, PlatformError) as exc:
        refused = isinstance(exc, AuthenticationError) or exc.status_code == 403
        if not refused or not _remint(config, workspace_root):
            raise
        call()


def _remint(config: CinnaConfig, workspace_root: Path | None) -> bool:
    """New CLI token through the account workspace above, put into ``config``."""
    if workspace_root is None:
        return False
    from cinna.config import load_config
    from cinna.doctor import _account_root_for, _make_remint

    if _account_root_for(workspace_root) is None:
        return False
    logger.info("token refused for %s; re-minting", config.agent_id)
    _make_remint(config.agent_id, workspace_root)()
    config.cli_token = load_config(workspace_root).cli_token
    return True


def start(config: CinnaConfig, workspace_root: Path) -> SyncStatus:
    """The session for an open ``cinna dev``, which owns it until it exits.

    A session on this folder is taken over, so edits made while it was paused
    sync as plain changes. It is reconnected, because the tunnel tells core
    "foreground" only when it opens. One that is halted, or on another folder, is
    replaced by a fresh one.
    """
    sync_state.mark_foreground(config.agent_id)
    try:
        with locked(config):
            require_connected(config, workspace_root)
            _register(config, workspace_root)
            wake(config, workspace_root)
            ensure_daemon_running(config)
            sessions = _named_sessions(config)
            if any(not has_never_sync(s) for s in sessions):
                migrate_session(config)
                migrated = _find_session(config)
                if migrated and _same_dir(_local_dir(migrated), workspace_dir(workspace_root)):
                    return _to_status(config, migrated)
                sessions = _named_sessions(config)
            away = [
                s
                for s in sessions
                if _must_not_run(s) or not _same_dir(_local_dir(s), workspace_dir(workspace_root))
            ]
            if away:
                _terminate_for_fresh(config, away)
            if len(away) < len(sessions):
                _run_mutagen(["sync", "pause", session_name(config.agent_id)], config)
            _ensure_locked(config, workspace_root)
            return status(config)
    except BaseException:
        sync_state.clear_foreground(config.agent_id)
        raise


def ensure_session(config: CinnaConfig, workspace_root: Path) -> SyncStatus:
    """A running session with the current scope, reusing the one that exists.

    Wakes the environment, then creates the session if there is none, resumes a
    paused one, and replaces one whose scope is out of date (``migrate_session``),
    at most once per call. The session stays in the daemon after the command
    exits, until it is idle and pauses itself.
    """
    with locked(config):
        require_connected(config, workspace_root)
        _register(config, workspace_root)
        wake(config, workspace_root)
        ensure_daemon_running(config)
        _ensure_locked(config, workspace_root)
    return status(config)


def _ensure_locked(config: CinnaConfig, workspace_root: Path) -> None:
    sessions = _named_sessions(config)
    if any(not has_never_sync(s) for s in sessions):
        migrate_session(config)
        sessions = _named_sessions(config)
    dead = [s for s in sessions if _must_not_run(s) or not _local_dir(s).is_dir()]
    if dead:
        console.warn(
            "The local workspace/ folder was deleted or replaced, so the sync session "
            "starts over. Nothing is deleted in the container."
        )
        _terminate_for_fresh(config, dead)
        sessions = [s for s in sessions if s not in dead]
    elsewhere = [
        s for s in sessions if not _same_dir(_local_dir(s), workspace_dir(workspace_root))
    ]
    if elsewhere:
        raise click.ClickException(
            f"This agent syncs from another folder: {_local_dir(elsewhere[0])}\n"
            f"Edits in {workspace_dir(workspace_root)} do not reach the container. Work "
            "there, or run 'cinna dev' here to move the sync."
        )
    if not sessions:
        if not dead and has_saved_session(config.agent_id) and not query_sessions(config):
            # Listing failed. Creating one now would make a second session.
            raise click.ClickException(
                "Mutagen has a sync session for this agent but did not list it. "
                "Try again, or run 'cinna doctor'."
            )
        _check_sizes(config, workspace_root)
        _create_session(config, workspace_root)
        check_unstorable(config, workspace_root)
        finish_credentials_cleanup(config, workspace_root)
        return

    root = workspace_root
    if any(s.get("paused") for s in sessions):
        _check_sizes(config, root)
        _resume(config)
        check_unstorable(config, root)
    duplicates = len(sessions) > 1 and all(
        _same_dir(_local_dir(s), _local_dir(sessions[0])) for s in sessions
    )
    scope = sync_scope.load(root)
    if scope.warnings and not duplicates and all(scope_label(s) for s in sessions):
        # Half-written, perhaps. Falling back to the defaults now could start
        # syncing a path the user had excluded.
        console.warn(f"{scope.warnings[0]}. The running session keeps its scope until then.")
    elif duplicates or any(scope_label(s) != scope.digest for s in sessions):
        migrate_session(config)
    else:
        finish_credentials_cleanup(config, root)


def _resume(config: CinnaConfig) -> None:
    sessions = query_sessions(config)
    if sessions is None:
        raise click.ClickException("The Mutagen daemon did not answer, so the session was not resumed.")
    name = session_name(config.agent_id)
    _refuse_unsafe_resume(config, [s for s in sessions if s.get("name") == name])
    result = _run_mutagen(["sync", "resume", session_name(config.agent_id)], config)
    if result.returncode != 0:
        # Not fatal here: the flush that follows reconnects or explains.
        logger.info("sync resume: %s", (result.stderr or "").strip())


def sync_now(config: CinnaConfig, workspace_root: Path) -> SyncStatus:
    """Wake, resume (or create, or re-scope) and flush: after this the container
    has the local edits, or an exception says why not."""
    ensure_session(config, workspace_root)
    return flush(config, workspace_root=workspace_root)


def sync_before_run(config: CinnaConfig, workspace_root: Path) -> None:
    """What ``exec`` and ``chat`` do first: never run old code silently.

    Only when this machine has a session for the agent; otherwise Mutagen is not
    touched at all. A sync that fails raises. Conflicts only warn. Everything
    goes to stderr.
    """
    wanted = sync_state.is_wanted(config.agent_id)
    if not wanted and not has_saved_session(config.agent_id):
        return
    with console.to_stderr():
        try:
            if not wanted and not _has_session(config):
                return
            st = sync_now(config, workspace_root)
            unwritten = problem_paths(st.raw, "beta", "Transition")
            if unwritten:
                raise click.ClickException(
                    "the container could not write " + ", ".join(unwritten[:10])
                )
        except NotConnectedError:
            raise  # ``--no-sync`` does not help: there is no config any more
        except (click.ClickException, OSError) as exc:
            from cinna.errors import EXIT_ERROR, CinnaExit

            detail = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
            raise CinnaExit(
                getattr(exc, "exit_code", EXIT_ERROR) or EXIT_ERROR,
                getattr(exc, "code", None) or "sync_failed",
                f"Your local edits could not be synced, so nothing was run: {detail}\n"
                "Pass --no-sync to run what the container has.",
            ) from exc
        unread = problem_paths(st.raw, "alpha", "Scan")
        if unread:
            console.warn(f"Not synced (unreadable or unsupported): {', '.join(unread[:10])}")
        unwritten = problem_paths(st.raw, "alpha", "Transition")
        if unwritten:
            console.warn(
                f"The container's version could not be written here: {', '.join(unwritten[:10])}. "
                "A program may have the file open; 'cinna sync status' says more."
            )
        if st.conflict_count:
            console.warn(
                f"{st.conflict_count} sync conflict(s): those files run in the "
                "container's version. See 'cinna sync conflicts'."
            )


def problems(session: dict) -> list[dict]:
    """What Mutagen could not read or write, on both sides: ``side`` ("local" |
    "container"), ``kind`` ("read" | "write"), ``path`` and ``error``.

    Mutagen lists the first few and counts the rest: those are one row with a null
    path and a ``count``.
    """
    rows = []
    for end, side in (("alpha", "local"), ("beta", "container")):
        state = session.get(end) or {}
        for name, kind in (("scan", "read"), ("transition", "write")):
            base = {"side": side, "kind": kind}
            for p in state.get(f"{name}Problems") or []:
                rows.append({**base, "path": p.get("path") or "", "error": p.get("error") or ""})
            more = _safe_int(state.get(f"excluded{name.capitalize()}Problems"))
            if more:
                rows.append({**base, "path": None, "error": "", "count": more})
    return rows


def describe_problem(problem: dict) -> str:
    where = "on this computer" if problem["side"] == "local" else "in the container"
    what = f"could not be {'read' if problem['kind'] == 'read' else 'written'} {where}"
    if problem["path"] is None:
        return f"{problem['count']} more {what}"
    return f"{problem['path'] or 'workspace/'} {what}: {problem['error']}"


def problem_paths(session: dict, side: str, kind: str) -> list[str]:
    """Paths Mutagen could not ``Scan`` or write (``Transition``) on one side. A flush
    succeeds in spite of them."""
    end = session.get(side) or {}
    paths = [p.get("path") or "?" for p in end.get(f"{kind.lower()}Problems") or []]
    more = int(end.get(f"excluded{kind}Problems") or 0)
    return [*paths, f"{more} more"] if more else paths


def _has_session(config: CinnaConfig) -> bool:
    sessions = query_sessions(config)
    if sessions is None:
        raise click.ClickException("the Mutagen daemon did not answer")
    return any(s.get("name") == session_name(config.agent_id) for s in sessions)


# ─── size guard ────────────────────────────────────────────────────────────


def _check_sizes(config: CinnaConfig, workspace_root: Path) -> None:
    """Decide which paths are too big to sync live, before a session is created or
    resumed. Not while one runs: that would cost a request per command."""
    previous = sync_scope.load_held(workspace_root)
    problems: list[Exception] = []
    held = measure_held(config, workspace_root, on_error=problems.append)
    if held is not None:
        held = sync_scope.keep_held_with_local_copy(workspace_root, held, previous)
    else:
        outdated = any(getattr(p, "code", "") == "environment_update_required" for p in problems)
        console.warn(
            "Folder sizes could not be checked, so a very large folder would sync too. "
            + (
                "The environment is out of date: run 'cinna agent rebuild-env <agent>'."
                if outdated
                else "Details are in cinna.log."
            )
        )
        # Keep the last verdict, except for files that shrank here.
        local = workspace_dir(workspace_root)
        held = [
            h
            for h in previous
            if not (
                h.is_file
                and (local / h.path).is_file()
                and (local / h.path).stat().st_size < sync_scope.RELEASE_FILE_SIZE
            )
        ]
    scope = sync_scope.load(workspace_root)
    for text in scope.warnings:
        console.warn(text)
    scope = Scope(scope.rules, held)
    scope = Scope(
        scope.rules, [*scope.held, *sync_scope.big_local_files(workspace_root, Scope(scope.rules, held))]
    )
    sync_scope.save_held(workspace_root, scope.held)
    report_held(scope)


def measure_held(
    config: CinnaConfig,
    workspace_root: Path,
    rules: dict[str, str] | None = None,
    on_error=lambda _exc: None,
) -> list[sync_scope.Held] | None:
    """The size guard's verdict from core's folder sizes; None when unavailable."""
    from cinna.client import PlatformClient

    if rules is None:
        rules = sync_scope.load(workspace_root).rules
    exclude = Scope(rules).excludes()
    try:
        with PlatformClient(config) as client:

            def list_dir(path: str):
                data = client.list_workspace(config.agent_id, path, exclude=exclude)
                return data.get("entries") or [], bool(data.get("truncated"))

            return sync_scope.choose_held(
                rules, sync_scope.load_held(workspace_root), list_dir
            )
    except Exception as exc:  # noqa: BLE001 — the guard must never block a sync
        logger.warning("size guard skipped: %s", exc)
        on_error(exc)
        return None


def report_held(scope: Scope) -> None:
    for h in scope.held:
        if h.is_file:
            console.warn(
                f"Not synced: {h.path} ({human_size(h.size)}). Single files over "
                f"{human_size(MAX_FILE_SIZE)} never sync live. 'cinna sync get' with "
                "--max-size fetches the container's copy."
            )
        else:
            console.warn(
                f"Held back: {h.path}/ is {human_size(h.size)}, so it does not sync "
                f"live. Include it with 'cinna sync scope --auto {shlex.quote(h.path + '/')}'."
            )


# Runs in the container: the paths this computer cannot hold, without the folders that
# do not sync anyway.
_UNSTORABLE_SCRIPT = """\
import json, os, sys
root, names, links, leaves, paths = "/app/workspace", *json.loads(sys.argv[1])
found, more = [], 0
for base, dirs, files in os.walk(root):
    rel = os.path.relpath(base, root)
    keep = []
    for name in sorted(dirs + files):
        path = name if rel == "." else rel + "/" + name
        if name in leaves or path in paths:
            continue
        reason = "symlink" if links and os.path.islink(os.path.join(base, name)) else ""
        if names and name.endswith((".", " ")):
            reason = "name"
        if reason:
            if len(found) < 100:
                found.append([path, reason])
            else:
                more += 1
        elif name in dirs:
            keep.append(name)
    dirs[:] = keep
print("cinna-unstorable:" + json.dumps([found, more]))
"""


def check_unstorable(config: CinnaConfig, workspace_root: Path) -> None:
    """Find and report what the container has that this computer cannot hold.

    Mutagen does not list what it ignores, so this asks the container. One request,
    when a session is created or resumed and on ``sync push`` / ``pull``; the result
    is kept for ``sync status`` and ``doctor``. Never on macOS and Linux.
    """
    names = bool(platform_compat.CHANGED_NAMES)
    links = not platform_compat.symlinks_allowed()
    if not (names or links):
        return
    from cinna.sync_files import _exec_output

    scope = sync_scope.load(workspace_root)
    never = sync_scope.never_excludes()
    leaves = [p.rstrip("/") for p in never if not p.startswith("/")]
    classes = scope.classes()
    paths = [p.strip("/") for p in never if p.startswith("/")] + [
        p
        for p, rule in classes.items()
        if rule == "on_request"
        and not any(q.startswith(p + "/") and r == "auto" for q, r in classes.items())
    ]
    command = ["python3", "-c", _UNSTORABLE_SCRIPT, json.dumps([names, links, leaves, paths])]
    try:
        _, marker, answer = _exec_output(config, command).partition("cinna-unstorable:")
        if not marker:
            raise ValueError("no answer")
        rows, more = json.loads(answer.splitlines()[0])
        found = [sync_scope.Unstorable(path, reason) for path, reason in rows]
    except Exception as exc:  # noqa: BLE001 — a report must never block a sync
        logger.warning("could not look for paths this computer cannot hold: %s", exc)
        return
    before = sync_scope.load_unstorable(workspace_root)
    sync_scope.save_unstorable(workspace_root, found, more)
    if (found, more) != before:
        for text in sync_scope.describe_unstorable(workspace_root):
            console.warn(text)


SCOPE_LABEL = "cinna-scope"


def scope_label(session: dict) -> str | None:
    """The digest of the scope the session was created with."""
    return (session.get("labels") or {}).get(SCOPE_LABEL)


def _ignore_flag(pattern: str) -> str:
    """Mutagen reads the value of ``--ignore`` as a CSV record."""
    if any(c in pattern for c in ',"\r\n'):
        pattern = '"' + pattern.replace('"', '""') + '"'
    return f"--ignore={pattern}"


def _create_session(config: CinnaConfig, workspace_root: Path) -> None:
    """Create the per-agent Mutagen session with the folder's current scope.

    The caller holds the lock and handles pre-existing sessions. Retries transparently
    on a stale daemon (refresh SSH env) and on an agent env that is still waking.
    """
    local_path = workspace_dir(workspace_root)
    local_path.mkdir(parents=True, exist_ok=True)
    # OpenSSH-style `host:path`, not `ssh://host/path`. Mutagen's parser
    # resolves the first `:` against the OpenSSH form first and would otherwise
    # treat the literal string "ssh" as the host. The shim parses the resulting
    # argv host token (`cinna-agent-<uuid>`) to derive the agent_id.
    # `/app/workspace` is the fixed bind-mount inside the agent env container
    # (see env-templates/*/Dockerfile and /sync/exec's cwd). mutagen-agent
    # resolves this path absolutely — not relative to its cwd.
    remote_url = f"cinna@cinna-agent-{config.agent_id}:/app/workspace"

    scope = sync_scope.load(workspace_root)
    args = [
        "sync",
        "create",
        "--name",
        session_name(config.agent_id),
        f"--label={SCOPE_LABEL}={scope.digest}",
        f"--label={ROOT_LABEL}={_root_id(local_path, create=True)}",
        "--sync-mode=two-way-safe",
        "--ignore-vcs",
        f"--max-staging-file-size={MAX_FILE_SIZE}",
        # One that cannot be created makes Mutagen try again without end.
        *([] if platform_compat.symlinks_allowed() else ["--symlink-mode=ignore"]),
        *(_ignore_flag(pattern) for pattern in scope.patterns),
        str(local_path),
        remote_url,
    ]

    stale_daemon_restarted = False
    waking_attempt = 0  # how many "agent env waking" retries we've already burned
    while True:
        result = _run_mutagen(args, config, cwd=workspace_root)
        if result.returncode == 0:
            sync_state.set_wanted(config.agent_id, False)
            break

        if (
            not stale_daemon_restarted
            and _looks_like_stale_daemon_error(result.stderr)
        ):
            # Daemon was started before our current MUTAGEN_SSH_PATH wiring.
            # Bounce it and retry; the second pass runs against a fresh env.
            _restart_daemon(config)
            stale_daemon_restarted = True
            continue

        if _looks_like_agent_env_waking(result.stderr, result.stdout):
            if waking_attempt < len(_WAKING_RETRY_DELAYS_SECONDS):
                delay = _WAKING_RETRY_DELAYS_SECONDS[waking_attempt]
                total = len(_WAKING_RETRY_DELAYS_SECONDS)
                waking_attempt += 1
                console.warn(
                    "Agent environment is not ready yet (waking up?). "
                    f"Retrying in {delay}s ({waking_attempt}/{total})…"
                )
                logger.info(
                    "Agent env not ready (1013); retry %d/%d after %ds",
                    waking_attempt, total, delay,
                )
                time.sleep(delay)
                # A failed `sync create` may leave a half-registered session in
                # the daemon. Terminate it so the retry starts from a clean
                # slate; ignore the result since "not found" is fine.
                _run_mutagen(
                    ["sync", "terminate", session_name(config.agent_id)], config
                )
                continue
            raise click.ClickException(
                "Cannot reach the agent environment.\n"
                "The platform reported the environment is still waking up or "
                "unavailable after several retries.\n"
                "Open the agent in the platform UI and confirm its environment "
                "is running, then re-run 'cinna dev'."
            )

        raise click.ClickException(
            "Failed to create Mutagen session:\n"
            f"{result.stderr.strip() or result.stdout.strip()}"
        )


# What `mutagen sync flush` says when the session has lost its remote
# endpoint and is waiting out Mutagen's own reconnect backoff — typically right
# after the agent's environment was restarted or rebuilt (the remote Mutagen
# agent died with the old container: "unexpected EOF").
_RECONNECTABLE_FLUSH_ERRORS = (
    "not currently able to synchronize",
    "synchronization failed while waiting for flush response",
)
# The sync tunnel refusing the CLI token: the shim reports the WebSocket
# upgrade's status in the session's lastError.
_AUTH_REFUSED_ERRORS = ("HTTP 401", "HTTP 403")
RECONNECT_TIMEOUT = 90.0
_RECONNECT_POLL_SECONDS = 1.0


def _auth_refused(state: SyncStatus) -> bool:
    return any(marker in (state.last_error or "") for marker in _AUTH_REFUSED_ERRORS)


def reconnect(config: CinnaConfig, timeout: float = RECONNECT_TIMEOUT) -> SyncStatus:
    """Make Mutagen reconnect now and wait until the session is connected.

    After the environment restarts, Mutagen only notices the dead remote agent
    on its next poll and then retries on a backoff, so a session can sit in
    ``error`` / ``connecting`` for a while. ``mutagen sync resume`` on a
    running session restarts its loop, which reconnects immediately. Returns
    the status at the end: ``connected``, or whatever it was when the timeout
    ran out — or as soon as the tunnel refuses the token (waiting cannot fix
    that; see ``heal_session``).
    """
    sessions = query_sessions(config)
    if sessions is None or any(
        _must_not_run(s) or (s.get("paused") and _why_not_resume(s))
        for s in sessions
        if s.get("name") == session_name(config.agent_id)
    ):
        return status(config)
    _run_mutagen(["sync", "resume", session_name(config.agent_id)], config)
    deadline = time.monotonic() + timeout
    state = status(config)
    while state.state not in ("connected", "missing", "paused") and not _auth_refused(state):
        if time.monotonic() >= deadline:
            break
        time.sleep(_RECONNECT_POLL_SECONDS)
        state = status(config)
    return state


def heal_session(config: CinnaConfig, workspace_root: Path | None) -> tuple[SyncStatus, CinnaConfig]:
    """Reconnect the session; re-mint an expired token through the account when needed.

    Returns ``(status, config)``; a re-minted token is put into ``config``. A standalone workspace (no account above it) is never touched
    beyond the reconnect: its token comes from a pasted setup token.
    """
    state = reconnect(config)
    if state.state == "connected" or not _auth_refused(state):
        return state, config
    if not _remint(config, workspace_root):
        return state, config
    return reconnect(config), config


def flush(
    config: CinnaConfig,
    timeout: float = 600.0,
    workspace_root: Path | None = None,
    strict: bool = False,
) -> SyncStatus:
    """Force a sync cycle and block until it completes; return the new status.

    ``mutagen sync flush`` triggers an immediate reconciliation and blocks until
    it finishes (or fails), so a one-shot ``cinna sync push`` / ``pull`` exits
    only once local↔remote is settled. Parked conflicts do not fail the flush —
    they surface in the returned status's ``conflict_count``.

    A session that lost its remote (the environment was restarted or rebuilt)
    is reconnected — and, given ``workspace_root`` of an account-managed
    workspace, its expired token re-minted — and the flush retried once.

    A pause that lands late (the shim's, after our resume) is undone once.

    ``strict`` raises on every non-zero exit, conflicts or not: the caller needs
    proof that a cycle completed.
    """
    result = _run_mutagen(
        ["sync", "flush", session_name(config.agent_id)], config
    )
    if result.returncode != 0 and status(config).state == "paused":
        logger.info("sync flush: the session was paused meanwhile; resuming once")
        wake(config, workspace_root)
        _resume(config)
        result = _run_mutagen(["sync", "flush", session_name(config.agent_id)], config)
    if result.returncode != 0 and any(
        marker in (result.stderr or "") for marker in _RECONNECTABLE_FLUSH_ERRORS
    ):
        logger.info("sync flush: session cannot synchronize; reconnecting")
        state, config = heal_session(config, workspace_root)
        if state.state != "connected":
            detail = f" ({state.last_error})" if state.last_error else ""
            raise click.ClickException(
                f"Sync session could not reconnect to the agent's environment: "
                f"{state.state}{detail}. Check the environment ('cinna agent show') "
                f"and run 'cinna doctor'."
            )
        result = _run_mutagen(["sync", "flush", session_name(config.agent_id)], config)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        # A flush with unresolved conflicts can exit non-zero on some Mutagen
        # versions; the conflicts are reported via status, so don't hard-fail on
        # that — only raise on a genuine transport / session error.
        if strict or "conflict" not in stderr.lower():
            raise click.ClickException(
                f"Sync flush failed:\n{stderr or result.stdout.strip()}"
            )
    else:
        sync_state.record_sync(config.agent_id)
    return status(config)


# ─── replacing a session whose ignore list is out of date ──────────────────
#
# Ignores are fixed when a session is created, so a changed scope needs a new
# session. Up to 0.8.0 the ignore list was never applied, so `credentials/`, caches and
# dependency folders synced both ways. While such a session exists, deleting one
# of those folders locally deletes it in the container.


def has_never_sync(session: dict) -> bool:
    """Whether the session was created with the whole ``NEVER_SYNC`` list, with no
    re-include after it."""
    return sync_scope.has_whole_never_list(session_patterns(session))


def session_patterns(session: dict) -> list[str]:
    return (session.get("ignore") or {}).get("paths") or []


def _same_dir(a: Path, b: Path) -> bool:
    return a.resolve() == b.resolve()


def _local_dir(session: dict) -> Path:
    return Path((session.get("alpha") or {}).get("path") or "")


def query_sessions(config: CinnaConfig) -> list[dict] | None:
    """Every session in the daemon; None when it did not give a usable answer. Raises
    ``MutagenNotFoundError`` when Mutagen is missing.

    ``_list_sessions`` reads a failure as "no sessions", which is no basis for
    deleting anything.
    """
    try:
        result = _run_mutagen(["sync", "list", "--template", "{{json .}}"], config)
        sessions = json.loads(result.stdout or "")
    except (OSError, ValueError, TypeError):
        return None
    if result.returncode != 0:
        return None
    if sessions is None:
        return []
    if not isinstance(sessions, list) or not all(isinstance(s, dict) for s in sessions):
        return None
    return sessions


def _is_agents_session(config: CinnaConfig, session: dict) -> bool:
    ends = (session.get("alpha") or {}, session.get("beta") or {})
    host = f"cinna-agent-{config.agent_id}"
    return session.get("name") == session_name(config.agent_id) or any(
        e.get("host") == host for e in ends
    )


def sessions_carrying(
    config: CinnaConfig, folder: Path, sessions: list[dict], covers, root: Path
) -> list[dict]:
    """Sessions through which deleting ``folder`` could reach a container.

    ``root`` is the agent's ``workspace/``. ``covers(patterns)`` says whether an
    ignore list keeps it out of a sync rooted at ``workspace/``. Counted whatever
    their state, since a paused or halted session applies the deletion once
    resumed: this agent's sessions whose list does not cover it, and any session
    with a local root at, above or inside the folder, except one rooted at
    ``workspace/`` that does (patterns are anchored to the session's root).
    """

    def norm(path: Path) -> Path:
        # Case-folded: on a Mac two spellings are one folder.
        return Path(str(path.resolve()).casefold())

    target = norm(folder)
    found = []
    for s in sessions:
        ends = [s.get("alpha") or {}, s.get("beta") or {}]
        ignored = covers(session_patterns(s))
        ours = _is_agents_session(config, s)
        roots = [
            norm(Path(e["path"]))
            for e in ends
            if e.get("path") and e.get("protocol", "local") == "local"
        ]
        near = [r for r in roots if r == target or r in target.parents or target in r.parents]
        if (ours and not ignored) or any(not ignored or r != norm(root) for r in near):
            found.append(s)
    return found


def sessions_carrying_credentials(
    config: CinnaConfig, folder: Path, sessions: list[dict]
) -> list[dict]:
    """``sessions_carrying`` for ``<root>/workspace/credentials``."""
    return sessions_carrying(config, folder, sessions, sync_scope.keeps_credentials_out, folder.parent)


def _cleanup_marker(workspace_root: Path) -> Path:
    """Proof, kept on disk, that the local ``credentials/`` was fully synced.

    Holds the folder's fingerprint. Written after the old session's last flush,
    before it is terminated, so a later run can finish an interrupted migration.
    """
    return session_log_dir(workspace_root) / "credentials-cleanup.json"


def credentials_fingerprint(workspace_root: Path) -> str | None:
    """Names, sizes and mtimes under ``workspace/credentials/`` (never contents).

    None when there is no such real directory. The name must match exactly and a
    symlink does not count: ``/credentials/`` ignores neither, so removing one
    would reach the container.
    """
    ws = workspace_dir(workspace_root)
    folder = ws / "credentials"
    if not ws.is_dir() or "credentials" not in os.listdir(ws):
        return None
    if folder.is_symlink() or not folder.is_dir():
        return None
    entries = []
    for path in folder.rglob("*"):
        try:
            st = path.lstat()
        except FileNotFoundError:  # replaced while we look; the next pass differs
            continue
        rel = str(path.relative_to(folder))
        if stat.S_ISDIR(st.st_mode):
            entries.append([rel, "dir"])
        elif path.name != ".DS_Store":
            entries.append([rel, st.st_size, st.st_mtime_ns])
    return hashlib.sha256(json.dumps(sorted(entries, key=str)).encode()).hexdigest()


def _unsynced_credentials(session: dict) -> list[str]:
    """Paths in ``credentials/`` whose local copy the container may not have.

    Mutagen lists only the first few conflicts and problems and counts the rest
    in ``excluded*``; an unlisted one may be in ``credentials/``.
    """
    alpha, beta = session.get("alpha") or {}, session.get("beta") or {}
    paths: set[str] = set()
    for conflict in session.get("conflicts") or []:
        paths.add(conflict.get("root") or "")
        for side in ("alphaChanges", "betaChanges"):
            paths.update(c.get("path") or "" for c in conflict.get(side) or [])
    for problem in [
        *(alpha.get("scanProblems") or []),
        *(beta.get("transitionProblems") or []),
    ]:
        paths.add(problem.get("path") or "")
    hits = sorted(p for p in paths if p == "credentials" or p.startswith("credentials/"))
    if not hits and "" in paths:
        hits = ["the workspace root"]
    if not hits and (
        session.get("excludedConflicts")
        or alpha.get("excludedScanProblems")
        or beta.get("excludedTransitionProblems")
    ):
        hits = ["more conflicts or problems than Mutagen lists"]
    return hits


def _not_settled(config: CinnaConfig, reason: str) -> click.ClickException:
    return click.ClickException(
        f"Sync session {session_name(config.agent_id)} must be replaced (what it "
        f"syncs is out of date), but it could not finish syncing first: "
        f"{reason}\nNothing was changed. Retry once the agent's environment is "
        "running; 'cinna doctor' clears a session that cannot recover."
    )


def _refuse_halted(config: CinnaConfig, sessions: list[dict]) -> None:
    for s in sessions:
        status_text = (s.get("status") or "").lower()
        # Checked before the flush too: its reconnect resumes a halted session,
        # and one halted on a deleted local root must not run again.
        if status_text.startswith("halted"):
            raise _not_settled(config, status_text)


def migrate_session(config: CinnaConfig) -> None:
    """Replace this agent's session(s) with one that has the current scope.

    Flush, terminate, create, read the ignores back, and only then remove the
    local ``credentials/``. Anything short of a settled flush raises with the old
    session untouched. Open conflicts do not block: both sides keep their copy
    and the new session reports them again. Works on the session's own local
    folder, which may not be the one the command runs in.

    The new session has no history: a path it now covers that exists on one side
    is copied, one that differs becomes a conflict, and nothing is deleted. A path
    it no longer covers stays as it is on both sides.

    A paused session is resumed for the flush, unless that could delete files in the
    container (``_why_not_resume``), and paused again when the flush fails.
    """
    with locked(config):
        _migrate_locked(config)


def _migrate_locked(config: CinnaConfig) -> None:
    old = _named_sessions(config)
    if not old:
        return
    _refuse_halted(config, old)
    local = _local_dir(old[0])
    if local.name != "workspace" or not all(_same_dir(_local_dir(s), local) for s in old):
        raise _not_settled(config, "its local folder is not one agent workspace")
    if not local.is_dir():
        raise _not_settled(config, f"{local} is missing")
    workspace_root = local.parent
    ids = {s.get("identifier") for s in old}

    narrowed = any(not has_never_sync(s) for s in old)
    console.status(
        "Replacing the sync session: "
        + ("credentials/ and caches stop syncing..." if narrowed else "its scope changed...")
    )
    paused = any(s.get("paused") for s in old)
    if paused:
        _resume(config)
    try:
        before, fingerprint, settled = _settle(config, workspace_root, ids)
    except BaseException:
        # Paused again, so it does not keep the container awake; a halted one stays
        # visible as halted, for 'cinna doctor'.
        now = [s for s in _named_sessions(config) if s.get("identifier") in ids]
        if paused and not any((s.get("status") or "").startswith("halted") for s in now):
            _run_mutagen(["sync", "pause", *sorted(ids)], config)
        raise

    marker = _cleanup_marker(workspace_root)
    marker.unlink(missing_ok=True)
    if fingerprint is not None:
        unsynced = [p for s in settled for p in _unsynced_credentials(s)]
        if fingerprint != before:
            unsynced = ["files in it keep changing"]
        if unsynced:
            console.warn(
                f"Keeping {local / 'credentials'}: it may differ from the "
                f"container's copy ({', '.join(unsynced)})."
            )
        else:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"fingerprint": fingerprint}), encoding="utf-8")

    if narrowed:
        _check_sizes(config, workspace_root)
    _record_synced_copies(workspace_root, ids)

    # By identifier: a same-named session created meanwhile is not ours to end.
    sync_state.set_wanted(config.agent_id, True)
    result = _run_mutagen(["sync", "terminate", *sorted(ids)], config)
    if result.returncode != 0:
        raise click.ClickException(
            "Could not terminate the old sync session; nothing was deleted:\n"
            f"{(result.stderr or '').strip()}"
        )
    _create_session(config, workspace_root)
    finish_credentials_cleanup(config, workspace_root)


def _record_synced_copies(workspace_root: Path, ids: set[str]) -> None:
    """Remember the files that leave live sync now, as both sides last had them, so
    that ``free-space`` can tell an old copy from a local edit."""
    for identifier in ids:
        try:
            synced = mutagen_files.archive(identifier)
            sync_scope.add_synced_copies(workspace_root, synced.files())
        except (OSError, ValueError) as exc:
            logger.warning("no record of synced copies: %s", exc)  # they are then kept


def _settle(
    config: CinnaConfig, workspace_root: Path, ids: set[str]
) -> tuple[str | None, str | None, list[dict]]:
    """Flush until everything is synced. Returns the ``credentials/`` fingerprint
    before and after the last flush, and the sessions."""
    for _ in range(3):
        # A folder that is the same before and after the flush was synced whole.
        before = credentials_fingerprint(workspace_root)
        try:
            flush(config, workspace_root=workspace_root, strict=True)
        except click.ClickException as exc:
            raise _not_settled(config, exc.format_message()) from exc
        fingerprint = credentials_fingerprint(workspace_root)
        if fingerprint == before:
            break
    settled = _named_sessions(config)
    _refuse_halted(config, settled)
    if any(s.get("paused") for s in settled):
        raise _not_settled(config, "paused")
    if {s.get("identifier") for s in settled} != ids:
        raise _not_settled(config, "another command replaced it meanwhile")
    for s in settled:
        ends = (s.get("alpha") or {}, s.get("beta") or {})
        if s.get("lastError") or not all(e.get("connected") for e in ends):
            raise _not_settled(config, s.get("lastError") or "disconnected")
    return before, fingerprint, settled


def finish_credentials_cleanup(config: CinnaConfig, workspace_root: Path) -> None:
    """Remove the local ``credentials/`` a migration proved synced.

    Needs the marker, a session on this folder, no session that could carry the
    deletion, a folder unchanged since the flush, and no git-tracked file in it.
    No marker means no proof, so nothing happens.
    """
    marker = _cleanup_marker(workspace_root)
    if not marker.is_file():
        return
    local = workspace_dir(workspace_root)
    folder = local / "credentials"
    sessions = query_sessions(config) or []
    here = [s for s in sessions if _same_dir(_local_dir(s), local)]
    if not here or sessions_carrying_credentials(config, folder, sessions):
        logger.warning("credentials cleanup postponed: no session with the ignore list")
        return
    try:
        expected = json.loads(marker.read_text(encoding="utf-8")).get("fingerprint")
    except (ValueError, AttributeError):
        expected = None
    current = credentials_fingerprint(workspace_root)
    marker.unlink(missing_ok=True)
    if current is None:
        return
    if current != expected:
        console.warn(f"Keeping {folder}: it changed after its last sync.")
        return
    from cinna.git_versioning import tracked_under

    if tracked_under(folder) != []:
        # The removal could be committed and reach the agent through git.
        console.warn(f"Keeping {folder}: git tracks files in it. It no longer syncs.")
        return
    try:
        platform_compat.remove_tree(folder)
    except OSError as exc:
        console.warn(f"Could not remove all of {folder} ({exc}). Delete it by hand.")
        return
    console.status(
        f"Removed the local copy {folder}; the container keeps its credentials/."
    )


def clone_patterns(config: CinnaConfig, workspace_root: Path, scope: Scope) -> list[str]:
    """What the first clone may leave out.

    Normally everything outside the scope. But a leftover session on this same
    folder would read a path it syncs, and that is now missing, as a local
    deletion and delete it in the container. When the local folder is gone or
    empty there is nothing left to flush, so that session is terminated (which
    deletes nothing on either side). Otherwise the clone leaves out only what the
    session ignores, and everything is extracted when the daemon cannot be asked.
    """
    local = workspace_dir(workspace_root)
    try:
        sessions = query_sessions(config)
    except MutagenNotFoundError:
        sessions = None
    if sessions is None:
        return []
    here = [s for s in sessions if _same_dir(_local_dir(s), local)]
    # Our own .cinna/root-id does not count.
    gone = not any(
        files for base, _dirs, files in os.walk(local) if Path(base) != local / ".cinna"
    )
    dead = here if gone else [s for s in here if _must_not_run(s) and has_never_sync(s)]
    if dead:
        # Whatever their scope: they would read the new folder as deletions.
        _terminate_for_fresh(config, dead)
    stale = [s for s in here if s not in dead and scope_label(s) != scope.digest]
    if not stale:
        return scope.patterns
    return session_patterns(stale[0]) if len(stale) == 1 else []


def stop(config: CinnaConfig) -> None:
    """Terminate the per-agent Mutagen session (daemon stays up). Raises when Mutagen
    could not; a session that does not exist is fine."""
    with locked(config):
        sync_state.set_wanted(config.agent_id, False)
        error = _terminate(session_name(config.agent_id), config)
    if error is not None:
        raise CinnaExit(
            EXIT_ERROR, "session_active",
            f"Mutagen could not end the session {session_name(config.agent_id)}: "
            f"{error or 'it gave no reason'}",
        )


def end_session(config: CinnaConfig | None, folder: Path | None = None) -> None:
    """``stop()`` with proof, for a caller that removes the agent's config or files next.
    Raises unless it is certain that none of its sessions is left, and none that covers
    ``folder``, paused ones included: each would carry a deletion to the container.

    ``config`` is None when it could not be read. Nothing is ended then: only the folder
    tells whether a session is in the way. Hold the lock until the config is gone, or
    another command can create a session in between.

    When Mutagen is missing or does not answer, its files on disk decide, so a folder
    without a session never needs it.
    """
    agent = config or CinnaConfig("", "", "unknown", "", "", "")
    with locked_to_remove(agent):
        if not any_saved_session():
            sync_state.set_wanted(agent.agent_id, False)
            return
        try:
            if config is not None:
                stop(config)
            sessions = query_sessions(agent)
            if sessions is None:
                raise CinnaExit(
                    EXIT_ERROR, "mutagen_unavailable", "The Mutagen daemon did not answer."
                )
        except (click.ClickException, OSError) as exc:
            if not may_have_session(agent.agent_id, folder):
                return
            detail = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
            raise CinnaExit(
                EXIT_ERROR, getattr(exc, "code", "session_active"),
                f"Nothing was deleted, because a sync may still be active. {detail}",
            ) from exc
    left = [s for s in sessions if _is_agents_session(agent, s)]
    if folder is not None:
        left = sessions_carrying(agent, folder, sessions, lambda _p: False, folder)
    if left:
        names = ", ".join(s.get("name") or "no name" for s in left)
        ids = " ".join(s.get("identifier", "?") for s in left)
        raise CinnaExit(
            EXIT_ERROR, "session_active",
            f"Nothing was deleted: a sync session still covers it ({names}). "
            f"To end it: mutagen sync terminate {ids}",
        )


def list_all_sessions(config: CinnaConfig) -> list[dict]:
    """Every Mutagen session the daemon knows about (public wrapper).

    Unlike ``status``/``_find_session`` (scoped to one agent), this returns the
    full session list so callers like ``cinna doctor`` can reconcile the daemon
    against the registry and spot orphaned ``cinna-*`` sessions. ``config`` only
    supplies the daemon env (``MUTAGEN_SSH_PATH``), which is identical for every
    agent — any throwaway config works.
    """
    return _list_sessions(config)


def terminate_named(name: str, config: CinnaConfig) -> bool:
    """Terminate a Mutagen session by its literal session name, or by its identifier
    (the one that tells apart sessions sharing a name).

    The agent-agnostic counterpart of ``stop()``: used by ``cinna doctor`` to
    tear down sessions whose workspace or registry entry is already gone (so no
    per-agent ``CinnaConfig`` is available). Returns True if Mutagen reported
    success. A "session not found" exit is treated as already-gone (True).
    """
    return _terminate(name, config) is None


def _terminate(name: str, config: CinnaConfig) -> str | None:
    """None when the session is gone, else what Mutagen said."""
    result = _run_mutagen(["sync", "terminate", name], config)
    if result.returncode == 0:
        return None
    stderr = (result.stderr or "").lower()
    if "did not match" in stderr or "no sessions" in stderr or "not found" in stderr:
        return None
    logger.warning("terminate %s failed: %s", name, result.stderr)
    return (result.stderr or "").strip()


def _finish_foreground(config: CinnaConfig) -> None:
    """End the session if everything in it is synced, else pause it: a paused one
    keeps the history, and the next command syncs the rest."""
    name = session_name(config.agent_id)
    with locked(config):
        synced = False
        try:
            synced = (
                status(config).state == "connected"
                and _run_mutagen(["sync", "flush", name], config).returncode == 0
            )
        finally:
            if not synced:
                _run_mutagen(["sync", "pause", name], config)
        if synced:
            stop(config)
        elif status(config).exists:
            console.warn("Not everything was synced. The next cinna command does it.")


def run_foreground(config: CinnaConfig, workspace_root: Path) -> int:
    """Attach the terminal to the Mutagen sync session via a live TUI.

    Three tabs: Sync (status + per-file activity log), Details (raw
    ``mutagen sync list --long``), and Conflicts (interactive resolution
    for files Mutagen couldn't auto-merge).

    Blocks until the user presses ``q`` / Ctrl-C. On return the Mutagen
    session is terminated so sync does not outlive the TUI.

    Returns 0 on clean exit.
    """
    from .sync_tui import run_tui

    session = session_name(config.agent_id)
    env = _mutagen_env(config)
    rc = 0
    try:
        rc = run_tui(config, session, env, workspace_root)
    except KeyboardInterrupt:
        rc = 0
    finally:
        # Terminate the Mutagen session — sync does not outlive the TUI, unless
        # another `cinna dev` took it over. The marker goes under the lock: a
        # foreground tunnel that finds neither ends itself (``_dev_is_gone``).
        try:
            with locked(config):
                sync_state.clear_foreground(config.agent_id)
                if not sync_state.is_foreground(config.agent_id):
                    _finish_foreground(config)
        except Exception as exc:
            logger.debug("sync stop on foreground exit failed: %s", exc)
        finally:
            sync_state.clear_foreground(config.agent_id)
    return rc


def status(config: CinnaConfig) -> SyncStatus:
    """Current state of the agent's sync session."""
    session = _find_session(config)
    if session is None:
        return SyncStatus(session_name=session_name(config.agent_id), state="missing")
    return _to_status(config, session)


def _to_status(config: CinnaConfig, session: dict) -> SyncStatus:
    """Map the Mutagen JSON shape onto our SyncStatus dataclass.

    The shape varies a bit across Mutagen versions; we pull the keys we care
    about defensively and stash the raw blob for callers that want more.
    """
    raw_state = (session.get("status") or session.get("state") or "").lower()
    paused = bool(session.get("paused"))
    base = base_status(raw_state)
    if paused:
        state = "paused"
    elif base in {"watching", "scanning", "staging", "transitioning", "saving", "reconciling", "connected"}:
        state = "connected"
    elif raw_state in {"disconnected", "connecting"} or base == "connecting":
        # ``connecting-alpha`` / ``connecting-beta``: Mutagen is (re)connecting,
        # possibly after an error it will retry — not a dead session.
        state = "disconnected"
    elif "error" in raw_state or session.get("lastError"):
        state = "error"
    elif raw_state:
        state = raw_state
    else:
        state = "unknown"

    alpha = session.get("alpha") or {}
    beta = session.get("beta") or {}
    pending_to_remote = _safe_int(alpha.get("stagedChanges"))
    pending_to_local = _safe_int(beta.get("stagedChanges"))
    conflicts = _safe_int(session.get("conflictCount") or len(session.get("conflicts") or []))

    return SyncStatus(
        session_name=session.get("name") or session_name(config.agent_id),
        state=state,
        pending_to_remote=pending_to_remote,
        pending_to_local=pending_to_local,
        conflict_count=conflicts,
        last_error=session.get("lastError") or None,
        raw=session,
    )


def _safe_int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def base_status(raw: str) -> str:
    """Strip Mutagen's side suffix (e.g. ``staging-beta`` → ``staging``).

    Mutagen distinguishes the receiving side in its status string while a
    transfer is in flight, but most consumers care about the phase, not the
    direction.
    """
    return raw.split("-", 1)[0] if "-" in raw else raw


@dataclass
class Conflict:
    path: Path
    kind: str  # "alpha" (local) | "beta" (remote) | "unknown"


def list_conflicts(config: CinnaConfig, workspace_root: Path) -> list[Conflict]:
    """Walk workspace for Mutagen conflict-copy files.

    NOTE: two-way-safe (mutagen 0.18.x) does NOT write `.conflict.<side>` files
    (capabilities §7), so this returns empty in normal operation. The
    `cinna sync conflicts` CLI now sources conflicts from the daemon JSON via
    ``daemon_conflict_paths`` instead. This fs-walk is retained only as the
    fallback path documented in §7 ("if a future mutagen starts writing those
    files again") — do not wire it back into a live code path.
    """
    root = workspace_dir(workspace_root)
    if not root.exists():
        return []

    results: list[Conflict] = []
    for path in root.rglob("*.conflict.*"):
        if not path.is_file():
            continue
        # Parse side from suffix if present — best effort.
        parts = path.name.split(".conflict.")
        kind = "unknown"
        if len(parts) == 2:
            tail = parts[1]
            if tail.startswith("alpha"):
                kind = "alpha"
            elif tail.startswith("beta"):
                kind = "beta"
        results.append(Conflict(path=path, kind=kind))
    return results


@dataclass
class ConflictGroup:
    """Two-sided view of one conflicted path.

    Mutagen may write one or both ``.conflict.<side>.<ts>`` copies depending
    on which side it considered the winner. ``canonical`` is the real
    workspace path the two copies are versions of.
    """
    canonical: Path
    alpha_copy: Path | None = None
    beta_copy: Path | None = None


def _canonical_from_conflict(p: Path) -> Path:
    """``foo/bar.txt.conflict.alpha.20260101`` → ``foo/bar.txt``."""
    name = p.name
    idx = name.find(".conflict.")
    if idx <= 0:
        return p
    return p.parent / name[:idx]


def group_conflicts(conflicts: list[Conflict]) -> list[ConflictGroup]:
    """Bucket flat conflict-copy paths by their canonical workspace path."""
    groups: dict[Path, ConflictGroup] = {}
    for c in conflicts:
        canonical = _canonical_from_conflict(c.path)
        g = groups.setdefault(canonical, ConflictGroup(canonical=canonical))
        if c.kind == "alpha":
            g.alpha_copy = c.path
        elif c.kind == "beta":
            g.beta_copy = c.path
    return sorted(groups.values(), key=lambda g: str(g.canonical))


def resolve_conflict(group: ConflictGroup, side: str) -> None:
    """Apply the user's choice: keep ``side``'s version at ``canonical``.

    side: ``"alpha"`` (local) or ``"beta"`` (remote).

    When the named side's conflict copy exists, it replaces the canonical
    file. When it doesn't, the canonical file is already that side's content,
    so we only delete the loser's copy. Mutagen picks up the change on its
    next scan and propagates the resolution to the other endpoint.
    """
    if side not in ("alpha", "beta"):
        raise ValueError(f"side must be 'alpha' or 'beta', got {side!r}")
    target = group.alpha_copy if side == "alpha" else group.beta_copy
    other = group.beta_copy if side == "alpha" else group.alpha_copy

    if target is not None and target.exists():
        if group.canonical.exists() and group.canonical.is_file():
            group.canonical.unlink()
        target.rename(group.canonical)
    if other is not None and other.exists():
        other.unlink()


def session_log_dir(workspace_root: Path) -> Path:
    """Where we cache per-session breadcrumbs (exec history, etc.)."""
    return config_dir(workspace_root) / "sync"


# ─── redev: startup conflict resolution in remote's favor ──────────────────


def extract_conflict_paths(session: dict | None) -> list[str]:
    """Flatten the session's ``conflicts[]`` JSON into sorted relative paths.

    Mirrors the TUI's ``_extract_conflicts`` but path-only: collects every
    path from ``alphaChanges`` / ``betaChanges``, falling back to the
    conflict's ``root`` for kinds (directory/file disagreement, asymmetric
    delete) whose per-side change arrays are empty.
    """
    if not session:
        return []
    paths: set[str] = set()
    for c in session.get("conflicts") or []:
        found = False
        for side in ("alphaChanges", "betaChanges"):
            for change in c.get(side) or []:
                p = change.get("path") or c.get("root") or ""
                if p:
                    paths.add(p)
                    found = True
        if not found and c.get("root"):
            paths.add(c["root"])
    return sorted(paths)


_SETTLE_POLL_SECONDS = 1.0


def _wait_until_settled(
    config: CinnaConfig, timeout: float = 600.0, require_cycle: bool = True
) -> dict:
    """Block until the session has finished a reconciliation pass.

    Settled = status ``watching`` plus evidence a cycle actually ran (a
    successful-cycle count or a populated ``conflicts[]`` — a cycle with
    conflicts still parks in ``watching``). ``require_cycle=False`` drops
    that evidence requirement; use it after ``mutagen sync reset``, which may
    clear the cycle counter.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = _find_session(config)
        if session is not None:
            if session.get("paused"):
                raise click.ClickException(
                    "Sync session is paused — resume it or re-run 'cinna dev'."
                )
            raw = base_status((session.get("status") or "").lower())
            cycles = _safe_int(session.get("successfulCycles"))
            if raw == "watching" and (
                not require_cycle or cycles >= 1 or session.get("conflicts")
            ):
                return session
        time.sleep(_SETTLE_POLL_SECONDS)
    raise click.ClickException(
        "Timed out waiting for the initial sync to settle. Check connectivity "
        "with 'cinna sync status' and re-run."
    )


@dataclass
class RemoteWinsResult:
    resolved: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    backup_dir: Path | None = None


_REDEV_MAX_ROUNDS = 3


def resolve_startup_conflicts_favor_remote(
    config: CinnaConfig, workspace_root: Path, timeout: float = 600.0
) -> RemoteWinsResult:
    """Resolve every conflict of a just-started session in remote's favor.

    Waits for the fresh session's first reconciliation, then applies the
    delete-loser + ``mutagen sync reset`` recipe (see
    docs/mutagen_capabilities.md §8) to all conflicted paths in one batch:
    the *local* copy is moved aside so the remote version propagates back.
    Displaced local copies land under
    ``.cinna/sync/redev-backup/<timestamp>/`` rather than being deleted.

    Runs a few rounds because the daemon may briefly report stale conflicts
    right after a reset; paths still conflicted after the last round are
    returned in ``remaining`` for the caller to surface.
    """
    session = _wait_until_settled(config, timeout)
    ws_root = workspace_dir(workspace_root)
    backup_root = (
        session_log_dir(workspace_root)
        / "redev-backup"
        / time.strftime("%Y%m%d-%H%M%S")
    )
    result = RemoteWinsResult()
    resolved: set[str] = set()

    for _ in range(_REDEV_MAX_ROUNDS):
        conflict_paths = extract_conflict_paths(session)
        if not conflict_paths:
            break
        logger.info(
            "redev: resolving %d conflict(s) in favor of remote: %s",
            len(conflict_paths),
            conflict_paths,
        )
        for rel in conflict_paths:
            local = ws_root / rel
            if local.exists() or local.is_symlink():
                backup = backup_root / rel
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(local), str(backup))
                result.backup_dir = backup_root
            resolved.add(rel)
        _run_mutagen(["sync", "reset", session_name(config.agent_id)], config)
        # Give the daemon a beat to process the reset before re-reading state,
        # otherwise we may observe the pre-reset snapshot and burn a round.
        time.sleep(_SETTLE_POLL_SECONDS)
        session = _wait_until_settled(config, timeout, require_cycle=False)

    result.remaining = extract_conflict_paths(session)
    result.resolved = sorted(resolved - set(result.remaining))
    return result


# ─── Authoritative conflict listing + two-directional resolve ──────────────


def daemon_conflict_paths(config: CinnaConfig) -> list[str]:
    """Conflict paths from the Mutagen daemon JSON (authoritative).

    two-way-safe does NOT write ``.conflict.<side>`` files (mutagen 0.18.x — see
    docs/mutagen_capabilities.md §7), so a disk walk finds nothing even when
    conflicts exist. Sourcing from the session's ``conflicts[]`` array (like the
    TUI) is what makes ``cinna sync conflicts`` agree with the count
    ``cinna sync status`` reports.
    """
    return extract_conflict_paths(_find_session(config))


@dataclass
class ResolveResult:
    resolved: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    backup_dir: Path | None = None


def resolve_conflicts(
    config: CinnaConfig,
    workspace_root: Path,
    prefer: str,
    remote_delete=None,
    timeout: float = 600.0,
) -> ResolveResult:
    """Resolve all current conflicts in favor of one side.

    Applies the delete-loser + ``mutagen sync reset`` recipe
    (docs/mutagen_capabilities.md §8) to every conflicted path:

    - ``prefer="remote"`` — move each conflicted *local* file into a backup dir
      (under ``.cinna/sync/resolve-backup/<ts>/``) so the remote version
      propagates back. (Same mechanism as ``cinna redev``.)
    - ``prefer="local"`` — delete each conflicted *remote* file via the supplied
      ``remote_delete(relpath) -> bool`` callable (which shells through
      ``cinna exec rm``) so the local version propagates out.

    A single ``mutagen sync reset`` per round converges all losers at once;
    repeats a few rounds for daemon settle. Paths whose loser-removal failed (or
    that the daemon still reports) are returned in ``remaining``.
    """
    if prefer not in ("local", "remote"):
        raise ValueError(f"prefer must be 'local' or 'remote', got {prefer!r}")
    if prefer == "local" and remote_delete is None:
        raise ValueError("remote_delete callable is required for prefer='local'")

    session = _wait_until_settled(config, timeout)
    ws_root = workspace_dir(workspace_root)
    backup_root = (
        session_log_dir(workspace_root)
        / "resolve-backup"
        / time.strftime("%Y%m%d-%H%M%S")
    )
    result = ResolveResult()
    resolved: set[str] = set()

    for _ in range(_REDEV_MAX_ROUNDS):
        conflict_paths = extract_conflict_paths(session)
        if not conflict_paths:
            break
        logger.info(
            "resolve: %d conflict(s) in favor of %s: %s",
            len(conflict_paths), prefer, conflict_paths,
        )
        for rel in conflict_paths:
            if prefer == "remote":
                local = ws_root / rel
                if local.exists() or local.is_symlink():
                    backup = backup_root / rel
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(local), str(backup))
                    result.backup_dir = backup_root
                resolved.add(rel)
            else:  # prefer == "local" → remove the remote loser
                if remote_delete(rel):
                    resolved.add(rel)
                # On failure, leave it; it'll appear in `remaining`.
        _run_mutagen(["sync", "reset", session_name(config.agent_id)], config)
        time.sleep(_SETTLE_POLL_SECONDS)
        session = _wait_until_settled(config, timeout, require_cycle=False)

    result.remaining = extract_conflict_paths(session)
    result.resolved = sorted(resolved - set(result.remaining))
    return result
