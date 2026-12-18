"""Tests for capability discovery — `cinna capabilities search` and its mcp-proxy tool."""

import asyncio
import json
from pathlib import Path

import mcp.types as mcp_types
import pytest
import respx
from click.testing import CliRunner

from cinna.account import AccountConfig, save_account_config
from cinna.capabilities import SearchContext, enable_hint, format_rows, parse_kinds
from cinna.client import AccountClient, PlatformClient
from cinna.config import save_config
from cinna.errors import (
    CapabilityKindsUnsupportedError,
    CapabilitySearchUnsupportedError,
    CinnaExit,
    PlatformError,
)
from cinna.main import cli

BASE = "https://platform.example.com"
AGENT_ROUTE = f"{BASE}/api/v1/cli/agents/agent-123/capabilities/search"
PROXY_ROUTE = f"{BASE}/api/v1/cli/account/api-proxy"
PROXIED = {"X-Cinna-Proxied": "1"}


def _row(**over) -> dict:
    row = {
        "ref": "core-catalog:11111111-2222-3333-4444-555555555555",
        "kind": "skill",
        "name": "calendar-agenda",
        "title": "calendar-agenda",
        "summary": "Read the user's calendar.",
        "source": {"type": "catalog", "id": "core-catalog", "name": "Skills catalog", "trust": "catalog"},
        "adds": [],
        "requires": {"credentials": []},
        "installed_state": None,
        "actions": ["install"],
        "web_url": None,
        "agent": None,
    }
    row.update(over)
    return row


KNOWLEDGE_ROW = _row(
    ref="knowledge:aaaa",
    kind="knowledge",
    name="Connection guide",
    title="Connection guide",
    source={"type": "knowledge_source", "id": "ks-1", "name": "Docs", "trust": "admin"},
    actions=["use_in_chat", "open"],
    web_url="https://app.example.com/knowledge/aaaa",
)
OWN_AGENT_ROW = _row(
    ref="agent:bbbb",
    kind="agent",
    name="Invoice Agent",
    title="Invoice Agent",
    source={"type": "own_agents", "id": "core-own-agents", "name": "Your agents", "trust": "catalog"},
    actions=["delegate"],
    web_url="https://app.example.com/agent/bbbb",
    agent={"sub_kind": "own_agent", "agent_id": "bbbb", "bundle_id": None, "connector_id": None},
)
PLUGIN_ROW = _row(
    ref="core-marketplace:cccc",
    kind="plugin",
    name="crm",
    title="crm",
    source={"type": "marketplace", "id": "marketplace:x", "name": "official", "trust": "admin"},
)


def _payload(rows, warnings=None) -> dict:
    return {
        "data": rows,
        "count": len(rows),
        "policy": {"agent_proposals": "auto_allowed"},
        "warnings": warnings or [],
    }


AGENT_CTX = SearchContext(
    mode="agent", frontend_url="https://app.example.com", agent_id="agent-123", agent_name="test-agent"
)
ACCOUNT_CTX = SearchContext(mode="account", frontend_url="https://app.example.com")


@pytest.fixture
def account_cfg() -> AccountConfig:
    return AccountConfig(
        platform_url=BASE,
        frontend_url="https://app.example.com",
        account_token="account-token-abc",
        machine_name="laptop",
    )


@pytest.fixture
def account_root(tmp_path: Path, account_cfg: AccountConfig) -> Path:
    root = tmp_path / "acct"
    root.mkdir()
    save_account_config(account_cfg, root)
    return root


@pytest.fixture
def agent_root(account_root: Path, sample_config) -> Path:
    """An agent workspace nested in the account workspace, as `agent sync` lays it out."""
    ws = account_root / "agents" / "test-agent"
    ws.mkdir(parents=True)
    sample_config.frontend_url = "https://app.example.com"
    save_config(sample_config, ws)
    return ws


# ─── client ──────────────────────────────────────────────────────────────────


