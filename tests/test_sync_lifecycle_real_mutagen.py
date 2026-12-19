"""Pause, resume and scope against a real Mutagen, through the real ssh shim.

The daemon, its data directory and HOME are the test's own; see ``fake_core.py``.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from cinna import config as config_module
from cinna import platform_compat, sync_overview, sync_scope, sync_session, sync_state
from cinna.config import save_config, workspace_dir
from cinna.main import cli
from cinna.mutagen_names import mutagen_binary, session_name
from cinna.sync_session import sync_now

from .conftest import needs_symlinks
from .fake_core import HOME_ENV, FakeCore, short_tmp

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
    base = short_tmp("cl")
    home = base / "h"
    home.mkdir()
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.setenv("MUTAGEN_DATA_DIRECTORY", str(base / "d"))
    # The shim is a process of its own and finds these under HOME.
    monkeypatch.setattr(config_module, "GLOBAL_STATE_DIR", home / ".cinna")
    monkeypatch.setattr(sync_session, "MUTAGEN_SSH_DIR", home / ".cinna" / "mutagen-ssh")
    remote = base / "remote"
    remote.mkdir()
    core = FakeCore(base)
    sample_config.platform_url = core.url
    save_config(sample_config, workspace_root)  # the URL comes from the folder's config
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
        "s.check_unstorable = lambda *a, **k: None\n"
        "real = s._run_mutagen\n"
        "s._run_mutagen = lambda a, c, **k: real([x.replace(':/app/workspace', ':' + {remote!r}) for x in a], c, **k)\n"
        "root = Path({root!r}); s.sync_now(load_config(root), root)\n"
    ).format(remote=str(world.remote), root=str(world.root))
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


@pytest.mark.skipif(os.name == "nt", reason="the fake container is NTFS")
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
    if os.name == "nt":  # a file that holds the name of the daemon's pipe
        sock.write_text(r"\\.\pipe\mutagen-ipc-gone")
    else:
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


def test_disconnect_all_keeps_a_folder_whose_sync_cannot_be_stopped(world, monkeypatch):
    root = world.root / "agents" / "one"  # it deletes every workspace beside this one
    save_config(world.config, root)
    local = workspace_dir(root)
    put(local, "main.py")
    put(local, "scripts/a.py")
    sync_now(world.config, root)
    files = tree(world.remote)
    assert "main.py" in files
    monkeypatch.chdir(root.parent)
    real = sync_session._run_mutagen

    def refuse(args, config, **kw):
        if args[:2] == ["sync", "terminate"]:
            return subprocess.CompletedProcess(args, 1, "", "Error: refused")
        return real(args, config, **kw)

    def disconnect_all():
        result = CliRunner().invoke(cli, ["disconnect-all"], input="y\n")
        time.sleep(3)  # for a deletion to travel
        return result

    monkeypatch.setattr(sync_session, "_run_mutagen", refuse)
    result = disconnect_all()
    assert tree(world.remote) == files and tree(local) == files
    assert result.exit_code == 1 and "cleaned up" not in result.output
    assert len(world.sessions()) == 1 and (root / ".cinna" / "config.json").exists()

    monkeypatch.setattr(sync_session, "_run_mutagen", real)
    result = disconnect_all()
    assert result.exit_code == 0 and not root.exists()
    assert tree(world.remote) == files and not world.sessions()


def test_disconnect_all_keeps_both_agents_of_a_folder_when_one_stop_fails(world, monkeypatch):
    agents = world.root / "agents"
    names = ("one", "two")
    remotes = {name: world.remote / name for name in names}
    real = sync_session._run_mutagen
    refuse = set()

    def run(args, config, **kw):
        if args[:2] == ["sync", "terminate"] and refuse & set(args):
            return subprocess.CompletedProcess(args, 1, "", "Error: refused")
        # ``world`` gives every agent one folder; here each has its own.
        args = [
            a.replace(":/app/workspace", f":{remotes[config.agent_name]}")
            if config.agent_name in remotes else a
            for a in args
        ]
        return real(args, config, **kw)

    monkeypatch.setattr(sync_session, "_run_mutagen", run)
    for name in names:
        config = replace(world.config, agent_id=f"{name}-1234567", agent_name=name)
        remotes[name].mkdir()
        save_config(config, agents / name)
        put(workspace_dir(agents / name), "main.py", name)
        put(workspace_dir(agents / name), "scripts/a.py", name)
        sync_now(config, agents / name)
    before = {name: tree(remotes[name]) for name in names}
    assert all(files["main.py"] == name for name, files in before.items())
    monkeypatch.chdir(world.root)

    refuse.add(session_name("two-1234567"))
    for code in (1, 0):
        result = CliRunner().invoke(cli, ["disconnect-all"], input="y\n")
        time.sleep(3)  # for a deletion to travel
        assert result.exit_code == code, result.output
        assert {name: tree(remotes[name]) for name in names} == before
        if code:
            assert all(tree(workspace_dir(agents / name)) == before[name] for name in names)
            assert all((agents / name / ".cinna" / "config.json").exists() for name in names)
        refuse.clear()
    assert not agents.exists()


def test_the_daemon_does_not_hold_the_folder_it_was_started_from(world, monkeypatch):
    root = world.root / "agents" / "one"
    save_config(world.config, root)
    put(workspace_dir(root), "main.py")
    assert not sync_overview._daemon_socket_exists()
    monkeypatch.chdir(root)
    result = CliRunner().invoke(cli, ["sync", "push"])
    assert result.exit_code == 0, result.output
    assert (world.remote / "main.py").exists()

    monkeypatch.chdir(root.parent)
    result = CliRunner().invoke(cli, ["disconnect-all"], input="y\n")
    assert result.exit_code == 0 and not root.exists(), result.output
    assert (world.remote / "main.py").exists()
    running = sync_overview._mutagen(["sync", "list"], timeout=10)  # never starts one
    assert running.returncode == 0, running.stderr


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


@pytest.mark.skipif(os.name == "nt", reason="the fake container has no POSIX modes")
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


# ─── sessions from 0.8.0 and older ─────────────────────────────────────────


def old_session(world):
    """As 0.8.0 created it, connected through the current shim."""
    sync_session._register(world.config, world.root)
    sync_session._run_mutagen(
        ["sync", "create", "--name", "cinna-agent123", "--sync-mode=two-way-safe", "--ignore-vcs",
         str(world.local), f"cinna@cinna-agent-{world.config.agent_id}:/app/workspace"],
        world.config,
    )
    sync_session._run_mutagen(["sync", "flush", "cinna-agent123"], world.config)
    # The daemon reconnects, as it does after an update or a reboot.
    sync_session._run_mutagen(["sync", "pause", "cinna-agent123"], world.config)
    sync_session._run_mutagen(["sync", "resume", "cinna-agent123"], world.config)
    world.wait("connected")


@pytest.mark.parametrize("code", [4408, 4409])
def test_an_old_session_is_never_paused_by_the_shim(world, code):
    put(world.remote, "credentials/c.json")
    old_session(world)
    assert "x-cinna-sync-caps" not in world.core.headers[-1]
    world.core.close_tunnels(code)
    time.sleep(3)
    assert sync_session.status(world.config).state == "connected"


@pytest.mark.parametrize("entry", ["push", "dev", "exec", "doctor"])
def test_a_paused_old_session_migrates_with_its_pending_edits(world, entry):
    from cinna import doctor, sync_overview
    from cinna.config import save_config

    save_config(world.config, world.root)
    put(world.remote, "credentials/é/c.json")
    put(world.local, "a.py", "old")
    put(world.local, "gone.py")
    old_session(world)
    sync_overview.stop_session(world.sessions()[0]["identifier"])
    put(world.local, "a.py", "new")
    (world.local / "gone.py").unlink()
    if entry == "push":
        world.sync()
    elif entry == "dev":
        sync_session.start(world.config, world.root)
    elif entry == "exec":
        sync_session.sync_before_run(world.config, world.root)
    else:
        [finding] = [f for f in doctor.diagnose() if f.session]
        finding.apply()
    assert sync_session.flush(world.config).conflict_count == 0
    assert tree(world.remote) == {"a.py": "new", "credentials/é/c.json": "x"}
    assert sync_session.has_never_sync(world.sessions()[0])
    assert not (world.local / "credentials").exists()


@pytest.mark.parametrize(
    "change",
    ["folder", "file", "case", pytest.param("link", marks=needs_symlinks), "recreated"],
)
def test_a_local_deletion_of_credentials_is_not_carried_over(world, change, tmp_path):
    put(world.remote, "credentials/c.json")
    put(world.remote, "credentials/d.json")
    put(world.local, "a.py")
    old_session(world)
    sync_session._run_mutagen(["sync", "pause", "cinna-agent123"], world.config)
    folder = world.local / "credentials"
    if change == "folder":
        shutil.rmtree(folder)
    elif change == "file":
        (folder / "c.json").unlink()
    elif change == "case":
        folder.rename(world.local / "tmp")
        (world.local / "tmp").rename(world.local / "Credentials")
    elif change == "link":
        folder.rename(tmp_path / "elsewhere")
        folder.symlink_to(tmp_path / "elsewhere")
    else:
        shutil.rmtree(world.local)
        world.local.mkdir()
        put(world.local, "new.py")
    before = tree(world.remote)
    for command in (
        lambda: world.sync(),
        lambda: sync_session.start(world.config, world.root),
        lambda: sync_session.flush(world.config, workspace_root=world.root),
    ):
        with pytest.raises(Exception, match="(?s)not resumed.*(credentials|replaced).*Nothing was changed"):
            command()
    assert sync_session.reconnect(world.config).state == "paused"
    assert tree(world.remote) == before


def test_a_081_session_on_a_recreated_folder_starts_over(world):
    """It has no ``cinna-root`` label yet."""
    if not hasattr(world.local.stat(), "st_birthtime"):
        pytest.skip("no creation dates here")
    sync_session._register(world.config, world.root)
    put(world.remote, "scripts/a.py")
    sync_session._run_mutagen(
        ["sync", "create", "--name", "cinna-agent123", "--sync-mode=two-way-safe",
         *(f"--ignore={p}" for p in sync_scope.NEVER_SYNC), str(world.local),
         f"cinna@cinna-agent-{world.config.agent_id}:/app/workspace"],
        world.config,
    )
    sync_session.flush(world.config)
    sync_session._run_mutagen(["sync", "pause", "cinna-agent123"], world.config)
    time.sleep(6)
    shutil.rmtree(world.local)
    put(world.local, "new.py")
    world.sync()
    assert set(tree(world.remote)) == {"scripts/a.py", "new.py"} == set(tree(world.local))


# ─── a killed cinna dev ────────────────────────────────────────────────────


@pytest.fixture
def quick_check(world):
    """The real shim, checking every second instead of every 30. Python imports
    ``sitecustomize`` when it starts, also in the shim of the daemon started after this."""
    folder = world.root / "quick"
    folder.mkdir()
    (folder / "sitecustomize.py").write_text(
        "from cinna import sync_ssh_shim\nsync_ssh_shim.DEV_CHECK_SECONDS = 1.0\n"
    )
    with pytest.MonkeyPatch.context() as m:
        m.setenv("PYTHONPATH", str(folder))
        yield


def modes(world):
    return [h["x-cinna-sync-mode"] for h in world.core.headers]


def test_a_killed_cinna_dev_reconnects_as_background(world, quick_check):
    put(world.local, "a.py")
    sync_session.start(world.config, world.root)
    sync_session.flush(world.config)
    sync_state.clear_foreground(world.config.agent_id)
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; from cinna import sync_state as s; "
         f"s.mark_foreground({world.config.agent_id!r}); print(1, flush=True); time.sleep(99)"],
        stdout=subprocess.PIPE,
    )
    holder.stdout.readline()
    tunnels = len(modes(world))
    time.sleep(4)
    assert len(modes(world)) == tunnels and modes(world)[-1] == "foreground"
    holder.kill()
    holder.wait()
    with sync_session.locked(world.config):  # a command is at work
        time.sleep(4)
        assert len(modes(world)) == tunnels
    deadline = time.time() + 40
    while modes(world)[-1] != "background" and time.time() < deadline:
        time.sleep(0.2)
    assert modes(world)[tunnels:] == ["background"]
    world.wait("connected")
    put(world.local, "a.py", "new")
    assert world.sync().conflict_count == 0
    assert (world.remote / "a.py").read_text() == "new"


def test_a_transfer_is_not_cut_after_a_killed_cinna_dev(world, quick_check):
    sync_session.start(world.config, world.root)
    sync_session.flush(world.config)
    tunnels = len(modes(world))
    sync_state.clear_foreground(world.config.agent_id)
    until = time.time() + 5
    n = 0
    while time.time() < until:
        n += 1
        put(world.local, "a.py", str(n))
        time.sleep(0.2)
    assert len(modes(world)) == tunnels


def test_a_normal_quit_never_reconnects(world, quick_check, monkeypatch):
    put(world.local, "a.py")
    sync_session.start(world.config, world.root)
    sync_session.flush(world.config)
    tunnels = len(modes(world))
    real = sync_session._finish_foreground

    def slow(config):
        time.sleep(4)
        real(config)

    monkeypatch.setattr(sync_session, "_finish_foreground", slow)
    monkeypatch.setattr("cinna.sync_tui.run_tui", lambda *_a: 0)
    sync_session.run_foreground(world.config, world.root)
    assert len(modes(world)) == tunnels and not world.sessions()


# ─── old copies and local edits ────────────────────────────────────────────


def test_free_space_tells_an_old_copy_from_a_local_edit(world, monkeypatch):
    from cinna import sync_files

    def compare(_config, root, files):
        ws = workspace_dir(root)
        return {
            f: "m" if not (r := world.remote / f.relative_to(ws)).is_file()
            else "s" if r.read_bytes() == f.read_bytes() else "n"  # newer in the container
            for f in files
        }

    monkeypatch.setattr(sync_files, "compare_with_container", compare)
    sync_session._register(world.config, world.root)
    for name in ("logs/old.log", "logs/edited.log", "logs/rotated.log"):
        put(world.remote, name, "1")
    sync_session._run_mutagen(
        ["sync", "create", "--name", "cinna-agent123", "--sync-mode=two-way-safe",
         *(f"--ignore={p}" for p in sync_scope.NEVER_SYNC), str(world.local),
         f"cinna@cinna-agent-{world.config.agent_id}:/app/workspace"],
        world.config,
    )
    sync_session.flush(world.config)
    world.sync()  # logs/ leaves live sync
    put(world.local, "logs/edited.log", "1 my note")
    put(world.local, "logs/never-synced.log", "mine")
    (world.remote / "logs/rotated.log").unlink()
    for name in ("old", "edited", "never-synced"):
        put(world.remote, f"logs/{name}.log", "1 and the agent kept writing")
    result = sync_files.free_space(world.config, world.root)
    assert result["freed_bytes"] == 1
    assert {k["path"]: k["reason"] for k in result["kept"]} == {
        "logs/edited.log": "may have been changed here",
        "logs/never-synced.log": "may have been changed here",
        "logs/rotated.log": "only here",
    }
    assert not (world.local / "logs/old.log").exists()


@pytest.mark.parametrize("version", ["0.8.0", "0.8.1"])
def test_a_paused_older_session_does_not_carry_a_cleanup_of_runtime_data(world, version):
    put(world.remote, "app-data/db.sqlite")
    put(world.remote, "scripts/a.py")
    sync_session._register(world.config, world.root)
    ignores = [] if version == "0.8.0" else [f"--ignore={p}" for p in sync_scope.NEVER_SYNC]
    sync_session._run_mutagen(
        ["sync", "create", "--name", "cinna-agent123", "--sync-mode=two-way-safe", "--ignore-vcs",
         *ignores, str(world.local), f"cinna@cinna-agent-{world.config.agent_id}:/app/workspace"],
        world.config,
    )
    sync_session.flush(world.config)
    sync_session._run_mutagen(["sync", "pause", "cinna-agent123"], world.config)
    shutil.rmtree(world.local / "app-data")
    with pytest.raises(Exception, match="(?s)app-data.*Nothing was changed"):
        world.sync()
    assert (world.remote / "app-data/db.sqlite").exists()
    put(world.local, "app-data/db.sqlite")  # put back
    (world.local / "scripts/a.py").unlink()  # a deletion that still syncs
    world.sync()
    assert (world.remote / "app-data/db.sqlite").exists()
    assert not (world.remote / "scripts/a.py").exists()


def test_a_recreated_folder_under_an_unlabelled_session_without_dates(world, monkeypatch):
    """As on Linux, which has no creation dates."""
    monkeypatch.setattr(sync_session, "_newer_than_session", lambda _s: None)
    for name in ("scripts/a.py", "scripts/b.py", "c.py"):
        put(world.remote, name)
    sync_session._register(world.config, world.root)
    sync_session._run_mutagen(
        ["sync", "create", "--name", "cinna-agent123", "--sync-mode=two-way-safe", "--ignore-vcs",
         *(f"--ignore={p}" for p in sync_scope.NEVER_SYNC), str(world.local),
         f"cinna@cinna-agent-{world.config.agent_id}:/app/workspace"],
        world.config,
    )
    sync_session.flush(world.config)
    sync_session._run_mutagen(["sync", "pause", "cinna-agent123"], world.config)
    shutil.rmtree(world.local)
    put(world.local, "new.py")
    with pytest.raises(Exception, match="most of its files are missing"):
        world.sync()
    assert {"scripts/a.py", "scripts/b.py", "c.py"} <= set(tree(world.remote))


def test_no_resume_when_the_daemon_does_not_list(world, monkeypatch):
    put(world.remote, "credentials/c.json")
    old_session(world)
    sync_session._run_mutagen(["sync", "pause", "cinna-agent123"], world.config)
    shutil.rmtree(world.local / "credentials")
    monkeypatch.setattr(sync_session, "query_sessions", lambda _c: None)
    with pytest.raises(Exception, match="did not answer"):
        sync_session._resume(world.config)
    assert sync_session.reconnect(world.config).state == "paused"
    assert (world.remote / "credentials/c.json").exists()


def test_doctor_ends_a_paused_old_session_that_cannot_be_replaced(world, monkeypatch):
    from cinna import doctor
    from cinna.config import save_config

    save_config(world.config, world.root)
    put(world.remote, "a.py")
    old_session(world)
    sync_session._run_mutagen(["sync", "pause", "cinna-agent123"], world.config)
    monkeypatch.setattr(sync_session, "_settle", lambda *_a: (_ for _ in ()).throw(
        sync_session.click.ClickException("flush failed")))
    with pytest.raises(Exception, match="flush failed"):
        world.sync()
    assert sync_session.status(world.config).state == "paused"
    [finding] = [f for f in doctor.diagnose() if f.session]
    assert "ended" in finding.apply()
    assert not world.sessions() and (world.remote / "a.py").exists()


def _create_duplicate_pair(world, newer_scoped=True):
    """An unsafe paused 0.8.0 session, and a newer one of the same name next to it."""
    put(world.remote, "credentials/c.json")
    put(world.remote, "a.py")
    old_session(world)
    sync_session._run_mutagen(["sync", "pause", "cinna-agent123"], world.config)
    (world.local / "credentials/c.json").unlink()
    sync_session._run_mutagen(
        ["sync", "create", "--name", "cinna-agent123", "--sync-mode=two-way-safe", "--ignore-vcs",
         *(f"--ignore={p}" for p in sync_scope.NEVER_SYNC if newer_scoped), "--paused",
         str(world.local), f"cinna@cinna-agent-{world.config.agent_id}:/app/workspace"],
        world.config,
    )
    assert len(world.sessions()) == 2


def test_doctor_ends_the_unsafe_one_of_two_paused_sessions_with_one_name(world):
    from cinna import doctor
    from cinna.config import save_config

    save_config(world.config, world.root)
    _create_duplicate_pair(world)
    unsafe, newer = (
        sorted(world.sessions(), key=lambda s: s["creationTime"])
    )
    with pytest.raises(Exception, match=f"(?s){unsafe['identifier']}.*cinna doctor"):
        world.sync()
    findings = [f for f in doctor.diagnose() if f.session]
    assert [f.session for f in findings] == [unsafe["identifier"]]
    findings[0].apply()
    assert [s["identifier"] for s in world.sessions()] == [newer["identifier"]]
    assert (world.remote / "credentials/c.json").exists()
    world.sync()
    assert (world.remote / "credentials/c.json").exists()


def test_doctor_does_not_replace_a_session_next_to_an_unsafe_one(world):
    from cinna import doctor
    from cinna.config import save_config

    save_config(world.config, world.root)
    _create_duplicate_pair(world, newer_scoped=False)
    unsafe = min(world.sessions(), key=lambda s: s["creationTime"])
    by_category = {f.category: f for f in doctor.diagnose() if f.session}
    assert by_category["dead_remote"].session == unsafe["identifier"]
    assert by_category["unscoped_session"].session != unsafe["identifier"]
    # Declined or out of order: the replacement must not resume the unsafe one.
    assert "end it first" in by_category["unscoped_session"].apply()
    assert (world.remote / "credentials/c.json").exists()
    by_category["dead_remote"].apply()
    [f] = [f for f in doctor.diagnose() if f.session]
    f.apply()
    assert (world.remote / "credentials/c.json").exists()


# ─── what this computer cannot hold ────────────────────────────────────────


def exact(path) -> str:
    r"""``path`` with ``\\?\`` in front, so that Windows keeps a dot or space at the end."""
    return ("\\\\?\\" if platform_compat.WINDOWS else "") + str(path)


def names(base: Path) -> set[str]:
    return {e.name for e in os.scandir(exact(base))} - {".cinna"}


def test_names_windows_would_change_stay_in_the_container(world, monkeypatch):
    monkeypatch.setattr(platform_compat, "CHANGED_NAMES", ("*.", "* "))
    sep = os.sep

    def make(*found):
        for name in found:
            with open(exact(world.remote) + sep + name, "w") as fh:
                fh.write("r")

    make("early.", "ok.txt")
    world.sync()
    (world.remote / "sub").mkdir()
    os.mkdir(exact(world.remote) + sep + "folder.")
    later = ["late.", "space ", "dots..", f"folder.{sep}in.txt", f"sub{sep}deep."]
    make(*later, f"sub{sep}n.txt")
    world.sync()
    world.sync()
    remote = {"early.", "ok.txt", "late.", "space ", "dots..", "folder.", "sub"}
    assert names(world.remote) == remote
    assert names(world.remote / "sub") == {"deep.", "n.txt"}
    assert names(world.local) == {"ok.txt", "sub"}
    # Deleting the folder here must not take the file in it along.
    shutil.rmtree(world.local / "sub")
    world.sync()
    assert names(world.remote) == remote and "deep." in names(world.remote / "sub")
    if platform_compat.WINDOWS:  # rmtree cannot remove these names
        subprocess.run(["cmd", "/c", "rd", "/s", "/q", exact(world.remote)], check=True)


@needs_symlinks
def test_symlinks_stay_in_the_container_when_they_cannot_be_created(world, monkeypatch):
    monkeypatch.setattr(platform_compat, "symlinks_allowed", lambda: False)
    put(world.remote, "v1/a.txt", "a")
    put(world.remote, "b.txt", "b")
    (world.remote / "early").symlink_to("v1")
    world.sync()
    (world.remote / "late").symlink_to("b.txt")
    world.sync()
    assert names(world.local) == {"v1", "b.txt"}
    cycles = world.sessions()[0]["successfulCycles"]
    time.sleep(3)
    assert world.sessions()[0]["successfulCycles"] - cycles <= 2
    # A file that becomes a link there, and a local file where the container has a link.
    (world.remote / "b.txt").unlink()
    (world.remote / "b.txt").symlink_to("v1/a.txt")
    put(world.local, "early", "local")
    world.sync()
    put(world.local, "v1/a.txt", "edited")
    world.sync()
    for link, target in (("early", "v1"), ("late", "b.txt"), ("b.txt", "v1/a.txt")):
        assert os.readlink(world.remote / link) == target
    assert (world.remote / "v1/a.txt").read_text() == "edited"


def test_a_changed_symlink_right_replaces_the_session(world, monkeypatch):
    world.sync()
    before = world.sessions()[0]["identifier"]
    allowed = platform_compat.symlinks_allowed()
    monkeypatch.setattr(platform_compat, "symlinks_allowed", lambda: not allowed)
    world.sync()
    after = world.sessions()
    assert len(after) == 1 and after[0]["identifier"] != before
    world.sync()
    assert world.sessions()[0]["identifier"] == after[0]["identifier"]


@pytest.mark.skipif(not platform_compat.WINDOWS, reason="only Windows locks an open file")
def test_a_file_held_open_here_is_reported(world):
    import ctypes

    from cinna.sync_session import describe_problem, problems

    put(world.local, "doc.txt", "old")
    world.sync()
    create = ctypes.windll.kernel32.CreateFileW
    create.restype = ctypes.c_void_p
    handle = create(str(world.local / "doc.txt"), 0x80000000, 0, None, 3, 0, None)
    try:
        put(world.remote, "doc.txt", "new")
        world.sync()
        found = problems(world.sessions()[0])
    finally:
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
    assert [(p["side"], p["path"]) for p in found] == [("local", "doc.txt")], found
    assert "doc.txt could not be " in describe_problem(found[0])
    world.sync()
    assert (world.local / "doc.txt").read_text() == "new" and not problems(world.sessions()[0])
