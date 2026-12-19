"""Every command that needs Mutagen, on a computer without it and with a wrong
``CINNA_MUTAGEN_BIN``: the hint and an exit code, never a traceback."""

import errno
import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from cinna import doctor as doctor_module
from cinna import errors, git_versioning, leftover_credentials, main, sync_overview, sync_session
from cinna.config import list_agent_registry, save_config, upsert_agent_registry, workspace_dir
from cinna.errors import MutagenNotFoundError, mutagen_start_error
from cinna.main import cli
from cinna.mutagen_names import session_name
from cinna.sync_scope import Scope

NOT_ON_PATH = "Mutagen is required but was not found on PATH."
WRONG_VARIABLE = "CINNA_MUTAGEN_BIN does not point to a working Mutagen: "


@pytest.fixture(params=["missing", "no such file", "a folder", "not a program"])
def no_mutagen(request, tmp_path, monkeypatch):
    """Returns the first line of the error that fits."""
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("CINNA_MUTAGEN_BIN", raising=False)
    monkeypatch.setattr(sync_session, "_ensure_ssh_shim_dir", lambda: tmp_path)
    if request.param == "missing":
        return NOT_ON_PATH
    wrong = tmp_path / "wrong-mutagen"
    if request.param == "a folder":
        wrong.mkdir()
    elif request.param == "not a program":
        wrong.write_text("text", encoding="utf-8")
        wrong.chmod(0o755)
    monkeypatch.setenv("CINNA_MUTAGEN_BIN", str(wrong))
    return WRONG_VARIABLE + str(wrong)


@pytest.fixture
def saved_session(tmp_path, monkeypatch, sample_config):
    """Mutagen's own record of a session, left from when it was installed."""
    data = tmp_path / "mutagen-data"
    (data / "sessions").mkdir(parents=True)
    (data / "sessions" / "sync_1").write_text(session_name(sample_config.agent_id), "utf-8")
    monkeypatch.setenv("MUTAGEN_DATA_DIRECTORY", str(data))
    return data


@pytest.fixture
def here(workspace_root, monkeypatch):
    monkeypatch.chdir(workspace_root)
    return workspace_root


def _run(*args, **kwargs):
    result = CliRunner().invoke(cli, list(args), **kwargs)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


@pytest.mark.parametrize(
    "args",
    [
        ["status"],
        ["sync", "status"],
        ["sync", "conflicts"],
        ["sync", "push"],
        ["sync", "pull"],
        ["sync", "resolve", "--prefer", "local"],
    ],
    ids=" ".join,
)
def test_a_command_that_needs_mutagen_shows_the_hint(no_mutagen, here, args):
    result = _run(*args)
    assert result.exit_code == 1
    assert no_mutagen in result.output
    assert "Traceback" not in result.output


def test_exec_runs_nothing_and_shows_the_hint(no_mutagen, saved_session, here):
    result = _run("exec", "ls")
    assert result.exit_code == 1
    assert "nothing was run" in result.output and no_mutagen in result.output


def test_sync_sessions_stays_an_empty_list_when_mutagen_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("CINNA_MUTAGEN_BIN", raising=False)
    monkeypatch.setattr(sync_overview, "_daemon_socket_exists", lambda: True)
    result = _run("sync", "sessions", "--json")
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"result": "ok", "schema": 1, "sessions": []}


def test_sync_stop_shows_the_hint_when_a_daemon_may_run(no_mutagen, monkeypatch):
    monkeypatch.setattr(sync_overview, "_daemon_socket_exists", lambda: True)
    result = _run("sync", "stop", "sync_1", "--json")
    assert result.exit_code == 1
    out = json.loads(result.stdout)
    assert out["code"] == "mutagen_missing" and out["detail"].startswith(no_mutagen)


@pytest.mark.parametrize("dry_run", [True, False])
def test_doctor_reports_it_and_still_does_the_rest(no_mutagen, tmp_path, monkeypatch, dry_run):
    monkeypatch.setattr(main, "_probe_token_statuses", lambda _entries: {})
    monkeypatch.setattr(doctor_module, "_cli_version_findings", lambda _entries: [])
    upsert_agent_registry("gone", "https://p", "tok", tmp_path / "nope")
    result = _run("doctor", *(["--dry-run"] if dry_run else ["--yes"]))
    assert result.exit_code == 1
    assert "healthy" not in result.output
    assert "sync sessions were not checked" in result.output and no_mutagen in result.output
    assert len(list_agent_registry()) == (1 if dry_run else 0)


def test_doctor_with_nothing_else_to_report(no_mutagen):
    result = _run("doctor", "--dry-run")
    assert result.exit_code == 1
    assert "healthy" not in result.output and no_mutagen in result.output


def test_doctor_does_not_blame_mutagen_for_another_failure(monkeypatch):
    def broken(_config):
        raise OSError("something else")

    monkeypatch.setattr(doctor_module.sync_session, "list_all_sessions", broken)
    assert _run("doctor").exit_code == 0


def test_disconnect_works_without_mutagen(no_mutagen, here):
    result = _run("disconnect", input="y\n")
    assert result.exit_code == 0
    assert not (here / ".cinna").exists()


