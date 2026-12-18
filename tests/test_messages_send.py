"""The mcp-proxy's ``messages_send``: a local coding agent prepares a message draft."""

import asyncio
import json
import logging
import os
from pathlib import Path

import httpx
import mcp.types as mcp_types
import pytest
import respx

from cinna import messages_send as ms
from cinna.account import AccountConfig
from cinna.mcp_proxy import create_account_mcp_server, create_mcp_server
from cinna.messages_send import MessagesAvailability

from .conftest import needs_symlinks

BASE = "https://platform.example.com"
ACCOUNT_ROUTE = f"{BASE}/api/v1/cli/account/messages/drafts"
AGENT_ROUTE = f"{BASE}/api/v1/cli/agents/agent-123/messages/drafts"
DISCOVERY = f"{BASE}/.well-known/cinna-desktop"
CREATED = {
    "status": "pending",
    "draft_id": "11111111-2222-3333-4444-555555555555",
    "message": "Prepared a message to Bob for the user to approve. Nothing has been sent yet.",
}
ARGS = {"to": "Bob", "title": "Deploy handover", "summary": "Take over the deploy.", "body": "# Brief"}
# Captured at import, before conftest's autouse stub replaces it per test.
REAL_FETCH = ms.fetch_messages_level
KIT_SCHEMA = (
    Path(__file__).resolve().parents[1] / "src" / "cinna" / "protocols" / "messages.schema.json"
)


def _level(value):
    return MessagesAvailability(BASE, fetch=lambda _url: value)


@pytest.fixture
def account_cfg() -> AccountConfig:
    return AccountConfig(
        platform_url=BASE,
        frontend_url="https://app.example.com",
        account_token="account-token-abc",
        machine_name="laptop",
    )


@pytest.fixture
def account_root(tmp_path: Path) -> Path:
    root = tmp_path / "acct"
    (root / ".cinna").mkdir(parents=True)
    return root


@pytest.fixture
def agent_root(tmp_path: Path) -> Path:
    root = tmp_path / "agent"
    (root / ".cinna").mkdir(parents=True)
    (root / ".cinna" / "config.json").write_text("{}")
    (root / "workspace").mkdir()
    return root


def _list_tools(server) -> dict:
    handler = server.request_handlers[mcp_types.ListToolsRequest]
    result = asyncio.run(handler(mcp_types.ListToolsRequest(method="tools/list")))
    return {t.name: t for t in result.root.tools}


def _call(server, arguments: dict) -> dict:
    handler = server.request_handlers[mcp_types.CallToolRequest]
    req = mcp_types.CallToolRequest(
        method="tools/call",
        params=mcp_types.CallToolRequestParams(name="messages_send", arguments=arguments),
    )
    result = asyncio.run(handler(req))
    assert not result.root.isError
    return json.loads(result.root.content[0].text)


def _account(account_cfg, root, level=2):
    return create_account_mcp_server(account_cfg, workspace_root=root, messages=_level(level))


def _agent(sample_config, root, level=2):
    return create_mcp_server(sample_config, workspace_root=root, messages=_level(level))


def _multipart(request: httpx.Request) -> tuple[dict, list[tuple[str, bytes]]]:
    """``(payload, [(filename, bytes)])`` of a draft POST."""
    from email.parser import BytesParser
    from email.policy import default

    raw = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content
    msg = BytesParser(policy=default).parsebytes(raw)
    payload, files = None, []
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name == "payload":
            payload = json.loads(part.get_content())
        elif name == "files":
            files.append((part.get_filename(), part.get_payload(decode=True)))
    return payload, files


# ── Offering the tool ──────────────────────────────────────────────────────


def test_offered_with_the_kit_schema_when_messages_2(sample_config, account_cfg, account_root, agent_root):
    kit = json.loads(KIT_SCHEMA.read_text())["tools"]["messages_send"]
    for server in (_account(account_cfg, account_root), _agent(sample_config, agent_root)):
        tools = _list_tools(server)
        assert set(tools) == {"knowledge_query", "capabilities_search", "messages_send"}
        tool = tools["messages_send"]
        assert tool.description == kit["description"]
        assert tool.inputSchema == kit["inputSchema"]
        assert "reply_to" not in tool.inputSchema["properties"]


@pytest.mark.parametrize("level", [None, 0, 1])
def test_not_offered_below_messages_2(level, sample_config, account_cfg, account_root, agent_root):
    for server in (_account(account_cfg, account_root, level), _agent(sample_config, agent_root, level)):
        assert "messages_send" not in _list_tools(server)


def test_not_offered_without_a_workspace_root(account_cfg):
    server = create_account_mcp_server(account_cfg, messages=_level(2))
    assert "messages_send" not in _list_tools(server)


