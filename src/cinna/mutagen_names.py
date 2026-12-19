"""The Mutagen binary, data directory and session naming, without heavy imports
(the ssh shim and the polled ``cinna sync sessions`` use them)."""

import os
from pathlib import Path

MUTAGEN_BIN_ENV = "CINNA_MUTAGEN_BIN"
# Next to the ``ssh`` launcher: the path of ``mutagen``, for a shim whose daemon has
# neither the variable nor our PATH.
MUTAGEN_PATH_FILE = "mutagen-path"


def mutagen_override() -> str:
    """The value of ``CINNA_MUTAGEN_BIN``, or ``""``."""
    return os.environ.get(MUTAGEN_BIN_ENV, "").strip()


def mutagen_binary() -> str:
    """The ``mutagen`` executable every subprocess call uses.

    ``CINNA_MUTAGEN_BIN`` (an absolute path) wins over the ``PATH`` lookup —
    Cinna Desktop ships its own pinned Mutagen next to cinna-cli and points the
    CLI at it without touching the user's PATH. Unset → plain ``mutagen``.
    """
    return mutagen_override() or "mutagen"


def data_directory() -> Path:
    override = os.environ.get("MUTAGEN_DATA_DIRECTORY")
    return Path(override) if override else Path.home() / ".mutagen"


def session_name(agent_id: str) -> str:
    """Stable session label — one Mutagen session per agent."""
    short = agent_id.replace("-", "")[:8]
    return f"cinna-{short}"


def has_saved_session(agent_id: str) -> bool:
    """Whether Mutagen has a session for this agent on disk, running or not.

    Reads Mutagen's session files, so it neither needs nor starts the daemon.
    An unreadable file counts as a yes; the daemon then decides.
    """
    name = session_name(agent_id).encode()
    try:
        files = list((data_directory() / "sessions").iterdir())
    except OSError:
        return False
    for path in files:
        try:
            if name in path.read_bytes():
                return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def any_saved_session() -> bool:
    """Whether Mutagen has any session on disk. Unknown counts as yes."""
    try:
        return any((data_directory() / "sessions").iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
