"""qixos.LockFlakes: re-locking a flake in a disposable, and taking the lock back.

`nix flake update` fetches and parses every input a flake names, with the credentials of
whatever runs it, so a parser or fetcher bug reached from any upstream runs code there. On
the admin that would be the Admin API. It runs in a disposable started for the one call,
which holds nothing and is destroyed afterwards, and its answer is untrusted:
read_flake_lock and write_flake_lock below. One disposable per flake, so a lock is decided
by nothing but that flake's own inputs.

The protocol, caller to disposable on stdin: one line of JSON, a LockRequest, then until
EOF a tar of the tree. Back: exit status 0 with the new flake.lock as the whole of stdout,
or any other status when it could not lock the flake. nix's output goes to stderr, which
the caller keeps as the log.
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

# Far above any real lock, and refused before it is read into memory.
MAX_LOCK_BYTES = 4 * 1024 * 1024

# Per disposable, so one flooding stderr cannot fill the caller's disk.
LOG_CAP = 1024 * 1024

# Per disposable, after which the call is killed, so a stalled fetch cannot hold the vault
# and the admin's update forever.
LOCK_DEADLINE = 30 * 60

# How long the disposable waits for its own switch before locking anyway.
SWITCH_DEADLINE = 5 * 60
SWITCH_UNIT = "qixos-appvm-switch.service"


def _inside_the_tree(flake_dir: str) -> str:
    # Joined to the caller's tree and to the disposable's, so it must stay inside both.
    # Normalised, so "./a", "a/" and "a" are one dir and "" is the root.
    path = PurePosixPath(flake_dir)
    if path.is_absolute() or ".." in path.parts or "\n" in flake_dir or "\0" in flake_dir:
        raise ValueError(f"not a directory inside the tree: {flake_dir!r}")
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
    # A disposable answers before its own switch has run, and the switch can restart the
    # nix daemon under a running nix. Finished is `active` or `failed`.
    deadline = time.monotonic() + SWITCH_DEADLINE
    while time.monotonic() < deadline:
        state = subprocess.run(
            ["systemctl", "show", "-p", "ActiveState", "--value", SWITCH_UNIT],
            capture_output=True, text=True,
        ).stdout.strip()
        if state in ("active", "failed"):
            return
        time.sleep(1)


def lock_dir(root: Path, flake_dir: str, out: BinaryIO) -> bool:
    """Re-lock flake_dir of the tree at root, writing the lock to out. True if it did."""
    print(f"re-locking {flake_dir}", file=sys.stderr, flush=True)
    # path:, so the tree needs no .git. stdout to fd 2, since this process's stdout is the
    # protocol.
    result = subprocess.run(
        ["nix", "--extra-experimental-features", "nix-command flakes",
         "flake", "update", "--flake", f"path:{root}?dir={quote(flake_dir)}"],
        stdout=2,
    )
    lock = root / flake_dir / "flake.lock"
    if result.returncode != 0 or not lock.is_file():
        return False
    out.write(lock.read_bytes())
    out.flush()
    return True


def keep_safe(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
    """tarfile's "data" filter, leaving out a member it refuses instead of failing the tree.

    One stray `result -> /nix/store/...` would otherwise fail every flake in the repo. A
    flake that needed it fails on its own.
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


def _flake_files(flake_dir: str) -> tuple[str, str]:
    base = PurePosixPath(flake_dir)
    return str(base / "flake.nix"), str(base / "flake.lock")


def flake_state(into: Path, flake_dir: str) -> FlakeState:
    """A dir's flake.nix and flake.lock in the worktree now, None for one that is missing."""
    def read(name):
        try:
            return (into / name).read_bytes()
        except OSError:
            return None
    nix, lock = _flake_files(flake_dir)
    return read(nix), read(lock)


def flake_state_in_tar(tar: Path, flake_dir: str) -> FlakeState:
    """A dir's flake.nix and flake.lock as the tar has them: the tree a lock is made from."""
    wanted = dict.fromkeys(_flake_files(flake_dir))
    with tarfile.open(tar) as archive:
        for member in archive:
            # Normalised, so a tar made with `tar -C root .` matches git archive's names.
            name = str(PurePosixPath(member.name))
            if name in wanted and member.isfile():
                wanted[name] = archive.extractfile(member).read()
    nix, lock = wanted.values()
    return nix, lock


