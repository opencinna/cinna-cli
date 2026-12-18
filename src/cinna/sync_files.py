"""Files outside live sync: list, fetch and upload on request, the scope editor,
and the local cleanups (``free-space``, ``unsync --delete-files``).

Both cleanups delete a local file only when the container provably has it, and
only while no Mutagen session could carry the deletion there.
"""

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

import click

from cinna import console, platform_compat, sync_scope, sync_session, sync_state
from cinna.client import PlatformClient
from cinna.config import CinnaConfig, workspace_dir
from cinna.errors import EXIT_ERROR, EXIT_USAGE, CinnaExit
from cinna.mutagen_names import any_saved_session, has_saved_session
from cinna.sync_scope import MANIFEST, MAX_FILE_SIZE, Scope, human_size

logger = logging.getLogger("cinna.sync_files")

FETCHED = "fetched"
REMOTE_ROOT = "/app/workspace"


# ── arguments ──────────────────────────────────────────────────────────────


def parse_since(text: str | None) -> str | None:
    """``7d`` / ``12h`` / ``30m`` / ``2w`` ago, or an ISO date, as ISO 8601."""
    if not text:
        return None
    match = re.fullmatch(r"(\d{1,6})([mhdw])", text.strip())
    if match:
        unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[match[2]]
        try:
            moment = datetime.now(timezone.utc) - timedelta(**{unit: int(match[1])})
        except OverflowError:
            raise click.UsageError(f"--since: too far back: {text!r}") from None
        return moment.isoformat(timespec="seconds")
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        raise click.UsageError(f"--since: expected 7d, 12h, 30m, 2w or an ISO date, got {text!r}") from None
    return (moment if moment.tzinfo else moment.astimezone()).isoformat()


def parse_size(text: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMG]?)B?", text.strip(), re.IGNORECASE)
    if not match:
        raise click.UsageError(f"--max-size: expected a size like 50MB, got {text!r}")
    return int(float(match[1]) * 1024 ** " KMG".index(match[2].upper() or " "))


def remote_path(raw: str) -> str:
    """Workspace-relative path as core wants it; ``workspace/`` in front is fine."""
    path = raw.strip()
    for prefix in (REMOTE_ROOT + "/", "workspace/", "./"):
        path = path.removeprefix(prefix)
    path = path.rstrip("/")
    if path in ("", ".", REMOTE_ROOT, "workspace"):
        return ""
    if path.startswith("/") or ".." in path.split("/"):
        raise CinnaExit(EXIT_USAGE, "path_not_allowed", f"Not a path in the workspace: {raw}")
    if sync_scope.never_synced(path, True):
        raise CinnaExit(
            EXIT_ERROR, "path_not_allowed",
            f"{raw} is never synced or fetched. Look at it with 'cinna exec'.",
        )
    return path


# ── ls, get, put ───────────────────────────────────────────────────────────


def ls(config: CinnaConfig, path: str, since: str | None, depth: int = 1) -> dict:
    with PlatformClient(config) as client:
        return client.list_workspace(
            config.agent_id, remote_path(path), depth=depth,
            since=parse_since(since), exclude=sync_scope.never_excludes(),
        )


def get(config: CinnaConfig, root: Path, path: str, since: str | None, max_size: str) -> dict:
    """A one-time copy in ``fetched/``, beside ``workspace/`` so nobody edits it
    believing it syncs."""
    remote, limit, moment = remote_path(path), parse_size(max_size), parse_since(since)
    exclude = sync_scope.never_excludes()
    target = root / FETCHED
    if target.is_symlink():
        raise click.ClickException(f"{target} is a link; remove it first.")
    with PlatformClient(config) as client, tempfile.TemporaryFile() as archive:
        info = client.list_workspace(config.agent_id, remote, 0, moment, exclude)
        size, files = info.get("total_size") or 0, info.get("total_files") or 0
        console.status(f"{path}: {files} file(s), {human_size(size)}")
        if size > limit:
            raise CinnaExit(
                EXIT_ERROR, "too_large",
                f"{human_size(size)} is more than the limit of {human_size(limit)}. "
                "Narrow it (a subfolder, --since 7d), raise --max-size, or analyse it "
                "in place with 'cinna exec'.",
                extra={"total_size": size, "total_files": files},
            )
        client.download_workspace_path(
            config.agent_id, remote, archive, moment, limit, exclude
        )
        written = _extract(archive, target)
    return {"path": str(target / remote), "files": len(written), "size": sum(written.values())}