@respx.mock
def test_call_below_messages_2_fails_without_posting(account_cfg, account_root):
    route = respx.post(ACCOUNT_ROUTE).respond(201, json=CREATED)
    out = _call(_account(account_cfg, account_root, 1), ARGS)
    assert out["status"] == "failed"
    assert out["message"].endswith("Nothing was sent.")
    assert not route.called


@respx.mock
@pytest.mark.parametrize(
    "response, expected",
    [
        (httpx.Response(200, json={"messages": 2}), 2),
        (httpx.Response(200, json={"messages": 1}), 1),
        (httpx.Response(200, json={"artifacts": 1}), 0),
        (httpx.Response(200, json={"messages": True}), 0),
        (httpx.Response(404), None),
        (httpx.Response(200, text="<html>"), None),
    ],
)
def test_fetch_messages_level(response, expected):
    respx.get(DISCOVERY).mock(return_value=response)
    assert REAL_FETCH(f"{BASE}/api") == expected


@respx.mock
def test_fetch_messages_level_unreachable():
    respx.get(DISCOVERY).mock(side_effect=httpx.ConnectError("down"))
    assert REAL_FETCH(BASE) is None


def test_unreadable_discovery_is_asked_again_readable_kept():
    answers = iter([None, 2, 1])
    calls = []

    def fetch(url):
        calls.append(url)
        return next(answers)

    availability = MessagesAvailability(BASE, fetch=fetch)
    assert not availability.available()
    assert availability.available()
    assert availability.available()
    assert len(calls) == 2


# ── Posting drafts ─────────────────────────────────────────────────────────


@respx.mock
def test_account_workspace_posts_the_account_route(account_cfg, account_root):
    (account_root / "notes").mkdir()
    (account_root / "notes" / "plan.md").write_text("plan")
    route = respx.post(ACCOUNT_ROUTE).respond(201, json=CREATED)
    out = _call(_account(account_cfg, account_root), {**ARGS, "files": ["notes/plan.md"]})
    assert out == CREATED
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer account-token-abc"
    payload, files = _multipart(request)
    assert payload == ARGS
    assert files == [("notes/plan.md", b"plan")]


@respx.mock
def test_agent_workspace_posts_the_agent_route_with_cloud_names(sample_config, agent_root):
    storage = agent_root / "workspace" / "app-data" / "storage"
    storage.mkdir(parents=True)
    (storage / "report.csv").write_text("a,b")
    (agent_root / "workspace" / "docs").mkdir()
    (agent_root / "workspace" / "docs" / "README.md").write_text("readme")
    route = respx.post(AGENT_ROUTE).respond(201, json=CREATED)
    out = _call(
        _agent(sample_config, agent_root),
        {**ARGS, "files": ["workspace/app-data/storage/report.csv", "./docs/README.md"]},
    )
    assert out["status"] == "pending" and out["draft_id"] == CREATED["draft_id"]
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer test-token-abc123"
    _payload, files = _multipart(request)
    assert files == [("app-data/storage/report.csv", b"a,b"), ("docs/README.md", b"readme")]


@respx.mock
def test_no_files_posts_payload_only(account_cfg, account_root):
    route = respx.post(ACCOUNT_ROUTE).respond(201, json=CREATED)
    out = _call(_account(account_cfg, account_root), {**ARGS, "body": ""})
    assert out["status"] == "pending"
    payload, files = _multipart(route.calls.last.request)
    assert payload["body"] == "" and files == []


@respx.mock
def test_absolute_path_inside_the_workspace(account_cfg, account_root):
    (account_root / "a.txt").write_text("x")
    route = respx.post(ACCOUNT_ROUTE).respond(201, json=CREATED)
    out = _call(_account(account_cfg, account_root), {**ARGS, "files": [str(account_root / "a.txt")]})
    assert out["status"] == "pending"
    assert _multipart(route.calls.last.request)[1] == [("a.txt", b"x")]


# ── Refused before posting ─────────────────────────────────────────────────


def _refused(server, args) -> str:
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(url__regex=r".*/messages/drafts").respond(201, json=CREATED)
        out = _call(server, args)
        assert not route.called
    assert out["status"] == "failed"
    assert out["message"].endswith("Nothing was sent.")
    assert "draft_id" not in out
    return out["message"]


@pytest.mark.parametrize(
    "rel",
    [
        "credentials/token.json",
        "Credentials/token.json",
        "sub/CREDENTIALS/x",
        ".env",
        ".ENV.local",
        "config/.env.prod",
        ".git/config",
        ".Claude/settings.json",
        "node_modules/x/index.js",
        ".cinna/account.json",
        "id.PEM",
        "server.key",
        "app-data/uploads/in.csv",
        "APP-DATA/cache/x",
        "app-data/storage/.env",
        "app-data/storage/credentials/x",
    ],
)
def test_secret_and_excluded_files_refused(rel, account_cfg, account_root):
    path = account_root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("secret")
    message = _refused(_account(account_cfg, account_root), {**ARGS, "files": [rel]})
    assert "can't be attached" in message


