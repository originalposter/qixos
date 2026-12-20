import logging
import subprocess
import sys
import tempfile
import threading
import os
import hashlib


from qixos_rebuild.errors import LocalFlakeError, QixosSwitchError
from .config import FAMILIES_EXPR, FamilyInput, live_vault_flake, LocalFlake, nix_dvm_name, QixosConfig, NubeFamilyConfig, StandaloneVMConfig, split_flake_argument
from qubesadmin.app import QubesBase
from pathlib import Path
from qixos_rebuild.qrexec.protocol import ProtocolJson, Flake, FlakeAndDir, InlineInput, InlineNubes, OomKillerError, AppVmBuildError, NetworkError, DiskFullError, VersionNotSupportedError, SWITCH_LOG_PATH
from qixos_rebuild.qrexec import protocol
from qixos_rebuild.qrexec.lock_flakes import LOG_CAP, copy_capped

QREXEC_SERVICE = "qixos.Switch"
REMOTE_SWITCH_ARGUMENT = "REMOTE"
LOCAL_SWITCH_ARGUMENT = "LOCAL"


log = logging.getLogger("qixos.switch")

# qrexec-client-vm's own statuses, from qrexec.h. After a 126 or a 127 the switch never ran,
# so the template has no log of the call. A 125 can come part way through one.
QREXEC_PROBLEM = 125
QREXEC_REFUSED = 126
QREXEC_NO_SUCH_SERVICE = 127

# What each status a switch can end with means, said to whoever runs qixos-rebuild. The
# template cannot say it itself: its exit status is all the admin takes from it (see
# switch_protocol). So every code in qrexec/protocol.py needs a line here, and the
# template's log has the detail. MissingAttributeError (14) has none, since nothing raises it.
FAILURES = {
    protocol.UnknownError.ERROR_CODE: "It failed for an unknown reason.",
    protocol.BreakingProtocolError.ERROR_CODE: "It could not read what this qixos-rebuild sent, though their protocol versions match. The two speak different protocols under the same version, or the transfer broke off.",
    VersionNotSupportedError.ERROR_CODE: "Its qixos.Switch does not take the protocol version this qixos-rebuild sent.",
    protocol.UntarError.ERROR_CODE: "It could not unpack the files this admin sent.",
    protocol.NixosRebuildError.ERROR_CODE: "It could not lock or build its own configuration, which usually means an error in its nube config.",
    protocol.MakeGitError.ERROR_CODE: "It could not make the files this admin sent into a git repository.",
    # qixos-community's OOM fleet test looks for "out-of-memory kill" in this.
    OomKillerError.ERROR_CODE: "The kernel's out-of-memory killer stopped it building itself or one of its AppVMs. Raise its memory and maxmem in the realm config.",
    AppVmBuildError.ERROR_CODE: "It switched, but some of its AppVMs failed to build. Those keep the configuration they last built.",
    NetworkError.ERROR_CODE: "A download could not reach the network. A template downloads through its updates proxy, the qube dom0's qubes.UpdatesProxy policy names, and a standalone through its netvm. Check that one is running and online.",
    DiskFullError.ERROR_CODE: "Its root volume is nearly full. Raise volumes.root for it in the realm config, or run `sudo nix-collect-garbage -d` in the template/standalone.",
    QREXEC_PROBLEM: "qrexec itself failed, so the switch may have stopped part way.",
    QREXEC_REFUSED: "dom0 refused the call. Either its policy does not let this admin call qixos.Switch there, or dom0 could not start the qube, most often for lack of memory.",
    QREXEC_NO_SUCH_SERVICE: "It has no qixos.Switch service, so it is not running a QixOS configuration.",
}


def _flake_argument_to_qixos_config_dir(flake_arg: str) -> Path:
    relative_path, _ = flake_arg.rsplit('#', 1)
    return Path.cwd() / relative_path


# Get the git root of a path
# We assume `git` exists here, if not it will throw an error
# We don't really care to handle this error since this is a basically
# safe assumption unless someone really knows what they are doing and removed git.
# In that case they will have to manually use copyDir if they want to use a local copy.
def _git_root(path: Path) -> Path:
    try:
        return Path(subprocess.check_output(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            text=True
        ).strip())
    except subprocess.CalledProcessError:
        raise LocalFlakeError.not_in_a_git_repo(path)


