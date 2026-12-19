"""What syncs on this machine, for ``cinna sync sessions`` / ``sync stop`` and
``cinna account synced-agents``. Cinna Desktop polls the first one.

Nothing here starts the Mutagen daemon: a starting daemon resumes every saved
session.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

from cinna import sync_scope, sync_session, sync_state
from cinna.config import CinnaConfig, list_agent_registry, load_config, workspace_dir
from cinna.errors import EXIT_ERROR, CinnaExit, MutagenNotFoundError, mutagen_start_error
from cinna.mutagen_names import data_directory, mutagen_binary, session_name
from cinna.platform_compat import mutagen_cwd

SCHEMA = 1
_HOST_PREFIX = "cinna-agent-"


def _mutagen(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        [mutagen_binary(), *args],
        env={**os.environ, "MUTAGEN_DISABLE_AUTOSTART": "1"},
        cwd=mutagen_cwd(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )


def _unavailable(detail: str) -> CinnaExit:
    return CinnaExit(EXIT_ERROR, "mutagen_unavailable", f"Mutagen did not answer: {detail}")


def _start_error(exc: OSError) -> CinnaExit:
    error = mutagen_start_error(exc)
    return error if isinstance(error, CinnaExit) else _unavailable(str(exc))


def _daemon_socket_exists() -> bool:
    return (data_directory() / "daemon" / "daemon.sock").exists()


def running_sessions() -> list[dict]:
    """Every session of a running daemon; empty when none runs or Mutagen is missing."""
    if not _daemon_socket_exists():
        return []
    try:
        result = _mutagen(["sync", "list", "--template", "{{json .}}"], timeout=10)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise _start_error(exc) from exc
    except subprocess.TimeoutExpired as exc:
        raise _unavailable(str(exc)) from exc
    if result.returncode != 0:
        if "is the daemon running" in result.stderr:
            return []  # a socket left behind by a crash or a reboot
        raise _unavailable(result.stderr.strip())
    try:
        return json.loads(result.stdout or "null") or []
    except ValueError as exc:
        raise _unavailable(str(exc)) from exc


def session_state(session: dict) -> str:
    """``connected``, ``connecting``, ``paused`` or ``error``."""
    if session.get("paused"):
        return "paused"
    if (session.get("status") or "").lower().startswith("halted"):
        return "error"
    if all((session.get(side) or {}).get("connected") for side in ("alpha", "beta")):
        return "connected"
    return "error" if session.get("lastError") else "connecting"


def conflict_count(session: dict) -> int:
    return len(session.get("conflicts") or []) + int(session.get("excludedConflicts") or 0)


def _account_root(path: Path) -> str | None:
    for folder in (path, *path.parents):
        if (folder / ".cinna" / "account.json").is_file():
            return str(folder)
    return None


def describe(session: dict, registry: dict[str, dict]) -> dict:
    """One row of ``cinna sync sessions --json``. Unknown fields are null."""
    host = (session.get("beta") or {}).get("host") or ""
    agent_id = host.removeprefix(_HOST_PREFIX) if host.startswith(_HOST_PREFIX) else None
    row = {
        "identifier": session.get("identifier"),
        "name": session.get("name") or None,
        "kind": "cinna" if agent_id else "other",
        "agent_id": agent_id,
        "agent_name": None,
        "platform_url": None,
        "workspace_path": None,
        "account_root": None,
        "state": session_state(session),
        "mode": None,
        "last_sync_at": None,
        "conflict_count": conflict_count(session),
        "problems": sync_session.problems(session),
        "only_in_container": [],
    }
    if agent_id is None:
        return row
    entry = registry.get(agent_id, {})
    local = Path((session.get("alpha") or {}).get("path") or "")
    root = local.parent if local.name == "workspace" else Path(entry.get("workspace_path") or local)
    row.update(
        platform_url=entry.get("platform_url"),
        workspace_path=str(root),
        account_root=_account_root(root),
        mode="foreground" if sync_state.is_foreground(agent_id) else "background",
        last_sync_at=sync_state.last_sync_at(agent_id),
        only_in_container=[vars(u) for u in sync_scope.load_unstorable(root)[0]],
    )
    try:
        config = load_config(root)
        row["agent_name"] = config.agent_name
        row["platform_url"] = row["platform_url"] or config.platform_url
    except Exception:  # noqa: BLE001 — the folder may be gone
        pass
    return row


def list_sessions() -> list[dict]:
    registry = {e["agent_id"]: e for e in list_agent_registry()}
    return [describe(s, registry) for s in running_sessions()]


def stop_session(identifier: str) -> dict:
    """Pause exactly one session, cinna's or not."""
    if not any(s.get("identifier") == identifier for s in running_sessions()):
        if _daemon_socket_exists() and shutil.which(mutagen_binary()) is None:
            raise MutagenNotFoundError()
        raise CinnaExit(
            EXIT_ERROR, "session_not_found", f"No running Mutagen session {identifier}."
        )
    try:
        result = _mutagen(["sync", "pause", identifier], timeout=60)
    except OSError as exc:
        raise _start_error(exc) from exc
    except subprocess.TimeoutExpired as exc:
        raise _unavailable(str(exc)) from exc
    if result.returncode != 0:
        raise CinnaExit(EXIT_ERROR, "stop_failed", result.stderr.strip() or "pause failed")
    return {"identifier": identifier, "state": "paused"}


def tree_size(path: Path) -> int:
    if path.is_symlink() or not path.exists():
        return 0
    if path.is_file():
        return path.lstat().st_size
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return total


def synced_agent(
    root: Path, config: CinnaConfig, sessions: list[dict], sizes: bool
) -> dict:
    """One row of ``cinna account synced-agents --json``."""
    mine = [s for s in sessions if s.get("name") == session_name(config.agent_id)]
    state, detail = "not_syncing", None
    if mine:
        session = mine[0]
        found = session_state(session)
        conflicts = sum(conflict_count(s) for s in mine)
        if conflicts:
            state, detail = "attention", f"{conflicts} sync conflict(s)"
        elif found == "error":
            state, detail = "attention", session.get("lastError") or session.get("status")
        elif found == "paused":
            state = "paused"
        else:
            state, detail = "live", "connecting" if found == "connecting" else None
    scope = sync_scope.load(root)
    if scope.warnings and state != "attention":
        detail = scope.warnings[0]
    row = {
        "agent_id": config.agent_id,
        "name": config.agent_name,
        "workspace_path": str(root),
        "state": state,
        "detail": detail,
        "last_sync_at": sync_state.last_sync_at(config.agent_id),
        "held_back": [{"path": h.path, "size": h.size} for h in scope.held],
        "sizes": None,
    }
    if sizes:
        from cinna.sync_files import FETCHED, unsynced_files

        reclaimable = sum(f.stat().st_size for f in unsynced_files(root, scope))
        row["sizes"] = {
            "workspace": max(tree_size(workspace_dir(root)) - reclaimable, 0),
            "reclaimable": reclaimable + tree_size(root / FETCHED),
        }
    return row