@respx.mock
def test_app_data_storage_allowed_case_insensitively(account_cfg, account_root):
    path = account_root / "App-Data" / "Storage" / "out.txt"
    path.parent.mkdir(parents=True)
    path.write_text("ok")
    respx.post(ACCOUNT_ROUTE).respond(201, json=CREATED)
    out = _call(_account(account_cfg, account_root), {**ARGS, "files": ["App-Data/Storage/out.txt"]})
    assert out["status"] == "pending"


def test_agent_workspace_refuses_its_own_tokens(sample_config, agent_root):
    message = _refused(_agent(sample_config, agent_root), {**ARGS, "files": [".cinna/config.json"]})
    assert ".cinna/" in message


def test_agent_workspace_credentials_under_workspace_refused(sample_config, agent_root):
    cred = agent_root / "workspace" / "credentials" / "c.json"
    cred.parent.mkdir()
    cred.write_text("{}")
    _refused(_agent(sample_config, agent_root), {**ARGS, "files": ["workspace/credentials/c.json"]})
    _refused(_agent(sample_config, agent_root), {**ARGS, "files": ["credentials/c.json"]})


@pytest.mark.parametrize("rel", ["../outside.txt", "a/../../outside.txt", "a\\b.txt", "", "a//b"])
def test_paths_leaving_the_workspace_refused(rel, account_cfg, account_root):
    (account_root.parent / "outside.txt").write_text("x")
    _refused(_account(account_cfg, account_root), {**ARGS, "files": [rel]})


def test_absolute_path_outside_refused(account_cfg, account_root):
    outside = account_root.parent / "outside.txt"
    outside.write_text("x")
    assert "outside your workspace" in _refused(
        _account(account_cfg, account_root), {**ARGS, "files": [str(outside)]}
    )


@needs_symlinks
def test_symlinks_refused(account_cfg, account_root):
    target = account_root / "real.txt"
    target.write_text("x")
    os.symlink(target, account_root / "link.txt")
    (account_root / "dir").mkdir()
    os.symlink(account_root / "dir", account_root / "linkdir")
    (account_root / "dir" / "f.txt").write_text("y")
    server = _account(account_cfg, account_root)
    assert "symlink" in _refused(server, {**ARGS, "files": ["link.txt"]})
    assert "linkdir is a symlink" in _refused(server, {**ARGS, "files": ["linkdir/f.txt"]})


def test_folders_and_missing_files_refused(account_cfg, account_root):
    (account_root / "docs").mkdir()
    server = _account(account_cfg, account_root)
    assert "is a folder" in _refused(server, {**ARGS, "files": ["docs"]})
    assert "doesn't exist" in _refused(server, {**ARGS, "files": ["nope.txt"]})


def test_file_nested_under_a_same_named_file_refused(sample_config, agent_root):
    # Two local folders give the clash even on a case-insensitive disk.
    (agent_root / "Foo").write_text("x")
    (agent_root / "workspace" / "foo").mkdir()
    (agent_root / "workspace" / "foo" / "x").write_text("y")
    server = _agent(sample_config, agent_root)
    for files in (["Foo", "workspace/foo/x"], ["workspace/foo/x", "Foo"]):
        message = _refused(server, {**ARGS, "files": files})
        assert "workspace/foo/x is nested under Foo, a file of the same name" in message


def test_limits(account_cfg, account_root, monkeypatch):
    for i in range(3):
        (account_root / f"f{i}.txt").write_bytes(b"x" * 10)
    server = _account(account_cfg, account_root)
    assert "At most 20" in _refused(server, {**ARGS, "files": ["f0.txt"] * 21})
    assert "attached twice" in _refused(server, {**ARGS, "files": ["f0.txt", "./F0.txt".lower()]})
    monkeypatch.setattr(ms, "MAX_FILE_BYTES", 9)
    assert "larger than 25 MiB" in _refused(server, {**ARGS, "files": ["f0.txt"]})
    monkeypatch.setattr(ms, "MAX_FILE_BYTES", 10)
    monkeypatch.setattr(ms, "MAX_TOTAL_BYTES", 25)
    assert "more than 50 MiB" in _refused(server, {**ARGS, "files": ["f0.txt", "f1.txt", "f2.txt"]})


