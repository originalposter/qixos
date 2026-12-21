# TODO: Make tests
# TODO: Better logging
#  - Not to stdout
#  - Use logging lib
#  - Swallow stdout in admin
# TODO: Consider moving protocol reading and writing code to protocol module
from pathlib import Path
import logging
import logging.handlers
import sys
import tarfile
import json
import subprocess
import shutil
import os
import io
import re
import threading
from string import Template
from .lock_flakes import LOG_CAP, MAX_LOCK_BYTES, copy_capped
from .protocol import ProtocolJson, Flake, InlineInput, VERSIONS, BreakingProtocolError, UnknownError, VersionNotSupportedError, UntarError, NixosRebuildError, MakeGitError, OomKillerError, AppVmBuildError, NetworkError, DiskFullError, SinceLast, SWITCH_LOG_PATH, SWITCH_LOG_TAG

# Implements the qixos.Switch protocol between the qixos-admin VM's qixos-rebuild script
# and the template VM running this script.
# This script is responsible for building the templates nixos derivation and then, one at a
# time, each associated AppVM's derivation.
# The protocol is entirely uni-directional from the qixos-admin to the template.
# The protocol contains the following steps:
# 1. Send a line containing the version of the protocol in the format: v<integer>, e.g v0
# For the v0 and v1 of this protocol (v1 is v0 whose blob may describe inline nubes):
# 2. Send a line containing an ascii encoded integer, J, of the number of bytes in the following JSON blob
# 3. Send a JSON blob containing the template flake url and appvm flake urls
# Any local flake url MUST be relative to the tarred directory
# 4. For each dirname in the JSON blob do the following:
# 5. Send a line containing an ascii encoded integer, B, of the number of bytes
# in the following tar stream
# 6. Send a stream of B bytes of a tar stream
# 7. If there are more dirnames go to 4
#
# This script should untar the tar stream into a directory which local paths are relative to

# The flake each switch generates. For a flake-built family it is the template's flake.
# For an inline family it holds every nube, so `nixos-rebuild --flake /var/qixos/flake#<nube>`
# builds any of them. That works in an AppVM too, because its root is a copy of its
# template's.
FLAKE_DIR = "/var/qixos/flake"
FLAKE_PATH = f"{FLAKE_DIR}/flake.nix"
# Outside FLAKE_DIR, which nix reads as a path flake and so copies whole into the
# store on every switch.
LOCAL_REPOS_DIR = Path("/var/qixos/local-repos")

INPUT_TEMPLATE_FLAKE_NAME = "template"

# Each AppVM gets a generated flake of its own, in APPVM_FLAKES_DIR/<name>. One flake for
# the whole family would be locked as a whole, which fetches every AppVM's inputs before
# the template has switched and lets one that cannot be fetched fail them all.
APPVM_FLAKES_DIR = Path("/var/qixos/appvm-flakes")
# ACTIVATION_DIR/<name>/nixos is the closure an AppVM switches to at boot. On the root
# volume, since that is what an AppVM takes from its template. Must match activationDir in
# qixos-nix-libs/make-nube-system.nix.
ACTIVATION_DIR = Path("/var/qixos/activation")

# Where `nixos-rebuild boot` leaves the system it built.
SYSTEM_PROFILE = "/nix/var/nix/profiles/system"

# A bug in nix's evaluator can run crafted nix code as whoever evaluates it, so each AppVM's
# config is evaluated and built as a DynamicUser in a unit of its own. Nothing the unit does
# outlives it except what it prints, which root checks before using. It still reaches the
# kernel, narrowed below, and the nix daemon, a bug in which is still a way to root.
#
# NoNewPrivileges, implied anyway, is what makes the setuid wrappers (sudo, qfile-unpacker)
# inert here. /run/qubes holds the qrexec agent's socket, which accepts any local user, and
# /run/dbus the system bus, whose services could keep state for the unit. IP sockets stay
# for the updates proxy.
APPVM_UNIT = [
    "DynamicUser=yes",
    "NoNewPrivileges=yes",
    "ProtectHome=yes",
    "InaccessiblePaths=-/rw -/usr/local -/run/qubes -/run/dbus",
    # On disk and the unit's own. Implied by DynamicUser, /tmp and /var/tmp are tmpfs, and
    # nix's caches (XDG_CACHE_HOME) go in /var/tmp.
    "PrivateTmp=yes",
    # Set on the unit, since a preexec_fn would reach only systemd-run.
    "OOMScoreAdjust=500",
    "RestrictNamespaces=yes",
    "SystemCallFilter=@system-service",
    # SIGSYS would leave nothing in switch.log.
    "SystemCallErrorNumber=EPERM",
    "SystemCallArchitectures=native",
    "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
    "PrivateDevices=yes",
    "ProtectKernelTunables=yes",
    "ProtectKernelModules=yes",
    "ProtectKernelLogs=yes",
    "CapabilityBoundingSet=",
    # Other processes' command lines, and the shared memory of the template's X clients.
    "ProtectProc=invisible",
    "PrivateIPC=yes",
    # PrivateDevices binds the template's own /dev/shm in, where a file another user left
    # writable would outlive the unit.
    "TemporaryFileSystem=/dev/shm:mode=1777",
]
# Run in front of every command in an AppVM's unit. A template's X server listens on an
# abstract socket, which no setting of the unit can hide, and it accepts any local client.
LANDLOCK = Path(__file__).with_name("landlock.py")

# The units' XDG_CONFIG_HOME. Root writes it and the units only read it, so an AppVM cannot
# widen it for the next one. See write_appvm_build_config.
APPVM_BUILD_CONFIG_DIR = Path("/var/qixos/appvm-build-config")

