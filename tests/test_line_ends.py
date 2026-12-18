"""Files whose bytes matter are written with LF on every system.

Python's text mode writes CRLF on Windows. ``windows_text_layer`` makes it do so on any
system, so these tests fail on a Mac without ``newline="\\n"``.
"""

import builtins
import io
import json

import pytest

from cinna import account, context, git_versioning, kit_contract, library, local_import
from cinna.platform_compat import line_end_of


@pytest.fixture
def windows_text_layer(monkeypatch):
    """Text files opened for writing with ``newline=None`` translate ``\\n`` to ``\\r\\n``."""
    real_open = io.open

    def windows_open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, *a, **kw):
        if "b" not in mode and ("w" in mode or "a" in mode) and newline is None:
            newline = "\r\n"
        return real_open(file, mode, buffering, encoding, errors, newline, *a, **kw)

    monkeypatch.setattr(io, "open", windows_open)
    monkeypatch.setattr(builtins, "open", windows_open)


def test_the_fixture_does_write_crlf(windows_text_layer, tmp_path):
    (tmp_path / "x").write_text("a\nb\n", encoding="utf-8")
    assert (tmp_path / "x").read_bytes() == b"a\r\nb\r\n"


def test_publications_file_has_lf(windows_text_layer, tmp_path):
    kit_contract.write_publications(tmp_path, [{"platform_url": "https://x", "agent_id": "a"}])
    data = (tmp_path / kit_contract.PUBLICATIONS_FILENAME).read_bytes()
    assert b"\r" not in data and data.endswith(b"}\n")


def test_manifest_has_lf_and_the_same_hash_on_every_system(windows_text_layer, tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / local_import.MANIFEST_FILENAME).write_text("{}", encoding="utf-8")
    local_import.write_manifest(agent, {"schema_version": 1, "id": "x", "name": "N"})
    data = (agent / local_import.MANIFEST_FILENAME).read_bytes()
    assert b"\r" not in data
    assert data == kit_contract.serialise({"schema_version": 1, "id": "x", "name": "N"}).encode()


def test_a_manifest_an_older_version_wrote_with_crlf_is_not_changed_for_that_alone(tmp_path):
    document = {"schema_version": 1, "id": "x", "name": "N"}
    agent = tmp_path / "agent"
    agent.mkdir()
    path = agent / local_import.MANIFEST_FILENAME
    path.write_bytes(kit_contract.serialise(document).replace("\n", "\r\n").encode())
    _, changed = local_import.write_manifest(agent, document)
    assert changed is False


def test_gitignore_has_lf(windows_text_layer, tmp_path):
    context.generate_gitignore(tmp_path)
    assert b"\r" not in (tmp_path / ".gitignore").read_bytes()


def test_new_claude_settings_have_lf(windows_text_layer, tmp_path):
    account._write_account_claude_settings(tmp_path)
    assert b"\r" not in (tmp_path / ".claude" / "settings.json").read_bytes()


def test_a_users_claude_settings_keep_their_line_ends(windows_text_layer, tmp_path):
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_bytes(b'{\r\n  "permissions": {"deny": []}\r\n}\r\n')
    account._write_account_claude_settings(tmp_path)
    data = path.read_bytes()
    assert b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n")
    assert json.loads(data)["permissions"]["deny"]

    other = tmp_path / "lf" / ".claude" / "settings.json"
    other.parent.mkdir(parents=True)
    other.write_bytes(b'{\n  "permissions": {"deny": []}\n}\n')
    account._write_account_claude_settings(other.parent.parent)
    assert b"\r" not in other.read_bytes()


@pytest.mark.parametrize("writer", ["library", "git_versioning"])
@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_a_git_exclude_file_keeps_its_line_ends(windows_text_layer, tmp_path, writer, ending):
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True)
    exclude.write_bytes(b"mine" + ending + b"other" + ending)
    if writer == "library":
        library.write_local_excludes(tmp_path)
    else:
        git_versioning._write_local_excludes(tmp_path)
    data = exclude.read_bytes()
    assert data.startswith(b"mine" + ending)
    assert data.count(b"\r\n") == (data.count(b"\n") if ending == b"\r\n" else 0)
    # a second run changes nothing
    before = data
    if writer == "library":
        library.write_local_excludes(tmp_path)
    else:
        git_versioning._write_local_excludes(tmp_path)
    assert exclude.read_bytes() == before


def test_line_end_of(tmp_path):
    assert line_end_of(tmp_path / "none") == "\n"
    (tmp_path / "a").write_bytes(b"x")
    assert line_end_of(tmp_path / "a") == "\n"
    (tmp_path / "a").write_bytes(b"x\r\ny\r\n")
    assert line_end_of(tmp_path / "a") == "\r\n"
