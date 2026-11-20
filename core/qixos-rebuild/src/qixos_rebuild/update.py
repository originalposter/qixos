"""qixos-rebuild update: re-lock the flakes config vaults serve from their working trees.

The admin never fetches or evaluates an inner config. It asks each vault, over
qixos.UpdateConfigVault, to re-lock the dirs of one repo, and the vault has each re-locked
in a disposable (lock_flakes.py) and writes the locks into its worktree. The vault answers
with its exit status only, the rule qixos.Switch follows, since what it writes came from
the internet.

Only a nube built from a vault's refs/qixos/live is re-locked, since that ref is the
worktree as it is. Every other nube is listed with the reason and left alone. Only each
flake's own flake.lock moves: a flake it reaches by a relative path input keeps its pins.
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

# Where a vault keeps the log of its last update of a repo. qixos-community's
# blueprints/config-vault writes it here, and the admin only says where it is.
UPDATE_LOG = "~/.local/state/qixos/update-{repo}.log"

log = logging.getLogger("qixos.update")

type VaultName = str
type RepoName = str
type FlakeDir = str
type NubeName = str
type Reason = str
# Per vault repo, the flake dirs to re-lock in it.
type Jobs = dict[tuple[VaultName, RepoName], list[FlakeDir]]
# The nubes left alone, each with why.
type Skipped = list[tuple[NubeName, Reason]]


def _query(query: str) -> dict[str, str]:
    # The first of a repeated key, and `+` left as it is, both as nix reads a url.
    params: dict[str, str] = {}
    for part in query.split("&"):
        key, _, value = part.partition("=")
        params.setdefault(unquote(key), unquote(value))
    return params


def _vault_flake(nube: VmConfigMixin) -> tuple[VaultName, RepoName, FlakeDir] | Reason:
    """(vault, repo, dir) for a nube built from a vault's live ref, or why it is not."""
    if nube.local_flake is not None:
        return "a localFlake, which update does not re-lock yet"
    assert nube.remote_flake is not None

    url = urlsplit(nube.remote_flake.url)
    # Not .hostname, which lowercases, while qube names keep their case.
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

    # basename(path, ".git"), as qubes-git-client names the repo it fetches.
    repo = PurePosixPath(url.path).name.removesuffix(".git")
    return host.removesuffix(".qube"), repo, str(PurePosixPath(query.get("dir", ".")))


def plan(config: QixosConfig) -> tuple[Jobs, Skipped]:
    """Per (vault, repo), the dirs to re-lock, and the nubes left alone with the reason."""
    nubes = [
        nube
        for name, cluster in config.nube_clusters.items()
        for nube in [(name, cluster.template), *cluster.app_vms.items()]
    ] + list(config.standalone_nubes.items())

    jobs: Jobs = {}
    skipped: Skipped = []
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
    # Built before any vault is called, since building one is what validates its dirs
    # (UpdateRequest refuses one outside the tree), so a bad dir changes nothing.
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
