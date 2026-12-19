"""Tests for the account workspace — `cinna account` / `cinna agent` / exec --agent."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import click
import httpx
import pytest
import respx
from click.testing import CliRunner

from cinna.account import (
    AccountConfig,
    account_config_path,
    find_account_root,
    load_account_config,
    parse_account_setup_input,
    resolve_child_workspace,
    save_account_config,
)
from cinna import console
from cinna.client import AccountClient
from cinna.config import CinnaConfig, lookup_agent_registry, save_config, upsert_agent_registry
from cinna.errors import AuthenticationError, CodedRefusal, PlatformError
from cinna.main import cli


@pytest.fixture(autouse=True)
def no_real_sync_session(monkeypatch):
    """`cinna agent sync` now starts the Mutagen session; never let a test
    reach the real daemon. The tests of that step call it explicitly."""
    monkeypatch.setattr(
        "cinna.account._establish_sync_session", lambda *a, **k: True
    )


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def account_cfg() -> AccountConfig:
    return AccountConfig(
        platform_url="https://platform.example.com",
        frontend_url="https://ui.example.com",
        account_token="account-token-abc",
        machine_name="laptop",
    )


@pytest.fixture
def account_root(tmp_path: Path, account_cfg: AccountConfig) -> Path:
    """An account workspace root with .cinna/account.json + agents/."""
    root = tmp_path / "my-cinna"
    root.mkdir()
    save_account_config(account_cfg, root)
    (root / "agents").mkdir()
    return root


def make_child_workspace(
    account_root: Path,
    name: str = "CRM Agent",
    agent_id: str = "agent-123",
    cli_token: str = "child-token-xyz",
    cli_token_id: str | None = "tok-id-1",
) -> tuple[Path, CinnaConfig]:
    """Materialize a fake synced child workspace under agents/."""
    from cinna.bootstrap import normalize_agent_dir_name

    ws = account_root / "agents" / normalize_agent_dir_name(name)
    ws.mkdir(parents=True)
    config = CinnaConfig(
        platform_url="https://platform.example.com",
        cli_token=cli_token,
        agent_id=agent_id,
        agent_name=name,
        environment_id="env-1",
        template="general-env",
        frontend_url="https://ui.example.com",
        cli_token_id=cli_token_id,
    )
    save_config(config, ws)
    upsert_agent_registry(
        agent_id, config.platform_url, cli_token, ws, frontend_url=config.frontend_url
    )
    return ws, config


# --- parse_account_setup_input ---


def test_parse_account_full_curl_command():
    raw = "curl -sL http://localhost:8000/api/cli-setup/account/TOK-abc123 | python3 -"
    url, token = parse_account_setup_input(raw)
    assert url == "http://localhost:8000/api"
    assert token == "TOK-abc123"


def test_parse_account_url_only():
    raw = "https://app.example.com/api/cli-setup/account/tok_abc"
    url, token = parse_account_setup_input(raw)
    assert url == "https://app.example.com/api"
    assert token == "tok_abc"


def test_parse_account_url_with_quotes():
    url, token = parse_account_setup_input("'https://h.example/api/cli-setup/account/t1'")
    assert url == "https://h.example/api"
    assert token == "t1"


def test_parse_account_raw_token_with_env(monkeypatch):
    monkeypatch.setenv("CINNA_PLATFORM_URL", "https://app.example.com")
    url, token = parse_account_setup_input("tok_abc123")
    assert url == "https://app.example.com"
    assert token == "tok_abc123"


def test_parse_account_raw_token_without_env(monkeypatch):
    monkeypatch.delenv("CINNA_PLATFORM_URL", raising=False)
    with pytest.raises(Exception, match="Cannot determine platform URL"):
        parse_account_setup_input("tok_abc123")


def test_parse_account_rejects_per_agent_url():
    """A per-agent setup URL (no /account/) must not be silently accepted."""
    with pytest.raises(Exception, match="Could not parse account setup URL"):
        parse_account_setup_input("https://h.example/api/cli-setup/tok_abc")


# --- default_account_dir_name ---


@pytest.mark.parametrize(
    "platform_url,expected",
    [
        ("https://demo-core.opencinna.io", "demo-core_opencinna_io"),
        ("https://demo-core.opencinna.io/api", "demo-core_opencinna_io"),
        ("http://localhost:8000/api", "localhost"),
        ("https://user:pass@app.example.com:443", "app_example_com"),
        ("", "my-cinna"),
    ],
)
def test_default_account_dir_name(platform_url, expected):
    from cinna.account import default_account_dir_name

    assert default_account_dir_name(platform_url) == expected


# --- account config I/O ---


def test_account_config_roundtrip_and_perms(tmp_path, account_cfg):
    save_account_config(account_cfg, tmp_path)
    path = account_config_path(tmp_path)
    assert path.is_file()
    if os.name != "nt":  # no POSIX modes there
        assert (path.stat().st_mode & 0o777) == 0o600
    assert load_account_config(tmp_path) == account_cfg


def test_find_account_root_walks_up(account_root):
    nested = account_root / "agents" / "deep" / "dir"
    nested.mkdir(parents=True)
    assert find_account_root(nested) == account_root


def test_find_account_root_not_found(tmp_path):
    from cinna.errors import AccountConfigNotFoundError

    with pytest.raises(AccountConfigNotFoundError):
        find_account_root(tmp_path)


# --- context package fixture ---


def make_context_tarball(members: dict[str, str] | None = None) -> bytes:
    """Build an in-memory gzip tarball mimicking the context package
    (all members under a top-level ``context/`` prefix unless overridden)."""
    import io
    import tarfile

    if members is None:
        members = {
            "context/README.md": "# Context index\n",
            "context/platform/README.md": "# Feature map\n",
            "context/api_reference/README.md": "# API reference\n",
            "context/examples/platform_helper.py": "print('hello')\n",
        }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in members.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# --- cinna account setup ---


@patch("cinna.account.AccountClient")
@patch("cinna.account.httpx.post")
def test_account_setup_creates_workspace(
    mock_post, mock_client_cls, runner, tmp_path, monkeypatch
):
    """`cinna account setup` exchanges the token and writes account.json,
    agents/, the orchestrator CLAUDE.md, and the context/ package."""
    monkeypatch.chdir(tmp_path)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.return_value = make_context_tarball()

    captured: dict = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {
                "account_token": "account-jwt-once",
                "platform_url": "https://platform.example.com",
                "frontend_url": "https://ui.example.com",
                "machine_name": "laptop",
            }

    def fake_post(url, json=None, timeout=None):
        captured["url"] = url
        captured["body"] = json
        return FakeResponse()

    mock_post.side_effect = fake_post

    result = runner.invoke(
        cli,
        [
            "account",
            "setup",
            "https://platform.example.com/api/cli-setup/account/SETUPTOK",
            "--name",
            "laptop",
        ],
    )
    assert result.exit_code == 0, result.output

    # Exchange hit the account endpoint with the machine name.
    assert captured["url"] == (
        "https://platform.example.com/api/cli-setup/account/SETUPTOK"
    )
    assert captured["body"]["machine_name"] == "laptop"

    # No --dir given → folder name defaults to the normalized platform domain.
    root = tmp_path / "platform_example_com"
    cfg = load_account_config(root)
    assert cfg.account_token == "account-jwt-once"
    assert cfg.platform_url == "https://platform.example.com"
    assert cfg.frontend_url == "https://ui.example.com"
    assert cfg.machine_name == "laptop"
    if os.name != "nt":  # no POSIX modes there
        assert (account_config_path(root).stat().st_mode & 0o777) == 0o600
    assert (root / "agents").is_dir()
    assert "Account Workspace" in (root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "cinna account agents" in result.output

    # Pre-approved-tools config: Bash(cinna:*) so cinna commands don't prompt,
    # plus auto-approval of the cinna-managed .mcp.json servers.
    settings = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["permissions"]["allow"] == [
        "Bash(cinna:*)",
        "mcp__platform-knowledge",
    ]
    assert settings["enableAllProjectMcpServers"] is True
    # A8: the person-only artifact verbs are denied to Claude Code.
    assert settings["permissions"]["deny"] == [
        "Bash(cinna artifacts share:*)",
        "Bash(cinna artifacts link create:*)",
    ]

    # Knowledge MCP proxy wiring (.mcp.json / opencode.json) in account mode.
    mcp = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))
    proxy = mcp["mcpServers"]["platform-knowledge"]
    assert proxy["command"] == "cinna"
    assert proxy["args"] == ["mcp-proxy"]
    assert proxy["env"]["CINNA_ACCOUNT_CONFIG"] == ".cinna/account.json"
    opencode = json.loads((root / "opencode.json").read_text(encoding="utf-8"))
    oc_proxy = opencode["mcp"]["platform-knowledge"]
    assert oc_proxy["command"] == ["cinna", "mcp-proxy"]
    assert oc_proxy["environment"]["CINNA_ACCOUNT_CONFIG"] == ".cinna/account.json"

    # Context package extracted under context/.
    mock_client.download_context_package.assert_called_once()
    assert (root / "context" / "README.md").read_text(encoding="utf-8") == "# Context index\n"
    assert (root / "context" / "platform" / "README.md").is_file()
    assert (root / "context" / "api_reference" / "README.md").is_file()
    assert (root / "context" / "examples" / "platform_helper.py").is_file()
    assert "Context package installed" in result.output


@patch("cinna.account.httpx.post")
def test_account_setup_surfaces_backend_error(mock_post, runner, tmp_path, monkeypatch):
    """400s from the exchange (expired / used / kind mismatch) surface the
    backend detail verbatim and create nothing locally."""
    monkeypatch.chdir(tmp_path)

    class FakeResponse:
        status_code = 400
        text = ""

        def json(self):
            return {"detail": "Setup token has already been used"}

    mock_post.return_value = FakeResponse()

    result = runner.invoke(
        cli,
        [
            "account",
            "setup",
            "https://platform.example.com/api/cli-setup/account/USEDTOK",
            "--name",
            "laptop",
        ],
    )
    assert result.exit_code != 0
    assert "Setup token has already been used" in result.output
    assert not (tmp_path / "my-cinna").exists()


@patch("cinna.account.httpx.post")
def test_account_setup_refuses_existing_workspace(
    mock_post, runner, tmp_path, account_cfg, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "my-cinna"
    root.mkdir()
    save_account_config(account_cfg, root)

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {
                "account_token": "t",
                "platform_url": "https://platform.example.com",
                "frontend_url": "https://ui.example.com",
                "machine_name": "laptop",
            }

    mock_post.return_value = FakeResponse()

    result = runner.invoke(
        cli,
        [
            "account",
            "setup",
            "https://platform.example.com/api/cli-setup/account/TOK",
            "--name",
            "laptop",
            "--dir",
            "my-cinna",
        ],
    )
    assert result.exit_code != 0
    assert "already contains a cinna account workspace" in result.output
    # The single-use setup token must not be burned on a doomed setup.
    mock_post.assert_not_called()


@patch("cinna.account.AccountClient")
@patch("cinna.account.httpx.post")
def test_account_setup_continues_on_context_failure(
    mock_post, mock_client_cls, runner, tmp_path, monkeypatch
):
    """A failed context-package download must not fail setup — the workspace
    is functional without it."""
    import httpx

    monkeypatch.chdir(tmp_path)

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {
                "account_token": "account-jwt-once",
                "platform_url": "https://platform.example.com",
                "frontend_url": "https://ui.example.com",
                "machine_name": "laptop",
            }

    mock_post.return_value = FakeResponse()
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.side_effect = httpx.ConnectError(
        "connection refused"
    )

    result = runner.invoke(
        cli,
        [
            "account",
            "setup",
            "https://platform.example.com/api/cli-setup/account/TOK",
            "--name",
            "laptop",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Context package download failed" in result.output
    assert "refresh-context" in result.output

    # The workspace itself is fully materialized (domain-derived default dir).
    root = tmp_path / "platform_example_com"
    assert load_account_config(root).account_token == "account-jwt-once"
    assert (root / "agents").is_dir()
    assert (root / "CLAUDE.md").is_file()
    assert not (root / "context").exists()


@patch("cinna.account.AccountClient")
@patch("cinna.account.httpx.post")
def test_account_setup_explicit_dir_overrides_domain_default(
    mock_post, mock_client_cls, runner, tmp_path, monkeypatch
):
    """An explicit ``--dir`` wins over the domain-derived default."""
    monkeypatch.chdir(tmp_path)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.return_value = make_context_tarball()

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {
                "account_token": "account-jwt-once",
                "platform_url": "https://platform.example.com",
                "frontend_url": "https://ui.example.com",
                "machine_name": "laptop",
            }

    mock_post.return_value = FakeResponse()

    result = runner.invoke(
        cli,
        [
            "account",
            "setup",
            "https://platform.example.com/api/cli-setup/account/TOK",
            "--name",
            "laptop",
            "--dir",
            "my-custom-folder",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "my-custom-folder" / ".cinna" / "account.json").is_file()
    assert not (tmp_path / "platform_example_com").exists()


# --- cinna account refresh-context ---


@patch("cinna.account.AccountClient")
def test_refresh_context_replaces_tree(
    mock_client_cls, runner, account_root, monkeypatch
):
    """refresh-context removes the old context/ tree and extracts fresh."""
    monkeypatch.chdir(account_root)

    # Stale tree with a file the fresh package no longer ships.
    stale = account_root / "context"
    (stale / "platform").mkdir(parents=True)
    (stale / "README.md").write_text("# OLD index\n")
    (stale / "stale-file.md").write_text("obsolete\n")

    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.return_value = make_context_tarball()

    result = runner.invoke(cli, ["account", "refresh-context"])
    assert result.exit_code == 0, result.output
    assert "Context package installed" in result.output

    assert (account_root / "context" / "README.md").read_text(encoding="utf-8") == "# Context index\n"
    assert not (account_root / "context" / "stale-file.md").exists()
    assert (account_root / "context" / "examples" / "platform_helper.py").is_file()

    # refresh-context also regenerates the orchestrator CLAUDE.md from the
    # bundled template, so a CLI upgrade's new commands reach existing
    # workspaces without a full re-setup.
    claude_md = (account_root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Orchestrator CLAUDE.md regenerated" in result.output
    assert "cinna account user-workspace list" in claude_md
    assert "cinna agent-api enable" in claude_md


@patch("cinna.account.AccountClient")
def test_refresh_context_regenerates_child_agent_claude_md(
    mock_client_cls, runner, account_root, monkeypatch
):
    """refresh-context re-renders each synced agent's per-agent CLAUDE.md from
    the bundled template, so a CLI upgrade's new guidance reaches existing
    child workspaces too — not just the orchestrator one."""
    monkeypatch.chdir(account_root)

    child, _cfg = make_child_workspace(account_root, name="CRM Agent")
    # A stale CLAUDE.md predating the template update.
    (child / "CLAUDE.md").write_text("# OLD per-agent guide\n")

    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.return_value = make_context_tarball()

    result = runner.invoke(cli, ["account", "refresh-context"])
    assert result.exit_code == 0, result.output
    assert "Regenerated CLAUDE.md for 1 synced agent workspace" in result.output

    regenerated = (child / "CLAUDE.md").read_text(encoding="utf-8")
    assert "# OLD per-agent guide" not in regenerated
    assert "# Agent: CRM Agent" in regenerated
    # The freshly-shipped guidance (talking to the agent to test it) is present.
    assert "cinna chat" in regenerated

    # The companion human-testing guide reaches both the account root and every
    # synced child workspace.
    assert (account_root / "CHAT_TESTING.md").is_file()
    assert (child / "CHAT_TESTING.md").is_file()


@patch("cinna.account.AccountClient")
def test_refresh_context_failure_preserves_old_tree(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The old tree is only removed after a successful download — a failed
    refresh warns and leaves the previous context/ intact."""
    import httpx

    monkeypatch.chdir(account_root)
    stale = account_root / "context"
    stale.mkdir()
    (stale / "README.md").write_text("# OLD index\n")

    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.side_effect = httpx.ConnectError("boom")

    result = runner.invoke(cli, ["account", "refresh-context"])
    assert result.exit_code == 0, result.output
    assert "Context package download failed" in result.output
    assert (account_root / "context" / "README.md").read_text(encoding="utf-8") == "# OLD index\n"


