"""qixos-rebuild relock: re-lock the flakes built from a working tree qixos can reach.

That is a localFlake, whose tree is on the admin, and a nube built from a config vault's
refs/qixos/live, which is the vault's worktree as it is. Every other nube is listed with
the reason and left alone. Only each flake's own flake.lock moves: a flake it reaches by a
relative path input keeps its pins.

An inline family has no flake.nix on the admin. Its lock is kept in families/ next to the
realm config's flake.nix, as families/<name>.lock, and pins the family's url inputs only. Nothing comes back from the
template.

The admin never fetches or evaluates an inner config. A localFlake's tree it sends to
disposables itself (lock_flakes.py) and writes the locks into its checkout. A vault it
asks over qixos.RelockConfigVault to do the same with the dirs of one repo, and hears
only its exit status, the rule qixos.Switch follows.
"""
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO, NamedTuple

from .config import LocalFlake, QixosConfig, VmConfigMixin, live_vault_flake
from .errors import LocalFlakeError, RelockError
from .qrexec.lock_flakes import VERSION_TOO_NEW, RelockRequest, lock_in_disposable, relock_tree
from .qrexec.protocol import InlineInput
from .qrexec.qixos_switch import inline_input_lines
from .switch import FAMILY_LOCK, local_flake_path_and_root, tar

__all__ = ["RelockError", "plan", "relock"]

SERVICE = "qixos.RelockConfigVault"

# Where a vault keeps the log of its last relock of a repo. qixos-community's
# blueprints/config-vault writes it here, and the admin only says where it is.
RELOCK_LOG = "~/.local/state/qixos/relock-{repo}.log"

log = logging.getLogger("qixos.relock")

type VaultName = str
type RepoName = str
type FlakeDir = str
type NubeName = str
type Reason = str
# Per vault repo, the flake dirs to re-lock in it.
type Jobs = dict[tuple[VaultName, RepoName], list[FlakeDir]]
# Per tree on the admin that localFlakes are shipped from, the flake dirs in it.
type LocalJobs = dict[Path, list[FlakeDir]]
# The nubes left alone, each with why.
type Skipped = list[tuple[NubeName, Reason]]
# Per inline family or standalone, the inputs its lock on the admin pins.
type FamilyLocks = dict[NubeName, dict[str, InlineInput]]


class Plan(NamedTuple):
    vaults: Jobs
    local: LocalJobs
    skipped: Skipped
    families: FamilyLocks


def family_lock_flake(inputs: dict[str, InlineInput]) -> str:
    """Return the flake an inline family's lock on the admin is made from. It declares
    `inputs` the way the family's flake on the template does, so the template takes each
    of them from the lock without fetching."""
    lines = [line for name in inputs for line in inline_input_lines(inputs, name)]
    return "{\n  inputs = {\n    " + "\n    ".join(lines) + "\n  };\n  outputs = _: { };\n}\n"


def _relock_family(name: NubeName, inputs: dict[str, InlineInput], update: list[str] | None, qixos_config_dir: Path, disposable_log: BinaryIO | None) -> Reason | None:
    """Lock an inline family's url inputs in a disposable and write the lock beside the
    realm config. With `update`, only those inputs move. Returns None, or why no lock was
    written."""
    lock = qixos_config_dir / FAMILY_LOCK.format(name=name)
    with tempfile.TemporaryDirectory() as tree:
        root = Path(tree)
        (root / "flake.nix").write_text(family_lock_flake(inputs))
        # Only when single inputs move. The lock as it is holds the pins of the others.
        if update and lock.is_file():
            shutil.copyfile(lock, root / "flake.lock")
        archive = tar(root)
        try:
            reason = lock_in_disposable(archive, ".", root, disposable_log, update)
        finally:
            os.unlink(archive)
        if reason is not None:
            return reason
        # A family written in flake.nix itself has no families/ yet.
        lock.parent.mkdir(parents=True, exist_ok=True)
        # Renamed into place, so a switch never ships half a lock.
        new = lock.with_name(f".{lock.name}.new")
        shutil.copyfile(root / "flake.lock", new)
        os.replace(new, lock)
    return None


