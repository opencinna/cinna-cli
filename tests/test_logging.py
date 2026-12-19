"""``cinna.log``: no token in it, and several processes writing it at once."""

import importlib
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest
from click.testing import CliRunner

from cinna.account import AccountConfig, save_account_config
from cinna.config import save_config
from cinna.main import cli

TOKEN = "SETUPTOK-do-not-show"
LIMIT = 5 * 1024 * 1024  # of cinna.log, see LogFileHandler


each_setup_command = pytest.mark.parametrize(
    "command, options",
    [
        (["setup"], []),
        (["set-token"], []),
        (["account", "setup"], ["--no-input"]),
        (["account", "setup"], ["--json"]),
        (["account", "set-token"], ["--no-input"]),
        (["account", "set-token"], ["--json"]),
    ],
)


def _set_up(server, command, options, tmp_path, sample_config):
    """Runs the real command. Returns its exit code, its output and its cinna.log."""
    folder = tmp_path / "here"
    folder.mkdir()
    if command == ["set-token"]:
        save_config(sample_config, folder)
    if command == ["account", "set-token"]:
        save_account_config(
            AccountConfig(server, "", "account-token", "laptop"), folder
        )
    kind = "cli-setup/account" if command[0] == "account" else "cli-setup"
    name = ["--name", "laptop"] if command != ["account", "set-token"] else []
    result = subprocess.run(
        [sys.executable, "-c", "from cinna.main import cli; cli()", "-v", *command]
        + [*options, *name, f"{server}/api/{kind}/{TOKEN}"],
        cwd=folder,
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "NO_PROXY": "*"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    log = (folder / "cinna.log").read_text(encoding="utf-8")
    assert f"setup token at {server}" in log
    return result.returncode, result.stdout + result.stderr, log


@each_setup_command
def test_no_setup_token_when_the_server_is_unreachable(
    command, options, tmp_path, sample_config
):
    server = "http://127.0.0.1:1"
    code, output, log = _set_up(server, command, options, tmp_path, sample_config)
    assert code == 12, output
    assert f"Could not reach {server}" in output
    assert TOKEN not in output + log


@each_setup_command
@pytest.mark.parametrize(
    "status, page",
    [
        (404, '{"detail": "No page at %s"}'),
        # The log cuts the answer at 500 characters, here inside the token.
        (502, "x" * 460 + "No page at %s"),
    ],
    ids=["json", "page"],
)
def test_no_setup_token_when_the_error_page_repeats_the_address(
    status, page, command, options, tmp_path, sample_config
):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = (page % self.path).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        server = f"http://127.0.0.1:{httpd.server_port}"
        code, output, log = _set_up(server, command, options, tmp_path, sample_config)
        httpd.shutdown()
    assert code != 0
    assert "No page at /api/cli-setup/" in output
    assert "Setup refused" in log
    assert TOKEN[:6] not in output + log


account_link_to_an_agent_command = pytest.mark.parametrize(
    "command, advice",
    [
        (["setup"], "cinna account setup"),
        (["set-token"], "cinna account set-token"),
    ],
    ids=lambda value: value[0] if isinstance(value, list) else "",
)


@account_link_to_an_agent_command
@pytest.mark.parametrize(
    "form",
    [
        ["curl", "-sL", "https://p/api/cli-setup/account/{token}"],
        ["curl -sL https://p/api/cli-setup/account/{token} | python3 -"],
        ["curl -sL 'https://p/api/cli-setup/account/{token}' | python3 -"],
        ["https://p/api/cli-setup/account/{token}"],
        ["'https://p/cli-setup/account/{token}/'"],
        ["account/{token}"],
        ["/account/{token}"],
        ["cli-setup/account/{token}"],
    ],
    ids=["curl", "quoted curl", "quoted address", "address", "quotes", "raw", "slash", "path"],
)
def test_the_setup_command_of_an_account_is_refused_unsent(
    form, command, advice, workspace_root, monkeypatch, caplog
):
    monkeypatch.chdir(workspace_root)
    monkeypatch.setenv("CINNA_PLATFORM_URL", "https://p")
    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: pytest.fail("a request was sent"))
    args = [*command, "--name", "laptop", *(part.format(token=TOKEN) for part in form)]
    with caplog.at_level("DEBUG"):
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    assert f"'{advice}'" in result.output
    assert TOKEN[:6] not in result.output + caplog.text


