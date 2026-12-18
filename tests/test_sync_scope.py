"""Sync classes, the manifest's ``sync`` section and the size guard, without Mutagen.

``test_sync_lifecycle_real_mutagen.py`` proves the patterns against the real one.
"""

import io
import json
import random
import zipfile

import httpx
import pytest
import respx

from cinna import bootstrap, platform_compat, sync_scope, sync_session
from cinna.client import PlatformClient
from cinna.config import workspace_dir
from cinna.sync_scope import MB, NEVER_SYNC, Held, Matcher, Scope, choose_held, parse_section

from .conftest import REAL_MEASURE_HELD, REAL_WAKE

API = "https://platform.example.com/api/v1/cli/agents/agent-123"


@pytest.fixture(autouse=True)
def everything_can_be_stored(monkeypatch):
    """What Windows adds to the scope is in ``test_not_syncing.py``."""
    monkeypatch.setattr(platform_compat, "CHANGED_NAMES", ())
    monkeypatch.setattr(platform_compat, "symlinks_allowed", lambda: True)


def test_defaults_and_never_last():
    patterns = Scope({"app-data/memory": "auto"}).patterns
    assert patterns[:6] == [
        "/app-data/*", "!/app-data/memory", "/databases", "/logs", "/uploads", "/credentials",
    ]
    assert patterns[-len(NEVER_SYNC):] == list(NEVER_SYNC)
    assert sync_scope.keeps_credentials_out(patterns)
    assert not sync_scope.keeps_credentials_out([*patterns, "!/credentials/x"])
    assert not sync_scope.has_whole_never_list([*NEVER_SYNC, "!x"])


@pytest.mark.parametrize("raw", [
    "/etc/passwd", "C:x", "../outside/", "a/../b", "logs/*.log", "credentials/", "Credentials",
    "credentials/x", "a/node_modules/", ".DS_Store", "", "/", ".", "!x", "a//b", "a[1]", 3, None,
])
def test_one_bad_path_means_the_defaults(raw):
    rules, warnings = parse_section({"sync": {"auto": ["app-data/", raw]}})
    assert rules == {} and "defaults apply" in warnings[0]


def test_malformed_sections_and_manifests():
    for manifest in ({"sync": []}, {"sync": {"on_request": "files/archive/"}}, [],
                     {"sync": {"auto": ["a/"], "on_request": ["a"]}}):
        rules, warnings = parse_section(manifest)
        assert rules == {} and warnings
    assert parse_section({"name": "x"}) == ({}, [])
    assert sync_scope.parse_manifest_text("{")[0] == {}
    assert parse_section({"sync": {"auto": ["files/credentials/"]}})[0] == {"files/credentials": "auto"}


def test_matcher_follows_mutagens_rules():
    m = Matcher(["a/*", "!a/b", "*.log", "/x/", "lit\\*", "d/**/z"])
    assert m.ignored("a/c", False) and not m.ignored("a/b/c", False)
    assert m.ignored("deep/e.log", False) and not m.ignored("a/b", True)
    assert m.ignored("x/y", False) and not m.ignored("x", False)
    assert m.ignored("lit*", False) and not m.ignored("litter", False)
    assert m.ignored("d/1/2/z", False) and m.ignored("d/z", False)
    # Unknown syntax is never taken as proof that something is ignored.
    assert not Matcher(["[ab]"]).ignored("a", False)
    assert not Matcher(["/a", "![ab]"]).ignored("a", False)


# ─── size guard ────────────────────────────────────────────────────────────


def lister(files: dict[str, int], excluded=lambda p: False):
    files = {p: s for p, s in files.items() if not excluded(p)}

    def list_dir(path):
        prefix = path + "/" if path else ""
        found = {}
        for name, size in files.items():
            if not name.startswith(prefix):
                continue
            head, _, rest = name[len(prefix):].partition("/")
            e = found.setdefault(
                prefix + head, {"path": prefix + head, "type": "dir" if rest else "file", "size": 0}
            )
            e["size"] += size
        return list(found.values()), False

    return list_dir


