"""qixos-rebuild relock re-locks what is built from a working tree it can reach.

That is a localFlake, whose tree is on the admin, and a nube built from a config vault's
refs/qixos/live, which is whatever is on disk in the vault. A lock written into either
tree is what the next switch uses. Anything else would not see it: a branch, a tag or a
rev in a vault, a forge. Those are listed with the reason and left alone.

The admin learns nothing from a vault but its exit status, the rule qixos.Switch follows
too. What a vault writes came from a disposable that fetched from the internet, and the
admin holds the Admin API.
"""
import json
import subprocess
import sys
import tarfile

from pathlib import Path, PurePosixPath

import pytest
from pydantic import ValidationError

from qixos_rebuild.config import QixosConfig
from qixos_rebuild import relock as relock_module
from qixos_rebuild.relock import RelockError, family_lock_flake, plan, relock
from qixos_rebuild.switch import tar

LIVE = "ref=refs/qixos/live"

# Where relative localFlake paths would resolve. No test of vault flakes reaches it.
HERE = Path(".")


def nube(url):
    return {"properties": {"label": "red"}, "remoteFlake": {"url": url, "output": "x"}}


def local_nube(path):
    return {"properties": {"label": "red"}, "localFlake": {"path": path, "output": "x"}}


def config(families=None, standalones=None):
    return QixosConfig.model_validate({
        "managementTag": "created-by-admin",
        "baseTemplate": "base",
        "nubeFamilies": families or {},
        "standaloneNubes": standalones or {},
    })


def test_each_live_flake_is_relocked_once():
    p = plan(config(
        families={
            "a-template": {
                "template": nube(f"git+ssh://vault.qube/nubes?{LIVE}&dir=t"),
                "appVms": {
                    "a-one": nube(f"git+ssh://vault.qube/nubes?{LIVE}&dir=x"),
                    "a-two": nube(f"git+ssh://vault.qube/nubes?{LIVE}&dir=x/"),
                },
            },
            "b-template": {
                "template": nube("github:example/template"),
                "appVms": {"b-one": nube(f"git+ssh://vault.qube/nubes?{LIVE}&dir=./x")},
            },
        },
        standalones={"s": nube(f"git+ssh://vault.qube/nubes?{LIVE}&dir=z")},
    ), HERE)

    assert p.vaults == {("vault", "nubes"): ["t", "x", "z"]}
    assert [name for name, _ in p.skipped] == ["b-template"]


def test_an_inline_families_flakes_edited_in_place_are_relocked(repo):
    """An inline family has no flake of its own. A directory input and an input on a
    vault's live ref can still be flakes with their own locks, and nothing else would move
    those. A remote is held by the template's lock, and plain files have no lock."""
    inline = {"properties": {"label": "red"}, "inline": True}
    inputs = {
        "nixpkgs": "nixpkgs/nixos-unstable",
        "qixCore": "github:example/qixos",
        "mine": {"path": "../nubes/a"},
        "files": {"path": "../nubes/b", "flake": False},
        "draft": f"git+ssh://vault.qube/nubes?{LIVE}&dir=x",
        "notes": {"url": f"git+ssh://vault.qube/notes?{LIVE}", "flake": False},
        "branch": "git+ssh://vault.qube/nubes?ref=refs/heads/main&dir=y",
    }
    p = plan(config(
        families={"c": {"inputs": inputs, "template": inline, "appVms": {"a": inline}}},
        standalones={"s": {**inline, "inputs": {"nixpkgs": "n", "qixCore": "q", "also": f"git+ssh://vault.qube/nubes?{LIVE}&dir=z"}}},
    ), repo / "realm")

    assert p.local == {repo.resolve(): ["nubes/a"]}
    assert p.vaults == {("vault", "nubes"): ["x", "z"]}
    assert p.skipped == []


def test_the_repo_is_named_the_way_the_git_client_names_it():
    # qubes-git-client asks the vault for basename(path, ".git"), so a lock has to be
    # written into the repo a fetch of the same url reads.
    p = plan(config(standalones={
        "s": nube(f"git+ssh://vault.qube/nubes.git?{LIVE}&dir=a/b"),
        "r": nube(f"git+ssh://vault.qube/other?{LIVE}"),
    }), HERE)

    assert p.vaults == {("vault", "nubes"): ["a/b"], ("vault", "other"): ["."]}


