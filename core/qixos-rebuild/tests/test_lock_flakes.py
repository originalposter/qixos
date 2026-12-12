"""What the lock disposable hands back is untrusted, and the caller treats it so.

The disposable fetches every input of the flake it is given from the internet, so a
fetcher bug reached from one upstream can make it say anything. It is asked for one
flake.lock and that is all it gets to be: JSON shaped like a lock, no larger than a lock
has a reason to be, landing at <dir>/flake.lock for the dir the caller chose, never
through a symlink out of the tree, and not over a flake that changed since the tree it was
made from, as checked just before the write.
"""
import io
import json
import subprocess
import sys
import tarfile
import types

import pytest
from pydantic import ValidationError

from qixos_rebuild.qrexec import lock_flakes
from qixos_rebuild.qrexec.lock_flakes import (
    LockRequest, RelockRequest, copy_capped, flake_state_in_tar, lock_dir,
    lock_in_disposable, read_flake_lock, write_flake_lock,
)

LOCK = json.dumps({"nodes": {"root": {}}, "root": "root", "version": 7}).encode()


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    (root / ".git").mkdir(parents=True)
    for d in ("a", "b/c"):
        (root / d).mkdir(parents=True)
        (root / d / "flake.nix").write_text("{}\n")
        (root / d / "flake.lock").write_text("old\n")
    return root


@pytest.fixture
def tar(tree, tmp_path):
    path = tmp_path / "tree.tar"
    with tarfile.open(path, "w") as archive:
        archive.add(tree, arcname=".")
    return path


class Kept(io.BytesIO):
    """stdin, keeping what was written after the caller closes it."""
    def close(self):
        self.kept = self.getvalue()
        super().close()


class FakeDisposable:
    def __init__(self, answer, status):
        self.stdin = Kept()
        self.stdout = io.BytesIO(answer)
        self.stderr = io.BytesIO(b"nix says hello\n")
        self.status = status
        self.args = None

    def __call__(self, args, **kwargs):
        self.args, self.kwargs = args, kwargs
        return self

    def wait(self, timeout=None):
        return self.status

    def kill(self):
        pass


@pytest.fixture
def disposable(monkeypatch):
    def install(answer, status=0):
        fake = FakeDisposable(answer, status)
        monkeypatch.setattr(subprocess, "Popen", fake)
        return fake
    return install


def test_the_lock_lands_in_the_dir_it_was_asked_for(tree, tar, disposable):
    fake = disposable(LOCK)
    log = io.BytesIO()

    reason = lock_in_disposable(tar, "b/c", tree, log)

    assert reason is None
    assert (tree / "b/c/flake.lock").read_bytes() == LOCK
    assert (tree / "a/flake.lock").read_text() == "old\n"
    # Which disposable is dom0's to say, and what it prints reaches the log as text.
    assert fake.args[-2:] == ["@dispvm", "qixos.LockFlakes+"]
    assert "--filter-escape-chars-stderr" in fake.args
    assert json.loads(fake.stdin.kept.split(b"\n", 1)[0]) == {"version": 0, "dir": "b/c"}
    assert b"nix says hello" in log.getvalue()


def test_what_a_disposable_prints_is_not_read_when_no_log_is_given(tree, tar, disposable):
    # The admin's default. The disposable fetched from the network, and what it prints
    # cannot be checked the way its lock can.
    fake = disposable(LOCK)

    assert lock_in_disposable(tar, "b/c", tree, None) is None

    assert fake.kwargs["stderr"] == subprocess.DEVNULL
    assert (tree / "b/c/flake.lock").read_bytes() == LOCK


def test_a_dir_changed_since_the_tar_keeps_its_change(tree, tar, disposable):
    # Someone edited in the vault, or a push landed, after the tree was archived. The
    # lock is of the flake as it was, and writing it would lose the change.
    disposable(LOCK)
    (tree / "a/flake.lock").write_text("pushed meanwhile\n")

    reason = lock_in_disposable(tar, "a", tree, io.BytesIO())

    assert reason is not None
    assert (tree / "a/flake.lock").read_text() == "pushed meanwhile\n"


def test_a_disposable_that_failed_writes_nothing_whatever_it_sent(tree, tar, disposable):
    # The exit status is the disposable's yes or no, so a lock sent with a no is not one.
    disposable(LOCK, status=1)

    assert lock_in_disposable(tar, "a", tree, io.BytesIO()) is not None
    assert (tree / "a/flake.lock").read_text() == "old\n"


@pytest.mark.parametrize("answer", [
    b"",
    # A whole and valid lock, padded past the cap, so only the cap refuses it.
    LOCK + b" " * (lock_flakes.MAX_LOCK_BYTES + 1 - len(LOCK)),
    LOCK[:5],
    b"not json",
    b"\x1b]0;owned\x07",
    json.dumps({"nodes": "no"}).encode(),
])
def test_an_answer_that_is_not_a_lock_is_refused(answer):
    assert isinstance(read_flake_lock(io.BytesIO(answer)), str)