# Accepts a local flake and the qixosConfiguration flake path.
# Returns a relative path to use for the local flake and a
# path to a dir to copy and which the flake path is relative to.
#
# There are various "modes" that this protocol follows depending on what is found in `local_flake`
# 1. If local_flake.copy_dir is set then that directory is copied to the target nube
# and local_flake.path *must* be a relative path which is relative to the root of that copy_dir directory.
# 2. If local_flake.copy_dir is None and local_flake.path is a relative path then the git root
# of the qixos config directory is taken to be copy_dir.
# 3. If local_flake.copy_dir is None and local_flake.path is absolute then the git root of that
# path is taken to be copy_dir.
#
# There are some invariants that are not allowed.
# If local_flake.copy_dir is set and local_flake.path is absolute then a LocalFlakeError will be thrown
# If local_flake.copy_dir is not an absolute path then a LocalFlakeError will be thrown
# If local_flake.copy_dir is not set and one of the relative git roots is not found a LocalFlakeError will be thrown
def local_flake_path_and_root(local_flake: LocalFlake, qixos_config_dir: Path) -> tuple[Path, Path]:
    # FIXME: slightly complex logic, maybe we can refactor to make it clearer?
    if local_flake.copy_dir is not None:
        if not local_flake.copy_dir.is_absolute():
            raise LocalFlakeError.copy_dir_relative()
        elif local_flake.path.is_absolute():
            raise LocalFlakeError.path_absolute_with_copy_dir()
        else:
            return local_flake.path, local_flake.copy_dir
    else:
        if local_flake.path.is_absolute():
            root = _git_root(local_flake.path)
            return local_flake.path.relative_to(root), root
        else:
            return local_flake.path, _git_root(qixos_config_dir)


def tar(tardir: Path) -> Path:
    with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as tmp:
        tar_path = tmp.name
        # git's or tar's own message is already on the terminal, so ours only says where.
        try:
            if (tardir / ".git").exists():
                _archive_worktree(tardir, tmp)
            else:
                subprocess.run(
                    ["tar", "-C", str(tardir), "-c", "."],
                    stdout=tmp,
                    check=True
                )
        except subprocess.CalledProcessError:
            os.unlink(tar_path)
            raise LocalFlakeError.could_not_pack(tardir)
        return Path(tar_path)


def _archive_worktree(root: Path, out):
    """Write root to out as a tar of what `git add -A` would record, without its .git."""
    # Untracked files go, as in a config vault's live ref; what the tree's .gitignore files
    # name, and the history, stay here. The template adds all of a tree without .git.
    #
    # Through an empty git dir of our own, with no system or user config: a checkout copied
    # onto the admin brings its .git/config, whose commands `add -A` would run
    # (core.fsmonitor, filters). So a file force-added despite .gitignore stays here too.
    #
    # Run from root: qixos-rebuild's cwd is usually the realm config's dir inside the
    # tree, git takes a cwd inside the work tree as a prefix, and git archive then writes
    # that subdirectory alone.
    with tempfile.TemporaryDirectory() as d:
        no_config = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        git_dir = os.path.join(d, "git")
        subprocess.run(["git", "init", "-q", "--bare", "--template=", git_dir], env=no_config, check=True)
        env = {
            **no_config,
            "GIT_DIR": git_dir,
            "GIT_WORK_TREE": str(root),
            "GIT_INDEX_FILE": os.path.join(d, "index"),
        }
        subprocess.run(["git", "add", "-A"], cwd=root, env=env, check=True)
        tree = subprocess.check_output(["git", "write-tree"], cwd=root, env=env, text=True).strip()
        subprocess.run(["git", "archive", "--format=tar", tree], cwd=root, env=env, stdout=out, check=True)