def read_flake_lock(stream: BinaryIO) -> bytes | str:
    """The lock the disposable sent on stream, or why it is not one."""
    # One byte past the cap, so an answer too large to be a lock is told apart from one at
    # the cap without being read into memory whole.
    data = stream.read(MAX_LOCK_BYTES + 1)
    if len(data) > MAX_LOCK_BYTES:
        return f"the disposable's answer was over {MAX_LOCK_BYTES} bytes"
    # JSON shaped like a lock, so neither garbage nor terminal escapes land in the worktree
    # as a lock every template fetching the live ref then chokes on.
    try:
        lock = json.loads(data)
    except ValueError:
        return "the disposable's answer was not JSON"
    if not (isinstance(lock, dict) and isinstance(lock.get("nodes"), dict) and "version" in lock):
        return "the disposable's answer was not a flake lock"
    return data


def write_flake_lock(into: Path, flake_dir: str, data: bytes, before: FlakeState) -> str | None:
    """Write data as flake_dir's flake.lock under into. None if written, else why not."""
    into = into.resolve()
    # into comes from the vault and flake_dir from the admin, so neither is a pusher's. What
    # under them is on disk is, symlinks included, so the dir is resolved and has to stay
    # inside into.
    # ponytail: checked once, then written by path, so a symlink a pusher swaps in between
    # still could lead out. Walking flake_dir with O_NOFOLLOW dir fds closes that if it
    # ever looks reachable.
    target = (into / flake_dir).resolve()
    if not target.is_relative_to(into) or not target.is_dir():
        return "it is not a directory inside the tree"
    # Changed since the tree was archived, by an edit or a push, so the lock is of a flake
    # that is no longer there and would overwrite the change.
    if flake_state(into, flake_dir) != before:
        return "it changed in the worktree since the update began"

    # Renamed over the lock, so no reader sees half of one. Made in .git, where a live
    # snapshot cannot pick it up, and with O_EXCL, so no symlink is followed.
    lock = target / "flake.lock"
    # The old lock's permissions carry over to the new one, and a lock that did not exist
    # yet gets the 0644 nix would give it.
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

    Drained, since a writer whose reader goes away is killed by SIGPIPE, and the writer
    here is the qrexec call carrying the lock.
    """
    written = 0
    while chunk := src.read1(65536):
        if written < cap:
            dst.write(chunk[:cap - written])
            dst.flush()
            written += len(chunk)
            if written >= cap:
                dst.write(b"\n[the rest of this disposable's output was dropped]\n")


def lock_in_disposable(tar: Path, flake_dir: str, into: Path, log: BinaryIO) -> str | None:
    """Re-lock flake_dir of the tree in tar in a disposable, writing the lock under into.

    None if it was written, else why not. Which disposable is dom0's choice: the call asks
    for `@dispvm` and the policy line redirects it to the lock nube.
    """
    before = flake_state_in_tar(tar, flake_dir)
    # Escapes filtered, so the log is text for whoever reads it.
    proc = subprocess.Popen(
        ["qrexec-client-vm", "--filter-escape-chars-stderr", "@dispvm", f"{SERVICE}+"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout and proc.stderr

    def send():
        try:
            proc.stdin.write(LockRequest(dir=flake_dir).model_dump_json().encode() + b"\n")
            with open(tar, "rb") as f:
                while chunk := f.read(65536):
                    proc.stdin.write(chunk)
            proc.stdin.close()
        except BrokenPipeError:
            pass

    def expire():
        log.write(f"gave up on the disposable after {LOCK_DEADLINE}s\n".encode())
        proc.kill()

    # A thread per stream, so a disposable cannot wedge the call on a full pipe.
    threads = [
        threading.Thread(target=send),
        threading.Thread(target=copy_capped, args=(proc.stderr, log, LOG_CAP)),
    ]
    timer = threading.Timer(LOCK_DEADLINE, expire)
    for t in [*threads, timer]:
        t.start()
    try:
        answer = read_flake_lock(proc.stdout)
    finally:
        timer.cancel()
        # Waited on only a moment past its answer.
        proc.stdout.close()
        try:
            status = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            status = proc.wait()
        for t in threads:
            t.join()
    # The status first: a disposable that failed sends nothing, which is no lock either,
    # and the status is the reason.
    if status != 0:
        return f"the disposable could not lock it, exit status {status}"
    if isinstance(answer, str):
        return answer
    return write_flake_lock(into, flake_dir, answer, before)


def update_locks_main():
    """qixos-update-locks: a program, not a qrexec service.

    A config vault's qixos.UpdateConfigVault script runs it with the tar of its live
    snapshot and its worktree as arguments, and passes on the admin's UpdateRequest as
    stdin. Logs to stderr, which that script points at its log.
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
    for flake_dir in request.dirs:
        log.write(f"re-locking {flake_dir} in a disposable\n".encode())
        log.flush()
        reason = lock_in_disposable(args.tar, flake_dir, args.into, log)
        if reason is not None:
            log.write(f"not re-locked: {flake_dir}: {reason}\n".encode())
            failed = True
    sys.exit(1 if failed else 0)
