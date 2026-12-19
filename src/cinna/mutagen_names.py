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


def may_have_session(agent_id: str, folder: Path | None = None) -> bool:
    """Whether a saved session could belong to this agent or cover ``folder`` (be
    rooted at, above or inside it).

    For a decision to delete when Mutagen itself cannot be asked: reads the same files
    as ``has_saved_session``, but whatever cannot be read counts as a yes.
    """
    try:
        files = list((data_directory() / "sessions").iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    for path in files:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if session_name(agent_id).encode() in data or f"cinna-agent-{agent_id}".encode() in data:
            return True
        if folder is not None and _has_root_near(data, folder):
            return True
    return False


def _has_root_near(data: bytes, folder: Path) -> bool:
    # Case-folded: on Windows and a Mac two spellings are one folder.
    text = _fold(data)
    for spelling in {folder.absolute(), folder.resolve()}:
        if _fold(os.fsencode(spelling)) + os.sep in text:
            return True
        # An endpoint's path is field 5 of a protobuf message: 0x2A, its length, itself.
        for root in (spelling, *spelling.parents):
            raw = os.fsencode(root)
            size = len(raw)
            length = bytes([size]) if size < 128 else bytes([size & 127 | 128, size >> 7])
            if _fold(b"\x2a" + length + raw) in text:
                return True
    return False


def _fold(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape").casefold()


def any_saved_session() -> bool:
    """Whether Mutagen has any session on disk. Unknown counts as yes."""
    try:
        return any((data_directory() / "sessions").iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
