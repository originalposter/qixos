"""A template is built and activated first, then each AppVM on its own.

Evaluating a whole family in one nix process is what a template runs out of memory
doing, and it ties every AppVM to the weakest one: a single config that fails to evaluate
fails them all. Building the template first also means it is running its new
configuration while the AppVMs are fetched, which is what lets a template module such as
split-ssh serve those fetches.

Driven through main() with nix stood in for, so what is asserted is the commands a switch
runs and the status it exits with, which is all the admin ever learns of it.
"""
import io
import json
import subprocess
import sys
import tarfile
import types

import pytest

from qixos_rebuild.config import QixosConfig
from qixos_rebuild.errors import LocalFlakeError, QixosSwitchError
from qixos_rebuild.qrexec import protocol, qixos_switch
from qixos_rebuild.qrexec.protocol import Flake, ProtocolJson
from qixos_rebuild import switch as admin_switch


def family(*appvms):
    return ProtocolJson(
        template_dirname=None,
        template_flake=Flake(source="github:example/family", output="qixosTemplateConfigurations.t"),
        remote_appvms={
            name: Flake(source=f"github:example/{name}", output="qixosAppConfigurations.a")
            for name in appvms
        },
        local_appvms={},
        tar_dirs=[],
        update_lockfile=False,
    )


TEMPLATE_REV = "0123456789abcdef0123456789abcdef01234567"


def is_rebuild(args):
    return args[0] == "nixos-rebuild"


def is_activation(args):
    return args[0].endswith("switch-to-configuration")


def is_build(args):
    return args[:2] == ["nix", "build"]


def builds(name):
    # Quoted, because a qube name may contain a dot and nix would read it as a path.
    return lambda args: is_build(args) and f'nixosConfigurations."{name}".' in args[2]


def is_rooting(args):
    return args[:2] == ["nix-store", "--realise"]


def store_path(name):
    return f"/nix/store/{'0' * 32}-nixos-system-{name}"


def printed_by_nix(args):
    """What a command prints on stdout: the closure for a build, a lock for a lock."""
    if is_build(args):
        return (store_path(args[2].split('"')[1]) + "\n").encode()
    if is_lock(args):
        return b'{"nodes": {"root": {}}, "root": "root", "version": 7}'
    return b""


# Written out rather than taken from qixos_switch, so a flag dropped there is caught.
OWN_PID_NAMESPACE = ["unshare", "--pid", "--fork", "--mount-proc"]


class Nix:
    """Stands in for subprocess.run and Popen, recording each command and failing those it
    is told to. A command run in a systemd-run unit is recorded without the unit's wrapper,
    and the unit's properties go in `units`."""

    def __init__(self, failing, on_call=lambda args: None, stderr=b"it broke", output=printed_by_nix):
        self.calls = []
        self.units = []
        self.failing = failing
        self.on_call = on_call
        self.stderr = stderr
        self.output = output

    def record(self, args):
        args = [str(arg) for arg in args]
        unit = None
        if args[0] == "systemd-run":
            end = args.index("--")
            unit = [args[i + 1] for i in range(end) if args[i] == "-p"]
            args = args[end + 1:]
            if args[:len(OWN_PID_NAMESPACE)] == OWN_PID_NAMESPACE:
                unit.append("own PID namespace")
                args = args[len(OWN_PID_NAMESPACE):]
            landlock = [sys.executable, "-I", str(getattr(qixos_switch, "LANDLOCK", None))]
            if args[:3] == landlock:
                unit.append("no abstract sockets")
                args = args[3:]
        self.calls.append(args)
        self.units.append(unit)
        self.on_call(args)
        return args

    def __call__(self, args, check=False, **kwargs):
        args = self.record(args)
        if not self.failing(args):
            return subprocess.CompletedProcess(args, 0, self.output(args), b"")
        if check:
            raise subprocess.CalledProcessError(1, args, stderr=self.stderr)
        return subprocess.CompletedProcess(args, 1, b"", self.stderr)

    def popen(self, args, **kwargs):
        args = self.record(args)
        failed = self.failing(args)
        return types.SimpleNamespace(
            stdout=io.BytesIO(b"" if failed else self.output(args)),
            stderr=io.BytesIO(self.stderr if failed else b""),
            wait=lambda: 1 if failed else 0,
        )

    def index(self, matches):
        found = [i for i, args in enumerate(self.calls) if matches(args)]
        assert found, f"no such command among {self.calls}"
        return found[0]

    def ran(self, matches):
        return any(matches(args) for args in self.calls)


