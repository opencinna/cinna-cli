"""A command that waits while the folder is disconnected must not sync it again.

The commands are real processes with a real Mutagen. Gates make the order certain: the
disconnect stands still under the lock until the other command says that it waits.
"""

# ruff: noqa: F811
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace

import pytest

from cinna import (
    bootstrap,
    doctor,
    mutagen_runtime,
    platform_compat,
    sync_files,
    sync_session,
    sync_state,
)
from cinna.account import AccountConfig, save_account_config
from cinna.config import (
    load_config,
    lookup_agent_registry,
    remove_agent_registry,
    save_config,
    workspace_dir,
)
from cinna.errors import CinnaExit, NotConnectedError
from cinna.mutagen_names import mutagen_binary

from .test_sync_lifecycle_real_mutagen import put, tree, world  # noqa: F401

needs_mutagen = pytest.mark.skipif(
    shutil.which(mutagen_binary()) is None, reason="mutagen is not installed"
)
WAITS = "Waiting for another cinna command"

# ``cinna <args>`` with the container's folder of the test. With a gate folder it stops
# before it ends the session, and again before it removes the registry entry.
CHILD = """
import sys, time
from pathlib import Path
from cinna import account, main, sync_session as s
remote, gates, *args = sys.argv[1:]
s.wake = lambda *a, **k: None

def gate(name):
    if gates:
        (Path(gates) / name).touch()
        while not (Path(gates) / (name + ".go")).exists():
            time.sleep(0.05)

real = s._run_mutagen
def run(a, config, **kw):
    if a[:2] == ["sync", "terminate"]:
        gate("terminate")
    return real([x.replace(":/app/workspace", ":" + remote) for x in a], config, **kw)
s._run_mutagen = run

def gated(remove):
    def wrapper(agent_id):
        gate("registry")
        remove(agent_id)
    return wrapper
for module in (account, main):
    module.remove_agent_registry = gated(module.remove_agent_registry)
sys.argv = ["cinna", *args]
main.cli()
"""


class Child:
    """A cinna command of its own, with its output in a file."""

    def __init__(self, world, cwd, *args, gates="", log):
        self.log, self.gates = log, gates
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "COLUMNS": "400"}
        with open(log, "w") as out:
            self.process = subprocess.Popen(
                [sys.executable, "-c", CHILD, str(world.remote), str(gates), *args],
                cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT,
                text=True,
            )
        self.process.stdin.write("y\n")
        self.process.stdin.close()

    @property
    def output(self):
        return self.log.read_text(encoding="utf-8")

    def until(self, reached):
        deadline = time.time() + 60
        while not reached():
            assert self.process.poll() is None and time.time() < deadline, self.output
            time.sleep(0.05)

    def until_gate(self, name):
        self.until((self.gates / name).exists)

    def open_gate(self, name):
        (self.gates / f"{name}.go").touch()

    def exit_code(self):
        return self.process.wait(90)


@pytest.fixture
def children(world, tmp_path_factory):
    folder = tmp_path_factory.mktemp("children")
    started = []

    def start(cwd, *args, gated=False):
        gates = folder / f"gates{len(started)}" if gated else ""
        if gated:
            gates.mkdir()
        log = folder / f"{len(started)}.log"
        started.append(Child(world, cwd, *args, gates=gates, log=log))
        return started[-1]

    yield start
    for child in started:
        if child.process.poll() is None:
            child.process.kill()
            child.process.wait()


@pytest.fixture
def agent(world, monkeypatch):
    """A synced agent in an account workspace: (account folder, agent's folder)."""
    account = world.root / "acct"
    root = account / "agents" / "test-agent"
    save_account_config(
        AccountConfig(world.core.url, world.core.url, "account-token", "laptop"), account
    )
    save_config(world.config, root)
    put(workspace_dir(root), "main.py")
    put(workspace_dir(root), "scripts/a.py")
    sync_session.sync_now(world.config, root)
    assert set(tree(world.remote)) == {"main.py", "scripts/a.py"}
    return account, root


def assert_gone(world, root):
    agent_id = world.config.agent_id
    assert world.sessions() == []
    assert lookup_agent_registry(agent_id) is None
    assert not sync_state.is_wanted(agent_id)
    assert not (root / ".cinna").exists()