def _vault_flake(nube: VmConfigMixin) -> tuple[VaultName, RepoName, FlakeDir] | Reason:
    """(vault, repo, dir) for a nube built from a vault's live ref, or why it is not."""
    assert nube.remote_flake is not None
    return live_vault_flake(nube.remote_flake.url)


def _add(dirs: list[FlakeDir], flake_dir: FlakeDir):
    if flake_dir not in dirs:
        dirs.append(flake_dir)


def plan(config: QixosConfig, qixos_config_dir: Path) -> Plan:
    """The dirs to re-lock, per vault repo and per local tree, and the nubes left alone.

    qixos_config_dir is the realm config's directory, which relative localFlake paths
    resolve against, as they do for the switch.
    """
    nubes = [
        nube
        for name, family in config.nube_families.items()
        for nube in [(name, family.template), *family.app_vms.items()]
    ] + list(config.standalone_nubes.items())

    result = Plan({}, {}, [], {})
    # An inline family has no flake of its own to re-lock. One of its inputs can still be
    # a flake that is edited in place and has its own flake.lock. That is a directory input
    # or an input on a vault's live ref, and those are planned here. Its other inputs are
    # urls, which the family's own lock holds.
    inline = [(name, family) for name, family in config.nube_families.items() if family.template.inline]
    inline += [(name, standalone) for name, standalone in config.standalone_nubes.items() if standalone.inline]
    for owner_name, owner in inline:
        # The disposable that makes the lock has neither the admin's directories nor a
        # vault's worktree, and the template reads both again on every switch anyway.
        pinned = {
            input_name: InlineInput(url=given.url, flake=given.flake)
            for input_name, given in owner.inputs.items()
            if given.url is not None and isinstance(live_vault_flake(given.url), str)
        }
        if pinned:
            result.families[owner_name] = pinned
        for given in owner.inputs.values():
            if not given.flake:
                continue
            if given.path is not None:
                directory = (qixos_config_dir / given.path).resolve()
                flake_path, root = local_flake_path_and_root(LocalFlake(path=directory, output=""), qixos_config_dir)
                _add(result.local.setdefault(root, []), str(PurePosixPath(flake_path)))
            elif not isinstance(found := live_vault_flake(given.url), str):
                vault, repo, flake_dir = found
                _add(result.vaults.setdefault((vault, repo), []), flake_dir)

    for name, nube in nubes:
        # Without a config there is no flake either.
        if nube.inline or not nube.configured:
            continue
        if nube.local_flake is not None:
            # The tree the switch ships, so the lock is made from and written into what
            # the template builds.
            flake_path, root = local_flake_path_and_root(nube.local_flake, qixos_config_dir)
            _add(result.local.setdefault(root, []), str(PurePosixPath(flake_path)))
            continue
        found = _vault_flake(nube)
        if isinstance(found, str):
            result.skipped.append((name, found))
            continue
        vault, repo, flake_dir = found
        _add(result.vaults.setdefault((vault, repo), []), flake_dir)
    return result