# Every lock root makes, and the archive, run with the qube's private volume hidden.
# Any flake can name `path:/rw/...` as an input, and the lock would copy it into the store
# the whole family reads. The rest of the disk is the root volume, which every AppVM boots
# and can read as root of its own.
# This stops nix copying a path. It does not contain an exploited nix, which is still root.
# A PID namespace of its own, since `path:/proc/1/root/rw/...` would resolve in PID 1's
# mount namespace, where /rw is visible. A /dev of its own, since `file+file:///dev/xvdb`
# would read the whole volume through its block device.
#
# The five Xen devices are the ones qrexec-client-vm needs, all of them, for a lock to
# fetch from a config vault. Without them nix keeps a vault input it has cached, says so
# only in a warning, and the family builds an old tree.
#
# They let root in the unit make hypercalls as this qube and the qrexec calls dom0 allows
# it, as root outside can. Any input a lock reaches can name such a call, an AppVM's own
# flake's included, so whatever dom0 lets a template read, any nube of its family can
# have copied into the store. None is a block device, and gntdev stays out.
ROOT_LOCK_UNIT = [
    "InaccessiblePaths=-/rw -/home -/usr/local",
    "PrivateDevices=yes",
    # "-": a qube lacking one of them still locks what needs no qrexec call.
    "BindPaths=-/dev/xen/evtchn -/dev/xen/gntalloc -/dev/xen/xenbus -/dev/xen/privcmd -/dev/xen/hypercall",
    # PrivateDevices also closes the unit's device policy to the devices it puts in /dev.
    "DeviceAllow=/dev/xen/evtchn rw",
    "DeviceAllow=/dev/xen/gntalloc rw",
    "DeviceAllow=/dev/xen/xenbus rw",
    "DeviceAllow=/dev/xen/privcmd rw",
    "DeviceAllow=/dev/xen/hypercall rw",
]
OWN_PID_NAMESPACE = ["unshare", "--pid", "--fork", "--mount-proc"]

# A path the store holds, and nothing nix would read as a flake reference or installable.
# The hash is nix's base-32, the name the characters nix allows in a store path's name.
STORE_PATH = re.compile(r"/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-[0-9A-Za-z+\-._?=]+")

QUBES_HTTP_PROXY_URL = "http://127.0.0.1:8082"

# Inputs that every AppVM is forced to share with its template. An AppVM's closure is
# evaluated and built by its template and read out of the template's /nix/store, so the two
# differing on either of these is incoherent. Different families may still pin different
# versions - the template flake is where that choice lives.
# These names are a convention. Nix only warns if an AppVM names its inputs something else,
# in which case that AppVM keeps its own pin.
INPUT_FOLLOWED_FROM_TEMPLATE = ["nixpkgs", "qixCore"]


_log = logging.getLogger("qixos.switch")


def setup_logging():
    """Send this script's output to the journal, to a file and to stderr.

    stderr goes to the admin over qrexec. The admin drops it unless whoever runs
    qixos-rebuild asked to see it, so the file is the account that is always there.
    """
    os.makedirs(os.path.dirname(SWITCH_LOG_PATH), exist_ok=True)

    journal = logging.handlers.SysLogHandler("/dev/log")
    journal.setFormatter(logging.Formatter(f"{SWITCH_LOG_TAG}: %(since_last)s %(message)s"))

    # Capped
    disk = logging.handlers.RotatingFileHandler(SWITCH_LOG_PATH, maxBytes=1 << 20, backupCount=3)
    disk.setFormatter(logging.Formatter("%(asctime)s %(since_last)s %(message)s"))

    _log.setLevel(logging.INFO)
    _log.addFilter(SinceLast())
    _log.addHandler(journal)
    _log.addHandler(disk)
    _log.addHandler(logging.StreamHandler(sys.stderr))


def log(m):
    _log.info("%s", m)


class TarReader:
    def __init__(self, stream, n):
        self.stream = stream
        self.remaining = n

    def read(self, size=-1):
        if self.remaining == 0:
            return b''
        if size == -1:
            size = self.remaining
        size = min(size, self.remaining)
        data = self.stream.read(size)
        self.remaining -= len(data)
        return data


def make_git(repo_root: Path):
    try:
        subprocess.run(["git", "init", repo_root], check=True)
        subprocess.run(["git", "-C", repo_root, "add", "."], check=True)
    except subprocess.CalledProcessError as err:
        raise MakeGitError(f"failed to make a directory a git repo: {err}")


def read_protocol():
    # GET VERSION
    try:
        vstring = sys.stdin.buffer.readline().decode().strip()
        if not vstring.startswith('v'):
            raise BreakingProtocolError(f"version string must start with 'v' but got {vstring}")

        version = int(vstring[1:])
    except ValueError as e:
        raise BreakingProtocolError(f"version not convertable to integer: {e}")
    if version not in VERSIONS:
        raise VersionNotSupportedError(f"version {version} not supported, this qixos.Switch takes {', '.join(f'v{v}' for v in VERSIONS)}")

    # GET THE JSON BLOB BYTE LENGTH
    blob_length_string = sys.stdin.buffer.readline().decode().strip()
    try:
        blob_length = int(blob_length_string)
    except ValueError as e:
        raise BreakingProtocolError(f"JSON blob bytes not convertable to integer: {e}")

    # GET THE JSON BLOB
    json_blob_raw = sys.stdin.buffer.read(blob_length).decode("utf-8")
    json_blob: ProtocolJson = ProtocolJson.model_validate_json(json_blob_raw)

    # Delete the old directory
    shutil.rmtree(LOCAL_REPOS_DIR, ignore_errors=True)
    os.makedirs(LOCAL_REPOS_DIR, exist_ok=True)

    for tar_dir in json_blob.tar_dirs:
        # GET THE TAR STREAM LENGTH
        tar_length_string = sys.stdin.buffer.readline().decode().strip()
        log(f"tar blob byte size: {tar_length_string}")
        try:
            blob_length = int(tar_length_string)
        except ValueError as e:
            raise BreakingProtocolError(f"tar length bytes not convertable to integer: {e}")

        # GET THE TAR STREAM
        try:
            tar_dir_absolute = LOCAL_REPOS_DIR / tar_dir
            reader = TarReader(sys.stdin.buffer, blob_length)
            with tarfile.open(fileobj=reader, mode='r|') as tf:
                # filter="data" sets ownership to the caller, so files are owned by root.
                # It also does not accept symlinks which means the tar dir can't contain those.
                tf.extractall(path=tar_dir_absolute, filter="data")
            # tarfile stops at the end-of-archive marker, and tar may pad a whole record
            # past it. Left unread, the padding would be parsed as the next tar's length.
            while reader.read(1 << 16):
                pass
        except Exception as e:
            raise UntarError(f"could not untar the stream {e}")

        # Need to make non-git dirs into git repos for nix to see them properly. Outside the
        # try above, which would report a failure here as the untar's.
        if not (tar_dir_absolute / ".git").exists():
            make_git(tar_dir_absolute)
        open_to_units(tar_dir_absolute)

    return json_blob


