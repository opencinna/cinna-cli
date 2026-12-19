"""Local ``workspace/credentials/`` copies left from before the sync ignore list.

Up to cinna-cli 0.8.0 the folder synced. It no longer does, so the local copy
only goes stale; ``cinna doctor`` offers to remove it. The one thing that must
never happen is the removal reaching the agent's container, so a folder is
offered only while nothing connects it to one: no Mutagen session that could
carry the deletion, now or when it is resumed, and no git tracking.
"""

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import click

from cinna import sync_session
from cinna.platform_compat import remove_tree
from cinna.config import CONFIG_DIR, CONFIG_FILE, CinnaConfig, load_config, workspace_dir
from cinna.errors import MutagenNotFoundError

logger = logging.getLogger("cinna.doctor")


@dataclass
class Leftover:
    label: str
    config: CinnaConfig
    root: Path
    files: list[str]
    fingerprint: str

    @property
    def folder(self) -> Path:
        return workspace_dir(self.root) / "credentials"


@dataclass
class Leftovers:
    removable: list[Leftover] = field(default_factory=list)
    kept: list[tuple[Path, str]] = field(default_factory=list)  # folder, why


def _cloud_workspace(entry: dict) -> tuple[CinnaConfig, Path] | None:
    """The entry's config and root when it is a cloud agent's workspace.

    A Local Agent Kit folder is refused: its ``credentials/`` holds the user's own
    values, with no copy anywhere else.
    """
    if not entry.get("workspace_path"):
        return None
    root = Path(entry["workspace_path"])
    if not (root / CONFIG_DIR / CONFIG_FILE).is_file():
        return None
    ws = workspace_dir(root)
    if (root / "cinna-agent.json").exists() or any(
        (d / ".cinna-kit").exists() for d in (root, ws)
    ):
        return None
    try:
        config = load_config(root)
    except Exception as exc:  # noqa: BLE001 — unreadable config: not provably ours
        logger.debug("skipping %s: %s", root, exc)
        return None
    if not config.agent_id or config.agent_id != entry["agent_id"]:
        return None
    if (ws / "credentials").resolve() != root.resolve() / "workspace" / "credentials":
        return None  # workspace/ or credentials/ is a symlink
    return config, root


def _why_keep(config: CinnaConfig, folder: Path) -> str | None:
    """Why removing ``folder`` could reach the agent, or None when it cannot."""
    from cinna.git_versioning import tracked_under

    tracked = tracked_under(folder)
    if tracked is None:
        return "could not check whether git tracks files in it"
    if tracked:
        return "git tracks files in it: " + ", ".join(tracked)
    try:
        sessions = sync_session.query_sessions(config)
    except MutagenNotFoundError:
        return "Mutagen was not found, so its sync sessions are unknown"
    if sessions is None:
        return "the Mutagen daemon did not answer, so its sync sessions are unknown"
    carriers = sync_session.sessions_carrying_credentials(config, folder, sessions)
    if carriers:
        names = ", ".join(s.get("name") or s.get("identifier", "?") for s in carriers)
        return f"a sync session could carry the removal to the container: {names}"
    return None


def find(entries: list[dict]) -> Leftovers:
    """Every registered cloud workspace that still has a local ``credentials/``."""
    result = Leftovers()
    seen: set[Path] = set()
    for entry in entries:
        workspace = _cloud_workspace(entry)
        if workspace is None:
            continue
        config, root = workspace
        fingerprint = sync_session.credentials_fingerprint(root)
        if fingerprint is None or root.resolve() in seen:
            continue
        seen.add(root.resolve())
        folder = workspace_dir(root) / "credentials"
        reason = _why_keep(config, folder)
        if reason:
            result.kept.append((folder, reason))
            continue
        files = sorted(
            str(p.relative_to(folder))
            for p in folder.rglob("*")
            if p.is_symlink() or not p.is_dir()
        )
        result.removable.append(
            Leftover(config.agent_name, config, root, files, fingerprint)
        )
    return result


def remove(item: Leftover) -> None:
    """Delete the folder, or raise with it still in place.

    Another process may create a session meanwhile. So: check, move the folder
    out of ``workspace/`` in one step, check again, and only then delete. A
    session created after the move never saw the folder and has nothing to
    delete.
    """
    aside = sync_session.session_log_dir(item.root) / f"credentials-removed-{time.time_ns()}"
    aside.parent.mkdir(parents=True, exist_ok=True)
    if sync_session.credentials_fingerprint(item.root) != item.fingerprint:
        raise click.ClickException("kept: it changed since it was listed")
    reason = _why_keep(item.config, item.folder)
    if reason:
        raise click.ClickException(f"kept: {reason}")
    try:
        os.rename(item.folder, aside)  # never shutil.move: it copies across disks
    except OSError as exc:
        raise click.ClickException(f"kept: could not move it aside ({exc})") from exc

    try:
        sessions = sync_session.query_sessions(item.config)
        safe = sessions is not None and not sync_session.sessions_carrying_credentials(
            item.config, item.folder, sessions
        )
    except BaseException:
        _put_back(aside, item.folder)
        raise
    if not safe:
        _put_back(aside, item.folder)
        raise click.ClickException(
            "kept: a sync session that could carry the removal appeared meanwhile"
        )
    try:
        remove_tree(aside)
    except OSError as exc:
        raise click.ClickException(
            f"moved to {aside}, but not fully deleted ({exc}). Delete it by hand."
        ) from exc


def _put_back(aside: Path, folder: Path) -> None:
    try:
        os.rename(aside, folder)
    except OSError as exc:
        # The new session already brought the container's copy down.
        raise click.ClickException(
            f"a new sync session already recreated {folder}; the previous copy is "
            f"in {aside}"
        ) from exc