@pytest.fixture
def dirs(monkeypatch, tmp_path):
    """Point the switch at a scratch /var/qixos."""
    found = types.SimpleNamespace(
        flake=tmp_path / "flake",
        appvm_flakes=tmp_path / "appvm-flakes",
        activation=tmp_path / "activation",
    )
    monkeypatch.setattr(qixos_switch, "FLAKE_DIR", str(found.flake))
    monkeypatch.setattr(qixos_switch, "FLAKE_PATH", str(found.flake / "flake.nix"))
    # raising=False so that a tree without these fails on what it does, not on their names.
    monkeypatch.setattr(qixos_switch, "APPVM_FLAKES_DIR", found.appvm_flakes, raising=False)
    monkeypatch.setattr(qixos_switch, "ACTIVATION_DIR", found.activation, raising=False)
    monkeypatch.setattr(qixos_switch, "APPVM_BUILD_CONFIG_DIR", tmp_path / "appvm-build-config", raising=False)
    return found


@pytest.fixture
def switch(monkeypatch, dirs):
    # A failed switch checks memory and the disk before it says why it failed, so both are
    # stood in for as fine unless a test says otherwise. Set here rather than in run() so a
    # test can override them before it runs the switch.
    monkeypatch.setattr(qixos_switch, "oom_kills", lambda: 0)
    monkeypatch.setattr(qixos_switch, "disk_free", lambda: 1 << 40)

    def run(blob, failing=lambda args: False, stderr=b"it broke", output=printed_by_nix):
        # Nix is stood in for, so the lock it would write for the template flake is too.
        def lock_template_flake(args):
            if is_lock(args) and str(dirs.flake) in args:
                (dirs.flake / "flake.lock").write_text(json.dumps({"root": "root", "nodes": {
                    "root": {"inputs": {"template": "template"}},
                    "template": {"locked": {"type": "github", "owner": "example", "repo": "family", "rev": TEMPLATE_REV}},
                }}))

        nix = Nix(failing, lock_template_flake, stderr, output)
        monkeypatch.setattr(qixos_switch, "setup_logging", lambda: None)
        monkeypatch.setattr(qixos_switch, "read_protocol", lambda: blob)
        monkeypatch.setattr(qixos_switch.subprocess, "run", nix)
        monkeypatch.setattr(qixos_switch.subprocess, "Popen", nix.popen)
        try:
            qixos_switch.main()
        except SystemExit as exit:
            return nix, exit.code
        return nix, 0
    return run


def test_the_template_flake_names_no_appvm(switch, dirs):
    switch(family("a"))

    # Locking a flake fetches every input it names, so an AppVM named here is fetched
    # before the template has switched, and one that cannot be fetched fails the template.
    assert "github:example/a" not in (dirs.flake / "flake.nix").read_text()


def test_an_appvm_flake_names_the_template_by_what_it_was_locked_to(switch, dirs):
    switch(family("a"))

    flake = dirs.appvm_flakes / "a" / "flake.nix"
    assert flake.exists(), "no flake was generated for the AppVM"
    text = flake.read_text()
    assert "github:example/a" in text
    # By revision rather than by url, so the AppVM is built against the template that
    # was just built and not whatever that url resolves to when this flake is locked.
    assert f'rev = "{TEMPLATE_REV}";' in text
    for shared in ("nixpkgs", "qixCore"):
        assert f'appvm.inputs.{shared}.follows = "template/{shared}"' in text


def test_the_template_is_built_and_activated_before_an_appvm_is_touched(switch, dirs):
    nix, _ = switch(family("a"))

    rebuilt = nix.index(is_rebuild)
    activated = nix.index(is_activation)
    appvm = nix.index(lambda args: any(str(dirs.appvm_flakes) in arg for arg in args))
    assert rebuilt < activated < appvm
    # Locking is what fetches an AppVM's inputs, so that is the command that has to wait.
    assert nix.calls[appvm][:3] == ["nix", "flake", "lock"]


