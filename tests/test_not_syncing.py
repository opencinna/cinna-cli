"""What does not sync: names and links this computer cannot hold, files it could not
write, and archive entries that must not be extracted."""

import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile

import click
import pytest
from click.testing import CliRunner

from cinna import doctor, platform_compat, sync_files, sync_overview, sync_scope, sync_session
from cinna.artifacts import extract_archive
from cinna.config import upsert_agent_registry
from cinna.main import cli
from cinna.sync import extract_workspace_tarball
from cinna.sync_scope import Scope, Unstorable

from .conftest import REAL_CHECK_UNSTORABLE


@pytest.fixture
def windows(monkeypatch):
    """The rules for Windows names, on any system."""
    monkeypatch.setattr(platform_compat, "WINDOWS", True)
    monkeypatch.setattr(platform_compat, "CHANGED_NAMES", ("*.", "* "))
    monkeypatch.setattr(platform_compat, "symlinks_allowed", lambda: False)


# ── scope ────────────────────────────────────────────────────────────────────


def test_the_scope_ignores_changed_names_and_does_not_tell_the_server(windows):
    scope = Scope({"app-data/x": "auto"})
    for path in ("a.", "b ", "d./in.txt", "sub/c.", "app-data/x/y."):
        assert scope.ignored(path, False), path
    assert not scope.ignored("a.b", False) and not scope.ignored("a b/c", False)
    assert not {"*.", "* "} & set(scope.excludes())
    assert sync_scope.has_whole_never_list(scope.patterns)


def test_the_digest_changes_only_where_symlinks_are_not_allowed(monkeypatch):
    monkeypatch.setattr(platform_compat, "symlinks_allowed", lambda: True)
    allowed = Scope().digest
    monkeypatch.setattr(platform_compat, "symlinks_allowed", lambda: False)
    assert Scope().digest != allowed


# ── looking in the container ─────────────────────────────────────────────────


def _run_script(root, *args):
    script = sync_session._UNSTORABLE_SCRIPT.replace("/app/workspace", root.as_posix())
    result = subprocess.run(
        [sys.executable, "-c", script, json.dumps(args)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.partition("cinna-unstorable:")[2])


def test_the_container_script_finds_names_outside_ignored_folders(tmp_path):
    prefix = "\\\\?\\" if os.name == "nt" else ""
    for folder in ("sub", "node_modules", "app-data"):
        (tmp_path / folder).mkdir()
        with open(f"{prefix}{tmp_path / folder}{os.sep}x.", "w"):
            pass
    (tmp_path / "ok.txt").touch()
    found = _run_script(tmp_path, True, True, ["node_modules"], ["app-data"])
    assert found == [[["sub/x.", "name"]], 0]
    assert _run_script(tmp_path, False, True, [], []) == [[], 0]
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "rd", "/s", "/q", prefix + str(tmp_path)], check=True)


def test_what_the_container_has_is_kept_and_said_once(
    windows, monkeypatch, sample_config, workspace_root, capsys
):
    answer = [[["a.", "name"], ["cur", "symlink"]], 0]
    sent = []

    def run(_config, command):
        sent.append(json.loads(command[-1]))
        return "cinna-unstorable:" + json.dumps(answer) + "\n"

    monkeypatch.setattr(sync_files, "_exec_output", run)
    REAL_CHECK_UNSTORABLE(sample_config, workspace_root)
    out = capsys.readouterr().out
    assert "'a.'" in out and "'cur'" in out
    found = [Unstorable("a.", "name"), Unstorable("cur", "symlink")]
    assert sync_scope.load_unstorable(workspace_root) == (found, 0)
    names, links, leaves, paths = sent[0]
    assert names and links and "node_modules" in leaves and {"credentials", "app-data"} <= set(paths)
    REAL_CHECK_UNSTORABLE(sample_config, workspace_root)
    assert capsys.readouterr().out == ""
    monkeypatch.setattr(sync_files, "_exec_output", lambda *_a: "")  # no answer: keep it
    REAL_CHECK_UNSTORABLE(sample_config, workspace_root)
    assert sync_scope.load_unstorable(workspace_root)[0]
    monkeypatch.setattr(sync_files, "_exec_output", lambda *_a: "cinna-unstorable:[[], 0]")
    REAL_CHECK_UNSTORABLE(sample_config, workspace_root)
    assert sync_scope.load_unstorable(workspace_root) == ([], 0)


def test_the_container_is_not_asked_where_everything_can_be_stored(
    monkeypatch, sample_config, workspace_root
):
    monkeypatch.setattr(platform_compat, "CHANGED_NAMES", ())
    monkeypatch.setattr(platform_compat, "symlinks_allowed", lambda: True)
    monkeypatch.setattr(sync_files, "_exec_output", lambda *_a: pytest.fail("asked"))
    REAL_CHECK_UNSTORABLE(sample_config, workspace_root)


