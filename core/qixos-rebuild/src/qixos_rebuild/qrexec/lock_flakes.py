"""qixos.LockFlakes: re-locking a flake in a disposable, and taking the lock back.

`nix flake update` fetches every input a flake names, with whatever credentials the
machine running it holds, and parses everything it fetches: the flake.nix of every input
in the graph, git packs, tarballs. It evaluates no code, since nix refuses computed
inputs, so what a malicious input reaches is the parser and the fetchers. A memory bug in
any of those runs code as whoever ran the update, and the admin running it would mean the
Admin API. So nothing that holds anything runs it. It runs here, in a disposable started
for the one call: no secrets, a network, and destroyed afterwards, so a fetcher bug has
nothing to read and nowhere to persist.

What it can still do is lie, so the caller treats everything it says as untrusted:
read_lock and write_lock below.

One disposable per flake. A lock is then decided by nothing but the inputs of the flake
it locks, which whoever builds that flake fetches anyway. Grouping flakes into one
disposable, by cluster say, would let a fetcher bug reached from one flake's upstream
decide its neighbours' locks, and a cluster's template does not fetch everything its
AppVMs' flakes name either: their nixpkgs and qixCore follow the template's. The cost is a
disposable started, and nixpkgs fetched from scratch, per flake.

The protocol, caller to disposable on stdin:
1. One line of JSON, a LockRequest: the directory to re-lock, relative to the tree.
2. Until EOF, a tar of the tree.
And back on stdout either `-` and a newline when it could not lock it, or a line holding a
byte count and then that many bytes of flake.lock. nix's own output goes to stderr, which
qrexec carries back and the caller keeps as the log, since the disposable and anything it
wrote are gone when the call ends.
"""
import argparse
import contextlib
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Annotated, BinaryIO
from urllib.parse import quote

from pydantic import AfterValidator, BaseModel

SERVICE = "qixos.LockFlakes"

# The largest lock op's nubes have is under 100 KiB (the dev nube, with nixvim and its
# plugins). Anything near this is not a lock, and is refused before it is read into memory.
MAX_LOCK_BYTES = 4 * 1024 * 1024

# Per disposable. nix's output for one flake is a few lines per input, so this only bites
# on a disposable flooding stderr to fill the caller's disk.
LOG_CAP = 1024 * 1024

# Per disposable, after which the call is killed and the lock left as it was. A fetch that
# stalls, or a disposable that never answers, would otherwise hold the vault's service and
# the admin's update forever. Generous, since a cold disposable fetches every input from
# scratch, nixpkgs included.
LOCK_DEADLINE = 30 * 60

# How long the disposable waits for its own switch before locking anyway.
SWITCH_DEADLINE = 5 * 60
SWITCH_UNIT = "qixos-appvm-switch.service"


def _inside_the_tree(d: str) -> str:
    # The tree is the vault's worktree on one end and a temporary directory on the
    # other, and a dir is joined to either. Normalised, so "./a", "a/" and "a" are the
    # same dir and "" is the root.
    path = PurePosixPath(d)
    if path.is_absolute() or ".." in path.parts or "\n" in d or "\0" in d:
        raise ValueError(f"not a directory inside the tree: {d!r}")
    return str(path)


Dir = Annotated[str, AfterValidator(_inside_the_tree)]


class LockRequest(BaseModel):
    """What a caller asks one disposable for."""
    dir: Dir


class UpdateRequest(BaseModel):
    """What the admin asks a vault for: the dirs to re-lock, a disposable each."""
    dirs: list[Dir]


# The disposable's half.

def _wait_for_own_switch():
    # A disposable answers qrexec before its switch to the lock nube's configuration has
    # run, and the switch can restart the nix daemon or change /etc under a running nix.
    # Finished is `active` or `failed`, since the unit stays active once it has run. Not
    # forever: a lock taken during a switch may fail, but one never taken surely does.
    deadline = time.monotonic() + SWITCH_DEADLINE
    while time.monotonic() < deadline:
        state = subprocess.run(
            ["systemctl", "show", "-p", "ActiveState", "--value", SWITCH_UNIT],
            capture_output=True, text=True,
        ).stdout.strip()
        if state in ("active", "failed"):
            return
        time.sleep(1)