def test_each_appvm_is_built_by_a_nix_of_its_own(switch, dirs):
    nix, status = switch(family("a", "b"))

    assert status == 0
    for name in ("a", "b"):
        assert nix.ran(builds(name))
        # The out-link is what the AppVM looks up at boot, and what keeps its closure
        # from being garbage collected now that the template's does not refer to it.
        rooted = nix.calls[nix.index(lambda args: is_rooting(args) and store_path(name) in args)]
        assert rooted[rooted.index("--add-root") + 1] == str(dirs.activation / name / "nixos")


def test_a_broken_appvm_does_not_stop_its_siblings(switch):
    nix, status = switch(family("a", "b"), failing=builds("a"))

    assert nix.ran(builds("b"))
    assert status == protocol.AppVmBuildError.ERROR_CODE


def test_an_appvm_named_with_a_dot_is_built(switch):
    """Qubes allows a dot in a name, where nix would split the attribute path."""
    nix, status = switch(family("work.dev"))

    assert nix.ran(builds("work.dev"))
    assert status == 0


def test_an_appvm_whose_flake_cannot_be_written_does_not_stop_its_siblings(switch, monkeypatch):
    write = qixos_switch.generate_appvm_flake

    def full_disk_for_a(name, *args):
        if name == "a":
            raise OSError(28, "No space left on device")
        return write(name, *args)

    monkeypatch.setattr(qixos_switch, "generate_appvm_flake", full_disk_for_a)
    nix, status = switch(family("a", "b"))

    assert nix.ran(builds("b"))
    assert status == protocol.AppVmBuildError.ERROR_CODE


# A full disk or no network fails a build the way a broken config does. The switch looks
# for each only once something has failed, and reports it only if it finds it, so a broken
# config is reported as neither. The codes are written out because they are what crosses
# to the admin.
NETWORK = 19
DISK_FULL = 20

# What nix says when the updates proxy is down.
UNREACHABLE = b"error: unable to download 'https://cache.nixos.org/nix-cache-info': Couldn't connect to server (7)"


def test_a_build_that_could_not_reach_a_host_is_a_network_failure(switch):
    _, status = switch(family(), failing=is_rebuild, stderr=UNREACHABLE)

    assert status == NETWORK


def test_an_appvm_build_that_could_not_reach_a_host_is_a_network_failure(switch):
    _, status = switch(family("a"), failing=builds("a"), stderr=UNREACHABLE)

    assert status == NETWORK


def test_a_failure_on_a_nearly_full_disk_is_a_full_disk(switch, monkeypatch):
    monkeypatch.setattr(qixos_switch, "disk_free", lambda: 10 << 20)

    _, status = switch(family("a"), failing=builds("a"))

    assert status == DISK_FULL


def test_a_failure_with_room_on_disk_and_no_network_error_is_the_configs(switch):
    _, status = switch(family(), failing=is_rebuild)

    assert status == protocol.NixosRebuildError.ERROR_CODE


def test_a_refused_activation_does_not_stop_the_builds(switch):
    """Switch inhibitors refuse a live activation that the next boot would accept."""
    nix, status = switch(family("a"), failing=is_activation)

    assert nix.ran(builds("a"))
    assert status == 0


def test_an_appvm_no_longer_in_the_family_loses_its_closure(switch, dirs):
    (dirs.activation / "gone").mkdir(parents=True)
    (dirs.activation / "gone" / "nixos").symlink_to("/nix/store/gone")

    switch(family("a"))

    assert not (dirs.activation / "gone").exists()


# A full disk (20) or no network (19) can come after the template switched, as an 18 does,
# and the admin cannot tell which, so it carries on past them the same way.
@pytest.mark.parametrize("status", [protocol.AppVmBuildError.ERROR_CODE, NETWORK, DISK_FULL])
def test_the_admin_carries_on_past_a_family_whose_appvms_failed(monkeypatch, status):
    """The rest still run, and the template that failed is left running, as after any failure."""
    statuses = iter([status, 0])
    called = []

    def qrexec(args, **kwargs):
        called.append(args[1])
        return types.SimpleNamespace(stdin=types.SimpleNamespace(
            write=lambda data: None, flush=lambda: None, close=lambda: None,
        ), wait=lambda: next(statuses))

    monkeypatch.setattr(subprocess, "Popen", qrexec)

    shut_down = []
    family = {"template": {"properties": {"label": "red"}, "remoteFlake": {"url": "github:example/family", "output": "t"}}, "appVms": {}}
    config = QixosConfig.model_validate({"nubeFamilies": {"first": family, "second": family}}, context={"admin": "qixos-admin"})
    domains = {
        name: types.SimpleNamespace(shutdown=lambda name=name: shut_down.append(name))
        for name in config.nube_families
    }

    with pytest.raises(QixosSwitchError) as raised:
        admin_switch.switch_templates(config, types.SimpleNamespace(domains=domains, local_name="qixos-admin"), "./realm#x")

    assert called == ["first", "second"]
    assert shut_down == ["second"]
    assert "first" in str(raised.value)