@pytest.mark.parametrize(
    "args, needle",
    [
        ({"title": "t", "summary": "s", "body": ""}, "`to` is required"),
        ({**ARGS, "title": "  "}, "`title` is required"),
        ({**ARGS, "summary": 3}, "`summary` must be text"),
        ({**ARGS, "title": "x" * 201}, "longer than 200"),
        ({**ARGS, "summary": "x" * 501}, "longer than 500"),
        ({**ARGS, "body": "é" * (110 * 1024)}, "larger than 200 KB"),
        ({**ARGS, "reply_to": "abc"}, "Unknown argument(s): reply_to"),
        ({**ARGS, "files": "a.txt"}, "list of paths"),
    ],
)
def test_bad_arguments_refused(args, needle, account_cfg, account_root):
    assert needle in _refused(_account(account_cfg, account_root), args)


# ── Core's refusals ────────────────────────────────────────────────────────


@respx.mock
@pytest.mark.parametrize(
    "status, detail, needle",
    [
        (429, "too_many_drafts", "Too many messages are waiting"),
        (403, "not_owner_run", "Only the owner's own work"),
        (403, "building_mode", "building mode"),
        (400, "recipient_self", "can't send a message to themself"),
        (404, "recipient_unavailable", "can't receive messages"),
        (422, "recipient_required", "needs a recipient"),
        (400, "These files cannot be uploaded: credentials/", "These files cannot be uploaded: credentials/"),
        (413, "Too many files: 21 (limit 20)", "Too many files: 21 (limit 20)"),
        (413, None, "too large to attach"),
        (401, "Invalid token", "sign-in was rejected"),
        (404, "Not Found", "can't prepare messages from the CLI"),
        (403, "Token is not scoped to this agent", "Token is not scoped to this agent"),
        (500, None, "HTTP 500"),
    ],
)
def test_core_refusals_become_failed_sentences(status, detail, needle, account_cfg, account_root):
    body = {"detail": detail} if detail is not None else {}
    respx.post(ACCOUNT_ROUTE).respond(status, json=body)
    out = _call(_account(account_cfg, account_root), ARGS)
    assert out["status"] == "failed"
    assert needle in out["message"]
    assert out["message"].endswith("Nothing was sent.")


@respx.mock
def test_422_is_explained_but_never_logged(account_cfg, account_root, caplog):
    detail = [{"type": "string_too_long", "loc": ["title"], "msg": "String should have at most 200 characters"}]
    respx.post(ACCOUNT_ROUTE).respond(422, json={"detail": detail})
    secret_args = {**ARGS, "body": "TOP-SECRET-BODY", "summary": "SECRET-SUMMARY"}
    with caplog.at_level(logging.DEBUG, logger="cinna"):
        out = _call(_account(account_cfg, account_root), secret_args)
    assert out["message"] == "title: String should have at most 200 characters. Nothing was sent."
    logged = caplog.text
    assert "String should have" not in logged
    assert "TOP-SECRET-BODY" not in logged and "SECRET-SUMMARY" not in logged
    assert "Deploy handover" not in logged
    assert "HTTP 422" in logged


@respx.mock
def test_timeout_says_not_to_retry(account_cfg, account_root):
    respx.post(ACCOUNT_ROUTE).mock(side_effect=httpx.ReadTimeout("slow"))
    out = _call(_account(account_cfg, account_root), ARGS)
    assert out["status"] == "failed"
    assert "Don't call messages_send again" in out["message"]


@respx.mock
def test_unreachable_and_odd_answers(account_cfg, account_root):
    respx.post(ACCOUNT_ROUTE).mock(side_effect=httpx.ConnectError("down"))
    assert "Could not reach" in _call(_account(account_cfg, account_root), ARGS)["message"]
    respx.post(ACCOUNT_ROUTE).respond(201, json={"status": "pending"})
    assert "unexpected answer" in _call(_account(account_cfg, account_root), ARGS)["message"]


def test_result_shapes():
    assert json.loads(ms.result_json("pending", "m", "d")) == {"status": "pending", "message": "m", "draft_id": "d"}
    assert json.loads(ms.failed("m")) == {"status": "failed", "message": "m"}


@respx.mock
def test_pending_sentence_is_cores_own(account_cfg, account_root):
    core = (
        "Prepared a message to Bob for the user to approve. Nothing has been sent yet. "
        "They approve or decline it in Cinna and you won't be told the outcome here."
    )
    respx.post(ACCOUNT_ROUTE).respond(201, json={**CREATED, "message": core})
    assert _call(_account(account_cfg, account_root), ARGS)["message"] == core


def test_both_claude_md_files_carry_the_messages_line(sample_config):
    import importlib.resources

    from cinna.context import MESSAGES_SEND_LINE, _format_mcp_tools

    assert f"- {MESSAGES_SEND_LINE}" in _format_mcp_tools(sample_config)
    account = importlib.resources.files("cinna.templates").joinpath("ACCOUNT_CLAUDE.md.template").read_text()
    assert MESSAGES_SEND_LINE in account
