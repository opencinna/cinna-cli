"""``sync ls/get/put/scope``, ``sync_before_run``, ``free-space`` and ``unsync
--delete-files`` against mocked routes."""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from types import SimpleNamespace

import click
import httpx
import pytest
import respx
from click.testing import CliRunner

from cinna import sync_files, sync_session, sync_state
from cinna.config import workspace_dir
from cinna.errors import CinnaExit
from cinna.main import cli
from cinna.sync_scope import MB, Scope, add_synced_copies
from cinna.sync_session import SyncStatus, session_name

API = "https://platform.example.com/api/v1/cli/agents/agent-123"


@pytest.fixture
def run(workspace_root, monkeypatch):
    monkeypatch.chdir(workspace_root)

    def invoke(*args):
        result = CliRunner().invoke(cli, list(args))
        lines = [json.loads(x) for x in result.output.splitlines() if x.startswith("{")]
        return result.exit_code, (lines[-1] if lines else result.output)

    return invoke


def archive(**files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name.replace("__", "/"), text)
    return httpx.Response(200, content=buf.getvalue())


def totals(size=3, files=1):
    return httpx.Response(200, json={"path": "", "total_size": size, "total_files": files,
                                     "truncated": False, "entries": []})


@respx.mock
def test_get_writes_beside_the_workspace(run, workspace_root):
    entries = respx.get(f"{API}/workspace/entries").mock(return_value=totals())
    fetch = respx.get(f"{API}/workspace/archive").mock(return_value=archive(logs__a="abc"))
    code, out = run("sync", "get", "workspace/logs/", "--since", "7d", "--json")
    assert code == 0 and out["files"] == 1 and out["size"] == 3
    assert (workspace_root / "fetched/logs/a").read_text() == "abc"
    assert not (workspace_dir(workspace_root) / "logs").exists()
    assert fetch.calls[0].request.url.params["max_bytes"] == str(50 * MB)
    assert "+00:00" in entries.calls[0].request.url.params["since"]


@respx.mock
def test_get_refuses_above_the_limit_and_never_paths(run):
    respx.get(f"{API}/workspace/entries").mock(return_value=totals(60 * MB, 9))
    code, out = run("sync", "get", "logs", "--json")
    assert (code, out["code"], out["total_size"]) == (1, "too_large", 60 * MB)
    for path in ("credentials/x", "../x", "/etc"):
        assert run("sync", "get", path, "--json")[1]["code"] == "path_not_allowed"


@respx.mock
def test_get_refuses_a_path_that_leaves_the_folder(run, workspace_root):
    respx.get(f"{API}/workspace/entries").mock(return_value=totals())
    respx.get(f"{API}/workspace/archive").mock(return_value=archive(**{"../evil": "x"}))
    assert run("sync", "get", "logs", "--json")[0] == 1
    assert not (workspace_root / "evil").exists()


@respx.mock
@pytest.mark.parametrize("response, code", [
    (httpx.Response(404, json={"detail": "Not Found"}), "server_too_old"),
    (httpx.Response(501, json={"detail": {"code": "environment_update_required", "message": "m"}}),
     "environment_update_required"),
    (httpx.Response(404, json={"detail": {"code": "path_not_found", "message": "m"}}), "path_not_found"),
])
def test_ls_errors(run, response, code):
    respx.get(f"{API}/workspace/entries").mock(return_value=response)
    _exit, out = run("sync", "ls", "logs", "--json")
    assert out["code"] == code
    if code == "environment_update_required":
        assert "rebuild-env" in out["detail"]


@respx.mock
def test_put(run, workspace_root):
    (workspace_root / "t.csv").write_text("ab")
    route = respx.put(f"{API}/workspace/file").mock(
        return_value=httpx.Response(200, json={"path": "app-data/in/t.csv", "size": 2})
    )
    code, out = run("sync", "put", "t.csv", "app-data/in/", "--json")
    assert code == 0 and out["path"] == "app-data/in/t.csv"
    request = route.calls[0].request
    assert request.content == b"ab" and request.url.params["path"] == "app-data/in/t.csv"
    assert request.url.params["overwrite"] == "false"
    assert run("sync", "put", "t.csv", "scripts/t.csv", "--json")[1]["code"] == "path_syncs_live"
    route.mock(return_value=httpx.Response(409, json={"detail": {"code": "file_exists", "message": "m"}}))
    out = run("sync", "put", "t.csv", "app-data/in/", "--json")[1]
    assert out["code"] == "file_exists" and "--force" in out["detail"]
    with open(workspace_root / "big", "wb") as fh:
        fh.truncate(101 * MB)
    assert run("sync", "put", "big", "app-data/", "--json")[1]["code"] == "too_large"