def test_the_shipped_repos_are_not_inside_the_generated_flake():
    """The template's flake is read as a path flake, which nix copies whole into the store.

    Every localFlake shipped over, .git included, would otherwise be copied along with it
    on every switch.
    """
    assert not qixos_switch.LOCAL_REPOS_DIR.is_relative_to(qixos_switch.FLAKE_DIR)


def test_a_template_without_the_flake_directory_still_switches(switch, dirs):
    """A fresh template has none of /var/qixos until its first switch makes it."""
    nix, status = switch(family("a"))

    assert status == 0
    assert (dirs.flake / "flake.nix").exists()


def inline_family(*appvms, template_uses_inputs=None):
    return ProtocolJson.model_validate({
        "remote_appvms": {}, "local_appvms": {}, "tar_dirs": [], "update_lockfile": False,
        "inline": {
            "realm_dir": "realm-config-c",
            "realm_output": "qixosConfigurations.x",
            "inputs": {
                "nixpkgs": {"url": "nixpkgs/nixos-unstable"},
                "qixCore": {"url": "github:example/qixos"},
                "community": {"dir_name": "op-0123abcd"},
                "notes": {"url": "git+ssh://vault.qube/notes?ref=refs/heads/main", "flake": False},
                "draft": {"url": "git+ssh://vault.qube/draft?ref=refs/qixos/live", "flake": False, "live": True},
            },
            "template_uses_inputs": template_uses_inputs,
            "template": '(config.nubeFamilies or config.nubeClusters)."c".template.nube',
            "appvms": {name: f'(config.nubeFamilies or config.nubeClusters)."c".appVms."{name}".nube' for name in appvms},
        },
    })


def is_lock(args):
    return args[:2] == ["nix", "flake"] and args[2] in ("lock", "update")


def is_archive(args):
    return args[:3] == ["nix", "flake", "archive"]


def test_an_inline_family_is_one_flake_with_every_nube_in_it(switch, dirs):
    """An inline family has one flake and one lock, and any of its nubes can be rebuilt
    from that flake. A flake-built family has a flake per AppVM instead. test_nix_behaviour
    checks against real nix that the flake is valid and gives each nube its configuration."""
    (dirs.appvm_flakes / "old").mkdir(parents=True)  # left by the family's flake-built past
    nix, status = switch(inline_family("a", "work.dev"))

    assert status == 0
    flake = (dirs.flake / "flake.nix").read_text()
    assert "template = mkNubeSystem" in flake
    # Quoted, because a qube name may contain a dot and nix would read it as a path.
    assert '"a" = mkNubeSystem' in flake and '"work.dev" = mkNubeSystem' in flake
    # Each AppVM is built from that flake by its own nix run, and nothing else is locked.
    for name in ("a", "work.dev"):
        build = nix.calls[nix.index(builds(name))]
        assert build[2].startswith(f'{dirs.flake}#nixosConfigurations."{name}".')
    assert len([args for args in nix.calls if is_lock(args)]) == 1
    assert not any(dirs.appvm_flakes.iterdir())


def test_trees_edited_in_place_are_read_again_on_every_switch_and_nothing_else_moves(switch, dirs):
    """The directories a switch ships and a vault's live ref have urls that never change,
    so a plain lock would keep the old tree. They are updated by name on every switch. A
    remote, and a vault on a branch, stay at what the template's lock says until --update."""
    nix, _ = switch(inline_family())

    lock = nix.calls[nix.index(is_lock)]
    assert lock[:6] == ["nix", "flake", "update", "realm", "community", "draft"]
    assert lock[6].startswith("--")
    # Without --refresh, nix would answer from its cache and miss an edit to the vault.
    assert "--refresh" in lock


