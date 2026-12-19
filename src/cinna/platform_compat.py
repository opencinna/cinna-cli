"""Everything that differs between Windows and POSIX. No other module checks the OS.

Import-light: the ssh shim loads it for every tunnel. A missing primitive is an
error here, never a silent no-op.
"""

import os
import platform
import random
import shutil
import stat
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath

WINDOWS = os.name == "nt"

if WINDOWS:
    import ctypes
    import msvcrt
    import subprocess
    import winreg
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


def mutagen_cwd(folder: Path | None = None) -> str | None:
    """The ``cwd`` for a ``mutagen`` command; ``folder`` is the one for macOS and Linux.

    Each command can start the daemon, which keeps that folder as its current one for as
    long as it runs, and Windows does not delete the current folder of any process. So
    there it is the home folder, never an agent's.
    """
    if WINDOWS:
        return str(Path.home())
    return str(folder) if folder else None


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


if WINDOWS:
    _kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, _D, _D, wintypes.LPVOID, _D, _D]
    _kernel32.CreateFileW.argtypes += [wintypes.HANDLE]
    _kernel32.CreateFileW.restype = wintypes.HANDLE

    def append_opener(path: str, flags: int) -> int:
        """``opener`` for ``open(path, "a")`` on a file that several processes write.

        As on POSIX, each write lands at the end and others may rename the file.
        Python's own append seeks first and then writes, over what came in between.
        """
        # FILE_APPEND_DATA, READ_ATTRIBUTES, SYNCHRONIZE, and READ_DATA for lock_file
        access = 0x4 | 0x80 | 0x100000 | 0x1
        share, open_always, normal = 0x7, 4, 0x80  # share: read, write, delete
        handle = _kernel32.CreateFileW(path, access, share, None, open_always, normal, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        return msvcrt.open_osfhandle(handle, flags)

else:
    append_opener = None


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


def remove_tree(folder: Path, ignore_errors: bool = False) -> None:
    """``shutil.rmtree`` that also removes read-only files on Windows, where git makes
    its objects read-only and that forbids deleting them."""

    def retry(function, path, error):
        error = error[1] if isinstance(error, tuple) else error
        if WINDOWS and isinstance(error, PermissionError):
            try:
                os.chmod(path, stat.S_IWRITE)
                function(path)
                return
            except OSError:
                pass
        if not ignore_errors:
            raise error

    shutil.rmtree(folder, **{"onexc" if sys.version_info >= (3, 12) else "onerror": retry})


def is_link(path: str | os.PathLike) -> bool:
    """Whether ``path`` is a symlink or, on Windows, a junction: what ``remove_tree``
    removes without going into it."""
    info = os.lstat(path)
    return stat.S_ISLNK(info.st_mode) or (
        # The test ``shutil`` makes; ``os.path.isjunction`` needs Python 3.12.
        WINDOWS and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    )


def held_folder_hint(error: Exception) -> str:
    """What can keep the folder that ``remove_tree`` emptied but could not delete, and
    how to end that, or ``""`` when ``error`` is another one. Only Windows has this
    error."""
    if getattr(error, "winerror", None) != 32 or not os.path.isdir(error.filename or ""):
        return ""
    return (
        f"The folder {error.filename} is empty, but a program still uses it as its current "
        "folder: a terminal, or the Mutagen daemon if an older cinna version started it "
        "there. Close the terminal, or run 'mutagen daemon stop' (the next cinna command "
        "starts it again)."
    )


# ── names ────────────────────────────────────────────────────────────────────

# Ignore patterns for names that Windows changes: it drops a dot or space at the end,
# and Mutagen would carry that to the container as a rename.
CHANGED_NAMES = ("*.", "* ") if WINDOWS else ()


def symlinks_allowed() -> bool:
    """Whether Mutagen's daemon may create symlinks here.

    On Windows that takes developer mode. An administrator's process may too, but the
    answer must be the same for every process: the daemon may not be the
    administrator's, and a changed answer replaces the sync session.
    """
    if not WINDOWS:
        return True
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock",
            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            return winreg.QueryValueEx(key, "AllowDevelopmentWithoutDevLicense")[0] == 1
    except OSError:
        return False


def leaves_folder(name: str) -> bool:
    """Whether an archive entry's name could lead out of the folder it is extracted
    into. Windows also has drives (``D:x`` is not "absolute") and backslashes."""
    flavours = (PurePosixPath, PureWindowsPath) if WINDOWS else (PurePosixPath,)
    return any(p.anchor or ".." in p.parts for p in (flavour(name) for flavour in flavours))


def storable(name: str) -> bool:
    """Whether a relative path (with ``/``) can be a file here under exactly that name."""
    if not WINDOWS:
        return True
    return not any(
        part.endswith((".", " ")) or any(c in '<>:"|?*\\' or ord(c) < 32 for c in part)
        for part in name.split("/")
        if part not in ("", ".")
    )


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


def line_end_of(path: Path) -> str:
    """The line end a text file already has: ``"\\r\\n"`` if it has one, else ``"\\n"``.

    For a file the user owns and cinna edits: write it back with ``newline=`` of this,
    so that the edit changes no line end. A file with no line end gets ``"\\n"``.
    """
    try:
        return "\r\n" if b"\r\n" in path.read_bytes() else "\n"
    except FileNotFoundError:
        return "\n"


class StdinNotUtf8(ValueError):
    """Text piped on stdin is not UTF-8."""


def read_stdin_text() -> str:
    """All of stdin as text, read as UTF-8 on every system.

    ``sys.stdin.read()`` decodes with the local code page on Windows, so a pipe with
    "é" or "✓" arrives garbled. A leading BOM, which Windows tools often write, is
    dropped, also a second one: PowerShell 5.1 can add its own to one from its encoder.
    Bytes that are not UTF-8 raise ``StdinNotUtf8``.
    """
    raw = getattr(sys.stdin, "buffer", None)
    if raw is None:  # a replaced stdin that only has text
        return sys.stdin.read().lstrip("\ufeff")
    try:
        return raw.read().decode("utf-8").lstrip("\ufeff")
    except UnicodeDecodeError as exc:
        raise StdinNotUtf8(f"the input on stdin is not valid UTF-8 ({exc.reason} at byte {exc.start})") from exc


# ── texts and tools ──────────────────────────────────────────────────────────


def mutagen_install_hint(version: str | None) -> str:
    """How to install Mutagen on this system; ``version`` is the one the server pins."""
    if platform.system() == "Darwin":
        return "brew install mutagen-io/mutagen/mutagen"
    if not WINDOWS:
        return (
            "See https://mutagen.io/documentation/introduction/installation for "
            "Linux install instructions (prebuilt tarballs on GitHub releases)."
        )
    releases = "https://github.com/mutagen-io/mutagen/releases"
    if version:
        arch = "arm64" if platform.machine().lower() == "arm64" else "amd64"
        releases += f"/download/v{version}/mutagen_windows_{arch}_v{version}.zip"
    return (
        f"Download {releases}\n"
        "  and unpack it into a folder of its own. Keep mutagen-agents.tar.gz next to "
        "mutagen.exe.\n"
        "  Then add that folder to PATH, or set CINNA_MUTAGEN_BIN to the full path of "
        "mutagen.exe."
    )


def mutagen_missing_hint(version: str | None) -> str:
    """How to install Mutagen, for an error that may be read on any system."""
    if WINDOWS:
        return mutagen_install_hint(version)
    return (
        "Install with:  brew install mutagen-io/mutagen/mutagen\n"
        "Other platforms: https://mutagen.io/documentation/introduction/installation"
    )


def mutagen_upgrade_hint(version: str) -> str:
    if WINDOWS:
        return mutagen_install_hint(version)
    return "Upgrade with:  brew upgrade mutagen-io/mutagen/mutagen"


def upgrade_hint(version: str) -> str:
    """The command that installs this version of cinna-cli."""
    command = f"uv tool install cinna-cli=={version}"
    if WINDOWS:
        # A newer Python can lack a ready-made pywin32, and files in use stop an
        # upgrade halfway.
        command += " --python 3.13 (first stop every cinna process and run 'mutagen daemon stop')"
    return command


def login_shell() -> str:
    """The user's shell by name. ``powershell`` on Windows, unless started from a shell
    that sets SHELL, such as Git Bash."""
    path = os.environ.get("SHELL", "")
    for name in ("zsh", "bash", "fish"):
        if name in path:
            return name
    return "powershell" if WINDOWS else "bash"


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
