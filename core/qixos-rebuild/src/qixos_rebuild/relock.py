"""qixos-rebuild relock: re-lock the flakes built from a working tree qixos can reach.

That is a localFlake, whose tree is on the admin, and a nube built from a config vault's
refs/qixos/live, which is the vault's worktree as it is. Every other nube is listed with
the reason and left alone. Only each flake's own flake.lock moves: a flake it reaches by a
relative path input keeps its pins.

The admin never fetches or evaluates an inner config. A localFlake's tree it sends to
disposables itself (lock_flakes.py) and writes the locks into its checkout. A vault it
asks over qixos.RelockConfigVault to do the same with the dirs of one repo, and hears
only its exit status, the rule qixos.Switch follows.
"""
import logging
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from .config import LocalFlake, QixosConfig, VmConfigMixin, live_vault_flake
from .errors import LocalFlakeError, RelockError
from .qrexec.lock_flakes import PROTOCOL_VERSION, VERSION_TOO_NEW, RelockRequest, relock_tree
from .switch import local_flake_path_and_root, tar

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


class Plan(NamedTuple):
    vaults: Jobs
    local: LocalJobs
    skipped: Skipped


def _vault_flake(nube: VmConfigMixin) -> tuple[VaultName, RepoName, FlakeDir] | Reason:
    """(vault, repo, dir) for a nube built from a vault's live ref, or why it is not."""
    assert nube.remote_flake is not None
    return live_vault_flake(nube.remote_flake.url)


def _add(dirs: list[FlakeDir], flake_dir: FlakeDir):
    if flake_dir not in dirs:
        dirs.append(flake_dir)


def plan(config: QixosConfig, qixos_config_dir: Path) -> Plan:
    """The dirs to re-lock, per vault repo and per local tree, and the nubes left alone.

    qixos_config_dir is the outer config's directory, which relative localFlake paths
    resolve against, as they do for the switch.
    """
    nubes = [
        nube
        for name, cluster in config.nube_clusters.items()
        for nube in [(name, cluster.template), *cluster.app_vms.items()]
    ] + list(config.standalone_nubes.items())

    result = Plan({}, {}, [])
    # An inline cluster has no flake of its own to re-lock. One of its inputs can still be
    # a flake that is edited in place and has its own flake.lock. That is a directory input
    # or an input on a vault's live ref, and those are planned here. Its other inputs are
    # urls, which the template's lock holds.
    inline = [cluster for cluster in config.nube_clusters.values() if cluster.template.inline]
    inline += [standalone for standalone in config.standalone_nubes.values() if standalone.inline]
    for owner in inline:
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
        if nube.inline:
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


def relock(config: QixosConfig, qixos_config_dir: Path, admin: str):
    jobs, local_jobs, skipped = plan(config, qixos_config_dir)
    # Built before any lock is changed, since building one is what validates its dirs
    # (RelockRequest refuses one outside the tree), so a bad dir changes nothing. The
    # local ones are never sent, only built for that, so they need no version.
    requests = {key: RelockRequest(version=PROTOCOL_VERSION, dirs=dirs) for key, dirs in jobs.items()}
    local_requests = {root: RelockRequest(dirs=dirs) for root, dirs in local_jobs.items()}

    relocked, failed = [], []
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
            not_relocked = relock_tree(archive, request.dirs, root, sys.stderr.buffer)
        finally:
            os.unlink(archive)
        for flake_dir in request.dirs:
            if flake_dir in not_relocked:
                failed.append(f"{flake_dir} in {root}: {not_relocked[flake_dir]}")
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
                          f"than {PROTOCOL_VERSION}")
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