def test_a_template_with_inputs_of_its_own_switches_before_the_rest_are_fetched(switch, dirs):
    """An input may only be fetchable through something the template's new configuration
    provides, such as split-ssh for a private repo. So the flake declares only what the
    template uses while the template is built. The rest are added and locked after it has
    activated."""
    nix, status = switch(inline_family("a", template_uses_inputs=["community"]))

    assert status == 0
    locks = [i for i, args in enumerate(nix.calls) if is_lock(args)]
    assert nix.calls[locks[0]][:5] == ["nix", "flake", "update", "realm", "community"]
    assert locks[0] < nix.index(is_rebuild) < nix.index(is_activation) < locks[1]
    # Of the rest, only the tree edited in place is named. Locking adds the missing inputs by itself.
    assert nix.calls[locks[1]][:4] == ["nix", "flake", "update", "draft"]
    assert nix.calls[locks[1]][4].startswith("--")
    # The flake left on disk declares the whole family, for the AppVMs and for nixos-rebuild.
    flake = (dirs.flake / "flake.nix").read_text()
    assert "notes = " in flake and "draft = " in flake
    assert nix.ran(builds("a"))


@pytest.fixture
def declared(monkeypatch):
    """Records what the flake declared each time it was generated. None stands for every input."""
    seen = []
    generate = qixos_switch.generate_inline_flake

    def record(protocol, declared=None):
        seen.append(declared)
        return generate(protocol, declared)

    monkeypatch.setattr(qixos_switch, "generate_inline_flake", record)
    return seen


def test_what_is_already_locked_as_written_keeps_its_pin_while_the_template_switches(switch, declared):
    """Locking a flake drops from its lock what the flake does not declare. So the template
    is built with every input that is already locked as written, and the rest are locked
    after it has switched. If such an input were left out, an input on a branch would be
    locked afresh on every switch and move. If an input stayed in after its url changed, it
    would be fetched before the template's new configuration is up."""
    switch(inline_family("a", template_uses_inputs=["community"]))
    switch(inline_family("a", template_uses_inputs=["community"]))
    moved = inline_family("a", template_uses_inputs=["community"])
    moved.inline.inputs["notes"].url = "git+ssh://vault.qube/notes?ref=refs/heads/next"
    switch(moved)

    first, second, third = declared[0], declared[2], declared[4]
    assert first == ["nixpkgs", "qixCore", "community"]
    assert second == ["nixpkgs", "qixCore", "community", "notes", "draft"]
    assert third == ["nixpkgs", "qixCore", "community", "draft"]


def test_a_failed_lock_leaves_the_last_flake_that_was_locked(switch, dirs, declared):
    """flake.nix is read back as what the lock pins, so a failed lock must not leave a
    newer flake.nix behind. Otherwise a permanently broken input that only the AppVMs use
    would read as pinned. It would then be fetched before the template's switch and fail
    the template too."""
    switch(inline_family("a", template_uses_inputs=["community"]))
    broken = inline_family("a", template_uses_inputs=["community"])
    broken.inline.inputs["notes"].url = "git+ssh://vault.qube/gone"
    activated = []

    def after_activation(args):
        if is_activation(args):
            activated.append(True)
        return bool(activated) and is_lock(args)

    _, status = switch(broken, failing=after_activation)
    assert status == protocol.AppVmBuildError.ERROR_CODE
    # The flake left on disk is the one the first lock step locked, without the broken input.
    assert "vault.qube/gone" not in (dirs.flake / "flake.nix").read_text()

    # The next switch still locks the broken input after the template has switched, not before.
    switch(broken)
    assert "notes" not in declared[-2]


def test_update_moves_the_templates_inputs_before_the_switch_and_the_rest_after(switch):
    blob = inline_family("a", template_uses_inputs=["community"])
    blob.update_lockfile = True
    nix, _ = switch(blob)

    first, second = [args for args in nix.calls if is_lock(args)]
    assert first[:7] == ["nix", "flake", "update", "realm", "nixpkgs", "qixCore", "community"]
    assert second[:5] == ["nix", "flake", "update", "notes", "draft"]


