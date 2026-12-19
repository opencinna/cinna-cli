"""No folder, config or registry entry goes while a sync may still be alive: deleting a
folder under a live session deletes the files in the agent's container."""

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from cinna import doctor, sync_session, sync_state
from cinna.config import (
    list_agent_registry,
    lookup_agent_registry,
    save_config,
    upsert_agent_registry,
    workspace_dir,
)
from cinna.errors import CinnaExit, MutagenNotFoundError
from cinna.main import cli
from cinna.mutagen_names import may_have_session, session_name
from cinna.platform_compat import WINDOWS

DONE = "All agent workspaces cleaned up."


class Mutagen:
    """Sessions in a daemon and on disk, as Mutagen keeps them."""

    def __init__(self, data: Path):
        self.saved = data / "sessions"
        self.saved.mkdir(parents=True)
        self.sessions: list[dict] = []
        self.refuse: set[str] = set()  # names whose terminate fails
        self.missing = self.silent = False

    def add(self, agent_id: str, folder: Path, name: str | None = None) -> None:
        identifier = f"sync_{len(self.sessions)}"
        name = name or session_name(agent_id)
        host, path = f"cinna-agent-{agent_id}", str(folder.resolve())
        self.sessions.append({
            "identifier": identifier, "name": name, "status": "watching",
            "alpha": {"path": path}, "beta": {"host": host, "path": "/app/workspace"},
        })
        raw = path.encode()
        size = len(raw)
        length = bytes([size]) if size < 128 else bytes([size & 127 | 128, size >> 7])
        (self.saved / identifier).write_bytes(
            b"\x0a\x01x\x2a" + length + raw + b"\x1a" + host.encode() + b"\x62" + name.encode()
        )

    def __call__(self, args, config, **_kw):
        import json

        if self.missing:
            raise MutagenNotFoundError()
        if self.silent:
            return subprocess.CompletedProcess(args, 1, "", "unable to connect to daemon")
        if args[1] == "list":
            return subprocess.CompletedProcess(args, 0, json.dumps(self.sessions), "")
        if args[1] == "terminate":
            found = [s for s in self.sessions if args[2] in (s["name"], s["identifier"])]
            if not found:
                return subprocess.CompletedProcess(
                    args, 1, "", f'specification "{args[2]}" did not match any sessions'
                )
            if args[2] in self.refuse:
                return subprocess.CompletedProcess(args, 1, "", "Error: the disk is full")
            for s in found:
                self.sessions.remove(s)
                (self.saved / s["identifier"]).unlink()
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def mutagen(tmp_path, monkeypatch):
    data = tmp_path / "mutagen-data"
    monkeypatch.setenv("MUTAGEN_DATA_DIRECTORY", str(data))
    fake = Mutagen(data)
    monkeypatch.setattr(sync_session, "_run_mutagen", fake)
    return fake


@pytest.fixture
def agents(tmp_path, monkeypatch, sample_config):
    """Two agents beside each other; the current folder is their parent."""
    parent = tmp_path / "agents"
    for name in ("one", "two"):
        root = parent / name
        workspace_dir(root).mkdir(parents=True)
        (workspace_dir(root) / "main.py").write_text("x", encoding="utf-8")
        save_config(replace(sample_config, agent_id=f"{name}-1234567", agent_name=name), root)
        upsert_agent_registry(f"{name}-1234567", "https://p", "tok", root)
    monkeypatch.chdir(parent)
    return parent


def _run(*args):
    result = CliRunner().invoke(cli, list(args), input="y\n")
    # One line: where a long line wraps depends on the terminal.
    return result.exit_code, " ".join(result.output.split())


def _whole(root: Path) -> bool:
    return (workspace_dir(root) / "main.py").exists() and (
        root / ".cinna" / "config.json"
    ).exists()


# ─── disconnect-all ────────────────────────────────────────────────────────


