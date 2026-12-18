"""What live sync carries: built-in classes, the manifest's ``sync`` section, the
size guard's held-back paths.

``Scope.patterns`` is the one list behind three consumers: Mutagen's ``--ignore``
flags, the ``exclude=`` parameters of core's file routes, and the filter applied
while the first clone is extracted (``Matcher``).

Classes: **auto** syncs live, **on request** is listed and fetched by command,
**never** is not synced, cloned or fetched, and no setting changes that.
"""

import hashlib
import json
import logging
import os
import posixpath
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath

from cinna import platform_compat
from cinna.config import config_dir, workspace_dir

logger = logging.getLogger("cinna.sync_scope")

MANIFEST = "cinna-agent.json"

# A leading slash means the workspace root only, a trailing one folders only.
NEVER_SYNC = (
    # Backend-managed, regenerated remotely on every env (re)start. Read it with
    # `cinna exec` rather than syncing it.
    "/credentials/",
    "__pycache__/",
    "node_modules/",
    ".venv/",
    ".cinna/",
    ".mypy_cache/",
    ".pytest_cache/",
    ".DS_Store",
)
# What ``--ignore-vcs`` adds, spelled out so that core's filter agrees, and
# ``credentials`` as a file or link, which ``/credentials/`` does not match. Not in
# NEVER_SYNC: that list tells sessions from 0.8.0 and older apart.
_VCS = ("/credentials", ".git/", ".svn/", ".hg/", ".bzr/", "_darcs/")
ON_REQUEST = ("app-data", "logs", "databases", "uploads")

MB = 1024 * 1024
# The clone, Mutagen's staging limit and core's upload cap share this number.
MAX_FILE_SIZE = 100 * MB
HOLD_FOLDER_SIZE = 200 * MB
# A held-back path is released only well below the limit, so one that hovers
# around it does not recreate the session on every command.
RELEASE_FOLDER_SIZE = 100 * MB
RELEASE_FILE_SIZE = 50 * MB

# Core's limits for ``exclude=`` (contract: 200 patterns, request line < 32 KB).
_MAX_EXCLUDES = 200
_MAX_EXCLUDE_BYTES = 16_000


# ── matching, as Mutagen 0.18 and core do it ───────────────────────────────


@lru_cache(maxsize=2048)
def _component_regex(component: str) -> re.Pattern | None:
    """One path component of a pattern; None for syntax we do not translate."""
    out, i = [], 0
    while i < len(component):
        c = component[i]
        if c == "\\" and i + 1 < len(component):
            i += 1
            out.append(re.escape(component[i]))
        elif c == "*":
            out.append(".*")
        elif c == "?":
            out.append(".")
        elif c in "[{\\":
            return None
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out), re.DOTALL)


def _glob(pattern: list[str], path: list[str]) -> bool | None:
    if not pattern:
        return not path
    if pattern[0] == "**":
        results = [_glob(pattern[1:], path[i:]) for i in range(len(path) + 1)]
        return True if True in results else (None if None in results else False)
    if not path:
        return False
    regex = _component_regex(pattern[0])
    if regex is None:
        return None
    return _glob(pattern[1:], path[1:]) if regex.fullmatch(path[0]) else False


class Matcher:
    """``ignored(path, is_dir)`` for a pattern list: the last match wins, and
    nothing below an ignored folder is reached.

    A pattern it cannot translate (``[..]``, ``{..}``, only possible in a
    session somebody else configured) counts as "not ignored".
    """

    def __init__(self, patterns):
        self._rules = []
        for raw in patterns:
            negated = raw.startswith("!")
            body = raw[1:] if negated else raw
            folder_only = body.endswith("/")
            anchored = body.startswith("/")
            body = posixpath.normpath(body.strip("/")) if body.strip("/") else ""
            if not body:
                continue
            self._rules.append(
                (negated, folder_only, not anchored and "/" not in body, body.split("/"))
            )

    def _own(self, parts: list[str], is_dir: bool) -> bool:
        status = False
        for negated, folder_only, leaf, pattern in self._rules:
            if status != negated or (folder_only and not is_dir):
                continue
            hit = _glob(pattern, parts)
            if hit is False and leaf:
                hit = _glob(pattern, parts[-1:])
            if hit or (hit is None and negated):
                status = not negated
        return status

    def ignored(self, path: str, is_dir: bool) -> bool:
        parts = list(PurePosixPath(path).parts)
        return any(
            self._own(parts[: i + 1], is_dir or i < len(parts) - 1)
            for i in range(len(parts))
        )


