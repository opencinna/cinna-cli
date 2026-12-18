"""A stand-in for cinna-core's CLI routes, with a real ``mutagen-agent`` behind the
sync tunnel: Mutagen -> ssh wrapper -> ``cinna-sync-ssh`` -> WebSocket -> agent.

The "container" is a local folder. Nothing here uses Docker or the network.
"""

import asyncio
import json
import os
import platform
import shutil
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from cinna.mutagen_names import mutagen_binary


# Where a child process looks for its home folder.
HOME_ENV = "USERPROFILE" if os.name == "nt" else "HOME"


def short_tmp(prefix: str) -> Path:
    """Not ``tmp_path``: a Unix socket path must stay under ~100 characters."""
    parent = None if os.name == "nt" else "/tmp"
    return Path(tempfile.mkdtemp(prefix=prefix, dir=parent)).resolve()


def install_agent(home: Path) -> Path:
    """``mutagen-agent`` for this machine, where Mutagen looks for it on a remote."""
    binary = Path(shutil.which(mutagen_binary())).resolve()
    bundles = [
        d / "mutagen-agents.tar.gz" for d in (binary.parent, binary.parent.parent / "libexec")
    ]
    bundle = next(b for b in bundles if b.is_file())
    system, machine = platform.system().lower(), platform.machine().lower()
    arch = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}[machine]
    agent = home / ("mutagen-agent.exe" if os.name == "nt" else "mutagen-agent")
    with tarfile.open(bundle) as tar:
        agent.write_bytes(tar.extractfile(f"{system}_{arch}").read())
    agent.chmod(0o755)
    return agent


class FakeCore:
    def __init__(self, base: Path):
        self.home = base / "r"
        self.home.mkdir()
        self.agent = install_agent(self.home)
        self.frames: list[tuple[float, str, int]] = []  # time, direction, bytes
        self.headers: list[dict] = []
        self.suspended = False
        self.wakes = 0
        self._sockets: set = set()
        self._ready = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        assert self._ready.wait(10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def wake(self, *_args, **_kwargs) -> None:
        self.wakes += 1
        self.suspended = False

    def close_tunnels(self, code: int) -> None:
        """4408 and 4409 only go to clients that announced ``pause``, as in core."""

        async def close():
            for ws in list(self._sockets):
                if code < 4000 or ws.request.headers.get("X-Cinna-Sync-Caps") == "pause":
                    await ws.close(code)

        asyncio.run_coroutine_threadsafe(close(), self._loop).result(20)

    def data_since(self, since: float) -> tuple[int, int]:
        """(frames, bytes) that crossed the tunnel after ``since``."""
        hits = [n for t, _d, n in self.frames if t >= since]
        return len(hits), sum(hits)

    def stop(self) -> None:
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(10)

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._main())

    async def _main(self) -> None:
        from websockets.asyncio.server import serve

        self._stop = asyncio.Event()
        async with serve(self._tunnel, "127.0.0.1", 0, max_size=None) as server:
            self.port = server.sockets[0].getsockname()[1]
            self._ready.set()
            await self._stop.wait()

    async def _tunnel(self, ws) -> None:
        self.headers.append({k.lower(): v for k, v in ws.request.headers.raw_items()})
        if ws.request.headers.get("X-Cinna-Sync-Caps") != "pause":
            self.suspended = False
        if self.suspended:
            await ws.close(4409, "suspended")
            return
        remote = json.loads(await ws.recv())["remote_command"]
        args = " ".join(remote).split()[1:]  # after ".mutagen/agents/<v>/mutagen-agent"
        process = await asyncio.create_subprocess_exec(
            str(self.agent),
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=self.home,
            env={**os.environ, HOME_ENV: str(self.home), "MUTAGEN_DATA_DIRECTORY": str(self.home / "d")},
        )
        self._sockets.add(ws)

        async def down():
            while data := await process.stdout.read(65536):
                self.frames.append((time.time(), "down", len(data)))
                await ws.send(data)
            await ws.close()

        pump = asyncio.create_task(down())
        try:
            async for data in ws:
                self.frames.append((time.time(), "up", len(data)))
                process.stdin.write(data)
                await process.stdin.drain()
        except Exception:  # noqa: BLE001 — closed with a code
            pass
        finally:
            self._sockets.discard(ws)
            pump.cancel()
            if process.returncode is None:
                process.kill()
            await process.wait()