def test_a_failed_stop_keeps_that_agent_and_only_that_one(mutagen, agents):
    for name in ("one", "two"):
        mutagen.add(f"{name}-1234567", workspace_dir(agents / name))
    mutagen.refuse = {session_name("one-1234567")}
    code, output = _run("disconnect-all")
    assert code == 1 and DONE not in output
    assert "the disk is full" in output
    assert "Kept, because the sync may still be active: one." in output
    assert _whole(agents / "one") and lookup_agent_registry("one-1234567")
    assert not (agents / "two").exists() and lookup_agent_registry("two-1234567") is None

    mutagen.refuse = set()
    code, output = _run("disconnect-all")
    assert code == 0 and DONE in output
    assert not (agents / "one").exists() and not list_agent_registry() and not mutagen.sessions


def test_a_session_that_is_already_gone_is_fine(mutagen, agents):
    mutagen.add("other-9999999", agents.parent / "elsewhere")
    code, output = _run("disconnect-all")
    assert code == 0 and DONE in output
    assert not (agents / "one").exists() and not (agents / "two").exists()
    assert len(mutagen.sessions) == 1


@pytest.mark.parametrize("where", ["above", "same", "inside"])
def test_a_session_of_another_name_over_the_folder_keeps_it(mutagen, agents, where):
    one = agents / "one"
    folder = {"above": agents.parent, "same": one, "inside": one / "workspace" / "sub"}[where]
    mutagen.add("other-9999999", folder, name="mine")
    code, output = _run("disconnect-all")
    assert code == 1 and "(mine). To end it: mutagen sync terminate sync_0" in output and DONE not in output
    assert _whole(one) and len(mutagen.sessions) == 1
    assert (agents / "two").exists() == (where == "above")


@pytest.mark.parametrize("state", ["missing", "silent"])
def test_without_mutagen_the_saved_sessions_decide(mutagen, agents, state):
    mutagen.add("one-1234567", workspace_dir(agents / "one"))
    setattr(mutagen, state, True)
    code, output = _run("disconnect-all")
    assert code == 1 and DONE not in output
    assert _whole(agents / "one") and lookup_agent_registry("one-1234567")
    assert not (agents / "two").exists()


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("session", [False, True])
def test_an_unreadable_config(mutagen, agents, session, missing):
    (agents / "one" / ".cinna" / "config.json").write_text("{", encoding="utf-8")
    mutagen.add("other-9999999", agents.parent / "elsewhere")
    if session:
        mutagen.add("one-1234567", workspace_dir(agents / "one"))
    mutagen.missing = missing
    code, output = _run("disconnect-all")
    assert (agents / "one" / "workspace" / "main.py").exists() == session
    assert code == (1 if session else 0) and (DONE in output) == (not session)
    assert ("config.json can't be read" in output) == session
    assert not (agents / "two").exists()


def test_unreadable_saved_sessions_count_as_a_session(mutagen, agents, monkeypatch):
    mutagen.missing = True
    real = Path.iterdir

    def iterdir(self):
        if self == mutagen.saved:
            raise PermissionError("no")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    code, output = _run("disconnect-all")
    assert code == 1 and DONE not in output
    assert _whole(agents / "one") and _whole(agents / "two")


def test_no_session_at_all_never_needs_mutagen(mutagen, agents, monkeypatch):
    monkeypatch.setattr(sync_session, "_run_mutagen", lambda *a, **k: pytest.fail("mutagen ran"))
    shutil.rmtree(mutagen.saved)
    code, output = _run("disconnect-all")
    assert code == 0 and DONE in output and not (agents / "one").exists()


def test_a_folder_that_cannot_be_deleted_is_not_called_clean(mutagen, agents, monkeypatch):
    from cinna import main

    real = main.remove_tree

    def remove(path):
        if path.name == "one":
            raise PermissionError("in use")
        real(path)

    monkeypatch.setattr(main, "remove_tree", remove)
    code, output = _run("disconnect-all")
    assert code == 1 and DONE not in output and "Not deleted completely: one." in output
    assert "daemon" not in output  # no guess at another reason
    assert not (agents / "two").exists()
    # Not connected any more: a command that waited must not sync what is left.
    assert (agents / "one" / "workspace" / "main.py").exists()
    assert not (agents / "one" / ".cinna").exists() and not lookup_agent_registry("one-1234567")