def open_to_units(repo: Path):
    """Let the AppVM units read what nix reads of a shipped repo: what git tracks, and .git.

    nix fetches an uncommitted git input from its source even when the store holds it, and
    tar keeps the admin's modes, 700 under umask 077. A directory shipped without .git
    arrives whole, so a file its .gitignore names, which no lock copies, stays as it came.
    """
    try:
        listed = subprocess.run(["git", "-C", repo, "ls-files", "-z"], check=True, capture_output=True).stdout
    except subprocess.CalledProcessError as err:
        raise MakeGitError(f"could not list the files git tracks in {repo}: {err.stderr.decode(errors='replace')}")
    tracked = set(os.fsdecode(listed).split("\0"))
    for dirpath, _, filenames in os.walk(repo):
        os.chmod(dirpath, os.stat(dirpath).st_mode | 0o555)
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            relative = os.path.relpath(path, repo)
            # A link's own mode means nothing, and following one that dangles fails.
            if not os.path.islink(path) and (relative in tracked or relative.startswith(".git" + os.sep)):
                os.chmod(path, os.stat(path).st_mode | 0o444)


def local_path_to_local_flake_url(local_path: str, tar_dir: Path) -> str:
    """
    Rewrite a local flake-like path to an absolute flake installable
    rooted at the extracted tarball directory.

    The input is of the form "<relative-path>", where
    <relative-path> is interpreted relative to tar_dir. The output is
    "git+file://<tar-dir>?dir=relative" which Nix recognizes as a local
    flake installable.
    """

    # Normalize: strip leading './' if present, reject absolute paths and
    # parent-directory traversal.
    if local_path.startswith("/"):
        raise ValueError(
            f"local flake path must be relative, got absolute: {local_path!r}"
        )
    if local_path.startswith("./"):
        local_path = local_path[2:]
    if ".." in local_path.split("/"):
        raise ValueError(
            f"local flake path may not contain '..': {local_path!r}"
        )

    return f"git+file://{tar_dir}?dir={local_path}"


def locked_template_input() -> str:
    """The template input as the generated template flake locked it, as a nix attrset.

    An AppVM's flake names the template by this rather than by its url, so the AppVM is
    built against the very revision the template was, whatever that url resolves to by
    the time the AppVM's flake is locked.
    """
    with open(f"{FLAKE_DIR}/flake.lock") as f:
        nodes = json.load(f)["nodes"]
    locked = nodes[nodes["root"]["inputs"][INPUT_TEMPLATE_FLAKE_NAME]]["locked"]
    # A lock holds strings, integers and booleans, which JSON and nix write the same way.
    return "{ " + " ".join(f"{key} = {json.dumps(value)};" for key, value in locked.items()) + " }"


def appvm_sources(protocol: ProtocolJson) -> dict[str, Flake]:
    """Each AppVM's inner config, with a local one's source rewritten to where it was untarred."""
    sources = dict(protocol.remote_appvms)
    for name, local in protocol.local_appvms.items():
        url = local_path_to_local_flake_url(local.flake.source, LOCAL_REPOS_DIR / local.dir_name)
        sources[name] = Flake(source=url, output=local.flake.output)
    return sources


def generate_appvm_flake(name: str, appvm: Flake, template_input: str, template_attribute: str):
    follows = '\n    '.join(
        f"appvm.inputs.{input_name}.follows = \"{INPUT_TEMPLATE_FLAKE_NAME}/{input_name}\";"
        for input_name in INPUT_FOLLOWED_FROM_TEMPLATE
    )

    flake = Template('''{
  # THIS FILE WAS AUTO-GENERATED BY qixos.Switch IN THE qixos-rebuild LIFECYCLE
  inputs = {
    # The template as ${FLAKE_PATH} locked it
    ${INPUT_TEMPLATE_FLAKE_NAME} = ${template_input};
    appvm.url = "${flake_url}";
    ${follows}
  };

  outputs = inputs:
    let
      template = inputs.${INPUT_TEMPLATE_FLAKE_NAME}.${template_attribute};
    in {
      nixosConfigurations."${name}" = template.lib.mkNubeSystem inputs.appvm.${output}.config;
    };
}''').substitute(
        INPUT_TEMPLATE_FLAKE_NAME=INPUT_TEMPLATE_FLAKE_NAME,
        FLAKE_PATH=FLAKE_PATH,
        template_input=template_input,
        flake_url=appvm.source,
        follows=follows,
        template_attribute=template_attribute,
        name=name,
        output=appvm.output,
    )

    os.makedirs(APPVM_FLAKES_DIR / name, exist_ok=True)
    with open(APPVM_FLAKES_DIR / name / "flake.nix", 'w') as f:
        f.write(flake)


