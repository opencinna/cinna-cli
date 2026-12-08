"""Pause, resume and scope against a real Mutagen, through the real ssh shim.

The daemon, its data directory and HOME are the test's own; see ``fake_core.py``.
"""

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from cinna import config as config_module
from cinna import sync_scope, sync_session, sync_state
from cinna.config import workspace_dir
from cinna.mutagen_names import mutagen_binary
from cinna.sync_session import sync_now

from .fake_core import FakeCore

pytestmark = pytest.mark.skipif(
    shutil.which(mutagen_binary()) is None, reason="mutagen is not installed"
)


class World:
    def __init__(self, core, config, root, remote):
        self.core, self.config, self.root, self.remote = core, config, root, remote
        self.local = workspace_dir(root)

    def sync(self):
        return sync_now(self.config, self.root)

    def sessions(self):
        return sync_session._named_sessions(self.config)

    def wait(self, state, seconds=15):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if sync_session.status(self.config).state == state:
                return
            time.sleep(0.1)
        raise AssertionError(f"not {state}: {sync_session.status(self.config)}")


@pytest.fixture
def world(monkeypatch, sample_config, workspace_root):
    base = Path(tempfile.mkdtemp(prefix="cl", dir="/tmp")).resolve()
    home = base / "h"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MUTAGEN_DATA_DIRECTORY", str(base / "d"))
    # The shim is a process of its own and finds these under HOME.
    monkeypatch.setattr(config_module, "GLOBAL_STATE_DIR", home / ".cinna")
    monkeypatch.setattr(sync_session, "MUTAGEN_SSH_DIR", home / ".cinna" / "mutagen-ssh")
    remote = base / "remote"
    remote.mkdir()
    core = FakeCore(base)
    sample_config.platform_url = core.url
    monkeypatch.setattr(sync_session, "wake", core.wake)
    real_run = sync_session._run_mutagen

    def run(args, config, **kw):
        # The only change to the real commands: where the container's folder is.
        args = [a.replace(":/app/workspace", f":{remote}") for a in args]
        return real_run(args, config, **kw)

    monkeypatch.setattr(sync_session, "_run_mutagen", run)
    try:
        yield World(core, sample_config, workspace_root, remote)
    finally:
        sync_state.clear_foreground(sample_config.agent_id)
        subprocess.run([mutagen_binary(), "daemon", "stop"], capture_output=True)
        core.stop()
        shutil.rmtree(base, ignore_errors=True)


def put(base: Path, name: str, text: str = "x") -> None:
    (base / name).parent.mkdir(parents=True, exist_ok=True)
    (base / name).write_text(text)


def test_syncs_through_the_shim_and_announces_itself(world):
    put(world.local, "main.py")
    world.sync()
    assert (world.remote / "main.py").exists()
    assert world.core.headers[-1]["x-cinna-sync-caps"] == "pause"
    assert world.core.headers[-1]["x-cinna-sync-mode"] == "background"
    assert sync_state.last_sync_at(world.config.agent_id)


@pytest.mark.parametrize("code", [4408, 4409])
def test_the_shim_pauses_and_the_next_command_syncs(world, code):
    put(world.local, "main.py", "old")
    world.sync()
    tunnels = len(world.core.headers)
    world.core.suspended = code == 4409
    world.core.close_tunnels(code)
    world.wait("paused")
    time.sleep(1)
    assert len(world.core.headers) == tunnels  # never reconnected
    put(world.local, "main.py", "new")
    assert world.sync().conflict_count == 0  # the baseline survived
    assert (world.remote / "main.py").read_text() == "new"


def test_a_reconnect_to_a_suspended_environment_pauses(world):
    world.sync()
    wakes = world.core.wakes
    world.core.suspended = True
    world.core.close_tunnels(1000)
    world.wait("paused", 40)
    assert world.core.suspended and world.core.wakes == wakes


def test_a_pause_that_lands_after_the_resume_is_undone(world, monkeypatch):
    world.sync()
    real = sync_session._run_mutagen
    late = []

    def run(args, config, **kw):
        if args[:2] == ["sync", "flush"] and not late:
            late.append(real(["sync", "pause", args[2]], config))
        return real(args, config, **kw)

    monkeypatch.setattr(sync_session, "_run_mutagen", run)
    put(world.local, "a.py")
    world.sync()
    assert late and (world.remote / "a.py").exists()


def test_cinna_dev_takes_the_session_over_as_foreground(world):
    put(world.local, "a.py", "old")
    world.sync()
    before = world.sessions()[0]["identifier"]
    sync_session._run_mutagen(["sync", "pause", before], world.config)
    put(world.local, "a.py", "new")
    sync_session.start(world.config, world.root)
    st = sync_session.flush(world.config)
    assert [s["identifier"] for s in world.sessions()] == [before]
    assert st.conflict_count == 0 and (world.remote / "a.py").read_text() == "new"
    assert world.core.headers[-1]["x-cinna-sync-mode"] == "foreground"