def _extract(archive, target: Path) -> dict[str, int]:
    written = {}
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            name = PurePosixPath(info.filename)
            if info.is_dir():
                continue
            if platform_compat.leaves_folder(info.filename):
                raise click.ClickException(f"Unsafe path in the archive: {info.filename}")
            if not platform_compat.storable(info.filename):
                console.warn(f"Not fetched, Windows cannot store the name: {info.filename!r}")
                continue
            out = target / name
            out.parent.mkdir(parents=True, exist_ok=True)
            if not out.parent.resolve().is_relative_to(target.resolve()):
                raise click.ClickException(f"{out.parent} leads out of {target}")
            part = out.with_name(out.name + ".part")
            with zf.open(info) as src, open(part, "wb") as dst:
                shutil.copyfileobj(src, dst)
            stamp = datetime(*info.date_time, tzinfo=timezone.utc).timestamp()
            os.utime(part, (stamp, stamp))
            part.replace(out)
            written[info.filename] = info.file_size
    return written


def put(config: CinnaConfig, root: Path, source: Path, path: str, force: bool) -> dict:
    remote = remote_path(path)
    if path.endswith("/") or not remote:
        remote = f"{remote}/{source.name}".lstrip("/")
    if not sync_scope.load(root).ignored(remote, False):
        raise CinnaExit(
            EXIT_ERROR, "path_syncs_live",
            f"{remote} syncs live: copy the file into workspace/{remote} instead. "
            "'cinna sync put' is for on-request paths such as app-data/.",
        )
    size = source.stat().st_size
    if size > MAX_FILE_SIZE:
        raise CinnaExit(
            EXIT_ERROR, "too_large",
            f"{source} is {human_size(size)}; the limit is {human_size(MAX_FILE_SIZE)}.",
        )
    try:
        with PlatformClient(config) as client, open(source, "rb") as fh:
            return client.upload_workspace_file(config.agent_id, fh, remote, force)
    except CinnaExit as exc:
        if exc.code != "file_exists":
            raise
        raise CinnaExit(
            exc.exit_code, exc.code,
            f"{remote} already exists in the container, and it may be live user data. "
            "Overwrite it with --force.",
            extra=exc.extra,
        ) from exc


# ── scope editor ───────────────────────────────────────────────────────────


def edit_scope(config: CinnaConfig, root: Path, auto: list[str], on_request: list[str]) -> None:
    """Write paths into the manifest's ``sync`` section; no paths, no change."""
    text = sync_scope.read_manifest(root)
    if text is None:
        manifest = _new_manifest(config, root)
    else:
        try:
            manifest = json.loads(text)
        except ValueError as exc:
            raise click.ClickException(f"workspace/{MANIFEST} is not valid JSON: {exc}") from exc
        _rules, warnings = sync_scope.parse_section(manifest)
        if warnings:
            raise click.ClickException(f"Fix workspace/{MANIFEST} first. {warnings[0]}")
    section = manifest.setdefault("sync", {})
    for name, other, paths in (
        ("auto", "on_request", auto), ("on_request", "auto", on_request),
    ):
        for raw in paths:
            try:
                path = sync_scope.check_path(raw.removeprefix("workspace/").removeprefix("./"))
            except ValueError as exc:
                raise click.UsageError(f"{raw}: {exc}") from None
            for key in (name, other):
                kept = [p for p in section.get(key, []) if p.rstrip("/") != path]
                if kept or key in section:
                    section[key] = kept
            is_file = (workspace_dir(root) / path).is_file()
            section.setdefault(name, []).append(path if is_file else path + "/")
    target = workspace_dir(root) / MANIFEST
    tmp = target.with_name(f".mutagen-temporary-cinna-{os.getpid()}")  # Mutagen skips it
    tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(target)


