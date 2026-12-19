"""What differs between the systems: the ssh launcher, bytes through the real shim, locks
between processes, deleting, and texts for the user."""

import asyncio
import hashlib
import os
import random
import shutil
import subprocess
import sys
import threading
import time

import pytest

from cinna import config as config_module
from cinna import platform_compat, sync_ssh_shim, sync_state
from cinna.config import agents_registry_path, upsert_agent_registry
from cinna.sync_session import _ensure_ssh_shim_dir

# Every byte, and the ones that a pipe in text mode changes or takes as its end.
NASTY = (
    bytes(range(256)) * 64
    + b"\x1a" * 999
    + b"\r\n" * 5000
    + b"\n" * 5000
    + b"\r" * 777
    + b"\x00" * 4096
)


def echo_server(received: list):
    """Sends every frame back."""
    from websockets.asyncio.server import serve

    ready, box = threading.Event(), {}

    async def handler(ws):
        await ws.recv()  # preamble
        async for data in ws:
            received.append(data)
            await ws.send(data)

    async def main():
        box["stop"], box["loop"] = asyncio.Event(), asyncio.get_running_loop()
        async with serve(handler, "127.0.0.1", 0, max_size=None, max_queue=2) as server:
            box["port"] = server.sockets[0].getsockname()[1]
            ready.set()
            await box["stop"].wait()

    threading.Thread(target=lambda: asyncio.run(main()), daemon=True).start()
    assert ready.wait(10)
    return box


