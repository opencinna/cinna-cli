"""``cinna sync sessions`` / ``stop`` and ``cinna account synced-agents``."""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from cinna import sync_overview, sync_scope, sync_state
from cinna.config import upsert_agent_registry, workspace_dir
from cinna.main import cli
from cinna.sync_scope import MB, Held


def _json(*args):
    result = CliRunner().invoke(cli, [*args, "--json"])
    return result.exit_code, json.loads(result.stdout.splitlines()[-1])


def _cinna_session(root, **extra):
    return {
        "identifier": "sync_1", "name": "cinna-agent123", "status": "watching",
        "alpha": {"path": str(workspace_dir(root)), "connected": True},
        "beta": {"host": "cinna-agent-agent-123", "connected": True}, **extra,
    }


@pytest.fixture
def sessions(monkeypatch):
    found: list = []
    monkeypatch.setattr(sync_overview, "running_sessions", lambda: found)
    return found


def test_sessions_json(sessions, workspace_root):
    (workspace_root / ".cinna" / "account.json").write_text("{}")
    upsert_agent_registry("agent-123", "https://p", "secret-token", workspace_root)
    sync_state.record_sync("agent-123")
    sessions += [
        _cinna_session(workspace_root, conflicts=[{}], excludedConflicts=2),
        {"identifier": "sync_2", "paused": True, "beta": {"host": "example.org"}},
    ]
    code, out = _json("sync", "sessions")
    assert code == 0 and out["schema"] == 1
    assert out["sessions"][0] == {
        "identifier": "sync_1", "name": "cinna-agent123", "kind": "cinna", "agent_id": "agent-123",
        "agent_name": "test-agent", "platform_url": "https://p", "workspace_path": str(workspace_root),
        "account_root": str(workspace_root), "state": "connected", "mode": "background",
        "last_sync_at": sync_state.last_sync_at("agent-123"), "conflict_count": 3,
        "problems": [], "only_in_container": [],
    }
    other = out["sessions"][1]
    assert (other["kind"], other["state"], other["agent_id"], other["mode"]) == ("other", "paused", None, None)
    assert "secret-token" not in json.dumps(out)


@pytest.mark.parametrize("session, state", [
    ({"paused": True, "lastError": "x"}, "paused"),
    ({"status": "halted-on-root-deletion", "alpha": {"connected": True}, "beta": {"connected": True}}, "error"),
    ({"status": "connecting-beta"}, "connecting"),
    ({"status": "connecting-beta", "lastError": "EOF"}, "error"),
])
def test_states(session, state):
    assert sync_overview.session_state(session) == state


def test_no_daemon_is_an_empty_list_and_a_broken_one_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("MUTAGEN_DATA_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(sync_overview, "_mutagen", lambda *a, **k: pytest.fail("mutagen ran"))
    assert _json("sync", "sessions") == (0, {"result": "ok", "schema": 1, "sessions": []})
    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon" / "daemon.sock").write_text("")
    answers = {"connection timed out (is the daemon running?)": 0, "version mismatch": 1}
    for stderr, code in answers.items():
        monkeypatch.setattr(
            sync_overview, "_mutagen",
            lambda *a, stderr=stderr, **k: SimpleNamespace(returncode=1, stdout="", stderr=stderr),
        )
        assert _json("sync", "sessions")[0] == code
    assert _json("sync", "sessions")[1]["code"] == "mutagen_unavailable"


def test_stop_needs_an_exact_identifier(sessions, workspace_root, monkeypatch):
    sessions.append(_cinna_session(workspace_root))
    ran = []
    monkeypatch.setattr(
        sync_overview, "_mutagen",
        lambda args, timeout: ran.append(args) or SimpleNamespace(returncode=0, stderr=""),
    )
    assert _json("sync", "stop", "cinna-agent123")[1]["code"] == "session_not_found"
    assert not ran
    code, out = _json("sync", "stop", "sync_1")
    assert (code, out) == (0, {"result": "ok", "identifier": "sync_1", "state": "paused"})


def test_synced_agent_row(workspace_root, sample_config):
    ws = workspace_dir(workspace_root)
    (ws / "main.py").write_text("1234567")
    (ws / "logs").mkdir()
    (ws / "logs/l").write_text("123")
    (workspace_root / "fetched").mkdir()
    (workspace_root / "fetched/f").write_text("12")
    sync_scope.save_held(workspace_root, [Held("files/big", 300 * MB)])

    def row(*found, sizes=False):
        return sync_overview.synced_agent(workspace_root, sample_config, list(found), sizes)

    first = row(sizes=True)
    assert first["state"] == "not_syncing" and first["sizes"] == {"workspace": 7, "reclaimable": 5}
    assert first["held_back"] == [{"path": "files/big", "size": 300 * MB}]
    assert row()["sizes"] is None
    assert row(_cinna_session(workspace_root))["state"] == "live"
    assert row(_cinna_session(workspace_root, paused=True))["state"] == "paused"
    attention = row(_cinna_session(workspace_root, conflicts=[{}]))
    assert (attention["state"], attention["detail"]) == ("attention", "1 sync conflict(s)")
