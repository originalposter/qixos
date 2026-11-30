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
import re
import subprocess
import tarfile

from pathlib import Path, PurePosixPath

import pytest
from pydantic import ValidationError

from qixos_rebuild.config import QixosConfig
from qixos_rebuild.errors import LocalFlakeError
from qixos_rebuild import relock as relock_module
from qixos_rebuild.relock import RelockError, plan, relock
from qixos_rebuild.switch import tar

LIVE = "ref=refs/qixos/live"

# Where relative localFlake paths would resolve. No test of vault flakes reaches it.
HERE = Path(".")


def nube(url):
    return {"properties": {"label": "red"}, "remoteFlake": {"url": url, "output": "x"}}


def local_nube(path):
    return {"properties": {"label": "red"}, "localFlake": {"path": path, "output": "x"}}


def config(clusters=None, standalones=None):
    return QixosConfig.model_validate({
        "managementTag": "created-by-admin",
        "baseTemplate": "base",
        "nubeClusters": clusters or {},
        "standaloneNubes": standalones or {},
    })


def test_each_live_flake_is_relocked_once():
    p = plan(config(
        clusters={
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
    """A git checkout holding two local flakes, the outer config's dir among them."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for d in ("nubes/a", "nubes/b"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "flake.nix").write_text("{}\n")
    (tmp_path / "outer").mkdir()
    return tmp_path


def test_local_flakes_are_grouped_by_the_tree_they_are_shipped_from(repo):
    # The switch ships a localFlake's whole git root, so that is the tree its lock is made
    # from and written into, and dirs are relative to it.
    p = plan(config(standalones={
        "s-a": local_nube("nubes/a"),
        "s-a-again": local_nube("nubes/a/"),
        "s-b": local_nube(str(repo / "nubes/b")),
    }), repo / "outer")

    assert p.local == {repo.resolve(): ["nubes/a", "nubes/b"]}
    assert p.skipped == []


def test_a_local_flake_outside_a_git_repo_is_an_error_not_a_crash(tmp_path):
    (tmp_path / "x").mkdir()

    with pytest.raises(LocalFlakeError):
        plan(config(standalones={"s-x": local_nube(str(tmp_path / "x"))}), tmp_path)


def test_a_checkout_that_cannot_be_packed_is_listed_as_failed(repo):
    # The checkout is not trusted, so git failing on it is an outcome to report, here
    # after other checkouts may already be re-locked.
    (repo / "nubes/a/flake.nix").chmod(0)

    with pytest.raises(RelockError) as raised:
        relock(config(standalones={"s-a": local_nube("nubes/a")}), repo / "outer", "admin")

    assert "could not pack" in str(raised.value)


def test_local_flakes_are_relocked_from_a_tar_of_their_tree(repo, monkeypatch):
    seen = {}

    def fake_relock(tar, dirs, worktree, log):
        with tarfile.open(tar) as archive:
            seen["names"] = names(archive)
        seen["dirs"], seen["worktree"], seen["tar"] = dirs, worktree, tar
        return {}

    monkeypatch.setattr(relock_module, "relock_tree", fake_relock)

    relock(config(standalones={"s-a": local_nube("nubes/a")}), repo / "outer", "admin")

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


def test_the_checkouts_own_git_config_runs_nothing(repo, tmp_path_factory):
    # A checkout copied onto the admin brings its .git/config, and whoever wrote that
    # chose the commands in it that git runs.
    ran = tmp_path_factory.mktemp("out") / "ran"
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", f"touch {ran}"], check=True)

    tar(repo).unlink()

    assert not ran.exists()


def test_a_local_flake_not_relocked_fails_the_relock(repo, monkeypatch, capsys):
    monkeypatch.setattr(relock_module, "relock_tree", lambda tar, dirs, worktree, log: {"nubes/a": "it broke"})

    with pytest.raises(RelockError) as raised:
        relock(config(standalones={
            "s-a": local_nube("nubes/a"),
            "s-b": local_nube("nubes/b"),
        }), repo / "outer", "admin")

    assert "nubes/a" in str(raised.value)
    assert capsys.readouterr().out == f"Re-locked:\n  nubes/b in {repo.resolve()}\n"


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


def test_one_failed_vault_does_not_stop_the_others(monkeypatch, capsys):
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
    assert capsys.readouterr().out == "Re-locked:\n  d in second in [vault]\n"


def test_a_failed_vault_is_told_apart_by_its_status(monkeypatch):
    monkeypatch.setattr(subprocess, "run", FakeRun([1, 127, 126]))

    with pytest.raises(RelockError) as raised:
        relock(live_standalones("first", "second", "third"), HERE, "admin")

    # Split where an item starts, since one carries an indented line of its own.
    first, second, third = re.split(r"\n  (?=\S)", str(raised.value))[1:]
    # 1: the vault re-locked what it could, wrote those, and its log ends saying which.
    assert "at least one" in first and "relock-first.log" in first
    # 127: no service answered, so there is no log to point at, and the likely causes are
    # a qube that is no config vault or one still booting into its own configuration.
    assert "config vault" in second and "wait" in second and ".log" not in second
    # 126: dom0 refused, and the line it lacks is known exactly.
    assert "qixos.RelockConfigVault * admin vault allow" in third
    assert "/etc/qubes/policy.d/55-admin.policy" in third


def test_a_bad_dir_fails_the_relock_before_any_vault_is_called(monkeypatch):
    fake = FakeRun([0, 0])
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(ValidationError):
        relock(config(standalones={
            "s-first": nube(f"git+ssh://vault.qube/first?{LIVE}&dir=d"),
            "s-second": nube(f"git+ssh://vault.qube/second?{LIVE}&dir=../d"),
        }), HERE, "admin")

    assert fake.calls == []
