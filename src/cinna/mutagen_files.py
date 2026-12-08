"""Read Mutagen's own session and archive files (0.18, protobuf).

Two facts are nowhere in ``mutagen sync list``, or not where they are needed:

- the ignore list of a session while its ssh shim connects (asking the daemon then
  could block on the session that is waiting for the shim);
- what a paused session last saw identical on both sides (its archive). Anything in
  there that is missing locally is deleted in the container when it resumes.

Every reader raises ``ValueError`` or ``OSError`` rather than guess.
"""

import os
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from cinna.mutagen_names import data_directory, session_name

_DIRECTORY, _FILE, _SYMLINK = 0, 1, 2


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if pos >= len(data) or shift > 63:
            raise ValueError("truncated Mutagen file")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, pos
        shift += 7


def _fields(data: bytes) -> dict[int, list]:
    """One protobuf message as ``{field number: [int | bytes, ...]}``."""
    out: dict[int, list] = {}
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        wire = tag & 7
        if wire == 0:
            value, pos = _varint(data, pos)
        else:
            if wire == 2:
                size, pos = _varint(data, pos)
            elif wire in (1, 5):
                size = 8 if wire == 1 else 4
            else:
                raise ValueError("unknown Mutagen file format")
            value, pos = data[pos : pos + size], pos + size
            if pos > len(data):
                raise ValueError("truncated Mutagen file")
        out.setdefault(tag >> 3, []).append(value)
    return out


def _message(fields: dict[int, list], number: int) -> bytes | None:
    value = fields.get(number, [None])[-1]
    if value is not None and not isinstance(value, bytes):
        raise ValueError("unknown Mutagen file format")
    return value


def has_old_session(agent_id: str) -> bool:
    """Whether a saved session of this agent lacks the never-synced list (created by
    cinna-cli 0.8.0 or older). One that cannot be read counts."""
    from cinna.sync_scope import has_whole_never_list

    name = session_name(agent_id).encode()
    try:
        files = list((data_directory() / "sessions").iterdir())
    except OSError:
        return False
    for path in files:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if name not in data:
            continue
        try:
            session = _fields(data)
            if name not in session.get(14, []):
                continue
            ignores = _fields(_message(session, 9) or b"").get(32, [])
            if not has_whole_never_list([p.decode() for p in ignores]):
                return True
        except (ValueError, AttributeError):
            return True
    return False


@dataclass
class Entry:
    """A file, link or folder as both sides had it after the last sync."""

    kind: int
    digest: bytes = b""
    contents: dict[str, "Entry"] = field(default_factory=dict)

    def files(self, prefix: str = ""):
        """``(path, digest)`` of every file below."""
        for name, entry in self.contents.items():
            if entry.kind == _FILE:
                yield prefix + name, entry.digest
            else:
                yield from entry.files(f"{prefix}{name}/")


def _entry(data: bytes) -> Entry:
    fields = _fields(data)
    kind = fields.get(1, [_DIRECTORY])[-1]
    if kind not in (_DIRECTORY, _FILE, _SYMLINK):
        raise ValueError("unknown Mutagen file format")
    entry = Entry(kind, _message(fields, 8) or b"")
    for item in fields.get(5, []):
        pair = _fields(item)
        entry.contents[(_message(pair, 1) or b"").decode()] = _entry(_message(pair, 2) or b"")
    return entry


def archive(identifier: str) -> Entry:
    """What the session last saw identical on both sides; an empty folder when it
    never completed a sync."""
    content = _message(_fields((data_directory() / "archives" / identifier).read_bytes()), 1)
    return _entry(content) if content is not None else Entry(_DIRECTORY)


def missing_locally(entry: Entry, path: Path, name: str = "") -> list[str]:
    """Paths of ``entry`` that are gone at ``path``, or are something else now: what
    Mutagen would carry over as a deletion. Names are compared exactly, because on a
    Mac ``Credentials`` also answers to ``credentials``."""
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return [name]
    expected = {_DIRECTORY: stat.S_ISDIR, _FILE: stat.S_ISREG, _SYMLINK: stat.S_ISLNK}
    if not expected[entry.kind](mode):
        return [name]
    if entry.kind != _DIRECTORY:
        return []
    here = {unicodedata.normalize("NFC", n): n for n in os.listdir(path)}
    gone = []
    for child, below in entry.contents.items():
        child_name = f"{name}/{child}".lstrip("/")
        actual = here.get(unicodedata.normalize("NFC", child))
        gone += [child_name] if actual is None else missing_locally(below, path / actual, child_name)
    return gone
