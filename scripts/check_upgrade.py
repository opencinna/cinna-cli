#!/usr/bin/env python3
"""Check that a sync session made by an older cinna-cli keeps working after an upgrade,
and after going back. macOS and Linux only.

It uses a real Mutagen daemon with data of its own, and ``tests/fake_core.py`` as the
platform. Your ``~/.cinna`` and your own daemon are not touched.

Usage, with the Python of this checkout's virtual environment:
    uv venv /tmp/old-cinna
    uv pip install --python /tmp/old-cinna/bin/python cinna-cli==0.10.0
    .venv/bin/python scripts/check_upgrade.py /tmp/old-cinna
"""

import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cinna.config import CinnaConfig, save_config, workspace_dir  # noqa: E402
from tests.fake_core import FakeCore, short_tmp  # noqa: E402

# One sync by the installed version. The only change to it is where the container's
# folder is. Prints the session's identifiers.
SYNC = """
import sys
from pathlib import Path
from cinna import sync_session
from cinna.config import load_config

root, remote = Path(sys.argv[1]), sys.argv[2]
real = sync_session._run_mutagen

def run(args, config, **kwargs):
    return real([a.replace(":/app/workspace", ":" + remote) for a in args], config, **kwargs)

sync_session._run_mutagen = run
sync_session.wake = lambda *args, **kwargs: None
config = load_config(root)
status = sync_session.sync_now(config, root)
assert status.conflict_count == 0, status
print("sessions:", *[s["identifier"] for s in sync_session._named_sessions(config)])
"""


class Check:
    def __init__(self, old: Path, base: Path):
        self.old = old
        self.new = Path(sys.prefix)
        self.hidden = old.with_name(old.name + ".gone")
        self.home = base / "h"
        self.home.mkdir()
        os.environ.update(HOME=str(self.home), MUTAGEN_DATA_DIRECTORY=str(base / "d"))
        os.environ.pop("CINNA_MUTAGEN_BIN", None)
        os.environ.pop("PYTHONPATH", None)
        self.remote = base / "remote"
        self.remote.mkdir()
        self.core = FakeCore(base)
        self.root = base / "ws"
        self.root.mkdir()
        config = CinnaConfig(
            platform_url=self.core.url,
            cli_token="t",
            agent_id="3f0c1a2b-1111-2222-3333-444455556666",
            agent_name="upgrade",
            environment_id="e",
            template="t",
        )
        save_config(config, self.root)
        self.local = workspace_dir(self.root)
        self.local.mkdir(parents=True, exist_ok=True)
        self.launcher = self.home / ".cinna" / "mutagen-ssh" / "ssh"

    def sync(self, version: Path) -> str:
        path = f"{version / 'bin'}{os.pathsep}{os.environ['PATH']}"
        result = subprocess.run(
            [str(version / "bin" / "python"), "-c", SYNC, str(self.root), str(self.remote)],
            env={**os.environ, "PATH": path},
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.split("sessions:")[1].strip()

    def run(self) -> None:
        local, remote, core = self.local, self.remote, self.core
        say("the old version creates the session")
        (local / "a.txt").write_text("1")
        session = self.sync(self.old)
        assert (remote / "a.txt").read_text() == "1"

        say("the new version takes it over")
        (local / "a.txt").write_text("2")
        assert self.sync(self.new) == session
        assert (remote / "a.txt").read_text() == "2"
        assert self.launcher.samefile(self.new / "bin" / "cinna-sync-ssh")

        say("the old version is gone: the running daemon reconnects through the new one")
        self.old.rename(self.hidden)
        tunnels = len(core.headers)
        core.close_tunnels(1000)
        until("a new tunnel", lambda: len(core.headers) > tunnels)
        (remote / "b.txt").write_text("x")
        until("a change in the container arrives", (local / "b.txt").exists)
        (local / "c.txt").write_text("x")
        until("a change here arrives", (remote / "c.txt").exists)

        say("the platform suspends the environment: the session pauses")
        core.suspended = True
        tunnels = len(core.headers)
        core.close_tunnels(4409)
        time.sleep(6)
        assert len(core.headers) == tunnels, "it kept reconnecting"
        core.suspended = False
        (local / "a.txt").write_text("3")
        assert self.sync(self.new) == session
        assert (remote / "a.txt").read_text() == "3"

        say("back to the old version")
        self.hidden.rename(self.old)
        entry_point = self.new / "bin" / "cinna-sync-ssh"
        before = entry_point.read_bytes()
        (local / "a.txt").write_text("4")
        assert self.sync(self.old) == session
        assert (remote / "a.txt").read_text() == "4"
        assert entry_point.read_bytes() == before, "the old version wrote through the link"


def say(text: str) -> None:
    print(f"- {text}", flush=True)


def until(what: str, done, seconds: float = 45) -> None:
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, f"did not happen: {what}"
        time.sleep(0.2)


def main() -> int:
    if os.name == "nt" or len(sys.argv) != 2:
        sys.exit(__doc__)
    # The fake platform serves the tunnel only and would log every other request.
    logging.getLogger("websockets").setLevel(logging.CRITICAL)
    old = Path(sys.argv[1]).absolute()
    base = short_tmp("up")
    check = Check(old, base)
    try:
        check.run()
    finally:
        if check.hidden.exists():
            check.hidden.rename(old)
        subprocess.run(["mutagen", "daemon", "stop"], capture_output=True)
        check.core.stop()
        shutil.rmtree(base, ignore_errors=True)
    print("Passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