@needs_mutagen
@pytest.mark.parametrize(
    "removal, in_folder",
    [
        (["disconnect"], True),
        (["agent", "unsync", "test-agent", "--yes"], True),
        (["agent", "unsync", "test-agent", "--yes", "--delete-files"], False),
        (["disconnect-all"], False),
    ],
    ids=["disconnect", "unsync", "unsync-delete-files", "disconnect-all"],
)
def test_a_waiting_command_does_not_sync_a_disconnected_folder(
    world, agent, children, removal, in_folder
):
    account, root = agent
    files = tree(world.remote)
    where = {"disconnect": root, "agent": account, "disconnect-all": account / "agents"}
    remover = children(where[removal[0]], *removal, gated=True)
    remover.until_gate("terminate")  # it has the lock

    if in_folder:
        waiters = [children(root, "exec", "true"), children(root, "sync", "push")]
    else:
        waiters = [
            children(account, "exec", "--agent", "test-agent", "true"),
            children(account, "sync", "push", "--agent", "test-agent"),
        ]
    for waiter in waiters:
        waiter.until(lambda: WAITS in waiter.output)

    remover.open_gate("terminate")
    remover.until_gate("registry")
    busy = sync_state.is_busy(world.config.agent_id)
    remover.open_gate("registry")
    assert remover.exit_code() == 0, remover.output
    codes = [waiter.exit_code() for waiter in waiters]

    # First what costs files: the folder is deleted, and the other side keeps its own.
    # One file before the rest, because Mutagen stops by itself at an empty folder.
    (workspace_dir(root) / "main.py").unlink(missing_ok=True)
    time.sleep(3)  # for the deletion to travel
    shutil.rmtree(root, ignore_errors=True)
    assert tree(world.remote) == files
    assert_gone(world, root)
    assert busy  # until the registry entry and the config are gone
    for code, waiter in zip(codes, waiters):
        assert code == 1 and "no longer connected to test-agent" in waiter.output, waiter.output
    assert not root.exists()


@needs_mutagen
@pytest.mark.parametrize("other", [False, True], ids=["same-agent", "other-agent"])
def test_setup_in_the_folder_while_an_old_command_waits(
    world, agent, children, other
):
    _, root = agent
    new = replace(world.config, cli_token="new-token")
    if other:
        new = replace(new, agent_id="another-agent-id", agent_name="another")
    with sync_session.locked(world.config):
        waiter = children(root, "sync", "push")
        waiter.until(lambda: WAITS in waiter.output)
        sync_session.end_session(world.config)
        remove_agent_registry(world.config.agent_id)
        bootstrap.remove_workspace_artifacts(root)
        bootstrap.persist_config(new, root)
    code = waiter.exit_code()
    assert load_config(root).cli_token == "new-token"
    assert lookup_agent_registry(new.agent_id)["cli_token"] == "new-token"
    if other:
        assert code == 1 and "another was set up there" in waiter.output, waiter.output
        assert world.sessions() == [] and lookup_agent_registry(world.config.agent_id) is None
    else:
        assert code == 0, waiter.output
        assert len(world.sessions()) == 1


@needs_mutagen
def test_setup_and_setup_again_after_a_disconnect(world, children, monkeypatch):
    from cinna.client import PlatformClient

    put(world.remote, "main.py")
    parent = world.root / "parent"
    parent.mkdir()
    monkeypatch.chdir(parent)
    tokens = iter(["first-token", "second-token"])

    def exchange(*_args):
        agent = {
            "id": world.config.agent_id, "name": "test-agent",
            "environment_id": "env", "template": "t",
        }
        return {"platform_url": world.core.url, "cli_token": next(tokens), "agent": agent}

    monkeypatch.setattr(bootstrap, "_exchange_setup_token", exchange)
    monkeypatch.setattr(PlatformClient, "get_sync_runtime", lambda *_: {"mutagen_version": ""})
    monkeypatch.setattr(sync_session, "run_foreground", lambda *_a, **_k: None)
    for token in ("first-token", "second-token"):
        bootstrap.run_setup(f"{world.core.url}/cli-setup/x", "laptop")
        sync_state.clear_foreground(world.config.agent_id)
        (config_path,) = parent.rglob(".cinna/config.json")
        root = config_path.parent.parent
        config = load_config(root)
        assert config.cli_token == token
        sync_session.sync_now(config, root)
        assert (workspace_dir(root) / "main.py").exists() and len(world.sessions()) == 1
        assert lookup_agent_registry(config.agent_id)["cli_token"] == token
        removal = children(root, "disconnect")
        assert removal.exit_code() == 0, removal.output
        assert_gone(world, root)
    assert tree(world.remote) == {"main.py": "x"}


# ─── every way to a session or a config, after the disconnect ──────────────


@pytest.fixture
def no_mutagen(monkeypatch):
    def used(*args, **_kwargs):
        raise AssertionError(f"mutagen was used: {args[0]}")

    monkeypatch.setattr(sync_session, "_run_mutagen", used)
    monkeypatch.setattr(sync_session, "wake", used)