def test_a_config_that_cannot_be_deleted_keeps_the_folder(mutagen, agents, monkeypatch):
    from cinna import bootstrap, platform_compat

    real = bootstrap.remove_tree

    def remove(path, **kw):
        if path.parent.name != "one":
            real(path, **kw)

    monkeypatch.setattr(bootstrap, "remove_tree", remove)
    monkeypatch.setattr(platform_compat, "WINDOWS", False)  # no waiting
    code, output = _run("disconnect-all")
    assert code == 1 and DONE not in output and "The folder is still connected" in output
    assert "by hand" not in output
    assert _whole(agents / "one") and lookup_agent_registry("one-1234567")
    assert not (agents / "two").exists()


def test_a_registry_that_cannot_be_written_is_not_called_undeleted(mutagen, agents, monkeypatch):
    from cinna import main

    real = main.remove_agent_registry

    def remove(agent_id):
        if agent_id == "one-1234567":
            raise OSError("no")
        real(agent_id)

    monkeypatch.setattr(main, "remove_agent_registry", remove)
    code, output = _run("disconnect-all")
    assert code == 1 and DONE not in output and "Not deleted completely" not in output
    assert "Deleted, but still in the registry: one." in output
    assert not (agents / "one").exists() and lookup_agent_registry("two-1234567") is None


def test_a_taken_lock_keeps_the_folder_and_says_why(mutagen, agents, monkeypatch):
    real = sync_session.locked

    def locked(config):
        if config.agent_id == "one-1234567":
            raise TimeoutError(config.agent_id)
        return real(config)

    monkeypatch.setattr(sync_session, "locked", locked)
    code, output = _run("disconnect-all")
    assert code == 1 and "Another cinna command is still working" in output
    assert _whole(agents / "one") and not (agents / "two").exists()


# ─── several agents in one folder ──────────────────────────────────────────


@pytest.fixture
def shared(mutagen, agents, sample_config):
    """``agents/`` from above: one folder with ``one``, ``two`` and, deeper, ``three``
    in a clone inside ``node_modules``. Each has a session."""
    deep = agents / "two" / "workspace" / "node_modules" / "clone" / "three"
    _agent(deep, sample_config, "three")
    for name, root in (("one", agents / "one"), ("two", agents / "two"), ("three", deep)):
        mutagen.add(f"{name}-1234567", workspace_dir(root))
    os.chdir(agents.parent)  # the fixture ``agents`` goes back
    return agents


def _agent(root: Path, config, name: str) -> None:
    workspace_dir(root).mkdir(parents=True)
    (workspace_dir(root) / "main.py").write_text("x", encoding="utf-8")
    save_config(replace(config, agent_id=f"{name}-1234567", agent_name=name), root)
    upsert_agent_registry(f"{name}-1234567", "https://p", "tok", root)


def _ask(answer: str = "n") -> str:
    result = CliRunner().invoke(cli, ["disconnect-all"], input=f"{answer}\n")
    return result.output.partition("Are you sure?")[0]


def test_every_agent_in_a_folder_is_listed_and_stopped(mutagen, shared):
    listed = _ask()
    assert "Found 3 workspaces" in listed
    assert all(name in listed for name in ("one", "two", "three"))
    assert len(mutagen.sessions) == 3 and shared.exists()  # the answer was no
    code, output = _run("disconnect-all")
    assert code == 0 and DONE in output
    assert not shared.exists() and not mutagen.sessions and not list_agent_registry()


