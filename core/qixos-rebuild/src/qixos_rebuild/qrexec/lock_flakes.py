"""qixos.LockFlakes: re-locking a flake in a disposable, and taking the lock back.

`nix flake update` fetches and parses every input a flake names, with the credentials of
whatever runs it, so a parser or fetcher bug reached from any upstream runs code there. On
the admin that would be the Admin API.

What `qixos-rebuild relock` relies on, and where each is held:

1. Only a disposable runs nix on an inner config: it holds nothing and is destroyed after
   the one call. The admin (for localFlakes) and the vault only pass trees and read
   flake.lock answers.
2. One flake per disposable, so a lock is decided by nothing but that flake's own inputs.
3. The admin hears only a vault's exit status (relock.py). A disposable's answer it reads
   itself, through 4 and 5.
4. A disposable's answer is data: under MAX_LOCK_BYTES and JSON shaped like a lock, or
   refused (read_flake_lock). What it prints cannot be checked like that, so the admin
   does not read it unless asked to. A vault keeps it as its log, escape-filtered and
   capped (lock_in_disposable).
5. A lock is written only as flake.lock in flake_dir under the worktree, through no
   symlink, since pushers decide the worktree's contents (write_flake_lock).
6. flake_dir is relative with no `..` (Dir), and a repo name reaches only a repo inside
   the vault's directory (qixos-community's blueprints/config-vault).

Not among them: write_flake_lock refuses a flake changed since the tree was archived, so a
push or an edit made during a relock is kept. It checks just before the rename, and a
change landing between the two is overwritten. That costs no trust, since the lock is a
disposable's either way.

The protocol, caller to disposable on stdin: one line of JSON, a LockRequest, then until
EOF a tar of the tree. Back: exit status 0 with the new flake.lock as the whole of stdout,
or any other status when it could not lock the flake. nix's output goes to stderr, which
the caller keeps as the log.

The lock nube can run an older core than the caller's, and a relock is how it catches
up, so a version mismatch must never stop a relock. Changes stay additive: a new request
field is optional, with today's behaviour as its default. Each request carries its
version, and a side refuses only a newer one, with VERSION_TOO_NEW, so a caller making a
breaking change later can fall back to an older version on that status.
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

from pydantic import AfterValidator, BaseModel, StringConstraints

SERVICE = "qixos.LockFlakes"

# The newest request this side understands. A caller sends the lowest version that carries
# what it asks for, so a lock nube on an older core still serves every request it can.
# Version 1 added LockRequest.inputs.
PROTOCOL_VERSION = 1
VERSION_TOO_NEW = 3

# Far above any real lock, and refused before it is read into memory.
MAX_LOCK_BYTES = 4 * 1024 * 1024

# Per disposable, so one flooding stderr cannot fill the caller's disk.
LOG_CAP = 1024 * 1024

# Per disposable, after which the call is killed, so a stalled fetch cannot hold the vault
# and the admin's relock forever.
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
    version: int = 0
    dir: Dir
    # The inputs to update, by name. Every other input keeps its pin. None updates them
    # all. They become arguments of nix in the disposable, and a vault sends requests too,
    # so each has to be a name and can never be an option.
    inputs: list[Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_'-]*$")]] | None = None


class RelockRequest(BaseModel):
    """What the admin asks a vault for: the dirs to re-lock, a disposable each."""
    version: int = 0
    dirs: list[Dir]


def _refuse_if_newer(version: int):
    if version > PROTOCOL_VERSION:
        print(f"a request of protocol version {version}, and this side speaks up to "
              f"{PROTOCOL_VERSION}", file=sys.stderr)
        sys.exit(VERSION_TOO_NEW)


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


def lock_dir(root: Path, flake_dir: str, out: BinaryIO, inputs: list[str] | None = None) -> bool:
    """Re-lock flake_dir of the tree at root, writing the lock to out. True if it did.
    With `inputs`, only those are updated."""
    print(f"re-locking {flake_dir}", file=sys.stderr, flush=True)
    # path:, so the tree needs no .git. stdout to fd 2, since this process's stdout is the
    # protocol. --refresh because the disposable's home, ~/.cache/nix with it, is a copy of
    # the lock nube's, and nix would take a fetch cached there over upstream.
    result = subprocess.run(
        ["nix", "--extra-experimental-features", "nix-command flakes",
         "flake", "update", *(inputs or []), "--refresh",
         "--flake", f"path:{root}?dir={quote(flake_dir)}"],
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
    _refuse_if_newer(request.version)
    with tempfile.TemporaryDirectory() as root:
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
            tar.extractall(root, filter=keep_safe)
        _wait_for_own_switch()
        ok = lock_dir(Path(root), request.dir, sys.stdout.buffer, request.inputs)
    sys.exit(0 if ok else 1)


# The caller's half.

type FlakeState = tuple[bytes | None, bytes | None]


def _flake_files(flake_dir: str) -> tuple[str, str]:
    base = PurePosixPath(flake_dir)
    return str(base / "flake.nix"), str(base / "flake.lock")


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


def _open_flake_dir(worktree: Path, flake_dir: str) -> int:
    """A descriptor for flake_dir under worktree, opened one directory at a time.

    O_NOFOLLOW on each, so a symlink anywhere along flake_dir is refused, and whatever is
    done next is done to this descriptor, not to a path that could change in between.
    """
    fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in PurePosixPath(flake_dir).parts:
            parent, fd = fd, os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(parent)
    except OSError:
        os.close(fd)
        raise
    return fd


def _read_at(dir_fd: int, name: str) -> bytes | None:
    try:
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd), "rb") as f:
            return f.read()
    except OSError:
        return None


def write_flake_lock(worktree: Path, flake_dir: str, data: bytes, before: FlakeState) -> str | None:
    """Write data as flake_dir's flake.lock under worktree. None if written, else why not.
    """
    # The two paths are trusted: worktree is the caller's (the vault's worktree, or the
    # admin's checkout for a localFlake) and flake_dir the admin's. The files and
    # directories in a vault's worktree are not, since a push writes them, so a pusher can
    # make any directory along flake_dir a symlink.
    try:
        dir_fd = _open_flake_dir(worktree, flake_dir)
    except OSError:
        return "it is not a directory inside the tree, reached without a symlink"
    try:
        # Changed since the tree was archived, by an edit or a push, so the lock is of a
        # flake that is no longer there and would overwrite the change.
        if (_read_at(dir_fd, "flake.nix"), _read_at(dir_fd, "flake.lock")) != before:
            return "it changed in the worktree since the relock began"

        # The old lock's permissions carry over to the new one, and a lock that did not
        # exist yet gets the 0644 nix would give it.
        try:
            old = os.stat("flake.lock", dir_fd=dir_fd, follow_symlinks=False)
            mode = stat.S_IMODE(old.st_mode) if stat.S_ISREG(old.st_mode) else 0o644
        except OSError:
            mode = 0o644

        # Renamed over the lock, so no reader sees half of one. Made in .git, where a live
        # snapshot cannot pick it up, and with O_EXCL, so no existing name is followed.
        try:
            tmp_dir = os.open(worktree / ".git", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            tmp_dir = os.dup(dir_fd)
        tmp = f"flake.lock.{os.urandom(8).hex()}"
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=tmp_dir), "wb") as f:
                os.fchmod(f.fileno(), mode)
                f.write(data)
            os.replace(tmp, "flake.lock", src_dir_fd=tmp_dir, dst_dir_fd=dir_fd)
        except OSError as e:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=tmp_dir)
            return f"could not write it: {e}"
        finally:
            os.close(tmp_dir)
    finally:
        os.close(dir_fd)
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


def lock_in_disposable(tar: Path, flake_dir: str, worktree: Path, log: BinaryIO | None, inputs: list[str] | None = None) -> str | None:
    """Re-lock flake_dir of the tree in tar in a disposable, writing the lock in worktree.

    None if it was written, else why not. Which disposable is dom0's choice: the call asks
    for `@dispvm` and the policy line redirects it to the lock nube. With `inputs`, only
    those inputs are updated. What the disposable prints goes to `log`, and is not read at
    all when that is None.
    """
    before = flake_state_in_tar(tar, flake_dir)
    # Escapes filtered, so the log is text for whoever reads it.
    proc = subprocess.Popen(
        ["qrexec-client-vm", "--filter-escape-chars-stderr", "@dispvm", f"{SERVICE}+"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL if log is None else subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout

    def send():
        try:
            # Version 1 only when inputs are named. A disposable that knows only version 0
            # would drop the names and update every input, so it has to refuse this one.
            request = LockRequest(version=1 if inputs else 0, dir=flake_dir, inputs=inputs or None)
            proc.stdin.write(request.model_dump_json(exclude_none=True).encode() + b"\n")
            with open(tar, "rb") as f:
                while chunk := f.read(65536):
                    proc.stdin.write(chunk)
            proc.stdin.close()
        except BrokenPipeError:
            pass

    expired = threading.Event()

    def expire():
        expired.set()
        proc.kill()

    # A thread per stream, so a disposable cannot wedge the call on a full pipe.
    threads = [threading.Thread(target=send)]
    if log is not None:
        threads.append(threading.Thread(target=copy_capped, args=(proc.stderr, log, LOG_CAP)))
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
    if expired.is_set():
        return f"gave up on the disposable after {LOCK_DEADLINE}s"
    if status == VERSION_TOO_NEW:
        return ("the lock nube runs a core from before `relock --input`, so it cannot update "
                "single inputs. Update the lock nube, or relock without --input")
    if status != 0:
        return f"the disposable could not lock it, exit status {status}"
    # read_flake_lock gives the lock as bytes, or as a str the reason there is none.
    if isinstance(answer, str):
        return answer
    return write_flake_lock(worktree, flake_dir, answer, before)


def relock_tree(tar: Path, dirs: list[str], worktree: Path, log: BinaryIO, disposable_log: BinaryIO | None) -> dict[str, str]:
    """Re-lock each dir of the tree in tar, a disposable each, writing the locks into
    worktree. Returns the dirs left as they were, each with why. `log` gets this side's
    own lines, and `disposable_log` what the disposables print, if it is not None."""
    failed = {}
    for flake_dir in dirs:
        log.write(f"re-locking {flake_dir} in a disposable\n".encode())
        log.flush()
        reason = lock_in_disposable(tar, flake_dir, worktree, disposable_log)
        if reason is not None:
            log.write(f"failed to re-lock {flake_dir}: {reason}\n".encode())
            log.flush()
            failed[flake_dir] = reason
    return failed


def relock_tree_main():
    """qixos-relock-tree: a program, not a qrexec service.

    A config vault's qixos.RelockConfigVault script runs it with the tar of its live
    snapshot and its worktree as arguments, and passes on the admin's RelockRequest as
    stdin. Logs to stderr, which that script points at its log.
    """
    parser = argparse.ArgumentParser(
        prog="qixos-relock-tree",
        description="Re-lock flakes of a tree, each in a disposable of its own, reading "
        "the dirs as a RelockRequest on stdin.",
    )
    parser.add_argument("tar", type=Path, help="a tar of the tree")
    parser.add_argument("worktree", type=Path, help="the tree to write each lock into")
    args = parser.parse_args()

    request = RelockRequest.model_validate_json(sys.stdin.buffer.read())
    _refuse_if_newer(request.version)
    failed = relock_tree(args.tar, request.dirs, args.worktree, sys.stderr.buffer, sys.stderr.buffer)
    # Last, where someone the admin sends to this log looks first.
    relocked = [d for d in request.dirs if d not in failed]
    summary = ""
    if relocked:
        summary += "Re-locked:\n" + "".join(f"  {d}\n" for d in relocked)
    if failed:
        summary += "Failed to re-lock:\n" + "".join(f"  {d}: {r}\n" for d, r in failed.items())
    sys.stderr.buffer.write(summary.encode())
    sys.exit(1 if failed else 0)