def template_url(protocol: ProtocolJson) -> str:
    if protocol.template_dirname is not None:
        return local_path_to_local_flake_url(protocol.template_flake.source, LOCAL_REPOS_DIR / protocol.template_dirname)
    return protocol.template_flake.source


INPUT_REALM_NAME = "realm"


def inline_input_lines(inputs: dict[str, InlineInput], input_name: str) -> list[str]:
    """Return one of `inputs` as lines of a flake's `inputs`.

    `inputs` are the ones the flake declares. A family's flake on the template declares
    nixpkgs and qixCore always. The flake the admin's lock is made from can lack one of
    them, and nix refuses a follows that names an input the flake does not have."""
    given = inputs[input_name]
    # A shipped directory is the whole input. A url is used as the realm config wrote it.
    url = f"git+file://{LOCAL_REPOS_DIR / given.dir_name}" if given.dir_name is not None else given.url
    lines = [f'''{input_name} = {{ url = "{url}"; flake = {"true" if given.flake else "false"}; }};''']
    if given.flake and input_name not in INPUT_FOLLOWED_FROM_TEMPLATE:
        # Flake inputs follow the family's nixpkgs and qixCore, so a family has one of each.
        lines += [
            f'''{input_name}.inputs.{shared}.follows = "{shared}";'''
            for shared in INPUT_FOLLOWED_FROM_TEMPLATE if shared in inputs
        ]
    return lines


def generate_inline_flake(protocol: ProtocolJson, declared: list[str] | None = None):
    """Write the flake of an inline family to FLAKE_DIR.

    The flake has a nixosConfiguration for the template and one for each AppVM. Each is its
    nube's function called with the family's inputs, so the family has one lock and every
    nube is built against the same pins. When `declared` is given, the flake declares only
    those inputs. That is for a template that switches before the others are fetched.
    """
    inline = protocol.inline
    lines = [f'''{INPUT_REALM_NAME}.url = "git+file://{LOCAL_REPOS_DIR / inline.realm_dir}";''']
    for input_name in inline.inputs:
        if declared is None or input_name in declared:
            lines += inline_input_lines(inline.inputs, input_name)
    # Quoted, because a qube name may contain a dot, which nix would read as an attribute path.
    nube_exprs = {"template": inline.template, **{f'"{name}"': nube_expr for name, nube_expr in inline.appvms.items()}}

    flake = Template('''{
  # THIS FILE WAS AUTO-GENERATED BY qixos.Switch IN THE qixos-rebuild LIFECYCLE
  inputs = {
    ${inputs}
  };

  outputs = inputs:
    let
      config = inputs.${INPUT_REALM_NAME}.${realm_attribute};
      # What a `nube` function is called with: the family's inputs
      familyInputs = removeAttrs inputs [ "self" "${INPUT_REALM_NAME}" ];
      mkNubeSystem = inputs.qixCore.lib.mkNubeSystem { inherit (inputs) nixpkgs; };
    in {
      nixosConfigurations = {
        ${configurations}
      };
    };
}''').substitute(
        inputs="\n    ".join(lines),
        INPUT_REALM_NAME=INPUT_REALM_NAME,
        # Each segment is quoted, because a config's name need not be a nix identifier.
        realm_attribute=".".join(f'"{segment}"' for segment in inline.realm_output.split(".")),
        configurations="\n        ".join(f"{key} = mkNubeSystem (({nube_expr}) familyInputs);" for key, nube_expr in nube_exprs.items()),
    )
    os.makedirs(FLAKE_DIR, exist_ok=True)
    with open(FLAKE_PATH, 'w') as f:
        f.write(flake)


def inline_inputs_to_refresh(protocol: ProtocolJson) -> list[str]:
    """Return the inputs that name a tree edited in place. Those are the directories this
    switch shipped and any input on a config vault's live ref. Their urls never change, so
    a plain lock would keep the tree it first saw."""
    return [INPUT_REALM_NAME] + [
        name for name, given in protocol.inline.inputs.items() if given.dir_name is not None or given.live
    ]


def template_own_inputs(inline) -> list[str]:
    """Return the inputs an inline family's template is built with when `template.usesInputs` is set."""
    return [name for name in inline.inputs if name in inline.template_uses_inputs or name in INPUT_FOLLOWED_FROM_TEMPLATE]


def shipped_lock(protocol: ProtocolJson) -> Path | None:
    """Return the family's lock as the admin shipped it, or None when the family has none."""
    inline = protocol.inline
    if inline.lock is None:
        return None
    lock = LOCAL_REPOS_DIR / inline.realm_dir / inline.lock
    if not lock.is_file():
        # Building without it would resolve every input afresh and say nothing.
        raise NixosRebuildError(f"the admin has a lock for this family at {inline.lock} but did not send it. A file that git ignores is not sent")
    return lock


def lock_inline_flake(protocol: ProtocolJson, declared: list[str] | None, update: bool, moving: list[str], admin_lock: Path | None = None):
    """Write an inline family's flake and lock it. With `admin_lock`, lock it starting
    from that lock instead of the one on disk. If the lock fails, put the previous
    flake.nix and flake.lock back.

    `admin_lock` is the family's lock from the admin, which has only the family's url
    inputs. Nix keeps those as they are and locks what this flake declares besides, which
    tests/test_nix_behaviour.py checks. The lock written here never goes back to the admin.

    `inputs_before_the_switch` relies on flake.nix and flake.lock on disk always going
    together. Without the restore, an AppVM input that cannot be fetched would read as
    pinned on the next switch. It would then be fetched before the template switches, and
    the template would fail along with its AppVMs.
    """
    lock_path = Path(FLAKE_DIR) / "flake.lock"
    previous = {}
    for path in (Path(FLAKE_PATH), lock_path):
        try:
            previous[path] = path.read_bytes()
        except OSError:
            previous[path] = None
    generate_inline_flake(protocol, declared)
    try:
        if admin_lock is not None:
            try:
                shutil.copyfile(admin_lock, lock_path)
            except OSError as e:
                raise NixosRebuildError(f"could not put the admin's lock in place: {e}")
        lock_flake(FLAKE_DIR, update, moving, download_env(protocol))
    except (NixosRebuildError, OSError):
        for path, content in previous.items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
        raise