def _exec(config, root, monkeypatch):
    """It saw the session before the disconnect ended it."""
    monkeypatch.setattr(sync_session, "has_saved_session", lambda _id: True)
    monkeypatch.setattr(sync_session, "_has_session", lambda _c: True)
    sync_session.sync_before_run(config, root)


def _dev_check(config, root, monkeypatch):
    monkeypatch.setattr(
        mutagen_runtime, "fetch_required_mutagen",
        lambda *_: mutagen_runtime.RequiredMutagen("", "", ""),
    )
    monkeypatch.setattr(
        mutagen_runtime, "detect_local_mutagen",
        lambda: mutagen_runtime.InstalledMutagen(version="0.18.1", path="mutagen"),
    )
    mutagen_runtime.ensure_mutagen_ready(None, config, root)


@pytest.mark.parametrize(
    "enter",
    [
        lambda c, r, _m: sync_session.start(c, r),
        lambda c, r, _m: sync_session.ensure_session(c, r),
        lambda c, r, _m: sync_session.sync_now(c, r),
        _exec,
        lambda c, r, _m: sync_files.free_space(c, r),
        _dev_check,
    ],
    ids=["start", "ensure_session", "sync_now", "exec", "free_space", "dev check"],
)
@pytest.mark.parametrize("other", [False, True], ids=["disconnected", "other-agent"])
def test_nothing_is_written_for_a_folder_of_nobody(
    sample_config, workspace_root, no_mutagen, monkeypatch, enter, other
):
    remove_agent_registry(sample_config.agent_id)
    bootstrap.remove_workspace_artifacts(workspace_root)
    if other:
        save_config(replace(sample_config, agent_id="b", agent_name="another"), workspace_root)

    def content():  # the test's home folder, with the lock file, is in there too
        return [p for p in sorted(workspace_root.rglob("*")) if "_cinna_home" not in p.parts]

    before = content()
    with pytest.raises(NotConnectedError) as error:
        enter(sample_config, workspace_root, monkeypatch)
    assert error.value.exit_code == 1 and error.value.code == "not_connected"
    assert ("another was set up there" in error.value.format_message()) == other
    assert content() == before
    assert lookup_agent_registry(sample_config.agent_id) is None
    assert not sync_state.is_wanted(sample_config.agent_id)
    assert not sync_state.is_foreground(sample_config.agent_id)


def test_the_dev_check_keeps_what_another_command_wrote(
    sample_config, workspace_root, monkeypatch
):
    old = replace(sample_config)
    save_config(replace(sample_config, bundle_id="new"), workspace_root)
    _dev_check(old, workspace_root, monkeypatch)
    current = load_config(workspace_root)
    assert current.bundle_id == "new" and current.mutagen_version == "0.18.1"


def test_a_locked_agent_does_not_stop_the_dev_check(sample_config, workspace_root, monkeypatch):
    def locked(config):
        raise TimeoutError(config.agent_id)

    monkeypatch.setattr(sync_session, "locked", locked)
    _dev_check(sample_config, workspace_root, monkeypatch)  # ``start()`` comes after it


def test_a_reminted_token_does_not_bring_the_config_back(
    sample_config, workspace_root, monkeypatch
):
    """The disconnect comes while the platform makes the token."""

    class Client:
        def __init__(self, *_args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def mint_agent_token(self, *_args, **_kwargs):
            save_config(replace(sample_config, agent_id="b"), workspace_root)
            return {"token": "minted", "agent_id": sample_config.agent_id}

    save_account_config(
        AccountConfig("http://127.0.0.1:1", "", "account-token", "laptop"), workspace_root
    )
    monkeypatch.setattr("cinna.client.AccountClient", Client)
    with pytest.raises(NotConnectedError):
        doctor._make_remint(sample_config.agent_id, workspace_root)()
    assert load_config(workspace_root).cli_token != "minted"
    assert lookup_agent_registry(sample_config.agent_id) is None


@pytest.mark.skipif(os.name != "nt", reason="only Windows keeps an open file")
def test_a_config_that_is_open_for_a_moment_is_deleted(sample_config, workspace_root):
    import threading

    path = workspace_root / ".cinna" / "config.json"
    handle = open(path)
    threading.Timer(1, handle.close).start()
    bootstrap.remove_workspace_artifacts(workspace_root)
    assert not path.exists()


def test_a_config_that_cannot_be_deleted_is_an_error(sample_config, workspace_root, monkeypatch):
    monkeypatch.setattr(bootstrap, "remove_tree", lambda *_a, **_k: None)
    monkeypatch.setattr(platform_compat, "WINDOWS", False)  # no waiting
    with pytest.raises(CinnaExit, match="still connected"):
        bootstrap.remove_workspace_artifacts(workspace_root)