def relock(config: QixosConfig, qixos_config_dir: Path, admin: str, inputs: list[str] | None = None, print_from_disposable: bool = False):
    # A disposable fetched from the network, and what it prints cannot be checked the way
    # its lock can, so this admin does not read it unless asked to.
    disposable_log = sys.stderr.buffer if print_from_disposable else None
    hint = "" if print_from_disposable else ". To see what the disposable printed, relock with --print-from-disposable"
    jobs, local_jobs, skipped, families = plan(config, qixos_config_dir)
    if inputs:
        # The names are inputs of inline families, so only the locks of the families that
        # have them move. A flake's own lock has other inputs under whatever names it chose.
        jobs, local_jobs, skipped = {}, {}, []
        unknown = [name for name in inputs if not any(name in pinned for pinned in families.values())]
        if unknown:
            raise RelockError(f"no inline family's lock pins an input called {' or '.join(unknown)}. "
                              "--input takes a url input of a family configured inline, by the name its `inputs` give it")
        families = {name: pinned for name, pinned in families.items() if any(i in pinned for i in inputs)}
    # Built before any lock is changed, since building one is what validates its dirs
    # (RelockRequest refuses one outside the tree), so a bad dir changes nothing. The
    # local ones are never sent, only built for that.
    requests = {vault_and_repo: RelockRequest(dirs=flake_dirs) for vault_and_repo, flake_dirs in jobs.items()}
    local_requests = {root: RelockRequest(dirs=flake_dirs) for root, flake_dirs in local_jobs.items()}

    if families and not (qixos_config_dir / "flake.nix").is_file():
        raise RelockError(f"an inline family's lock is kept in families/ next to the realm config's flake.nix, so the realm config has to be a directory on this admin, and {qixos_config_dir} has no flake.nix")

    relocked, failed = [], []
    for name, pinned in families.items():
        lock = FAMILY_LOCK.format(name=name)
        log.info("re-locking %s in a disposable", lock)
        reason = _relock_family(name, pinned, [i for i in inputs if i in pinned] if inputs else None, qixos_config_dir, disposable_log)
        if reason is None:
            relocked.append(lock)
        else:
            failed.append(f"{lock}: {reason}{hint}")

    for root, request in local_requests.items():
        log.info("re-locking %s, a disposable per flake", root)
        # Reported and passed over like a failed vault, since other trees may already be
        # re-locked and the rest can still be.
        try:
            archive = tar(root)
        except LocalFlakeError as e:
            failed.append(str(e))
            continue
        try:
            not_relocked = relock_tree(archive, request.dirs, root, sys.stderr.buffer, disposable_log)
        finally:
            os.unlink(archive)
        for flake_dir in request.dirs:
            if flake_dir in not_relocked:
                failed.append(f"{flake_dir} in {root}: {not_relocked[flake_dir]}{hint}")
            else:
                relocked.append(f"{flake_dir} in {root}")

    for (vault, repo), request in requests.items():
        log_path = RELOCK_LOG.format(repo=repo)
        # Single quotes, so ~ is the vault's home rather than the admin's.
        read_log = f"qvm-run -p {vault} 'cat {log_path}'"
        log.info("re-locking %s in [%s], a disposable per flake", repo, vault)
        log.info("Find the log on [%s] at %s", vault, log_path)
        result = subprocess.run(
            ["qrexec-client-vm", vault, f"{SERVICE}+{repo}"],
            input=request.model_dump_json().encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode == 126:
            failed.append(f"{repo} in [{vault}]: dom0 refused the call (exit status 126). "
                          f"Either there is no qube by that name, or dom0 needs this line, in "
                          f"/etc/qubes/policy.d/55-{admin}.policy:\n"
                          f"      {SERVICE} * {admin} {vault} allow")
        elif result.returncode == 127:
            failed.append(f"{repo} in [{vault}] has no {SERVICE} it can run (exit status "
                          f"127). It must be a config vault, and one that was halted serves "
                          f"it only once it has switched to its own configuration: start it, "
                          f"wait 5 seconds, and relock again")
        elif result.returncode == 1:
            failed.append(f"{repo} in [{vault}] exited 1: at least one flake was not "
                          f"re-locked, and any that were are written into its worktree. To "
                          f"see which: {read_log}")
        elif result.returncode == VERSION_TOO_NEW:
            failed.append(f"{repo} in [{vault}]: the vault speaks an older relock protocol "
                          "than this admin")
        elif result.returncode != 0:
            failed.append(f"{repo} in [{vault}] exited {result.returncode}. Its log: {read_log}")
        else:
            log.info("[%s] re-locked %s", vault, repo)
            # A vault exits 0 only once every dir it was asked for is re-locked.
            relocked += [f"{flake_dir} in {repo} in [{vault}]" for flake_dir in request.dirs]

    if relocked:
        print("Re-locked:")
        for name in relocked:
            print(f"  {name}")

    if skipped:
        print("Not re-locked:")
        for name, reason in skipped:
            print(f"  {name}: {reason}")

    if failed:
        raise RelockError("Failed to re-lock:\n  " + "\n  ".join(failed))