def test_two_commands_at_once_make_one_session(world):
    put(world.local, "a.py")
    script = (
        "from pathlib import Path\n"
        "from cinna import sync_session as s\n"
        "from cinna.config import load_config\n"
        "s.wake = lambda *a, **k: None\n"
        "s.measure_held = lambda *a, **k: []\n"
        "real = s._run_mutagen\n"
        "s._run_mutagen = lambda a, c, **k: real([x.replace(':/app/workspace', ':{remote}') for x in a], c, **k)\n"
        "root = Path({root!r}); s.sync_now(load_config(root), root)\n"
    ).format(remote=world.remote, root=str(world.root))
    from cinna.config import save_config

    save_config(world.config, world.root)
    for expected in ("create", "resume", "re-scope"):
        if expected == "resume":
            sync_session._run_mutagen(["sync", "pause", "--all"], world.config)
        if expected == "re-scope":
            put(world.local, "cinna-agent.json", '{"sync": {"on_request": ["big/"]}}')
        procs = [
            subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.PIPE, text=True)
            for _ in range(3)
        ]
        errors = [p.communicate(timeout=90)[1] for p in procs]
        assert [p.returncode for p in procs] == [0, 0, 0], (expected, errors)
        assert len(world.sessions()) == 1, expected


# ─── scope ─────────────────────────────────────────────────────────────────


def scope(world, **section):
    put(world.local, "cinna-agent.json", json.dumps({"sync": section}))


def tree(base: Path) -> dict[str, str]:
    return {
        p.relative_to(base).as_posix(): p.read_text()
        for p in sorted(base.rglob("*"))
        if p.is_file() and p.name not in ("cinna-agent.json", "root-id")
    }


def test_nested_auto_paths_two_levels_deep(world):
    scope(world, auto=["app-data/memory/", "app-data/a/b/"], on_request=["app-data/a/b/raw/"])
    names = {
        "app-data/memory/m.md": True,
        "app-data/memory/node_modules/n.js": False,
        "app-data/a/b/deep/f.txt": True,
        "app-data/a/b/raw/r.txt": False,
        "app-data/a/x.txt": False,
        "app-data/top.txt": False,
        "app-data/other/o.txt": False,
        "credentials/c.json": False,
        "lib/app-data/code.py": True,
    }
    for name in names:
        put(world.remote, name, "r")
    world.sync()
    assert {n for n in names if (world.local / n).exists()} == {n for n, ok in names.items() if ok}
    # The extract filter and core's `exclude` read the very same list.
    current = sync_scope.load(world.root)
    assert {n for n in names if not current.ignored(n, False)} == {n for n, ok in names.items() if ok}


def test_odd_file_names_survive_the_ignore_flag(world, monkeypatch):
    names = ['a,b.bin', 'q"uote.bin', "br[a]c{k}.bin", "st*r.bin", " lead.bin", "!bang.bin"]
    sync_scope.save_held(world.root, [sync_scope.Held(n, 1, True) for n in names])
    for name in [*names, "a.bin", "stxr.bin"]:
        put(world.remote, name)
    monkeypatch.setattr(sync_session, "_check_sizes", lambda *a: None)
    world.sync()
    assert set(tree(world.local)) == {"a.bin", "stxr.bin"}


def test_widening_deletes_and_overwrites_nothing(world):
    put(world.local, "main.py")
    for name, text in {"same": "s", "differs": "container", "only-remote": "r"}.items():
        put(world.remote, f"app-data/memory/{name}", text)
    for name, text in {"same": "s", "differs": "stale local", "only-local": "l"}.items():
        put(world.local, f"app-data/memory/{name}", text)
    world.sync()
    remote, local = tree(world.remote), tree(world.local)

    scope(world, auto=["app-data/memory/"])
    st = world.sync()
    assert len(world.sessions()) == 1
    assert st.conflict_count == 1
    assert remote.items() <= tree(world.remote).items()
    assert local.items() <= tree(world.local).items()
    assert (world.local / "app-data/memory/only-remote").exists()


def test_widening_onto_a_missing_local_folder_deletes_nothing(world):
    put(world.remote, "app-data/memory/m.md")
    # It did sync once, under 0.8.1.
    sync_session._run_mutagen(
        ["sync", "create", "--name", "cinna-agent123", "--sync-mode=two-way-safe",
         *(f"--ignore={p}" for p in sync_scope.NEVER_SYNC), str(world.local),
         f"cinna@cinna-agent-{world.config.agent_id}:/app/workspace"],
        world.config,
    )
    sync_session._register(world.config, world.root)
    sync_session._run_mutagen(["sync", "resume", "cinna-agent123"], world.config)
    world.sync()  # narrows it
    assert (world.local / "app-data/memory/m.md").exists()
    shutil.rmtree(world.local / "app-data")
    world.sync()
    assert (world.remote / "app-data/memory/m.md").exists()
    scope(world, auto=["app-data/memory/"])
    world.sync()
    assert (world.remote / "app-data/memory/m.md").exists()
    assert (world.local / "app-data/memory/m.md").exists()