_never = Matcher((*_VCS, *NEVER_SYNC))


def never_synced(path: str, is_dir: bool) -> bool:
    """Whether ``path`` (relative to ``workspace/``) is in the "never" class."""
    return _never.ignored(path, is_dir)


def never_excludes() -> list[str]:
    """``exclude=`` for listing and fetching, which do reach on-request paths."""
    return [*_VCS, *NEVER_SYNC]


def keeps_credentials_out(patterns) -> bool:
    """Whether a session's ignore list covers ``/credentials/`` for certain: it is
    there, and no re-include comes after it."""
    patterns = list(patterns or [])
    if NEVER_SYNC[0] not in patterns:
        return False
    last = len(patterns) - 1 - patterns[::-1].index(NEVER_SYNC[0])
    return not any(p.startswith("!") for p in patterns[last:])


def has_whole_never_list(patterns) -> bool:
    patterns = list(patterns or [])
    last_include = max((i for i, p in enumerate(patterns) if p.startswith("!")), default=-1)
    return set(NEVER_SYNC) <= set(patterns[last_include + 1 :])


# ── the manifest's ``sync`` section ────────────────────────────────────────


def check_path(raw) -> str:
    """A path for the ``sync`` section, without its trailing slash, or ValueError."""
    if not isinstance(raw, str) or not raw.strip("/ "):
        raise ValueError("not a path")
    if raw.startswith(("/", "!")) or re.match(r"[A-Za-z]:", raw):
        raise ValueError("must be relative to the workspace")
    if "\\" in raw or any(c in raw for c in "*?[]{}") or any(ord(c) < 32 for c in raw):
        raise ValueError("globs and special characters are not allowed")
    parts = raw.rstrip("/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("must not contain empty, '.' or '..' parts")
    path = "/".join(parts)
    # Case-folded: on a Mac, Credentials/ is credentials/.
    if never_synced(path.casefold(), True) or never_synced(path, True):
        raise ValueError("never syncs, whatever the settings")
    return path


def parse_section(manifest) -> tuple[dict[str, str], list[str]]:
    """``({path: "auto" | "on_request"}, warnings)``.

    One bad entry drops the whole section: the defaults apply, never a guess.
    """
    if not isinstance(manifest, dict):
        return {}, [f"{MANIFEST} is not a JSON object; the default sync scope applies"]
    section = manifest.get("sync")
    if section is None:
        return {}, []
    rules: dict[str, str] = {}
    problems = []
    if not isinstance(section, dict):
        problems.append("it is not an object")
        section = {}
    for name in ("on_request", "auto"):
        values = section.get(name, [])
        if not isinstance(values, list):
            problems.append(f"{name} is not a list")
            continue
        for raw in values:
            try:
                path = check_path(raw)
            except ValueError as exc:
                problems.append(f"{raw!r} {exc}")
                continue
            if rules.get(path, name) != name:
                problems.append(f"{raw!r} is listed twice")
            rules[path] = name
    if problems:
        return {}, [
            f"The sync section of {MANIFEST} is ignored, the defaults apply: "
            + "; ".join(problems)
        ]
    return rules, []


def parse_manifest_text(text: str | None) -> tuple[dict[str, str], list[str]]:
    if text is None:
        return {}, []
    try:
        return parse_section(json.loads(text))
    except ValueError as exc:
        return {}, [f"{MANIFEST} is not valid JSON ({exc}); the default sync scope applies"]


def read_manifest(workspace_root: Path) -> str | None:
    try:
        return (workspace_dir(workspace_root) / MANIFEST).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        logger.warning("unreadable manifest in %s: %s", workspace_root, exc)
        return ""  # not valid JSON: defaults plus a warning


# ── the scope ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Held:
    """A path the size guard keeps out of live sync."""

    path: str
    size: int
    is_file: bool = False


def _escape(path: str) -> str:
    return re.sub(r"([\\*?\[\]{}])", r"\\\1", path)


def _closest(rules: dict[str, str], path: str) -> str | None:
    """The rule of the most specific listed path at or above ``path``."""
    parts = path.split("/")
    for i in range(len(parts), 0, -1):
        rule = rules.get("/".join(parts[:i]))
        if rule:
            return rule
    return None


@dataclass
class Scope:
    rules: dict[str, str] = field(default_factory=dict)  # from the manifest
    held: list[Held] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self):
        # Naming a folder under ``auto`` includes it whatever its size. A single
        # file over the limit stays out: Mutagen would refuse to stage it, after
        # transferring 100 MB of it in every cycle.
        self.held = [h for h in self.held if h.is_file or _closest(self.rules, h.path) != "auto"]
        self._matcher: Matcher | None = None

    def classes(self) -> dict[str, str]:
        rules = {p: "on_request" for p in ON_REQUEST}
        rules.update({h.path: "on_request" for h in self.held if not h.is_file})
        rules.update(self.rules)
        rules.update({h.path: "on_request" for h in self.held if h.is_file})
        return rules

    @property
    def patterns(self) -> list[str]:
        """Parents before children, the "never" list last so that it always wins.

        Mutagen does not enter an ignored folder, so an auto path inside an
        on-request one needs ``/a/*`` plus ``!/a/b``, on every level down to it.
        """
        rules = self.classes()
        out: list[str] = []

        def emit(path: str, inherited: str) -> None:
            mine = rules.get(path, inherited)
            prefix = path + "/"
            below = sorted({
                prefix + p[len(prefix):].split("/")[0] for p in rules if p.startswith(prefix)
            })
            opens = mine == "on_request" and any(
                p.startswith(prefix) and r == "auto" for p, r in rules.items()
            )
            if mine == "auto" or opens:
                if inherited == "on_request":
                    out.append("!/" + _escape(path))
                if opens:
                    out.append(f"/{_escape(path)}/*")
                for child in below:
                    emit(child, mine)
            elif inherited == "auto":
                out.append("/" + _escape(path))

        for top in sorted({p.split("/")[0] for p in rules}):
            emit(top, "auto")
        return [*out, *platform_compat.CHANGED_NAMES, *_VCS, *NEVER_SYNC]

    @property
    def digest(self) -> str:
        symlinks = [] if platform_compat.symlinks_allowed() else ["no symlinks"]
        text = "\n".join([*self.patterns, str(MAX_FILE_SIZE), *symlinks])
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def excludes(self) -> list[str]:
        """The patterns for ``exclude=``, or the "never" part when they do not fit
        in a URL (the extract filter then does the rest)."""
        # The server can store every name; only this computer cannot.
        patterns = [p for p in self.patterns if p not in platform_compat.CHANGED_NAMES]
        if len(patterns) > _MAX_EXCLUDES or sum(len(p.encode()) * 3 for p in patterns) > _MAX_EXCLUDE_BYTES:
            return never_excludes()
        return patterns

    def ignored(self, path: str, is_dir: bool) -> bool:
        if self._matcher is None:
            self._matcher = Matcher(self.patterns)
        return self._matcher.ignored(path, is_dir)