@pytest.mark.parametrize("stuck", ["one", "two", "three"])
def test_one_agent_that_cannot_be_stopped_keeps_the_whole_folder(
    mutagen, shared, sample_config, stuck
):
    beside = shared.parent / "beside"
    _agent(beside, sample_config, "four")
    mutagen.refuse = {session_name(f"{stuck}-1234567")}
    code, output = _run("disconnect-all")
    assert code == 1 and DONE not in output
    assert f"agents/: {stuck} (" in output and "the disk is full" in output
    assert "Kept, because the sync may still be active: agents." in output
    assert _whole(shared / "one") and _whole(shared / "two")
    assert len(list_agent_registry()) == 3 and not beside.exists()
    # In the order of their ids: one, three, two.
    assert ("Already stopped: one" in output) == (stuck != "one")
    assert ("Already stopped: one, three." in output) == (stuck == "two")


def test_a_copy_of_an_agent_does_not_take_its_registry_entry(
    mutagen, shared, sample_config, tmp_path
):
    far = tmp_path / "outside" / "a" / "far"  # too deep to be found
    _agent(far, sample_config, "far")
    shutil.copytree(far, shared / "one" / "backup" / "far")
    code, output = _run("disconnect-all")
    assert code == 0 and not shared.exists() and _whole(far)
    assert [e["agent_id"] for e in list_agent_registry()] == ["far-1234567"]


@pytest.mark.parametrize("agent_id", [None, 5, ""])
def test_a_config_without_a_usable_id_is_judged_by_its_path(
    mutagen, agents, sample_config, agent_id
):
    mutagen.add("other-9999999", agents.parent / "elsewhere")
    save_config(replace(sample_config, agent_id=agent_id), agents / "one")
    assert "unknown" in _ask()
    assert _run("disconnect-all")[0] == 0 and not (agents / "one").exists()


def test_the_locks_of_all_agents_are_held_in_one_order_until_the_files_are_gone(
    mutagen, shared, monkeypatch
):
    from cinna import main

    taken, real, remove = [], sync_session.locked, main.remove_tree

    def locked(config):
        if not sync_state._held.get(config.agent_id):
            taken.append(config.agent_id)
        return real(config)

    def remove_tree(folder):
        assert all(sync_state._held[f"{n}-1234567"] for n in ("one", "two", "three"))
        assert not mutagen.sessions
        remove(folder)

    monkeypatch.setattr(sync_session, "locked", locked)
    monkeypatch.setattr(main, "remove_tree", remove_tree)
    assert _run("disconnect-all")[0] == 0
    assert taken[:3] == ["one-1234567", "three-1234567", "two-1234567"]


@pytest.mark.parametrize("session", [False, True])
def test_an_unreadable_config_among_several(mutagen, shared, session):
    (shared / "one" / ".cinna" / "config.json").write_text("{", encoding="utf-8")
    if not session:
        (mutagen.saved / mutagen.sessions.pop(0)["identifier"]).unlink()
    assert "unknown" in _ask() and "Found 3 workspaces" in _ask()
    code, output = _run("disconnect-all")
    assert code == int(session) and shared.exists() == session
    if session:
        assert f"agents/: {Path('agents/one')}: Its .cinna/config.json can't be read" in output
        assert "mutagen sync terminate sync_0" in output
        assert _whole(shared / "two") and lookup_agent_registry("two-1234567")


def test_a_session_of_no_listed_agent_keeps_the_folder(mutagen, shared):
    mutagen.add("other-9999999", shared / "two" / "elsewhere", name="mine")
    code, output = _run("disconnect-all")
    assert code == 1 and "(mine)" in output and _whole(shared / "one") and _whole(shared / "two")


def test_agents_that_are_only_deeper_are_left_alone(mutagen, agents, sample_config):
    deep = agents / "clone" / "a" / "b"
    _agent(deep, sample_config, "deep")
    mutagen.add("deep-1234567", workspace_dir(deep))
    code, output = _run("disconnect-all")
    assert code == 0 and "deep" not in output and not (agents / "one").exists()
    assert _whole(deep) and len(mutagen.sessions) == 1
    code, output = _run("disconnect-all")
    assert code == 0 and "No cinna workspaces found" in output and _whole(deep)