def lock_dir(root: Path, d: str, out: BinaryIO) -> bool:
    """Re-lock dir d of the tree at root, framing the lock onto out."""
    print(f"re-locking {d}", file=sys.stderr, flush=True)
    # path: rather than git+file:, so the tree needs no .git and this no git.
    #
    # stdout to fd 2, since this process's stdout is the protocol.
    result = subprocess.run(
        ["nix", "--extra-experimental-features", "nix-command flakes",
         "flake", "update", "--flake", f"path:{root}?dir={quote(d)}"],
        stdout=2,
    )
    lock = root / d / "flake.lock"
    if result.returncode == 0 and lock.is_file():
        data = lock.read_bytes()
        out.write(b"%d\n" % len(data) + data)
        out.flush()
        return True
    out.write(b"-\n")
    out.flush()
    return False


def keep_safe(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
    """tarfile's "data" filter, leaving out what it refuses instead of failing the tree.

    "data" refuses absolute paths, links leading out of the tree and device files, and
    drops ownership and modes nobody asked for. The tar is the caller's, which trusts this
    disposable less than itself, but a filter costs nothing. Left out rather than raised,
    because one `result -> /nix/store/...` that someone building in the vault forgot to
    ignore would otherwise fail every flake in the repo. A flake that needed it fails on
    its own.
    """
    try:
        return tarfile.data_filter(member, path)
    except tarfile.FilterError:
        return None


def serve():
    """qixos.LockFlakes, in the disposable."""
    request = LockRequest.model_validate_json(sys.stdin.buffer.readline())
    with tempfile.TemporaryDirectory() as root:
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
            tar.extractall(root, filter=keep_safe)
        _wait_for_own_switch()
        ok = lock_dir(Path(root), request.dir, sys.stdout.buffer)
    sys.exit(0 if ok else 1)


# The caller's half.

type FlakeState = tuple[bytes | None, bytes | None]


def _flake_files(d: str) -> tuple[str, str]:
    base = PurePosixPath(d)
    return str(base / "flake.nix"), str(base / "flake.lock")


def flake_state(into: Path, d: str) -> FlakeState:
    """A dir's flake.nix and flake.lock in the worktree now, None for one that is missing."""
    def read(name):
        try:
            return (into / name).read_bytes()
        except OSError:
            return None
    nix, lock = _flake_files(d)
    return read(nix), read(lock)


def flake_state_in_tar(tar: Path, d: str) -> FlakeState:
    """A dir's flake.nix and flake.lock as the tar has them: the tree a lock is made from."""
    wanted = dict.fromkeys(_flake_files(d))
    with tarfile.open(tar) as archive:
        for member in archive:
            # Normalised, so a tar made with `tar -C root .` matches git archive's names.
            name = str(PurePosixPath(member.name))
            if name in wanted and member.isfile():
                wanted[name] = archive.extractfile(member).read()
    nix, lock = wanted.values()
    return nix, lock


def read_lock(stream: BinaryIO) -> bytes | str:
    """The lock the disposable framed onto stream, or why there is none."""
    line = stream.readline(32)
    if line == b"-\n":
        return "the disposable could not lock it"
    try:
        size = int(line)
    except ValueError:
        return "the disposable's answer was not framed as a lock"
    if not 0 <= size <= MAX_LOCK_BYTES:
        return f"the disposable's answer was {size} bytes"
    data = stream.read(size)
    if len(data) != size:
        return "the disposable's answer was cut short"
    # Checked as JSON with a lock's shape, so garbage, or terminal escapes for whoever
    # reads the worktree, never become a lock every template fetching the live ref chokes
    # on. Strict JSON refuses raw control characters inside strings.
    try:
        lock = json.loads(data)
    except ValueError:
        return "the disposable's answer was not JSON"
    if not (isinstance(lock, dict) and isinstance(lock.get("nodes"), dict) and "version" in lock):
        return "the disposable's answer was not a flake lock"
    return data


def write_lock(into: Path, d: str, data: bytes, before: FlakeState) -> str | None:
    """Write data as d's flake.lock under into. None if written, else why not."""
    into = into.resolve()
    # Resolved, so a dir that is a symlink cannot lead the write out of the tree. A
    # pusher decides what is in a vault's worktree, symlinks included.
    #
    # ponytail: checked once, then written by path, so a pusher swapping a component of
    # d for a symlink in the microseconds between could still lead the write out. Only
    # while an update the admin started is writing, and only as a file named flake.lock.
    # Walking d with O_NOFOLLOW dir fds closes it if that ever looks reachable.
    target = (into / d).resolve()
    if not target.is_relative_to(into) or not target.is_dir():
        return "it is not a directory inside the tree"
    # The lock was made from the tree in the tar. A dir that differs from it now was
    # edited or pushed to since, or the snapshot behind the tar missed it, and writing
    # would replace the newer flake's lock with a lock of the older flake.
    if flake_state(into, d) != before:
        return "it changed in the worktree since the update began"

    # A fresh file renamed over the lock, so nothing reading the worktree meanwhile sees
    # half of one. Made in .git when there is one, so a live snapshot taken in between
    # cannot pick the temporary file up, and with O_EXCL, so a symlink a pusher left under
    # some name is not followed.
    lock = target / "flake.lock"
    try:
        mode = stat.S_IMODE(os.stat(lock).st_mode)
    except OSError:
        mode = 0o644
    git = into / ".git"
    try:
        fd, tmp = tempfile.mkstemp(dir=git if git.is_dir() else target, prefix="flake.lock.")
    except OSError as e:
        return f"could not write it: {e}"
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(data)
        os.replace(tmp, lock)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return f"could not write it: {e}"
    return None


def copy_capped(src: BinaryIO, dst: BinaryIO, cap: int):
    """Copy at most cap bytes of src to dst, then drain the rest.

    Drained rather than abandoned: a writer whose reader goes away is killed by SIGPIPE,
    and the writer here is the qrexec call carrying the lock.
    """
    written = 0
    while chunk := src.read1(65536):
        if written < cap:
            dst.write(chunk[:cap - written])
            dst.flush()
            written += len(chunk)
            if written >= cap:
                dst.write(b"\n[the rest of this disposable's output was dropped]\n")


def lock_in_disposable(tar: Path, d: str, into: Path, log: BinaryIO) -> str | None:
    """Re-lock d of the tree in tar in a disposable, writing the lock under into.

    None if it was written, else why not. Which disposable is dom0's choice: the call asks
    for `@dispvm` and the policy line redirects it to the lock nube.
    """
    before = flake_state_in_tar(tar, d)
    # -T, so what nix and the disposable print reaches the log as text and not as
    # terminal escapes for whoever reads it.
    proc = subprocess.Popen(
        ["qrexec-client-vm", "--filter-escape-chars-stderr", "@dispvm", f"{SERVICE}+"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout and proc.stderr

    def send():
        try:
            proc.stdin.write(LockRequest(dir=d).model_dump_json().encode() + b"\n")
            with open(tar, "rb") as f:
                while chunk := f.read(65536):
                    proc.stdin.write(chunk)
            proc.stdin.close()
        except BrokenPipeError:
            # The disposable stopped reading, which its answer, or the lack of one, says.
            pass

    def expire():
        log.write(f"gave up on the disposable after {LOCK_DEADLINE}s\n".encode())
        proc.kill()

    # Each stream on its own thread, so a disposable writing before it has read
    # everything cannot wedge the call on a full pipe.
    threads = [
        threading.Thread(target=send),
        threading.Thread(target=copy_capped, args=(proc.stderr, log, LOG_CAP)),
    ]
    timer = threading.Timer(LOCK_DEADLINE, expire)
    for t in [*threads, timer]:
        t.start()
    try:
        answer = read_lock(proc.stdout)
    finally:
        timer.cancel()
        # The answer is all it had to give. A disposable that keeps talking, or stays
        # quiet without exiting, is not waited on past a moment for its last log lines.
        proc.stdout.close()
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        for t in threads:
            t.join()
    if isinstance(answer, str):
        return answer
    return write_lock(into, d, answer, before)


def update_locks_main():
    """qixos-update-locks, which a config vault runs for qixos.UpdateConfigVault.

    Logs to stderr, which the caller points at its log, so its own failures before this
    starts land in the same place.
    """
    parser = argparse.ArgumentParser(
        prog="qixos-update-locks",
        description="Re-lock flakes of a tree, each in a disposable of its own, reading "
        "the dirs as an UpdateRequest on stdin.",
    )
    parser.add_argument("tar", type=Path, help="a tar of the tree")
    parser.add_argument("into", type=Path, help="the tree to write each lock into")
    args = parser.parse_args()

    request = UpdateRequest.model_validate_json(sys.stdin.buffer.read())
    log = sys.stderr.buffer
    failed = False
    for d in request.dirs:
        log.write(f"re-locking {d} in a disposable\n".encode())
        log.flush()
        reason = lock_in_disposable(args.tar, d, args.into, log)
        if reason is not None:
            log.write(f"not re-locked: {d}: {reason}\n".encode())
            failed = True
    sys.exit(1 if failed else 0)