@pytest.mark.parametrize("size_mb", [0, 24])
def test_bytes_survive_both_ways_through_the_launcher(size_mb, tmp_path, monkeypatch):
    payload = NASTY + random.Random(1).randbytes(size_mb << 20) + NASTY
    received: list = []
    box = echo_server(received)
    home = tmp_path / "home"
    monkeypatch.setattr("cinna.config.GLOBAL_STATE_DIR", home / ".cinna")
    upsert_agent_registry("a1", f"http://127.0.0.1:{box['port']}", "t", tmp_path)
    exe = _ensure_ssh_shim_dir() / platform_compat.SSH_LAUNCHER
    process = subprocess.Popen(
        [str(exe), "x@cinna-agent-a1", "agent"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={**os.environ, "USERPROFILE": str(home), "HOME": str(home)},
    )
    threading.Thread(
        target=lambda: (process.stdin.write(payload), process.stdin.flush()), daemon=True
    ).start()
    out = bytearray()
    while len(out) < len(payload):
        block = process.stdout.read1(1 << 20)
        assert block, "stdout ended early"
        out += block
    sent = b"".join(received)
    digest = hashlib.sha256(payload).hexdigest()
    assert hashlib.sha256(sent).hexdigest() == digest == hashlib.sha256(out).hexdigest()
    process.stdin.close()  # EOF ends the shim
    assert process.wait(15) == 0
    box["loop"].call_soon_threadsafe(box["stop"].set)


def kill(process):
    if platform_compat.WINDOWS:  # a venv's python.exe starts the real one as a child
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
    else:
        process.kill()
    process.wait()


PRELUDE = """
import sys, time
from pathlib import Path
from cinna import config, sync_state
config.GLOBAL_STATE_DIR = Path(sys.argv[1])
"""

HOLD_THE_LOCK = PRELUDE + """
with sync_state.session_lock("a"):
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""

HOLD_THE_FOREGROUND = PRELUDE + """
sync_state.mark_foreground("a")
print("held", flush=True)
time.sleep(float(sys.argv[2]))
"""


def holder(code, seconds):
    """Another process that runs ``code``, once it has what it is to hold."""
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(config_module.GLOBAL_STATE_DIR), str(seconds)],
        stdout=subprocess.PIPE,
    )
    assert process.stdout.readline().strip() == b"held"
    return process


def test_second_process_waits_for_the_first():
    process = holder(HOLD_THE_LOCK, 2)
    assert sync_state.is_busy("a")
    waited, started = [], time.monotonic()
    with sync_state.session_lock("a", on_wait=lambda: waited.append(1)):
        took = time.monotonic() - started
    assert waited and took > 1
    process.wait()


def test_a_killed_holder_releases_the_lock():
    process = holder(HOLD_THE_LOCK, 99)
    with pytest.raises(TimeoutError):
        with sync_state.session_lock("a", timeout=0.5):
            pass
    kill(process)
    with sync_state.session_lock("a", timeout=5):
        pass
    assert not sync_state.is_busy("a")


def test_foreground_is_shared_and_its_pid_stays_readable():
    process = holder(HOLD_THE_FOREGROUND, 99)
    sync_state.mark_foreground("a")  # a second one does not block
    assert sync_state.is_foreground("a")
    assert (config_module.GLOBAL_STATE_DIR / "sync" / "a.dev").read_text() == str(os.getpid())
    sync_state.clear_foreground("a")
    assert sync_state.is_foreground("a")  # the other process still has it
    kill(process)
    time.sleep(0.5)
    assert not sync_state.is_foreground("a")


# ── the ssh launcher ─────────────────────────────────────────────────────────


@pytest.mark.skipif(platform_compat.WINDOWS, reason="0.10.0 wrote no working launcher on Windows")
def test_the_old_bash_wrapper_becomes_a_symlink():
    directory = config_module.GLOBAL_STATE_DIR / "mutagen-ssh"
    directory.mkdir()
    old = directory / "ssh"
    old.write_text('#!/usr/bin/env bash\nexport CINNA_MUTAGEN_BIN=/old\nexec /old/shim "$@"\n')
    old.chmod(0o755)
    _ensure_ssh_shim_dir()
    assert old.is_symlink() and old.samefile(platform_compat.ssh_entry_point())
    result = subprocess.run([str(old)], capture_output=True, text=True)
    assert result.returncode == 2 and "no host in argv" in result.stderr


@pytest.mark.skipif(platform_compat.WINDOWS, reason="Windows gets a copy, not a symlink")
def test_a_dangling_launcher_is_replaced():
    directory = config_module.GLOBAL_STATE_DIR / "mutagen-ssh"
    directory.mkdir()
    (directory / "ssh").symlink_to("/gone/cinna-sync-ssh")
    _ensure_ssh_shim_dir()
    assert (directory / "ssh").is_file()


@pytest.mark.skipif(not platform_compat.WINDOWS, reason="only Windows locks a running program")
def test_a_running_launcher_stays_until_its_tunnel_ends(tmp_path, monkeypatch):
    monkeypatch.setenv("CINNA_MUTAGEN_BIN", sys.executable)  # any program that exists
    launcher = _ensure_ssh_shim_dir() / "ssh.exe"
    old = launcher.read_bytes()
    newer = tmp_path / "newer.exe"
    newer.write_bytes(old + b"newer")
    box = echo_server([])
    upsert_agent_registry("a1", f"http://127.0.0.1:{box['port']}", "t", tmp_path)
    home = tmp_path / "home"
    (home / ".cinna").mkdir(parents=True)
    shutil.copy(agents_registry_path(), home / ".cinna")
    process = subprocess.Popen(
        [str(launcher), "x@cinna-agent-a1", "agent"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={**os.environ, "USERPROFILE": str(home)},
    )
    process.stdin.write(b"x")
    process.stdin.flush()
    assert process.stdout.read(1) == b"x"
    platform_compat.install_ssh_launcher(launcher.parent, newer)
    assert launcher.read_bytes() == old
    process.stdin.close()
    assert process.wait(15) == 0
    platform_compat.install_ssh_launcher(launcher.parent, newer)
    assert launcher.read_bytes() == newer.read_bytes()
    assert sorted(f.name for f in launcher.parent.iterdir()) == ["mutagen-path", "ssh.exe"]
    box["loop"].call_soon_threadsafe(box["stop"].set)


def test_the_shim_finds_mutagen_in_the_environment_then_the_saved_file(monkeypatch):
    monkeypatch.setenv("CINNA_MUTAGEN_BIN", sys.executable)
    _ensure_ssh_shim_dir()
    other = shutil.which("cinna-sync-ssh")  # any other program that exists
    for value, expected in (
        ("", sys.executable),
        ("/gone/mutagen", sys.executable),
        (other, other),
    ):
        monkeypatch.setenv("CINNA_MUTAGEN_BIN", value)
        sync_ssh_shim._use_saved_mutagen_path()
        assert os.environ["CINNA_MUTAGEN_BIN"] == expected


def test_the_entry_point_is_found_without_path(monkeypatch):
    monkeypatch.setenv("PATH", "")
    assert platform_compat.ssh_entry_point().is_file()


def test_the_shim_waits_on_a_non_blocking_stdin():
    async def main():
        r, w = os.pipe()
        if not platform_compat.WINDOWS:  # Windows pipes always block for os.read
            os.set_blocking(r, False)
        reader = sync_ssh_shim._StdinReader(asyncio.get_running_loop(), r)
        first = asyncio.create_task(reader.read())
        await asyncio.sleep(0.3)
        assert not first.done()
        os.write(w, b"late")
        assert await asyncio.wait_for(first, 5) == b"late"
        os.close(w)
        assert await asyncio.wait_for(reader.read(), 5) == b""
        os.close(r)

    asyncio.run(main())


# ── deleting, texts ──────────────────────────────────────────────────────────


def test_remove_tree_removes_read_only_files(tmp_path):
    objects = tmp_path / "clone" / ".git" / "objects"
    objects.mkdir(parents=True)
    (objects / "a").write_text("x")
    (objects / "a").chmod(0o444)
    platform_compat.remove_tree(tmp_path / "clone")
    assert not (tmp_path / "clone").exists()
    with pytest.raises(FileNotFoundError):
        platform_compat.remove_tree(tmp_path / "clone")
    platform_compat.remove_tree(tmp_path / "clone", ignore_errors=True)


def test_only_an_emptied_folder_in_use_gets_the_hint(tmp_path):
    def error(code, path):
        exc = PermissionError(13, "in use", str(path))
        exc.winerror = code  # only Windows sets it
        return exc

    (tmp_path / "file").write_text("x")
    assert "mutagen daemon stop" in platform_compat.held_folder_hint(error(32, tmp_path))
    for other in (error(32, tmp_path / "file"), error(5, tmp_path), PermissionError("no")):
        assert platform_compat.held_folder_hint(other) == ""


# ── the folder that Mutagen starts in ────────────────────────────────────────


@pytest.mark.parametrize("windows", [True, False])
def test_mutagen_never_starts_in_an_agents_folder_on_windows(windows, monkeypatch, tmp_path, sample_config):
    """The daemon keeps the folder of the command that started it, and Windows does not
    delete such a folder."""
    from types import SimpleNamespace

    from cinna import sync_overview, sync_session
    from cinna.sync_tui import SyncApp

    class Started(Exception):
        pass

    folders = []

    def start(*_args, cwd=None, **_kw):
        folders.append(cwd)
        raise Started

    async def start_async(*args, **kw):
        start(*args, **kw)

    monkeypatch.setattr(platform_compat, "WINDOWS", windows)
    monkeypatch.setattr(sync_session, "_mutagen_env", lambda _config: {})
    monkeypatch.setattr(subprocess, "run", start)
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start_async)
    tui = SimpleNamespace(_shutting_down=False, _env={}, session_name="s")
    commands = [
        lambda: sync_session._run_mutagen(["sync", "list"], sample_config),
        lambda: sync_session._run_mutagen(["sync", "create"], sample_config, cwd=tmp_path),
        lambda: sync_overview._mutagen(["sync", "list"], 1),
        lambda: sync_ssh_shim._is_watching("a"),
        lambda: sync_ssh_shim._start_pause("a"),
        lambda: asyncio.run(SyncApp._monitor_loop(tui)),
        lambda: asyncio.run(SyncApp._run_mutagen(tui, ["sync", "list"])),
        lambda: asyncio.run(SyncApp._mutagen_sync_reset(tui)),
    ]
    for command in commands:
        with pytest.raises(Started):
            command()
    home = str(platform_compat.Path.home())
    inherited = [None] * 6
    assert folders == ([home] * 8 if windows else [None, str(tmp_path), *inherited])


def test_the_windows_install_hint_names_the_pinned_download(monkeypatch):
    monkeypatch.setattr(platform_compat, "WINDOWS", True)
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    hint = platform_compat.mutagen_install_hint("0.18.1")
    assert "/releases/download/v0.18.1/mutagen_windows_amd64_v0.18.1.zip" in hint
    assert "CINNA_MUTAGEN_BIN" in hint and "WSL" not in hint
    assert "mutagen/releases\n" in platform_compat.mutagen_install_hint(None)


def test_completion_says_that_powershell_is_not_supported(monkeypatch):
    from click.testing import CliRunner

    from cinna.main import cli

    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr(platform_compat, "WINDOWS", True)
    for args in (["completion"], ["completion", "--install"]):
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 1 and "not supported in PowerShell" in result.output