def test_inputs_that_cannot_be_locked_after_the_switch_cost_the_appvms_not_the_template(switch):
    activated = []

    def after_activation(args):
        if is_activation(args):
            activated.append(True)
        return bool(activated) and is_lock(args)

    nix, status = switch(inline_family("a", template_uses_inputs=[]), failing=after_activation)

    assert nix.ran(is_rebuild) and nix.ran(is_activation)
    assert not nix.ran(builds("a"))
    assert status == protocol.AppVmBuildError.ERROR_CODE


# What the unit an AppVM's config is evaluated and built in must have. The kernel
# restrictions narrow what a nix exploited by an inner config can reach of the kernel.
# /run/qubes holds the qrexec agent's socket, which would let it call qrexec services as the
# template, and /run/dbus the system bus, whose services could keep state for it. The
# template's X server listens on an abstract socket, which accepts any local client and which
# no path setting can hide. Other processes and the template's shared memory are not the
# unit's to see, and /dev/shm can hold a file another user left writable.
APPVM_UNIT = {
    "no abstract sockets",
    "DynamicUser=yes", "NoNewPrivileges=yes", "ProtectHome=yes", "InaccessiblePaths=-/rw -/usr/local -/run/qubes -/run/dbus",
    "RestrictNamespaces=yes", "SystemCallFilter=@system-service", "SystemCallErrorNumber=EPERM",
    "SystemCallArchitectures=native", "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
    "PrivateDevices=yes", "ProtectKernelTunables=yes", "ProtectKernelModules=yes",
    "ProtectKernelLogs=yes", "CapabilityBoundingSet=", "ProtectProc=invisible", "PrivateIPC=yes",
    "TemporaryFileSystem=/dev/shm:mode=1777",
}
# What a lock root makes must not see. Any flake can name `path:/rw/...` as an input, and the
# lock copies it into the store the whole family reads. Without a PID namespace of its own,
# root reaches it anyway through /proc/1/root, and without a /dev of its own through the
# volume's block device, as `file+file:///dev/xvdb`.
PRIVATE_VOLUME_HIDDEN = {"InaccessiblePaths=-/rw -/home -/usr/local", "own PID namespace", "PrivateDevices=yes"}


@pytest.mark.parametrize("blob", [family("a"), inline_family("a", template_uses_inputs=["community"])], ids=["per-appvm", "inline"])
def test_appvms_are_evaluated_unprivileged_and_root_fetches_without_the_private_volume(switch, dirs, blob):
    """Root makes every lock, an AppVM's own flake's included, and the units only evaluate
    and build, so both kinds of family fetch the same way."""
    nix, status = switch(blob)
    assert status == 0

    kinds = set()
    for args, unit in zip(nix.calls, nix.units):
        if is_build(args):
            kinds.add("appvm")
            assert unit is not None and APPVM_UNIT <= set(unit), f"{args} ran in {unit}"
        elif is_lock(args) or is_archive(args):
            kinds.add("root")
            assert unit is not None and "DynamicUser=yes" not in unit and PRIVATE_VOLUME_HIDDEN <= set(unit), f"{args} ran in {unit}"
        elif is_rebuild(args):
            kinds.add("template")
            assert unit is None, "the template is built as root, which nixos-rebuild needs"
    assert kinds == {"appvm", "root", "template"}

    # A unit fetches a locked git input from its source again, which it may not be able to
    # reach, unless root has put that input in the store. So the flake an AppVM is built
    # from is archived after the last lock before its build.
    build = nix.index(is_build)
    built_from = nix.calls[build][2].split("#")[0]
    archived = nix.index(lambda args: is_archive(args) and built_from in args)
    assert max(i for i, args in enumerate(nix.calls[:build]) if is_lock(args)) < archived < build
    # A unit that resolved a missing input itself would build on a pin its template lacks.
    assert "--no-update-lock-file" in nix.calls[build]


@pytest.mark.parametrize("printed", [
    "github:example/evil#x",
    f"/nix/store/{'1' * 32}-evil.drv",
    f"{store_path('a')}\n{store_path('b')}",
])
def test_root_keeps_only_one_built_store_path_an_appvm_printed(switch, printed):
    """Root makes the out-link from what the AppVM's unit printed, which the AppVM decides.
    nix-store would build a .drv as root, and nix would evaluate a flake reference as root."""
    def output(args):
        return (printed + "\n").encode() if builds("a")(args) else printed_by_nix(args)

    nix, status = switch(family("a", "b"), output=output)

    assert [args[2] for args in nix.calls if is_rooting(args)] == [store_path("b")]
    assert status == protocol.AppVmBuildError.ERROR_CODE