def inputs_before_the_switch(protocol: ProtocolJson, admin_lock: Path | None = None) -> list[str] | None:
    """Return the inputs an inline family's flake declares while its template is built.
    None means all of them.

    With `template.usesInputs` set, the flake declares those inputs, nixpkgs and qixCore. It
    also declares every other input that the lock already pins as it is written now.

    Those other inputs are declared to keep their pins. Locking a flake drops every input
    the flake does not declare from its lock. An input left out here would be locked afresh
    after the switch, so an input on a branch would move on every switch.

    Declaring them costs no fetch, and that relies on how nix behaves. Nix does not fetch an
    input that the lock already has, written as when it was locked, unless that input is
    updated or used. `nix flake lock` does not fetch it, `nix flake update` of other inputs
    does not, and an evaluation that does not use it does not. This also holds when one of
    its own inputs follows an input that moved. Checked against nix 2.34 on 2026-12-09, and
    tests/test_nix_behaviour.py checks it in every build.

    Whether the lock pins an input as written is read off the last flake.nix. That relies on
    the file always being the one its lock was made from, which is why `lock_inline_flake`
    restores the previous one when a lock fails. A switch that dies between writing and
    locking breaks this. An input is then either locked before the switch, or dropped and
    locked after it. The worst that follows is that a moving url moves once or that the
    switch fails.

    With `admin_lock`, the switch starts from the admin's lock, and the last flake.nix says
    nothing about that lock. The inputs it pins are declared instead, by name. An
    input whose url changed since the relock is among them, and nix fetches that one before
    the template switches. An input read again on every switch is never in the admin's
    lock, and stays out here even if an old lock still has its name.
    """
    inline = protocol.inline
    if inline.template_uses_inputs is None:
        return None
    own = template_own_inputs(inline)
    if admin_lock is not None:
        try:
            lock = json.loads(admin_lock.read_text())
            pinned = lock["nodes"][lock["root"]]["inputs"]
        except (OSError, ValueError, KeyError, TypeError):
            raise NixosRebuildError(f"{inline.lock} from the admin is not a flake lock. Run `qixos-rebuild relock` to make it again")
        refreshed = inline_inputs_to_refresh(protocol)
        return [name for name in inline.inputs if name in own or (name in pinned and name not in refreshed)]
    try:
        with open(FLAKE_PATH) as f:
            last = {line.strip() for line in f}
    except OSError:
        last = set()
    return [name for name in inline.inputs if name in own or all(line in last for line in inline_input_lines(inline.inputs, name))]


def generate_template_flake(protocol: ProtocolJson):
    template_attribute = protocol.template_flake.output
    template_flake_url = template_url(protocol)

    # Currently we fetch the mkNubeSystem function from the template input
    # because this allows us to not have to hardcode our own lib input or a separate input.
    # The template will have this function included in it by the wrapper function producing the
    # template output
    flake = Template('''{
  # THIS FILE WAS AUTO-GENERATED BY qixos.Switch IN THE qixos-rebuild LIFECYCLE
  # The AppVMs of this template each have a flake of their own in ${APPVM_FLAKES_DIR}
  inputs = {
    ${INPUT_TEMPLATE_FLAKE_NAME}.url = "${template_flake_url}";
  };

  # The template ships the mkNubeSystem function from the qixos nix library
  outputs = inputs:
    let
      template = inputs.${INPUT_TEMPLATE_FLAKE_NAME}.${template_attribute};
    in {
      nixosConfigurations.template = template.lib.mkNubeSystem template.config;
    };
}''').substitute(
        APPVM_FLAKES_DIR=APPVM_FLAKES_DIR,
        template_flake_url=template_flake_url,
        INPUT_TEMPLATE_FLAKE_NAME=INPUT_TEMPLATE_FLAKE_NAME,
        template_attribute=template_attribute,
    )

    os.makedirs(FLAKE_DIR, exist_ok=True)
    with open(FLAKE_PATH, 'w') as f:
        f.write(flake)


def prefer_as_oom_victim():
    """Make this process the kernel's first choice if memory runs out.

    Run in the child between fork and exec. A nix build is what consumes the memory here
    and it is the safe thing to lose: builds are atomic, so a killed one leaves nothing
    behind. What must survive is this switch, which is the only thing that can report why
    the build failed. Raising a score needs no privilege, unlike lowering one, and biasing
    the child up beats biasing the parent down because the setting is inherited.

    Only chooses a victim if the kernel is already out of memory. It does not make one
    more likely.
    """
    with open("/proc/self/oom_score_adj", "w") as adj:
        adj.write("500")


def oom_kills():
    """How many processes the kernel has OOM-killed since boot, or None if it will not say.

    The counter is system-wide. On a template mid-switch that is close enough: anything
    the kernel killed for memory during a switch is the same diagnosis and the same fix.
    """
    try:
        with open("/proc/vmstat") as vmstat:
            for line in vmstat:
                name, _, count = line.partition(" ")
                if name == "oom_kill":
                    return int(count)
    except (OSError, ValueError):
        pass
    return None


def killed_since(before: int | None) -> bool:
    """Whether the kernel has killed anything for memory since oom_kills() gave `before`."""
    after = oom_kills()
    return before is not None and after is not None and after > before


