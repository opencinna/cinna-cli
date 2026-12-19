"""Text piped on stdin is read as UTF-8, whatever the code page of the system."""

import subprocess
import sys

import pytest

from cinna.platform_compat import StdinNotUtf8, read_stdin_text

TEXT = "é ž ✓"
CHILD = (
    "import sys\n"
    "from cinna.platform_compat import read_stdin_text\n"
    "sys.stdout.buffer.write(read_stdin_text().encode('utf-8'))\n"
)


def _child(data: bytes, encoding: str = "cp1252") -> subprocess.CompletedProcess:
    import os

    env = {**os.environ, "PYTHONIOENCODING": encoding, "PYTHONUTF8": "0"}
    return subprocess.run([sys.executable, "-c", CHILD], input=data, capture_output=True, env=env)


def test_a_process_with_a_cp1252_stdin_still_reads_utf8():
    done = _child(TEXT.encode("utf-8"))
    assert done.returncode == 0, done.stderr
    assert done.stdout.decode("utf-8") == TEXT


@pytest.mark.parametrize("count", [1, 2])  # PowerShell 5.1 can send two
def test_a_leading_bom_is_dropped(count):
    data = b"\xef\xbb\xbf" * count + TEXT.encode("utf-8")
    assert _child(data).stdout.decode("utf-8") == TEXT


def test_text_with_cr_lf_keeps_its_bytes():
    done = _child(b"a\r\nb\r\n")
    assert done.stdout == b"a\r\nb\r\n"


def test_bytes_that_are_not_utf8_raise_one_named_error(monkeypatch):
    import io

    class Fake:
        buffer = io.BytesIO("é".encode("cp1252"))

    monkeypatch.setattr(sys, "stdin", Fake())
    with pytest.raises(StdinNotUtf8, match="not valid UTF-8"):
        read_stdin_text()


def test_a_stdin_without_a_byte_layer_still_works(monkeypatch):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeff" + TEXT))
    assert read_stdin_text() == TEXT
