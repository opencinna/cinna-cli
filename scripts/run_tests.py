#!/usr/bin/env python3
"""Run the whole test suite in parallel parts. Works on macOS, Linux and Windows.

Each part is a pytest process with a home folder and a temporary folder of its own, so
no part sees another one's files and none touches your ``~/.cinna``, your git settings
or your Mutagen daemon. The real-Mutagen tests take longest and are spread one by one;
all other tests stay together by file.

Usage, with the Python of the virtual environment that has the ``dev`` extra:
    python scripts/run_tests.py [--parts N] [--logs FOLDER] [TEST_FILE ...]

Exit codes:
    0 - every part passed
    1 - a test failed, or a part did not run
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SLOW = "real_mutagen"  # in the name of each file whose tests start a Mutagen daemon
GIT_CONFIG = "[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n"


def collect(files: list[str]) -> list[str]:
    """The ids of all tests in ``files``."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *files],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    if result.returncode != 0:
        sys.exit(f"pytest could not collect the tests:\n{result.stdout}{result.stderr}")
    return [line for line in result.stdout.splitlines() if "::" in line]


def split(files: list[str], parts: int) -> list[list[str]]:
    """The pytest arguments of each part."""
    slow = [f for f in files if SLOW in f]
    quick: dict[str, int] = {}
    for test in collect([f for f in files if f not in slow]) if len(slow) < len(files) else []:
        name = test.split("::")[0]
        quick[name] = quick.get(name, 0) + 1
    groups: list[list[str]] = [[] for _ in range(parts)]
    for i, test in enumerate(collect(slow) if slow else []):
        groups[i % parts].append(test)
    sizes = [0] * parts
    for name in sorted(quick, key=quick.get, reverse=True):
        smallest = sizes.index(min(sizes))
        groups[smallest].append(name)
        sizes[smallest] += quick[name]
    return [group for group in groups if group]


def environment(folder: Path) -> dict[str, str]:
    home, temp = folder / "home", folder / "tmp"
    home.mkdir()
    temp.mkdir()
    config = home / ".gitconfig"
    config.write_text(GIT_CONFIG, encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if k == "CINNA_MUTAGEN_BIN" or not k.startswith(("CINNA_", "MUTAGEN_"))
    }
    return {
        **env,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "GIT_CONFIG_GLOBAL": str(config),
        "TMPDIR": str(temp),
        "TEMP": str(temp),
        "TMP": str(temp),
        # The tests start ``cinna-sync-ssh`` by name. It must be this checkout's.
        "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the test suite in parallel parts.")
    parser.add_argument("--parts", type=int, default=max(2, min(8, (os.cpu_count() or 4) - 2)))
    parser.add_argument("--logs", type=Path, help="folder for each part's output")
    parser.add_argument("files", nargs="*", help="test files (default: all)")
    args = parser.parse_args()

    files = args.files or sorted(f"tests/{p.name}" for p in (ROOT / "tests").glob("test_*.py"))
    logs = (args.logs or Path(tempfile.mkdtemp(prefix="cinna-tests-"))).resolve()
    logs.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    failed = False
    totals: dict[str, int] = {}
    # A daemon that is still ending can hold a file for a moment on Windows.
    with tempfile.TemporaryDirectory(prefix="ct", ignore_cleanup_errors=True) as base:
        running = []
        for i, group in enumerate(split(files, args.parts)):
            folder = Path(base) / str(i)
            folder.mkdir()
            with open(logs / f"part{i}.log", "w", encoding="utf-8") as log:
                process = subprocess.Popen(
                    [sys.executable, "-m", "pytest", "-q", "-rfEs", "-p", "no:cacheprovider", *group],
                    cwd=ROOT,
                    env=environment(folder),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            running.append((i, process))
        for i, process in running:
            process.wait()
            lines = (logs / f"part{i}.log").read_text("utf-8", errors="replace").splitlines()
            summary = lines[-1] if lines else "no output"
            print(f"part {i}: {summary}")
            for count, kind in re.findall(r"(\d+) (passed|failed|errors?|skipped)", summary):
                totals[kind] = totals.get(kind, 0) + int(count)
            for line in lines:
                if line.startswith(("FAILED", "ERROR", "SKIPPED")):
                    print(f"  {line}")
            failed = failed or process.returncode != 0
    print(", ".join(f"{count} {kind}" for kind, count in totals.items()), end=" ")
    print(f"in {time.monotonic() - started:.0f} s. Logs: {logs}")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
