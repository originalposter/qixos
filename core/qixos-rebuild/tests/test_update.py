"""qixos-rebuild update re-locks only what a config vault serves from its working tree.

A nube built from a vault's refs/qixos/live builds whatever is on disk there, so a lock
written into the vault's worktree is what its next switch uses. Anything else would not
see that lock: a branch, a tag or a rev in a vault, a forge, a localFlake. Those are listed
with the reason and left alone.

The admin learns nothing from a vault but its exit status, the rule qixos.Switch follows
too. What a vault writes came from a disposable that fetched from the internet, and the
admin holds the Admin API.
"""
import json
import subprocess

import pytest
from pydantic import ValidationError

from qixos_rebuild.config import QixosConfig
from qixos_rebuild.update import UpdateError, plan, update

LIVE = "ref=refs/qixos/live"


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
    jobs, skipped = plan(config(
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
    ))

    assert jobs == {("vault", "nubes"): ["t", "x", "z"]}
    assert [name for name, _ in skipped] == ["b-template"]


def test_the_repo_is_named_the_way_the_git_client_names_it():
    # qubes-git-client asks the vault for basename(path, ".git"), so a lock has to be
    # written into the repo a fetch of the same url reads.
    jobs, _ = plan(config(standalones={
        "s": nube(f"git+ssh://vault.qube/nubes.git?{LIVE}&dir=a/b"),
        "r": nube(f"git+ssh://vault.qube/other?{LIVE}"),
    }))

    assert jobs == {("vault", "nubes"): ["a/b"], ("vault", "other"): ["."]}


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
    jobs, skipped = plan(config(standalones={"s": nube(url)}))

    assert jobs == {}
    assert [name for name, _ in skipped] == ["s"]


def test_a_local_flake_is_listed_and_left_alone():
    jobs, skipped = plan(config(standalones={"s": local_nube("nubes/s")}))

    assert jobs == {}
    assert [name for name, _ in skipped] == ["s"]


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

    update(live_standalones("nubes"))

    [(args, kwargs)] = fake.calls
    assert args == ["qrexec-client-vm", "vault", "qixos.UpdateConfigVault+nubes"]
    assert json.loads(kwargs["input"]) == {"dirs": ["d"]}
    for stream in ("stdout", "stderr"):
        assert kwargs.get(stream) is subprocess.DEVNULL, (
            f"the vault's {stream} is inherited, so what a disposable fetched can reach "
            "the admin's terminal"
        )


def test_one_failed_vault_does_not_stop_the_others(monkeypatch):
    fake = FakeRun([1, 0])
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(UpdateError) as raised:
        update(live_standalones("first", "second"))

    assert [args[2] for args, _ in fake.calls] == [
        "qixos.UpdateConfigVault+first",
        "qixos.UpdateConfigVault+second",
    ]
    # The vault's own log is the only account of what failed, so the error says where.
    assert "vault" in str(raised.value)
    assert "update-first.log" in str(raised.value)


def test_a_bad_dir_fails_the_update_before_any_vault_is_called(monkeypatch):
    fake = FakeRun([0, 0])
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(ValidationError):
        update(config(standalones={
            "s-first": nube(f"git+ssh://vault.qube/first?{LIVE}&dir=d"),
            "s-second": nube(f"git+ssh://vault.qube/second?{LIVE}&dir=../d"),
        }))

    assert fake.calls == []
