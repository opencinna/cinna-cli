"""Moving a session created without the ignore list onto it, and the clone filter."""

import io
import json
import tarfile
import zipfile
from types import SimpleNamespace

import click
import pytest

from cinna import sync_session
from cinna.config import workspace_dir
from cinna.sync import extract_workspace_tarball
from cinna.sync_scope import NEVER_SYNC, Scope, never_synced
from cinna.sync_session import session_name

from .conftest import needs_symlinks


def _ok(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeMutagen:
    """Enough of the daemon to check order: sessions, and a log of verbs."""

    def __init__(self, config, root):
        self.config, self.root = config, root
        self.credentials = workspace_dir(root) / "credentials"
        self.sessions = [self.session("sync_old", ignores=None)]
        self.log: list[str] = []
        self.create_args: list[str] = []
        self.flush_result = _ok()
        self.create_result = _ok()
        self.terminate_result = _ok()
        self.drop_ignores = False
        self.on_flush = lambda: None

    def session(self, identifier, ignores, **extra):
        return {
            "identifier": identifier,
            "name": session_name(self.config.agent_id),
            "status": "watching",
            "paused": False,
            "ignore": {"vcs": True, **({"paths": list(ignores)} if ignores else {})},
            "alpha": {"connected": True, "path": str(workspace_dir(self.root))},
            "beta": {"connected": True},
            **extra,
        }

    def __call__(self, args, config, cwd=None, **_kw):
        verb = args[1]
        if verb == "list":
            return _ok(json.dumps(self.sessions))
        # What was on disk when each step ran: nothing may go before "create".
        self.log.append(verb if self.credentials.exists() else f"{verb} (deleted)")
        if args[0] == "daemon":
            self.log.pop()
            return _ok()
        if verb == "flush":
            self.on_flush()
            return self.flush_result
        if verb == "terminate":
            if self.terminate_result.returncode == 0:
                self.sessions = [
                    s
                    for s in self.sessions
                    if s["identifier"] not in args and s["name"] not in args
                ]
            return self.terminate_result
        if verb in ("pause", "resume"):
            for s in self.sessions:
                s["paused"] = verb == "pause"
        if verb == "create":
            self.create_args = args
            if self.create_result.returncode == 0:
                ignores = [a.split("=", 1)[1] for a in args if a.startswith("--ignore=")]
                labels = dict(
                    a.removeprefix("--label=").split("=") for a in args if a.startswith("--label=")
                )
                self.sessions.append(
                    self.session(
                        "sync_new", [] if self.drop_ignores else ignores, labels=labels
                    )
                )
            return self.create_result
        return _ok()


@pytest.fixture
def fake(sample_config, workspace_root, monkeypatch):
    fake = FakeMutagen(sample_config, workspace_root)
    fake.credentials.mkdir()
    (fake.credentials / "credentials.json").write_text("{}")
    monkeypatch.setattr(sync_session, "_run_mutagen", fake)
    monkeypatch.setattr(sync_session.time, "sleep", lambda _s: None)
    return fake


ENTRY_POINTS = pytest.mark.parametrize(
    "run", [sync_session.ensure_session, sync_session.start], ids=["ensure", "start"]
)


def _unchanged(fake):
    assert [s["identifier"] for s in fake.sessions] == ["sync_old"]
    assert (fake.credentials / "credentials.json").exists()
    assert "terminate" not in fake.log and "create" not in fake.log


# ─── the migration ─────────────────────────────────────────────────────────


@ENTRY_POINTS
def test_migration_order_and_delete_last(run, fake, capsys):
    run(fake.config, fake.root)
    assert fake.log == ["flush", "terminate", "create"]
    assert [s["identifier"] for s in fake.sessions] == ["sync_new"]
    assert not fake.credentials.exists()
    assert "Removed the local copy" in " ".join(capsys.readouterr().out.split())


@ENTRY_POINTS
def test_create_passes_every_ignore_as_a_flag(run, fake):
    fake.sessions = []
    run(fake.config, fake.root)
    assert [f"--ignore={p}" for p in Scope().patterns] == [
        a for a in fake.create_args if a.startswith("--ignore=")
    ]
    assert "--ignore-vcs" in fake.create_args
    assert not (fake.root / "mutagen.yml").exists()


def test_session_with_the_list_is_reused(fake):
    fake.sessions = [
        fake.session("sync_ok", Scope().patterns, labels={"cinna-scope": Scope().digest})
    ]
    sync_session.ensure_session(fake.config, fake.root)
    assert fake.log == []
    assert fake.credentials.exists()


@ENTRY_POINTS
@pytest.mark.parametrize("stderr", ["boom", "unresolved conflicts", "session is paused"])
def test_failed_flush_changes_nothing(run, stderr, fake):
    """Including the "conflict" exit a plain flush() tolerates."""
    fake.flush_result = _ok(returncode=1, stderr=stderr)
    with pytest.raises(click.ClickException, match="Nothing was changed"):
        run(fake.config, fake.root)
    _unchanged(fake)


@ENTRY_POINTS
@pytest.mark.parametrize(
    "state", [{"paused": True}, {"status": "halted-on-root-deletion"}]
)
def test_halted_or_unreadable_paused_session_is_not_even_flushed(run, state, fake):
    """The paused one has no archive here, so nothing proves a resume is safe."""
    fake.sessions[0].update(state)
    with pytest.raises(click.ClickException, match="Nothing was changed"):
        run(fake.config, fake.root)
    assert fake.log == []
    _unchanged(fake)


def test_paused_session_is_paused_again_after_a_failed_flush(fake, monkeypatch):
    monkeypatch.setattr(sync_session, "_why_not_resume", lambda _s: None)
    fake.sessions[0]["paused"] = True
    fake.flush_result = _ok(returncode=1, stderr="boom")
    with pytest.raises(click.ClickException, match="Nothing was changed"):
        sync_session.ensure_session(fake.config, fake.root)
    assert fake.log == ["resume", "flush", "pause"] and fake.sessions[0]["paused"]


@pytest.mark.parametrize(
    "after",
    [
        {"beta": {"connected": False}},
        {"lastError": "beta polling error"},
        {"paused": True},
        {"identifier": "sync_other"},
    ],
)
def test_flush_that_exits_zero_but_did_not_hold_changes_nothing(after, fake):
    fake.on_flush = lambda: fake.sessions[0].update(after)
    with pytest.raises(click.ClickException, match="Nothing was changed"):
        sync_session.ensure_session(fake.config, fake.root)
    assert fake.log == ["flush"]
    assert fake.credentials.exists()


def test_failed_terminate_creates_and_deletes_nothing(fake):
    fake.terminate_result = _ok(returncode=1, stderr="daemon gone")
    with pytest.raises(click.ClickException, match="nothing was deleted"):
        sync_session.ensure_session(fake.config, fake.root)
    assert fake.log == ["flush", "terminate"]
    assert fake.credentials.exists()


def test_conflict_elsewhere_does_not_block(fake):
    fake.sessions[0]["conflicts"] = [{"root": "scripts/credentials/a.py"}]
    sync_session.ensure_session(fake.config, fake.root)
    assert not fake.credentials.exists()


@pytest.mark.parametrize(
    "state, named",
    [
        ({"conflicts": [{"root": "credentials/x.json"}]}, "credentials/x.json"),
        (
            {
                "conflicts": [
                    {"root": "", "alphaChanges": [{"path": "credentials/y.json"}]}
                ]
            },
            "credentials/y.json",
        ),
        ({"conflicts": [{"root": ""}]}, "the workspace root"),
        # Mutagen lists ten and counts the rest.
        ({"conflicts": [{"root": "a"}], "excludedConflicts": 1}, "than Mutagen lists"),
        (
            {
                "beta": {
                    "connected": True,
                    "transitionProblems": [{"path": "credentials/z.json"}],
                }
            },
            "credentials/z.json",
        ),
    ],
)
def test_credentials_kept_when_the_container_may_lack_them(state, named, fake, capsys):
    fake.sessions[0].update(state)
    sync_session.ensure_session(fake.config, fake.root)
    assert fake.log == ["flush", "terminate", "create"]
    assert fake.credentials.exists()
    out = " ".join(capsys.readouterr().out.split())
    assert "Keeping" in out and named in out
    # The verdict is final: a later run has no proof to delete on.
    sync_session.ensure_session(fake.config, fake.root)
    assert fake.credentials.exists()


def test_credentials_that_keep_changing_are_kept(fake):
    n = iter(range(100))
    fake.on_flush = lambda: (fake.credentials / "new").write_text("x" * next(n))
    sync_session.ensure_session(fake.config, fake.root)
    assert fake.log.count("flush") == 3
    assert fake.credentials.exists()


def test_no_delete_when_the_new_session_lacks_the_list(fake):
    fake.drop_ignores = True
    sync_session.ensure_session(fake.config, fake.root)
    assert fake.log == ["flush", "terminate", "create"]
    assert fake.credentials.exists()


# ─── interrupted after the terminate ───────────────────────────────────────


@ENTRY_POINTS
def test_failed_create_keeps_credentials_and_next_run_finishes(run, fake):
    fake.create_result = _ok(returncode=1, stderr="unreachable")
    with pytest.raises(click.ClickException):
        run(fake.config, fake.root)
    assert fake.sessions == [] and fake.credentials.exists()

    fake.create_result = _ok()
    run(fake.config, fake.root)
    assert not fake.credentials.exists()


def test_next_run_keeps_credentials_edited_in_between(fake, capsys):
    fake.create_result = _ok(returncode=1, stderr="unreachable")
    with pytest.raises(click.ClickException):
        sync_session.ensure_session(fake.config, fake.root)
    (fake.credentials / "mine.json").write_text("local only")

    fake.create_result = _ok()
    sync_session.ensure_session(fake.config, fake.root)
    assert (fake.credentials / "mine.json").exists()
    assert "changed after its last sync" in " ".join(capsys.readouterr().out.split())


@ENTRY_POINTS
def test_no_old_session_is_no_reason_to_delete(run, fake):
    fake.sessions = []
    run(fake.config, fake.root)
    assert fake.credentials.exists()


def test_cleanup_waits_while_any_session_here_lacks_the_list(fake):
    marker = sync_session._cleanup_marker(fake.root)
    marker.parent.mkdir(parents=True)
    proof = sync_session.credentials_fingerprint(fake.root)
    marker.write_text(json.dumps({"fingerprint": proof}))
    fake.sessions.append(fake.session("sync_new", NEVER_SYNC))
    sync_session.finish_credentials_cleanup(fake.config, fake.root)
    assert fake.credentials.exists() and marker.exists()


@needs_symlinks
def test_symlinked_credentials_are_never_removed(fake, tmp_path):
    """`/credentials/` ignores directories only: removing a link would sync."""
    target = tmp_path / "elsewhere"
    fake.credentials.rename(target)
    fake.credentials.symlink_to(target)
    sync_session.ensure_session(fake.config, fake.root)
    assert fake.credentials.is_symlink() and any(target.iterdir())


# ─── the clone ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path, is_dir, expected",
    [
        ("credentials", True, True),
        ("./credentials/credentials.json", False, True),
        ("credentials", False, True),
        ("scripts/credentials/a.py", False, False),
        ("webapp/node_modules/x/index.js", False, True),
        ("scripts/__pycache__/", True, True),
        ("docs/.DS_Store", False, True),
        ("scripts/main.py", False, False),
    ],
)
def test_never_synced(path, is_dir, expected):
    assert never_synced(path, is_dir) is expected