def _new_manifest(config: CinnaConfig, root: Path) -> dict:
    """A minimal valid manifest. ``schema_version`` without ``id`` is the kit's
    form for a folder that has no identity of its own."""
    # Through exec, not the file routes: an older server or environment has it too.
    path = f"{REMOTE_ROOT}/{MANIFEST}"
    text = _exec_output(
        config,
        ["sh", "-c", f"if [ -e {path} ] || [ -L {path} ]; then echo cinna-manifest:yes; "
                     "else echo cinna-manifest:no; fi"],
    )
    if "cinna-manifest:yes" in text:
        raise click.ClickException(
            f"The container has a {MANIFEST} that is not here yet. Run 'cinna sync pull' first."
        )
    if "cinna-manifest:no" not in text:
        raise click.ClickException(f"Could not check whether the container has a {MANIFEST}.")
    from cinna.account import find_account_root, load_account_config
    from cinna.client import AccountClient
    from cinna.errors import AccountConfigNotFoundError

    description = None
    try:
        account = load_account_config(find_account_root(start=root))
        with AccountClient(account) as client:
            description = client.get_agent(config.agent_id).get("description")
    except AccountConfigNotFoundError:
        pass  # standalone workspace
    except click.ClickException as exc:
        logger.warning("agent description unavailable: %s", exc)
    name = config.agent_name.strip()[:255] or "Agent"
    return {
        "schema_version": 1,
        "name": name,
        "slug": manifest_slug(name),
        "description": (description or "").strip()[:2000] or name,
    }


def manifest_slug(name: str) -> str:
    """The folder-style name in the kit schema's form: ``^[a-z0-9][a-z0-9-]{1,62}$``."""
    from cinna.bootstrap import normalize_agent_dir_name

    slug = normalize_agent_dir_name(name)[:63].rstrip("-")
    return slug if len(slug) > 1 else f"agent-{slug}"


# ── what exists only outside live sync ─────────────────────────────────────


def unsynced_tops(root: Path, scope: Scope) -> list[Path]:
    """The local files and folders the scope keeps out of live sync, outermost
    first, without the "never" class and without links."""
    ws = workspace_dir(root)
    tops = []
    for base, dirs, files in os.walk(ws):
        rel = Path(base).relative_to(ws)
        for name in list(dirs):
            path = (rel / name).as_posix()
            if (Path(base) / name).is_symlink() or sync_scope.never_synced(path, True):
                dirs.remove(name)
            elif scope.ignored(path, True):
                dirs.remove(name)
                tops.append(Path(base) / name)
        for name in files:
            path = (rel / name).as_posix()
            if (
                not (Path(base) / name).is_symlink()
                and scope.ignored(path, False)
                and not sync_scope.never_synced(path, False)
            ):
                tops.append(Path(base) / name)
    return sorted(tops)


def _files_below(root: Path, top: Path) -> list[Path]:
    if top.is_file():
        return [top]
    ws = workspace_dir(root)
    found = []
    for base, dirs, files in os.walk(top):
        rel = Path(base).relative_to(ws)
        dirs[:] = [d for d in dirs if not sync_scope.never_synced((rel / d).as_posix(), True)]
        for name in files:
            path = Path(base) / name
            if path.is_file() and not path.is_symlink() and not sync_scope.never_synced(
                (rel / name).as_posix(), False
            ):
                found.append(path)
    return found


def unsynced_files(root: Path, scope: Scope) -> list[Path]:
    return [f for top in unsynced_tops(root, scope) for f in _files_below(root, top)]


# Runs in the container. Answers one letter per file: "s" same content, "d"
# different, "m" missing.
_COMPARE_SCRIPT = f"""\
import hashlib, json, os, sys
out = ""
for rel, size, digest in json.loads(sys.argv[1]):
    path = os.path.join("{REMOTE_ROOT}", rel)
    try:
        st = os.lstat(path)
        if not os.path.isfile(path) or os.path.islink(path):
            out += "m"
            continue
        same = False
        if st.st_size == size:
            h = hashlib.sha256()
            with open(path, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    h.update(block)
            same = h.hexdigest() == digest
        out += "s" if same else "d"
    except OSError:
        out += "m"
print("cinna-compare:" + out)
"""
_COMPARE_BYTES = 40_000  # the command is one argument, at most 128 KB on Linux