# ── held-back state ────────────────────────────────────────────────────────


def _state_file(workspace_root: Path) -> Path:
    return config_dir(workspace_root) / "sync" / "held-back.json"


def _write_state(path: Path, data: dict) -> None:
    """Write a file under ``.cinna/sync/`` in one step, so that no reader sees half."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_held(workspace_root: Path) -> list[Held]:
    try:
        items = json.loads(_state_file(workspace_root).read_text(encoding="utf-8"))["held"]
        return [Held(str(i["path"]), int(i["size"]), bool(i.get("is_file"))) for i in items]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def save_held(workspace_root: Path, held: list[Held]) -> None:
    _write_state(_state_file(workspace_root), {"held": [vars(h) for h in held]})


def load(workspace_root: Path) -> Scope:
    """The scope from local files only: the manifest and the last size check."""
    rules, warnings = parse_manifest_text(read_manifest(workspace_root))
    return Scope(rules, load_held(workspace_root), warnings)


def _copies_file(workspace_root: Path) -> Path:
    return config_dir(workspace_root) / "sync" / "synced-copies.json"


def load_synced_copies(workspace_root: Path) -> dict[str, str]:
    """``{path: SHA-1}`` of files that left live sync, as both sides had them then."""
    try:
        files = json.loads(_copies_file(workspace_root).read_text(encoding="utf-8"))["files"]
        return {str(p): str(d) for p, d in files.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def add_synced_copies(workspace_root: Path, files) -> None:
    """Add the ``(path, digest)`` pairs the current scope keeps out of live sync."""
    scope = load(workspace_root)
    new = {
        path: digest.hex()
        for path, digest in files
        if len(digest) == 20 and scope.ignored(path, False) and not never_synced(path, False)
    }
    if not new:
        return
    known = {
        p: d
        for p, d in load_synced_copies(workspace_root).items()
        if (workspace_dir(workspace_root) / p).is_file()
    }
    path = _copies_file(workspace_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"files": {**known, **new}}), encoding="utf-8")
    tmp.replace(path)


# ── what this computer cannot hold ─────────────────────────────────────────


@dataclass(frozen=True)
class Unstorable:
    """A path in the container that does not sync because of this computer."""

    path: str
    reason: str  # "name" (Windows would change it) | "symlink"


def _unstorable_file(workspace_root: Path) -> Path:
    return config_dir(workspace_root) / "sync" / "unstorable.json"


def load_unstorable(workspace_root: Path) -> tuple[list[Unstorable], int]:
    """What the last look at the container found, and how many more there were."""
    try:
        data = json.loads(_unstorable_file(workspace_root).read_text(encoding="utf-8"))
        found = [Unstorable(str(i["path"]), str(i["reason"])) for i in data["paths"]]
        return found, int(data["more"])
    except (OSError, ValueError, KeyError, TypeError):
        return [], 0


def save_unstorable(workspace_root: Path, found: list[Unstorable], more: int) -> None:
    path = _unstorable_file(workspace_root)
    if not found:
        path.unlink(missing_ok=True)
        return
    _write_state(path, {"paths": [vars(u) for u in found], "more": more})


def describe_unstorable(workspace_root: Path) -> list[str]:
    """One sentence per reason, for ``sync status``, ``doctor`` and the commands."""
    found, more = load_unstorable(workspace_root)
    texts = []
    for reason, why in (
        ("name", "Windows cannot store a name that ends in a dot or space"),
        ("symlink", "Windows creates symlinks only in developer mode"),
    ):
        paths = [u.path for u in found if u.reason == reason]
        if paths:
            listed = ", ".join(repr(p) for p in paths[:10])
            rest = f" and {len(paths) - 10} more" if len(paths) > 10 else ""
            texts.append(f"Only in the container, {why}: {listed}{rest}")
    if texts and more:
        texts.append(f"{more} more such path(s) in the container are not listed")
    return texts


# ── size guard ─────────────────────────────────────────────────────────────


def choose_held(rules: dict[str, str], previous: list[Held], list_dir) -> list[Held]:
    """Which auto paths are too big to sync live.

    ``list_dir(path)`` returns ``(entries, truncated)`` one level deep, with the
    "never" and on-request paths already left out; a folder's size is recursive.

    From an oversized folder it goes down to the smallest path that explains the
    size: a child over the limit, or one that makes up at least half of what is
    still too much. Only without such a child is the folder itself held back.
    A path held earlier stays held until it is well below the limit, and the
    result for unchanged sizes is always the same.
    """
    before = {h.path: h for h in previous}
    smallest = RELEASE_FILE_SIZE if any(h.is_file for h in previous) else RELEASE_FOLDER_SIZE

    def may_hold(path: str) -> bool:
        return _closest(rules, path) != "auto"

    def visit(folder: str, size: int) -> tuple[list[Held], int]:
        """Held paths at or below ``folder``, and how many bytes they take out."""
        was = before.get(folder)
        if was and not was.is_file and size >= RELEASE_FOLDER_SIZE and may_hold(folder):
            return [Held(folder, size)], size
        if size < smallest:
            return [], 0
        entries, truncated = list_dir(folder)
        held: list[Held] = []
        out = 0
        rest: list[tuple[int, dict]] = []
        seen = set()
        for e in entries:
            seen.add(e["path"])
            if e["type"] == "dir":
                below, gone = visit(e["path"], e["size"])
                held += below
                out += gone
                if e["size"] - gone > 0:
                    rest.append((e["size"] - gone, e))
            else:
                limit = RELEASE_FILE_SIZE if e["path"] in before else MAX_FILE_SIZE
                if e["size"] > limit:
                    held.append(Held(e["path"], e["size"], True))
                    out += e["size"]
                else:
                    rest.append((e["size"], e))
        if truncated:
            for path, h in before.items():
                if str(PurePosixPath(path).parent) == (folder or ".") and path not in seen:
                    held.append(h)
                    out += h.size
        if not folder:
            return held, out
        if not may_hold(folder):
            return held, size  # included on purpose: not the parent's problem
        rest.sort(key=lambda r: (-r[0], r[1]["path"]))
        while size - out > HOLD_FOLDER_SIZE:
            left = size - out
            if not (rest and rest[0][0] * 2 >= left and rest[0][1]["type"] == "dir"
                    and may_hold(rest[0][1]["path"])):
                return [Held(folder, size)], size
            gone, entry = rest.pop(0)
            inside = entry["path"] + "/"
            held = [h for h in held if not h.path.startswith(inside)]
            held.append(Held(entry["path"], entry["size"]))
            out += gone
        return held, out

    held, _ = visit("", HOLD_FOLDER_SIZE)
    return sorted(held, key=lambda h: h.path)


def big_local_files(workspace_root: Path, scope: Scope) -> list[Held]:
    """Local files over the limit that the scope would sync.

    Mutagen refuses to stage them, but only after sending 100 MB, every cycle.
    """
    root = workspace_dir(workspace_root)
    before = {h.path for h in load_held(workspace_root) if h.is_file}
    found = []
    for base, dirs, files in os.walk(root):
        rel = Path(base).relative_to(root)
        dirs[:] = [d for d in dirs if not scope.ignored((rel / d).as_posix(), True)]
        for name in files:
            path = (rel / name).as_posix()
            try:
                size = os.lstat(os.path.join(base, name)).st_size
            except OSError:
                continue
            limit = RELEASE_FILE_SIZE if path in before else MAX_FILE_SIZE
            if size > limit and not scope.ignored(path, False):
                found.append(Held(path, size, True))
    return found


def keep_held_with_local_copy(
    workspace_root: Path, measured: list[Held], previous: list[Held]
) -> list[Held]:
    """Do not release a path while an old copy of it is still here: the new session
    would upload it and undo a cleanup in the container. A file that shrank here is
    the user's own edit, so it is released."""
    root = workspace_dir(workspace_root)

    def stays(h: Held) -> bool:
        path = root / h.path
        if h.is_file:
            return path.is_file() and path.stat().st_size >= RELEASE_FILE_SIZE
        return any(files for _base, _dirs, files in os.walk(path))

    def covered(h: Held) -> bool:
        return any(h.path == m.path or h.path.startswith(m.path + "/") for m in measured)

    return [*measured, *(h for h in previous if not covered(h) and stays(h))]


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit in ("B", "KB") else f"{value:.1f} {unit}"
        value /= 1024
    return str(size)