def spread(folder, total_mb, count=10):
    return {f"{folder}/f{i}": total_mb * MB // count for i in range(count)}


@pytest.mark.parametrize("files, rules, expected", [
    (spread("files", 190), {}, []),
    (spread("files", 250), {}, ["files"]),
    ({**spread("files/big/raw", 400), **spread("files/docs", 20)}, {}, ["files/big/raw"]),
    ({**spread("files/a", 150), **spread("files/b", 120)}, {}, ["files/a"]),
    ({"files/dump.zip": 300 * MB, "files/x.md": 1}, {}, ["files/dump.zip"]),
    ({"dump.zip": 101 * MB}, {}, ["dump.zip"]),
    (spread("files/big", 400), {"files/big": "auto"}, []),
    ({**spread("files/big", 400), "files/x.md": 1}, {"files/big": "auto"}, []),
    ({**spread("files/big", 400), "files/big/one": 150 * MB}, {"files": "auto"}, ["files/big/one"]),
])
def test_holds_back_the_smallest_path_that_explains_the_size(files, rules, expected):
    assert [h.path for h in choose_held(rules, [], lister(files))] == expected


def test_a_folder_hovering_around_the_limit_changes_the_scope_once():
    held, digests = [], set()
    for mb in (195, 205, 195, 205, 199, 201, 120, 210):
        held = choose_held({}, held, lister(spread("files", mb)))
        digests.add(Scope({}, held).digest)
    assert len(digests) == 2
    assert choose_held({}, held, lister(spread("files", 90))) == []


def test_the_guard_is_idempotent():
    rng = random.Random(7)
    for _ in range(300):
        files = {
            "/".join(rng.choice("abc") for _ in range(rng.randint(1, 4))) + f"/f{i}": rng.randint(0, 140) * MB
            for i in range(rng.randint(1, 12))
        }
        first = choose_held({}, [], lister(files))
        again = choose_held({}, first, lister(files))
        assert Scope({}, again).digest == Scope({}, first).digest, files


def test_big_local_files_are_held(workspace_root):
    ws = workspace_dir(workspace_root)
    (ws / "app-data").mkdir()
    for name in ("big.bin", "app-data/big.bin"):
        with open(ws / name, "wb") as fh:
            fh.truncate(101 * MB)
    assert [h.path for h in sync_scope.big_local_files(workspace_root, Scope())] == ["big.bin"]


# ─── against core's routes ─────────────────────────────────────────────────


@respx.mock
def test_guard_sends_the_sync_patterns_and_survives_an_old_server(sample_config, workspace_root):
    route = respx.get(f"{API}/workspace/entries").mock(
        return_value=httpx.Response(200, json={"entries": [], "truncated": False})
    )
    assert REAL_MEASURE_HELD(sample_config, workspace_root) == []
    assert route.calls[0].request.url.params.get_list("exclude") == Scope().patterns
    for response in (
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(501, json={"detail": {"code": "environment_update_required", "message": "m"}}),
    ):
        route.mock(return_value=response)
        assert REAL_MEASURE_HELD(sample_config, workspace_root) is None


@respx.mock
def test_wake(sample_config):
    route = respx.post(f"{API}/wake").mock(return_value=httpx.Response(200, json={"status": "running"}))
    REAL_WAKE(sample_config)
    route.mock(return_value=httpx.Response(404, json={"detail": "Not Found"}))
    REAL_WAKE(sample_config)  # an old server wakes on connect
    route.mock(return_value=httpx.Response(
        409, json={"detail": {"code": "environment_unavailable", "message": "stopped"}}
    ))
    with pytest.raises(Exception, match="stopped") as err:
        REAL_WAKE(sample_config)
    assert err.value.code == "environment_unavailable"


def _zip(*names, **texts):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(name, texts.get(name, "x"))
    return buf.getvalue()


@respx.mock
@pytest.mark.parametrize("server", ["new", "old"])
def test_clone_gives_the_same_files_from_an_old_and_a_new_server(
    server, sample_config, workspace_root, monkeypatch
):
    monkeypatch.setattr(sync_session, "query_sessions", lambda _c: [])
    manifest = json.dumps({"sync": {"auto": ["app-data/memory/"], "on_request": ["files/archive/"]}})
    names = [
        "cinna-agent.json", "main.py", "app-data/memory/m.md", "app-data/big.db",
        "files/archive/a", "files/b", "logs/l", "credentials/c.json", "x/node_modules/n.js",
    ]
    scope = Scope({"app-data/memory": "auto", "files/archive": "on_request"})

    def workspace(request):
        exclude = request.url.params.get_list("exclude")
        if server == "old":
            return httpx.Response(200, content=_zip(*names, **{"cinna-agent.json": manifest}))
        assert exclude == scope.patterns
        kept = [n for n in names if not Matcher(exclude).ignored(n, False)]
        return httpx.Response(
            200, content=_zip(*kept, **{"cinna-agent.json": manifest}),
            headers={"X-Cinna-Scope-Applied": "1"},
        )

    respx.get(f"{API}/workspace").mock(side_effect=workspace)
    respx.get(f"{API}/workspace/archive").mock(
        return_value=httpx.Response(404, json={"detail": "Not Found"}) if server == "old"
        else httpx.Response(200, content=_zip("cinna-agent.json", **{"cinna-agent.json": manifest}))
    )
    with PlatformClient(sample_config) as client:
        bootstrap.clone_workspace(client, sample_config, workspace_root)
    ws = workspace_dir(workspace_root)
    assert {p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file()} == {
        "cinna-agent.json", "main.py", "app-data/memory/m.md", "files/b",
    }


def test_held_state_round_trip(workspace_root):
    held = [Held("files/big", 300 * MB), Held("a,b", 101 * MB, True)]
    sync_scope.save_held(workspace_root, held)
    assert sync_scope.load(workspace_root).held == held
