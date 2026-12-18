"""``cinna doctor`` removing local ``credentials/`` copies that no longer sync."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from cinna import leftover_credentials, sync_session
from cinna.config import list_agent_registry, save_config, upsert_agent_registry
from cinna.main import cli
from cinna.sync_session import NEVER_SYNC, session_name

from .conftest import needs_symlinks


@pytest.fixture
def env(sample_config, workspace_root, monkeypatch):
    """A registered workspace with a leftover copy, and a daemon with no sessions."""
    folder = workspace_root / "workspace" / "credentials"
    (folder / "files").mkdir(parents=True)
    (folder / "credentials.json").write_text("SECRET-VALUE")
    (folder / "files" / "mine.key").write_text("SECRET-VALUE")
    upsert_agent_registry(
        sample_config.agent_id, sample_config.platform_url, "tok", workspace_root
    )
    state = SimpleNamespace(
        config=sample_config, root=workspace_root, folder=folder,
        answers=[[]], returncode=0,
    )

    def run(args, config, **_kw):
        if args[:2] != ["sync", "list"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        answer = state.answers.pop(0) if len(state.answers) > 1 else state.answers[0]
        if callable(answer):
            answer = answer()
        return SimpleNamespace(
            returncode=state.returncode, stdout=json.dumps(answer), stderr=""
        )

    monkeypatch.setattr(sync_session, "_run_mutagen", run)
    monkeypatch.setattr("cinna.main._probe_token_statuses", lambda _e: {})
    monkeypatch.setattr("cinna.doctor._cli_version_findings", lambda _e: [])
    return state


def _session(path, ignores=None, name="other", **extra):
    return {
        "identifier": "sync_x",
        "name": name,
        "status": "watching",
        "ignore": {"paths": list(ignores)} if ignores else {},
        "alpha": {"protocol": "local", "path": str(path), "connected": True},
        "beta": {"protocol": "ssh", "host": "h", "path": "/x", "connected": True},
        **extra,
    }


def _find():
    return leftover_credentials.find(list_agent_registry())


def _doctor(*args, input=None):
    result = CliRunner().invoke(cli, ["doctor", *args], input=input)
    assert result.exit_code == 0, result.output
    assert "SECRET-VALUE" not in result.output
    return result.output


# ─── the command ───────────────────────────────────────────────────────────


def test_default_is_no(env):
    out = _doctor(input="\n")
    assert "[y/N]" in out and "copies kept" in out
    assert env.folder.exists()


def test_yes_at_the_prompt_removes_it(env):
    out = _doctor(input="y\n")
    assert "credentials.json" in out and str(Path("files/mine.key")) in out
    assert "keeps its own" in " ".join(out.split())
    assert not env.folder.exists()
    assert list((env.root / ".cinna" / "sync").iterdir()) == []
    assert (env.root / ".cinna" / "config.json").exists()


def test_yes_flag_does_not_cover_it(env):
    assert "--yes does not cover them" in " ".join(_doctor("--yes").split())
    assert env.folder.exists()


def test_dry_run_lists_it(env):
    assert str(Path("files/mine.key")) in _doctor("--dry-run")
    assert env.folder.exists()


# ─── sessions ──────────────────────────────────────────────────────────────


def test_unanswered_daemon_means_no_offer(env):
    env.returncode = 1
    found = _find()
    assert not found.removable and "did not answer" in found.kept[0][1]


@pytest.mark.parametrize(
    "state",
    [{}, {"paused": True}, {"status": "halted-on-root-deletion"},
     {"status": "connecting-beta"}],
)
@pytest.mark.parametrize("where", [".", "workspace", "workspace/credentials/files"])
def test_unscoped_session_around_the_folder_blocks(where, state, env):
    env.answers = [[_session(env.root / where, **state)]]
    assert not _find().removable


def test_unscoped_session_of_this_agent_elsewhere_blocks(env, tmp_path):
    by_name = _session("/elsewhere", name=session_name(env.config.agent_id))
    host = {"protocol": "ssh", "host": f"cinna-agent-{env.config.agent_id}", "path": "/"}
    for session in (by_name, _session("/elsewhere", beta=host)):
        env.answers = [[session]]
        assert not _find().removable


def test_sessions_that_cannot_carry_it_do_not_block(env):
    env.answers = [[
        _session(env.root / "workspace", NEVER_SYNC, session_name(env.config.agent_id)),
        _session(env.root / "workspace" / "scripts"),
        _session("/unrelated"),
    ]]
    assert len(_find().removable) == 1


def test_ignore_that_does_not_cover_the_folder_blocks(env):
    """Anchored to another root, or undone by a negation."""
    for session in (
        _session(env.root, NEVER_SYNC),
        _session(env.root / "workspace", [*NEVER_SYNC, "!/credentials/"]),
        _session(str(env.root / "workspace").upper()),
    ):
        env.answers = [[session]]
        assert not _find().removable


def test_session_appearing_after_the_move_puts_the_folder_back(env):
    item = _find().removable[0]

    def appeared():
        assert not env.folder.exists()  # asked again only once it was moved
        return [_session(env.root / "workspace")]

    env.answers = [[], appeared]
    with pytest.raises(Exception, match="appeared meanwhile"):
        leftover_credentials.remove(item)
    assert (env.folder / "files" / "mine.key").read_text() == "SECRET-VALUE"


def test_folder_recreated_meanwhile_keeps_both_copies(env):
    item = _find().removable[0]

    def appeared():
        env.folder.mkdir()
        (env.folder / "credentials.json").write_text("from the container")
        return [_session(env.root / "workspace")]

    env.answers = [[], appeared]
    with pytest.raises(Exception, match="previous copy is in"):
        leftover_credentials.remove(item)
    assert (env.folder / "credentials.json").read_text() == "from the container"
    assert list((env.root / ".cinna" / "sync").glob("*/files/mine.key"))


def test_refused_at_removal_time(env, monkeypatch):
    item = _find().removable[0]
    env.answers = [[_session(env.root / "workspace")]]
    with pytest.raises(Exception, match="could carry"):
        leftover_credentials.remove(item)
    env.answers = [[]]
    with monkeypatch.context() as m:
        def other_disk(*_a):
            raise OSError("cross-device link")
        m.setattr(os, "rename", other_disk)
        with pytest.raises(Exception, match="could not move"):
            leftover_credentials.remove(item)
    (env.folder / "new").write_text("x")
    with pytest.raises(Exception, match="changed since"):
        leftover_credentials.remove(item)
    assert (env.folder / "files" / "mine.key").exists()


# ─── folders that are never offered ────────────────────────────────────────


def test_git_tracked_folder_is_reported_not_offered(env):
    subprocess.run(["git", "init", "-q"], cwd=env.root, check=True)
    subprocess.run(
        ["git", "add", "-f", "workspace/credentials/credentials.json"],
        cwd=env.root, check=True,
    )
    out = " ".join(_doctor().split())
    assert "git tracks files in it" in out and "Permanently delete" not in out
    assert env.folder.exists()


def test_local_kit_folder_is_never_offered(env):
    (env.root / "cinna-agent.json").write_text("{}")
    found = _find()
    assert not found.removable and not found.kept


def test_needs_the_agents_own_config(env):
    env.config.agent_id = "someone-else"
    save_config(env.config, env.root)
    assert not _find().removable
    (env.root / ".cinna" / "config.json").unlink()
    assert not _find().removable


@pytest.mark.parametrize("which", ["credentials", "workspace"])
@needs_symlinks
def test_symlink_is_never_offered(which, env, tmp_path_factory):
    link = env.folder if which == "credentials" else env.folder.parent
    target = tmp_path_factory.mktemp("kit") / which
    link.rename(target)
    link.symlink_to(target)
    assert not _find().removable