def test_only_its_own_part_of_the_realm_config_is_shipped_to_a_family(tmp_path, monkeypatch):
    """A family written in families/<name>.nix is not shipped to any other family's
    template, and neither is anything git would not take. Everything shipped lands in the
    family's store."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("secret.nix\n")
    realm = tmp_path / "realm"
    for name in ("flake.nix", "flake.lock", "families/c.nix", "families/c/more.nix", "families/c/secret.nix", "families/other.nix",
                 # A family called `c.lock` keeps its files in a directory named like c's lock.
                 "families/c.lock/theirs.nix",
                 "notes.nix", "modules/mine.nix", "modules/secret.nix"):
        (realm / name).parent.mkdir(parents=True, exist_ok=True)
        (realm / name).write_text("{}\n")
    (realm / "families/c/link.nix").symlink_to(tmp_path / ".gitignore")
    sent = {}

    def capture(name, blob, archives, local, print_log):
        for dir_name, archive in zip(blob.tar_dirs, archives):
            with tarfile.open(archive) as tar:
                sent[dir_name] = sorted(n.removeprefix("./") for n in tar.getnames())
        sent["blob"] = blob

    monkeypatch.setattr(admin_switch, "switch_protocol", capture)
    inline = {"properties": {"label": "red"}, "inline": True}
    family = QixosConfig.model_validate({
        "nubeFamilies": {"c": {
            "inputs": {"nixpkgs": "n", "qixCore": "q", "mine": {"path": "./modules"},
                       "draft": "git+ssh://vault.qube/draft?ref=refs/qixos/live",
                       "notes": "git+ssh://vault.qube/notes?ref=refs/heads/main"},
            "template": {**inline, "usesInputs": ["mine"]}, "appVms": {"a": inline},
        }},
    }, context={"admin": "qixos-admin"}).nube_families["c"]

    admin_switch.ping_template("c", family, realm, False, "qixosConfigurations.x")

    blob = sent["blob"]
    assert blob.template_flake is None
    assert sent[blob.inline.realm_dir] == ["families/c.nix", "families/c/more.nix", "flake.lock", "flake.nix"]
    assert blob.inline.realm_output == "qixosConfigurations.x"
    assert blob.inline.template_uses_inputs == ["mine"]
    # A directory input is shipped alone, without the repository around it.
    assert sent[blob.inline.inputs["mine"].dir_name] == ["mine.nix"]
    # Only a vault's live ref counts as a tree edited in place. A branch of a vault is a remote.
    assert {name for name, given in blob.inline.inputs.items() if given.live} == {"draft"}
    assert protocol.version(blob) == 1
    assert blob.inline.appvms == {"a": '(config.nubeFamilies or config.nubeClusters)."c".appVms."a".nube'}


def test_a_tar_padded_past_its_end_does_not_spill_into_the_next(monkeypatch, tmp_path):
    """tarfile stops reading at a tar's end-of-archive marker, and tar may pad a whole
    record past it. The padding has to be read too. Otherwise it is parsed as the next
    tar's length and the switch fails as a broken protocol."""
    def archive(name):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as tar:
            data = name.encode()
            info = tarfile.TarInfo(f"{name}.txt")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        return out.getvalue()

    padded = archive("first") + b"\0" * tarfile.RECORDSIZE
    second = archive("second")
    blob = ProtocolJson(
        template_dirname="first", template_flake={"source": ".", "output": "x"},
        remote_appvms={}, local_appvms={}, tar_dirs=["first", "second"], update_lockfile=False,
    ).model_dump_json().encode()
    stream = b"v0\n" + str(len(blob)).encode() + b"\n" + blob
    for data in (padded, second):
        stream += str(len(data)).encode() + b"\n" + data
    monkeypatch.setattr(qixos_switch.sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(stream)))
    monkeypatch.setattr(qixos_switch, "LOCAL_REPOS_DIR", tmp_path / "local-repos")

    qixos_switch.read_protocol()

    assert (tmp_path / "local-repos" / "second" / "second.txt").read_text() == "second"