def _hash(path: Path, algorithm: str = "sha256") -> str:
    digest = hashlib.new(algorithm)
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _exec_output(config: CinnaConfig, command: list[str]) -> str:
    """Stdout of a command in the container; empty when it failed."""
    text, code = "", None
    with PlatformClient(config) as client:
        for event in client.stream_exec(config.agent_id, shlex.join(command), timeout=1800):
            if event.get("type") == "tool_result_delta":
                if (event.get("metadata") or {}).get("stream", "stdout") == "stdout":
                    text += event.get("content") or ""
            elif event.get("type") == "done":
                code = int(event.get("exit_code", 0))
    return text if code == 0 else ""


def compare_with_container(config: CinnaConfig, root: Path, files: list[Path]) -> dict[Path, str]:
    """``{file: s | d | m}``, see ``_COMPARE_SCRIPT``. Raises when unknown."""
    ws = workspace_dir(root)
    result: dict[Path, str] = {}
    batch: list[tuple[Path, list]] = []
    used = 0

    def send() -> None:
        command = ["python3", "-c", _COMPARE_SCRIPT, json.dumps([row for _f, row in batch])]
        match = re.search(r"cinna-compare:([sdm]*)", _exec_output(config, command))
        if not match or len(match[1]) != len(batch):
            raise click.ClickException("Could not compare the files with the container's.")
        result.update(zip((f for f, _row in batch), match[1]))
        batch.clear()

    for path in files:
        st = path.stat()
        row = [path.relative_to(ws).as_posix(), st.st_size, _hash(path)]
        size = len(json.dumps(row)) + 2
        if batch and used + size > _COMPARE_BYTES:
            send()
            used = 0
        batch.append((path, row))
        used += size
    if batch:
        send()
    return result


def _why_keep(root: Path, verdicts: dict[Path, str]) -> dict[Path, str]:
    """``{file: reason}`` for the files outside live sync that may hold something the
    container never had.

    A file that differs is an old copy only if it still is what both sides had when
    it left live sync (``synced-copies.json``). Dates prove nothing: the agent keeps
    writing its logs, so the container's file is newer than a local edit too.
    """
    copies = sync_scope.load_synced_copies(root)
    ws = workspace_dir(root)
    kept = {}
    for path, verdict in verdicts.items():
        if verdict == "m":
            kept[path] = "only here"
        elif verdict != "s":
            known = copies.get(path.relative_to(ws).as_posix())
            if known is None or _hash(path, "sha1") != known:
                kept[path] = "may have been changed here"
    return kept


def _sessions(config: CinnaConfig) -> list[dict]:
    if not any_saved_session():
        return []
    sessions = sync_session.query_sessions(config)
    if sessions is None:
        raise CinnaExit(
            EXIT_ERROR, "mutagen_unavailable",
            "The Mutagen daemon did not answer, so nothing was deleted.",
        )
    return sessions


def _tracked(top: Path) -> bool:
    """Whether git tracks something at ``top``: its removal could be committed and
    reach the agent that way. Unknown counts as yes."""
    from cinna.git_versioning import tracked_under

    if top.is_dir():
        return tracked_under(top) != []
    tracked = tracked_under(top.parent)
    return tracked is None or any(PurePosixPath(p).name == top.name for p in tracked)