@patch("cinna.account.AccountClient")
def test_refresh_context_self_heals_claude_settings(
    mock_client_cls, runner, account_root, monkeypatch
):
    """refresh-context creates .claude/settings.json if it's missing."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.return_value = make_context_tarball()

    assert not (account_root / ".claude" / "settings.json").exists()
    result = runner.invoke(cli, ["account", "refresh-context"])
    assert result.exit_code == 0, result.output

    settings = json.loads((account_root / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["permissions"]["allow"] == [
        "Bash(cinna:*)",
        "mcp__platform-knowledge",
    ]
    assert settings["enableAllProjectMcpServers"] is True


@patch("cinna.account.AccountClient")
def test_refresh_context_preserves_user_claude_settings(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A user-edited .claude/settings.json is never clobbered by refresh."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.return_value = make_context_tarball()

    claude_dir = account_root / ".claude"
    claude_dir.mkdir()
    custom = {"permissions": {"allow": ["Bash(cinna:*)", "Bash(git:*)"]}}
    (claude_dir / "settings.json").write_text(json.dumps(custom))

    result = runner.invoke(cli, ["account", "refresh-context"])
    assert result.exit_code == 0, result.output
    # The user's extra permission survives; only the artifact deny rules join.
    settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["permissions"]["allow"] == ["Bash(cinna:*)", "Bash(git:*)"]
    assert settings["permissions"]["deny"] == [
        "Bash(cinna artifacts share:*)",
        "Bash(cinna artifacts link create:*)",
    ]
    assert set(settings) == {"permissions"}

    # A second refresh changes nothing.
    before = (claude_dir / "settings.json").read_text(encoding="utf-8")
    assert runner.invoke(cli, ["account", "refresh-context"]).exit_code == 0
    assert (claude_dir / "settings.json").read_text(encoding="utf-8") == before


def test_refresh_context_outside_account_workspace(runner, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["account", "refresh-context"])
    assert result.exit_code != 0
    assert "Not in a cinna account workspace" in result.output


@patch("cinna.account.AccountClient")
def test_context_extraction_rejects_malicious_members(
    mock_client_cls, account_root, account_cfg
):
    """Absolute and traversal member names are skipped (reuses the workspace
    clone's safe extractor); safe members still extract."""
    from cinna.account import _install_context_package

    evil_outside = account_root.parent / "evil.txt"
    malicious = make_context_tarball(
        {
            "../evil.txt": "escaped\n",
            "/abs.txt": "absolute\n",
            "context/README.md": "# safe\n",
        }
    )
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.download_context_package.return_value = malicious

    ok = _install_context_package(account_cfg, account_root)
    assert ok is True

    assert (account_root / "context" / "README.md").read_text(encoding="utf-8") == "# safe\n"
    assert not evil_outside.exists()
    assert not (account_root / "evil.txt").exists()
    assert not (account_root / "abs.txt").exists()
    assert not Path("/abs.txt").exists()


# --- knowledge MCP proxy wiring ---


def test_write_account_mcp_config_wires_account_mode(account_root):
    """`_write_account_mcp_config` writes .mcp.json + opencode.json pointing the
    proxy at account.json via CINNA_ACCOUNT_CONFIG (account-mode knowledge tool)."""
    from cinna.account import _write_account_mcp_config

    _write_account_mcp_config(account_root)

    # Relative path (anchored at the workspace folder) so the folder is portable.
    expected_cfg = ".cinna/account.json"

    mcp = json.loads((account_root / ".mcp.json").read_text(encoding="utf-8"))
    proxy = mcp["mcpServers"]["platform-knowledge"]
    assert proxy["command"] == "cinna"
    assert proxy["args"] == ["mcp-proxy"]
    assert proxy["env"]["CINNA_ACCOUNT_CONFIG"] == expected_cfg

    opencode = json.loads((account_root / "opencode.json").read_text(encoding="utf-8"))
    oc = opencode["mcp"]["platform-knowledge"]
    assert oc["type"] == "local"
    assert oc["command"] == ["cinna", "mcp-proxy"]
    assert oc["enabled"] is True
    assert oc["environment"]["CINNA_ACCOUNT_CONFIG"] == expected_cfg


def test_refresh_context_regenerates_mcp_config(account_root, account_cfg):
    """`cinna account refresh-context` self-heals the MCP wiring so a CLI
    upgrade reaches existing account workspaces."""
    from cinna.account import run_account_refresh_context

    # Simulate a workspace set up before the MCP wiring shipped.
    assert not (account_root / ".mcp.json").exists()

    with patch("cinna.account.find_account_root", return_value=account_root), patch(
        "cinna.account._install_context_package", return_value=True
    ):
        run_account_refresh_context()

    assert (account_root / ".mcp.json").is_file()
    mcp = json.loads((account_root / ".mcp.json").read_text(encoding="utf-8"))
    assert "platform-knowledge" in mcp["mcpServers"]


def test_mcp_proxy_account_mode_builds_account_server(account_root, monkeypatch):
    """`run_mcp_proxy` in account mode (CINNA_ACCOUNT_CONFIG set) loads the
    account config and builds a platform-knowledge server — never touching the
    per-agent CINNA_CONFIG path."""
    from cinna import mcp_proxy

    monkeypatch.setenv("CINNA_ACCOUNT_CONFIG", str(account_config_path(account_root)))
    monkeypatch.delenv("CINNA_CONFIG", raising=False)

    captured: dict = {}

    def fake_account_server(cfg, **_kw):
        captured["account_cfg"] = cfg
        return object()

    def boom(*a, **k):  # per-agent path must not run
        raise AssertionError("per-agent create_mcp_server called in account mode")

    async def fake_run():
        captured["served"] = True

    monkeypatch.setattr(mcp_proxy, "create_account_mcp_server", fake_account_server)
    monkeypatch.setattr(mcp_proxy, "create_mcp_server", boom)
    # Avoid spinning up a real stdio transport — replace asyncio.run.
    monkeypatch.setattr(mcp_proxy.asyncio, "run", lambda coro: coro.close())

    mcp_proxy.run_mcp_proxy()

    assert captured["account_cfg"].account_token == account_cfg_token(account_root)
    assert captured["account_cfg"].platform_url == "https://platform.example.com"


def account_cfg_token(account_root: Path) -> str:
    return load_account_config(account_root).account_token


# --- move-tolerant proxy context resolution ---


def test_proxy_context_relative_path_resolved_from_cwd(account_root, monkeypatch):
    """A relative CINNA_ACCOUNT_CONFIG resolves against the launch cwd (the
    workspace folder MCP clients cd into) — the portable form newer configs write."""
    from cinna.mcp_proxy import _resolve_proxy_context

    monkeypatch.chdir(account_root)
    monkeypatch.setenv("CINNA_ACCOUNT_CONFIG", ".cinna/account.json")
    monkeypatch.delenv("CINNA_CONFIG", raising=False)

    mode, root = _resolve_proxy_context()
    assert mode == "account"
    assert root == account_root.resolve()


def test_proxy_context_stale_absolute_path_heals_via_cwd(account_root, monkeypatch):
    """A stale absolute CINNA_ACCOUNT_CONFIG (folder moved) falls back to walking
    up from cwd, so an unregenerated legacy config keeps working after a move."""
    from cinna.mcp_proxy import _resolve_proxy_context

    monkeypatch.chdir(account_root)
    monkeypatch.setenv(
        "CINNA_ACCOUNT_CONFIG", "/old/location/my-cinna/.cinna/account.json"
    )
    monkeypatch.delenv("CINNA_CONFIG", raising=False)

    mode, root = _resolve_proxy_context()
    assert mode == "account"
    assert root == account_root.resolve()


def test_proxy_context_autodetects_nearest_cinna_without_env(account_root, monkeypatch):
    """With no env hint, the proxy auto-detects the nearest .cinna/ from cwd."""
    from cinna.mcp_proxy import _resolve_proxy_context

    monkeypatch.chdir(account_root)
    monkeypatch.delenv("CINNA_ACCOUNT_CONFIG", raising=False)
    monkeypatch.delenv("CINNA_CONFIG", raising=False)

    mode, root = _resolve_proxy_context()
    assert mode == "account"
    assert root == account_root.resolve()


# --- cinna account agents ---


AGENTS_LISTING = {
    "count": 3,
    "data": [
        {
            "id": "agent-123",
            "name": "CRM Agent",
            "description": "crm",
            "can_build": True,
            "is_foreign_install": False,
            "has_active_environment": True,
        },
        {
            "id": "agent-456",
            "name": "Installed Bundle",
            "description": None,
            "can_build": False,
            "is_foreign_install": True,
            "has_active_environment": False,
        },
        {
            "id": "agent-789",
            "name": "HR Manager Agent",
            "description": None,
            "can_build": True,
            "is_foreign_install": False,
            "has_active_environment": False,
        },
    ],
}


@patch("cinna.account.AccountClient")
def test_account_agents_renders_table(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    # One agent already synced locally.
    make_child_workspace(account_root, name="CRM Agent", agent_id="agent-123")

    result = runner.invoke(cli, ["account", "agents"])
    assert result.exit_code == 0, result.output
    assert "CRM Agent" in result.output
    assert "agent-123" in result.output
    assert "can build" in result.output
    assert "foreign install" in result.output
    assert "agents/crm-agent/" in result.output
    assert "not synced" in result.output


@patch("cinna.account.AccountClient")
def test_account_agents_flags_publisher_install(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A publisher install is called out — it decides where a fix must land."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = {
        "count": 1,
        "data": [
            {
                "id": "agent-pub",
                "name": "CRM Agent",
                "can_build": True,
                "is_foreign_install": False,
                "is_publisher_install": True,
                "has_active_environment": True,
            }
        ],
    }

    result = runner.invoke(cli, ["account", "agents"])

    assert result.exit_code == 0, result.output
    assert "publisher install" in result.output


@patch("cinna.account.AccountClient")
def test_account_agents_outside_account_workspace(
    mock_client_cls, runner, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["account", "agents"])
    assert result.exit_code != 0
    assert "Not in a cinna account workspace" in result.output
    mock_client_cls.assert_not_called()


# Listing with per-row workspace ids for the workspace-scoping tests.
_WS_AGENTS_LISTING = {
    "count": 3,
    "data": [
        {
            "id": "agent-eng-1",
            "name": "Eng Alpha",
            "user_workspace_id": "ws-eng",
            "can_build": True,
            "is_foreign_install": False,
            "has_active_environment": True,
        },
        {
            "id": "agent-eng-2",
            "name": "Eng Beta",
            "user_workspace_id": "ws-eng",
            "can_build": True,
            "is_foreign_install": False,
            "has_active_environment": False,
        },
        {
            "id": "agent-default-1",
            "name": "Loose Agent",
            "user_workspace_id": None,
            "can_build": True,
            "is_foreign_install": False,
            "has_active_environment": False,
        },
    ],
}


def _save_cfg_with_workspace(account_root, ws_id, ws_name):
    """Persist an account config bound to a given active workspace."""
    save_account_config(
        AccountConfig(
            platform_url="https://platform.example.com",
            frontend_url="https://ui.example.com",
            account_token="account-token-abc",
            machine_name="laptop",
            user_workspace_id=ws_id,
            user_workspace_name=ws_name,
        ),
        account_root,
    )


@patch("cinna.account.AccountClient")
def test_account_agents_scoped_to_active_workspace(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Default listing is scoped to the active workspace; header names it."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    _save_cfg_with_workspace(account_root, "ws-eng", "Engineering")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = _WS_AGENTS_LISTING

    result = runner.invoke(cli, ["account", "agents"])
    assert result.exit_code == 0, result.output
    assert "workspace: Engineering" in result.output
    assert "2 of 3 accessible" in result.output
    assert "Eng Alpha" in result.output
    assert "Eng Beta" in result.output
    # The Default-workspace agent is hidden under the scoped view.
    assert "Loose Agent" not in result.output


@patch("cinna.account.AccountClient")
def test_account_agents_all_flag_shows_every_workspace(
    mock_client_cls, runner, account_root, monkeypatch
):
    """--all ignores the active workspace and lists every agent."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    _save_cfg_with_workspace(account_root, "ws-eng", "Engineering")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = _WS_AGENTS_LISTING

    result = runner.invoke(cli, ["account", "agents", "--all"])
    assert result.exit_code == 0, result.output
    assert "all agents" in result.output
    assert "Eng Alpha" in result.output
    assert "Loose Agent" in result.output


@patch("cinna.account.AccountClient")
def test_account_agents_default_workspace_scope(
    mock_client_cls, runner, account_root, monkeypatch
):
    """With no active workspace, the scope is the Default (unassigned) set."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    # account_root fixture already wrote a Default (no-workspace) config.
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = _WS_AGENTS_LISTING

    result = runner.invoke(cli, ["account", "agents"])
    assert result.exit_code == 0, result.output
    assert "Default (unassigned)" in result.output
    assert "Loose Agent" in result.output
    assert "Eng Alpha" not in result.output


@patch("cinna.account.AccountClient")
def test_account_agents_empty_active_workspace(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An active workspace with no agents prints a helpful hint, not a table."""
    monkeypatch.chdir(account_root)
    _save_cfg_with_workspace(account_root, "ws-empty", "Empty WS")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = _WS_AGENTS_LISTING

    result = runner.invoke(cli, ["account", "agents"])
    assert result.exit_code == 0, result.output
    assert "No agents in workspace 'Empty WS'" in result.output
    assert "--all" in result.output


# --- cinna account status ---


def test_context_package_status_classification(account_cfg, account_root):
    """current / stale / unknown / unreachable — the four states status reports."""
    from unittest.mock import MagicMock

    from cinna.account import context_package_status, local_context_package_version

    client = MagicMock()
    client.get_context_package_version.return_value = "v2"

    # No context/ tree at all: nothing stamped locally.
    assert local_context_package_version(account_root) is None
    assert context_package_status(account_cfg, account_root, client=client)[0] == (
        "unknown"
    )

    (account_root / "context").mkdir()
    (account_root / "context" / "VERSION").write_text("v1\n")
    assert context_package_status(account_cfg, account_root, client=client)[0] == "stale"

    (account_root / "context" / "VERSION").write_text("v2\n")
    assert context_package_status(account_cfg, account_root, client=client)[0] == (
        "current"
    )

    # A backend that predates the route (None) is unreachable, not stale.
    client.get_context_package_version.return_value = None
    assert context_package_status(account_cfg, account_root, client=client)[0] == (
        "unreachable"
    )

    client.get_context_package_version.side_effect = RuntimeError("offline")
    assert context_package_status(account_cfg, account_root, client=client)[0] == (
        "unreachable"
    )


@patch("cinna.account.AccountClient")
@patch("cinna.account.probe_account_token")
def test_account_status_reports_stale_context_package(
    mock_probe, mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "200")
    mock_probe.return_value = "valid"
    (account_root / "context").mkdir()
    (account_root / "context" / "VERSION").write_text("old\n")
    mock_client_cls.return_value.__enter__.return_value.get_context_package_version.return_value = "new"

    result = runner.invoke(cli, ["account", "status"])

    assert result.exit_code == 0, result.output
    assert "Context package" in result.output
    assert "out of date" in result.output


@patch("cinna.account.probe_account_token")
def test_account_status_valid_token(mock_probe, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_probe.return_value = "valid"
    make_child_workspace(account_root)

    result = runner.invoke(cli, ["account", "status"])
    assert result.exit_code == 0, result.output
    assert "https://platform.example.com" in result.output
    assert "laptop" in result.output
    assert "valid token" in result.output
    # Synced agents now render as a table with per-agent details.
    assert "Synced agents" in result.output
    assert "CRM Agent" in result.output
    assert "general-env" in result.output
    assert str(Path("agents/crm-agent")) in result.output


@patch("cinna.account.probe_account_token")
def test_account_status_expired_token(mock_probe, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_probe.return_value = "expired"

    result = runner.invoke(cli, ["account", "status"])
    assert result.exit_code == 0, result.output
    assert "expired token" in result.output


def test_probe_account_token_classification(account_cfg, monkeypatch):
    import httpx

    class FakeResponse:
        def __init__(self, status_code):
            self.status_code = status_code

    responses = {}

    def fake_get(url, headers=None, timeout=None, follow_redirects=True):
        assert url == "https://platform.example.com/api/v1/cli/account/agents"
        assert headers["Authorization"] == "Bearer account-token-abc"
        result = responses["next"]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(httpx, "get", fake_get)

    from cinna.account import probe_account_token

    responses["next"] = FakeResponse(200)
    assert probe_account_token(account_cfg) == "valid"
    responses["next"] = FakeResponse(401)
    assert probe_account_token(account_cfg) == "expired"
    responses["next"] = RuntimeError("boom")
    assert probe_account_token(account_cfg) == "unreachable"


# --- cinna agent sync ---


MINT_RESPONSE = {
    "token": "child-jwt-shown-once",
    "id": "tok-uuid-1",
    "agent_id": "agent-789",
    "owner_id": "user-1",
    "prefix": "child-jwt-sh",
    "expires_at": "2026-06-18T00:00:00Z",
    "agent_name": "HR Manager Agent",
    "environment_id": "env-789",
    "template": "general-env",
    "frontend_url": "https://ui.example.com",
    "knowledge_sources": [],
}


@patch("cinna.account.PlatformClient")
@patch("cinna.account.provision_workspace")
@patch("cinna.account.AccountClient")
def test_agent_sync_mints_and_bootstraps(
    mock_client_cls, mock_provision, mock_platform, runner, account_root, monkeypatch
):
    """`cinna agent sync` mints a child token then delegates to the standard
    per-agent bootstrap writer (config + registry + provisioning)."""
    from cinna.config import load_config

    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.mint_agent_token.return_value = MINT_RESPONSE
    # Per-agent client only used to discover git coordinates here — not versioned.
    mock_platform.return_value.get_git_coordinates.return_value = {"vcs_enabled": False}

    result = runner.invoke(cli, ["agent", "sync", "HR Manager Agent"])
    assert result.exit_code == 0, result.output

    # Mint hit the resolved agent with the account machine name.
    mock_client.mint_agent_token.assert_called_once()
    (agent_id, machine_name, _machine_info) = mock_client.mint_agent_token.call_args[0]
    assert agent_id == "agent-789"
    assert machine_name == "laptop"

    # Model-A nested layout: agents/<slug>/<subdir>/ with the minted token.
    ws = account_root / "agents" / "hr-manager-agent" / "hr-manager-agent"
    config = load_config(ws)
    assert config.cli_token == "child-jwt-shown-once"
    assert config.cli_token_id == "tok-uuid-1"
    assert config.agent_id == "agent-789"
    assert config.agent_name == "HR Manager Agent"
    assert config.environment_id == "env-789"
    assert config.template == "general-env"
    assert config.platform_url == "https://platform.example.com"
    assert config.frontend_url == "https://ui.example.com"

    # Registry entry — `cinna list` and the SSH shim keep working.
    entry = lookup_agent_registry("agent-789")
    assert entry is not None
    assert entry["cli_token"] == "child-jwt-shown-once"
    assert entry["workspace_path"] == str(ws)

    # Bootstrap delegation: the shared provisioning path ran on this workspace.
    mock_provision.assert_called_once()
    _client_arg, config_arg, root_arg = mock_provision.call_args[0]
    assert config_arg.agent_id == "agent-789"
    assert root_arg == ws

    assert f"cd {Path('agents/hr-manager-agent/hr-manager-agent')}/" in result.output


@patch("cinna.account.PlatformClient")
@patch("cinna.account.provision_workspace")
@patch("cinna.account.AccountClient")
def test_agent_sync_resolves_by_id_and_slug(
    mock_client_cls, mock_provision, mock_platform, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.mint_agent_token.return_value = MINT_RESPONSE
    mock_platform.return_value.get_git_coordinates.return_value = {"vcs_enabled": False}

    result = runner.invoke(cli, ["agent", "sync", "hr-manager-agent"])
    assert result.exit_code == 0, result.output
    assert mock_client.mint_agent_token.call_args[0][0] == "agent-789"


@patch("cinna.account.provision_workspace")
@patch("cinna.account.AccountClient")
def test_agent_sync_unknown_agent(
    mock_client_cls, mock_provision, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(cli, ["agent", "sync", "nope"])
    assert result.exit_code != 0
    assert "No accessible agent matches 'nope'" in result.output
    mock_client.mint_agent_token.assert_not_called()
    mock_provision.assert_not_called()


@patch("cinna.account.provision_workspace")
@patch("cinna.account.AccountClient")
def test_agent_sync_surfaces_mint_403_verbatim(
    mock_client_cls, mock_provision, runner, account_root, monkeypatch
):
    """Foreign installs etc. are rejected by the backend — the CLI surfaces
    the 403 detail verbatim instead of pre-judging client-side."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.mint_agent_token.side_effect = PlatformError(
        403,
        "This is an installed bundle; its workspace is publisher-managed "
        "and can't be synced for local development.",
    )

    result = runner.invoke(cli, ["agent", "sync", "Installed Bundle"])
    assert result.exit_code != 0
    assert "publisher-managed" in result.output
    mock_provision.assert_not_called()


@patch("cinna.account.provision_workspace")
@patch("cinna.account.AccountClient")
def test_agent_sync_refuses_already_synced(
    mock_client_cls, mock_provision, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    make_child_workspace(account_root, name="CRM Agent", agent_id="agent-123")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(cli, ["agent", "sync", "CRM Agent"])
    assert result.exit_code != 0
    assert "already a synced workspace" in result.output
    mock_client.mint_agent_token.assert_not_called()


# --- cinna agent unsync ---


@patch("cinna.account.AccountClient")
@patch("cinna.account.sync_session.end_session")
def test_agent_unsync_revokes_and_disconnects(
    mock_end, mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    ws, config = make_child_workspace(account_root)
    # Generated files + a user file that must survive.
    (ws / "CLAUDE.md").write_text("generated")
    (ws / "BUILDING_AGENT.md").write_text("generated")
    (ws / "mutagen.yml").write_text("generated")
    (ws / "workspace" / "scripts").mkdir(parents=True)
    (ws / "workspace" / "scripts" / "main.py").write_text("print('keep me')")

    mock_client = mock_client_cls.return_value.__enter__.return_value

    result = runner.invoke(cli, ["agent", "unsync", "crm-agent"], input="y\n")
    assert result.exit_code == 0, result.output

    mock_end.assert_called_once()
    mock_client.revoke_child_token.assert_called_once_with("tok-id-1")

    # Disconnect-equivalent teardown: .cinna + generated files gone,
    # user files and the directory itself preserved.
    assert not (ws / ".cinna").exists()
    assert not (ws / "CLAUDE.md").exists()
    assert not (ws / "BUILDING_AGENT.md").exists()
    assert not (ws / "mutagen.yml").exists()
    assert (ws / "workspace" / "scripts" / "main.py").exists()
    assert lookup_agent_registry(config.agent_id) is None


@patch("cinna.account.AccountClient")
def test_agent_unsync_keeps_everything_when_the_sync_may_live(
    mock_client_cls, runner, account_root, monkeypatch
):
    from cinna import sync_session
    from cinna.errors import CinnaExit

    def refuse(_config):
        raise CinnaExit(1, "session_active", "no")

    monkeypatch.setattr(sync_session, "end_session", refuse)
    monkeypatch.chdir(account_root)
    ws, config = make_child_workspace(account_root)
    result = runner.invoke(cli, ["agent", "unsync", "crm-agent"], input="y\n")
    assert result.exit_code == 1
    mock_client_cls.return_value.__enter__.return_value.revoke_child_token.assert_not_called()
    assert (ws / ".cinna" / "config.json").exists() and lookup_agent_registry(config.agent_id)


@patch("cinna.account.AccountClient")
@patch("cinna.account.sync_session.stop")
def test_agent_unsync_delete_files(mock_stop, mock_client_cls, runner, account_root, monkeypatch):
    from cinna import sync_files
    from cinna.errors import CinnaExit

    monkeypatch.chdir(account_root)
    ws, _config = make_child_workspace(account_root)
    (ws / "workspace").mkdir(exist_ok=True)
    (ws / "workspace" / "main.py").write_text("x")
    (ws / "notes.txt").write_text("mine")
    args = ["agent", "unsync", "crm-agent", "--delete-files", "--json"]

    def last(result):
        return json.loads(result.stdout.splitlines()[-1])

    assert last(runner.invoke(cli, args))["code"] == "needs_input"

    def refuse(*_a):
        raise CinnaExit(1, "unsynced_changes", "no")

    monkeypatch.setattr(sync_files, "detach_synced", refuse)
    result = runner.invoke(cli, [*args, "--yes"])
    assert result.exit_code == 1 and last(result)["code"] == "unsynced_changes"
    assert (ws / "workspace" / "main.py").exists() and (ws / ".cinna").exists()
    mock_stop.assert_not_called()

    monkeypatch.setattr(sync_files, "detach_synced", lambda *_a: None)
    result = runner.invoke(cli, [*args, "--yes"])
    assert result.exit_code == 0, result.output
    assert last(result) == {"result": "ok", "agent_id": "agent-123", "deleted": True, "kept": ["notes.txt"]}
    assert [p.name for p in ws.iterdir()] == ["notes.txt"]


@patch("cinna.account.AccountClient")
@patch("cinna.account.sync_session.stop")
def test_agent_unsync_warns_when_revoke_404(
    mock_stop, mock_client_cls, runner, account_root, monkeypatch
):
    """A 404 from the children endpoint (e.g. a workspace predating
    provenance tracking, or a token not minted by this account token) must
    not block the local teardown."""
    monkeypatch.chdir(account_root)
    ws, config = make_child_workspace(account_root)

    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.revoke_child_token.side_effect = PlatformError(404, "Token not found")

    result = runner.invoke(cli, ["agent", "unsync", "crm-agent"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "Server-side token revoke failed" in result.output
    assert "Token not found" in result.output
    assert not (ws / ".cinna").exists()
    assert lookup_agent_registry(config.agent_id) is None


@patch("cinna.account.AccountClient")
@patch("cinna.account.sync_session.stop")
def test_agent_unsync_warns_when_revoke_unreachable(
    mock_stop, mock_client_cls, runner, account_root, monkeypatch
):
    """A network failure on the revoke call must not block the local teardown."""
    import httpx

    monkeypatch.chdir(account_root)
    ws, config = make_child_workspace(account_root)

    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.revoke_child_token.side_effect = httpx.ConnectError(
        "connection refused"
    )

    result = runner.invoke(cli, ["agent", "unsync", "crm-agent"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "Server-side token revoke failed" in result.output
    assert not (ws / ".cinna").exists()
    assert lookup_agent_registry(config.agent_id) is None


@patch("cinna.account.AccountClient")
@patch("cinna.account.sync_session.stop")
def test_agent_unsync_skips_revoke_without_token_id(
    mock_stop, mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    make_child_workspace(account_root, cli_token_id=None)
    mock_client = mock_client_cls.return_value.__enter__.return_value

    result = runner.invoke(cli, ["agent", "unsync", "crm-agent"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "skipping server-side revoke" in result.output
    mock_client.revoke_child_token.assert_not_called()


def test_agent_unsync_unknown_workspace(runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    result = runner.invoke(cli, ["agent", "unsync", "ghost"], input="y\n")
    assert result.exit_code != 0
    assert "No synced workspace matches 'ghost'" in result.output


# --- cinna exec --agent ---


@patch("cinna.main._run_remote_exec")
def test_exec_agent_resolves_child_token(
    mock_exec, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    make_child_workspace(account_root)
    mock_exec.return_value = 0

    result = runner.invoke(
        cli, ["exec", "--agent", "crm-agent", "python", "scripts/main.py"]
    )
    assert result.exit_code == 0, result.output
    mock_exec.assert_called_once()
    config_arg, command_arg = mock_exec.call_args[0]
    assert config_arg.agent_id == "agent-123"
    assert config_arg.cli_token == "child-token-xyz"
    assert command_arg == "cd /app/workspace && exec python scripts/main.py"


@patch("cinna.main._run_remote_exec")
def test_exec_agent_requires_synced_workspace(
    mock_exec, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)

    result = runner.invoke(cli, ["exec", "--agent", "ghost", "echo", "hi"])
    assert result.exit_code != 0
    assert "not synced" in result.output
    mock_exec.assert_not_called()


@patch("cinna.main._run_remote_exec")
def test_exec_agent_works_by_display_name(
    mock_exec, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    make_child_workspace(account_root, name="CRM Agent", agent_id="agent-123")
    mock_exec.return_value = 0

    result = runner.invoke(cli, ["exec", "--agent", "CRM Agent", "ls"])
    assert result.exit_code == 0, result.output
    assert mock_exec.call_args[0][0].agent_id == "agent-123"


# --- resolve_child_workspace ---


def test_resolve_child_workspace_by_id_slug_and_name(account_root):
    ws, config = make_child_workspace(account_root, name="HR Manager Agent", agent_id="agent-789")

    for ref in ("agent-789", "hr-manager-agent", "HR Manager Agent"):
        resolved = resolve_child_workspace(account_root, ref)
        assert resolved is not None, ref
        assert resolved[0] == ws

    assert resolve_child_workspace(account_root, "other") is None


def test_resolve_child_workspace_multi_segment_subdir(account_root):
    """A git-versioned agent whose backend subdir is multi-segment puts .cinna/
    several levels below the clone root; --agent resolution must still find it."""
    from cinna.config import save_config

    # agents/<slug>/<a>/<b>/<c>/.cinna/   (mirrors a backend subdir like
    # "agents/localhost/hello-testing")
    deep = (
        account_root
        / "agents"
        / "hello-testing-agent"
        / "agents"
        / "localhost"
        / "hello-testing"
    )
    config = CinnaConfig(
        platform_url="https://platform.example.com",
        cli_token="t",
        agent_id="agent-deep",
        agent_name="Hello Testing Agent",
        environment_id="env-1",
        template="general-env",
    )
    save_config(config, deep)

    for ref in ("agent-deep", "hello-testing-agent", "Hello Testing Agent"):
        resolved = resolve_child_workspace(account_root, ref)
        assert resolved is not None, ref
        assert resolved[0] == deep


# --- AccountClient (HTTP-level) ---


@pytest.fixture
def account_client(account_cfg):
    c = AccountClient(account_cfg)
    yield c
    c.close()


@respx.mock
def test_account_client_list_agents(account_client):
    route = respx.get(
        "https://platform.example.com/api/v1/cli/account/agents"
    ).respond(200, json=AGENTS_LISTING)
    result = account_client.list_account_agents()
    assert result["count"] == 3
    assert route.calls[0].request.headers["Authorization"] == "Bearer account-token-abc"


@respx.mock
def test_account_client_mint(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agents/agent-789/mint"
    ).respond(200, json=MINT_RESPONSE)
    result = account_client.mint_agent_token("agent-789", "laptop", "Darwin/arm64")
    assert result["token"] == "child-jwt-shown-once"
    body = json.loads(route.calls[0].request.content)
    assert body == {"machine_name": "laptop", "machine_info": "Darwin/arm64"}


@respx.mock
def test_account_client_download_context_package(account_client):
    archive = make_context_tarball()
    route = respx.get(
        "https://platform.example.com/api/v1/cli/account/context-package"
    ).respond(
        200,
        content=archive,
        headers={"content-type": "application/tar+gzip"},
    )
    result = account_client.download_context_package()
    assert result == archive
    assert route.calls[0].request.headers["Authorization"] == "Bearer account-token-abc"


@respx.mock
def test_account_client_context_package_401(account_client):
    respx.get(
        "https://platform.example.com/api/v1/cli/account/context-package"
    ).respond(401, json={"detail": "CLI token has been revoked"})
    with pytest.raises(AuthenticationError, match="CLI token has been revoked"):
        account_client.download_context_package()


@respx.mock
def test_account_client_revoke_child_token(account_client):
    route = respx.delete(
        "https://platform.example.com/api/v1/cli/account/tokens/children/tok-id-1"
    ).respond(200, json={"message": "CLI token revoked successfully"})
    result = account_client.revoke_child_token("tok-id-1")
    assert "revoked" in result["message"]
    assert route.calls[0].request.headers["Authorization"] == "Bearer account-token-abc"


@respx.mock
def test_account_client_revoke_child_token_404(account_client):
    """Non-child / unknown ids → 404 with the backend detail verbatim
    (no existence leak rewording client-side)."""
    respx.delete(
        "https://platform.example.com/api/v1/cli/account/tokens/children/tok-other"
    ).respond(404, json={"detail": "Token not found"})
    with pytest.raises(PlatformError, match="Token not found"):
        account_client.revoke_child_token("tok-other")


@respx.mock
def test_account_client_401_raises_auth_error(account_client):
    """Revoked / expired account tokens surface as AuthenticationError with
    the backend detail."""
    respx.get("https://platform.example.com/api/v1/cli/account/agents").respond(
        401, json={"detail": "CLI token has been revoked"}
    )
    with pytest.raises(AuthenticationError, match="CLI token has been revoked"):
        account_client.list_account_agents()


@respx.mock
def test_account_client_404_detail_verbatim(account_client):
    """No existence leak rewording — 404 detail comes through verbatim."""
    respx.post(
        "https://platform.example.com/api/v1/cli/account/agents/agent-x/mint"
    ).respond(404, json={"detail": "Agent not found"})
    with pytest.raises(PlatformError, match="Agent not found"):
        account_client.mint_agent_token("agent-x", "laptop", None)


@patch("cinna.account.AccountClient")
def test_account_agents_surfaces_expired_token(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An expired/revoked account token aborts with the backend detail."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.side_effect = AuthenticationError(
        "CLI token has expired"
    )

    result = runner.invoke(cli, ["account", "agents"])
    assert result.exit_code != 0
    assert "CLI token has expired" in result.output


# --- cinna agent create ---


@patch("cinna.account.AccountClient")
def test_agent_create_prints_record_and_hint(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.create_agent.return_value = {
        "id": "agent-new-1",
        "name": "CRM Agent",
        "description": "crm",
    }

    result = runner.invoke(
        cli, ["agent", "create", "CRM Agent", "--description", "crm"]
    )
    assert result.exit_code == 0, result.output
    mock_client.create_agent.assert_called_once_with(
        "CRM Agent", "crm", user_workspace_id=None
    )
    assert "agent-new-1" in result.output
    assert "https://ui.example.com/agent/agent-new-1" in result.output
    assert "cinna agent sync crm-agent" in result.output


@patch("cinna.account.AccountClient")
def test_agent_create_403_surfaces_detail(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.create_agent.side_effect = PlatformError(
        403, "Creating agents requires the agent-developer role"
    )

    result = runner.invoke(cli, ["agent", "create", "CRM Agent"])
    assert result.exit_code != 0
    assert "agent-developer role" in result.output + result.stderr


# --- cinna connect agent-api ---


@patch("cinna.account.AccountClient")
def test_connect_agent_api_happy(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.connect_agent_api.return_value = {
        "credential_id": "cred-1",
        "token_id": "tok-1",
        "token_prefix": "agk_abc",
        "base_url": "https://platform.example.com/api/agent-api/agent-123",
        "spec_url": "https://platform.example.com/api/agent-api/agent-123/openapi.json",
        "linked_consumer_agent_id": "agent-789",
    }

    result = runner.invoke(
        cli,
        [
            "connect",
            "agent-api",
            "--producer",
            "CRM Agent",
            "--consumer",
            "hr-manager-agent",
            "--label",
            "crm-link",
            "--read-only",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.connect_agent_api.assert_called_once_with(
        "agent-123",
        "agent-789",
        credential_label="crm-link",
        read_only_override=True,
        scopes=None,
    )
    assert "cred-1" in result.output
    assert "https://platform.example.com/api/agent-api/agent-123" in result.output
    assert "credential sync" in result.output


@patch("cinna.account.AccountClient")
def test_connect_agent_api_unknown_producer(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli,
        ["connect", "agent-api", "--producer", "ghost", "--consumer", "CRM Agent"],
    )
    assert result.exit_code != 0
    assert "No accessible agent matches 'ghost'" in result.output + result.stderr
    mock_client.connect_agent_api.assert_not_called()


@patch("cinna.account.AccountClient")
def test_connect_agent_api_surfaces_400_verbatim(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.connect_agent_api.side_effect = PlatformError(
        400, "The producer agent's REST API is disabled"
    )

    result = runner.invoke(
        cli,
        ["connect", "agent-api", "--producer", "CRM Agent", "--consumer", "agent-789"],
    )
    assert result.exit_code != 0
    assert "REST API is disabled" in result.output + result.stderr


# --- cinna connect mcp ---


DISCOVERABLE_MCP = {
    "count": 2,
    "data": [
        {
            "agent_id": "agent-123",
            "agent_name": "CRM Agent",
            "connector_id": "conn-1",
            "connector_name": "crm-a2a",
            "mode": "direct",
            "ui_color_preset": "violet",
        },
        {
            "agent_id": "agent-555",
            "agent_name": "Billing Agent",
            "connector_id": "conn-2",
            "connector_name": "billing-a2a",
            "mode": "oauth_dcr",
            "ui_color_preset": "teal",
        },
    ],
}


@patch("cinna.account.AccountClient")
def test_connect_mcp_happy_with_authorize_url(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_discoverable_mcp.return_value = DISCOVERABLE_MCP
    mock_client.connect_mcp.return_value = {
        "credential_id": "cred-mcp-1",
        "auth_mode": "direct",
        "endpoint_url": "https://platform.example.com/mcp/serve/conn-1",
        "transport": "http",
        "status": "connected",
        "linked_consumer_agent_id": "agent-789",
        "authorize_url": "https://platform.example.com/oauth/authorize?x=1",
    }

    result = runner.invoke(
        cli,
        [
            "connect",
            "mcp",
            "--producer",
            "crm-agent",
            "--consumer",
            "HR Manager Agent",
            "--building-only",
        ],
    )
    assert result.exit_code == 0, result.output
    # Consumer resolved against the agents listing; producer against the
    # discoverable listing (queried with the consumer id).
    mock_client.list_discoverable_mcp.assert_called_once_with("agent-789")
    mock_client.connect_mcp.assert_called_once_with(
        "conn-1",
        "agent-789",
        mcp_mode_conversation=False,
        mcp_mode_building=True,
        label=None,
    )
    assert "cred-mcp-1" in result.output
    assert "https://platform.example.com/mcp/serve/conn-1" in result.output
    assert "https://platform.example.com/oauth/authorize?x=1" in result.output


@patch("cinna.account.AccountClient")
def test_connect_mcp_no_discoverable_match(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_discoverable_mcp.return_value = DISCOVERABLE_MCP

    result = runner.invoke(
        cli,
        ["connect", "mcp", "--producer", "Installed Bundle", "--consumer", "CRM Agent"],
    )
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "No discoverable agent2agent MCP connector" in combined
    # Error lists the discoverable options.
    assert "CRM Agent" in combined
    assert "Billing Agent" in combined
    mock_client.connect_mcp.assert_not_called()


@patch("cinna.account.AccountClient")
def test_connect_mcp_ambiguous_producer(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An agent exposing several discoverable connectors cannot be picked by
    name — the error lists the connector ids."""
    monkeypatch.chdir(account_root)
    two_connectors = {
        "count": 2,
        "data": [
            {**DISCOVERABLE_MCP["data"][0]},
            {**DISCOVERABLE_MCP["data"][0], "connector_id": "conn-9", "connector_name": "crm-a2a-2"},
        ],
    }
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_discoverable_mcp.return_value = two_connectors

    result = runner.invoke(
        cli,
        ["connect", "mcp", "--producer", "CRM Agent", "--consumer", "agent-789"],
    )
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "more than one discoverable" in combined
    assert "conn-1" in combined and "conn-9" in combined
    mock_client.connect_mcp.assert_not_called()


def test_connect_mcp_mode_flags_mutually_exclusive(runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    result = runner.invoke(
        cli,
        [
            "connect",
            "mcp",
            "--producer",
            "a",
            "--consumer",
            "b",
            "--conversation-only",
            "--building-only",
        ],
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output + result.stderr


# --- cinna api (escape hatch) ---


def _api_response(
    status_code: int,
    json_body=None,
    headers: dict | None = None,
    proxied: bool = True,
):
    """Build a fake api-proxy response.

    ``proxied=True`` (the default) stamps the ``X-Cinna-Proxied`` header the
    backend sets on every mirrored inner-API passthrough; ``proxied=False``
    omits it to simulate the hatch's own refusals (policy / limit / size cap).
    """
    import httpx as _httpx

    hdrs = dict(headers or {})
    if proxied:
        hdrs.setdefault("X-Cinna-Proxied", "1")
    if json_body is not None:
        return _httpx.Response(status_code, json=json_body, headers=hdrs)
    return _httpx.Response(status_code, text="", headers=hdrs)


@patch("cinna.account.AccountClient")
def test_api_2xx_pretty_prints_and_exits_0(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Proxied header present + 2xx → body pretty-printed, exit 0."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.api_proxy.return_value = _api_response(
        200, {"count": 1, "data": [{"id": "agent-123"}]}
    )

    result = runner.invoke(cli, ["api", "GET", "agents"])
    assert result.exit_code == 0, result.output
    mock_client.api_proxy.assert_called_once_with(
        "GET", "agents", query=None, json_body=None
    )
    # Pretty-printed JSON (indented).
    assert '"count": 1' in result.output
    assert '"id": "agent-123"' in result.output


@patch("cinna.account.AccountClient")
def test_api_inner_error_prints_body_and_exits_1(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Proxied header present + 404 → inner-API error: body on stdout, exit 1."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.api_proxy.return_value = _api_response(
        404, {"detail": "Agent not found"}
    )

    result = runner.invoke(cli, ["api", "GET", "agents/ghost"])
    assert result.exit_code == 1
    assert "Agent not found" in result.output
    assert "HTTP 404" in result.stderr
    assert "blocked by platform policy" not in result.stderr


@patch("cinna.account.AccountClient")
def test_api_policy_403_is_distinguished_and_exits_2(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Proxied header ABSENT + 403 → the hatch refused: policy prefix on
    stderr, exit 2 — distinguished from an inner 403 purely by the header."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.api_proxy.return_value = _api_response(
        403,
        {"detail": "The escape hatch may not call '/api/v1/credentials/'."},
        proxied=False,
    )

    result = runner.invoke(cli, ["api", "GET", "credentials"])
    assert result.exit_code == 2
    assert "blocked by platform policy:" in result.stderr
    assert "escape hatch may not call" in result.stderr


@patch("cinna.account.AccountClient")
def test_api_inner_403_is_not_policy_prefixed(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An inner 403 carries the proxied header → treated as an inner-API
    error (body on stdout, exit 1, no policy prefix) even though the platform
    policy-denial message and an inner 403 share the same status code."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.api_proxy.return_value = _api_response(
        403, {"detail": "Not enough permissions"}
    )

    result = runner.invoke(cli, ["api", "DELETE", "agents/agent-123"])
    assert result.exit_code == 1
    assert "Not enough permissions" in result.output
    assert "blocked by platform policy" not in result.stderr


@patch("cinna.account.AccountClient")
def test_api_rate_limit_429_exits_2_with_retry_after(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Proxied header absent + 429 → hatch rate limit: exit 2 + Retry-After,
    no policy prefix (reserved for 400/403)."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.api_proxy.return_value = _api_response(
        429,
        {"detail": "Escape-hatch rate limit exceeded for this account token."},
        headers={"Retry-After": "42"},
        proxied=False,
    )

    result = runner.invoke(cli, ["api", "GET", "agents"])
    assert result.exit_code == 2
    assert "rate limit exceeded" in result.stderr
    assert "Retry after 42s" in result.stderr
    # No policy prefix for non-403/400 hatch errors.
    assert "blocked by platform policy" not in result.stderr


@respx.mock
def test_api_classification_through_real_http(
    runner, account_root, account_cfg, monkeypatch
):
    """End-to-end (respx-mocked HTTP) confirmation that classification is
    driven by the real ``X-Cinna-Proxied`` response header, not the body."""
    monkeypatch.chdir(account_root)

    # Inner 4xx WITH the proxied header → exit 1, body printed.
    respx.post(
        "https://platform.example.com/api/v1/cli/account/api-proxy"
    ).respond(
        404,
        json={"detail": "Agent not found"},
        headers={"X-Cinna-Proxied": "1"},
    )
    result = runner.invoke(cli, ["api", "GET", "agents/ghost"])
    assert result.exit_code == 1
    assert "Agent not found" in result.output
    assert "blocked by platform policy" not in result.stderr

    respx.clear()

    # Hatch refusal (403) WITHOUT the proxied header → exit 2, policy prefix.
    respx.post(
        "https://platform.example.com/api/v1/cli/account/api-proxy"
    ).respond(403, json={"detail": "excluded path"})
    result = runner.invoke(cli, ["api", "GET", "credentials"])
    assert result.exit_code == 2
    assert "blocked by platform policy:" in result.stderr


@patch("cinna.account.AccountClient")
def test_api_query_and_json_parsing(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.api_proxy.return_value = _api_response(200, {"ok": True})

    result = runner.invoke(
        cli,
        [
            "api",
            "patch",  # lowercase method is accepted and uppercased
            "agents/agent-123",
            "--json",
            '{"description": "updated"}',
            "--query",
            "a=1",
            "--query",
            "a=2",
            "--query",
            "b=x",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.api_proxy.assert_called_once_with(
        "PATCH",
        "agents/agent-123",
        query={"a": ["1", "2"], "b": "x"},
        json_body={"description": "updated"},
    )


@patch("cinna.account.AccountClient")
def test_api_data_file_body(mock_client_cls, runner, account_root, monkeypatch, tmp_path):
    monkeypatch.chdir(account_root)
    body_file = account_root / "task.json"
    body_file.write_text('{"title": "from file"}')
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.api_proxy.return_value = _api_response(201, {"id": "t1"})

    result = runner.invoke(cli, ["api", "POST", "tasks", "--data", "@task.json"])
    assert result.exit_code == 0, result.output
    assert mock_client.api_proxy.call_args.kwargs["json_body"] == {
        "title": "from file"
    }


def test_api_json_and_data_mutually_exclusive(runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    result = runner.invoke(
        cli, ["api", "POST", "tasks", "--json", "{}", "--data", "@x.json"]
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output + result.stderr


def test_api_bad_query_pair(runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    result = runner.invoke(cli, ["api", "GET", "agents", "--query", "noequals"])
    assert result.exit_code != 0
    assert "key=value" in result.output + result.stderr


# --- AccountClient phase-3 methods (HTTP-level) ---


@respx.mock
def test_account_client_create_agent_thin_body(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agents"
    ).respond(200, json={"id": "agent-new-1", "name": "CRM Agent"})
    result = account_client.create_agent("CRM Agent")
    assert result["id"] == "agent-new-1"
    # Thin client: unspecified fields are omitted entirely.
    body = json.loads(route.calls[0].request.content)
    assert body == {"name": "CRM Agent"}


# --- Active user workspace ---


WORKSPACES_LISTING = {
    "count": 2,
    "data": [
        {"id": "ws-1", "name": "Sales", "user_id": "u-1"},
        {"id": "ws-2", "name": "Finance", "user_id": "u-1"},
    ],
}


@patch("cinna.account.AccountClient")
def test_user_workspace_list_marks_active(
    mock_client_cls, runner, tmp_path, monkeypatch
):
    monkeypatch.setenv("COLUMNS", "240")
    root = tmp_path / "my-cinna"
    root.mkdir()
    (root / "agents").mkdir()
    save_account_config(
        AccountConfig(
            platform_url="https://platform.example.com",
            frontend_url="https://ui.example.com",
            account_token="account-token-abc",
            machine_name="laptop",
            user_workspace_id="ws-2",
            user_workspace_name="Finance",
        ),
        root,
    )
    monkeypatch.chdir(root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_user_workspaces.return_value = WORKSPACES_LISTING

    result = runner.invoke(cli, ["account", "user-workspace", "list"])
    assert result.exit_code == 0, result.output
    assert "Sales" in result.output
    assert "Finance" in result.output
    assert "Default" in result.output


@patch("cinna.account.AccountClient")
def test_user_workspace_activate_persists(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_user_workspaces.return_value = WORKSPACES_LISTING

    result = runner.invoke(
        cli, ["account", "user-workspace", "activate", "Sales"]
    )
    assert result.exit_code == 0, result.output
    cfg = load_account_config(account_root)
    assert cfg.user_workspace_id == "ws-1"
    assert cfg.user_workspace_name == "Sales"


@patch("cinna.account.AccountClient")
def test_user_workspace_activate_default_clears(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    # Pre-set an active workspace, then clear via `activate default`.
    cfg = load_account_config(account_root)
    cfg.user_workspace_id = "ws-1"
    cfg.user_workspace_name = "Sales"
    save_account_config(cfg, account_root)

    result = runner.invoke(
        cli, ["account", "user-workspace", "activate", "default"]
    )
    assert result.exit_code == 0, result.output
    cleared = load_account_config(account_root)
    assert cleared.user_workspace_id is None
    assert cleared.user_workspace_name is None
    # Clearing is purely local — no workspace listing is fetched.
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_user_workspaces.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_create_threads_active_workspace(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    cfg = load_account_config(account_root)
    cfg.user_workspace_id = "ws-1"
    cfg.user_workspace_name = "Sales"
    save_account_config(cfg, account_root)

    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.create_agent.return_value = {"id": "agent-new-1", "name": "CRM Agent"}

    result = runner.invoke(cli, ["agent", "create", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.create_agent.assert_called_once_with(
        "CRM Agent", None, user_workspace_id="ws-1"
    )


# --- Account credentials (drafts only) ---


CREDENTIALS_LISTING = {
    "count": 1,
    "data": [
        {
            "id": "cred-1",
            "name": "Stripe Key",
            "type": "api_token",
            "status": "incomplete",
        }
    ],
}


@patch("cinna.account.AccountClient")
def test_credentials_list_renders(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.setenv("COLUMNS", "240")
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_credentials.return_value = CREDENTIALS_LISTING

    result = runner.invoke(cli, ["account", "credentials", "list"])
    assert result.exit_code == 0, result.output
    assert "Stripe Key" in result.output
    assert "needs setup" in result.output
    mock_client.list_credentials.assert_called_once_with(user_workspace_id=None)


@patch("cinna.account.AccountClient")
def test_credentials_create_draft_lists_required_fields(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.create_credential.return_value = {
        "credential": {
            "id": "cred-1",
            "name": "Stripe Key",
            "type": "api_token",
            "status": "incomplete",
        },
        "required_fields": ["api_token"],
        "setup_url": "https://ui.example.com/credentials",
    }

    result = runner.invoke(
        cli,
        ["account", "credentials", "create", "--name", "Stripe Key", "--type", "api_token"],
    )
    assert result.exit_code == 0, result.output
    mock_client.create_credential.assert_called_once_with(
        "Stripe Key",
        "api_token",
        notes=None,
        service_uri=None,
        allow_sharing=False,
        user_workspace_id=None,
    )
    assert "api_token" in result.output
    assert "https://ui.example.com/credentials" in result.output


@patch("cinna.account.AccountClient")
def test_credentials_create_with_agent_attaches(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.create_credential.return_value = {
        "credential": {"id": "cred-1", "name": "Stripe Key", "type": "api_token", "status": "incomplete"},
        "required_fields": ["api_token"],
        "setup_url": "https://ui.example.com/credentials",
    }
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli,
        [
            "account", "credentials", "create",
            "--name", "Stripe Key", "--type", "api_token",
            "--agent", "CRM Agent",
        ],
    )
    assert result.exit_code == 0, result.output
    mock_client.share_credential_with_agent.assert_called_once_with(
        "cred-1", "agent-123"
    )
    assert "Attached to" in result.output


@patch("cinna.account.AccountClient")
def test_credentials_share_with_agent_resolves_name(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli,
        ["account", "credentials", "share-with-agent", "cred-1", "--agent", "HR Manager Agent"],
    )
    assert result.exit_code == 0, result.output
    mock_client.share_credential_with_agent.assert_called_once_with(
        "cred-1", "agent-789"
    )


@patch("cinna.account.AccountClient")
def test_credentials_delete_confirms(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value

    result = runner.invoke(
        cli, ["account", "credentials", "delete", "cred-1", "--yes"]
    )
    assert result.exit_code == 0, result.output
    mock_client.delete_credential.assert_called_once_with("cred-1", force=False)


@patch("cinna.account.AccountClient")
def test_credentials_update_metadata_only(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.update_credential.return_value = {
        "id": "cred-1", "name": "Renamed", "status": "incomplete"
    }

    result = runner.invoke(
        cli, ["account", "credentials", "update", "cred-1", "--name", "Renamed"]
    )
    assert result.exit_code == 0, result.output
    mock_client.update_credential.assert_called_once_with(
        "cred-1", {"name": "Renamed"}
    )


@patch("cinna.account.AccountClient")
def test_credentials_update_requires_a_field(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    result = runner.invoke(cli, ["account", "credentials", "update", "cred-1"])
    assert result.exit_code != 0
    assert "Nothing to update" in result.output + result.stderr


# --- AccountClient credential methods (HTTP-level) ---


@respx.mock
def test_account_client_create_credential_draft_body(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/credentials"
    ).respond(200, json={"credential": {"id": "cred-1"}, "required_fields": [], "setup_url": ""})
    account_client.create_credential(
        "Stripe Key", "api_token", user_workspace_id="ws-1"
    )
    body = json.loads(route.calls[0].request.content)
    # No secret value is ever sent — only metadata + structure.
    assert body == {
        "name": "Stripe Key",
        "type": "api_token",
        "allow_sharing": False,
        "user_workspace_id": "ws-1",
    }
    assert "credential_data" not in body


@respx.mock
def test_account_client_list_credentials_default_filter(account_client):
    route = respx.get(
        "https://platform.example.com/api/v1/cli/account/credentials"
    ).respond(200, json=CREDENTIALS_LISTING)
    account_client.list_credentials(user_workspace_id="")
    assert route.calls[0].request.url.params.get("user_workspace_id") == ""


@respx.mock
def test_account_client_delete_credential_force(account_client):
    route = respx.delete(
        "https://platform.example.com/api/v1/cli/account/credentials/cred-1"
    ).respond(200, json={"message": "ok"})
    account_client.delete_credential("cred-1", force=True)
    assert route.calls[0].request.url.params.get("force") == "true"


@respx.mock
def test_account_client_connect_mcp_default_modes_omitted(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/connect/mcp"
    ).respond(200, json={"credential_id": "c1", "status": "connected"})
    account_client.connect_mcp("conn-1", "agent-789")
    body = json.loads(route.calls[0].request.content)
    # Defaults (both modes on) are left to the backend.
    assert body == {"connector_id": "conn-1", "consumer_agent_id": "agent-789"}


@respx.mock
def test_account_client_api_proxy_does_not_raise_on_inner_errors(account_client):
    """Non-2xx inner statuses are normal passthrough output — no exception."""
    respx.post(
        "https://platform.example.com/api/v1/cli/account/api-proxy"
    ).respond(500, json={"detail": "boom"})
    response = account_client.api_proxy("GET", "agents")
    assert response.status_code == 500
    assert response.json()["detail"] == "boom"


@respx.mock
def test_account_client_api_proxy_401_raises(account_client):
    respx.post(
        "https://platform.example.com/api/v1/cli/account/api-proxy"
    ).respond(401, json={"detail": "CLI token has been revoked"})
    with pytest.raises(AuthenticationError, match="CLI token has been revoked"):
        account_client.api_proxy("GET", "agents")


@respx.mock
def test_account_client_api_proxy_request_body(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/api-proxy"
    ).respond(200, json={"ok": True})
    account_client.api_proxy(
        "POST", "tasks", query={"a": "1"}, json_body={"title": "t"}
    )
    body = json.loads(route.calls[0].request.content)
    assert body == {
        "method": "POST",
        "path": "tasks",
        "query": {"a": "1"},
        "json_body": {"title": "t"},
    }


# --- cinna agent-api enable / refresh / spec ---


_ENABLED_STATUS = {
    "agent_api_enabled": True,
    "state": "running",
    "spec_available": True,
    "last_error": None,
    "policy": None,
}

_DISABLED_STATUS = {
    "agent_api_enabled": False,
    "state": "disabled",
    "spec_available": False,
    "last_error": None,
    "policy": None,
}

_SAMPLE_SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "CRM Agent API", "version": "1.0.0"},
    "paths": {"/orders": {"get": {"operationId": "list_orders"}}},
}


@patch("cinna.account.AccountClient")
def test_agent_api_enable_resolves_and_toggles(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`cinna agent-api enable` resolves the agent and enables by default."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.set_agent_api_enabled.return_value = _ENABLED_STATUS

    result = runner.invoke(cli, ["agent-api", "enable", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.set_agent_api_enabled.assert_called_once_with("agent-123", enabled=True)
    assert "enabled for CRM Agent" in result.output
    assert "running" in result.output


@patch("cinna.account.AccountClient")
def test_agent_api_disable_flag(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`--disable` flips the toggle off."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.set_agent_api_enabled.return_value = _DISABLED_STATUS

    result = runner.invoke(cli, ["agent-api", "enable", "agent-123", "--disable"])
    assert result.exit_code == 0, result.output
    mock_client.set_agent_api_enabled.assert_called_once_with("agent-123", enabled=False)
    assert "disabled for CRM Agent" in result.output


@patch("cinna.account.AccountClient")
def test_agent_api_refresh(mock_client_cls, runner, account_root, monkeypatch):
    """`cinna agent-api refresh` re-harvests and prints status."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_api.return_value = _ENABLED_STATUS

    result = runner.invoke(cli, ["agent-api", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.refresh_agent_api.assert_called_once_with("agent-123")
    assert "Refreshed REST API for CRM Agent" in result.output


@patch("cinna.account.AccountClient")
def test_agent_api_refresh_surfaces_harvest_error(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A harvest error in the status is surfaced as a warning, not an exception."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_api.return_value = {
        **_ENABLED_STATUS,
        "spec_available": False,
        "last_error": "ImportError: orders.py line 3",
    }

    result = runner.invoke(cli, ["agent-api", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "ImportError" in result.output


@patch("cinna.account.AccountClient")
def test_agent_api_spec_prints_json(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`cinna agent-api spec` prints the harvested spec as plain JSON."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_api_spec.return_value = _SAMPLE_SPEC

    result = runner.invoke(cli, ["agent-api", "spec", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.get_agent_api_spec.assert_called_once_with("agent-123")
    # Output is valid JSON round-tripping the spec.
    assert json.loads(result.output) == _SAMPLE_SPEC


@patch("cinna.account.AccountClient")
def test_agent_api_spec_writes_to_file(
    mock_client_cls, runner, account_root, monkeypatch, tmp_path
):
    """`-o` writes the spec to a file instead of stdout."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_api_spec.return_value = _SAMPLE_SPEC

    out = tmp_path / "spec.json"
    result = runner.invoke(cli, ["agent-api", "spec", "CRM Agent", "-o", str(out)])
    assert result.exit_code == 0, result.output
    assert json.loads(out.read_text(encoding="utf-8")) == _SAMPLE_SPEC


@patch("cinna.account.AccountClient")
def test_agent_api_unknown_agent(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An unresolved agent ref fails before any agent-api call."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(cli, ["agent-api", "enable", "nope"])
    assert result.exit_code != 0
    assert "No accessible agent matches 'nope'" in result.output
    mock_client.set_agent_api_enabled.assert_not_called()


# --- cinna agent-api call (owner-side smoke test) ---


@patch("cinna.account.AccountClient")
def test_agent_api_call_forwards_query(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`cinna agent-api call` resolves the agent and forwards query params."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.call_agent_api.return_value = {
        "status_code": 200,
        "headers": {"content-type": "application/json"},
        "body": json.dumps({"price": 42, "vs_currency": "eur"}),
        "is_json": True,
    }

    result = runner.invoke(
        cli,
        ["agent-api", "call", "CRM Agent", "btc-rate", "--query", "vs_currency=eur"],
    )
    assert result.exit_code == 0, result.output
    mock_client.call_agent_api.assert_called_once_with(
        "agent-123", "GET", "btc-rate", query={"vs_currency": "eur"}, json_body=None
    )
    assert '"vs_currency": "eur"' in result.output
    assert "[200]" in result.output


@patch("cinna.account.AccountClient")
def test_agent_api_call_nonzero_exit_on_error_status(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An inner 4xx prints the body but exits non-zero."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.call_agent_api.return_value = {
        "status_code": 404,
        "headers": {"content-type": "application/json"},
        "body": json.dumps({"detail": "Not found"}),
        "is_json": True,
    }

    result = runner.invoke(cli, ["agent-api", "call", "CRM Agent", "missing"])
    assert result.exit_code == 1, result.output
    assert "Not found" in result.output


# --- cinna agent restart-env ---


@patch("cinna.account.AccountClient")
def test_agent_restart_env(mock_client_cls, runner, account_root, monkeypatch):
    """`cinna agent restart-env` resolves the agent and prints the status."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.restart_agent_env.return_value = {
        "environment_id": "env-1",
        "status": "running",
        "status_message": "Environment restarted successfully",
    }

    result = runner.invoke(cli, ["agent", "restart-env", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.restart_agent_env.assert_called_once_with("agent-123")
    assert "running" in result.output


@patch("cinna.account.sync_session.status")
@patch("cinna.account.resolve_child_workspace")
@patch("cinna.account.AccountClient")
def test_agent_restart_env_warns_on_unsynced_edits(
    mock_client_cls, mock_resolve, mock_status, runner, account_root, monkeypatch, sample_config
):
    """D2: restart warns + aborts (unless confirmed) when the synced workspace
    has unsynced local edits, so a restart can't silently clobber them."""
    from cinna.sync_session import SyncStatus

    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    # Agent is synced locally with pending local changes.
    mock_resolve.return_value = (account_root / "agents" / "crm-agent", sample_config)
    mock_status.return_value = SyncStatus(
        session_name="cinna-abc", state="connected", pending_to_remote=3
    )

    # Decline the confirmation → abort, restart NOT called.
    result = runner.invoke(cli, ["agent", "restart-env", "CRM Agent"], input="n\n")
    assert result.exit_code != 0
    assert "unsynced local change" in result.output
    mock_client.restart_agent_env.assert_not_called()

    # Confirm → proceeds.
    mock_client.restart_agent_env.return_value = {
        "environment_id": "env-1", "status": "running", "status_message": None
    }
    result = runner.invoke(cli, ["agent", "restart-env", "CRM Agent"], input="y\n")
    assert result.exit_code == 0, result.output
    mock_client.restart_agent_env.assert_called_once_with("agent-123")


@patch("cinna.account.sync_session.heal_session")
@patch("cinna.account.sync_session.status")
@patch("cinna.account.list_child_workspaces")
@patch("cinna.account.resolve_child_workspace", return_value=None)
@patch("cinna.account.AccountClient")
def test_agent_restart_env_reconnects_this_machines_sync_session(
    mock_client_cls, _resolve, mock_children, mock_status, mock_heal, runner, account_root, monkeypatch, sample_config
):
    """The restart replaced the container; reconnect the session now, not on
    Mutagen's backoff, so the next `cinna sync push` works at once."""
    from cinna.sync_session import SyncStatus

    monkeypatch.chdir(account_root)
    sample_config.agent_id = "agent-123"
    child = account_root / "agents" / "crm-agent"
    mock_children.return_value = [(child, sample_config)]
    mock_status.return_value = SyncStatus(session_name="cinna-abc", state="error")
    mock_heal.return_value = (SyncStatus(session_name="cinna-abc", state="connected"), sample_config)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.restart_agent_env.return_value = {"environment_id": "env-1", "status": "running"}

    result = runner.invoke(cli, ["agent", "restart-env", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_heal.assert_called_once_with(sample_config, child)
    assert "Sync session reconnected" in result.output

    mock_heal.return_value = (SyncStatus(session_name="cinna-abc", state="error", last_error="HTTP 403"), sample_config)
    result = runner.invoke(cli, ["agent", "restart-env", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "did not reconnect" in result.output and "HTTP 403" in result.output


# --- cinna agent rebuild-env ---


@patch("cinna.account.AccountClient")
def test_agent_rebuild_env(mock_client_cls, runner, account_root, monkeypatch):
    """`cinna agent rebuild-env` confirms, resolves the agent, prints status."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.rebuild_agent_env.return_value = {
        "environment_id": "env-1",
        "status": "running",
        "status_message": "Environment rebuilt successfully",
        "was_running": True,
    }

    result = runner.invoke(cli, ["agent", "rebuild-env", "CRM Agent"], input="y\n")
    assert result.exit_code == 0, result.output
    mock_client.rebuild_agent_env.assert_called_once_with("agent-123")
    assert "running" in result.output
    assert "Environment rebuilt successfully" in result.output


@patch("cinna.account.AccountClient")
def test_agent_rebuild_env_declined_never_reaches_the_route(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A rebuild recreates the container and takes minutes — declining the
    prompt has to mean nothing happened, not "asked and did it anyway"."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(cli, ["agent", "rebuild-env", "CRM Agent"], input="n\n")
    assert result.exit_code != 0
    mock_client.rebuild_agent_env.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_rebuild_env_yes_skips_the_prompt(
    mock_client_cls, runner, account_root, monkeypatch
):
    """--yes is what makes the verb scriptable: no stdin, still rebuilds."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.rebuild_agent_env.return_value = {
        "environment_id": "env-1",
        "status": "running",
        "status_message": None,
        "was_running": True,
    }

    result = runner.invoke(cli, ["agent", "rebuild-env", "CRM Agent", "--yes"])
    assert result.exit_code == 0, result.output
    mock_client.rebuild_agent_env.assert_called_once_with("agent-123")
    assert "Rebuild CRM Agent's environment?" not in result.output


@patch("cinna.account.AccountClient")
def test_agent_rebuild_env_says_when_it_left_the_environment_stopped(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A rebuild restores the state it found, so a stopped environment comes
    back stopped. Saying nothing is how "rebuilt successfully" becomes a
    container that still answers nothing."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.rebuild_agent_env.return_value = {
        "environment_id": "env-1",
        "status": "stopped",
        "status_message": None,
        "was_running": False,
    }

    result = runner.invoke(cli, ["agent", "rebuild-env", "CRM Agent", "--yes"])
    assert result.exit_code == 0, result.output
    assert "left stopped" in result.output


@patch("cinna.account.AccountClient")
def test_agent_rebuild_env_stays_quiet_when_it_came_back_running(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The stopped note is for the case it describes; on a running environment
    it would be a plain falsehood."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.rebuild_agent_env.return_value = {
        "environment_id": "env-1",
        "status": "running",
        "status_message": None,
        "was_running": True,
    }

    result = runner.invoke(cli, ["agent", "rebuild-env", "CRM Agent", "--yes"])
    assert result.exit_code == 0, result.output
    assert "left stopped" not in result.output


@patch("cinna.account.sync_session.status")
@patch("cinna.account.resolve_child_workspace")
@patch("cinna.account.AccountClient")
def test_agent_rebuild_env_warns_on_unsynced_edits(
    mock_client_cls, mock_resolve, mock_status, runner, account_root, monkeypatch, sample_config
):
    """D2, and it matters more here than on restart: a rebuild re-materializes
    the backend scaffold over a freshly recreated container."""
    from cinna.sync_session import SyncStatus

    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_resolve.return_value = (account_root / "agents" / "crm-agent", sample_config)
    mock_status.return_value = SyncStatus(
        session_name="cinna-abc", state="connected", pending_to_remote=3
    )

    # Decline the D2 confirmation → abort, rebuild NOT called.
    result = runner.invoke(cli, ["agent", "rebuild-env", "CRM Agent"], input="n\n")
    assert result.exit_code != 0
    assert "unsynced local change" in result.output
    mock_client.rebuild_agent_env.assert_not_called()

    # Confirm the warning, then the rebuild prompt → proceeds.
    mock_client.rebuild_agent_env.return_value = {
        "environment_id": "env-1",
        "status": "running",
        "status_message": None,
        "was_running": True,
    }
    result = runner.invoke(
        cli, ["agent", "rebuild-env", "CRM Agent"], input="y\ny\n"
    )
    assert result.exit_code == 0, result.output
    mock_client.rebuild_agent_env.assert_called_once_with("agent-123")


# --- cinna agent show ---


@patch("cinna.account.AccountClient")
def test_agent_show(mock_client_cls, runner, account_root, monkeypatch):
    """`cinna agent show` prints prompts, features, and credential metadata."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123",
        "name": "CRM Agent",
        "description": "desc",
        "features": {"agent_api_enabled": True, "webapp_enabled": False},
        "prompts": {
            "entrypoint": "You are the entrypoint.",
            "workflow": None,
            "refiner": None,
        },
        "credentials": [{"name": "OpenAI Key", "type": "ai"}],
        "agent_api_status": None,
    }

    result = runner.invoke(cli, ["agent", "show", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.inspect_agent.assert_called_once_with("agent-123")
    assert "You are the entrypoint." in result.output
    assert "OpenAI Key" in result.output
    assert "agent_api_enabled" in result.output


@patch("cinna.account.AccountClient")
def test_agent_show_prompts_only(mock_client_cls, runner, account_root, monkeypatch):
    """`--prompts` skips features + credentials."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123",
        "name": "CRM Agent",
        "description": None,
        "features": {"agent_api_enabled": True},
        "prompts": {"entrypoint": "EP", "workflow": "WF", "refiner": None},
        "credentials": [{"name": "Secret", "type": "ai"}],
        "agent_api_status": None,
    }

    result = runner.invoke(cli, ["agent", "show", "CRM Agent", "--prompts"])
    assert result.exit_code == 0, result.output
    assert "EP" in result.output
    # Features + credentials are suppressed in --prompts mode.
    assert "Secret" not in result.output
    assert "Features:" not in result.output


@patch("cinna.account._stdout_is_tty", return_value=True)
@patch("cinna.account.AccountClient")
def test_agent_show_truncates_long_prompt_on_tty(
    mock_client_cls, _isatty, runner, account_root, monkeypatch
):
    """On a TTY, a long prompt is truncated for readability."""
    monkeypatch.chdir(account_root)
    long_prompt = "X" * 5000
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123",
        "name": "CRM Agent",
        "features": {},
        "prompts": {"entrypoint": long_prompt, "workflow": None, "refiner": None},
        "credentials": [],
        "agent_api_status": None,
    }

    result = runner.invoke(cli, ["agent", "show", "CRM Agent", "--prompts"])
    assert result.exit_code == 0, result.output
    assert "…(truncated" in result.output
    assert result.output.count("X") == 2000


@patch("cinna.account._stdout_is_tty", return_value=True)
@patch("cinna.account.AccountClient")
def test_agent_show_full_flag_prints_whole_prompt(
    mock_client_cls, _isatty, runner, account_root, monkeypatch
):
    """`--full` prints the entire prompt even on a TTY."""
    monkeypatch.chdir(account_root)
    long_prompt = "X" * 5000
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123",
        "name": "CRM Agent",
        "features": {},
        "prompts": {"entrypoint": long_prompt, "workflow": None, "refiner": None},
        "credentials": [],
        "agent_api_status": None,
    }

    result = runner.invoke(cli, ["agent", "show", "CRM Agent", "--prompts", "--full"])
    assert result.exit_code == 0, result.output
    assert "truncated" not in result.output
    assert result.output.count("X") == 5000


@patch("cinna.account._stdout_is_tty", return_value=False)
@patch("cinna.account.AccountClient")
def test_agent_show_non_tty_prints_whole_prompt(
    mock_client_cls, _isatty, runner, account_root, monkeypatch
):
    """When stdout is redirected (not a TTY), prompts are never truncated."""
    monkeypatch.chdir(account_root)
    long_prompt = "X" * 5000
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123",
        "name": "CRM Agent",
        "features": {},
        "prompts": {"entrypoint": long_prompt, "workflow": None, "refiner": None},
        "credentials": [],
        "agent_api_status": None,
    }

    result = runner.invoke(cli, ["agent", "show", "CRM Agent", "--prompts"])
    assert result.exit_code == 0, result.output
    assert "truncated" not in result.output
    assert result.output.count("X") == 5000


# --- AccountClient agent-api request shapes ---


@respx.mock
def test_account_client_set_agent_api_enabled(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agent-api/enable"
    ).respond(200, json=_ENABLED_STATUS)
    result = account_client.set_agent_api_enabled("agent-123", enabled=True)
    assert result["state"] == "running"
    body = json.loads(route.calls[0].request.content)
    assert body == {"agent_id": "agent-123", "enabled": True}


@respx.mock
def test_account_client_refresh_agent_api(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agent-api/refresh"
    ).respond(200, json=_ENABLED_STATUS)
    account_client.refresh_agent_api("agent-123")
    body = json.loads(route.calls[0].request.content)
    assert body == {"agent_id": "agent-123"}


@respx.mock
def test_account_client_get_agent_api_spec(account_client):
    route = respx.get(
        "https://platform.example.com/api/v1/cli/account/agent-api/spec"
    ).respond(200, json=_SAMPLE_SPEC)
    result = account_client.get_agent_api_spec("agent-123")
    assert result == _SAMPLE_SPEC
    assert route.calls[0].request.url.params["agent_id"] == "agent-123"


@respx.mock
def test_account_client_call_agent_api(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agent-api/call"
    ).respond(200, json={"status_code": 200, "headers": {}, "body": "{}", "is_json": True})
    account_client.call_agent_api(
        "agent-123", "GET", "btc-rate", query={"vs_currency": "eur"}
    )
    body = json.loads(route.calls[0].request.content)
    assert body == {
        "agent_id": "agent-123",
        "method": "GET",
        "path": "btc-rate",
        "query": {"vs_currency": "eur"},
    }


@respx.mock
def test_account_client_restart_agent_env(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agents/agent-123/restart-env"
    ).respond(200, json={"environment_id": "env-1", "status": "running", "status_message": None})
    result = account_client.restart_agent_env("agent-123")
    assert result["status"] == "running"
    assert route.called


@respx.mock
def test_account_client_rebuild_agent_env(account_client):
    """Its own route, and its own timeout: a rebuild recreates the container
    and re-runs setup, so the default client timeout would abandon a rebuild
    that is still running server-side."""
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agents/agent-123/rebuild-env"
    ).respond(200, json={
        "environment_id": "env-1", "status": "running",
        "status_message": None, "was_running": True,
    })
    result = account_client.rebuild_agent_env("agent-123")
    assert result["status"] == "running"
    assert route.called
    timeout = route.calls[0].request.extensions.get("timeout") or {}
    assert timeout.get("read") == 1800.0


@respx.mock
def test_account_client_inspect_agent(account_client):
    route = respx.get(
        "https://platform.example.com/api/v1/cli/account/agents/agent-123/inspect"
    ).respond(200, json={
        "id": "agent-123", "name": "CRM", "features": {}, "prompts": {},
        "credentials": [], "agent_api_status": None,
    })
    result = account_client.inspect_agent("agent-123")
    assert result["id"] == "agent-123"
    assert route.called


# ─── cinna agent schedule (CRUD) ────────────────────────────────────────────


_SCHEDULE_ROW = {
    "id": "sched-1",
    "agent_id": "agent-123",
    "name": "Daily report",
    "cron_string": "0 7 * * 1-5",
    "description": "weekday 7am",
    "enabled": True,
    "prompt": "Produce the daily report",
    "schedule_type": "static_prompt",
    "command": None,
    "last_execution": None,
    "next_execution": "2026-06-15T07:00:00+00:00",
    "created_at": "2026-06-12T00:00:00+00:00",
    "updated_at": "2026-06-12T00:00:00+00:00",
}


@patch("cinna.account.AccountClient")
def test_schedule_list_renders(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_schedules.return_value = {"data": [_SCHEDULE_ROW], "count": 1}

    result = runner.invoke(cli, ["agent", "schedule", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.list_schedules.assert_called_once_with("agent-123")
    assert "Daily report" in result.output


@patch("cinna.account.AccountClient")
def test_schedule_create_builds_body(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.create_schedule.return_value = _SCHEDULE_ROW

    result = runner.invoke(
        cli,
        [
            "agent", "schedule", "create", "CRM Agent",
            "--name", "Daily report",
            "--cron", "0 7 * * 1-5",
            "--tz", "Europe/Berlin",
            "--prompt", "Produce the daily report",
        ],
    )
    assert result.exit_code == 0, result.output
    agent_id, body = mock_client.create_schedule.call_args.args
    assert agent_id == "agent-123"
    assert body["name"] == "Daily report"
    assert body["cron_string"] == "0 7 * * 1-5"
    assert body["timezone"] == "Europe/Berlin"
    assert body["schedule_type"] == "static_prompt"
    assert body["prompt"] == "Produce the daily report"
    assert body["enabled"] is True
    # description defaults to the name when omitted
    assert body["description"] == "Daily report"
    assert "command" not in body
    assert "sched-1" in result.output


@patch("cinna.account.AccountClient")
def test_schedule_create_script_trigger_requires_command(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli,
        [
            "agent", "schedule", "create", "CRM Agent",
            "--name", "DB check", "--cron", "*/30 * * * *", "--tz", "UTC",
            "--type", "script_trigger",
        ],
    )
    assert result.exit_code != 0
    assert "--command is required" in result.output + result.stderr
    mock_client.create_schedule.assert_not_called()


@patch("cinna.account.AccountClient")
def test_schedule_update_partial_body(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.update_schedule.return_value = {**_SCHEDULE_ROW, "enabled": False}

    result = runner.invoke(
        cli, ["agent", "schedule", "update", "CRM Agent", "sched-1", "--disable"]
    )
    assert result.exit_code == 0, result.output
    agent_id, schedule_id, body = mock_client.update_schedule.call_args.args
    assert (agent_id, schedule_id) == ("agent-123", "sched-1")
    assert body == {"enabled": False}


@patch("cinna.account.AccountClient")
def test_schedule_update_cron_requires_tz(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli, ["agent", "schedule", "update", "CRM Agent", "sched-1", "--cron", "0 9 * * *"]
    )
    assert result.exit_code != 0
    assert "--tz is required" in result.output + result.stderr
    mock_client.update_schedule.assert_not_called()


@patch("cinna.account.AccountClient")
def test_schedule_update_empty_errors(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(cli, ["agent", "schedule", "update", "CRM Agent", "sched-1"])
    assert result.exit_code != 0
    assert "Nothing to update" in result.output + result.stderr


@patch("cinna.account.AccountClient")
def test_schedule_run_prints_message(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.run_schedule.return_value = {"message": "Schedule triggered successfully"}

    result = runner.invoke(cli, ["agent", "schedule", "run", "CRM Agent", "sched-1"])
    assert result.exit_code == 0, result.output
    mock_client.run_schedule.assert_called_once_with("agent-123", "sched-1")
    assert "triggered successfully" in result.output


@patch("cinna.account.AccountClient")
def test_schedule_delete_confirmed(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.delete_schedule.return_value = {"message": "Schedule deleted successfully"}

    result = runner.invoke(
        cli, ["agent", "schedule", "delete", "CRM Agent", "sched-1", "--yes"]
    )
    assert result.exit_code == 0, result.output
    mock_client.delete_schedule.assert_called_once_with("agent-123", "sched-1")


@patch("cinna.account.AccountClient")
def test_schedule_generate_success(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.generate_schedule.return_value = {
        "success": True,
        "cron_string": "0 7 * * 1-5",
        "description": "weekday 7am",
        "next_execution": "2026-06-15T07:00:00+00:00",
    }

    result = runner.invoke(
        cli, ["agent", "schedule", "generate", "CRM Agent", "every weekday at 7am"]
    )
    assert result.exit_code == 0, result.output
    assert "0 7 * * 1-5" in result.output


@patch("cinna.account.AccountClient")
def test_schedule_generate_failure_raises(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.generate_schedule.return_value = {
        "success": False,
        "error": "'sometimes' is too vague",
    }

    result = runner.invoke(
        cli, ["agent", "schedule", "generate", "CRM Agent", "sometimes"]
    )
    assert result.exit_code != 0
    assert "too vague" in result.output + result.stderr


# ─── cinna agent status ─────────────────────────────────────────────────────


@patch("cinna.account.AccountClient")
def test_status_show_renders(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_status.return_value = {
        "status": {
            "agent_id": "agent-123",
            "severity": "ok",
            "summary": "All clear",
            "reported_at": "2026-06-12T00:00:00+00:00",
            "fetched_at": "2026-06-12T00:00:00+00:00",
            "body": "All systems nominal.",
            "refresh_command_warning": None,
        },
        "status_refresh_command": "/run:status",
    }

    result = runner.invoke(cli, ["agent", "status", "show", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.get_agent_status.assert_called_once_with("agent-123", force_refresh=False)
    assert "All clear" in result.output
    assert "/run:status" in result.output


@patch("cinna.account.AccountClient")
def test_status_refresh_forces(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_status.return_value = {
        "status": {"agent_id": "agent-123", "severity": None, "raw": None},
        "status_refresh_command": "/run:status",
    }

    result = runner.invoke(cli, ["agent", "status", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.get_agent_status.assert_called_once_with("agent-123", force_refresh=True)


@patch("cinna.account.AccountClient")
def test_status_set_command(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.set_status_refresh_command.return_value = {
        "status": {"agent_id": "agent-123"},
        "status_refresh_command": "/run:custom",
    }

    result = runner.invoke(
        cli, ["agent", "status", "set-command", "CRM Agent", "/run:custom"]
    )
    assert result.exit_code == 0, result.output
    mock_client.set_status_refresh_command.assert_called_once_with("agent-123", "/run:custom")
    assert "/run:custom" in result.output


# ─── client-level (respx) coverage for the new endpoints ────────────────────


@respx.mock
def test_account_client_list_schedules(account_client):
    route = respx.get(
        "https://platform.example.com/api/v1/cli/account/agents/agent-123/schedules"
    ).respond(200, json={"data": [_SCHEDULE_ROW], "count": 1})
    result = account_client.list_schedules("agent-123")
    assert result["count"] == 1
    assert route.called


@respx.mock
def test_account_client_create_schedule(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agents/agent-123/schedules"
    ).respond(200, json=_SCHEDULE_ROW)
    result = account_client.create_schedule("agent-123", {"name": "x"})
    assert result["id"] == "sched-1"
    assert route.called


@respx.mock
def test_account_client_run_schedule(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agents/agent-123/schedules/sched-1/run"
    ).respond(200, json={"message": "Schedule triggered successfully"})
    result = account_client.run_schedule("agent-123", "sched-1")
    assert "triggered" in result["message"]
    assert route.called


@respx.mock
def test_account_client_get_agent_status(account_client):
    route = respx.get(
        "https://platform.example.com/api/v1/cli/account/agents/agent-123/status"
    ).respond(200, json={"status": {"agent_id": "agent-123"}, "status_refresh_command": "/run:status"})
    result = account_client.get_agent_status("agent-123", force_refresh=True)
    assert result["status_refresh_command"] == "/run:status"
    assert route.called


@respx.mock
def test_account_client_set_status_refresh_command(account_client):
    route = respx.post(
        "https://platform.example.com/api/v1/cli/account/agents/agent-123/status/refresh-command"
    ).respond(200, json={"status": {"agent_id": "agent-123"}, "status_refresh_command": "/run:x"})
    result = account_client.set_status_refresh_command("agent-123", "/run:x")
    assert result["status_refresh_command"] == "/run:x"
    assert route.called


# ── cinna login (device authorization flow) ─────────────────────────────────


@patch("cinna.account.webbrowser.open")
@patch("cinna.account.time.sleep", lambda _s: None)
@patch("cinna.account._login_poll")
@patch("cinna.account._login_start")
def test_login_refreshes_token_in_place(
    mock_start, mock_poll, _browser, runner, account_root, account_cfg, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_start.return_value = {
        "device_code": "dev-1",
        "user_code": "WX7K-9Q2P",
        "verification_uri_complete": "https://ui.example.com/device?code=WX7K-9Q2P",
        "interval": 1,
        "expires_in": 60,
    }
    mock_poll.side_effect = [
        {"status": "authorization_pending"},
        {"status": "authorized", "account_token": "fresh-account-token"},
    ]

    result = runner.invoke(cli, ["login"])
    assert result.exit_code == 0, result.output

    refreshed = load_account_config(account_root)
    assert refreshed.account_token == "fresh-account-token"
    # Other fields preserved.
    assert refreshed.platform_url == account_cfg.platform_url
    assert refreshed.machine_name == account_cfg.machine_name
    # The browser code is surfaced for manual fallback.
    assert "WX7K-9Q2P" in result.output


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("app.example.com", "https://app.example.com"),
        ("https://app.example.com/", "https://app.example.com"),
        ("https://app.example.com/some/path", "https://app.example.com"),
        ("HTTP://App.Example.com:9000", "http://App.Example.com:9000"),
        ("localhost:8000", "http://localhost:8000"),
        ("127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("'  app.example.com  '", "https://app.example.com"),
    ],
)
def test_normalize_platform_url(raw, expected):
    from cinna.account import _normalize_platform_url

    assert _normalize_platform_url(raw) == expected


def test_normalize_platform_url_rejects_empty():
    import click

    from cinna.account import _normalize_platform_url

    with pytest.raises(click.ClickException):
        _normalize_platform_url("   ")


@patch("cinna.account.webbrowser.open")
@patch("cinna.account.time.sleep", lambda _s: None)
@patch("cinna.account._install_context_package", return_value=True)
@patch("cinna.account._login_poll")
@patch("cinna.account._login_start")
def test_login_new_account_in_empty_dir(
    mock_start, mock_poll, _ctx, _browser, runner, tmp_path, monkeypatch
):
    empty = tmp_path / "fresh"
    empty.mkdir()
    monkeypatch.chdir(empty)
    mock_start.return_value = {
        "device_code": "dev-1",
        "user_code": "AB12-CD34",
        "verification_uri_complete": "https://app.example.com/device?code=AB12-CD34",
    }
    mock_poll.return_value = {"status": "authorized", "account_token": "new-tok"}

    result = runner.invoke(cli, ["login", "app.example.com"])
    assert result.exit_code == 0, result.output

    # Account workspace materialized in the (empty) cwd.
    cfg = load_account_config(empty)
    assert cfg.account_token == "new-tok"
    assert cfg.platform_url == "https://app.example.com"
    assert (empty / "agents").is_dir()


@patch("cinna.account.webbrowser.open")
@patch("cinna.account.time.sleep", lambda _s: None)
@patch("cinna.account._install_context_package", return_value=True)
@patch("cinna.account._login_poll")
@patch("cinna.account._login_start")
def test_login_new_account_prompts_subfolder_when_not_empty(
    mock_start, mock_poll, _ctx, _browser, runner, tmp_path, monkeypatch
):
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "README.md").write_text("not empty\n")
    monkeypatch.chdir(busy)
    mock_start.return_value = {
        "device_code": "dev-1",
        "verification_uri": "https://app.example.com/device",
    }
    mock_poll.return_value = {"status": "authorized", "account_token": "sub-tok"}

    # Provide the subfolder name at the prompt.
    result = runner.invoke(cli, ["login", "app.example.com"], input="team-cinna\n")
    assert result.exit_code == 0, result.output

    cfg = load_account_config(busy / "team-cinna")
    assert cfg.account_token == "sub-tok"
    # Original folder contents untouched.
    assert (busy / "README.md").exists()


@patch("cinna.account.webbrowser.open")
@patch("cinna.account.time.sleep", lambda _s: None)
@patch("cinna.account._install_context_package", return_value=True)
@patch("cinna.account._login_poll")
@patch("cinna.account._login_start")
def test_login_new_account_prompts_for_domain(
    mock_start, mock_poll, _ctx, _browser, runner, tmp_path, monkeypatch
):
    empty = tmp_path / "fresh2"
    empty.mkdir()
    monkeypatch.chdir(empty)
    mock_start.return_value = {
        "device_code": "dev-1",
        "verification_uri": "https://app.example.com/device",
    }
    mock_poll.return_value = {"status": "authorized", "account_token": "tok"}

    # No domain arg → prompted; type it in.
    result = runner.invoke(cli, ["login"], input="app.example.com\n")
    assert result.exit_code == 0, result.output
    assert load_account_config(empty).platform_url == "https://app.example.com"


@patch("cinna.account.httpx.post")
def test_login_unsupported_backend_is_explained(
    mock_post, runner, account_root, monkeypatch
):
    import httpx

    monkeypatch.chdir(account_root)
    mock_post.return_value = httpx.Response(404, json={"detail": "not found"})
    result = runner.invoke(cli, ["login"])
    assert result.exit_code != 0
    assert "does not support 'cinna login'" in result.output
    assert "cinna account setup" in result.output


@patch("cinna.account.time.sleep", lambda _s: None)
@patch("cinna.account._login_poll")
def test_poll_until_authorized_waits_then_returns(mock_poll):
    from cinna.account import _poll_until_authorized

    mock_poll.side_effect = [
        {"status": "authorization_pending"},
        {"status": "slow_down"},
        {"status": "authorized", "account_token": "tok"},
    ]
    result = _poll_until_authorized("https://p", "dev-1", interval=1, expires_in=60)
    assert result["account_token"] == "tok"
    assert mock_poll.call_count == 3


@patch("cinna.account.time.sleep", lambda _s: None)
@patch("cinna.account._login_poll")
def test_poll_until_authorized_raises_on_denied(mock_poll):
    import click

    from cinna.account import _poll_until_authorized

    mock_poll.return_value = {"status": "access_denied"}
    with pytest.raises(click.ClickException, match="denied"):
        _poll_until_authorized("https://p", "dev-1", interval=1, expires_in=60)


# --- cinna skills list / publish ---


ADDONS_PAYLOAD = {
    "agent_id": "agent-123",
    "environment_id": "env-1",
    "addons": [
        {
            "key": "plugin:link-1",
            "kind": "plugin",
            "source": "marketplace",
            "name": "pdf-tools",
            "display_name": "PDF Tools",
            "version": "2.1.0",
            "status": "ok",
            "status_code": None,
            "can_manage": True,
            "published_package_id": None,
        },
        {
            "key": "skill:local:report",
            "kind": "skill",
            "source": "local",
            "name": "report",
            "display_name": "report",
            "version": "1.0.1",
            "status": "ok",
            "status_code": None,
            "can_share": True,
            "published_package_id": "pkg-uuid",
        },
        {
            "key": "skill:local:draft",
            "kind": "skill",
            "source": "local",
            "name": "draft",
            "display_name": "draft",
            "status": "warning",
            "status_code": "secrets",
            "skills": [
                {
                    "name": "draft",
                    "source": "local",
                    "warning": {
                        "code": "secrets",
                        "message": "This skill holds files that look like key material.",
                        "paths": [".env"],
                    },
                }
            ],
            "can_share": False,
            "published_package_id": None,
        },
    ],
    "counts": {"plugins": 1, "skills": 2, "local_skills": 2},
    "skills_error": None,
    "can_add": True,
}


@patch("cinna.account.AccountClient")
def test_skills_list_renders_kind_source_status_name(
    mock_client_cls, runner, account_root, monkeypatch
):
    """One row per addon, carrying kind / source / status / name."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = ADDONS_PAYLOAD

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.get_agent_addons.assert_called_once_with("agent-123")
    assert "plugin" in result.output and "marketplace" in result.output
    assert "pdf-tools" in result.output
    assert "report" in result.output
    # The status column carries the server's code...
    assert "secrets" in result.output
    # ...and the platform's own sentence (plus its paths) follows the table,
    # rather than the CLI inventing copy or dropping it.
    assert "This skill holds files that look like key material." in result.output
    assert ".env" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_shows_each_addons_version(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A skill's version is a line in its own SKILL.md — the row reports it."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = ADDONS_PAYLOAD

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "1.0.1" in result.output and "2.1.0" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_keeps_a_bracketed_version_intact(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A version is free text, and Rich eats square brackets as markup.

    `1.0[beta]` rendering as `1.0` would silently mis-report the one fact the
    column exists for.
    """
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = {
        **ADDONS_PAYLOAD,
        "addons": [{**ADDONS_PAYLOAD["addons"][1], "version": "1.0[beta]"}],
    }

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "1.0[beta]" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_says_a_blank_version_can_be_a_stale_index(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`draft` carries no version, and the reason may be the index, not the file.

    The addons route is cache-only, and an environment built before skills
    carried a version reports none until a refresh backfills it — a blank that
    means "not read yet", not "not written".
    """
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = ADDONS_PAYLOAD

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "refresh or publish" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_omits_the_version_caveat_when_every_skill_has_one(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = {
        **ADDONS_PAYLOAD,
        "addons": [a for a in ADDONS_PAYLOAD["addons"] if a["name"] != "draft"],
    }

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "refresh or publish" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_marks_already_published_local_skills(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = ADDONS_PAYLOAD

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "published" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_reports_an_unreadable_skill_index(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The plugin half still lists; the missing skill half is stated, not hidden."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = {
        **ADDONS_PAYLOAD,
        "addons": ADDONS_PAYLOAD["addons"][:1],
        "skills_error": "env_not_running",
    }

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "env_not_running" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_keeps_a_bracketed_secret_path_intact(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The path IS the message on a `secrets` row.

    `config[dev].env` rendered as `config.env` would name a file that does not
    exist as the one blocking the publish.
    """
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    flagged = ADDONS_PAYLOAD["addons"][2]
    mock_client.get_agent_addons.return_value = {
        **ADDONS_PAYLOAD,
        "addons": [
            {
                **flagged,
                "skills": [
                    {
                        **flagged["skills"][0],
                        "warning": {
                            **flagged["skills"][0]["warning"],
                            "paths": ["config[dev].env"],
                        },
                    }
                ],
            }
        ],
    }

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "config[dev].env" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_never_claims_an_unread_index_is_an_empty_one(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An agent whose addons are all skills lists nothing when the index is
    unreadable — saying it carries none would be the exact false completeness
    the `skills_error` warning exists to prevent."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = {
        **ADDONS_PAYLOAD,
        "addons": [],
        "counts": {},
        "skills_error": "env_not_running",
    }

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "carries no plugins or skills" not in result.output
    assert "env_not_running" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_unknown_agent_never_calls_the_route(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(cli, ["skills", "list", "ghost"])
    assert result.exit_code != 0
    mock_client.get_agent_addons.assert_not_called()


_REVISION = {
    "id": "rev-uuid",
    "package_id": "pkg-uuid",
    "revision_number": 3,
    "version": "1.2.0",
}

_PACKAGE = {
    "id": "pkg-uuid",
    "package_id": "com.acme.report",
    "display_name": "Report",
    "visibility": "users",
    "latest_version": "1.2.0",
}


_PREVIEW = {
    "version": "1.0.2",
    "header_version": "1.0.1",
    "latest_published_version": "1.0.1",
    "package_id": "com.example.skill.report",
    "package_id_disambiguated": False,
    "is_republish": True,
    "next_revision_number": 3,
}


@patch("cinna.account.AccountClient")
def test_skills_publish_dry_run_publishes_nothing(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The preview says what a publish would take; nothing is taken."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_skill_publish_preview.return_value = _PREVIEW

    result = runner.invoke(
        cli, ["skills", "publish", "CRM Agent", "report", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    mock_client.get_skill_publish_preview.assert_called_once_with("agent-123", "report")
    mock_client.publish_agent_skill.assert_not_called()
    assert "1.0.2" in result.output
    assert "com.example.skill.report" in result.output
    # The derived version is only readable next to where it came from.
    assert "header 1.0.1" in result.output
    assert "Nothing was published" in result.output


@patch("cinna.account.AccountClient")
def test_skills_publish_dry_run_explains_a_disambiguated_package_id(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A hex tail in your own package id has no other explanation."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_skill_publish_preview.return_value = {
        **_PREVIEW,
        "package_id": "com.example.skill.report-a1b2c3d4",
        "package_id_disambiguated": True,
    }

    result = runner.invoke(
        cli, ["skills", "publish", "CRM Agent", "report", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "already taken" in result.output


@patch("cinna.account.AccountClient")
def test_skills_publish_dry_run_json_is_the_preview_payload(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_skill_publish_preview.return_value = _PREVIEW

    result = runner.invoke(
        cli, ["skills", "publish", "CRM Agent", "report", "--dry-run", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["version"] == "1.0.2"
    assert payload["next_revision_number"] == 3


@patch("cinna.account.AccountClient")
def test_skills_publish_confirms_at_a_terminal(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A human sees the derived version before the press, and may decline."""
    monkeypatch.chdir(account_root)
    monkeypatch.setattr(console, "interactive", lambda: True)
    monkeypatch.setattr(console, "confirm", lambda *a, **k: False)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_skill_publish_preview.return_value = _PREVIEW

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report"])
    assert result.exit_code != 0
    assert "1.0.2" in result.output
    mock_client.publish_agent_skill.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_publish_never_prompts_a_scripted_caller(
    mock_client_cls, runner, account_root, monkeypatch
):
    """--yes, --json and a pipe all publish straight away.

    The verb shipped without a confirmation, so an existing automation must not
    start blocking on one — and must not pay for a preview it never reads.
    """
    monkeypatch.chdir(account_root)
    monkeypatch.setattr(console, "interactive", lambda: True)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = _REVISION
    mock_client.get_skill_package.return_value = _PACKAGE

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report", "--yes"])
    assert result.exit_code == 0, result.output
    mock_client.get_skill_publish_preview.assert_not_called()
    mock_client.publish_agent_skill.assert_called_once()


@patch("cinna.account.AccountClient")
def test_skills_publish_survives_a_platform_with_no_preview_route(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The preview is a courtesy; its absence must not refuse the publish."""
    monkeypatch.chdir(account_root)
    monkeypatch.setattr(console, "interactive", lambda: True)
    monkeypatch.setattr(console, "confirm", lambda *a, **k: True)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_skill_publish_preview.side_effect = CodedRefusal(
        404, "not_found", "No such route."
    )
    mock_client.publish_agent_skill.return_value = _REVISION
    mock_client.get_skill_package.return_value = _PACKAGE

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report"])
    assert result.exit_code == 0, result.output
    mock_client.publish_agent_skill.assert_called_once()


@patch("cinna.account.AccountClient")
def test_skills_publish_refuses_a_version_the_header_could_not_carry(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A newline would inject top-level keys into the author's frontmatter."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli,
        ["skills", "publish", "CRM Agent", "report", "--version", "1.0\nname: evil"],
    )
    assert result.exit_code != 0
    assert "single line" in result.output
    mock_client.publish_agent_skill.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_publish_refuses_an_empty_version(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The server would ignore it and derive one — an override that is not."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli, ["skills", "publish", "CRM Agent", "report", "--version", "   "]
    )
    assert result.exit_code != 0
    mock_client.publish_agent_skill.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_publish_says_the_version_landed_in_skill_md(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The publish edited a workspace file the local mirror is a sync behind."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = {
        **_REVISION,
        "frontmatter": {"name": "report", "version": "1.2.0"},
    }
    mock_client.get_skill_package.return_value = _PACKAGE

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report"])
    assert result.exit_code == 0, result.output
    assert "skills/report/SKILL.md" in result.output


@patch("cinna.account.AccountClient")
def test_skills_publish_warns_when_the_header_could_not_be_stamped(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A revision with a version its own stored frontmatter lacks is the
    degraded write-back path: the catalog has the version, the file does not."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = {
        **_REVISION,
        "frontmatter": {"name": "report", "description": "Reports."},
    }
    mock_client.get_skill_package.return_value = _PACKAGE

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report"])
    assert result.exit_code == 0, result.output
    assert "could not be written" in result.output


@patch("cinna.account.AccountClient")
def test_skills_publish_stays_silent_when_the_payload_cannot_say(
    mock_client_cls, runner, account_root, monkeypatch
):
    """No frontmatter in the response is "not reported", not "not written"."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = _REVISION
    mock_client.get_skill_package.return_value = _PACKAGE

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report"])
    assert result.exit_code == 0, result.output
    assert "could not be written" not in result.output
    assert "SKILL.md" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_publish_prints_the_catalog_url(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = _REVISION
    mock_client.get_skill_package.return_value = _PACKAGE

    result = runner.invoke(
        cli, ["skills", "publish", "CRM Agent", "report", "--version", "1.2.0"]
    )
    assert result.exit_code == 0, result.output
    mock_client.publish_agent_skill.assert_called_once_with(
        "agent-123",
        "report",
        version="1.2.0",
        release_notes=None,
        visibility=None,
        grant_emails=[],
        package_id=None,
    )
    mock_client.get_skill_package.assert_called_once_with("pkg-uuid")
    assert "https://ui.example.com/catalog/skills/pkg-uuid" in result.output
    assert "com.acme.report" in result.output


@patch("cinna.account.AccountClient")
def test_skills_publish_grant_is_repeatable(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = _REVISION
    mock_client.get_skill_package.return_value = _PACKAGE

    result = runner.invoke(
        cli,
        [
            "skills",
            "publish",
            "CRM Agent",
            "report",
            "--visibility",
            "users",
            "--grant",
            "alice@example.com",
            "--grant",
            "bob@example.com",
        ],
    )
    assert result.exit_code == 0, result.output
    kwargs = mock_client.publish_agent_skill.call_args.kwargs
    assert kwargs["visibility"] == "users"
    assert kwargs["grant_emails"] == ["alice@example.com", "bob@example.com"]


@patch("cinna.account.AccountClient")
def test_skills_publish_prints_the_servers_refusal_verbatim(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A coded refusal reaches the user as the platform's own sentence."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.side_effect = CodedRefusal(
        409,
        "no_environment",
        "This agent has no environment, so its files cannot be read.",
    )

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report"])
    assert result.exit_code == 1
    assert "This agent has no environment" in result.output
    mock_client.get_skill_package.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_publish_survives_a_failed_package_lookup(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The publish already succeeded — a missing detail line must not undo it."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = _REVISION
    mock_client.get_skill_package.side_effect = PlatformError(503, "catalog down")

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report"])
    assert result.exit_code == 0, result.output
    assert "https://ui.example.com/catalog/skills/pkg-uuid" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_json_prints_the_raw_payload(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = ADDONS_PAYLOAD

    result = runner.invoke(cli, ["skills", "list", "CRM Agent", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["counts"]["local_skills"] == 2
    assert [a["name"] for a in payload["addons"]] == ["pdf-tools", "report", "draft"]


@patch("cinna.account.AccountClient")
def test_skills_publish_survives_a_transport_error_after_committing(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A dropped connection on the follow-up lookup must not report a publish
    that COMMITTED as a failure — the user would re-run and append a second
    immutable revision to the catalog."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = _REVISION
    mock_client.get_skill_package.side_effect = httpx.ConnectError("connection lost")

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report"])
    assert result.exit_code == 0, result.output
    assert "https://ui.example.com/catalog/skills/pkg-uuid" in result.output


@patch("cinna.account.AccountClient")
def test_skills_publish_json_carries_the_catalog_url(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.publish_agent_skill.return_value = _REVISION
    mock_client.get_skill_package.return_value = _PACKAGE

    result = runner.invoke(cli, ["skills", "publish", "CRM Agent", "report", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["revision"]["revision_number"] == 3
    assert payload["package"]["package_id"] == "com.acme.report"
    assert payload["catalog_url"] == "https://ui.example.com/catalog/skills/pkg-uuid"


@patch("cinna.account.AccountClient")
def test_skills_publish_refuses_a_grant_that_would_share_nothing(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`--grant` without `--visibility users` is refused before anything is written.

    The server would accept it: it stores the grant unconditionally, but
    `user_can_see` only consults grants for a `users` package, so a private
    publish with `--grant` succeeds and shares nothing. The revision is
    immutable, so the correction costs a permanent extra one — the refusal has
    to come before the call.
    """
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli,
        ["skills", "publish", "CRM Agent", "report", "--grant", "alice@example.com"],
    )
    assert result.exit_code != 0
    assert "--visibility users" in result.output
    mock_client.publish_agent_skill.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_publish_refuses_a_grant_on_a_public_package(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING

    result = runner.invoke(
        cli,
        [
            "skills", "publish", "CRM Agent", "report",
            "--visibility", "public",
            "--grant", "alice@example.com",
        ],
    )
    assert result.exit_code != 0
    mock_client.publish_agent_skill.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_list_empty_is_stated_not_celebrated(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = {
        "agent_id": "agent-123",
        "addons": [],
        "counts": {"plugins": 0, "skills": 0, "local_skills": 0},
        "skills_error": None,
    }

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "no plugins or skills yet" in result.output
    assert "✓" not in result.output


def _proxied_response(status: int, body: dict) -> httpx.Response:
    """A mirrored api-proxy answer.

    The marker header is the whole distinction the hatch draws: present means
    the inner route ran, absent means the hatch itself refused.
    """
    return httpx.Response(status, json=body, headers={"X-Cinna-Proxied": "1"})


# --- cinna skills: install / uninstall / update / toggle / refresh ---


# The shapes below mirror the platform's own payloads (SkillPackagesPublic,
# SkillPackageDetailPublic, AgentAddonsPublic, PluginSyncResponse) — in
# particular that an install's version, update flag and link id live on the
# row's `link`, and that a revision is dated by `published_at`. Flattening any
# of that here would make the tests agree with a CLI that cannot read the API.

CATALOG_LISTING = {
    "count": 2,
    "data": [
        {
            "id": "11111111-1111-4111-8111-111111111111",
            "package_id": "localhost.skill.dad-jokes",
            "name": "dad-jokes",
            "display_name": "Dad Jokes",
            "description": "Groan-worthy one-line puns.",
            "visibility": "public",
            "latest_version": "1.1.0",
            "publisher_name": "Ana Publisher",
            "is_listed": True,
            "can_manage": True,
        },
        {
            "id": "22222222-2222-4222-8222-222222222222",
            "package_id": "localhost.skill.pdf-report",
            "name": "pdf-report",
            "display_name": "PDF Report",
            "description": "Renders a report.",
            "visibility": "private",
            "latest_version": "2.0.0",
            "publisher_name": "Someone Else",
            "is_listed": True,
            "can_manage": False,
        },
    ],
}

PACKAGE_DETAIL = {
    "id": "11111111-1111-4111-8111-111111111111",
    "package_id": "localhost.skill.dad-jokes",
    "display_name": "Dad Jokes",
    "visibility": "users",
    "latest_version": "1.1.0",
    "is_listed": True,
    "can_manage": True,
    "revisions": [
        {
            "revision_number": 1,
            "version": "1.0.0",
            "published_at": "2026-01-02T10:00:00",
            "created_at": None,
            "release_notes": "first cut",
            "size_bytes": 2048,
        },
        {
            "revision_number": 2,
            "version": "1.1.0",
            "published_at": "2026-02-03T10:00:00",
            "created_at": None,
            "release_notes": "punchline fixes",
            "size_bytes": 4096,
        },
    ],
}

INSTALLED_ADDONS = {
    "agent_id": "agent-123",
    "addons": [
        {
            "key": "plugin:link-77",
            "kind": "skill",
            "source": "catalog",
            "marketplace_name": "Instance catalog",
            "name": "dad-jokes",
            "display_name": "Dad Jokes",
            # The row's own `version` is the installed one; everything about
            # the *install* lives on `link`, which is where the CLI has to
            # read it from.
            "version": "1.0.0",
            "link": {
                "id": "link-77",
                "installed_version": "1.0.0",
                "latest_version": "1.1.0",
                "has_update": True,
                "disabled": False,
                "conversation_mode": True,
                "building_mode": True,
                "skill_package_id": "11111111-1111-4111-8111-111111111111",
            },
            "status": "ok",
            "published_package_id": None,
        },
        {
            "key": "skill:local:report",
            "kind": "skill",
            "source": "local",
            "name": "report",
            "version": "1.0.1",
            "status": "ok",
            "can_share": True,
        },
    ],
    "counts": {"plugins": 1, "skills": 2, "local_skills": 1},
    "skills_error": None,
}


@patch("cinna.account.AccountClient")
def test_skills_install_takes_a_package_id_not_a_uuid(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The id a publish reports and the catalog prints is the reverse-DNS one;
    the route wants a UUID. Resolving between them is the CLI's job."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.install_skill_on_agent.return_value = {
        "success": True,
        "message": "Skill installed",
        "plugin_link": {"id": "link-77", "installed_version": "1.1.0"},
    }

    result = runner.invoke(
        cli, ["skills", "install", "CRM Agent", "localhost.skill.dad-jokes"]
    )
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.install_skill_on_agent.assert_called_once_with(
        "agent-123",
        "11111111-1111-4111-8111-111111111111",
        revision_number=None,
        conversation_mode=True,
        building_mode=True,
    )
    assert "1.1.0" in result.output


@patch("cinna.account.AccountClient")
def test_skills_install_conversation_only_turns_the_other_mode_off(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.install_skill_on_agent.return_value = {}

    result = runner.invoke(
        cli,
        ["skills", "install", "CRM Agent", "dad-jokes", "--conversation-only"],
    )
    assert result.exit_code == 0, result.output + result.stderr
    _, kwargs = mock_client.install_skill_on_agent.call_args
    assert kwargs["conversation_mode"] is True
    assert kwargs["building_mode"] is False


@patch("cinna.account.AccountClient")
def test_skills_install_refuses_both_only_flags(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Both flags together would install a skill offered nowhere."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value

    result = runner.invoke(
        cli,
        [
            "skills", "install", "CRM Agent", "dad-jokes",
            "--conversation-only", "--building-only",
        ],
    )
    assert result.exit_code != 0
    mock_client.install_skill_on_agent.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_install_already_installed_is_a_sentence_with_a_next_step(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A 409 is not a failure of intent — the skill IS on the agent. The one
    useful addition is which state they are in, and what moves it."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS
    mock_client.install_skill_on_agent.side_effect = CodedRefusal(
        409, "already_installed", "Dad Jokes is already installed on CRM Agent."
    )

    result = runner.invoke(
        cli, ["skills", "install", "CRM Agent", "localhost.skill.dad-jokes"]
    )
    combined = result.output + result.stderr
    assert result.exit_code == 1
    assert "already installed" in combined
    # The row says a newer revision exists, so the next step is the update verb.
    assert "cinna skills update crm-agent dad-jokes" in combined
    # And never the raw body.
    assert '"code"' not in combined


@patch("cinna.account.AccountClient")
def test_skills_uninstall_resolves_the_link_id_from_the_row(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A user should never learn that a link id exists."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS
    mock_client.uninstall_agent_plugin.return_value = {}

    result = runner.invoke(
        cli, ["skills", "uninstall", "CRM Agent", "dad-jokes", "--yes"]
    )
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.uninstall_agent_plugin.assert_called_once_with("agent-123", "link-77")


@patch("cinna.account.AccountClient")
def test_skills_uninstall_explains_that_a_local_skill_is_not_an_install(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`report` is a folder in the agent's workspace. A 404 from a route that
    was never going to match is a worse answer than the reason."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS

    result = runner.invoke(cli, ["skills", "uninstall", "CRM Agent", "report", "--yes"])
    combined = result.output + result.stderr
    assert result.exit_code != 0
    assert "own skills" in combined
    mock_client.uninstall_agent_plugin.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_uninstall_unknown_name_lists_what_the_agent_carries(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS

    result = runner.invoke(cli, ["skills", "uninstall", "CRM Agent", "ghost", "--yes"])
    combined = result.output + result.stderr
    assert result.exit_code != 0
    assert "dad-jokes" in combined and "report" in combined


@patch("cinna.account.AccountClient")
def test_skills_update_reports_the_version_it_moved(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS
    mock_client.upgrade_agent_plugin.return_value = {
        "success": True,
        "message": "Plugin upgraded",
        "plugin_link": {"id": "link-77", "installed_version": "1.1.0"},
    }

    result = runner.invoke(cli, ["skills", "update", "CRM Agent", "dad-jokes"])
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.upgrade_agent_plugin.assert_called_once_with("agent-123", "link-77")
    assert "1.0.0" in result.output and "1.1.0" in result.output


@patch("cinna.account.AccountClient")
def test_skills_toggle_sends_only_the_switches_that_were_named(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The update is partial: --disable must not reset the mode flags."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS
    mock_client.update_agent_plugin.return_value = {
        "success": True,
        "message": "Plugin updated",
        "plugin_link": {
            "id": "link-77",
            "disabled": True,
            "conversation_mode": True,
            "building_mode": True,
        },
    }

    result = runner.invoke(
        cli, ["skills", "toggle", "CRM Agent", "dad-jokes", "--disable"]
    )
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.update_agent_plugin.assert_called_once_with(
        "agent-123",
        "link-77",
        enabled=False,
        conversation_mode=None,
        building_mode=None,
    )
    # The link is stored `disabled`, so what the client sends is the inverse —
    # a body carrying `enabled` is a field the server ignores, not an error.
    assert "no" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_marks_a_disabled_install(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A disabled link still lists, still reports a version, and is not an
    error — nothing else in the row would say the engine is not loading it."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = {
        **INSTALLED_ADDONS,
        "addons": [
            {
                **INSTALLED_ADDONS["addons"][0],
                "link": {**INSTALLED_ADDONS["addons"][0]["link"], "disabled": True},
            },
            INSTALLED_ADDONS["addons"][1],
        ],
    }

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "disabled" in result.output


@patch("cinna.account.AccountClient")
def test_skills_toggle_with_no_switch_changes_nothing(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS

    result = runner.invoke(cli, ["skills", "toggle", "CRM Agent", "dad-jokes"])
    assert result.exit_code != 0
    mock_client.update_agent_plugin.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_refresh_survives_a_platform_without_the_plugin_half(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The skill index is the half people are waiting on; refreshing it is not
    undone by a second route that is not there."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_skills.return_value = {"status": "ok"}
    mock_client.refresh_agent_addons.side_effect = PlatformError(404, "no such route")

    result = runner.invoke(cli, ["skills", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.refresh_agent_skills.assert_called_once_with("agent-123")
    assert "Refreshed" in result.output


# --- cinna skills list: the pending-update signal ---


@patch("cinna.account.AccountClient")
def test_skills_list_marks_an_addon_with_a_newer_revision(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An agent stuck at 1.0.0 with 1.1.0 available must not look identical to
    an up-to-date one — the whole reason the Version column exists."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "1.0.0" in result.output and "1.1.0" in result.output
    assert "→" in result.output
    # And the glance is followed by the command that closes the gap.
    assert "cinna skills update crm-agent dad-jokes" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_stays_quiet_when_everything_is_current(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = {
        **INSTALLED_ADDONS,
        "addons": [
            {
                **INSTALLED_ADDONS["addons"][0],
                "link": {**INSTALLED_ADDONS["addons"][0]["link"], "has_update": False},
            },
            INSTALLED_ADDONS["addons"][1],
        ],
    }

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "newer" not in result.output
    assert "cinna skills update" not in result.output


# --- cinna skills: catalog browsing ---


@patch("cinna.account.AccountClient")
def test_skills_catalog_lists_package_ids(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING

    result = runner.invoke(cli, ["skills", "catalog"])
    assert result.exit_code == 0, result.output
    assert "localhost.skill.dad-jokes" in result.output
    assert "Dad Jokes" in result.output


@patch("cinna.account.AccountClient")
def test_skills_revisions_reads_release_notes_not_notes(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The publisher fills `release_notes`; a column reading `notes` would be
    permanently blank."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL

    result = runner.invoke(cli, ["skills", "revisions", "localhost.skill.dad-jokes"])
    assert result.exit_code == 0, result.output
    assert "punchline fixes" in result.output
    # Newest first: the answer people came for is the top row.
    top = result.output.index("punchline fixes")
    assert top < result.output.index("first cut")


COMAINTAINED_DETAIL = {
    **PACKAGE_DETAIL,
    "revisions": [
        {
            **PACKAGE_DETAIL["revisions"][0],
            "published_by": {"user_id": "u-a", "display_name": "Ann"},
            "base_revision_number": None,
        },
        {
            **PACKAGE_DETAIL["revisions"][1],
            "published_by": {"user_id": "u-b", "display_name": "Bob"},
            "base_revision_number": 1,
        },
        {
            "revision_number": 3,
            "version": "1.2.0",
            "published_at": "2026-03-04T10:00:00",
            "release_notes": "x",
            # The sharer's account is gone.
            "published_by": None,
            "base_revision_number": 2,
        },
    ],
}


@patch("cinna.account.AccountClient")
def test_skills_revisions_names_who_shared_each_and_its_base(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "200")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = COMAINTAINED_DETAIL

    result = runner.invoke(cli, ["skills", "revisions", "localhost.skill.dad-jokes"])
    assert result.exit_code == 0, result.output
    assert "Shared by" in result.output and "Based on" in result.output
    lines = result.output.splitlines()
    rev3 = next(line for line in lines if "1.2.0" in line)
    rev2 = next(line for line in lines if "1.1.0" in line)
    rev1 = next(line for line in lines if "1.0.0" in line)
    assert "Version 2" in rev3 and "—" in rev3
    assert "Bob" in rev2 and "Version 1" in rev2
    assert "Ann" in rev1 and "Version" not in rev1 and rev1.count("—") == 1


@patch("cinna.account.AccountClient")
def test_skills_revisions_renders_an_older_server_without_the_new_fields(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A server before co-maintainers sends neither field: dashes, no crash."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "200")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL

    result = runner.invoke(cli, ["skills", "revisions", "localhost.skill.dad-jokes"])
    assert result.exit_code == 0, result.output
    rev2 = next(line for line in result.output.splitlines() if "1.1.0" in line)
    assert rev2.count("—") == 2


@patch("cinna.account.AccountClient")
def test_skills_revisions_json_passes_the_new_fields_through(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = COMAINTAINED_DETAIL

    result = runner.invoke(
        cli, ["skills", "revisions", "localhost.skill.dad-jokes", "--json"]
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert [r["revision_number"] for r in rows] == [3, 2, 1]
    assert rows[0]["published_by"] is None
    assert rows[1]["published_by"] == {"user_id": "u-b", "display_name": "Bob"}
    assert rows[1]["base_revision_number"] == 1
    assert rows[2]["base_revision_number"] is None


@patch("cinna.account.AccountClient")
def test_skills_show_falls_back_to_the_package_when_content_is_unreachable(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The SKILL.md is a bonus; the package detail is the answer."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.get_skill_revision_content.side_effect = PlatformError(500, "boom")

    result = runner.invoke(cli, ["skills", "show", "dad-jokes"])
    assert result.exit_code == 0, result.output
    assert "localhost.skill.dad-jokes" in result.output


@patch("cinna.account.AccountClient")
def test_skills_show_names_a_revision_that_does_not_exist(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL

    result = runner.invoke(cli, ["skills", "show", "dad-jokes", "--revision", "9"])
    combined = result.output + result.stderr
    assert result.exit_code != 0
    assert "no revision 9" in combined


@patch("cinna.account.AccountClient")
def test_skills_unknown_package_is_a_sentence_with_a_next_command(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = {"count": 0, "data": []}

    result = runner.invoke(cli, ["skills", "revisions", "ghost"])
    combined = result.output + result.stderr
    assert result.exit_code != 0
    assert "No catalog package matches 'ghost'" in combined
    assert "cinna skills catalog" in combined


# --- cinna skills: sharing ---


@patch("cinna.account.AccountClient")
def test_skills_grants_warns_when_the_visibility_ignores_them(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A grant on a private package is stored and shares nothing."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = {
        **PACKAGE_DETAIL,
        "visibility": "private",
    }
    mock_client.list_skill_grants.return_value = {
        "data": [{"user_id": "user-1", "email": "ana@example.com"}]
    }

    result = runner.invoke(cli, ["skills", "grants", "dad-jokes"])
    assert result.exit_code == 0, result.output
    assert "ana@example.com" in result.output
    assert "ignored" in result.output


@patch("cinna.account.AccountClient")
def test_skills_revoke_resolves_the_email_to_a_user_id(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Revoke is addressed by user id; nobody has one."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.list_skill_grants.return_value = {
        # A grant row carries its own `id` as well as the `user_id`; revoking
        # addresses the user, and sending the grant id would delete nothing
        # and report success.
        "data": [
            {
                "id": "grant-row-9",
                "user_id": "user-1",
                "user_email": "ana@example.com",
            }
        ]
    }
    mock_client.revoke_skill_access.return_value = {}

    result = runner.invoke(
        cli,
        ["skills", "revoke", "dad-jokes", "--user", "ana@example.com", "--yes"],
    )
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.revoke_skill_access.assert_called_once_with(
        "11111111-1111-4111-8111-111111111111", "user-1"
    )


@patch("cinna.account.AccountClient")
def test_skills_revoke_says_who_is_actually_named(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.list_skill_grants.return_value = {
        "data": [{"user_id": "user-1", "email": "ana@example.com"}]
    }

    result = runner.invoke(
        cli, ["skills", "revoke", "dad-jokes", "--user", "bob@example.com", "--yes"]
    )
    combined = result.output + result.stderr
    assert result.exit_code != 0
    assert "ana@example.com" in combined
    mock_client.revoke_skill_access.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_visibility_users_with_nobody_named_shares_nothing(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = {
        **PACKAGE_DETAIL,
        "visibility": "private",
    }
    mock_client.update_skill_package.return_value = {"visibility": "users"}
    mock_client.list_skill_grants.return_value = {"data": []}

    result = runner.invoke(cli, ["skills", "visibility", "dad-jokes", "users"])
    assert result.exit_code == 0, result.output
    mock_client.update_skill_package.assert_called_once_with(
        "11111111-1111-4111-8111-111111111111", visibility="users"
    )
    assert "shares it with" in result.output


@patch("cinna.account.AccountClient")
def test_skills_delist_asks_before_it_hides_a_package(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL

    # No TTY under the runner, so the confirmation takes its default: No.
    result = runner.invoke(cli, ["skills", "delist", "dad-jokes"])
    assert result.exit_code != 0
    mock_client.delist_skill_package.assert_not_called()

    result = runner.invoke(cli, ["skills", "delist", "dad-jokes", "--yes"])
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.delist_skill_package.assert_called_once_with(
        "11111111-1111-4111-8111-111111111111"
    )


# --- cinna api: ids that were never valid, and refs that are ---


@patch("cinna.account.AccountClient")
def test_api_refuses_an_elided_id_before_calling_anything(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An id copied out of a truncated cell reaches the API as a well-formed
    path and comes back '404 Agent not found' — which reads as a missing agent
    rather than a mangled id."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value

    result = runner.invoke(
        cli, ["api", "GET", "agents/f0506e24-3740-4fe3…/addons"]
    )
    combined = result.output + result.stderr
    assert result.exit_code != 0
    assert "elided" in combined
    mock_client.api_proxy.assert_not_called()


@patch("cinna.account.AccountClient")
def test_api_accepts_the_agent_references_every_other_verb_takes(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.api_proxy.return_value = _proxied_response(200, {"addons": []})

    result = runner.invoke(cli, ["api", "GET", "agents/crm-agent/addons"])
    assert result.exit_code == 0, result.output + result.stderr
    args, kwargs = mock_client.api_proxy.call_args
    assert args[1] == "agents/agent-123/addons"


@patch("cinna.account.AccountClient")
def test_api_leaves_a_path_it_cannot_resolve_exactly_as_typed(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`agents/` is a route prefix as well as a collection: resolution is
    sugar, and sugar may never break the escape hatch."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.side_effect = RuntimeError("listing is down")
    mock_client.api_proxy.return_value = _proxied_response(200, {"data": []})

    result = runner.invoke(cli, ["api", "GET", "agents/search"])
    assert result.exit_code == 0, result.output + result.stderr
    args, _ = mock_client.api_proxy.call_args
    assert args[1] == "agents/search"


@patch("cinna.account.cli_version_status")
@patch("cinna.account.probe_account_token")
def test_account_status_labels_an_editable_checkout(
    mock_probe, mock_cli_status, runner, account_root, monkeypatch
):
    """A `uv tool install -e` checkout reports the version it was installed at
    forever. Flagging that as 'behind the pin' explains missing features with
    version skew that does not exist — the misdiagnosis this label prevents."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_probe.return_value = "valid"
    mock_cli_status.return_value = {
        "installed": "0.2.5",
        "required": "0.4.0",
        "state": "unknown",
        "editable": "/Users/dev/cinna-cli",
    }

    result = runner.invoke(cli, ["account", "status"])
    assert result.exit_code == 0, result.output
    assert "editable checkout" in result.output
    assert "platform pins 0.4.0" in result.output
    assert "behind the platform pin" not in result.output


@patch("cinna.account.AccountClient")
def test_a_destructive_verb_under_json_has_to_be_told_to_go_ahead(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`publish` may skip its preview under --json — it creates. Here the
    default has to be "don't", and a prompt would corrupt the stream."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = INSTALLED_ADDONS

    result = runner.invoke(
        cli, ["skills", "uninstall", "CRM Agent", "dad-jokes", "--json"]
    )
    combined = result.output + result.stderr
    assert result.exit_code != 0
    assert "--yes" in combined
    mock_client.uninstall_agent_plugin.assert_not_called()


@patch("cinna.account.AccountClient")
def test_a_package_resolved_by_uuid_stays_addressable(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The detail route need not repeat the id it was called with; a `None`
    reaching a URL would fail as a 404 several calls later."""
    monkeypatch.chdir(account_root)
    uuid = "11111111-1111-4111-8111-111111111111"
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.get_skill_package.return_value = {
        "package_id": "localhost.skill.dad-jokes",
        "visibility": "users",
        "revisions": [],
    }
    mock_client.list_skill_grants.return_value = {"data": []}

    result = runner.invoke(cli, ["skills", "grants", uuid])
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.list_skill_grants.assert_called_once_with(uuid)
    mock_client.list_skill_catalog.assert_not_called()


@patch("cinna.account.AccountClient")
def test_skills_catalog_filters_on_the_rows_not_the_route(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`GET /skills/catalog` takes no parameters, so --search/--mine narrow the
    rows. Passing them to the route would look like filtering and do nothing."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING

    result = runner.invoke(cli, ["skills", "catalog", "--search", "pdf"])
    assert result.exit_code == 0, result.output
    mock_client.list_skill_catalog.assert_called_once_with()
    assert "pdf-report" in result.output
    assert "dad-jokes" not in result.output

    # --mine keeps only what this account can manage.
    result = runner.invoke(cli, ["skills", "catalog", "--mine"])
    assert result.exit_code == 0, result.output
    assert "dad-jokes" in result.output
    assert "pdf-report" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_catalog_search_matches_the_description_too(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A package is looked for by what it does as often as by what it is called."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING

    result = runner.invoke(cli, ["skills", "catalog", "--search", "puns"])
    assert result.exit_code == 0, result.output
    assert "dad-jokes" in result.output


@patch("cinna.account.AccountClient")
def test_skills_refresh_that_could_not_read_the_index_is_not_a_success(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The route answers **200** with the reason in `error`. A green check
    there sends the reader back to `list` to discover for themselves that
    nothing changed."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_skills.return_value = {
        "agent_id": "agent-123",
        "skills": [],
        "error": "adapter_error",
    }
    mock_client.refresh_agent_addons.return_value = {}

    result = runner.invoke(cli, ["skills", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "adapter_error" in result.output
    assert "restart-env" in result.output
    assert "✓" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_refresh_names_the_rebuild_verb_for_a_pre_feature_environment(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`adapter_unsupported` is the one code where restarting is guaranteed not
    to help: a container built before agent skills has no /config/skills route,
    and re-running the same image cannot grow one. Only a rebuild can."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_skills.return_value = {
        "agent_id": "agent-123",
        "skills": [],
        "error": "adapter_unsupported",
    }
    mock_client.refresh_agent_addons.return_value = {}

    result = runner.invoke(cli, ["skills", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "adapter_unsupported" in result.output
    assert "cinna agent rebuild-env crm-agent" in result.output
    assert "restart" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_refresh_still_names_restart_when_the_adapter_errors(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The per-code routing must not cost the code that already had the right
    remedy: an environment that is up but not answering does want a restart."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_skills.return_value = {
        "agent_id": "agent-123",
        "skills": [],
        "error": "adapter_error",
    }
    mock_client.refresh_agent_addons.return_value = {}

    result = runner.invoke(cli, ["skills", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "cinna agent restart-env crm-agent" in result.output
    assert "rebuild-env" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_refresh_tells_a_sleeping_environment_to_be_woken(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Nothing is broken when the environment is simply asleep, so neither
    heavy verb applies — waking it is the whole fix."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_skills.return_value = {
        "agent_id": "agent-123",
        "skills": [],
        "error": "env_not_running",
    }
    mock_client.refresh_agent_addons.return_value = {}

    result = runner.invoke(cli, ["skills", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "wake it" in result.output
    assert "restart-env" not in result.output
    assert "rebuild-env" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_refresh_names_a_re_read_for_a_parse_error(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`parse_error` is the fourth code the platform emits, and the one the
    fallback used to swallow: the environment answered, the payload just was
    not an index, so re-reading is the fix and is worth naming."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_skills.return_value = {
        "agent_id": "agent-123",
        "skills": [],
        "error": "parse_error",
    }
    mock_client.refresh_agent_addons.return_value = {}

    result = runner.invoke(cli, ["skills", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "cinna skills refresh crm-agent" in result.output
    assert "restart-env" not in result.output
    assert "rebuild-env" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_refresh_invents_no_remedy_for_an_unknown_code(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A code this build cannot name a fix for gets the generic line. Guessing
    a verb is how the caller ends up in a loop that cannot close."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.refresh_agent_skills.return_value = {
        "agent_id": "agent-123",
        "skills": [],
        "error": "some_future_reason",
    }
    mock_client.refresh_agent_addons.return_value = {}

    result = runner.invoke(cli, ["skills", "refresh", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "some_future_reason" in result.output
    assert "Refresh again" in result.output
    assert "restart-env" not in result.output
    assert "rebuild-env" not in result.output


def _addons_with_skills_error(code: str) -> dict:
    """An addons payload whose plugin half is readable and skill half is not."""
    return {**INSTALLED_ADDONS, "skills_error": code}


@patch("cinna.account.AccountClient")
def test_skills_list_points_a_stale_index_at_the_refresh_verb(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`parse_error` is the code a re-read can actually clear — the environment
    answered, the payload just was not an index."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = _addons_with_skills_error(
        "parse_error"
    )

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "cinna skills refresh crm-agent" in result.output
    assert "restart-env" not in result.output
    assert "rebuild-env" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_names_the_rebuild_verb_for_a_pre_feature_environment(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`list` is the read command an LLM caller reaches first, and it used to
    hardcode "Rebuild it with: cinna skills refresh" for every code — the wrong
    verb attached to the one action that cannot fix `adapter_unsupported`."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = _addons_with_skills_error(
        "adapter_unsupported"
    )

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "only plugins are listed above" in result.output
    assert "cinna agent rebuild-env crm-agent" in result.output
    assert "refresh" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_names_the_restart_verb_when_the_adapter_errors(
    mock_client_cls, runner, account_root, monkeypatch
):
    """An environment that is up but unreachable wants a restart — the remedy
    `list` never offered, because it offered a refresh for everything."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = _addons_with_skills_error(
        "adapter_error"
    )

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "cinna agent restart-env crm-agent" in result.output
    assert "rebuild-env" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_names_no_heavy_verb_for_a_sleeping_environment(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Nothing is broken; it is asleep. Both container verbs would be theatre."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = _addons_with_skills_error(
        "env_not_running"
    )

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "asleep" in result.output
    assert "restart-env" not in result.output
    assert "rebuild-env" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_relist_is_the_undo_delist_has_no_route_for(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = {**PACKAGE_DETAIL, "is_listed": False}
    mock_client.update_skill_package.return_value = {"is_listed": True}

    result = runner.invoke(cli, ["skills", "relist", "dad-jokes"])
    assert result.exit_code == 0, result.output + result.stderr
    mock_client.update_skill_package.assert_called_once_with(
        "11111111-1111-4111-8111-111111111111", is_listed=True
    )


@patch("cinna.account.AccountClient")
def test_a_partial_environment_sync_is_not_hidden_by_a_green_check(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The link row is written and the call returns 200 while the running
    environments did not pick the change up — exactly the case where the
    catalog and the live agent disagree."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.install_skill_on_agent.return_value = {
        "success": True,
        "message": "Skill added",
        "plugin_link": {"id": "link-77", "installed_version": "1.1.0"},
        "total_environments": 2,
        "failed_syncs": 1,
        "partial_failures": True,
    }

    result = runner.invoke(cli, ["skills", "install", "CRM Agent", "dad-jokes"])
    assert result.exit_code == 0, result.output
    assert "1 of 2 environment(s) did not pick it up" in result.output
    assert "restart-env" in result.output


@patch("cinna.account.AccountClient")
def test_a_pre_feature_environment_is_not_reported_as_a_failed_sync(
    mock_client_cls, runner, account_root, monkeypatch
):
    """`unsupported_syncs` is not a partial failure: the link row is written
    and correct, and there is nothing to retry. Offering "restart or try
    again" would be an instruction to repeat something that already worked,
    followed by a restart that cannot change the outcome."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.install_skill_on_agent.return_value = {
        "success": True,
        "message": "Skill added",
        "plugin_link": {"id": "link-77", "installed_version": "1.1.0"},
        "total_environments": 2,
        "failed_syncs": 0,
        "unsupported_syncs": 1,
        "partial_failures": False,
    }

    result = runner.invoke(cli, ["skills", "install", "CRM Agent", "dad-jokes"])
    assert result.exit_code == 0, result.output
    assert "The link is updated" in result.output
    assert "1 of 2 environment(s) were built before this feature" in result.output
    assert "rebuild-env" in result.output
    assert "restart" not in result.output
    # The plain success line would read as "nothing to see here" directly under
    # a warning that says otherwise.
    assert "Skill added" not in result.output


@patch("cinna.account.AccountClient")
def test_failed_and_unsupported_syncs_are_reported_as_the_two_things_they_are(
    mock_client_cls, runner, account_root, monkeypatch
):
    """One environment that can be retried and one that cannot need both
    remedies; collapsing them loses whichever half is dropped."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.list_skill_catalog.return_value = CATALOG_LISTING
    mock_client.get_skill_package.return_value = PACKAGE_DETAIL
    mock_client.install_skill_on_agent.return_value = {
        "success": True,
        "message": "Skill added",
        "plugin_link": {"id": "link-77", "installed_version": "1.1.0"},
        "total_environments": 3,
        "failed_syncs": 1,
        "unsupported_syncs": 1,
        "partial_failures": True,
    }

    result = runner.invoke(cli, ["skills", "install", "CRM Agent", "dad-jokes"])
    assert result.exit_code == 0, result.output
    assert "1 of 3 environment(s) were built before this feature" in result.output
    assert "rebuild-env" in result.output
    assert "1 of 3 environment(s) did not pick it up" in result.output
    assert "restart-env" in result.output
    assert "Skill added" not in result.output


# --- Prompt labels, credential slots, skill credential readiness ---

# Imported at module load, before the autouse fixture replaces the attribute.
from cinna.account import _establish_sync_session as _real_establish_sync_session  # noqa: E402


@patch("cinna.account.AccountClient")
def test_agent_show_labels_each_prompt(mock_client_cls, runner, account_root, monkeypatch):
    """Rich read a bare `[workflow]` as a style tag and dropped it, so every
    prompt printed with no name above it — three unlabelled blocks."""
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123",
        "name": "CRM Agent",
        "features": {},
        "prompts": {"entrypoint": "EP text", "workflow": "WF text", "refiner": None},
        "credentials": [],
        "agent_api_status": None,
    }

    result = runner.invoke(cli, ["agent", "show", "CRM Agent", "--prompts"])
    assert result.exit_code == 0, result.output
    assert "[entrypoint]" in result.output
    assert "[workflow]" in result.output
    assert "[refiner] (empty)" in result.output
    mock_client.list_agent_credentials.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_show_prints_each_credentials_slot(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The slot is the concept a skill depends on; inspect alone carries name
    and type, so the agent's own credential listing supplies the rest."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123",
        "name": "CRM Agent",
        "features": {},
        "prompts": {},
        "credentials": [{"name": "API Token", "type": "api_token"}],
        "agent_api_status": None,
    }
    mock_client.list_agent_credentials.return_value = {
        "data": [
            {
                "id": "cred-tok",
                "name": "API Token",
                "type": "api_token",
                "service_uri": "some-token.com",
                "is_placeholder": False,
                "status": "complete",
            },
            {
                "id": "cred-draft",
                "name": "Odoo",
                "type": "odoo",
                "service_uri": None,
                "is_placeholder": True,
                "status": "incomplete",
            },
        ],
        "count": 2,
    }
    mock_client.list_credentials.return_value = mock_client.list_agent_credentials.return_value

    result = runner.invoke(cli, ["agent", "show", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.list_agent_credentials.assert_called_once_with("agent-123")
    assert "Connected credentials (2)" in result.output
    assert "API Token (api_token)" in result.output
    assert "slot: some-token.com" in result.output
    assert "cred-tok" in result.output
    assert "no slot" in result.output
    assert "placeholder" in result.output


@patch("cinna.account.AccountClient")
def test_agent_show_falls_back_to_inspect_when_the_listing_is_refused(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123",
        "name": "CRM Agent",
        "features": {},
        "prompts": {},
        "credentials": [{"name": "OpenAI Key", "type": "ai"}],
        "agent_api_status": None,
    }
    mock_client.list_agent_credentials.side_effect = PlatformError(403, "denied")

    result = runner.invoke(cli, ["agent", "show", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "OpenAI Key (ai)" in result.output
    # An absent slot is not an empty one: nothing is claimed about it.
    assert "slot" not in result.output


@patch("cinna.account.AccountClient")
def test_credentials_list_shows_each_slot(mock_client_cls, runner, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_credentials.return_value = {
        "count": 2,
        "data": [
            {
                "id": "cred-1",
                "name": "Token",
                "type": "api_token",
                "status": "complete",
                "service_uri": "some-token.com",
            },
            {
                "id": "cred-2",
                "name": "Draft",
                "type": "api_token",
                "status": "incomplete",
                "service_uri": None,
                "is_placeholder": True,
            },
        ],
    }

    result = runner.invoke(cli, ["account", "credentials", "list"])
    assert result.exit_code == 0, result.output
    assert "Slot" in result.output
    assert "some-token.com" in result.output
    assert "placeholder" in result.output
    assert "--service-uri <slot>" in result.output


@patch("cinna.account.AccountClient")
def test_credentials_list_json_prints_the_raw_listing(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_credentials.return_value = CREDENTIALS_LISTING

    result = runner.invoke(cli, ["account", "credentials", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == CREDENTIALS_LISTING


def _slot_skill_row(
    name="dad-jokes", source="local", slots=(("some-token.com", "api_token"),), issues=()
):
    return {
        "key": f"skill:{source}:{name}",
        "kind": "skill",
        "source": source,
        "name": name,
        "display_name": name,
        "version": "1.1.0",
        "status": "warning" if issues else "ok",
        "status_code": "credential_missing" if issues else None,
        "skills": [
            {
                "name": name,
                "source": source,
                "has_scripts": True,
                "credentials": [{"slot": s, "type": t} for s, t in slots],
            }
        ],
        "credential_issues": list(issues),
        "can_share": False,
        "published_package_id": None,
    }


def _addons_with(*rows):
    return {
        "addons": list(rows),
        "counts": {"plugins": 0, "skills": len(rows), "local_skills": len(rows)},
        "skills_error": None,
        "can_add": True,
    }


def _linked(*creds):
    return {"data": list(creds), "count": len(creds)}


def _invoke_skills_list(
    mock_client_cls, runner, account_root, monkeypatch, payload, linked, account=None
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = payload
    if isinstance(linked, Exception):
        mock_client.list_agent_credentials.side_effect = linked
    else:
        mock_client.list_agent_credentials.return_value = linked
        # The account listing is where a slot is read from (see
        # _fetch_linked_credentials); by default it agrees with the agent's.
        if account is None:
            account = linked
    if account is not None:
        mock_client.list_credentials.return_value = account
    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    return result, mock_client


@patch("cinna.account.AccountClient")
def test_skills_list_names_a_local_skills_unfilled_slot_and_the_credential_to_give_it(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The platform computes `credential_issues` for catalog installs only, so a
    local skill's row read `ok` while nothing carried its slot and its script
    could never find the token. The linked api_token with no slot is the
    obvious candidate — the remedy names it."""
    result, mock_client = _invoke_skills_list(
        mock_client_cls,
        runner,
        account_root,
        monkeypatch,
        _addons_with(_slot_skill_row()),
        _linked(
            {
                "id": "cred-tok",
                "name": "API Token - SOMETOKEN",
                "type": "api_token",
                "service_uri": None,
                "is_placeholder": False,
                "status": "complete",
            }
        ),
    )
    mock_client.list_agent_credentials.assert_called_once_with("agent-123")
    assert "Credentials" in result.output
    assert "some-token.com" in result.output
    assert "not_linked" in result.output
    assert (
        "cinna account credentials update cred-tok --service-uri some-token.com"
        in result.output
    )
    assert "checked only when its script asks for it" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_suggests_a_draft_when_nothing_could_carry_the_slot(
    mock_client_cls, runner, account_root, monkeypatch
):
    result, _ = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch,
        _addons_with(_slot_skill_row()), _linked(),
    )
    assert "not_linked" in result.output
    assert (
        'cinna account credentials create --name "some-token.com" --type api_token '
        "--service-uri some-token.com --agent crm-agent" in result.output
    )


@patch("cinna.account.AccountClient")
def test_skills_list_marks_a_filled_slot_ready(mock_client_cls, runner, account_root, monkeypatch):
    result, _ = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch,
        _addons_with(_slot_skill_row()),
        _linked(
            {
                "id": "cred-tok",
                "name": "Token",
                "type": "api_token",
                "service_uri": "some-token.com",
                "is_placeholder": False,
                "status": "complete",
            }
        ),
    )
    assert "✓ some-token.com" in result.output
    assert "needs slot" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_reports_a_placeholder_slot_as_not_configured(
    mock_client_cls, runner, account_root, monkeypatch
):
    result, _ = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch,
        _addons_with(_slot_skill_row()),
        _linked(
            {
                "id": "cred-ph",
                "name": "Token draft",
                "type": "api_token",
                "service_uri": "some-token.com",
                "is_placeholder": True,
                "status": "incomplete",
            }
        ),
    )
    assert "not_configured" in result.output
    assert "fill it in the web UI" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_reports_a_slot_carried_by_the_wrong_type(
    mock_client_cls, runner, account_root, monkeypatch
):
    result, _ = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch,
        _addons_with(_slot_skill_row()),
        _linked(
            {
                "id": "cred-odoo",
                "name": "ERP",
                "type": "odoo",
                "service_uri": "some-token.com",
                "status": "complete",
            }
        ),
    )
    assert "type_mismatch" in result.output
    assert "the skill declares api_token" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_names_the_wrong_type_when_the_platform_says_not_linked(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The platform reads a slot carried by a credential of another type as
    not_linked. Its "draft one" remedy would put a second credential on a slot
    a linked one already carries, so the CLI names the type instead."""
    row = _slot_skill_row(
        issues=[{"slot": "some-token.com", "type": "api_token", "reason": "not_linked"}]
    )
    result, _ = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch,
        _addons_with(row),
        _linked(
            {
                "id": "cred-odoo",
                "name": "ERP",
                "type": "odoo",
                "service_uri": "some-token.com",
                "status": "complete",
            }
        ),
    )
    assert "type_mismatch" in result.output
    assert "'ERP' carries the slot but is a odoo credential" in result.output
    assert "credentials create" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_trusts_the_platforms_reason_for_a_catalog_install(
    mock_client_cls, runner, account_root, monkeypatch
):
    """For a catalog row the platform already computed readiness — the CLI
    renders its reason. ``access_revoked`` is the one reason it looks behind
    (a newer platform reports a dead issued key that way); with no dead key on
    the slot the platform's reason stands."""
    row = _slot_skill_row(
        source="catalog", issues=[{"slot": "some-token.com", "reason": "access_revoked"}]
    )
    result, mock_client = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch, _addons_with(row), _linked()
    )
    assert "access_revoked" in result.output
    assert "no longer shared" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_never_looks_up_credentials_for_a_flagged_catalog_slot(
    mock_client_cls, runner, account_root, monkeypatch
):
    row = _slot_skill_row(
        source="catalog", issues=[{"slot": "some-token.com", "reason": "not_configured"}]
    )
    result, mock_client = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch, _addons_with(row), _linked()
    )
    mock_client.list_agent_credentials.assert_not_called()
    assert "not_configured" in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_says_when_slots_could_not_be_checked(
    mock_client_cls, runner, account_root, monkeypatch
):
    result, _ = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch,
        _addons_with(_slot_skill_row()), PlatformError(502, "bad gateway"),
    )
    assert "? some-token.com" in result.output
    assert "could not be confirmed" in result.output
    assert "not_linked" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_reads_the_slot_from_the_account_listing(
    mock_client_cls, runner, account_root, monkeypatch
):
    """Seen live: `GET agents/{id}/credentials` returned `service_uri: null`
    for a credential whose slot the account listing reported, so a filled slot
    read `not_linked` and the remedy said to set a slot that was already set."""
    token = {
        "id": "cred-tok",
        "name": "API Token - SOMETOKEN",
        "type": "api_token",
        "is_placeholder": False,
        "status": "complete",
    }
    result, _ = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch,
        _addons_with(_slot_skill_row()),
        _linked({**token, "service_uri": None}),
        account=_linked({**token, "service_uri": "some-token.com"}),
    )
    assert "✓ some-token.com" in result.output
    assert "not_linked" not in result.output
    assert "credentials update" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_never_calls_a_slot_unlinked_when_a_shared_credential_hides_it(
    mock_client_cls, runner, account_root, monkeypatch
):
    """A credential shared by someone else is linked but absent from this
    account's listing, so its slot is unknown — it may well be the carrier."""
    result, _ = _invoke_skills_list(
        mock_client_cls, runner, account_root, monkeypatch,
        _addons_with(_slot_skill_row()),
        _linked(
            {
                "id": "cred-shared",
                "name": "Publisher token",
                "type": "api_token",
                "service_uri": None,
                "status": "complete",
            }
        ),
        account=_linked(),
    )
    assert "? some-token.com" in result.output
    assert "not_linked" not in result.output
    assert "could not be confirmed" in result.output


@patch("cinna.account.AccountClient")
def test_agent_show_marks_a_shared_credentials_slot_unknown(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.inspect_agent.return_value = {
        "id": "agent-123", "name": "CRM Agent", "features": {}, "prompts": {},
        "credentials": [], "agent_api_status": None,
    }
    mock_client.list_agent_credentials.return_value = _linked(
        {"id": "cred-shared", "name": "Publisher token", "type": "api_token", "service_uri": None}
    )
    mock_client.list_credentials.return_value = _linked()

    result = runner.invoke(cli, ["agent", "show", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "slot: unknown" in result.output
    assert "no slot" not in result.output


@patch("cinna.account.AccountClient")
def test_skills_list_without_declared_slots_keeps_its_shape(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent_addons.return_value = ADDONS_PAYLOAD

    result = runner.invoke(cli, ["skills", "list", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "Credentials" not in result.output
    mock_client.list_agent_credentials.assert_not_called()


# --- rebuild-env waits for the health check ---


def _rebuilt(mock_client):
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.rebuild_agent_env.return_value = {
        "environment_id": "env-1",
        "status": "running",
        "status_message": "Environment rebuilt successfully",
        "was_running": True,
    }


@patch("cinna.account.AccountClient")
def test_agent_rebuild_env_waits_for_the_health_check(
    mock_client_cls, runner, account_root, monkeypatch
):
    """"Rebuilt" and "running" are row states; a chat sent while the new
    container's server was still starting sat streaming with no reply."""
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    monkeypatch.setattr("cinna.account.time.sleep", lambda s: None)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    _rebuilt(mock_client)
    mock_client.get_environment_health.side_effect = [
        {"status": "starting"},
        {"status": "healthy"},
    ]

    result = runner.invoke(cli, ["agent", "rebuild-env", "CRM Agent", "--yes"])
    assert result.exit_code == 0, result.output
    assert mock_client.get_environment_health.call_count == 2
    mock_client.get_environment_health.assert_called_with("env-1")
    assert "ready to chat" in result.output


@patch("cinna.account.AccountClient")
def test_agent_rebuild_env_says_when_the_environment_never_answers(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    monkeypatch.setattr("cinna.account.time.sleep", lambda s: None)
    monkeypatch.setattr("cinna.account.ENV_HEALTH_WAIT_SECONDS", 0.0)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    _rebuilt(mock_client)
    mock_client.get_environment_health.side_effect = PlatformError(502, "not up")

    result = runner.invoke(cli, ["agent", "rebuild-env", "CRM Agent", "--yes"])
    assert result.exit_code == 0, result.output
    assert "has not answered its health check" in result.output
    assert "ready to chat" not in result.output


# --- agent sync starts the sync session on the fresh clone ---


@patch("cinna.account.PlatformClient")
@patch("cinna.account.provision_workspace")
@patch("cinna.account.AccountClient")
def test_agent_sync_starts_the_sync_session_on_the_fresh_clone(
    mock_client_cls, mock_provision, mock_platform, runner, account_root, monkeypatch
):
    """A session first created by a later push has no common ancestor, so the
    builder's own edits read as conflicts against untouched remote originals."""
    calls = []
    monkeypatch.setattr(
        "cinna.account._establish_sync_session",
        lambda config, root, ref: calls.append((config.agent_id, root, ref)) or True,
    )
    monkeypatch.chdir(account_root)
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.mint_agent_token.return_value = MINT_RESPONSE
    mock_platform.return_value.get_git_coordinates.return_value = {"vcs_enabled": False}

    result = runner.invoke(cli, ["agent", "sync", "HR Manager Agent"])
    assert result.exit_code == 0, result.output
    ws = account_root / "agents" / "hr-manager-agent" / "hr-manager-agent"
    assert calls == [("agent-789", ws, "hr-manager-agent")]
    assert "cinna sync push --agent hr-manager-agent" in result.output


def test_establish_sync_session_flushes_a_baseline(monkeypatch, sample_config, tmp_path):
    from cinna.sync_session import SyncStatus

    ensured = []
    monkeypatch.setattr(
        "cinna.account.sync_session.ensure_session", lambda c, r: ensured.append(r)
    )
    monkeypatch.setattr(
        "cinna.account.sync_session.flush",
        lambda c, workspace_root=None: SyncStatus(session_name="cinna-agent123", state="watching"),
    )

    assert _real_establish_sync_session(sample_config, tmp_path, "crm") is True
    assert ensured == [tmp_path]


def test_establish_sync_session_failure_names_the_push_to_run_first(
    monkeypatch, sample_config, tmp_path, capsys
):
    monkeypatch.setenv("COLUMNS", "400")

    def refuse(config, root):
        raise click.ClickException("Cannot reach the agent environment.\nmore detail")

    monkeypatch.setattr("cinna.account.sync_session.ensure_session", refuse)

    assert _real_establish_sync_session(sample_config, tmp_path, "crm") is False
    out = capsys.readouterr().out
    assert "Cannot reach the agent environment." in out
    assert "cinna sync push --agent crm" in out
    assert "more detail" not in out


# --- agent prompts pull / diff / push ---


AGENT_RECORD = {
    "id": "agent-123",
    "name": "CRM Agent",
    "workflow_prompt": "You run `report.py` for the period.",
    "entrypoint_prompt": "Run the report.",
    "refiner_prompt": None,
    "router_trigger_prompt": "Reports on CRM pipelines.",
    "description": "CRM reporting",
    "example_prompts": ["run the report"],
}


def _prompts_client(mock_client_cls, account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent.return_value = dict(AGENT_RECORD)
    return mock_client


def _pull_prompts(runner, account_root):
    result = runner.invoke(cli, ["agent", "prompts", "pull", "CRM Agent"])
    assert result.exit_code == 0, result.output
    return account_root / "prompts" / "crm-agent"


@patch("cinna.account.AccountClient")
def test_agent_prompts_pull_writes_files_and_a_baseline(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _prompts_client(mock_client_cls, account_root, monkeypatch)

    folder = _pull_prompts(runner, account_root)
    mock_client.get_agent.assert_called_once_with("agent-123")
    # Backticks survive byte-for-byte — no shell ever sees the text.
    assert (folder / "workflow.md").read_text(encoding="utf-8") == "You run `report.py` for the period.\n"
    assert (folder / "refiner.md").read_text(encoding="utf-8") == ""
    assert (folder / "description.md").read_text(encoding="utf-8") == "CRM reporting\n"
    assert json.loads((folder / "example_prompts.json").read_text(encoding="utf-8")) == ["run the report"]
    baseline = json.loads((folder / ".pulled.json").read_text(encoding="utf-8"))
    assert baseline["agent_id"] == "agent-123"
    assert baseline["fields"]["workflow_prompt"] == AGENT_RECORD["workflow_prompt"]


@patch("cinna.account.AccountClient")
def test_agent_prompts_pull_refuses_to_discard_unpushed_edits(
    mock_client_cls, runner, account_root, monkeypatch
):
    _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = _pull_prompts(runner, account_root)
    (folder / "workflow.md").write_text("My unpushed edit.\n")

    result = runner.invoke(cli, ["agent", "prompts", "pull", "CRM Agent"])
    assert result.exit_code != 0
    assert "Unpushed edits" in result.output
    assert "workflow.md" in result.output
    assert (folder / "workflow.md").read_text(encoding="utf-8") == "My unpushed edit.\n"

    result = runner.invoke(cli, ["agent", "prompts", "pull", "CRM Agent", "--force"])
    assert result.exit_code == 0, result.output
    assert (folder / "workflow.md").read_text(encoding="utf-8") == "You run `report.py` for the period.\n"


@patch("cinna.account.AccountClient")
def test_agent_prompts_pull_refuses_files_it_did_not_write(
    mock_client_cls, runner, account_root, monkeypatch
):
    _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = account_root / "prompts" / "crm-agent"
    folder.mkdir(parents=True)
    (folder / "workflow.md").write_text("Hand-written.\n")

    result = runner.invoke(cli, ["agent", "prompts", "pull", "CRM Agent"])
    assert result.exit_code != 0
    assert "not pulled by this command" in result.output


@patch("cinna.account.AccountClient")
def test_agent_prompts_push_sends_only_the_edited_field_and_syncs_the_env(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = _pull_prompts(runner, account_root)
    (folder / "workflow.md").write_text("You run `report.py` twice.\n")

    result = runner.invoke(cli, ["agent", "prompts", "push", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.update_agent_config.assert_called_once_with(
        "agent-123", {"workflow_prompt": "You run `report.py` twice."}
    )
    mock_client.sync_agent_prompts.assert_called_once_with("agent-123")
    assert "Pushed workflow.md" in result.output
    assert "docs/*.md now carry them" in result.output

    # The baseline advanced: the same files have nothing left to send.
    mock_client.update_agent_config.reset_mock()
    mock_client.get_agent.return_value = {
        **AGENT_RECORD,
        "workflow_prompt": "You run `report.py` twice.",
    }
    result = runner.invoke(cli, ["agent", "prompts", "push", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "Nothing to push" in result.output
    mock_client.update_agent_config.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_prompts_push_never_reverts_a_platform_change_it_did_not_edit(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = _pull_prompts(runner, account_root)
    (folder / "description.md").write_text("Reconciles CRM pipelines.\n")
    mock_client.get_agent.return_value = {**AGENT_RECORD, "workflow_prompt": "Changed in the UI."}

    result = runner.invoke(cli, ["agent", "prompts", "push", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.update_agent_config.assert_called_once_with(
        "agent-123", {"description": "Reconciles CRM pipelines."}
    )
    # Only config-only fields changed: nothing to push into the env's docs.
    mock_client.sync_agent_prompts.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_prompts_push_refuses_a_field_changed_on_both_sides(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = _pull_prompts(runner, account_root)
    (folder / "workflow.md").write_text("My version.\n")
    mock_client.get_agent.return_value = {**AGENT_RECORD, "workflow_prompt": "Their version."}

    result = runner.invoke(cli, ["agent", "prompts", "push", "CRM Agent"])
    assert result.exit_code != 0
    assert "Changed on the platform since you pulled, and locally too" in result.output
    mock_client.update_agent_config.assert_not_called()

    result = runner.invoke(cli, ["agent", "prompts", "push", "CRM Agent", "--force"])
    assert result.exit_code == 0, result.output
    mock_client.update_agent_config.assert_called_once_with(
        "agent-123", {"workflow_prompt": "My version."}
    )


@patch("cinna.account.AccountClient")
def test_agent_prompts_push_without_a_running_env_says_when_the_docs_arrive(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = _pull_prompts(runner, account_root)
    (folder / "entrypoint.md").write_text("Run this week's report.\n")
    mock_client.sync_agent_prompts.side_effect = PlatformError(400, "Environment is not running")

    result = runner.invoke(cli, ["agent", "prompts", "push", "CRM Agent"])
    assert result.exit_code == 0, result.output
    mock_client.update_agent_config.assert_called_once()
    assert "next start" in result.output


@patch("cinna.account.AccountClient")
def test_agent_prompts_push_dry_run_writes_nothing(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = _pull_prompts(runner, account_root)
    (folder / "example_prompts.json").write_text('["run the report", "show failed deals"]\n')

    result = runner.invoke(cli, ["agent", "prompts", "push", "CRM Agent", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Would push to CRM Agent: example_prompts.json" in result.output
    assert '+  "show failed deals"' in result.output
    mock_client.update_agent_config.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_prompts_push_rejects_examples_that_are_not_a_list_of_strings(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = _pull_prompts(runner, account_root)
    (folder / "example_prompts.json").write_text('{"not": "a list"}\n')

    result = runner.invoke(cli, ["agent", "prompts", "push", "CRM Agent"])
    assert result.exit_code != 0
    assert "must be a JSON list of strings" in result.output
    mock_client.update_agent_config.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_prompts_diff_shows_edits_and_flags_platform_moves(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _prompts_client(mock_client_cls, account_root, monkeypatch)
    folder = _pull_prompts(runner, account_root)
    (folder / "workflow.md").write_text("You run `report.py` twice.\n")
    mock_client.get_agent.return_value = {
        **AGENT_RECORD,
        "router_trigger_prompt": "Changed in the UI.",
    }

    result = runner.invoke(cli, ["agent", "prompts", "diff", "CRM Agent"])
    assert result.exit_code == 0, result.output
    assert "+You run `report.py` twice." in result.output
    assert "-You run `report.py` for the period." in result.output
    assert "router_trigger.md" in result.output
    assert "push leaves it alone" in result.output


# --- agent model show | set ---


def _model_health(
    conversation="haiku", building="claude-opus", conversation_health=None, building_health=None
):
    modes = []
    for mode, model, health in (
        ("conversation", conversation, conversation_health),
        ("building", building, building_health),
    ):
        row = {"mode": mode, "model": model, "status": "ok", "cause": None,
               "suggested_model": None, "cta": None}
        row.update(health or {})
        modes.append(row)
    return {"has_warning": any(m["status"] != "ok" for m in modes), "modes": modes}


ENV_RECORD = {
    "id": "env-1",
    "status": "running",
    "agent_sdk_conversation": "claude-code/anthropic",
    "agent_sdk_building": "claude-code/anthropic",
    "model_override_conversation": None,
    "model_override_building": "claude-opus",
    "use_default_ai_credentials": False,
    "conversation_ai_credential_id": "cred-conv",
    "building_ai_credential_id": "cred-build",
    "model_health": _model_health(),
}
CURRENT_SETTINGS = {
    key: ENV_RECORD[key]
    for key in (
        "agent_sdk_conversation",
        "agent_sdk_building",
        "model_override_conversation",
        "model_override_building",
        "use_default_ai_credentials",
        "conversation_ai_credential_id",
        "building_ai_credential_id",
    )
}


def _model_client(mock_client_cls, account_root, monkeypatch, env=None, after=None):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "240")
    monkeypatch.setattr("cinna.account.time.sleep", lambda s: None)
    env = env or ENV_RECORD
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_account_agents.return_value = AGENTS_LISTING
    mock_client.get_agent.return_value = {"id": "agent-123", "active_environment_id": "env-1"}
    mock_client.get_environment.side_effect = [env, after or env]
    mock_client.rebuild_agent_env.return_value = {
        "environment_id": "env-1",
        "status": "running",
        "status_message": None,
        "was_running": True,
    }
    mock_client.get_environment_health.return_value = {"status": "healthy"}
    return mock_client


@patch("cinna.account.AccountClient")
def test_agent_model_show_renders_both_modes(mock_client_cls, runner, account_root, monkeypatch):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(cli, ["agent", "model", "show", "CRM Agent"])

    assert result.exit_code == 0, result.output
    mock_client.get_environment.assert_called_once_with("env-1")
    lines = result.output.splitlines()
    conversation = next(line for line in lines if line.strip().startswith("conversation"))
    building = next(line for line in lines if line.strip().startswith("building"))
    assert conversation.split() == ["conversation", "claude-code/anthropic", "—", "haiku", "ok"]
    assert building.split() == ["building", "claude-code/anthropic", "claude-opus", "claude-opus", "ok"]
    assert "environment env-1 (running)" in result.output
    assert "AI credentials: conversation cred-conv, building cred-build" in result.output


@patch("cinna.account.AccountClient")
def test_agent_model_show_prints_the_platforms_remedy_on_a_warning(
    mock_client_cls, runner, account_root, monkeypatch
):
    env = {
        **ENV_RECORD,
        "model_health": _model_health(
            building_health={
                "status": "retired_override",
                "cause": "claude-opus is retired",
                "suggested_model": "claude-opus-5",
                "cta": "Switch to a current model.",
            }
        ),
    }
    _model_client(mock_client_cls, account_root, monkeypatch, env=env)

    result = runner.invoke(cli, ["agent", "model", "show", "CRM Agent"])

    assert result.exit_code == 0, result.output
    assert "building: retired_override — claude-opus is retired" in result.output
    assert "Switch to a current model." in result.output
    assert "suggested model: claude-opus-5" in result.output


@patch("cinna.account.AccountClient")
def test_agent_model_show_json(mock_client_cls, runner, account_root, monkeypatch):
    _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(cli, ["agent", "model", "show", "CRM Agent", "--json"])

    assert result.exit_code == 0, result.output
    view = json.loads(result.output)
    assert view["environment_id"] == "env-1"
    assert view["conversation"]["override"] is None
    assert view["conversation"]["effective"] == "haiku"
    assert view["building"]["override"] == "claude-opus"


@patch("cinna.account.AccountClient")
def test_agent_model_set_changes_only_the_conversation_model(
    mock_client_cls, runner, account_root, monkeypatch
):
    """The route resets what its body leaves out: the building override and
    both credential pins travel along unchanged, and nothing rebuilds inside
    the escape hatch."""
    after = {
        **ENV_RECORD,
        "model_override_conversation": "claude-haiku-4-5",
        "model_health": _model_health(conversation="claude-haiku-4-5"),
    }
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch, after=after)

    result = runner.invoke(
        cli, ["agent", "model", "set", "CRM Agent", "--conversation", "claude-haiku-4-5", "--yes"]
    )

    assert result.exit_code == 0, result.output
    mock_client.reconfigure_environment.assert_called_once_with(
        "env-1", {**CURRENT_SETTINGS, "model_override_conversation": "claude-haiku-4-5"}
    )
    mock_client.rebuild_agent_env.assert_called_once_with("agent-123")
    assert "conversation model default → claude-haiku-4-5" in result.output
    assert "ready to chat" in result.output
    conversation = next(
        line for line in reversed(result.output.splitlines()) if line.strip().startswith("conversation")
    )
    assert conversation.split()[2:4] == ["claude-haiku-4-5", "claude-haiku-4-5"]


@patch("cinna.account.AccountClient")
def test_agent_model_set_default_clears_the_override(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(cli, ["agent", "model", "set", "CRM Agent", "--building", "default", "--yes"])

    assert result.exit_code == 0, result.output
    mock_client.reconfigure_environment.assert_called_once_with(
        "env-1", {**CURRENT_SETTINGS, "model_override_building": None}
    )


@patch("cinna.account.AccountClient")
def test_agent_model_set_unchanged_is_a_no_op(mock_client_cls, runner, account_root, monkeypatch):
    """No confirmation, no write, no rebuild — and no stdin needed to prove it."""
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(cli, ["agent", "model", "set", "CRM Agent", "--building", "claude-opus"])

    assert result.exit_code == 0, result.output
    assert "nothing changed" in result.output
    mock_client.reconfigure_environment.assert_not_called()
    mock_client.rebuild_agent_env.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_model_set_declined_never_writes(mock_client_cls, runner, account_root, monkeypatch):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(
        cli, ["agent", "model", "set", "CRM Agent", "--conversation", "sonnet"], input="n\n"
    )

    assert result.exit_code != 0
    assert "takes a few minutes" in result.output
    mock_client.reconfigure_environment.assert_not_called()
    mock_client.rebuild_agent_env.assert_not_called()


@patch("cinna.account.sync_session.status")
@patch("cinna.account.resolve_child_workspace")
@patch("cinna.account.AccountClient")
def test_agent_model_set_yes_does_not_skip_the_unsynced_edits_guard(
    mock_client_cls, mock_resolve, mock_status, runner, account_root, monkeypatch, sample_config
):
    from cinna.sync_session import SyncStatus

    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)
    mock_resolve.return_value = (account_root / "agents" / "crm-agent", sample_config)
    mock_status.return_value = SyncStatus(
        session_name="cinna-abc", state="connected", pending_to_remote=2
    )

    result = runner.invoke(
        cli, ["agent", "model", "set", "CRM Agent", "--conversation", "sonnet", "--yes"], input="n\n"
    )

    assert result.exit_code != 0
    assert "unsynced local change" in result.output
    mock_client.reconfigure_environment.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_model_set_no_rebuild_stores_and_names_the_rebuild(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(
        cli, ["agent", "model", "set", "CRM Agent", "--conversation", "sonnet", "--no-rebuild"]
    )

    assert result.exit_code == 0, result.output
    mock_client.reconfigure_environment.assert_called_once()
    mock_client.rebuild_agent_env.assert_not_called()
    assert "applies on the next rebuild — cinna agent rebuild-env crm-agent" in result.output


@patch("cinna.account.AccountClient")
def test_agent_model_set_says_when_the_rebuild_left_it_stopped(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)
    mock_client.rebuild_agent_env.return_value = {
        "environment_id": "env-1", "status": "stopped", "status_message": None, "was_running": False,
    }

    result = runner.invoke(
        cli, ["agent", "model", "set", "CRM Agent", "--conversation", "sonnet", "--yes"]
    )

    assert result.exit_code == 0, result.output
    assert "left stopped" in result.output
    mock_client.get_environment_health.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_model_set_surfaces_the_platforms_400(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)
    mock_client.reconfigure_environment.side_effect = PlatformError(
        400, "Environment is currently building. Wait for it to finish before reconfiguring."
    )

    result = runner.invoke(
        cli, ["agent", "model", "set", "CRM Agent", "--conversation", "sonnet", "--yes"]
    )

    assert result.exit_code != 0
    assert "currently building" in result.output
    mock_client.rebuild_agent_env.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_model_set_names_the_rebuild_when_it_fails_after_storing(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)
    mock_client.rebuild_agent_env.side_effect = PlatformError(500, "boom")

    result = runner.invoke(
        cli, ["agent", "model", "set", "CRM Agent", "--conversation", "sonnet", "--yes"]
    )

    assert result.exit_code != 0
    assert "stored, but the rebuild did not finish" in result.output
    assert "cinna agent rebuild-env crm-agent" in result.output


@patch("cinna.account.AccountClient")
def test_agent_model_set_refuses_a_foreign_install(mock_client_cls, runner, account_root, monkeypatch):
    """The escape hatch skips the build gate the account rebuild route runs."""
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(
        cli, ["agent", "model", "set", "Installed Bundle", "--conversation", "sonnet", "--yes"]
    )

    assert result.exit_code != 0
    assert "This is an installed bundle" in result.output
    mock_client.get_agent.assert_not_called()
    mock_client.reconfigure_environment.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_model_set_needs_an_option(mock_client_cls, runner, account_root, monkeypatch):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(cli, ["agent", "model", "set", "CRM Agent"])

    assert result.exit_code == 2
    mock_client.list_account_agents.assert_not_called()


@patch("cinna.account.AccountClient")
def test_agent_model_set_both_credentials_default_returns_to_account_defaults(
    mock_client_cls, runner, account_root, monkeypatch
):
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch)

    result = runner.invoke(
        cli,
        ["agent", "model", "set", "CRM Agent", "--conversation-credential", "default",
         "--building-credential", "default", "--no-rebuild"],
    )

    assert result.exit_code == 0, result.output
    mock_client.reconfigure_environment.assert_called_once_with(
        "env-1",
        {**CURRENT_SETTINGS, "use_default_ai_credentials": True,
         "conversation_ai_credential_id": None, "building_ai_credential_id": None},
    )


@patch("cinna.account.AccountClient")
def test_agent_model_set_an_explicit_credential_keeps_the_other_pin(
    mock_client_cls, runner, account_root, monkeypatch
):
    env = {**ENV_RECORD, "use_default_ai_credentials": True}
    mock_client = _model_client(mock_client_cls, account_root, monkeypatch, env=env)

    result = runner.invoke(
        cli,
        ["agent", "model", "set", "CRM Agent", "--conversation-credential", "cred-new", "--no-rebuild"],
    )

    assert result.exit_code == 0, result.output
    mock_client.reconfigure_environment.assert_called_once_with(
        "env-1",
        {**CURRENT_SETTINGS, "use_default_ai_credentials": False,
         "conversation_ai_credential_id": "cred-new", "building_ai_credential_id": "cred-build"},
    )


@patch("cinna.account.AccountClient")
def test_agent_model_set_calls_an_unknown_model_a_likely_typo(
    mock_client_cls, runner, account_root, monkeypatch
):
    after = {
        **ENV_RECORD,
        "model_override_conversation": "haikuu",
        "model_health": _model_health(
            conversation="haikuu",
            conversation_health={"status": "unknown_model", "cta": "Pick a model from the catalog."},
        ),
    }
    _model_client(mock_client_cls, account_root, monkeypatch, after=after)

    result = runner.invoke(
        cli, ["agent", "model", "set", "CRM Agent", "--conversation", "haikuu", "--no-rebuild"]
    )

    assert result.exit_code == 0, result.output
    assert "usually a typo in the model id" in result.output
    assert "Pick a model from the catalog." in result.output


@respx.mock
def test_account_client_get_environment(account_client):
    from cinna.client import PROXY_MARKER_HEADER

    route = respx.post("https://platform.example.com/api/v1/cli/account/api-proxy").respond(
        200, json={"id": "env-1"}, headers={PROXY_MARKER_HEADER: "1"}
    )
    assert account_client.get_environment("env-1") == {"id": "env-1"}
    body = json.loads(route.calls[0].request.content)
    assert (body["method"], body["path"]) == ("GET", "environments/env-1")


@respx.mock
def test_account_client_reconfigure_environment_never_rebuilds_through_the_hatch(account_client):
    """With a rebuild the route blocks for minutes; the hatch gives up after 30 s."""
    from cinna.client import PROXY_MARKER_HEADER

    route = respx.post("https://platform.example.com/api/v1/cli/account/api-proxy").respond(
        200, json={"id": "env-1"}, headers={PROXY_MARKER_HEADER: "1"}
    )
    account_client.reconfigure_environment(
        "env-1", {"model_override_conversation": "haiku", "rebuild": True}
    )
    body = json.loads(route.calls[0].request.content)
    assert (body["method"], body["path"]) == ("POST", "environments/env-1/reconfigure")
    assert body["json_body"] == {"model_override_conversation": "haiku", "rebuild": False}


# --- issued API keys: credential status and slot readiness ---


@pytest.mark.parametrize(
    "key_status,label",
    [
        ("active", "Active"),
        ("api_disabled", "API turned off by producer"),
        ("external_access_paused", "External access paused"),
        ("revoked_by_issuer", "Revoked by issuer"),
        ("producer_removed", "Producer removed"),
        ("issuer_removed", "Issuer account removed"),
        ("expired", "Expired"),
    ],
)
@patch("cinna.account.AccountClient")
def test_credentials_list_shows_the_key_status(
    mock_client_cls, runner, account_root, monkeypatch, key_status, label
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "300")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_credentials.return_value = {
        "count": 1,
        "data": [
            {
                "id": "cred-key",
                "name": "Orders key",
                "type": "agent_api",
                "status": "complete",
                "service_uri": "orders-api",
                "agent_api_key_status": key_status,
            }
        ],
    }
    result = runner.invoke(cli, ["account", "credentials", "list"])
    assert result.exit_code == 0, result.output
    assert label in result.output


@patch("cinna.account.AccountClient")
def test_credentials_list_unknown_key_status_is_shown_raw(
    mock_client_cls, runner, account_root, monkeypatch
):
    monkeypatch.chdir(account_root)
    monkeypatch.setenv("COLUMNS", "300")
    mock_client = mock_client_cls.return_value.__enter__.return_value
    mock_client.list_credentials.return_value = {
        "count": 1,
        "data": [
            {
                "id": "cred-key",
                "name": "Orders key",
                "type": "agent_api",
                "status": "complete",
                "service_uri": "orders-api",
                "agent_api_key_status": "teleported",
            }
        ],
    }
    result = runner.invoke(cli, ["account", "credentials", "list"])
    assert result.exit_code == 0, result.output
    assert "teleported" in result.output


def _key_cred(key_status, **extra):
    cred = {
        "id": "cred-key",
        "name": "Orders key",
        "type": "agent_api",
        "service_uri": "orders-api",
        "status": "complete",
        "is_placeholder": False,
    }
    if key_status is not None:
        cred["agent_api_key_status"] = key_status
    cred.update(extra)
    return cred


_KEY_ADDON = {"source": "local", "name": "orders-skill"}
_KEY_DECL = {"slot": "orders-api", "type": "agent_api"}


@pytest.mark.parametrize(
    "key_status,state",
    [
        (None, "ready"),
        ("active", "ready"),
        ("revoked_by_issuer", "key_revoked"),
        ("producer_removed", "key_revoked"),
        ("issuer_removed", "key_revoked"),
        ("expired", "key_expired"),
        ("api_disabled", "key_paused"),
        ("external_access_paused", "key_paused"),
        ("something_new", "key_unavailable"),
    ],
)
def test_slot_readiness_reads_the_key_status(key_status, state):
    from cinna.account import _slot_readiness

    got, cred = _slot_readiness(_KEY_ADDON, _KEY_DECL, [_key_cred(key_status)])
    assert got == state
    assert cred["id"] == "cred-key"


def test_slot_readiness_unfilled_key_is_not_configured_before_key_state():
    from cinna.account import _slot_readiness

    placeholder = _key_cred("revoked_by_issuer", is_placeholder=True)
    got, _ = _slot_readiness(_KEY_ADDON, _KEY_DECL, [placeholder])
    assert got == "not_configured"


def test_slot_readiness_one_usable_key_wins_over_a_dead_one():
    from cinna.account import _slot_readiness

    dead = _key_cred("revoked_by_issuer", id="cred-dead")
    live = _key_cred("active", id="cred-live")
    got, cred = _slot_readiness(_KEY_ADDON, _KEY_DECL, [dead, live])
    assert got == "ready"
    assert cred["id"] == "cred-live"


@pytest.mark.parametrize(
    "state,needle",
    [
        ("key_revoked", "was revoked"),
        ("key_expired", "has expired"),
    ],
)
def test_slot_remedy_for_a_dead_key_names_the_reissue_command(state, needle):
    from cinna.account import _slot_remedy

    text = " ".join(
        _slot_remedy(state, _KEY_DECL, _key_cred("expired"), [], "crm-agent")
    )
    assert needle in text
    assert "Orders key" in text
    # The default `<producer>-api` slot names its producer (review fix 6).
    assert "cinna agent-api access issue orders --to me --service-uri orders-api" in text


def test_slot_remedy_for_a_paused_key_says_it_recovers():
    from cinna.account import _slot_remedy

    text = " ".join(
        _slot_remedy("key_paused", _KEY_DECL, _key_cred("api_disabled"), [], "crm-agent")
    )
    assert "recovers by itself" in text


def test_slot_remedy_for_an_unknown_key_state_says_upgrade_the_cli():
    from cinna.account import _slot_remedy

    text = " ".join(
        _slot_remedy("key_unavailable", _KEY_DECL, _key_cred("x"), [], "crm-agent")
    )
    assert "Upgrade the CLI" in text


def test_slot_remedy_with_a_non_default_slot_keeps_the_producer_placeholder():
    from cinna.account import _slot_remedy

    decl = {"slot": "orders", "type": "agent_api"}
    text = " ".join(_slot_remedy("key_revoked", decl, _key_cred("revoked_by_issuer"), [], "a"))
    assert "cinna agent-api access issue <producer> --to me --service-uri orders" in text


def test_agent_api_issue_hint_without_a_slot_leaves_out_service_uri():
    from cinna.account import agent_api_issue_hint

    assert agent_api_issue_hint(None) == "cinna agent-api access issue <producer> --to me"
    assert agent_api_issue_hint("billing-api") == (
        "cinna agent-api access issue billing --to me --service-uri billing-api"
    )


_CATALOG_KEY_ADDON = {
    "source": "catalog",
    "name": "orders-skill",
    "skills": [{"credentials": [dict(_KEY_DECL)]}],
}


def test_slot_readiness_catalog_row_with_a_revoked_key_is_not_ready():
    """The platform's catalog readiness ignores key status; the CLI does not."""
    from cinna.account import _slot_readiness

    dead = _key_cred("revoked_by_issuer")
    state, cred = _slot_readiness(_CATALOG_KEY_ADDON, _KEY_DECL, [dead])
    assert state == "key_revoked"
    assert cred["id"] == "cred-key"


def test_slot_readiness_catalog_row_with_one_live_key_is_ready():
    from cinna.account import _slot_readiness

    dead = _key_cred("revoked_by_issuer", id="cred-dead")
    live = _key_cred("active", id="cred-live")
    assert _slot_readiness(_CATALOG_KEY_ADDON, _KEY_DECL, [dead, live])[0] == "ready"
    assert _slot_readiness(_CATALOG_KEY_ADDON, _KEY_DECL, None)[0] == "ready"


def _flagged_addon(source="catalog"):
    return {
        "source": source,
        "name": "orders-skill",
        "skills": [{"credentials": [dict(_KEY_DECL)]}],
        "credential_issues": [{"slot": "orders-api", "reason": "access_revoked"}],
    }


@pytest.mark.parametrize("source", ["catalog", "local"])
@pytest.mark.parametrize(
    "key_status,state",
    [("revoked_by_issuer", "key_revoked"), ("external_access_paused", "key_paused")],
)
def test_platform_access_revoked_on_a_dead_key_reads_as_the_key_state(
    source, key_status, state
):
    """A newer platform reports a dead or paused issued key as access_revoked;
    the carrier's key status names the real fix."""
    from cinna.account import _slot_readiness

    got, cred = _slot_readiness(_flagged_addon(source), _KEY_DECL, [_key_cred(key_status)])
    assert got == state
    assert cred["id"] == "cred-key"


@pytest.mark.parametrize(
    "linked",
    [
        [_key_cred("active")],
        [_key_cred(None, type="api_token")],
        [],
        None,
    ],
    ids=["active-key", "no-agent-api-carrier", "nothing-linked", "unreadable"],
)
def test_platform_access_revoked_stays_access_revoked_otherwise(linked):
    from cinna.account import _slot_readiness

    got, cred = _slot_readiness(_flagged_addon(), _KEY_DECL, linked)
    assert got == "access_revoked"
    assert cred is None


def test_access_revoked_catalog_row_needs_the_linked_credentials():
    from cinna.account import _needs_linked_credentials

    assert _needs_linked_credentials({"addons": [_flagged_addon()]})


def test_catalog_row_without_an_issue_needs_the_linked_credentials():
    from cinna.account import _needs_linked_credentials

    assert _needs_linked_credentials({"addons": [_CATALOG_KEY_ADDON]})
    flagged = dict(
        _CATALOG_KEY_ADDON,
        credential_issues=[{"slot": "orders-api", "reason": "not_linked"}],
    )
    assert not _needs_linked_credentials({"addons": [flagged]})
