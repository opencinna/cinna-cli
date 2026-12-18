"""Shared test fixtures."""

import os
import tempfile

import pytest
from pathlib import Path

from cinna import config as config_module
from cinna import console as console_module
from cinna import messages_send as messages_send_module
from cinna import sync_session as sync_session_module
from cinna import sync_state as sync_state_module
from cinna.config import CinnaConfig, KnowledgeSource, save_config


def _can_symlink() -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.symlink(tmp, os.path.join(tmp, "link"))
        except OSError:
            return False
    return True


needs_symlinks = pytest.mark.skipif(
    not _can_symlink(), reason="this user may not create symlinks (Windows without developer mode)"
)
needs_posix_modes = pytest.mark.skipif(
    os.name == "nt", reason="Windows has no POSIX file modes: chmod only sets read-only"
)


@pytest.fixture(autouse=True)
def isolate_global_state(tmp_path: Path, monkeypatch):
    """Redirect the per-user registry + shim dir into a tmp path.

    Without this every test would read/write the real ~/.cinna/ state.
    """
    fake_home = tmp_path / "_cinna_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_module, "GLOBAL_STATE_DIR", fake_home)
    monkeypatch.setattr(
        sync_session_module, "MUTAGEN_SSH_DIR", fake_home / "mutagen-ssh"
    )
    yield


@pytest.fixture(autouse=True)
def no_real_mutagen_daemon(monkeypatch):
    """A test that forgets to mock ``_run_mutagen`` must fail, not talk to the
    developer's live daemon. ``test_sync_session_real_mutagen.py`` points this
    at a data directory of its own."""
    monkeypatch.setenv("MUTAGEN_DATA_DIRECTORY", "/dev/null/no-mutagen-in-tests")


REAL_WAKE = sync_session_module.wake
REAL_MEASURE_HELD = sync_session_module.measure_held
REAL_CHECK_UNSTORABLE = sync_session_module.check_unstorable


@pytest.fixture(autouse=True)
def no_platform_calls_from_sync(monkeypatch):
    """Session code wakes the environment and asks for folder sizes first. Tests
    about those two put ``REAL_WAKE`` / ``REAL_MEASURE_HELD`` back."""
    monkeypatch.setattr(sync_session_module, "wake", lambda *_a, **_k: None)
    monkeypatch.setattr(sync_session_module, "measure_held", lambda *_a, **_k: [])
    monkeypatch.setattr(sync_session_module, "check_unstorable", lambda *_a, **_k: None)


@pytest.fixture(autouse=True)
def no_messages_discovery(monkeypatch):
    """The mcp-proxy asks the platform's discovery document whether to offer
    ``messages_send``; tests answer for it (no network). Unreadable by default."""
    monkeypatch.setattr(messages_send_module, "fetch_messages_level", lambda _url: None)


@pytest.fixture(autouse=True)
def reset_console_modes():
    """``--json`` / ``--no-input`` flip process-wide switches; never let one
    test's mode leak into the next."""
    yield
    console_module.set_json_mode(False)
    console_module.set_no_input(False)


@pytest.fixture(autouse=True)
def no_dev_left_open():
    """Starting a session in the foreground marks ``cinna dev`` as open until the
    process ends; never let one test's mark leak into the next."""
    yield
    for agent_id in list(sync_state_module._dev_files):
        sync_state_module.clear_foreground(agent_id)


@pytest.fixture
def sample_config() -> CinnaConfig:
    return CinnaConfig(
        platform_url="https://platform.example.com",
        cli_token="test-token-abc123",
        agent_id="agent-123",
        agent_name="test-agent",
        environment_id="env-456",
        template="python-basic",
        knowledge_sources=[
            KnowledgeSource(id="ks-1", name="docs", topics=["api", "faq"]),
        ],
    )


@pytest.fixture
def workspace_root(tmp_path: Path, sample_config: CinnaConfig) -> Path:
    """Create a workspace root with .cinna/config.json."""
    save_config(sample_config, tmp_path)
    ws = tmp_path / "workspace"
    ws.mkdir()
    return tmp_path