@respx.mock
def test_platform_client_posts_agent_search(sample_config):
    route = respx.post(AGENT_ROUTE).respond(200, json=_payload([_row()]))
    with PlatformClient(sample_config) as client:
        result = client.search_capabilities("agent-123", "calendar", ["skill", "plugin"], 5)
    assert result["count"] == 1
    assert json.loads(route.calls.last.request.content) == {
        "q": "calendar",
        "kinds": ["skill", "plugin"],
        "limit": 5,
    }
    assert route.calls.last.request.headers["authorization"] == "Bearer test-token-abc123"


@respx.mock
def test_platform_client_omits_default_kinds_and_limit(sample_config):
    route = respx.post(AGENT_ROUTE).respond(200, json=_payload([]))
    with PlatformClient(sample_config) as client:
        client.search_capabilities("agent-123", "odoo")
    assert json.loads(route.calls.last.request.content) == {"q": "odoo"}


@respx.mock
def test_platform_client_404_means_old_core(sample_config):
    respx.post(AGENT_ROUTE).respond(404, json={"detail": "Not Found"})
    with PlatformClient(sample_config) as client:
        with pytest.raises(CapabilitySearchUnsupportedError) as exc:
            client.search_capabilities("agent-123", "odoo")
    assert exc.value.exit_code == 1
    assert exc.value.code == "capability_search_unsupported"
    assert "doesn't support capability search yet" in exc.value.detail


@respx.mock
def test_platform_client_403_is_platform_error(sample_config):
    respx.post(AGENT_ROUTE).respond(403, json={"detail": "Token is for another agent"})
    with PlatformClient(sample_config) as client:
        with pytest.raises(PlatformError) as exc:
            client.search_capabilities("agent-123", "odoo")
    assert exc.value.status_code == 403


@respx.mock
def test_account_client_goes_through_api_proxy(account_cfg):
    route = respx.post(PROXY_ROUTE).respond(200, json=_payload([_row()]), headers=PROXIED)
    with AccountClient(account_cfg) as client:
        result = client.search_capabilities("calendar", ["plugin", "knowledge"], 7)
    assert result["data"][0]["kind"] == "skill"
    assert json.loads(route.calls.last.request.content) == {
        "method": "GET",
        "path": "capabilities/search",
        "query": {"q": "calendar", "kinds": "plugin,knowledge", "limit": "7"},
    }


@respx.mock
def test_account_client_mirrored_404_means_old_core(account_cfg):
    respx.post(PROXY_ROUTE).respond(404, json={"detail": "Not Found"}, headers=PROXIED)
    with AccountClient(account_cfg) as client:
        with pytest.raises(CapabilitySearchUnsupportedError):
            client.search_capabilities("calendar")


@respx.mock
def test_account_client_hatch_refusal_is_not_old_core(account_cfg):
    respx.post(PROXY_ROUTE).respond(403, json={"detail": "denied"})  # no marker
    with AccountClient(account_cfg) as client:
        with pytest.raises(PlatformError) as exc:
            client.search_capabilities("calendar")
    assert "escape hatch refused" in exc.value.detail


@respx.mock
def test_account_client_mirrored_422_keeps_detail(account_cfg):
    respx.post(PROXY_ROUTE).respond(422, json={"detail": "bad limit"}, headers=PROXIED)
    with AccountClient(account_cfg) as client:
        with pytest.raises(PlatformError) as exc:
            client.search_capabilities("calendar", ["knowledge"])
    assert exc.value.status_code == 422


@respx.mock
def test_platform_client_422_kinds_means_old_core(sample_config):
    detail = {"detail": {"code": "invalid_input", "message": "Unknown kinds: knowledge"}}
    respx.post(AGENT_ROUTE).respond(422, json=detail)
    with PlatformClient(sample_config) as client:
        with pytest.raises(CapabilityKindsUnsupportedError) as exc:
            client.search_capabilities("agent-123", "odoo", ["plugin", "knowledge"])
    assert exc.value.exit_code == 1
    assert exc.value.code == "capability_kinds_unsupported"
    assert exc.value.detail == (
        "This server does not support kinds knowledge; supported here: plugin, skill, mcp"
    )


