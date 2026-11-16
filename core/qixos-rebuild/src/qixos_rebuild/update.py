"""qixos-rebuild update: re-lock the flakes config vaults serve from their working trees.

The admin never fetches or evaluates an inner config, and this keeps that so. What it
knows that nothing else does is the outer config, and so which flakes are in play. It
hands each vault the dirs of one repo to re-lock over qixos.UpdateConfigVault. The vault
holds the trees and has each flake re-locked in a disposable of its own over
qixos.LockFlakes (lock_flakes.py says why one each), writing the locks into its worktree.

Only a nube built from a vault's refs/qixos/live is re-locked. That ref is whatever is on
disk in the vault, so a lock written into the worktree is what the next switch builds.
A nube on a branch, a tag or a rev would never see it, and a nube anywhere else has its
lock kept by whoever maintains it. Those are listed with the reason and left alone, as is
a localFlake for now.

Only each flake's own flake.lock. A flake it reaches by a relative path input, as op's
nubes reach `users/op`, keeps the pins of its own lock.

The vault answers with its exit status and nothing else, the same rule qixos.Switch
follows: what it writes came from a disposable that fetched from the internet. What went
wrong is in the vault's own log, whose path is announced before each call.
"""
import logging
import subprocess
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from .config import QixosConfig, VmConfigMixin
from .errors import UpdateError
from .qrexec.lock_flakes import UpdateRequest

__all__ = ["UpdateError", "plan", "update"]

SERVICE = "qixos.UpdateConfigVault"
LIVE_REF = "refs/qixos/live"

# Where a vault keeps the log of its last update of a repo, under its user's home. The
# vault writes it, which blueprints/config-vault in qixos-community does at this path, and
# the admin cannot read it but says where it is.
UPDATE_LOG = "~/.local/state/qixos/update-{repo}.log"

log = logging.getLogger("qixos.update")


def _query(query: str) -> dict[str, str]:
    # The first of a repeated key, as nix takes it, and `+` left as it is, as nix leaves
    # it. parse_qs does neither, so a url could build one ref while this read another.
    params: dict[str, str] = {}
    for part in query.split("&"):
        key, _, value = part.partition("=")
        params.setdefault(unquote(key), unquote(value))
    return params


def _vault_flake(nube: VmConfigMixin) -> tuple[str, str, str] | str:
    """(vault, repo, dir) for a nube built from a vault's live ref, or why it is not."""
    if nube.local_flake is not None:
        return "a localFlake, which update does not re-lock yet"
    assert nube.remote_flake is not None

    url = urlsplit(nube.remote_flake.url)
    # The netloc and not .hostname, which lowercases, while qube names keep their case.
    # Without a user or a port, neither of which the git client passes to qrexec.
    host = url.netloc.rpartition("@")[2].partition(":")[0]
    if url.scheme != "git+ssh" or not host.endswith(".qube"):
        return "not in a config vault, so its lock is kept wherever it lives"
    query = _query(url.query)
    if "rev" in query:
        return "pinned to a rev"
    ref = query.get("ref")
    if ref != LIVE_REF:
        return (f"builds from {ref or 'the default branch'} in its vault, and a lock "
                f"written into the vault's worktree reaches only {LIVE_REF}")

    # Named the way qubes-git-client names it, basename(path, ".git"), so the lock is
    # written into the repo a fetch of the same url reads.
    repo = PurePosixPath(url.path).name.removesuffix(".git")
    # Normalised here, so `x` and `x/` are one flake.
    return host.removesuffix(".qube"), repo, str(PurePosixPath(query.get("dir", ".")))


def plan(config: QixosConfig) -> tuple[dict[tuple[str, str], list[str]], list[tuple[str, str]]]:
    """Per (vault, repo), the dirs to re-lock, and the nubes left alone with the reason."""
    nubes = [
        nube
        for name, cluster in config.nube_clusters.items()
        for nube in [(name, cluster.template), *cluster.app_vms.items()]
    ] + list(config.standalone_nubes.items())

    jobs: dict[tuple[str, str], list[str]] = {}
    skipped = []
    for name, nube in nubes:
        found = _vault_flake(nube)
        if isinstance(found, str):
            skipped.append((name, found))
            continue
        vault, repo, d = found
        dirs = jobs.setdefault((vault, repo), [])
        if d not in dirs:
            dirs.append(d)
    return jobs, skipped


def update(config: QixosConfig):
    jobs, skipped = plan(config)
    # All of them before any vault is called, so a dir that is no dir fails the update
    # before anything was re-locked rather than half way through.
    requests = {key: UpdateRequest(dirs=dirs) for key, dirs in jobs.items()}

    failed = []
    for (vault, repo), request in requests.items():
        log_path = UPDATE_LOG.format(repo=repo)
        log.info("re-locking %s in [%s], a disposable per flake", repo, vault)
        log.info("Find the log on [%s] at %s", vault, log_path)
        result = subprocess.run(
            ["qrexec-client-vm", vault, f"{SERVICE}+{repo}"],
            input=request.model_dump_json().encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode == 126:
            failed.append(f"{repo} in [{vault}]: dom0 refused the call, because its "
                          f"policy has no {SERVICE} line for this admin or there is no "
                          f"qube by that name")
        elif result.returncode != 0:
            failed.append(f"{repo} in [{vault}] exited {result.returncode}, see {log_path} there")
        else:
            log.info("[%s] re-locked %s", vault, repo)

    if skipped:
        print("Not re-locked:")
        for name, reason in skipped:
            print(f"  {name}: {reason}")

    if failed:
        raise UpdateError("Some flakes were not re-locked:\n  " + "\n  ".join(failed))
