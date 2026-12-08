"""The ignore list and the migration against a real Mutagen.

Mocked tests let the original bug through: the list sat in a ``mutagen.yml``
Mutagen never read. Two local folders, with a daemon, data directory and HOME of
its own; the developer's daemon is never contacted.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from cinna import sync_session
from cinna.config import workspace_dir
from cinna.mutagen_runtime import mutagen_binary
from cinna.sync_session import session_name

pytestmark = pytest.mark.skipif(
    shutil.which(mutagen_binary()) is None, reason="mutagen is not installed"
)


@pytest.fixture
def remote(monkeypatch, sample_config):
    # Not tmp_path: the daemon's Unix socket path must stay under ~100 characters.
    base = Path(tempfile.mkdtemp(prefix="cm", dir="/tmp"))
    (base / "h").mkdir()
    monkeypatch.setenv("HOME", str(base / "h"))
    monkeypatch.setenv("MUTAGEN_DATA_DIRECTORY", str(base / "d"))
    remote = base / "remote"
    real_run = sync_session._run_mutagen

    def run(args, config, **kw):
        # The only change to the real commands: a local folder for the container.
        args = [str(remote) if a.endswith(":/app/workspace") else a for a in args]
        return real_run(args, config, **kw)

    monkeypatch.setattr(sync_session, "_run_mutagen", run)
    try:
        yield remote
    finally:
        subprocess.run([mutagen_binary(), "daemon", "stop"], capture_output=True)
        shutil.rmtree(base, ignore_errors=True)


def _write(base: Path, *names: str) -> None:
    for name in names:
        (base / name).parent.mkdir(parents=True, exist_ok=True)
        (base / name).write_text(name)


def test_ignored_folders_do_not_sync(remote, sample_config, workspace_root):
    local = workspace_dir(workspace_root)
    ignored = ["credentials/up.json", "web/node_modules/m.js", "a/__pycache__/x.pyc"]
    _write(local, "main.py", "lib/credentials/code.py", ".DS_Store", *ignored)
    _write(remote, "credentials/down.json", "from_remote.py")

    sync_session.ensure_session(sample_config, workspace_root)
    sync_session.flush(sample_config)

    assert (remote / "main.py").exists()
    assert (remote / "lib/credentials/code.py").exists()
    assert (local / "from_remote.py").exists()
    for name in [*ignored, ".DS_Store"]:
        assert not (remote / name).exists(), name
    assert not (local / "credentials/down.json").exists()


@pytest.mark.parametrize("entry", ["ensure_session", "start"])
def test_migration_never_deletes_in_the_container(
    entry, remote, sample_config, workspace_root
):
    local = workspace_dir(workspace_root)
    _write(local, "main.py", "node_modules/m.js")
    _write(remote, "credentials/credentials.json")
    # A session as 0.8.0 created it.
    created = sync_session._run_mutagen(
        ["sync", "create", "--name", session_name(sample_config.agent_id),
         "--sync-mode=two-way-safe", "--ignore-vcs", str(local), str(remote)],
        sample_config,
    )
    assert created.returncode == 0, created.stderr
    sync_session.flush(sample_config)
    assert (local / "credentials/credentials.json").exists()
    _write(local, "unsynced.py")

    getattr(sync_session, entry)(sample_config, workspace_root)
    assert not (local / "credentials").exists()
    sync_session.flush(sample_config)

    sessions = sync_session._named_sessions(sample_config)
    assert len(sessions) == 1 and sync_session.has_never_sync(sessions[0])
    assert (remote / "credentials/credentials.json").exists()
    assert (remote / "node_modules/m.js").exists()
    assert (remote / "unsynced.py").exists()
    assert (local / "node_modules/m.js").exists()


def test_paused_session_is_left_alone(remote, sample_config, workspace_root):
    local = workspace_dir(workspace_root)
    _write(local, "credentials/c.json")
    name = session_name(sample_config.agent_id)
    sync_session._run_mutagen(
        ["sync", "create", "--name", name, str(local), str(remote)], sample_config
    )
    sync_session._run_mutagen(["sync", "pause", name], sample_config)
    with pytest.raises(Exception, match="Nothing was changed"):
        sync_session.start(sample_config, workspace_root)
    assert sync_session.status(sample_config).state == "paused"
    assert (local / "credentials/c.json").exists()


@pytest.mark.parametrize("scoped", [True, False], ids=["with-list", "as-0.8.0"])
def test_session_created_after_the_removal_deletes_nothing(
    scoped, remote, sample_config, workspace_root
):
    """What ``cinna doctor`` relies on: a new session has no history, so a missing
    local ``credentials/`` is not read as a deletion."""
    from cinna import leftover_credentials
    from cinna.config import list_agent_registry, upsert_agent_registry

    local = workspace_dir(workspace_root)
    _write(local, "main.py")
    _write(remote, "credentials/credentials.json")
    name = session_name(sample_config.agent_id)
    old_create = ["sync", "create", "--name", name, "--sync-mode=two-way-safe",
                  "--ignore-vcs", str(local), str(remote)]
    # The folder did sync once, under a session that is gone now.
    sync_session._run_mutagen(old_create, sample_config)
    sync_session.flush(sample_config)
    assert (local / "credentials/credentials.json").exists()
    upsert_agent_registry(sample_config.agent_id, "https://p", "t", workspace_root)
    assert not leftover_credentials.find(list_agent_registry()).removable
    sync_session._run_mutagen(["sync", "pause", name], sample_config)
    assert not leftover_credentials.find(list_agent_registry()).removable
    sync_session._run_mutagen(["sync", "terminate", name], sample_config)

    [item] = leftover_credentials.find(list_agent_registry()).removable
    leftover_credentials.remove(item)
    assert not (local / "credentials").exists()

    if scoped:
        sync_session.ensure_session(sample_config, workspace_root)
    else:
        sync_session._run_mutagen(old_create, sample_config)
    sync_session.flush(sample_config)
    sync_session.flush(sample_config)
    assert (remote / "credentials/credentials.json").exists()
    assert (local / "credentials").exists() is not scoped
