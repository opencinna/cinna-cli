"""Workspace archive helpers for the initial clone.

Continuous sync is handled by Mutagen (see sync_session.py). What remains here
is just the tarball/zip extraction used once, when `cinna setup` seeds the
workspace from `GET /workspace`.
"""

import io
import logging
import tarfile
import zipfile
from pathlib import Path
from typing import Callable

from cinna import console, platform_compat
from cinna.sync_scope import MAX_FILE_SIZE

logger = logging.getLogger("cinna.sync")


# ``TarFile.extract(..., filter=...)`` (PEP 706) only exists on Python 3.12+ and
# the 3.10.12 / 3.11.4 security backports; on older 3.10/3.11 patch releases it
# raises ``TypeError: extract() got an unexpected keyword argument 'filter'``.
# ``tarfile.data_filter`` landed in the same change, so it is an exact probe.
_HAS_EXTRACT_FILTER = hasattr(tarfile, "data_filter")


def ensure_workspace_dirs(workspace: Path) -> None:
    """Ensure required workspace subdirectories exist.

    Mirrors the layout the remote agent environment guarantees so the local
    workspace matches production even when the downloaded tarball is sparse:

    - ``files/``, ``knowledge/`` — bundle-owned folders that always exist on the
      env but may be empty.
    - ``skills/`` — the agent's own skills, one ``<name>/SKILL.md`` folder each.
      Present locally even on an agent that carries none, because it is where a
      new skill is written and where a publish's version write-back lands.
    - ``app-data/storage/``, ``app-data/uploads/``, ``app-data/cache/`` — the
      per-user persistent volume mounted at ``/app/workspace/app-data`` in the
      env. Created locally so script paths resolve immediately and Mutagen has
      a target to sync into.
    """
    for rel in (
        "files",
        "knowledge",
        "skills",
        "app-data/storage",
        "app-data/uploads",
        "app-data/cache",
    ):
        (workspace / rel).mkdir(parents=True, exist_ok=True)


def read_archive_member(archive_bytes: bytes, name: str) -> str | None:
    """One text file from a workspace archive; None when it is not there."""
    try:
        if zipfile.is_zipfile(io.BytesIO(archive_bytes)):
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
                return zf.read(name).decode("utf-8")
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tar:
            member = tar.extractfile(name)
            return member.read().decode("utf-8") if member else None
    except (KeyError, UnicodeError):
        return None


def extract_workspace_tarball(
    archive_bytes: bytes,
    workspace: Path,
    only_files: set[str] | None = None,
    skip: Callable[[str, bool], bool] | None = None,
) -> list[str]:
    """Extract workspace archive to the workspace directory.

    Supports tar (gz/bz2/xz/plain) and zip formats — auto-detected from content.
    Returns list of extracted file paths.
    Validates: no path traversal, no symlinks, max file size.

    If only_files is provided, only extracts files whose relative path is in the set.
    ``skip(relative_path, is_dir)`` leaves out every entry it returns True for.
    """
    workspace.mkdir(parents=True, exist_ok=True)

    if zipfile.is_zipfile(io.BytesIO(archive_bytes)):
        logger.debug("Detected zip archive (%d bytes)", len(archive_bytes))
        return _extract_zip(archive_bytes, workspace, only_files, skip)
    else:
        logger.debug("Detected tar archive (%d bytes)", len(archive_bytes))
        return _extract_tar(archive_bytes, workspace, only_files, skip)


def _extract_tar(
    archive_bytes: bytes,
    workspace: Path,
    only_files: set[str] | None = None,
    skip: Callable[[str, bool], bool] | None = None,
) -> list[str]:
    """Extract a tar archive (any compression) to workspace."""
    extracted = []
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tar:
        for member in tar.getmembers():
            if platform_compat.leaves_folder(member.name):
                console.warn(f"Skipping unsafe path: {member.name}")
                continue
            if skip is not None and skip(member.name, member.isdir()):
                continue
            if not platform_compat.storable(member.name):
                console.warn(f"Skipping a name that Windows cannot store: {member.name!r}")
                continue
            if member.issym() or member.islnk():
                console.warn(f"Skipping symlink: {member.name}")
                continue
            if not (member.isfile() or member.isdir()):
                # Devices / fifos: the "data" filter rejects these outright, so
                # skip them explicitly and keep the fallback path equivalent.
                console.warn(f"Skipping special file: {member.name}")
                continue
            if member.size > MAX_FILE_SIZE:
                console.warn(f"Skipping large file: {member.name}")
                continue
            if only_files is not None and member.name not in only_files:
                continue

            if _HAS_EXTRACT_FILTER:
                tar.extract(member, path=workspace, filter="data")
            else:
                # Pre-backport interpreter: extract unfiltered, but only after
                # the checks above have already covered what "data" guards
                # against (traversal, links, special files). Strip setuid /
                # setgid / sticky bits the filter would have cleared.
                member.mode &= 0o777
                tar.extract(member, path=workspace)
            extracted.append(member.name)
    return extracted


def _extract_zip(
    archive_bytes: bytes,
    workspace: Path,
    only_files: set[str] | None = None,
    skip: Callable[[str, bool], bool] | None = None,
) -> list[str]:
    """Extract a zip archive to workspace."""
    extracted = []
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        for info in zf.infolist():
            if platform_compat.leaves_folder(info.filename):
                console.warn(f"Skipping unsafe path: {info.filename}")
                continue
            if skip is not None and skip(info.filename, info.is_dir()):
                continue
            if not platform_compat.storable(info.filename):
                console.warn(f"Skipping a name that Windows cannot store: {info.filename!r}")
                continue
            if info.file_size > MAX_FILE_SIZE:
                console.warn(f"Skipping large file: {info.filename}")
                continue
            if info.is_dir():
                continue
            if only_files is not None and info.filename not in only_files:
                continue

            target = workspace / info.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                dst.write(src.read())
            extracted.append(info.filename)
    return extracted
