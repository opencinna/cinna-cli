"""File-based logging for debugging CLI issues."""

import logging
import logging.handlers
import os
from contextlib import suppress
from pathlib import Path

from cinna.platform_compat import append_opener, lock_file

LOG_FILE = "cinna.log"


class LogFileHandler(logging.handlers.RotatingFileHandler):
    """``cinna.log``, up to 5 MB and three older files.

    Several cinna processes write it at the same time. While a program has it open that
    does not let Windows rename it, the log grows past the limit and a later line tries
    again.
    """

    def __init__(self, path: Path):
        super().__init__(path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
        self.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )

    def _open(self):
        return open(
            self.baseFilename, self.mode, encoding=self.encoding, opener=append_opener
        )

    def doRollover(self) -> None:
        full, self.stream = self.stream, None  # the next write opens the log again
        with suppress(OSError), full:
            lock_file(full, wait=True)  # one process at a time moves the files
            if os.path.samestat(os.fstat(full.fileno()), os.stat(self.baseFilename)):
                # Fails while the file is in use, before the older files are moved.
                os.rename(self.baseFilename, self.baseFilename)
                super().doRollover()


def close_log() -> None:
    """Stop writing ``cinna.log``, before a command deletes it: Windows does not delete
    a file that is open."""
    root = logging.getLogger("cinna")
    for handler in list(root.handlers):
        if isinstance(handler, logging.FileHandler):
            root.removeHandler(handler)
            handler.close()


def setup_logging(verbose: bool = False) -> None:
    """Configure file logging. Logs to ./cinna.log in the current directory."""
    try:
        log_path = Path.cwd() / LOG_FILE
    except (FileNotFoundError, OSError):
        raise SystemExit(
            "Error: Current directory no longer exists.\n"
            "This usually happens after 'cinna disconnect-all' deletes the workspace.\n"
            "Run: cd ~  (or any existing directory) and try again."
        )

    root = logging.getLogger("cinna")
    root.setLevel(logging.DEBUG)
    root.addHandler(LogFileHandler(log_path))

    if verbose:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.DEBUG)
        console_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        root.addHandler(console_handler)