@account_link_to_an_agent_command
def test_a_refused_account_link_is_not_in_the_log_file(command, advice, tmp_path, sample_config):
    save_config(sample_config, tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", "from cinna.main import cli; cli()", "-v", *command]
        + ["--name", "laptop", f"http://127.0.0.1:1/api/cli-setup/account/{TOKEN}"],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "NO_PROXY": "*"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1 and advice in output and "Traceback" not in output
    log = tmp_path / "cinna.log"
    assert TOKEN[:6] not in output + (log.read_text(encoding="utf-8") if log.exists() else "")


@pytest.mark.parametrize(
    "module, function",
    [("bootstrap", "_exchange_setup_token"), ("account", "_exchange_account_setup_token")],
)
def test_neither_the_setup_token_nor_the_cli_token_is_logged(
    module, function, monkeypatch, caplog
):
    exchange = getattr(importlib.import_module(f"cinna.{module}"), function)
    answers = [
        httpx.Response(200, json={"token": "CLI-SECRET"}),
        httpx.Response(410, json={"detail": "SETUP-SECRET has expired"}),
    ]
    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: answers.pop(0))
    with caplog.at_level("DEBUG", logger="cinna"):
        exchange("https://p", "SETUP-SECRET", "laptop")
        with pytest.raises(Exception, match="expired"):
            exchange("https://p", "SETUP-SECRET", "laptop")
    assert "https://p" in caplog.text and "410" in caplog.text
    assert "SECRET" not in caplog.text


WRITE = """
import logging, sys
from cinna.logging import setup_logging
setup_logging()
print("open", flush=True)
sys.stdin.readline()
for i in range(300):
    logging.getLogger("cinna.test").info("%s line %d end", sys.argv[1], i)
print("done", flush=True)
sys.stdin.readline()
"""


def _fill(folder, size):
    (folder / "cinna.log").write_bytes(b"x" * (size - 1) + b"\n")
    for i in (1, 2, 3):
        (folder / f"cinna.log.{i}").write_text(f"old {i}")


def _write_lines(folder, names) -> str:
    """Processes that all have the log open while each writes 300 lines; their stderr."""
    errors = folder / "stderr.txt"  # a pipe could fill up and block them
    with open(errors, "a") as stderr:
        running = [
            subprocess.Popen(
                [sys.executable, "-c", WRITE, name],
                cwd=folder,
                text=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
            )
            for name in names
        ]
    for line in ("open", "done"):
        for process in running:
            assert process.stdout.readline().strip() == line
        for process in running:
            process.stdin.write("\n")
            process.stdin.flush()
    for process in running:
        process.communicate()
    assert [process.returncode for process in running] == [0] * len(running)
    return errors.read_text()


def _missing(folder, names) -> list[str]:
    text = "".join(p.read_text(encoding="utf-8") for p in folder.glob("cinna.log*"))
    lines = [f"{name} line {i} end" for name in names for i in range(300)]
    return [line for line in lines if line not in text]


def test_processes_that_pass_the_limit_together_keep_every_line(tmp_path):
    _fill(tmp_path, LIMIT - 9000)
    names = ["a", "b", "c"]
    assert _write_lines(tmp_path, names) == ""
    assert _missing(tmp_path, names) == []
    # Moved once, not once per process.
    assert (tmp_path / "cinna.log").stat().st_size < LIMIT
    assert (tmp_path / "cinna.log.2").read_text() == "old 1"


@pytest.mark.skipif(os.name != "nt", reason="an open file can be renamed on POSIX")
def test_a_log_that_another_program_holds_grows_and_moves_nothing(tmp_path):
    _fill(tmp_path, LIMIT - 9000)
    with open(tmp_path / "cinna.log", encoding="utf-8"):  # no right to rename it
        assert _write_lines(tmp_path, ["a"]) == ""
    assert _missing(tmp_path, ["a"]) == []
    assert (tmp_path / "cinna.log").stat().st_size > LIMIT
    assert (tmp_path / "cinna.log.1").read_text() == "old 1"