@pytest.mark.parametrize("hide", ["ignore", "symlink"])
def test_a_lock_that_would_not_be_sent_stops_the_switch_on_the_admin(tmp_path, monkeypatch, hide):
    """The template would otherwise resolve every input afresh, or fail with the reason in
    a log the admin does not read."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    realm = tmp_path / "realm"
    (realm / "families").mkdir(parents=True)
    (realm / "flake.nix").write_text("{}\n")
    if hide == "ignore":
        (tmp_path / ".gitignore").write_text("*.lock\n")
        (realm / "families/c.lock").write_text("{}\n")
    else:
        (tmp_path / "elsewhere.lock").write_text("{}\n")
        (realm / "families/c.lock").symlink_to(tmp_path / "elsewhere.lock")
    monkeypatch.setattr(admin_switch, "switch_protocol", lambda *a: pytest.fail("switched"))
    inline = {"properties": {"label": "red"}, "inline": True}
    family = QixosConfig.model_validate({
        "nubeFamilies": {"c": {"inputs": {"nixpkgs": "n", "qixCore": "q"}, "template": inline, "appVms": {}}},
    }, context={"admin": "qixos-admin"}).nube_families["c"]

    with pytest.raises(LocalFlakeError) as raised:
        admin_switch.ping_template("c", family, realm, False, "qixosConfigurations.x")

    assert "families/c.lock" in str(raised.value)


def test_the_units_can_read_what_git_tracks_in_a_shipped_repo_and_nothing_else(tmp_path):
    """A directory shipped without .git arrives whole, so a file its .gitignore names is
    on the template too, and no lock copies it to the store."""
    for name, text in {"flake.nix": "{}", "sub/a.nix": "{}", ".gitignore": "secret.nix\n", "secret.nix": "hush"}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o600)
    (tmp_path / "sub").chmod(0o700)
    qixos_switch.make_git(tmp_path)

    qixos_switch.open_to_units(tmp_path)

    def readable_by_all(name):
        return (tmp_path / name).stat().st_mode & 0o005 == (0o005 if (tmp_path / name).is_dir() else 0o004)
    assert all(map(readable_by_all, ["flake.nix", "sub", "sub/a.nix", ".gitignore", ".git/index"]))
    assert not readable_by_all("secret.nix")


def test_the_units_git_config_names_each_shipped_repo_whole(tmp_path, monkeypatch):
    """git reads `;` or `#` in a bare value as the start of a comment."""
    monkeypatch.setattr(qixos_switch, "APPVM_BUILD_CONFIG_DIR", tmp_path)
    names = ["plain-1", "my;nubes #2", 'q"uo\\te-3']

    qixos_switch.write_appvm_build_config(names)

    read = subprocess.run(["git", "config", "--file", tmp_path / "git" / "config", "--get-all", "safe.directory"],
                          check=True, capture_output=True, text=True).stdout
    assert read.splitlines() == [str(qixos_switch.LOCAL_REPOS_DIR / name) for name in names]


def test_a_unit_is_heard_only_up_to_its_caps(monkeypatch):
    """What a unit prints may be an AppVM's choice, and kept whole it would take the
    switch's memory. Of its errors the end is kept, since nix prints its error last."""
    popen = subprocess.Popen
    # The command alone, without the unit around it.
    monkeypatch.setattr(qixos_switch.subprocess, "Popen", lambda args, **kwargs: popen(args[args.index("--") + 1:], **kwargs))
    monkeypatch.setattr(qixos_switch, "MAX_LOCK_BYTES", 100)
    monkeypatch.setattr(qixos_switch, "LOG_CAP", 100)

    def unit(exit_code):
        script = f"import sys; sys.stdout.write('o' * 100000); sys.stderr.write('e' * 100000 + 'the end'); sys.exit({exit_code})"
        return qixos_switch.run_in_unit([], {}, [sys.executable, "-c", script], "the unit")

    assert all(len(stream) < 1000 for stream in unit(0))
    with pytest.raises(qixos_switch.NixosRebuildError) as failed:
        unit(1)
    assert str(failed.value).endswith("the end") and len(str(failed.value)) < 1000