def test_narrowing_from_081_keeps_local_runtime_data(world):
    sync_session._register(world.config, world.root)
    put(world.remote, "app-data/storage/d.db")
    put(world.remote, "logs/l.log")
    put(world.local, "main.py")
    created = sync_session._run_mutagen(
        ["sync", "create", "--name", "cinna-agent123", "--sync-mode=two-way-safe",
         *(f"--ignore={p}" for p in sync_scope.NEVER_SYNC), str(world.local),
         f"cinna@cinna-agent-{world.config.agent_id}:/app/workspace"],
        world.config,
    )
    assert created.returncode == 0, created.stderr
    sync_session.flush(world.config)
    assert (world.local / "logs/l.log").exists()
    put(world.local, "main.py", "edited")
    assert world.sync().conflict_count == 0
    assert sync_session.scope_label(world.sessions()[0]) == sync_scope.Scope().digest
    for base in (world.local, world.remote):
        assert set(tree(base)) == {"app-data/storage/d.db", "logs/l.log", "main.py"}
    (world.local / "logs/l.log").unlink()
    world.sync()
    assert (world.remote / "logs/l.log").exists()


def test_a_manifest_that_arrives_by_sync_applies_once_at_the_next_command(world):
    put(world.remote, "files/archive/a.txt")
    put(world.remote, "cinna-agent.json", '{"sync": {"on_request": ["files/archive/"]}}')
    world.sync()
    first = world.sessions()[0]["identifier"]
    world.sync()
    second = world.sessions()[0]["identifier"]
    world.sync()
    assert first != second == world.sessions()[0]["identifier"]
    assert (world.local / "files/archive/a.txt").exists()
    assert (world.remote / "files/archive/a.txt").exists()


def test_an_invalid_section_means_the_defaults(world, capsys):
    scope(world, auto=["app-data/", "../x"])
    put(world.remote, "app-data/d.txt")
    world.sync()
    assert not (world.local / "app-data/d.txt").exists()
    assert "defaults apply" in " ".join(capsys.readouterr().out.split())


# ─── overview and cleanup ──────────────────────────────────────────────────


def test_sessions_never_starts_the_daemon(world):
    from cinna import sync_overview

    world.sync()
    [row] = sync_overview.list_sessions()
    assert (row["kind"], row["state"], row["agent_id"]) == ("cinna", "connected", "agent-123")
    subprocess.run([mutagen_binary(), "daemon", "stop"], check=True, capture_output=True)
    tunnels = len(world.core.headers)
    assert sync_overview.list_sessions() == []
    # A socket left behind by a crash.
    import socket

    sock = sync_overview.data_directory() / "daemon" / "daemon.sock"
    sock.unlink(missing_ok=True)
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(str(sock))
    stale.close()
    assert sync_overview.list_sessions() == []
    time.sleep(1)
    assert len(world.core.headers) == tunnels  # nothing resumed
    sock.unlink(missing_ok=True)


def test_stop_then_the_next_command_resumes(world):
    from cinna import sync_overview

    world.sync()
    identifier = world.sessions()[0]["identifier"]
    assert sync_overview.stop_session(identifier)["state"] == "paused"
    put(world.local, "a.py")
    world.sync()
    assert (world.remote / "a.py").exists()
    assert world.sessions()[0]["identifier"] == identifier


def _compare_locally(world, monkeypatch):
    from cinna import sync_files

    def compare(_config, root, files):
        ws = workspace_dir(root)
        return {
            f: "s" if (r := world.remote / f.relative_to(ws)).is_file() and r.read_bytes() == f.read_bytes() else "m"
            for f in files
        }

    monkeypatch.setattr(sync_files, "compare_with_container", compare)


def test_removing_the_local_copy_leaves_the_container_whole(world, monkeypatch):
    from cinna import sync_files

    _compare_locally(world, monkeypatch)
    put(world.local, "main.py")
    put(world.local, "logs/l")
    put(world.remote, "logs/l")
    put(world.remote, "credentials/c")
    world.sync()
    put(world.local, "late.py")
    before = {**tree(world.remote), "late.py": "x"}
    with sync_session.locked(world.config):
        sync_files.detach_synced(world.config, world.root, world.root)
        shutil.rmtree(world.local)
    time.sleep(2)
    assert tree(world.remote) == before


