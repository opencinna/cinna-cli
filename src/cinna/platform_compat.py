"""Everything that differs between Windows and POSIX. No other module checks the OS.

Import-light: the ssh shim loads it for every tunnel. A missing primitive is an
error here, never a silent no-op.
"""

import os
import random
import shutil
import sys
import time
from pathlib import Path

WINDOWS = os.name == "nt"

if WINDOWS:
    import ctypes
    import msvcrt
    import subprocess
    from ctypes import wintypes
else:
    import fcntl

SSH_LAUNCHER = "ssh.exe" if WINDOWS else "ssh"  # the only name Mutagen looks for
SSH_ENTRY_POINT = "cinna-sync-ssh"

# Keyword arguments for a child that must not share our terminal or its Ctrl+C.
# Windows ignores ``start_new_session``; there the child gets a hidden console.
DETACHED: dict = (
    {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    if WINDOWS
    else {"start_new_session": True}
)


# ── file locks ───────────────────────────────────────────────────────────────
#
# Advisory, shared or exclusive, on an open file. The OS drops them when the process
# ends, however it ends.

if WINDOWS:
    # ``msvcrt.locking`` has no shared mode. Others cannot read locked bytes, so the
    # lock sits far behind the content (the pid in ``<agent>.dev`` stays readable).
    _LOCK_OFFSET = 0x7FFF0000
    _ERROR_LOCK_VIOLATION = 33

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _D, _O = wintypes.DWORD, ctypes.POINTER(_Overlapped)
    _kernel32.LockFileEx.argtypes = [wintypes.HANDLE, _D, _D, _D, _D, _O]
    _kernel32.UnlockFileEx.argtypes = [wintypes.HANDLE, _D, _D, _D, _O]

    def lock_file(fh, *, shared: bool = False, wait: bool = False) -> None:
        """Lock an open file. Raises BlockingIOError when it is taken and not ``wait``."""
        mode = (0 if shared else 2) | (0 if wait else 1)  # EXCLUSIVE, FAIL_IMMEDIATELY
        where = ctypes.byref(_Overlapped(Offset=_LOCK_OFFSET))
        if not _kernel32.LockFileEx(msvcrt.get_osfhandle(fh.fileno()), mode, 0, 1, 0, where):
            error = ctypes.get_last_error()
            if error == _ERROR_LOCK_VIOLATION:
                raise BlockingIOError(error, "locked by another process")
            raise ctypes.WinError(error)

    def unlock_file(fh) -> None:
        where = ctypes.byref(_Overlapped(Offset=_LOCK_OFFSET))
        if not _kernel32.UnlockFileEx(msvcrt.get_osfhandle(fh.fileno()), 0, 1, 0, where):
            raise ctypes.WinError(ctypes.get_last_error())

else:

    def lock_file(fh, *, shared: bool = False, wait: bool = False) -> None:
        """Lock an open file. Raises BlockingIOError when it is taken and not ``wait``."""
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fh, mode if wait else mode | fcntl.LOCK_NB)

    def unlock_file(fh) -> None:
        fcntl.flock(fh, fcntl.LOCK_UN)


def when_free(action, timeout: float = 5.0):
    """Run ``action`` (open, replace or delete a file), again while Windows refuses it.

    There a file that another process has open cannot be replaced, and one that is
    being replaced cannot be opened, each for a moment. POSIX has no such state, so a
    PermissionError is final there.
    """
    deadline = time.monotonic() + (timeout if WINDOWS else 0.0)
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(random.uniform(0.001, 0.01))


# ── streams ──────────────────────────────────────────────────────────────────


def plain_reads(fd: int) -> None:
    """Make ``os.read`` on ``fd`` wait for data and return it unchanged.

    Windows translates line ends and stops at ``0x1A``. On POSIX the other end may
    have made the pipe non-blocking; "no data yet" would then look like its end.
    """
    if WINDOWS:
        msvcrt.setmode(fd, os.O_BINARY)
    else:
        os.set_blocking(fd, True)


def utf8_output() -> None:
    """Make stdout and stderr UTF-8.

    On Windows a pipe gets the local code page: printing "✓" then raises, and a program
    that reads our JSON gets other bytes than on macOS and Linux.
    """
    if WINDOWS:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")


# ── the ssh launcher ─────────────────────────────────────────────────────────


def ssh_entry_point() -> Path | None:
    """The installed ``cinna-sync-ssh``: on PATH, or next to the running Python (an
    install that is not on PATH, such as Cinna Desktop's or a checkout's venv)."""
    found = shutil.which(SSH_ENTRY_POINT) or shutil.which(
        SSH_ENTRY_POINT, path=os.path.dirname(os.path.abspath(sys.executable))
    )
    return Path(os.path.abspath(found)) if found else None


def install_ssh_launcher(directory: Path, entry_point: Path) -> None:
    """Make ``directory``'s ``ssh`` start ``entry_point``.

    Replaced in one step, because the daemon may be starting it right now. This also
    replaces the bash script that cinna-cli 0.10.0 and older put there.
    """
    launcher = directory / SSH_LAUNCHER
    tmp = directory / f"ssh.{os.getpid()}.tmp"
    if not WINDOWS:
        if launcher.is_symlink() and os.readlink(launcher) == str(entry_point):
            return
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(entry_point)
        tmp.replace(launcher)
        return
    # A copy: creating a symlink needs a right that most Windows users do not have.
    content = entry_point.read_bytes()
    if launcher.is_file() and launcher.read_bytes() == content:
        return
    tmp.write_bytes(content)
    try:
        tmp.replace(launcher)
    except PermissionError:
        # A tunnel runs it, and uv's launcher can then be neither overwritten nor
        # renamed. The old copy still works; a later command replaces it.
        tmp.unlink(missing_ok=True)
        if not launcher.is_file():
            raise