def test_a_folder_that_cannot_be_searched_stays(mutagen, agents, monkeypatch):
    closed = workspace_dir(agents / "one") / "closed"
    closed.mkdir()
    real = os.scandir

    def scandir(path="."):
        if not isinstance(path, int) and Path(path) == closed:
            raise PermissionError(13, "no access", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    mutagen.add("one-1234567", workspace_dir(agents / "one"))
    code, output = _run("disconnect-all")
    assert code == 1 and DONE not in output and "no access" in output
    assert "can't be searched: one." in output
    assert _whole(agents / "one") and lookup_agent_registry("one-1234567")
    assert len(mutagen.sessions) == 1 and not (agents / "two").exists()


def _link(link: Path, target: Path) -> None:
    """What every user can create: a junction on Windows, else a symlink."""
    if WINDOWS:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_links_are_not_followed(mutagen, agents, tmp_path, sample_config):
    outside = tmp_path / "outside"
    _agent(outside / "far", sample_config, "far")
    mutagen.add("far-1234567", workspace_dir(outside / "far"))
    _link(workspace_dir(agents / "one") / "link", outside)
    _link(workspace_dir(agents / "one") / "loop", agents / "one")
    _link(agents / "linked", outside / "far")
    (agents / "holds-a-link").mkdir()
    _link(agents / "holds-a-link" / "far", outside / "far")
    assert "Found 2 workspaces" in _ask()
    code, output = _run("disconnect-all")
    assert code == 0, output
    assert _whole(outside / "far") and len(mutagen.sessions) == 1
    assert (agents / "holds-a-link").exists() and not (agents / "one").exists()


def test_an_agent_that_came_after_the_list_keeps_the_folder(
    mutagen, agents, sample_config, monkeypatch
):
    from cinna import console

    def confirm(*_a, **_k):
        _agent(workspace_dir(agents / "one") / "new", sample_config, "new")
        return True

    monkeypatch.setattr(console, "confirm", confirm)
    code, output = _run("disconnect-all")
    assert code == 1 and "not the ones listed above any more" in output
    assert "changed since the list: one." in output and "may still be active" not in output
    assert _whole(agents / "one") and not (agents / "two").exists()


def test_a_half_deleted_folder_has_no_connected_agents(mutagen, shared, monkeypatch):
    from cinna import main

    def remove_tree(folder):
        shutil.rmtree(folder / "one")
        raise PermissionError("in use")

    monkeypatch.setattr(main, "remove_tree", remove_tree)
    code, output = _run("disconnect-all")
    assert code == 1 and "Not deleted completely: agents." in output
    assert list_agent_registry() == []


def test_the_entries_of_agents_that_still_have_a_config_stay(mutagen, shared, monkeypatch):
    from cinna import bootstrap, platform_compat

    real = bootstrap.remove_tree

    def remove(path, **kw):
        if path.parent.name != "two":
            real(path, **kw)

    monkeypatch.setattr(bootstrap, "remove_tree", remove)
    monkeypatch.setattr(platform_compat, "WINDOWS", False)  # no waiting
    code, output = _run("disconnect-all")
    assert code == 1 and "The folder is still connected" in output
    assert [e["agent_id"] for e in list_agent_registry()] == ["two-1234567"]


@pytest.mark.parametrize("flat", [False, True])
def test_in_an_account_workspace(mutagen, agents, sample_config, monkeypatch, flat):
    """``agents/<slug>/<slug>/`` is too deep to be found from the account's root; with a
    flat ``agents/<slug>/`` the whole ``agents/`` goes. The account itself never does."""
    account = agents.parent / "account"
    (account / ".cinna").mkdir(parents=True)
    (account / ".cinna" / "account.json").write_text("{}", encoding="utf-8")
    (account / "context").mkdir()
    _agent(account / "agents" / "a" / "a", sample_config, "a")
    _agent(account / "agents" / "b" / "b", sample_config, "b")
    if flat:
        _agent(account / "agents" / "c", sample_config, "c")
    monkeypatch.chdir(account)
    if flat:
        assert "Found 3 workspaces" in _ask()
    code, output = _run("disconnect-all")
    assert code == 0 and (account / "agents").exists() != flat
    assert (DONE in output) == flat
    if not flat:
        monkeypatch.chdir(account / "agents")
        assert "Found 2 workspaces" in _ask()
        code, output = _run("disconnect-all")
        assert code == 0 and DONE in output and not list((account / "agents").iterdir())
    assert (account / ".cinna" / "account.json").exists() and (account / "context").exists()


# ─── disconnect, doctor ────────────────────────────────────────────────────


def test_disconnect_keeps_everything_when_the_stop_fails(mutagen, agents, monkeypatch):
    one = agents / "one"
    mutagen.add("one-1234567", workspace_dir(one))
    mutagen.refuse = {session_name("one-1234567")}
    monkeypatch.chdir(one)
    code, output = _run("disconnect")
    assert code == 1 and "the disk is full" in output
    assert _whole(one) and lookup_agent_registry("one-1234567")
    mutagen.refuse = set()
    assert _run("disconnect")[0] == 0
    assert (workspace_dir(one) / "main.py").exists() and not (one / ".cinna").exists()
    assert lookup_agent_registry("one-1234567") is None


@pytest.mark.parametrize("seen", [True, False])
def test_doctor_keeps_the_entry_of_a_session_it_could_not_end(
    mutagen, sample_config, tmp_path, seen
):
    upsert_agent_registry("ghost-1234567", "https://p", "tok", tmp_path / "gone")
    mutagen.add("ghost-1234567", tmp_path / "gone" / "workspace")
    mutagen.refuse = {"sync_0", session_name("ghost-1234567")}
    fix = doctor._make_stale_fix("ghost-1234567", ["sync_0"] if seen else [], sample_config)
    with pytest.raises(Exception, match="could not"):
        fix()
    assert lookup_agent_registry("ghost-1234567")
    mutagen.refuse = set()
    fix()
    assert lookup_agent_registry("ghost-1234567") is None and not mutagen.sessions


def test_doctor_exits_1_when_it_kept_an_entry(mutagen, sample_config, tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_cli_version_findings", lambda _entries: [])
    upsert_agent_registry("ghost-1234567", "https://p", "tok", tmp_path / "gone")
    mutagen.add("ghost-1234567", tmp_path / "gone" / "workspace")
    mutagen.refuse = {"sync_0", session_name("ghost-1234567")}
    code, output = _run("doctor", "--yes")
    assert code == 1 and "The registry entry stays" in output
    assert lookup_agent_registry("ghost-1234567")
    mutagen.refuse = set()
    assert _run("doctor", "--yes")[0] == 0 and not list_agent_registry()


# ─── end_session, may_have_session ─────────────────────────────────────────


def test_stop_raises_what_mutagen_said(mutagen, sample_config, tmp_path):
    sync_session.stop(sample_config)  # no such session
    mutagen.add(sample_config.agent_id, tmp_path)
    mutagen.refuse = {session_name(sample_config.agent_id)}
    with pytest.raises(CinnaExit, match="the disk is full"):
        sync_session.stop(sample_config)


def test_a_lock_that_stays_taken_deletes_nothing(mutagen, sample_config, monkeypatch):
    def locked(_config):
        raise TimeoutError

    monkeypatch.setattr(sync_session, "locked", locked)
    with pytest.raises(CinnaExit) as err:
        sync_session.end_session(sample_config)
    assert err.value.code == "session_active"


def test_may_have_session_reads_roots(mutagen, tmp_path):
    folder = tmp_path / "Agent"
    mutagen.add("other-9999999", tmp_path / "Agent-2")
    mutagen.add("other-9999999", tmp_path / "Agent-2" / ("long" * 40))
    assert not may_have_session("agent-123", folder)
    assert may_have_session("other-9999999")
    assert may_have_session("agent-123", tmp_path / "Agent-2" / "sub")
    assert may_have_session("agent-123", tmp_path / "Agent-2" / ("long" * 40) / "sub")
    assert may_have_session("agent-123", tmp_path)