def test_free_space_under_a_live_session_reaches_nothing(world, monkeypatch):
    from cinna import sync_files

    _compare_locally(world, monkeypatch)
    for base in (world.local, world.remote):
        put(base, "app-data/storage/d.db")
        put(base, "main.py")
    world.sync()
    before = tree(world.remote)
    result = sync_files.free_space(world.config, world.root)
    assert result["freed_bytes"] == 1 and not result["kept"]
    world.sync()
    assert tree(world.remote) == before
    assert set(tree(world.local)) == {"main.py"}


# ─── found by review: each of these lost or hid something ──────────────────


@pytest.mark.parametrize("state", ["paused", "halted"])
@pytest.mark.parametrize("entry", ["ensure", "start", "clone", "free_space"])
def test_a_recreated_workspace_folder_deletes_nothing(world, state, entry, monkeypatch):
    from cinna import sync_files
    from cinna.sync import ensure_workspace_dirs

    _compare_locally(world, monkeypatch)
    for name in ("main.py", "scripts/a.py", ".env"):
        put(world.remote, name)
    world.sync()
    before = tree(world.remote)
    if state == "paused":
        sync_session._run_mutagen(["sync", "pause", "--all"], world.config)
    shutil.rmtree(world.local)
    if state == "halted":
        world.wait("halted-on-root-deletion", 40)
    world.local.mkdir()
    if entry == "clone":
        sync_session.clone_patterns(world.config, world.root, sync_scope.Scope())
    ensure_workspace_dirs(world.local)
    put(world.local, "main.py")
    if entry == "start":
        sync_session.start(world.config, world.root)
        sync_session.flush(world.config)
    if entry == "free_space":
        sync_files.free_space(world.config, world.root)
    world.sync()
    assert before.items() <= tree(world.remote).items()
    assert (world.local / "scripts/a.py").exists()


def test_a_session_on_another_folder_is_an_error(world, tmp_path):
    from cinna.config import save_config

    put(world.local, "main.py", "a")
    world.sync()
    other = tmp_path / "second"
    save_config(world.config, other)
    put(workspace_dir(other), "main.py", "b")
    with pytest.raises(Exception, match="another folder"):
        sync_now(world.config, other)
    from cinna import sync_files

    with pytest.raises(Exception, match="another folder"):
        sync_files.require_synced(world.config, other, other)
    assert len(world.sessions()) == 1 and (world.remote / "main.py").read_text() == "a"


def test_exec_does_not_run_after_a_half_done_replacement(world, monkeypatch):
    put(world.local, "main.py", "old")
    world.sync()
    put(world.local, "main.py", "new")
    scope(world, on_request=["x/"])

    def fail(*_a):
        raise sync_session.click.ClickException("create failed")

    with monkeypatch.context() as m:
        m.setattr(sync_session, "_create_session", fail)
        for _ in range(2):
            with pytest.raises(Exception, match="nothing was run"):
                sync_session.sync_before_run(world.config, world.root)
    sync_session.sync_before_run(world.config, world.root)
    assert (world.remote / "main.py").read_text() == "new"
    assert not sync_state.is_wanted(world.config.agent_id)


def test_exec_stops_when_the_container_cannot_write(world):
    put(world.local, "ro/a.py", "old")
    world.sync()
    (world.remote / "ro").chmod(0o555)
    try:
        put(world.local, "ro/a.py", "new")
        with pytest.raises(Exception, match="could not write ro/a.py"):
            sync_session.sync_before_run(world.config, world.root)
    finally:
        (world.remote / "ro").chmod(0o755)


@pytest.mark.parametrize("suspended", [True, False])
def test_quitting_cinna_dev_keeps_edits_that_wait(world, suspended, monkeypatch):
    put(world.local, "a.py", "old")
    sync_session.start(world.config, world.root)
    sync_session.flush(world.config)

    def tui(*_a):
        if suspended:
            world.core.suspended = True
            world.core.close_tunnels(4409)
            world.wait("paused")
        put(world.local, "a.py", "new")
        return 0

    monkeypatch.setattr("cinna.sync_tui.run_tui", tui)
    sync_session.run_foreground(world.config, world.root)
    assert bool(world.sessions()) is suspended
    if suspended:
        sync_session.sync_before_run(world.config, world.root)
    assert (world.remote / "a.py").read_text() == "new"


def test_a_broken_manifest_keeps_the_running_scope(world, capsys):
    scope(world, on_request=["files/archive/"])
    put(world.local, "files/archive/private")
    world.sync()
    put(world.local, "cinna-agent.json", '{"sync": {"on_req')
    world.sync()
    assert not (world.remote / "files/archive/private").exists()
    assert "keeps its scope" in " ".join(capsys.readouterr().out.split())


def test_a_plain_file_named_credentials_does_not_sync(world):
    put(world.local, "credentials")
    put(world.local, "a.py")
    world.sync()
    assert set(tree(world.remote)) == {"a.py"}