# ── Mutagen's problems ───────────────────────────────────────────────────────


SESSION = {
    "identifier": "sync_1",
    "name": "cinna-agent123",
    "status": "watching",
    "alpha": {
        "connected": True,
        "scanProblems": [{"path": "s", "error": "no access"}],
        "transitionProblems": [{"path": "doc.docx", "error": "Access is denied"}],
    },
    "beta": {
        "connected": True,
        "host": "cinna-agent-agent-123",
        "scanProblems": [{"path": "", "error": "gone"}],
        "transitionProblems": [{"path": "w", "error": "read-only"}],
        "excludedTransitionProblems": 4,
    },
}


def test_problems_of_both_sides():
    rows = sync_session.problems(SESSION)
    assert [(p["side"], p["kind"], p["path"], p.get("count")) for p in rows] == [
        ("local", "read", "s", None),
        ("local", "write", "doc.docx", None),
        ("container", "read", "", None),
        ("container", "write", "w", None),
        ("container", "write", None, 4),
    ]
    assert sync_session.problems({"alpha": None}) == []


def test_status_doctor_and_sessions_show_them(monkeypatch, sample_config, workspace_root):
    monkeypatch.chdir(workspace_root)
    upsert_agent_registry("agent-123", "http://h", "t", workspace_root)
    sync_scope.save_unstorable(workspace_root, [Unstorable("a.", "name")], 0)
    monkeypatch.setattr(sync_session, "_list_sessions", lambda _c: [SESSION])
    monkeypatch.setattr("cinna.main._probe_token_statuses", lambda _e: {})
    monkeypatch.setattr(doctor, "_cli_version_findings", lambda _e: [])
    monkeypatch.setattr(sync_overview, "running_sessions", lambda: [SESSION])
    for command in (["sync", "status"], ["doctor", "--dry-run"]):
        result = CliRunner().invoke(cli, command)
        text = " ".join(result.output.split())
        assert result.exit_code == 0, result.output
        for part in (
            "doc.docx could not be written on this computer: Access is denied",
            "4 more could not be written in the container",
            "'a.'",
        ):
            assert part in text, (command, text)
    result = CliRunner().invoke(cli, ["sync", "sessions", "--json"])
    row = json.loads(result.stdout.splitlines()[-1])["sessions"][0]
    assert len(row["problems"]) == 5
    assert row["only_in_container"] == [{"path": "a.", "reason": "name"}]


# ── archives ─────────────────────────────────────────────────────────────────


def test_which_names_leave_the_folder(windows):
    for name in ("/a", "../a", "a/../../b", "D:x", "D:/x", "a\\..\\..\\b", "\\\\host\\share\\x"):
        assert platform_compat.leaves_folder(name), name
    for name in ("a", "./a", "a/b.txt", "..a", "a..b"):
        assert not platform_compat.leaves_folder(name), name


def test_posix_keeps_names_that_only_windows_refuses(monkeypatch):
    monkeypatch.setattr(platform_compat, "WINDOWS", False)
    assert not platform_compat.leaves_folder("D:x") and platform_compat.storable("a:b./c ")
    assert platform_compat.leaves_folder("../a") and platform_compat.leaves_folder("/a")


ENTRIES = ["ok.txt", "D:evil.txt", "trail.", "sub/a:b", "q?.txt", "folder./x.txt", "sub/ok.txt"]


def _tar():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name in ENTRIES:
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    return buffer.getvalue()


def _zip(entries=ENTRIES):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name in entries:
            zf.writestr(name, "x")
    return buffer.getvalue()


@pytest.mark.parametrize("make", [_tar, _zip])
def test_the_clone_skips_what_windows_cannot_store(windows, make, tmp_path):
    target = tmp_path / "ws"
    assert extract_workspace_tarball(make(), target) == ["ok.txt", "sub/ok.txt"]
    extracted = sorted(p.relative_to(target).as_posix() for p in target.rglob("*"))
    assert extracted == ["ok.txt", "sub", "sub/ok.txt"]


def test_fetch_and_artifact_download(windows, tmp_path):
    fetched = sync_files._extract(io.BytesIO(_zip(["ok.txt", "trail."])), tmp_path / "f")
    assert list(fetched) == ["ok.txt"]
    with pytest.raises(click.ClickException, match="Unsafe"):
        sync_files._extract(io.BytesIO(_zip(["D:x"])), tmp_path / "f")
    for bad in ("D:x", "trail."):
        archive = tmp_path / "a.zip"
        archive.write_bytes(_zip(["ok.txt", bad]))
        with pytest.raises(click.ClickException, match="Refusing"):
            extract_archive(archive, tmp_path / "out")
        assert not (tmp_path / "out").exists()
