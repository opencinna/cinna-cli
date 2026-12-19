"""No folder, config or registry entry goes while a sync may still be alive: deleting a
folder under a live session deletes the files in the agent's container."""

import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from cinna import doctor, sync_session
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
    assert lookup_agent_registry("one-1234567") and not (agents / "two").exists()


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