def switch_protocol(tmpl_name: str, blob: ProtocolJson, tardirs: list[Path], local: bool = False, print_log: bool = False):
    """Send a switch to tmpl_name's qixos.Switch and wait for its exit status.

    `local` is for the admin switching itself. Qubes refuses a qrexec call from a qube to
    itself, so the admin runs the service qrexec would have run, as the root that dom0's
    policy makes the caller on every other qube.
    """
    log.info("switch protocol beginning")
    log.info(f"calling {tmpl_name} {QREXEC_SERVICE}")
    # Said before the call, not after a failure. We discard everything the service writes,
    # so this path is the only account of what it did, and a switch that hangs or is
    # interrupted never reaches an error message.
    log.info("Find the log on [%s] at %s", tmpl_name, SWITCH_LOG_PATH)
    # The template evaluates and builds inner configs we do not trust, so its exit status
    # is the only thing we let it tell us. Both streams have to be closed, not just
    # stdout: qrexec carries the service's stderr too, as MSG_DATA_STDERR, and
    # qrexec-client-vm ships --filter-escape-chars-stderr precisely because what lands
    # there is the remote's output and not its own.
    #
    # The cost is qrexec-client-vm's own messages, which go to the same stderr. The exit
    # status still separates the cases worth acting on, and FAILURES says what each means.
    #
    # With print_log, the service's stderr is copied to ours, escapes filtered by
    # qrexec-client-vm and capped here. Nothing in qixos-rebuild acts on it. The admin's
    # own switch has no qrexec-client-vm, so its text is not filtered, but it comes from
    # the admin's own build.
    qrexec_proc = subprocess.Popen(
        ["sudo", f"/etc/qubes-rpc/{QREXEC_SERVICE}"] if local else
        ["qrexec-client-vm", *(["--filter-escape-chars-stderr"] if print_log else []), tmpl_name, f"{QREXEC_SERVICE}+"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE if print_log else subprocess.DEVNULL
    )
    if print_log:
        printer = threading.Thread(target=copy_capped, args=(qrexec_proc.stderr, sys.stderr.buffer, LOG_CAP))
        printer.start()
    assert qrexec_proc.stdin is not None
    blob_bytes = blob.model_dump_json().encode("utf-8")
    blob_length = len(blob_bytes)

    # The lowest version that can carry the blob. A template running an older qixos.Switch
    # then still takes every switch that does not need the newer one.
    version = protocol.version(blob)

    def send():
        # 1. Send version
        qrexec_proc.stdin.write((f"v{version}" + '\n').encode())

        # 2. Send blob length
        qrexec_proc.stdin.write((str(blob_length) + '\n').encode())
        qrexec_proc.stdin.flush()

        log.info("sending json blob %s", blob_bytes)
        # 3. Send the json blob
        qrexec_proc.stdin.write(blob_bytes)
        qrexec_proc.stdin.flush()

        # 4. Each path in tardirs corresponds to the json_blob.tar_dirs in the same order
        for tardir in tardirs:
            log.info("trying to send tardir %s", tardir)
            # 5. Send a line containing an ascii encoded integer, B, of the number of bytes
            tar_size = os.path.getsize(tardir)
            log.info("sending directory size %s", tar_size)
            qrexec_proc.stdin.write((str(tar_size) + '\n').encode())
            qrexec_proc.stdin.flush()

            log.info("sending tar file %s", tardir)
            # 6. Send a stream of B bytes of a tar stream
            with open(tardir, "rb") as f:
                while chunk := f.read(8192):
                    qrexec_proc.stdin.write(chunk)
            qrexec_proc.stdin.flush()

        qrexec_proc.stdin.close()

    # A service that exits before it has read everything leaves the stream without a
    # reader, and the next write raises BrokenPipeError. An old qixos.Switch that refuses the
    # version line does that. The exit status is still the only account of what happened,
    # so sending stops and the status is read as for any other switch.
    sent = False
    try:
        send()
        sent = True
    except BrokenPipeError:
        log.info("[%s] stopped reading before the switch was fully sent", tmpl_name)
        try:
            qrexec_proc.stdin.close()
        except BrokenPipeError:
            pass

    log.info(f"waiting for qixos.Switch to finish on [{tmpl_name}]...")
    exit_code = qrexec_proc.wait()
    if print_log:
        printer.join()
    if exit_code != 0:
        if exit_code == VersionNotSupportedError.ERROR_CODE and version > 0:
            raise QixosSwitchError(
                f"[{tmpl_name}] runs a qixos.Switch from before inline nubes, which refused protocol "
                f"v{version} (exit status {exit_code}). A template runs the switch its last switch "
                f"installed, so: switch it once from a flake that pins a qixCore that knows inline "
                f"nubes, which installs that switch, and then switch again with this config"
            )

        meaning = FAILURES.get(exit_code)
        if meaning is None:
            # qrexec passes on a service killed by a signal as 128 plus its number.
            # A negative status is Popen's for qrexec-client-vm itself killed on this admin.
            if exit_code > 128:
                meaning = f"It was killed by signal {exit_code - 128}."
            elif exit_code < 0:
                meaning = f"qrexec-client-vm on this admin was killed by signal {-exit_code}."
            else:
                meaning = "qixos-rebuild does not know what this status means."
        # This prefix is what qixos-community's OOM fleet test reads the code out of.
        message = f"qixos.Switch call for [{tmpl_name}] failed with {exit_code}. {meaning}"
        if exit_code not in (QREXEC_REFUSED, QREXEC_NO_SUCH_SERVICE):
            message += f" Its log is {SWITCH_LOG_PATH} on [{tmpl_name}]."
        # Their own types, because switch_templates carries on past an 18, 19 or 20, and
        # cli.py catches the rest by type.
        for error in (OomKillerError, AppVmBuildError, NetworkError, DiskFullError):
            if exit_code == error.ERROR_CODE:
                raise error(message)
        raise QixosSwitchError(message)

    if not sent:
        # The service stopped reading and still exited 0, so it did not switch to what was
        # sent. The template must not be shut down as if it had switched.
        raise QixosSwitchError(f"[{tmpl_name}]'s qixos.Switch exited 0 without reading the whole switch")

    log.info("[%s] qixos.Switch finished successfully", tmpl_name)


# An inline family's lock, relative to the realm config. `qixos-rebuild relock` writes it
# and the switch ships it.
FAMILY_LOCK = "families/{name}.lock"


def _git_files(directory: Path, pathspecs: list[str]) -> list[str]:
    """List the files under directory that match pathspecs, as `git add -A` would take them.

    Files that .gitignore excludes stay on the admin, as for a localFlake. Symlinks are
    left out. The template refuses a tar with a symlink that points outside it, and
    following one here would ship whatever it points at.
    """
    try:
        # core.fsmonitor is off, because it is the one setting in a checkout's own .git/config
        # that makes ls-files run a program.
        listed = subprocess.run(
            ["git", "-C", str(directory), "-c", "core.fsmonitor=false", "ls-files", "-z", "-co", "--exclude-standard", "--", *pathspecs],
            capture_output=True, check=True,
        ).stdout
    except subprocess.CalledProcessError:
        raise LocalFlakeError.not_in_a_git_repo(directory)

    # git reads a pathspec as a directory too. A pathspec that names a file must not bring
    # in a directory of that name, which can be another family's: only one ending in a
    # slash, or `.`, takes what is under it.
    def named(f: str) -> bool:
        return any(spec == "." or f == spec or (spec.endswith("/") and f.startswith(spec)) for spec in pathspecs)
    return [f for f in listed.decode().split("\0") if f and named(f) and not (directory / f).is_symlink() and (directory / f).is_file()]


def _tar_git_files(directory: Path, pathspecs: list[str]) -> Path:
    """Tar the files `_git_files` lists."""
    files = _git_files(directory, pathspecs)
    with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as tmp:
        try:
            subprocess.run(["tar", "-C", str(directory), "--null", "-T", "-", "-c"], input="\0".join(files).encode(), stdout=tmp, check=True)
        except subprocess.CalledProcessError:
            os.unlink(tmp.name)
            raise LocalFlakeError.could_not_pack(directory)
        return Path(tmp.name)


def _switch_inline(name: str, inputs: dict[str, FamilyInput], template_nube_expr: str, appvm_nube_exprs: dict[str, str], realm_output: str,
                   qixos_config_dir: Path, update_lockfile: bool, standalone: bool, template_uses_inputs: list[str] | None = None,
                   local: bool = False, print_log: bool = False):
    """Switch a family whose nubes are written in the realm config.

    Everything sent to the template lands in the family's store, which every nube of the
    family can read. So the template is sent only the realm config's flake.nix, its
    flake.lock, and the family's own file or directory under families/. A family written
    in its own file is thereby kept from the other families. Their templates never force
    the import of a file they were not sent. A directory input is sent alone for the same
    reason.
    """
    if not (qixos_config_dir / "flake.nix").is_file():
        raise LocalFlakeError(f"[{name}] is configured inline, which needs the realm config to be a directory on this admin, and {qixos_config_dir} has no flake.nix")
    tar_dirs: list[str] = []
    archived_paths: list[Path] = []
    try:
        realm_dir = f"realm-config-{name}"
        # flake.lock is shipped so that the template reads the realm config's own inputs at
        # the versions the admin read them.
        lock = FAMILY_LOCK.format(name=name)
        has_lock = _git_files(qixos_config_dir, [lock]) == [lock]
        # A directory of that name is the files of a family called `<name>.lock`.
        if not has_lock and os.path.lexists(qixos_config_dir / lock) and not os.path.isdir(qixos_config_dir / lock):
            # Switching without it would resolve every input afresh and say nothing.
            raise LocalFlakeError(f"[{name}] has a lock at {lock} that would not be sent to the template. It has to be a file that git does not ignore, reached without a symlink")
        archived_paths.append(_tar_git_files(qixos_config_dir, ["flake.nix", "flake.lock", f"families/{name}.nix", f"families/{name}/", lock]))
        tar_dirs.append(realm_dir)

        shipped = {}
        for input_name, given in inputs.items():
            if given.url is not None:
                live = not isinstance(live_vault_flake(given.url), str)
                shipped[input_name] = InlineInput(url=given.url, flake=given.flake, live=live)
                continue
            directory = (qixos_config_dir / given.path).resolve()
            digest = hashlib.sha256(str(directory).encode()).hexdigest()[:8]
            dir_name = f"{directory.name}-{digest}"
            if dir_name not in tar_dirs:
                archived_paths.append(_tar_git_files(directory, ["."]))
                tar_dirs.append(dir_name)
            shipped[input_name] = InlineInput(dir_name=dir_name, flake=given.flake)

        protocol_blob = ProtocolJson(
            remote_appvms={},
            local_appvms={},
            tar_dirs=tar_dirs,
            update_lockfile=update_lockfile,
            standalone=standalone,
            inline=InlineNubes(realm_dir=realm_dir, realm_output=realm_output, inputs=shipped, template_uses_inputs=template_uses_inputs, template=template_nube_expr, appvms=appvm_nube_exprs,
                               lock=lock if has_lock else None),
        )
        log.info("protocol_blob: %s", protocol_blob.model_dump_json(indent=2))
        switch_protocol(name, protocol_blob, archived_paths, local, print_log)
    finally:
        for archive_path in archived_paths:
            os.unlink(archive_path)


def ping_standalone(standalone_name: str, standalone_config: StandaloneVMConfig, qixos_config_dir: Path, update_lockfile: bool, realm_output: str,
                    nube_expr: str | None = None, local: bool = False, print_log: bool = False):
    """Switch a standalone. `nube_expr` is where the realm config has its `nube` when that
    is not under standaloneNubes, and `local` is switch_protocol's."""
    log.info("ping standalone [%s]", standalone_name)
    if standalone_config.inline:
        _switch_inline(standalone_name, standalone_config.inputs, nube_expr or f'config.standaloneNubes."{standalone_name}".nube', {},
                       realm_output, qixos_config_dir, update_lockfile, True, local=local, print_log=print_log)
        return
    tar_dirs = []
    archived_paths = []

    if standalone_config.local_flake is not None:
        # We are hashing here to get a name that will disambiguate different paths with the
        # same ending directory name.
        flake_path, tardir = local_flake_path_and_root(standalone_config.local_flake, qixos_config_dir)
        hash = hashlib.sha256(str(tardir).encode()).hexdigest()[:8]
        dir_name = f"{tardir.name}-{hash}"
        template_dirname = dir_name
        template_source = str(flake_path)
        template_output = standalone_config.local_flake.output

        if dir_name not in tar_dirs:
            archived_paths.append(tar(tardir))
            tar_dirs.append(dir_name)
    elif standalone_config.remote_flake is not None:
        template_dirname = None
        template_source = standalone_config.remote_flake.url
        template_output = standalone_config.remote_flake.output
    else:
        raise AssertionError("unreachable - neither a local or remote flake")

    # Treat a standalone as a template without appvms
    protocol_blob = ProtocolJson(
        template_dirname=template_dirname,
        template_flake=Flake(source=template_source, output=template_output),
        remote_appvms={},
        local_appvms={},
        tar_dirs=tar_dirs,
        update_lockfile=update_lockfile,
        standalone=True,
    )

    # Perform protocol
    switch_protocol(standalone_name, protocol_blob, archived_paths, local, print_log)

    for archive_path in archived_paths:
        os.unlink(archive_path)


def ping_template(tmpl_name: str, family_config: NubeFamilyConfig, qixos_config_dir: Path, update_lockfile: bool, realm_output: str,
                  template_nube_expr: str | None = None, appvm_nube_exprs: dict[str, str] = {}, print_log: bool = False):
    """Switch a template and build its AppVMs. `template_nube_expr` and `appvm_nube_exprs` are where
    the realm config has the `nube` of each, for the ones that are not under nubeFamilies.

    An AppVM without a config is left out. The template then keeps no closure for it, and
    it runs the template's root."""
    log.info("switching template [%s]", tmpl_name)
    if family_config.template.inline:
        family = f'{FAMILIES_EXPR}."{tmpl_name}"'
        _switch_inline(tmpl_name, family_config.inputs, template_nube_expr or f'{family}.template.nube',
                       {name: appvm_nube_exprs.get(name, f'{family}.appVms."{name}".nube') for name, nube in family_config.app_vms.items() if nube.configured},
                       realm_output, qixos_config_dir, update_lockfile, False, family_config.template.uses_inputs, print_log=print_log)
        return
    tar_dirs = []
    archived_paths = []

    template = family_config.template
    if template.local_flake is not None:
        # We are hashing here to get a name that will disambiguate different paths with the
        # same ending directory name.
        flake_path, tardir = local_flake_path_and_root(template.local_flake, qixos_config_dir)
        hash = hashlib.sha256(str(tardir).encode()).hexdigest()[:8]
        dir_name = f"{tardir.name}-{hash}"
        template_dirname = dir_name
        template_source = str(flake_path)
        template_output = template.local_flake.output

        if dir_name not in tar_dirs:
            archived_paths.append(tar(tardir))
            tar_dirs.append(dir_name)
    elif template.remote_flake is not None:
        template_dirname = None
        template_source = template.remote_flake.url
        template_output = template.remote_flake.output
    else:
        raise AssertionError("unreachable - neither a local or remote flake")

    remote_appvms = {}
    local_appvms = {}
    for vm_name, nube in family_config.app_vms.items():
        if not nube.configured:
            continue
        if nube.local_flake is not None:
            flake_path, tardir = local_flake_path_and_root(nube.local_flake, qixos_config_dir)
            hash = hashlib.sha256(str(tardir).encode()).hexdigest()[:8]
            dir_name = f"{tardir.name}-{hash}"

            local_appvms[vm_name] = FlakeAndDir(
                dir_name=dir_name,
                flake=Flake(
                    source=str(flake_path),
                    output=nube.local_flake.output
                )
            )

            if dir_name not in tar_dirs:
                archived_paths.append(tar(tardir))
                tar_dirs.append(dir_name)
        elif nube.remote_flake is not None:
            remote_appvms[vm_name] = Flake(
                source=nube.remote_flake.url,
                output=nube.remote_flake.output
            )
        else:
            raise AssertionError("unreachable - neither a local or remote flake")

    protocol_blob = ProtocolJson(
        template_dirname=template_dirname,
        template_flake=Flake(source=template_source, output=template_output),
        remote_appvms=remote_appvms,
        local_appvms=local_appvms,
        tar_dirs=tar_dirs,
        update_lockfile=update_lockfile,
        standalone=False,
    )

    log.info("protocol_blob: %s", protocol_blob.model_dump_json(indent=2))

    # Perform protocol
    try:
        switch_protocol(tmpl_name, protocol_blob, archived_paths, print_log=print_log)
    finally:
        # Also on failure, now that one family failing is not the end of the run.
        for archive_path in archived_paths:
            os.unlink(archive_path)


def activate_admin():
    """Bring the running admin up to the configuration its switch just made the boot default.

    A refusal is not an error, as for a template: the next boot of the admin takes it.
    """
    result = subprocess.run(["sudo", "/nix/var/nix/profiles/system/bin/switch-to-configuration", "test"])
    if result.returncode != 0:
        log.warning("could not activate the admin's new configuration (exit status %s). It takes effect when the admin restarts", result.returncode)


def switch_templates(config: QixosConfig, app: QubesBase, flake_argument: str, only: list[str] | None = None, update_lockfile: bool = False, print_log: bool = False):
    log.info("switch templates")
    _, realm_output = split_flake_argument(flake_argument)
    log.debug("config: %s", config)
    qixos_config_dir = _flake_argument_to_qixos_config_dir(flake_argument)
    admin, seed = app.local_name, config.seed_template.name
    nix_dvm = nix_dvm_name(admin)

    # The admin last: activating its new configuration can restart what this run hangs
    # off. The seed template just before it.
    last = [name for name in (seed, admin) if name in config.nube_families or name in config.standalone_nubes]
    order = [name for name in [*config.nube_families, *config.standalone_nubes] if name not in last] + last

    switched_something = False
    not_switched = []
    seed_failure = None
    for name in order:
        if only is not None and name not in only:
            # If only is set we only switch a subset of templates
            continue
        family = config.nube_families.get(name)
        if family is not None and not family.template.configured:
            # Only the seed template can be without one.
            log.info("the seed template [%s] is not switched: `seedTemplate` gives it no config", name)
            continue
        switched_something = True
        if name != admin:
            assert app.domains is not None
            vm = app.domains.get(name)
            if vm is None:
                log.warning(f"Warning: VM '{name}' not found, skipping switch")
                continue

        if family is None:
            standalone = config.standalone_nubes[name]
            # As for a family: a full disk or no network costs only this standalone.
            try:
                if name == admin:
                    ping_standalone(name, standalone, qixos_config_dir, update_lockfile, realm_output, nube_expr="config.admin.nube", local=True, print_log=print_log)
                    # The admin keeps running, so nothing else would take the new configuration
                    # into use, its qixos-rebuild included.
                    activate_admin()
                else:
                    ping_standalone(name, standalone, qixos_config_dir, update_lockfile, realm_output, print_log=print_log)
            except (NetworkError, DiskFullError) as e:
                log.error("%s", e)
                not_switched.append(name)
                continue
            if name == admin:
                continue
        else:
            exprs = {}
            if name == seed:
                exprs = {
                    "template_nube_expr": "config.seedTemplate.nube",
                    "appvm_nube_exprs": {nix_dvm: "config.nixDvm.nube"},
                }
            # An AppVM build error, no network or a full disk costs only this family, and the
            # rest are still switched. After any failure the template is left running. Its
            # shutdown is what commits its root, so until then every AppVM of the family boots
            # what it had, those that did build included.
            try:
                ping_template(name, family, qixos_config_dir, update_lockfile, realm_output, **exprs, print_log=print_log)
            except (AppVmBuildError, NetworkError, DiskFullError) as e:
                log.error("%s", e)
                not_switched.append(name)
                continue
            except (QixosSwitchError, OomKillerError, LocalFlakeError) as e:
                if name != seed:
                    raise
                # Raised once the admin has switched, which a seed template that cannot
                # switch would otherwise keep from ever updating.
                log.error("%s", e)
                seed_failure = e
                continue

        vm.shutdown()

    if not switched_something and only is not None:
        print("Warning: found no nubes to switch")

    if seed_failure is not None:
        raise seed_failure

    if not_switched:
        raise QixosSwitchError(f"These did not finish switching: {', '.join(not_switched)}. Each one's failure is above, and its log is {SWITCH_LOG_PATH} on that template/standalone. They are left running, and a template's AppVMs get what it did build once it is shut down")