@pytest.mark.parametrize("url", [
    "git+ssh://vault.qube/nubes?ref=refs/heads/master&dir=a",
    "git+ssh://vault.qube/nubes?ref=refs/tags/v1&dir=a",
    "git+ssh://vault.qube/nubes?dir=a",
    f"git+ssh://vault.qube/nubes?{LIVE}&rev=0123456789abcdef0123456789abcdef01234567&dir=a",
    # nix builds the first of a repeated key, so this builds master.
    f"git+ssh://vault.qube/nubes?ref=refs/heads/master&{LIVE}&dir=a",
    "git+ssh://forge.example/nubes?ref=refs/qixos/live&dir=a",
    "git+https://github.com/example/nubes?dir=a",
    "github:example/nubes",
])
def test_nothing_but_a_live_vault_flake_is_relocked(url):
    p = plan(config(standalones={"s": nube(url)}), HERE)

    assert p.vaults == {}
    assert [name for name, _ in p.skipped] == ["s"]


@pytest.fixture
def repo(tmp_path):
    """A git checkout holding two local flakes, the realm config's dir among them."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for d in ("nubes/a", "nubes/b"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "flake.nix").write_text("{}\n")
    (tmp_path / "realm").mkdir()
    (tmp_path / "realm" / "flake.nix").write_text("{}\n")
    return tmp_path


def test_local_flakes_are_grouped_by_the_tree_they_are_shipped_from(repo):
    # The switch ships a localFlake's git root, so that is the tree its lock is made
    # from and written into, and dirs are relative to it.
    p = plan(config(standalones={
        "s-a": local_nube("nubes/a"),
        "s-a-again": local_nube("nubes/a/"),
        "s-b": local_nube(str(repo / "nubes/b")),
    }), repo / "realm")

    assert p.local == {repo.resolve(): ["nubes/a", "nubes/b"]}
    assert p.skipped == []


def test_local_flakes_are_relocked_from_a_tar_of_their_tree(repo, monkeypatch):
    seen = {}

    def fake_relock(tar, dirs, worktree, log, disposable_log):
        with tarfile.open(tar) as archive:
            seen["names"] = names(archive)
        seen["dirs"], seen["worktree"], seen["tar"] = dirs, worktree, tar
        return {}

    monkeypatch.setattr(relock_module, "relock_tree", fake_relock)

    relock(config(standalones={"s-a": local_nube("nubes/a")}), repo / "realm", "admin")

    assert seen["dirs"] == ["nubes/a"]
    assert seen["worktree"] == repo.resolve()
    assert "nubes/a/flake.nix" in seen["names"]
    assert not Path(seen["tar"]).exists(), "the tar of the tree is left behind"


def names(archive):
    return {str(PurePosixPath(n)) for n in archive.getnames()}


def test_a_local_tree_is_shipped_as_git_add_would_record_it(repo):
    # What someone editing means to build includes files they have not added yet. What
    # they ignore, and the history, stay on the admin.
    (repo / ".gitignore").write_text("secret\n")
    (repo / "secret").write_text("x\n")
    (repo / "nubes/a/new.nix").write_text("{}\n")

    path = tar(repo)
    try:
        with tarfile.open(path) as archive:
            shipped = names(archive)
    finally:
        path.unlink()

    assert "nubes/a/new.nix" in shipped
    assert "secret" not in shipped
    assert not [n for n in shipped if n == ".git" or n.startswith(".git/")]


def test_a_local_tree_is_shipped_whole_from_a_subdirectory_of_it(repo, monkeypatch):
    # qixos-rebuild is run from the realm config's dir, inside the tree it ships. Git
    # takes a cwd inside the work tree as a prefix, and git archive then writes that
    # subdirectory alone.
    monkeypatch.chdir(repo / "realm")

    path = tar(repo)
    try:
        with tarfile.open(path) as archive:
            shipped = names(archive)
    finally:
        path.unlink()

    assert "nubes/a/flake.nix" in shipped


def test_the_checkouts_own_git_config_runs_nothing(repo, tmp_path_factory):
    # A checkout copied onto the admin brings its .git/config, and whoever wrote that
    # chose the commands in it that git runs.
    ran = tmp_path_factory.mktemp("out") / "ran"
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", f"touch {ran}"], check=True)

    tar(repo).unlink()

    assert not ran.exists()


def test_a_local_flake_not_relocked_fails_the_relock(repo, monkeypatch):
    monkeypatch.setattr(relock_module, "relock_tree", lambda tar, dirs, worktree, log, disposable_log: {"nubes/a": "it broke"})

    with pytest.raises(RelockError) as raised:
        relock(config(standalones={
            "s-a": local_nube("nubes/a"),
            "s-b": local_nube("nubes/b"),
        }), repo / "realm", "admin")

    assert "nubes/a" in str(raised.value)


class FakeRun:
    def __init__(self, returncodes):
        self.calls = []
        self.returncodes = list(returncodes)

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, self.returncodes.pop(0))


def live_standalones(*repos):
    return config(standalones={
        f"s-{repo}": nube(f"git+ssh://vault.qube/{repo}?{LIVE}&dir=d") for repo in repos
    })


def test_a_vault_is_told_which_dirs_and_answers_only_with_its_status(monkeypatch):
    fake = FakeRun([0])
    monkeypatch.setattr(subprocess, "run", fake)

    relock(live_standalones("nubes"), HERE, "admin")

    [(args, kwargs)] = fake.calls
    assert args == ["qrexec-client-vm", "vault", "qixos.RelockConfigVault+nubes"]
    assert json.loads(kwargs["input"]) == {"version": 0, "dirs": ["d"]}
    for stream in ("stdout", "stderr"):
        assert kwargs.get(stream) is subprocess.DEVNULL, (
            f"the vault's {stream} is inherited, so what a disposable fetched can reach "
            "the admin's terminal"
        )


def test_one_failed_vault_does_not_stop_the_others(monkeypatch):
    fake = FakeRun([1, 0])
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(RelockError) as raised:
        relock(live_standalones("first", "second"), HERE, "admin")

    assert [args[2] for args, _ in fake.calls] == [
        "qixos.RelockConfigVault+first",
        "qixos.RelockConfigVault+second",
    ]
    # The vault's own log is the only account of what failed, so the error says where.
    assert "vault" in str(raised.value)
    assert "relock-first.log" in str(raised.value)


def test_a_bad_dir_fails_the_relock_before_any_vault_is_called(monkeypatch):
    fake = FakeRun([0, 0])
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(ValidationError):
        relock(config(standalones={
            "s-first": nube(f"git+ssh://vault.qube/first?{LIVE}&dir=d"),
            "s-second": nube(f"git+ssh://vault.qube/second?{LIVE}&dir=../d"),
        }), HERE, "admin")

    assert fake.calls == []


INLINE = {"properties": {"label": "red"}, "inline": True}


def inline_family(**inputs):
    return {"inputs": {"nixpkgs": "nixpkgs/nixos-unstable", "qixCore": "github:example/qixos", **inputs},
            "template": INLINE, "appVms": {"a": INLINE}}


def test_an_inline_families_lock_pins_its_urls_and_nothing_edited_in_place(repo):
    """The lock kept on the admin is made in a disposable, which has neither the admin's
    directories nor a vault's worktree. The template reads those again on every switch
    anyway, so the lock leaves them out."""
    p = plan(config(
        families={"c": inline_family(
            community="github:example/community",
            notes={"url": "github:example/notes", "flake": False},
            mine={"path": "../nubes/a"},
            draft=f"git+ssh://vault.qube/nubes?{LIVE}&dir=x",
        )},
        standalones={"s": {**INLINE, "inputs": {"nixpkgs": "n", "qixCore": {"path": "../nubes/b"}}}},
    ), repo / "realm")

    assert {name: sorted(inputs) for name, inputs in p.families.items()} == {
        "c": ["community", "nixpkgs", "notes", "qixCore"],
        "s": ["nixpkgs"],
    }


def test_the_flake_a_families_lock_is_made_from_follows_only_what_it_declares(repo):
    """nix refuses a follows that names an input the flake does not have. A family whose
    qixCore is a directory has no qixCore in this flake, so nothing in it follows one."""
    p = plan(config(families={"c": inline_family(
        qixCore={"path": "../nubes/a"},
        community="github:example/community",
        notes={"url": "github:example/notes", "flake": False},
    )}), repo / "realm")

    flake = family_lock_flake(p.families["c"])

    assert 'community = { url = "github:example/community"; flake = true; };' in flake
    assert 'community.inputs.nixpkgs.follows = "nixpkgs";' in flake
    assert 'notes = { url = "github:example/notes"; flake = false; };' in flake
    assert "qixCore" not in flake
    assert "nubes/a" not in flake


@pytest.fixture
def lock_disposable(monkeypatch):
    """Stands in for the disposable. It records each call and writes a lock into the tree
    it was given."""
    calls = []

    def fake(tar, flake_dir, worktree, log, inputs=None):
        with tarfile.open(tar) as archive:
            had = {PurePosixPath(m.name).name: archive.extractfile(m).read() for m in archive if m.isfile()}
        calls.append({"dir": flake_dir, "had": had, "inputs": inputs, "log": log})
        (worktree / "flake.lock").write_text(f"lock {len(calls)}\n")
        return None

    monkeypatch.setattr(relock_module, "lock_in_disposable", fake)
    return calls


def test_each_inline_family_gets_a_lock_beside_the_realm_config_from_its_own_disposable(repo, lock_disposable):
    relock(config(families={
        "c": inline_family(community="github:example/community"),
        "d": inline_family(),
    }), repo / "realm", "admin")

    assert (repo / "realm/families/c.lock").read_text() == "lock 1\n"
    assert (repo / "realm/families/d.lock").read_text() == "lock 2\n"
    first, second = lock_disposable
    assert b"github:example/community" in first["had"]["flake.nix"]
    assert b"community" not in second["had"]["flake.nix"]
    # No lock went along, and no input was named, so every input is resolved afresh.
    assert "flake.lock" not in first["had"] and first["inputs"] is None


def test_relock_input_moves_that_input_alone_in_the_families_that_have_it(repo, lock_disposable, monkeypatch):
    (repo / "realm/families").mkdir()
    (repo / "realm/families/c.lock").write_text("as it was\n")
    (repo / "realm/families/d.lock").write_text("untouched\n")
    # A localFlake's lock holds inputs of its own, and naming a family's input leaves it alone.
    monkeypatch.setattr(relock_module, "relock_tree", lambda *a, **k: pytest.fail("re-locked a localFlake"))

    relock(config(
        families={"c": inline_family(community="github:example/community"), "d": inline_family()},
        standalones={"s-a": local_nube("nubes/a")},
    ), repo / "realm", "admin", ["community"])

    [call] = lock_disposable
    # The lock as it was goes along, since it holds the pins of every other input.
    assert call["had"]["flake.lock"] == b"as it was\n" and call["inputs"] == ["community"]
    assert (repo / "realm/families/c.lock").read_text() == "lock 1\n"
    assert (repo / "realm/families/d.lock").read_text() == "untouched\n"


def test_relock_input_refuses_a_name_no_family_lock_pins(repo, lock_disposable):
    with pytest.raises(RelockError) as raised:
        relock(config(families={"c": inline_family(mine={"path": "../nubes/a"})}), repo / "realm", "admin", ["mine"])

    assert "mine" in str(raised.value)
    assert lock_disposable == []


@pytest.mark.parametrize("asked", [False, True])
def test_what_a_disposable_prints_is_shown_on_the_admin_only_when_asked(repo, lock_disposable, monkeypatch, asked):
    shown = sys.stderr.buffer if asked else None
    logs = []
    monkeypatch.setattr(relock_module, "relock_tree", lambda tar, dirs, worktree, log, disposable_log: logs.append(disposable_log) or {})

    relock(config(families={"c": inline_family()}, standalones={"s-a": local_nube("nubes/a")}),
           repo / "realm", "admin", print_from_disposable=asked)

    assert [call["log"] for call in lock_disposable] == [shown]
    assert logs == [shown]


def test_a_family_whose_lock_failed_keeps_the_lock_it_had(repo, monkeypatch):
    (repo / "realm/families").mkdir()
    (repo / "realm/families/c.lock").write_text("as it was\n")
    monkeypatch.setattr(relock_module, "lock_in_disposable", lambda *a, **k: "it broke")

    with pytest.raises(RelockError) as raised:
        relock(config(families={"c": inline_family()}), repo / "realm", "admin")

    assert "families/c.lock" in str(raised.value) and "it broke" in str(raised.value)
    # Nothing the disposable printed was shown, so the message says how to see it.
    assert "--print-from-disposable" in str(raised.value)
    assert (repo / "realm/families/c.lock").read_text() == "as it was\n"


def test_a_realm_config_that_is_not_a_directory_here_gets_no_lock(tmp_path, lock_disposable):
    """The lock is written beside the realm config. For a flake url there is no such place."""
    with pytest.raises(RelockError):
        relock(config(families={"c": inline_family()}), tmp_path / "path:" / "elsewhere", "admin")

    assert lock_disposable == [] and not (tmp_path / "path:").exists()