@respx.mock
def test_scope_creates_and_edits_the_manifest(run, workspace_root, monkeypatch):
    """Without the file routes: an older server or environment has only exec."""
    for route in ("entries", "archive"):
        respx.get(f"{API}/workspace/{route}").mock(return_value=httpx.Response(501))
    answer = ["cinna-manifest:no\n"]

    def stream_exec(*_a, **_k):
        yield {"type": "tool_result_delta", "content": answer[0]}
        yield {"type": "done", "exit_code": 0}

    monkeypatch.setattr("cinna.client.PlatformClient.stream_exec", stream_exec)
    code, out = run("sync", "scope", "--auto", "app-data/memory/", "--json")
    assert code == 0 and out["auto"] == ["app-data/memory"]
    path = workspace_dir(workspace_root) / "cinna-agent.json"
    manifest = json.loads(path.read_text())
    assert manifest == {"schema_version": 1, "name": "test-agent", "slug": "test-agent",
                        "description": "test-agent", "sync": {"auto": ["app-data/memory/"]}}
    run("sync", "scope", "--on-request", "app-data/memory", "--auto", "x", "--json")
    assert json.loads(path.read_text())["sync"] == {"auto": ["x/"], "on_request": ["app-data/memory/"]}
    assert run("sync", "scope", "--auto", "credentials/", "--json")[0] == 2
    path.unlink()
    for text, expected in (("cinna-manifest:yes", "sync pull"), ("", "Could not check")):
        answer[0] = text
        assert expected in run("sync", "scope", "--auto", "x", "--json")[1]["detail"]
        assert not path.exists()