# Below this much free space after a failure, the failure is reported as a full disk. Nix
# suspects the disk itself only below 8 MiB, after a build. This check also runs after an
# untar or a lock fails, and a template with less than this left has no room for a system
# closure anyway, so a failure here with the disk this full is worth reporting as one.
DISK_NEARLY_FULL = 1 << 30


def disk_free() -> int:
    """Bytes free on the template's root, which holds /nix and /var/qixos, as df shows it."""
    return shutil.disk_usage("/nix").free


# libcurl's wording for failing to reach a host, which nix and git both pass on when a
# download fails: the short form ("Couldn't connect to server") and the detailed one
# ("Failed to connect to 127.0.0.1 port 8082"). An HTTP status such as a 404 is left out,
# since the host answered.
NETWORK_FAILURE = re.compile(
    r"Couldn't resolve|Could not resolve|Couldn't connect to server|Failed to connect to"
    r"|Timeout was reached|timed out after|from proxy after CONNECT|CONNECT tunnel failed"
)


def cause_of(error: Exception, kills_before: int | None) -> Exception:
    """What to report a failed switch as: an OOM kill, a full disk or no network when one
    is what went wrong, and the failure itself otherwise.

    All three make nix fail the way a broken config does, and the admin learns nothing but
    the status. The admin cannot be told which AppVMs they failed, so they replace 18: the
    half someone can act on wins. The admin carries on past a 19 or 20 as it does past an
    18, since either can come after the template switched. It stops at a 17, since it
    cannot tell a kill in the template's own build from one in an AppVM's.
    """
    # The kernel usually takes the nix build rather than the command the switch ran, which
    # then exits with an ordinary non-zero status and says nothing about memory. So the
    # kernel's own count of what it killed since the switch started decides. Checked first,
    # since the kill is the cause whatever the disk or network looked like.
    if isinstance(error, (NixosRebuildError, AppVmBuildError)) and killed_since(kills_before):
        return OomKillerError(
            f"the kernel killed a process for memory during the switch. Give the "
            f"template more memory and switch again: {error}"
        )
    # Only failures that write to the disk. That leaves out a protocol error, which comes
    # before anything is written and whose own message (an old switch refusing a new
    # protocol) is the one worth reading. OSError is a write the switch itself made, a
    # generated flake say.
    if isinstance(error, (UntarError, MakeGitError, NixosRebuildError, AppVmBuildError, OSError)):
        free = disk_free()
        if free < DISK_NEARLY_FULL:
            return DiskFullError(f"{free >> 20} MiB left on the root volume after: {error}")
    # Only lock and build fetch anything. An AppVM build's output is in the notes of the
    # AppVmBuildError, one per AppVM that failed.
    if isinstance(error, (NixosRebuildError, AppVmBuildError)):
        output = "\n".join([str(error), *getattr(error, "__notes__", [])])
        if NETWORK_FAILURE.search(output):
            return NetworkError(f"a download could not reach its host: {error}")
    return error


def download_env(protocol: ProtocolJson) -> dict | None:
    """A template reaches the network only through its updates proxy. A standalone, the
    admin among them, uses its netvm and may have no proxy to reach."""
    if protocol.standalone:
        return None
    return {"https_proxy": QUBES_HTTP_PROXY_URL, "all_proxy": QUBES_HTTP_PROXY_URL, **os.environ}


def lock_args(flake_dir, update_lockfile: bool, always: list[str] = []) -> list[str]:
    """The nix command that locks a generated flake. `always` names inputs that are read
    again whatever the lock says."""
    if update_lockfile:
        return ["nix", "flake", "update", "--allow-dirty-locks", "--refresh", "--flake", str(flake_dir)]
    if always:
        # Without --refresh nix answers from its cache of where a ref pointed, and misses an
        # edit to a vault's live ref made since the last switch.
        return ["nix", "flake", "update", *always, "--allow-dirty-locks", "--refresh", "--flake", str(flake_dir)]
    return ["nix", "flake", "lock", "--allow-dirty-locks", str(flake_dir)]


