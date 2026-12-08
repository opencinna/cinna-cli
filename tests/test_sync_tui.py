"""The Paused state of ``cinna dev`` and its resume key."""

import asyncio

from cinna import sync_session
from cinna.sync_tui import SyncApp, _state_pill


def test_paused_pill_names_the_key():
    assert "Paused" in _state_pill({"paused": True}) and "to resume" in _state_pill({"paused": True})


def test_r_resumes_only_a_paused_session(sample_config, workspace_root, monkeypatch):
    calls = []
    monkeypatch.setattr(sync_session, "ensure_session", lambda c, r: calls.append(r))

    async def nothing(self):
        return None

    for name in ("_monitor_loop", "_details_loop", "_refresh_details_once"):
        monkeypatch.setattr(SyncApp, name, nothing)

    async def scenario():
        app = SyncApp(sample_config, "cinna-agent123", {}, workspace_root)
        async with app.run_test() as pilot:
            app._render_sync_tab({"status": "watching"})
            await pilot.press("r")
            assert calls == []
            app._render_sync_tab({"paused": True})
            await pilot.press("r")
            await app.workers.wait_for_complete()
        assert calls == [workspace_root]

    asyncio.run(scenario())