@pytest.mark.parametrize("name, slug", [
    ("x", "agent-x"), ("Моя", "agent"), ("a" * 62 + " b" * 30, "a" * 62), ("My Agent", "my-agent"),
])
def test_manifest_slug_fits_the_kit_schema(name, slug):
    assert sync_files.manifest_slug(name) == slug
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", slug)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows has no time.tzset")
def test_fetched_files_get_their_utc_dates(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(zipfile.ZipInfo("a", (2026, 1, 2, 3, 4, 6)), "x")
        sync_files._extract(buf, tmp_path)
        assert (tmp_path / "a").stat().st_mtime == 1767323046
    finally:
        monkeypatch.undo()
        time.tzset()


@respx.mock
def test_size_guard_names_the_rebuild_and_not_put(sample_config, workspace_root, monkeypatch, capsys):
    from .conftest import REAL_MEASURE_HELD

    monkeypatch.setattr(sync_session, "measure_held", REAL_MEASURE_HELD)
    respx.get(f"{API}/workspace/entries").mock(return_value=httpx.Response(
        501, json={"detail": {"code": "environment_update_required", "message": "m"}}
    ))
    with open(workspace_dir(workspace_root) / "big.bin", "wb") as fh:
        fh.truncate(101 * MB)
    sync_session._check_sizes(sample_config, workspace_root)
    out = " ".join(capsys.readouterr().out.split())
    assert "cinna agent rebuild-env" in out
    assert "Not synced: big.bin" in out and "put" not in out


# ─── exec and chat sync first ──────────────────────────────────────────────


@pytest.fixture
def saved_session(tmp_path, monkeypatch, sample_config):
    data = tmp_path / "mutagen-data"
    (data / "sessions").mkdir(parents=True)
    (data / "sessions" / "sync_1").write_bytes(b"\x0a" + session_name(sample_config.agent_id).encode())
    monkeypatch.setenv("MUTAGEN_DATA_DIRECTORY", str(data))
    session = {
        "identifier": "sync_1", "name": session_name(sample_config.agent_id), "status": "watching",
        "ignore": {"paths": Scope().patterns}, "labels": {"cinna-scope": Scope().digest},
        "alpha": {"connected": True, "path": str(workspace_dir(tmp_path))}, "beta": {"connected": True},
    }
    monkeypatch.setattr(sync_session, "query_sessions", lambda _c: [session])
    return session


def _exec(monkeypatch, ran):
    monkeypatch.setattr("cinna.main._run_remote_exec", lambda *a, **k: ran.append(1) or 0)


def test_exec_without_a_session_never_touches_mutagen(run, monkeypatch):
    ran = []
    _exec(monkeypatch, ran)
    monkeypatch.setattr(sync_session, "_run_mutagen", lambda *a, **k: pytest.fail("mutagen ran"))
    assert run("exec", "ls")[0] == 0 and ran


def test_exec_stops_when_the_sync_fails(run, saved_session, monkeypatch):
    ran = []
    _exec(monkeypatch, ran)

    def fail(*_a):
        raise click.ClickException("tunnel down")

    monkeypatch.setattr(sync_session, "sync_now", fail)
    code, out = run("exec", "ls")
    assert code == 1 and not ran and "tunnel down" in out and "--no-sync" in out
    assert run("exec", "--no-sync", "ls")[0] == 0 and ran


def test_exec_warns_about_conflicts_on_stderr_and_runs(saved_session, workspace_root, monkeypatch):
    ran = []
    _exec(monkeypatch, ran)
    monkeypatch.chdir(workspace_root)
    monkeypatch.setattr(
        sync_session, "sync_now", lambda *_a: SyncStatus("s", "connected", conflict_count=2)
    )
    result = CliRunner().invoke(cli, ["exec", "ls"])
    assert result.exit_code == 0 and ran
    assert result.stdout == "" and "2 sync conflict(s)" in result.stderr


def test_chat_syncs_the_agents_registered_workspace(workspace_root, sample_config, monkeypatch):
    from cinna.chat import _sync_local_edits
    from cinna.config import upsert_agent_registry

    synced = []
    monkeypatch.setattr(sync_session, "sync_before_run", lambda c, r: synced.append(r))
    _sync_local_edits("agent-123")
    assert synced == []
    upsert_agent_registry("agent-123", "https://p", "t", workspace_root)
    _sync_local_edits("agent-123")
    assert synced == [workspace_root]


# ─── cleanups ──────────────────────────────────────────────────────────────


@pytest.fixture
def container(tmp_path, monkeypatch):
    """Runs the compare script for real, against a folder."""
    remote = tmp_path / "container"
    remote.mkdir()

    def stream_exec(_self, _agent_id, command, timeout=None):
        import shlex

        _python, flag, script, arg = shlex.split(command)
        script = script.replace('"/app/workspace"', repr(str(remote)))
        done = subprocess.run([sys.executable, flag, script, arg], capture_output=True, text=True)
        yield {"type": "tool_result_delta", "content": done.stdout}
        yield {"type": "done", "exit_code": done.returncode}

    monkeypatch.setattr("cinna.client.PlatformClient.stream_exec", stream_exec)
    return remote


def write(base, name, text, age=0):
    path = base / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    stamp = path.stat().st_mtime - age
    os.utime(path, (stamp, stamp))


def files(base):
    return {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()}


def test_free_space_keeps_what_exists_only_here(container, sample_config, workspace_root):
    ws = workspace_dir(workspace_root)
    write(workspace_root, "fetched/a", "12345")
    for base in (ws, container):
        write(base, "app-data/same", "same")
    write(ws, "logs/old.log", "old", age=100)
    write(container, "logs/old.log", "old and more")
    write(ws, "logs/edited.log", "edit", age=100)  # the agent kept writing
    write(container, "logs/edited.log", "orig and more")
    add_synced_copies(workspace_root, [
        ("logs/old.log", hashlib.sha1(b"old").digest()),
        ("logs/edited.log", hashlib.sha1(b"orig").digest()),
    ])
    write(ws, "logs/no-record.log", "x", age=100)
    write(container, "logs/no-record.log", "y")
    write(ws, "uploads/only-here", "x")
    write(ws, "main.py", "code")
    result = sync_files.free_space(sample_config, workspace_root)
    assert result["freed_bytes"] == 5 + 4 + 3
    assert {k["path"]: k["reason"] for k in result["kept"]} == {
        "logs/edited.log": "may have been changed here",
        "logs/no-record.log": "may have been changed here",
        "uploads/only-here": "only here",
    }
    assert files(ws) == {"main.py", "logs/edited.log", "logs/no-record.log", "uploads/only-here"}
    assert (ws / "app-data/storage").is_dir()
    assert files(container) == {
        "app-data/same", "logs/old.log", "logs/edited.log", "logs/no-record.log"
    }
    err = _require(sample_config, workspace_root)
    assert {"logs/edited.log", "logs/no-record.log"} <= set(err.extra["files"])


def test_free_space_keeps_a_folder_a_session_still_syncs(
    container, saved_session, sample_config, workspace_root, monkeypatch
):
    monkeypatch.setattr(sync_session, "ensure_session", lambda *_a: None)
    saved_session["ignore"]["paths"] = ["/credentials/"]
    for base in (workspace_dir(workspace_root), container):
        write(base, "logs/l", "x")
    result = sync_files.free_space(sample_config, workspace_root)
    assert result["freed_bytes"] == 0 and "still covers" in result["kept"][0]["reason"]
    assert (workspace_dir(workspace_root) / "logs/l").exists()
    monkeypatch.setattr(sync_session, "query_sessions", lambda _c: None)
    with pytest.raises(CinnaExit, match="nothing was deleted"):
        sync_files.free_space(sample_config, workspace_root)


def _require(config, root):
    with pytest.raises(CinnaExit) as err:
        sync_files.require_synced(config, root, root)
    return err.value


def test_unsync_refuses_unsynced_files_without_uploading(container, sample_config, workspace_root):
    ws = workspace_dir(workspace_root)
    for base in (ws, container):
        write(base, "main.py", "code")
    sync_files.require_synced(sample_config, workspace_root, workspace_root)
    write(ws, "new.py", "x")
    assert _require(sample_config, workspace_root).extra["files"] == ["new.py"]
    assert files(container) == {"main.py"}
    (ws / "new.py").unlink()
    (ws / "repo/.git").mkdir(parents=True)
    assert "git repositories" in _require(sample_config, workspace_root).detail


@pytest.mark.parametrize("status", [
    SyncStatus("s", "connected", conflict_count=1),
    SyncStatus("s", "error", last_error="halted"),
    SyncStatus("s", "connected", raw={"beta": {"transitionProblems": [{"path": "a"}]}}),
    click.ClickException("flush failed"),
])
def test_unsync_refuses_after_a_bad_flush(
    status, saved_session, sample_config, workspace_root, monkeypatch
):
    def sync_now(*_a):
        if isinstance(status, Exception):
            raise status
        return status

    monkeypatch.setattr(sync_session, "sync_now", sync_now)
    err = _require(sample_config, workspace_root)
    assert (err.exit_code, err.code) == (1, "unsynced_changes")


def test_unsync_refuses_while_dev_is_open(sample_config, workspace_root):
    sync_state.mark_foreground("agent-123")
    try:
        with pytest.raises(CinnaExit) as err:
            sync_files.require_synced(sample_config, workspace_root, workspace_root)
        assert err.value.code == "dev_running"
    finally:
        sync_state.clear_foreground("agent-123")
    assert not sync_state.is_foreground("agent-123")


def test_a_session_that_survives_blocks_the_deletion(
    saved_session, sample_config, workspace_root, monkeypatch
):
    done = SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(sync_session, "_run_mutagen", lambda *_a, **_k: done)
    with pytest.raises(CinnaExit) as err:
        sync_session.end_session(sample_config, workspace_dir(workspace_root))
    assert err.value.code == "session_active"


def test_an_edit_during_unsync_keeps_the_copy(container, sample_config, workspace_root, monkeypatch):
    ws = workspace_dir(workspace_root)
    write(ws, "main.py", "code")
    edits = []

    def edit(*_args):
        edits.append("x")  # a new size each time: quick rewrites can share an mtime
        write(ws, "main.py", "".join(edits))

    monkeypatch.setattr(sync_files, "require_synced", edit)
    monkeypatch.setattr(sync_session, "stop", lambda _c: pytest.fail("session ended"))
    with pytest.raises(CinnaExit) as err:
        sync_files.detach_synced(sample_config, workspace_root, workspace_root)
    assert err.value.code == "unsynced_changes"


def test_delete_local_copy_keeps_git_ignored_files(tmp_path):
    clone, root = tmp_path / "c", tmp_path / "c" / "sub"
    write(root, "workspace/main.py", "x")
    write(clone, ".gitignore", ".env\n")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(clone), *args], check=True)
    write(clone, ".env", "1")
    write(root, ".env", "2")
    kept = sync_files.delete_local_copy(root, clone)
    assert {".env", "sub/.env"} <= set(kept)
    assert (clone / ".env").exists() and (root / ".env").exists()
    assert not (root / "workspace").exists()


def test_a_held_path_is_not_released_while_an_old_copy_is_here(sample_config, workspace_root):
    from cinna import sync_scope
    from cinna.sync_scope import Held

    sync_scope.save_held(workspace_root, [Held("files/big", 300 * MB)])
    write(workspace_dir(workspace_root), "files/big/stale", "x")
    sync_session._check_sizes(sample_config, workspace_root)  # the container's is small now
    assert [h.path for h in sync_scope.load_held(workspace_root)] == ["files/big"]
    (workspace_dir(workspace_root) / "files/big/stale").unlink()
    sync_session._check_sizes(sample_config, workspace_root)
    assert sync_scope.load_held(workspace_root) == []