@respx.mock
def test_account_client_422_kinds_means_old_core(account_cfg):
    respx.post(PROXY_ROUTE).respond(
        422, json={"detail": "invalid kinds: agent, knowledge"}, headers=PROXIED
    )
    with AccountClient(account_cfg) as client:
        with pytest.raises(CapabilityKindsUnsupportedError) as exc:
            client.search_capabilities("calendar", ["agent", "knowledge"])
    assert exc.value.code == "capability_kinds_unsupported"
    assert "kinds agent, knowledge;" in exc.value.detail


# ─── kinds and hints ─────────────────────────────────────────────────────────


def test_parse_kinds():
    assert parse_kinds(None) is None
    assert parse_kinds("") is None
    assert parse_kinds("Plugin, skill,plugin") == ["plugin", "skill"]
    assert parse_kinds(["agent", "knowledge"]) == ["agent", "knowledge"]
    with pytest.raises(CinnaExit) as exc:
        parse_kinds("plugin,widget")
    assert exc.value.exit_code == 2
    assert "widget" in exc.value.detail


def test_hint_catalog_skill_is_cli_command():
    assert enable_hint(_row(), AGENT_CTX) == (
        "cinna skills install test-agent 11111111-2222-3333-4444-555555555555"
    )
    assert enable_hint(_row(), ACCOUNT_CTX).startswith("cinna skills install <agent> ")


def test_hint_quotes_agent_name_with_spaces():
    ctx = SearchContext(mode="agent", frontend_url="https://x", agent_id="a", agent_name="CRM Agent")
    assert enable_hint(_row(), ctx).startswith("cinna skills install 'CRM Agent' ")


def test_hint_plugin_points_at_addons_tab():
    assert enable_hint(PLUGIN_ROW, AGENT_CTX) == (
        "add it on the agent's Addons tab: https://app.example.com/agent/agent-123#addons"
    )
    assert "/agent/<agent-id>#addons" in enable_hint(PLUGIN_ROW, ACCOUNT_CTX)


def test_hint_installed_states():
    assert enable_hint(_row(installed_state="installed"), AGENT_CTX) == "already installed on this agent"
    assert "finish its setup" in enable_hint(_row(installed_state="installed_needs_setup"), AGENT_CTX)


def test_hint_knowledge_uses_web_url():
    assert enable_hint(KNOWLEDGE_ROW, AGENT_CTX) == "read it at https://app.example.com/knowledge/aaaa"


def test_hint_own_agent_delegation_in_account_web_in_agent():
    assert enable_hint(OWN_AGENT_ROW, ACCOUNT_CTX).startswith(
        "cinna delegation create --target bbbb "
    )
    assert enable_hint(OWN_AGENT_ROW, AGENT_CTX) == "open https://app.example.com/agent/bbbb"


def test_format_rows_reports_warning_and_empty():
    text = format_rows(_payload([], warnings=["knowledge_unavailable"]), ACCOUNT_CTX)
    assert "warning: knowledge_unavailable" in text
    assert "No capabilities found." in text


def test_format_rows_lists_ref_source_and_hint():
    text = format_rows(_payload([KNOWLEDGE_ROW, OWN_AGENT_ROW]), ACCOUNT_CTX)
    assert "1. Connection guide [knowledge]" in text
    assert "ref: knowledge:aaaa" in text
    assert "source: Docs (admin)" in text
    assert "2. Invoice Agent [agent · own agent]" in text
    assert "enable: cinna delegation create --target bbbb" in text


# ─── command ─────────────────────────────────────────────────────────────────


@respx.mock
def test_command_in_agent_workspace_uses_agent_route(agent_root, monkeypatch):
    monkeypatch.chdir(agent_root)
    agent_route = respx.post(AGENT_ROUTE).respond(
        200, json=_payload([_row(installed_state="not_installed"), PLUGIN_ROW])
    )
    proxy_route = respx.post(PROXY_ROUTE).respond(500)
    result = CliRunner().invoke(
        cli, ["capabilities", "search", "calendar", "--kinds", "skill,plugin"], terminal_width=200
    )
    assert result.exit_code == 0, result.output
    assert agent_route.called and not proxy_route.called
    assert "not_installed" in result.output
    assert "cinna skills install test-agent 11111111-2222-3333-4444-555555555555" in result.output
    assert "https://app.example.com/agent/agent-123#addons" in result.output