def run_in_unit(properties: list[str], env: dict, args: list[str], what: str) -> tuple[bytes, bytes]:
    """Run args in a transient systemd unit with these properties and return its stdout
    and the end of its stderr. When the unit fails, its stderr is in the error instead.

    What the unit prints may be an AppVM's choice, so at most MAX_LOCK_BYTES of stdout and
    LOG_CAP of stderr are kept, and the rest is read and dropped. Kept whole, a unit printing
    without end would take the switch's memory.
    """
    unit = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect"]
    for prop in properties:
        unit += ["-p", prop]
    # A unit starts with systemd's environment, not the caller's.
    for key, value in env.items():
        unit += ["-E", f"{key}={value}"]
    # No stdin: --pipe would hand the unit the switch's own, which is the qrexec stream.
    proc = subprocess.Popen([*unit, "--", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = io.BytesIO(), bytearray()
    # A thread per stream, so a unit filling one pipe cannot wedge the switch on the other.
    readers = [
        threading.Thread(target=copy_capped, args=(proc.stdout, out, MAX_LOCK_BYTES)),
        threading.Thread(target=keep_tail, args=(proc.stderr, err, LOG_CAP)),
    ]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join()
    if proc.wait() != 0:
        raise NixosRebuildError(f"{what} failed: {err.decode(errors='replace')}")
    return out.getvalue(), bytes(err)


def keep_tail(src, kept: bytearray, cap: int):
    """Read src to its end, keeping its last cap bytes in kept. nix prints its error last."""
    while chunk := src.read1(65536):
        kept += chunk
        del kept[:-cap]


def run_as_root(args: list[str], env: dict | None, what: str) -> bytes:
    """Run a nix command that fetches, as root, with the private volume hidden, and return
    its stdout. What it printed on stderr goes to the log even when it succeeds. See
    ROOT_LOCK_UNIT. `env` is download_env's, which is None for a standalone."""
    out, err = run_in_unit(ROOT_LOCK_UNIT, dict(os.environ) if env is None else env, [*OWN_PID_NAMESPACE, *args], what)
    # nix only warns here, and exits 0, when it falls back to a cached input after a
    # failed fetch.
    if err:
        log(f"{what} printed:\n{err.decode(errors='replace').rstrip()}")
    return out


def lock_flake(flake_dir, update_lockfile: bool, always: list[str] = [], env: dict | None = None):
    """Lock a generated flake as root. See run_as_root."""
    run_as_root(lock_args(flake_dir, update_lockfile, always), env, "nix flake lock")


def archive_inputs(flake_dir: Path, env: dict):
    """Copy every input flake_dir's lock pins into the store, as root. Never fails.

    An AppVM's unit builds from that lock, and nix fetches a locked git input from its
    source again unless the store holds it. The unit cannot reach a source only root can,
    such as one behind split-ssh. A failure is not fatal, since the lock may pin an input
    no nube uses: the units fetch what is missing themselves, and an AppVM that needs an
    input only root can reach fails. An archive stops at the first input it cannot fetch,
    so that also holds for the inputs after it. Root does not fetch the lock's entries one
    by one instead: those under a third-party input are that input's to choose.
    """
    try:
        run_as_root(["nix", "flake", "archive", str(flake_dir)], env, "nix flake archive")
    except (NixosRebuildError, OSError) as e:
        log(f"not every input of {flake_dir} is in the store, so the AppVMs fetch the rest themselves: {e}")


def appvm_command(args: list[str]) -> list[str]:
    """args, unable to connect to an abstract unix socket such as the X server's."""
    return [sys.executable, "-I", str(LANDLOCK), *args]


def appvm_unit_env(build_env: dict | None) -> dict:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "XDG_CACHE_HOME": "/var/tmp",
        "XDG_CONFIG_HOME": str(APPVM_BUILD_CONFIG_DIR),
    }
    if build_env is not None:
        env |= {key: build_env[key] for key in ("https_proxy", "all_proxy")}
    return env


def write_appvm_build_config(tar_dirs):
    """Let the AppVM units open the repos this switch shipped, and no other.

    Nix reads a shipped directory through libgit2, which refuses a repository not owned by
    the user opening it, and these are root's. safe.directory is how git and libgit2 are
    told otherwise. Named one by one rather than `*`, so a repository anywhere else still
    gets the check.
    """
    git_dir = APPVM_BUILD_CONFIG_DIR / "git"
    os.makedirs(git_dir, exist_ok=True)
    paths = (str(LOCAL_REPOS_DIR / tar_dir).replace("\\", "\\\\").replace('"', '\\"') for tar_dir in tar_dirs)
    # Quoted, since git reads a bare `;` or `#` as the start of a comment.
    safe = "".join(f'\tdirectory = "{path}"\n' for path in paths)
    (git_dir / "config").write_text(f"[safe]\n{safe}")


def build_appvm(flake_dir, name: str, out_link: Path, env: dict):
    """Build an AppVM in a unit, and make out_link a gc root of what it built, as root.

    /var/qixos/activation is read-only in the unit and must stay so: an AppVM that could
    write there could point a sibling's link, which that sibling switches to as root at
    boot, at a closure of its own choosing.
    """
    what = f"the build of AppVM [{name}]"
    printed, _ = run_in_unit(APPVM_UNIT, env, appvm_command([
        "nix", "build", f'{flake_dir}#nixosConfigurations."{name}".config.system.build.toplevel',
        # A unit resolving a missing input itself would build on a pin its template lacks.
        "--no-link", "--print-out-paths", "--no-update-lock-file",
    ]), what)
    # What the unit printed is the AppVM's to choose, so root takes only one built store
    # path from it. Given a flake reference, nix would fetch and evaluate it as root, and
    # given a .drv, nix-store would build it as root. Rooting any other path gains the
    # AppVM nothing, since it decides its own closure anyway.
    built = printed.decode(errors="replace").removesuffix("\n")
    if not STORE_PATH.fullmatch(built) or built.endswith(".drv"):
        raise NixosRebuildError(f"{what} printed {built[:300]!r}, which is not one built store path")
    # TODO: between the unit's exit and this, the closure has no gc root, so a collection
    # landing in that moment fails this AppVM until the next switch.
    try:
        subprocess.run(["nix-store", "--realise", built, "--add-root", str(out_link)], check=True, capture_output=True)
    except subprocess.CalledProcessError as err:
        raise NixosRebuildError(f"could not keep what {what} built: {err.stderr.decode()}")


def run_build(args, what: str, env):
    """Run a nix build as the kernel's first choice if memory runs out. Whether it did is
    for cause_of to tell."""
    try:
        subprocess.run(args, check=True, capture_output=True, preexec_fn=prefer_as_oom_victim, env=env)
    except subprocess.CalledProcessError as err:
        raise NixosRebuildError(f"{what} failed: {err.stderr.decode()}")


def activate_template():
    """Bring the running template up to the configuration it was just rebuilt to.

    So that the AppVM builds run with whatever the new configuration provides, split-ssh
    for fetching private inputs being the example. A refusal is not an error: switch
    inhibitors turn down a live activation that the next boot accepts, the builds do not
    depend on it, and an AppVM that did need it fails its own build and nothing else.
    """
    result = subprocess.run([f"{SYSTEM_PROFILE}/bin/switch-to-configuration", "test"], capture_output=True)
    if result.returncode != 0:
        log(f"could not activate the new template configuration, building the AppVMs without it: {result.stderr.decode()}")


def forget_removed_appvms(appvm_names, flake_per_appvm: bool = True):
    """Drop what was kept for AppVMs that have left the family. When the family has no
    flake per AppVM, drop every AppVM's own flake as well.

    The out-link is the only thing holding such an AppVM's closure in the store.
    """
    for kept in (APPVM_FLAKES_DIR, ACTIVATION_DIR):
        if not kept.is_dir():
            continue
        for entry in kept.iterdir():
            if entry.name not in appvm_names or (kept == APPVM_FLAKES_DIR and not flake_per_appvm):
                shutil.rmtree(entry)


def build_and_switch(protocol: ProtocolJson):
    build_env = download_env(protocol)

    if protocol.inline is None:
        lock_flake(FLAKE_DIR, protocol.update_lockfile, env=build_env)
        declared = None
    else:
        admin_lock = shipped_lock(protocol)
        declared = inputs_before_the_switch(protocol, admin_lock)
        moving = inline_inputs_to_refresh(protocol)
        if declared is not None:
            # Only the inputs the template is built with move now, also under --update. The
            # rest move after the switch.
            own = [INPUT_REALM_NAME, *template_own_inputs(protocol.inline)]
            lock_inline_flake(protocol, declared, False, own if protocol.update_lockfile else [name for name in moving if name in own], admin_lock)
        else:
            # Every other input stays at what the lock already says, until --update.
            lock_inline_flake(protocol, None, protocol.update_lockfile, moving, admin_lock)
    log(f"switching to new flake configuration at {FLAKE_DIR}/flake.nix\nThis may take a while...")
    run_build(
        # We prefer boot over switch here because sometimes we hit 'SwitchInhibitors' that disallow switching.
        # booting is safer and we will reboot the template (and standalone for now) after this anyway.
        ["nixos-rebuild", "boot", "--flake", f"{FLAKE_DIR}#template"],
        "nixos-rebuild",
        build_env,
    )
    log("built the template")

    appvms = protocol.inline.appvms if protocol.inline is not None else appvm_sources(protocol)
    forget_removed_appvms(appvms, flake_per_appvm=protocol.inline is None)
    if not appvms:
        return

    activate_template()
    template_input = locked_template_input() if protocol.inline is None else None

    if declared is not None:
        # The template's new configuration is running now, so the rest of the family's
        # inputs can be fetched. This lock adds the missing ones and moves the ones due to move.
        try:
            own = template_own_inputs(protocol.inline)
            rest = [name for name in protocol.inline.inputs if name not in own]
            # Locking adds the missing inputs by itself, so only the inputs that should move are named.
            refresh = inline_inputs_to_refresh(protocol)
            lock_inline_flake(protocol, None, False, rest if protocol.update_lockfile else [name for name in rest if name in refresh])
        except (NixosRebuildError, OSError) as e:
            log(e)
            # The template did switch, so this failure is reported as its AppVMs'.
            raise AppVmBuildError(f"the template switched but the rest of its family's inputs could not be locked, so no AppVM was built: {e}")

    if protocol.inline is not None:
        archive_inputs(Path(FLAKE_DIR), build_env)
    try:
        write_appvm_build_config(protocol.tar_dirs)
    except OSError as e:
        log(e)
        # The template did switch, so this failure is reported as its AppVMs'.
        raise AppVmBuildError(f"the template switched but its AppVMs cannot be built: {e}")
    unit_env = appvm_unit_env(build_env)

    # One nix at a time. Each evaluates a whole NixOS system, and several at once is the
    # memory peak that building them apart is meant to avoid.
    failed = []
    failures = []
    for name in sorted(appvms):
        flake_dir = Path(FLAKE_DIR) if protocol.inline is not None else APPVM_FLAKES_DIR / name
        out_link = ACTIVATION_DIR / name / "nixos"
        log(f"building AppVM [{name}] from {flake_dir}/flake.nix")
        # Only for the log: AppVMs build one at a time, so a kill while this one built was
        # this one's. cause_of decides the status from the whole switch's count.
        kills_before = oom_kills()
        try:
            if protocol.inline is None:
                generate_appvm_flake(name, appvms[name], template_input, protocol.template_flake.output)
                lock_flake(flake_dir, protocol.update_lockfile, env=build_env)
                archive_inputs(flake_dir, build_env)
            os.makedirs(out_link.parent, exist_ok=True)
            # A failed build leaves the previous out-link alone, so the AppVM keeps
            # booting the last closure that did build.
            build_appvm(flake_dir, name, out_link, unit_env)
            log(f"built AppVM [{name}]")
        except (NixosRebuildError, OSError) as e:
            log(e)
            if killed_since(kills_before):
                log(f"the kernel killed a process for memory while AppVM [{name}] built")
            failed.append(name)
            failures.append(str(e))

    if failed:
        error = AppVmBuildError(f"the template switched but these AppVMs failed to build: {', '.join(failed)}")
        # Each one's output is logged above already, so it rides along as notes for
        # cause_of rather than in the message.
        for failure in failures:
            error.add_note(failure)
        raise error


def main():
    setup_logging()
    log("qixos.Switch starting...")
    kills_before = oom_kills()
    try:
        protocol_result = read_protocol()
        # An inline family's flake is generated in build_and_switch, which locks it in two
        # steps around the template's switch.
        if protocol_result.inline is None:
            generate_template_flake(protocol_result)
        build_and_switch(protocol_result)
        log(f"successfully switched to: {FLAKE_PATH}")
    except Exception as e:
        try:
            error = cause_of(e, kills_before)
        except Exception as diagnosis:
            # Reporting the failure itself beats losing it to a check that broke.
            log(f"could not check memory, disk and network after the failure: {diagnosis}")
            error = e
        code = getattr(error, "ERROR_CODE", None)
        if code is None:
            _log.exception("UNKNOWN ERROR code: %s", error)
            sys.exit(UnknownError.ERROR_CODE)
        log(error)
        sys.exit(code)


if __name__ == "__main__":
    main()