def free_space(config: CinnaConfig, root: Path) -> dict:
    """Remove ``fetched/`` and local copies of paths that do not sync live.

    A copy goes only if the container has the same file, or once had exactly this
    one (``_why_keep``). The rest is kept and listed.
    """
    ws = workspace_dir(root)
    if not ws.is_dir():
        raise CinnaExit(EXIT_ERROR, "workspace_missing", f"{ws} does not exist.")
    with sync_session.locked(config):
        if has_saved_session(config.agent_id):
            # Brings an older session onto the current scope first.
            sync_session.ensure_session(config, root)
        sessions = _sessions(config)
        fetched = root / FETCHED
        freed, kept = 0, []
        if fetched.is_dir() and not fetched.is_symlink():
            if sync_session.sessions_carrying(config, fetched, _others(config, sessions), lambda _p: False, ws):
                kept.append({"path": FETCHED, "reason": "a sync session covers it"})
            else:
                from cinna.sync_overview import tree_size

                before = tree_size(fetched)
                platform_compat.remove_tree(fetched, ignore_errors=True)
                freed += before - tree_size(fetched)

        scope = sync_scope.load(root)
        candidates: list[Path] = []
        tops = unsynced_tops(root, scope)
        for top in tops:
            rel, is_dir = top.relative_to(ws).as_posix(), top.is_dir()
            carriers = sync_session.sessions_carrying(
                config, top, sessions,
                lambda patterns: sync_scope.Matcher(patterns).ignored(rel, is_dir),  # noqa: B023
                ws,
            )
            if carriers:
                kept.append({"path": rel, "reason": "a sync session still covers it"})
            elif _tracked(top):
                kept.append({"path": rel, "reason": "git tracks files in it"})
            else:
                candidates += _files_below(root, top)
        stats = _snapshot(candidates)
        verdicts = compare_with_container(config, root, candidates) if candidates else {}
        reasons = _why_keep(root, verdicts)
        for path in verdicts:
            if path in reasons:
                kept.append({"path": path.relative_to(ws).as_posix(), "reason": reasons[path]})
                continue
            if _snapshot([path]).get(path) != stats.get(path):
                kept.append({"path": path.relative_to(ws).as_posix(), "reason": "changed meanwhile"})
                continue
            size = path.stat().st_size
            path.unlink()
            freed += size
        for top in tops:
            for base, _dirs, _files in os.walk(top, topdown=False):
                try:
                    os.rmdir(base)
                except OSError:
                    pass  # not empty
        from cinna.sync import ensure_workspace_dirs

        ensure_workspace_dirs(ws)
    return {"freed_bytes": freed, "kept": kept}


def _snapshot(files: list[Path]) -> dict[Path, tuple[int, int]]:
    found = {}
    for path in files:
        try:
            st = path.lstat()
        except OSError:
            continue
        found[path] = (st.st_size, st.st_mtime_ns)
    return found


def _others(config: CinnaConfig, sessions: list[dict]) -> list[dict]:
    """Without this agent's own sessions, which are rooted at ``workspace/``."""
    from cinna.mutagen_names import session_name

    return [s for s in sessions if s.get("name") != session_name(config.agent_id)]


# ── removing the local copy ────────────────────────────────────────────────


def _unsynced(detail: str, files: list[str] | None = None) -> CinnaExit:
    files = files or []
    if files:
        detail += "\n  " + "\n  ".join(files[:20])
        if len(files) > 20:
            detail += f"\n  … and {len(files) - 20} more"
    return CinnaExit(
        EXIT_ERROR, "unsynced_changes", f"The local copy was kept. {detail}",
        extra={"files": files[:20], "file_count": len(files)},
    )


