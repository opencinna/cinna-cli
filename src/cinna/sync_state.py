"""Small per-agent state under ``~/.cinna/`` shared by the CLI and the ssh shim.

Kept import-light: the shim loads it on every connection.

- ``sync/<agent>.lock``: one command at a time creates, resumes or replaces an
  agent's session. Without it two commands could each create one.
- ``sync/<agent>.dev``: held (shared lock) by an open ``cinna dev``, with its pid
  as content. A lock rather than a pid check: the kernel drops it when the
  process dies, and a reused pid cannot keep a session "foreground" forever.
- ``sync/<agent>.json``: ``last_sync_at``.
"""

import contextlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows outside WSL, where Mutagen sync is not supported
    fcntl = None

from cinna import config as _config

LOCK_TIMEOUT = 660.0  # a holder may be in a 600 s flush
_held: dict[str, int] = {}  # agent_id -> depth, so nested calls do not deadlock
_dev_files: dict[str, object] = {}


def _path(agent_id: str, suffix: str) -> Path:
    # Read at call time: tests point GLOBAL_STATE_DIR elsewhere.
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in agent_id)
    return _config.GLOBAL_STATE_DIR / "sync" / f"{safe}{suffix}"


def _open(agent_id: str, suffix: str):
    path = _path(agent_id, suffix)
    path.parent.mkdir(parents=True, exist_ok=True)
    return open(path, "a+")


@contextlib.contextmanager
def session_lock(agent_id: str, on_wait=lambda: None, timeout: float = LOCK_TIMEOUT):
    """Exclusive across processes, re-entrant within one. Raises TimeoutError."""
    if fcntl is None or _held.get(agent_id):
        _held[agent_id] = _held.get(agent_id, 0) + 1
        try:
            yield
        finally:
            _held[agent_id] -= 1
        return
    with _open(agent_id, ".lock") as fh:
        deadline = time.monotonic() + timeout
        waiting = False
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(agent_id) from None
                if not waiting:
                    waiting = True
                    on_wait()
                time.sleep(0.2)
        _held[agent_id] = 1
        try:
            yield
        finally:
            _held[agent_id] = 0
            fcntl.flock(fh, fcntl.LOCK_UN)


def mark_foreground(agent_id: str) -> None:
    """Announce an open ``cinna dev`` until ``clear_foreground`` or process end."""
    if fcntl is None or agent_id in _dev_files:
        return
    fh = _open(agent_id, ".dev")
    fcntl.flock(fh, fcntl.LOCK_SH)
    fh.truncate(0)
    fh.write(str(os.getpid()))
    fh.flush()
    _dev_files[agent_id] = fh


def clear_foreground(agent_id: str) -> None:
    fh = _dev_files.pop(agent_id, None)
    if fh is not None:
        fh.close()


def is_foreground(agent_id: str) -> bool:
    """Whether a ``cinna dev`` is open for this agent, in any process."""
    if fcntl is None or not _path(agent_id, ".dev").is_file():
        return False
    for _ in range(5):
        try:
            with open(_path(agent_id, ".dev")) as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            time.sleep(0.01)  # it may be another probe, which is gone in a moment
        except OSError:
            return False
    return True


def is_busy(agent_id: str) -> bool:
    """Whether a command is working on this agent's session right now."""
    if fcntl is None:
        return False
    try:
        with open(_path(agent_id, ".lock")) as fh:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def set_wanted(agent_id: str, wanted: bool) -> None:
    """Set while a session is being replaced. If that fails half-way, ``exec`` still
    knows that this agent syncs here and does not run old code."""
    path = _path(agent_id, ".wanted")
    if wanted:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    else:
        path.unlink(missing_ok=True)


def is_wanted(agent_id: str) -> bool:
    return _path(agent_id, ".wanted").exists()


def record_sync(agent_id: str) -> None:
    """Best effort: a missing date must never break a sync."""
    path = _path(agent_id, ".json")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"last_sync_at": now}))
        tmp.replace(path)
    except OSError:
        pass


def last_sync_at(agent_id: str) -> str | None:
    try:
        return json.loads(_path(agent_id, ".json").read_text()).get("last_sync_at")
    except (OSError, ValueError, AttributeError):
        return None