@pytest.mark.parametrize("kind", ["tar", "zip"])
def test_extract_skips_the_list_only_when_asked(kind, tmp_path):
    names = ["credentials/c.json", "a/node_modules/m.js", "a/credentials/ok.py", "b.py"]
    buf = io.BytesIO()
    if kind == "tar":
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name in names:
                info = tarfile.TarInfo(name)
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
    else:
        with zipfile.ZipFile(buf, "w") as zf:
            for name in names:
                zf.writestr(name, "x")
    data = buf.getvalue()
    assert extract_workspace_tarball(data, tmp_path / "all") == names
    filtered = extract_workspace_tarball(data, tmp_path / "some", skip=never_synced)
    assert filtered == ["a/credentials/ok.py", "b.py"]
    assert not (tmp_path / "some" / "credentials").exists()


def test_clone_filters_without_an_old_session(fake):
    scope = Scope()
    fake.sessions = [fake.session("sync_ok", scope.patterns, labels={"cinna-scope": scope.digest})]
    assert sync_session.clone_patterns(fake.config, fake.root, scope) == scope.patterns
    assert fake.log == []


def test_clone_into_a_deleted_folder_ends_the_old_session_first(fake):
    """Left alive, it would read the filtered clone as deletions."""
    (fake.credentials / "credentials.json").unlink()
    fake.credentials.rmdir()
    assert sync_session.clone_patterns(fake.config, fake.root, Scope()) == Scope().patterns
    assert fake.sessions == []


def test_clone_leaves_out_only_what_a_leftover_session_ignores(fake, monkeypatch):
    assert sync_session.clone_patterns(fake.config, fake.root, Scope()) == []
    assert len(fake.sessions) == 1
    fake.sessions = [fake.session("sync_081", NEVER_SYNC)]  # app-data/ syncs in 0.8.1
    assert sync_session.clone_patterns(fake.config, fake.root, Scope()) == list(NEVER_SYNC)
    monkeypatch.setattr(sync_session, "_run_mutagen", lambda *a, **k: _ok(returncode=1))
    assert sync_session.clone_patterns(fake.config, fake.root, Scope()) == []


def test_migration_keeps_git_tracked_credentials(fake, capsys):
    """Their removal could be committed and reach the agent through git."""
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=fake.root, check=True)
    subprocess.run(["git", "add", "-f", "workspace"], cwd=fake.root, check=True)
    sync_session.ensure_session(fake.config, fake.root)
    assert [s["identifier"] for s in fake.sessions] == ["sync_new"]
    assert fake.credentials.exists()
    assert "git tracks files" in " ".join(capsys.readouterr().out.split())