def test_disconnect_keeps_the_config_of_a_saved_session(no_mutagen, here, saved_session):
    result = _run("disconnect", input="y\n")
    assert result.exit_code == 1
    assert "".join(no_mutagen.split()) in "".join(result.output.split())
    assert (here / ".cinna" / "config.json").exists()


def test_disconnect_all_works_without_mutagen(no_mutagen, sample_config, tmp_path, monkeypatch):
    agent = tmp_path / "agents" / "one"  # it deletes every workspace beside this one
    save_config(sample_config, agent)
    monkeypatch.chdir(agent.parent)
    result = _run("disconnect-all", input="y\n")
    assert result.exit_code == 0, result.output
    assert "failed" not in result.output and not agent.exists()


def test_disconnect_all_keeps_a_folder_with_a_saved_session(
    no_mutagen, sample_config, tmp_path, monkeypatch, saved_session
):
    agent = tmp_path / "agents" / "one"
    save_config(sample_config, agent)
    monkeypatch.chdir(agent.parent)
    result = _run("disconnect-all", input="y\n")
    assert result.exit_code == 1
    assert "".join(no_mutagen.split()) in "".join(result.output.split())
    assert (agent / ".cinna" / "config.json").exists()


def test_list_works_without_mutagen(no_mutagen, here):
    upsert_agent_registry("agent-123", "https://p", "tok", here)
    assert _run("list").exit_code == 0


def test_credentials_are_kept_with_a_reason(no_mutagen, sample_config, workspace_root, monkeypatch):
    monkeypatch.setattr(git_versioning, "tracked_under", lambda _folder: [])
    folder = workspace_dir(workspace_root) / "credentials"
    assert "Mutagen was not found" in leftover_credentials._why_keep(sample_config, folder)


def test_a_first_clone_takes_everything(no_mutagen, sample_config, workspace_root):
    assert sync_session.clone_patterns(sample_config, workspace_root, Scope({}, [])) == []


def test_git_commands_are_not_stopped(no_mutagen, saved_session, sample_config, workspace_root, monkeypatch):
    monkeypatch.setattr(git_versioning, "_tracks_credentials", lambda *_a: False)
    git_versioning.refuse_while_old_session(sample_config, workspace_root, None, "https://example.com/r.git", "main", None)


def test_a_missing_working_folder_is_not_called_a_missing_mutagen(monkeypatch):
    monkeypatch.delenv("CINNA_MUTAGEN_BIN", raising=False)
    monkeypatch.setattr(errors.shutil, "which", lambda _name: "/bin/mutagen")
    exc = FileNotFoundError("no such folder")
    assert mutagen_start_error(exc) is exc
    monkeypatch.setenv("CINNA_MUTAGEN_BIN", "/bin/mutagen")
    exc = FileNotFoundError(errno.ENOENT, "No such file or directory", "/the/folder")
    assert mutagen_start_error(exc) is exc


@pytest.mark.parametrize(
    "exc",
    [
        OSError(errno.EINVAL, "made for another processor, on Windows"),
        OSError(86, "made for another processor, on macOS", "/bin/mutagen"),
        FileNotFoundError(errno.ENOENT, "a script without its interpreter", "/bin/mutagen"),
    ],
    ids=["windows", "macos", "script"],
)
def test_a_file_that_cannot_run_here_is_a_wrong_variable(exc, monkeypatch):
    monkeypatch.setenv("CINNA_MUTAGEN_BIN", "/bin/mutagen")
    monkeypatch.setattr(errors.shutil, "which", lambda _name: "/bin/mutagen")
    assert str(mutagen_start_error(exc)).startswith(WRONG_VARIABLE)


def test_a_slow_first_start_gets_a_second_try(sample_config, workspace_root, monkeypatch):
    from cinna import mutagen_runtime

    found = mutagen_runtime.InstalledMutagen(path="/bin/mutagen", version="0.18.1")
    tries = [None, found]
    monkeypatch.setenv("CINNA_MUTAGEN_BIN", "/bin/mutagen")
    monkeypatch.setattr(mutagen_runtime.console, "interactive", lambda: True)
    monkeypatch.setattr(mutagen_runtime, "detect_local_mutagen", lambda: tries.pop(0))
    client = SimpleNamespace(get_sync_runtime=lambda _id: {"mutagen_version": "0.18.1"})
    assert mutagen_runtime.ensure_mutagen_ready(client, sample_config, workspace_root) is found


def test_a_wrong_variable_is_not_answered_with_an_install_prompt(
    no_mutagen, sample_config, workspace_root, monkeypatch
):
    from cinna import mutagen_runtime

    prompts = []
    monkeypatch.setattr(mutagen_runtime.console, "interactive", lambda: True)
    monkeypatch.setattr(
        mutagen_runtime.console, "confirm", lambda *a, **k: prompts.append(a) or True
    )
    client = SimpleNamespace(get_sync_runtime=lambda _id: {"mutagen_version": "0.18.1"})
    with pytest.raises(MutagenNotFoundError) as caught:
        mutagen_runtime.ensure_mutagen_ready(client, sample_config, workspace_root)
    assert caught.value.detail.startswith(no_mutagen)
    assert "required version: 0.18.1" in caught.value.detail
    assert bool(prompts) == (no_mutagen == NOT_ON_PATH)