def test_a_dir_that_leads_out_of_the_tree_is_not_written(tmp_path):
    # A pusher controls the worktree's contents, symlinks included, and the vault writes
    # what a disposable says into it.
    outside = tmp_path / "outside"
    outside.mkdir()
    inside = tmp_path / "tree"
    inside.mkdir()
    (inside / "a").symlink_to(outside)

    assert write_flake_lock(inside, "a", LOCK, (None, None)) is not None
    assert not (outside / "flake.lock").exists()


@pytest.mark.parametrize("bad", ["/etc", "../x", "a/../../x", "a\nb"])
def test_dirs_stay_inside_the_tree(bad):
    with pytest.raises(ValidationError):
        LockRequest(dir=bad)
    with pytest.raises(ValidationError):
        RelockRequest(dirs=[bad])


@pytest.mark.parametrize("prefix", ["./", ""])
def test_the_tree_is_read_whichever_way_the_tar_names_it(tree, tmp_path, prefix):
    path = tmp_path / "tree.tar"
    with tarfile.open(path, "w") as archive:
        for d in ("a", "b/c"):
            for name in ("flake.nix", "flake.lock"):
                archive.add(tree / d / name, arcname=f"{prefix}{d}/{name}")

    assert flake_state_in_tar(path, "b/c") == (b"{}\n", b"old\n")
    assert flake_state_in_tar(path, "missing") == (None, None)


def test_the_log_is_capped_and_the_rest_drained():
    # A disposable that floods stderr fills the vault's disk otherwise. Draining rather
    # than stopping, since a writer whose reader went away is killed by SIGPIPE, and
    # that writer is the call carrying the lock.
    source = io.BytesIO(b"x" * 100)
    sink = io.BytesIO()

    copy_capped(source, sink, cap=10)

    assert sink.getvalue().startswith(b"x" * 10)
    assert len(sink.getvalue()) < 100
    assert source.read() == b""


@pytest.mark.parametrize("nix_succeeds, sent", [(True, b"locked"), (False, b"")])
def test_the_disposable_relocks_the_dir_and_sends_what_it_wrote(tmp_path, monkeypatch, nix_succeeds, sent):
    (tmp_path / "good").mkdir()
    commands = []

    def fake_nix(args, **kwargs):
        commands.append(args)
        if nix_succeeds:
            (tmp_path / "good/flake.lock").write_bytes(b"locked")
        return subprocess.CompletedProcess(args, 0 if nix_succeeds else 1)

    monkeypatch.setattr(subprocess, "run", fake_nix)
    out = io.BytesIO()

    assert lock_dir(tmp_path, "good", out) is nix_succeeds
    assert out.getvalue() == sent
    assert commands[0][-2:] == ["--flake", f"path:{tmp_path}?dir=good"]


def test_inputs_to_update_are_sent_as_version_1_and_named_to_nix(tree, tar, disposable, monkeypatch):
    """A request that names inputs is sent as version 1. A disposable that only knows
    version 0 would drop the names and move every input, so it has to refuse instead."""
    fake = disposable(LOCK)

    assert lock_in_disposable(tar, "a", tree, io.BytesIO(), ["nixpkgs"]) is None
    assert json.loads(fake.stdin.kept.split(b"\n", 1)[0]) == {"version": 1, "dir": "a", "inputs": ["nixpkgs"]}

    commands = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: commands.append(args) or subprocess.CompletedProcess(args, 1))
    lock_dir(tree, "a", io.BytesIO(), ["nixpkgs"])
    assert commands[0][commands[0].index("update") + 1] == "nixpkgs"


@pytest.mark.parametrize("entry, request_bytes, argv", [
    (lock_flakes.serve, b'{"version": 2, "dir": "a"}\n', ["qixos-lock-flakes"]),
    (lock_flakes.relock_tree_main, b'{"version": 2, "dirs": ["a"]}', ["qixos-relock-tree", "t.tar", "tree"]),
])
def test_a_request_newer_than_this_side_is_refused_before_anything_runs(monkeypatch, entry, request_bytes, argv):
    # A request from a newer caller is refused with a status of its own, which that caller
    # can fall back on, and none of it is acted on, since this side cannot know what it
    # means.
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(request_bytes)))
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ran nix"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("called a disposable"))

    with pytest.raises(SystemExit) as exited:
        entry()

    assert exited.value.code == lock_flakes.VERSION_TOO_NEW


@pytest.mark.parametrize("bad", ["--option", "-x", "a b", "", "a\nb"])
def test_an_input_to_update_is_a_name_and_never_an_option(bad):
    # A vault calls qixos.LockFlakes too, and what it sends becomes arguments of nix.
    with pytest.raises(ValidationError):
        LockRequest(dir="a", inputs=[bad])
