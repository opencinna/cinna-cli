"""`cinna-sync-ssh` — SSH transport shim for Mutagen.

Mutagen invokes us with an argv that looks like:
    cinna-sync-ssh user@cinna-agent-<uuid> -- mutagen-agent <args…>

We translate that into a WebSocket to the platform's /sync-stream endpoint and
pump stdin/stdout both ways. The shim is stateless — each invocation opens a
fresh WebSocket and exits when either side closes.

Credential resolution (per invocation, keyed by argv agent_id):
    1. `~/.cinna/agents.json` registry — authoritative per-agent credentials,
       always re-read from disk so token rotations made by `cinna connect`
       take effect immediately, even if the Mutagen daemon was launched with
       a stale environment.
    2. Env-var fallback — only used when the registry has no entry for the
       agent_id. Guarded by a CINNA_AGENT_ID match so a daemon spawned for
       agent A never leaks its env to a later sync of agent B.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Sequence
from urllib.parse import urlparse

from cinna.platform_compat import DETACHED, mutagen_cwd, plain_reads


def _extract_agent_id(host: str) -> str | None:
    """Accept `user@cinna-agent-<id>` or just `cinna-agent-<id>`."""
    if "@" in host:
        host = host.split("@", 1)[1]
    prefix = "cinna-agent-"
    if host.startswith(prefix):
        return host[len(prefix):]
    return None


def _parse_argv(argv: Sequence[str]) -> tuple[str, list[str]]:
    """Return (host, remote_command_tokens).

    Mutagen's SSH invocation can look like any of these — OpenSSH-compatible:
      cinna-sync-ssh user@host -- mutagen-agent arg1 arg2
      cinna-sync-ssh user@host mutagen-agent arg1 arg2
      cinna-sync-ssh -p 22 user@host mutagen-agent arg1 arg2
    We accept anything reasonable and extract the host + tail command.
    """
    args = list(argv[1:])
    # Drop flags that take a value (e.g. -p 22, -i key). Conservative: strip
    # any token starting with `-` and the following token if it's a value.
    tokens: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            tokens.extend(args[i + 1:])
            i = len(args)
            break
        if tok.startswith("-") and tok not in ("-T", "-q"):
            # Two-token options OpenSSH uses that Mutagen may pass through.
            if tok in ("-p", "-i", "-o", "-l", "-F") and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue
        tokens.append(tok)
        i += 1

    if not tokens:
        sys.stderr.write("cinna-sync-ssh: no host in argv\n")
        sys.exit(2)

    host = tokens[0]
    remote = tokens[1:]
    return host, remote


def _ws_url(platform_url: str, agent_id: str) -> str:
    """Derive wss:// URL from the CLI's http(s) platform URL."""
    parsed = urlparse(platform_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    prefix = parsed.path.rstrip("/")
    return f"{scheme}://{parsed.netloc}{prefix}/api/v1/cli/agents/{agent_id}/sync-stream"


# Close codes core sends to a client that announced ``pause``.
CLOSE_IDLE = 4408
CLOSE_SUSPENDED = 4409
# How long the pipes stay open for the pause to land. Exiting first makes Mutagen
# reconnect before it does.
PAUSE_GRACE_SECONDS = 10.0
PAUSE_MIN_SECONDS = 1.5
_RECORD_EVERY_SECONDS = 30.0
# How often a foreground tunnel checks that its ``cinna dev`` is still there.
DEV_CHECK_SECONDS = 30.0


def _sync_headers(agent_id: str) -> list[tuple[str, str]]:
    """A session from 0.8.0 or older does not announce ``pause``: it also syncs
    ``credentials/``, so resuming it later is not always safe."""
    from cinna.mutagen_files import has_old_session
    from cinna.sync_state import is_foreground

    mode = "foreground" if is_foreground(agent_id) else "background"
    caps = [] if has_old_session(agent_id) else [("X-Cinna-Sync-Caps", "pause")]
    return [*caps, ("X-Cinna-Sync-Mode", mode)]


def _mutagen_env() -> dict[str, str]:
    env = {**os.environ, "MUTAGEN_DISABLE_AUTOSTART": "1"}
    # Mutagen sets this for its ssh child. A mutagen command that inherits it acts
    # as a password prompter instead of running.
    env.pop("MUTAGEN_PROMPTER", None)
    return env


def _is_watching(agent_id: str) -> bool:
    """Whether Mutagen is between sync cycles. Unknown counts as no."""
    from cinna.mutagen_names import mutagen_binary, session_name

    try:
        result = subprocess.run(
            [mutagen_binary(), "sync", "list", "--template", "{{json .}}", session_name(agent_id)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_mutagen_env(),
            cwd=mutagen_cwd(),
            timeout=10,
        )
        sessions = json.loads(result.stdout)
        return bool(sessions) and all(s.get("status") == "watching" for s in sessions)
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return False


async def _dev_is_gone(agent_id: str, last_data) -> None:
    """Returns once no ``cinna dev`` is open any more and nothing is going on.

    Core reads the mode only when the tunnel opens, so after a killed ``cinna dev``
    it would stay "foreground", and the container awake, for good. Ending the tunnel
    makes Mutagen reconnect as background. A normal quit holds the session lock until
    it has ended the session itself.
    """
    from cinna.sync_state import is_busy, is_foreground

    while True:
        await asyncio.sleep(DEV_CHECK_SECONDS)
        if time.monotonic() - last_data() < DEV_CHECK_SECONDS:
            continue
        if is_foreground(agent_id) or is_busy(agent_id):
            continue
        if not await asyncio.to_thread(_is_watching, agent_id):
            continue
        # Again: asking Mutagen took a moment.
        if (
            time.monotonic() - last_data() >= DEV_CHECK_SECONDS
            and not is_foreground(agent_id)
            and not is_busy(agent_id)
        ):
            return


def _start_pause(agent_id: str) -> subprocess.Popen | None:
    """``mutagen sync pause`` in a process of its own: pausing ends this one."""
    from cinna.mutagen_names import mutagen_binary, session_name

    try:
        return subprocess.Popen(
            [mutagen_binary(), "sync", "pause", session_name(agent_id)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_mutagen_env(),
            cwd=mutagen_cwd(),
            **DETACHED,
        )
    except OSError as exc:
        sys.stderr.write(f"cinna-sync-ssh: could not pause the session: {exc}\n")
        return None


async def _pause_and_wait(
    agent_id: str, pump_stdin: asyncio.Task, talking: asyncio.Event
) -> None:
    """Pause, then keep the pipes open until that has landed.

    Over when Mutagen closes our stdin, when the pause fails (``sync create``: no
    such session yet), or after the grace period. Usually sooner: a pausing
    Mutagen first asks the remote side to stop polling (``talking``) and waits for
    an answer that cannot come any more, so we leave and it finishes. A local edit
    sends the same request, hence the short minimum for the pause to get through.
    """
    process = _start_pause(agent_id)
    started = time.monotonic()
    while process is not None:
        waited = time.monotonic() - started
        if pump_stdin.done() or process.poll() not in (None, 0):
            return
        if waited >= PAUSE_GRACE_SECONDS or (waited >= PAUSE_MIN_SECONDS and talking.is_set()):
            return
        await asyncio.sleep(0.05)


class _StdinReader:
    """Our stdin, read by a thread: Windows cannot wait for a pipe in the event loop.

    ``os.read`` and not ``sys.stdin.buffer``: a thread blocked in the buffered reader
    can crash the interpreter's shutdown. The queue is bounded, so a slow WebSocket
    still slows Mutagen down.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, fd: int = 0):
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=4)
        self._loop = loop
        self._fd = fd
        plain_reads(fd)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        data = b"x"
        while data:
            try:
                data = os.read(self._fd, 65536)
            except OSError:
                data = b""
            put = self._queue.put(data)
            try:
                asyncio.run_coroutine_threadsafe(put, self._loop).result()
            except (RuntimeError, concurrent.futures.CancelledError):
                put.close()
                return  # the loop has ended

    async def read(self) -> bytes:
        """The next block, or ``b""`` at the end."""
        return await self._queue.get()


async def _run(ws_url: str, token: str, preamble: dict, agent_id: str) -> int:
    try:
        import websockets
    except ImportError:
        sys.stderr.write(
            "cinna-sync-ssh: the 'websockets' package is required. "
            "Reinstall cinna-cli.\n"
        )
        return 1

    from cinna.mutagen_files import has_old_session
    from cinna.sync_state import record_sync

    sync_headers = _sync_headers(agent_id)
    headers = [("Authorization", f"Bearer {token}"), *sync_headers]
    try:
        connection = await websockets.connect(
            ws_url,
            additional_headers=headers,
            max_size=None,
            ping_interval=20,
            ping_timeout=20,
        )
    except TypeError:
        # Older websockets releases used `extra_headers`.
        connection = await websockets.connect(
            ws_url,
            extra_headers=headers,
            max_size=None,
            ping_interval=20,
            ping_timeout=20,
        )
    except Exception as exc:  # noqa: BLE001 — surface any connect failure
        sys.stderr.write(f"cinna-sync-ssh: connect failed: {exc}\n")
        return 1

    async with connection as ws:
        try:
            await ws.send(json.dumps(preamble).encode("utf-8"))
        except websockets.ConnectionClosed:
            pass  # closed right after the accept; the pumps below see the code

        loop = asyncio.get_running_loop()
        stdin_reader = _StdinReader(loop)
        stdout_fd = sys.stdout.buffer

        async def stdin_to_ws() -> None:
            try:
                while True:
                    data = await stdin_reader.read()
                    if not data:
                        break
                    if ws_closed.is_set():
                        talking.set()
                        continue  # only waiting for Mutagen to close the pipe
                    try:
                        last_data[0] = float("inf")  # a slow send is a transfer too
                        await ws.send(data)
                        last_data[0] = time.monotonic()
                    except Exception as exc:  # noqa: BLE001
                        sys.stderr.write(f"cinna-sync-ssh: stdin pump ended: {exc}\n")
                        talking.set()
                        # The close code is the other pump's to see.
                        await ws_closed.wait()
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"cinna-sync-ssh: stdin pump ended: {exc}\n")

        async def ws_to_stdout() -> None:
            recorded = None
            try:
                async for message in ws:
                    now = time.monotonic()
                    last_data[0] = max(last_data[0], now)
                    if recorded is None or now - recorded >= _RECORD_EVERY_SECONDS:
                        recorded = now
                        record_sync(agent_id)
                    if isinstance(message, str):
                        stdout_fd.write(message.encode("utf-8"))
                    else:
                        stdout_fd.write(message)
                    stdout_fd.flush()
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"cinna-sync-ssh: ws pump ended: {exc}\n")
            finally:
                ws_closed.set()

        last_data = [time.monotonic()]
        ws_closed = asyncio.Event()
        talking = asyncio.Event()
        pump_stdin = asyncio.create_task(stdin_to_ws())
        pump_out = asyncio.create_task(ws_to_stdout())

        tasks = [pump_stdin, pump_out]
        # Only a tunnel that can be closed as idle gains from being background.
        if sync_headers == [("X-Cinna-Sync-Caps", "pause"), ("X-Cinna-Sync-Mode", "foreground")]:
            tasks.append(asyncio.create_task(_dev_is_gone(agent_id, lambda: last_data[0])))

        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if (
            pump_out in done
            and ws.close_code in (CLOSE_IDLE, CLOSE_SUSPENDED)
            and not has_old_session(agent_id)  # it was still being created at connect
        ):
            await _pause_and_wait(agent_id, pump_stdin, talking)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    return 0


def _resolve_credentials(agent_id: str) -> tuple[str, str]:
    """Resolve (cli_token, platform_url) for a given agent_id.

    Registry is preferred over env because:
      * the Mutagen daemon captures its env once at startup and never refreshes,
        so env can be arbitrarily stale after `cinna connect` rotates the token
        (the old env token would be revoked server-side and produce HTTP 403);
      * the registry file is re-read on every invocation and is rewritten by
        every `cinna connect`, so it is always the freshest view.

    Env is kept as a fallback for first-run edge cases (registry file missing
    entirely), gated by a CINNA_AGENT_ID match to prevent cross-agent leakage.
    """
    try:
        from cinna.config import lookup_agent_registry
        from cinna.errors import RegistryError
    except ImportError as exc:
        sys.stderr.write(f"cinna-sync-ssh: cannot import cinna.config: {exc}\n")
        sys.exit(2)

    try:
        entry = lookup_agent_registry(agent_id)
    except RegistryError as exc:
        sys.stderr.write(f"cinna-sync-ssh: {exc.message}\n")
        sys.exit(2)
    if entry:
        token = entry.get("cli_token")
        url = entry.get("platform_url")
        if token and url:
            return token, url
        sys.stderr.write(
            f"cinna-sync-ssh: incomplete registry entry for agent {agent_id}\n"
        )
        sys.exit(2)

    env_agent = os.environ.get("CINNA_AGENT_ID")
    env_token = os.environ.get("CINNA_CLI_TOKEN")
    env_url = os.environ.get("CINNA_PLATFORM_URL")
    if env_agent == agent_id and env_token and env_url:
        return env_token, env_url

    sys.stderr.write(
        f"cinna-sync-ssh: no registered credentials for agent {agent_id}. "
        "Run 'cinna connect' from the agent's workspace to register it.\n"
    )
    sys.exit(2)


def _use_saved_mutagen_path() -> None:
    """The daemon that starts us may have neither ``CINNA_MUTAGEN_BIN`` nor the user's
    PATH, so the CLI saves where Mutagen is. A value of the daemon's own wins unless
    it has become stale."""
    from cinna.config import GLOBAL_STATE_DIR
    from cinna.mutagen_names import MUTAGEN_BIN_ENV, MUTAGEN_PATH_FILE

    if shutil.which(os.environ.get(MUTAGEN_BIN_ENV, "").strip()):
        return
    try:
        saved = (GLOBAL_STATE_DIR / "mutagen-ssh" / MUTAGEN_PATH_FILE).read_text("utf-8")
    except OSError:
        return  # then PATH decides
    os.environ[MUTAGEN_BIN_ENV] = saved


def main() -> None:
    _use_saved_mutagen_path()
    host, remote = _parse_argv(sys.argv)
    agent_id = _extract_agent_id(host)
    if not agent_id:
        sys.stderr.write(
            f"cinna-sync-ssh: unexpected host '{host}', expected cinna-agent-<uuid>\n"
        )
        sys.exit(2)

    if not remote:
        sys.stderr.write("cinna-sync-ssh: no remote command in argv\n")
        sys.exit(2)

    token, platform_url = _resolve_credentials(agent_id)

    ws_url = _ws_url(platform_url, agent_id)
    preamble = {"remote_command": remote}

    try:
        exit_code = asyncio.run(_run(ws_url, token, preamble, agent_id))
    except KeyboardInterrupt:
        exit_code = 130
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