@respx.mock
def test_command_in_account_workspace_uses_proxy(account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    route = respx.post(PROXY_ROUTE).respond(
        200, json=_payload([KNOWLEDGE_ROW], warnings=["knowledge_unavailable"]), headers=PROXIED
    )
    result = CliRunner().invoke(cli, ["capabilities", "search", "odoo"], terminal_width=200)
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content)["query"] == {"q": "odoo"}
    assert "Knowledge search is unavailable" in result.output
    assert "read it at https://app.example.com/knowledge/aaaa" in result.output


@respx.mock
def test_command_json_is_core_payload_verbatim(account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    payload = _payload([PLUGIN_ROW])
    respx.post(PROXY_ROUTE).respond(200, json=payload, headers=PROXIED)
    result = CliRunner().invoke(
        cli, ["capabilities", "search", "crm", "--kinds", "plugin", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == payload


@respx.mock
def test_command_old_core_exit_1_with_message(account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    respx.post(PROXY_ROUTE).respond(404, json={"detail": "Not Found"}, headers=PROXIED)
    result = CliRunner().invoke(cli, ["capabilities", "search", "crm", "--json"])
    assert result.exit_code == 1
    out = json.loads(result.output.strip().splitlines()[-1])
    assert out["code"] == "capability_search_unsupported"
    assert "doesn't support capability search yet" in out["detail"]


def test_command_unknown_kind_is_usage_error(account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    result = CliRunner().invoke(cli, ["capabilities", "search", "crm", "--kinds", "widget"])
    assert result.exit_code == 2
    assert "Valid kinds" in result.output


def test_command_limit_out_of_range(account_root, monkeypatch):
    monkeypatch.chdir(account_root)
    result = CliRunner().invoke(cli, ["capabilities", "search", "crm", "--limit", "51"])
    assert result.exit_code == 2


def test_command_outside_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["capabilities", "search", "crm"])
    assert result.exit_code != 0


# ─── mcp-proxy ───────────────────────────────────────────────────────────────


def _list_tools(server) -> list:
    handler = server.request_handlers[mcp_types.ListToolsRequest]
    result = asyncio.run(handler(mcp_types.ListToolsRequest(method="tools/list")))
    return result.root.tools


def _call_tool(server, name: str, arguments: dict) -> str:
    handler = server.request_handlers[mcp_types.CallToolRequest]
    req = mcp_types.CallToolRequest(
        method="tools/call",
        params=mcp_types.CallToolRequestParams(name=name, arguments=arguments),
    )
    result = asyncio.run(handler(req))
    return result.root.content[0].text


def _agent_server(sample_config):
    from cinna.mcp_proxy import create_mcp_server

    sample_config.frontend_url = "https://app.example.com"
    return create_mcp_server(sample_config)


def _account_server(account_cfg):
    from cinna.mcp_proxy import create_account_mcp_server

    return create_account_mcp_server(account_cfg)


def test_both_proxy_modes_list_capabilities_search(sample_config, account_cfg):
    for server in (_agent_server(sample_config), _account_server(account_cfg)):
        tools = {t.name: t for t in _list_tools(server)}
        assert set(tools) == {"knowledge_query", "capabilities_search"}
        schema = tools["capabilities_search"].inputSchema
        assert schema["required"] == ["q"]
        assert schema["properties"]["kinds"]["items"]["enum"] == [
            "plugin", "skill", "mcp", "knowledge", "agent"
        ]


@respx.mock
def test_agent_proxy_tool_calls_agent_route(sample_config):
    route = respx.post(AGENT_ROUTE).respond(200, json=_payload([_row()]))
    text = _call_tool(
        _agent_server(sample_config), "capabilities_search",
        {"q": "calendar", "kinds": ["skill"], "limit": 3},
    )
    assert json.loads(route.calls.last.request.content) == {
        "q": "calendar", "kinds": ["skill"], "limit": 3
    }
    assert "1. calendar-agenda [skill]" in text
    assert "enable: cinna skills install test-agent" in text


@respx.mock
def test_account_proxy_tool_calls_api_proxy(account_cfg):
    route = respx.post(PROXY_ROUTE).respond(
        200, json=_payload([OWN_AGENT_ROW]), headers=PROXIED
    )
    text = _call_tool(_account_server(account_cfg), "capabilities_search", {"q": "invoices"})
    assert json.loads(route.calls.last.request.content)["path"] == "capabilities/search"
    assert "Invoice Agent" in text


@respx.mock
def test_proxy_tool_returns_old_core_message_as_text(account_cfg):
    respx.post(PROXY_ROUTE).respond(404, json={"detail": "Not Found"}, headers=PROXIED)
    text = _call_tool(_account_server(account_cfg), "capabilities_search", {"q": "x"})
    assert text.startswith("Error: This server doesn't support capability search yet")


@respx.mock
def test_proxy_tool_rejects_bad_kind_without_calling(account_cfg):
    route = respx.post(PROXY_ROUTE).respond(500)
    text = _call_tool(
        _account_server(account_cfg), "capabilities_search", {"q": "x", "kinds": ["widget"]}
    )
    # The SDK's schema check or the CLI's own parse_kinds: either names the kind.
    assert "widget" in text
    assert not route.called


# ─── templates ───────────────────────────────────────────────────────────────

TEMPLATES = Path(__file__).resolve().parents[1] / "src" / "cinna" / "templates"

# Mirrors core's AGENT_DESIGN_PATTERNS.md §0 row (capability discovery p2 plan §9),
# with the CLI verb in place of the capabilities_search tool. Keep it word for word.
ADVISOR_ROW = (
    "| the task needs an outside system, know-how, or work another agent already does "
    "| check what's available first: `cinna capabilities search \"<system or need>\"` "
    "(plugins, skills, connectors, knowledge, agents); enable the fit, then build only "
    "what is missing |"
)


def test_agent_template_advisor_row_is_verbatim():
    text = (TEMPLATES / "CLAUDE.md.template").read_text(encoding="utf-8")
    assert ADVISOR_ROW + "\n" in text
    advise = text[text.index("### Advise before you build"): text.index("## 2. Workspace layout")]
    rows = [l for l in advise.splitlines() if l.startswith("|")]
    assert sum("cinna capabilities search" in l for l in rows) == 1


def test_agent_template_step_one_searches_first():
    text = (TEMPLATES / "CLAUDE.md.template").read_text(encoding="utf-8")
    steps = text[text.index("## 11. Building a new capability"): text.index("## 12. Scheduled")]
    assert "\n1. **Search before you build.** `cinna capabilities search" in steps
    assert "\n13. **Check sync status:**" in steps
    assert "`cinna capabilities search \"<need>\"" in text  # the §10 command table row


def test_account_template_workflow_and_command_row():
    text = (TEMPLATES / "ACCOUNT_CLAUDE.md.template").read_text(encoding="utf-8")
    workflow = text[text.index("## Workflow"): text.index("## Creating agents")]
    assert workflow.index("1. **Search before you build.**") < workflow.index("2. `cinna account agents`")
    assert "| `cinna capabilities search \"<need>\"" in text
    assert "capabilities_search" in text


def test_agent_claude_md_lists_the_mcp_tool(sample_config):
    from cinna.context import _format_mcp_tools

    assert "`capabilities_search`" in _format_mcp_tools(sample_config)


@respx.mock
@pytest.mark.parametrize("args", [{"q": "x", "limit": "ten"}, {"q": "x", "limit": 51}, {"q": "y" * 201}, {"q": "  "}])
def test_proxy_tool_bad_input_is_text_not_exception(account_cfg, args):
    route = respx.post(PROXY_ROUTE).respond(500)
    text = _call_tool(_account_server(account_cfg), "capabilities_search", args)
    assert "rror" in text
    assert not route.called


def test_hint_shell_quotes_agent_name():
    ctx = SearchContext(mode="agent", frontend_url="https://x", agent_id="a", agent_name='a "b" $c')
    assert enable_hint(_row(), ctx).startswith("cinna skills install 'a \"b\" $c' ")