def _require_git_pushed(clone: Path) -> None:
    if not (clone / ".git").exists():
        return
    for args, what in (
        (["log", "--branches", "HEAD", "--not", "--remotes", "--oneline"], "commits that are not pushed"),
        (["stash", "list"], "stashed changes"),
    ):
        result = subprocess.run(
            ["git", "-C", str(clone), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if result.returncode != 0 or result.stdout.strip():
            raise _unsynced(f"Its git folder has {what}.", result.stdout.splitlines())


def require_synced(config: CinnaConfig, root: Path, clone: Path) -> None:
    """Raise ``unsynced_changes`` unless everything local is in the container.

    With a session: flush it. Without one nothing is uploaded; the files are
    compared instead, and any difference counts.
    """
    if sync_state.is_foreground(config.agent_id):
        raise CinnaExit(EXIT_ERROR, "dev_running", "'cinna dev' is open for this agent. Close it first.")
    try:
        _require_git_pushed(clone)
        ws = workspace_dir(root)
        nested = [d for d, dirs, files in os.walk(ws) if ".git" in dirs or ".git" in files]
        if nested:
            raise _unsynced("It contains git repositories, which never sync:", nested)
        live = has_saved_session(config.agent_id) and sync_session._has_session(config)
        if live:
            st = sync_session.sync_now(config, root)
            problems = [
                p
                for side in ("alpha", "beta")
                for kind in ("Scan", "Transition")
                for p in sync_session.problem_paths(st.raw, side, kind)
            ]
            if st.conflict_count:
                raise _unsynced(
                    f"{st.conflict_count} sync conflict(s) remain:",
                    sync_session.extract_conflict_paths(st.raw),
                )
            if problems or st.last_error or st.state != "connected":
                raise _unsynced(st.last_error or "Some files could not be synced:", problems)
        scope = sync_scope.load(root)
        outside = unsynced_files(root, scope)
        verdicts = compare_with_container(config, root, outside) if outside else {}
        bad = list(_why_keep(root, verdicts))
        if not live:
            skip = set(outside)
            rest = [f for f in _files_below(root, ws) if f not in skip] if ws.is_dir() else []
            if rest:
                bad += [f for f, v in compare_with_container(config, root, rest).items() if v != "s"]
        if bad:
            hint = "" if live else " Run 'cinna sync pull' to see what differs."
            raise _unsynced(
                f"These files are not in the container in this version.{hint}",
                sorted(f.relative_to(ws).as_posix() for f in bad),
            )
    except CinnaExit as exc:
        if exc.code == "unsynced_changes":
            raise
        raise _unsynced(f"It could not be synced first: {exc.format_message()}") from exc
    except (click.ClickException, OSError) as exc:
        detail = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
        raise _unsynced(f"It could not be synced first: {detail}") from exc
    except Exception as exc:  # noqa: BLE001 — httpx and friends: unknown means unsynced
        raise _unsynced(f"It could not be synced first: {exc}") from exc


def detach_synced(config: CinnaConfig, root: Path, clone: Path) -> None:
    """``require_synced``, then end the session, with proof that no file changed
    here in between."""
    ws = workspace_dir(root)

    def look() -> dict:
        return _snapshot(_files_below(root, ws)) if ws.is_dir() else {}

    for _ in range(3):
        before = look()
        require_synced(config, root, clone)
        if look() == before:
            break
    else:
        raise _unsynced("Files in it keep changing.")
    if any_saved_session():
        # Paused first: if a file did change, the history is still there.
        sync_session._run_mutagen(
            ["sync", "pause", sync_session.session_name(config.agent_id)], config
        )
    if look() != before:
        raise _unsynced("A file in it changed just now.")
    sync_session.stop(config)
    require_no_session(config, root)


def require_no_session(config: CinnaConfig, root: Path) -> None:
    """Deleting the folder under any session, paused ones included, would empty
    the container. Called after the session was terminated."""
    left = sync_session.sessions_carrying(
        config, workspace_dir(root), _sessions(config), lambda _p: False, workspace_dir(root)
    )
    if left:
        names = ", ".join(s.get("name") or s.get("identifier", "?") for s in left)
        raise CinnaExit(
            EXIT_ERROR, "session_active",
            f"The local copy was kept: a sync session still covers it ({names}).",
        )


def delete_local_copy(root: Path, clone: Path) -> list[str]:
    """Remove the agent's folders. Files of unknown origin beside ``workspace/``
    are kept; their names are returned."""
    for name in ("workspace", FETCHED):
        if not (root / name).is_symlink():
            platform_compat.remove_tree(root / name, ignore_errors=True)
    (root / ".gitignore").unlink(missing_ok=True)
    if (clone / ".git").exists():
        result = subprocess.run(
            ["git", "-C", str(clone), "status", "--porcelain", "-z", "--untracked-files=all",
             "--ignored", "--no-renames"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        changed = [e for e in result.stdout.split("\0") if e and not e.startswith(" D")]
        if result.returncode == 0 and not changed:
            platform_compat.remove_tree(clone, ignore_errors=True)
    for folder in dict.fromkeys((root, clone)):
        try:
            folder.rmdir()
        except OSError:
            pass
    left = {
        p.relative_to(clone).as_posix()
        for folder in (root, clone)
        if folder.is_dir()
        for p in folder.iterdir()
        if p.name != ".git" and p not in (root, *root.parents)
    }
    return sorted(left)
