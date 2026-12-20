"""The admin, the seed template and the nix-dvm, which the realm config manages under keys
of their own.

After validation the seed template is a family with the nix-dvm as its AppVM and the admin
is a standalone, so apply, switch and relock treat them as they treat every nube. These
tests cover what is particular to the three: their names, which of them have a config,
the order they switch in, and the admin switching itself without qrexec.
"""
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from qixos_rebuild import state, switch as admin_switch
from qixos_rebuild.config import QUBES_DEFAULT, QixosConfig
from qixos_rebuild.errors import ConfigError, QubesError
from qixos_rebuild.qrexec.protocol import Flake, OomKillerError, ProtocolJson
from qixos_rebuild.relock import plan

ADMIN = "qixos-admin"
SEED = "qixos-admin-seed-template"
NIX_DVM = "qixos-admin-nix-dvm"

PINS = {"nixpkgs": "nixpkgs/nixos-unstable", "qixCore": "github:example/qixos"}
FLAKE = {"properties": {"label": "red"}, "remoteFlake": {"url": "github:example/nube", "output": "x"}}
INLINE_ADMIN = {"properties": {"label": "black"}, "inline": True, "inputs": {**PINS, "community": "github:example/community"}}


def config(**keys):
    return QixosConfig.model_validate(keys, context={"admin": ADMIN})


def test_a_realm_that_names_none_of_them_still_gets_the_nix_dvm():
    """The seed template has no config and the admin is not declared, so neither is
    switched. The nix-dvm is still an AppVM of the seed template that apply creates."""
    c = config()

    assert c.management_tag == "created-by-qixos-admin"
    assert c.seed_template.name == SEED
    assert ADMIN not in c.standalone_nubes
    seed_family = c.nube_families[SEED]
    assert not seed_family.template.configured
    nix_dvm = seed_family.app_vms[NIX_DVM]
    assert not nix_dvm.configured
    assert nix_dvm.properties.template_for_dispvms is True
    assert nix_dvm.properties.netvm == QUBES_DEFAULT
    # Nothing here has a flake to re-lock or a reason to be listed as skipped.
    assert plan(c, ".") == ({}, {}, [], {})


def test_the_seed_template_keeps_an_older_name():
    assert SEED not in config(seedTemplate={"name": "qixos-admin-base-template"}).nube_families
    assert "qixos-admin-base-template" in config(seedTemplate={"name": "qixos-admin-base-template"}).nube_families


@pytest.mark.parametrize("admin", [INLINE_ADMIN, FLAKE])
def test_an_admin_does_not_give_the_seed_template_a_config(admin):
    c = config(admin=admin)

    assert ADMIN in c.standalone_nubes
    assert not c.nube_families[SEED].template.configured


def test_the_seed_template_and_the_nix_dvm_take_configs_of_their_own():
    c = config(
        seedTemplate={"inline": True, "inputs": PINS, "properties": {"label": "gray", "memory": 4000}},
        nixDvm={"inline": True, "properties": {"label": "orange"}},
    )

    seed_family = c.nube_families[SEED]
    assert seed_family.template.inline and seed_family.template.properties.memory == 4000
    nix_dvm = seed_family.app_vms[NIX_DVM]
    assert nix_dvm.inline and nix_dvm.properties.label == "orange"
    # Nor do properties without a label cost it the one it is created with.
    assert config(nixDvm={"properties": {"memory": 500}}).nix_dvm.properties.label == "black"
    # Written properties do not cost it what makes it the nix-dvm.
    assert nix_dvm.properties.template_for_dispvms is True


def test_a_seed_template_or_admin_without_the_tag_is_not_created():
    """Both are in the config as nubes, and a nube that is not among the tagged qubes is
    one to create. For these that would clone the seed template over itself or the admin."""
    c = config(admin=FLAKE)
    app = SimpleNamespace(domains={}, local_name=ADMIN)
    with pytest.raises(QubesError, match="qvm-tags"):
        state.diff(app, c, {})
    with pytest.raises(QubesError, match=ADMIN):
        state.diff(app, c, {SEED: SimpleNamespace()})


def test_a_tagged_seed_template_and_admin_are_never_planned_for_creation(tmp_path, monkeypatch):
    """The installer made both. Only the nix-dvm is the admin's to create."""
    # The diff reads the delete-on-removal list, and creates it when it is missing.
    monkeypatch.setattr(state, "_DELETE_ON_REMOVAL_LIST_PATH", str(tmp_path / "removal-list"))
    c = config(admin=FLAKE)
    managed = {SEED: MagicMock(), ADMIN: MagicMock()}
    app = SimpleNamespace(domains=managed, local_name=ADMIN)

    changes = state.diff(app, c, managed)

    assert not changes.templatevms_to_create
    assert not changes.standalonevms_to_create
    assert list(changes.appvms_to_create) == [NIX_DVM]


def test_the_nix_dvm_cannot_stop_being_a_disposable_template():
    """relock starts its disposables from it."""
    with pytest.raises(ConfigError, match="templateForDispvms"):
        config(nixDvm={"properties": {"templateForDispvms": False}})


def test_a_nix_dvm_config_needs_a_seed_template_to_build_it():
    with pytest.raises(ConfigError, match="seed template"):
        config(nixDvm=FLAKE)


@pytest.mark.parametrize("taken", [ADMIN, SEED, NIX_DVM])
def test_no_nube_takes_one_of_their_names(taken):
    with pytest.raises(ConfigError, match=taken):
        config(standaloneNubes={taken: FLAKE})
    with pytest.raises(ConfigError, match=taken):
        config(nubeFamilies={"t": {"template": FLAKE, "appVms": {taken: FLAKE}}})


@pytest.mark.parametrize("key", ["seedTemplate", "nixDvm", "admin"])
def test_none_of_them_can_be_deleted_on_removal(key):
    """The admin is tagged like the qubes it creates, so it could be told to delete itself."""
    with pytest.raises(ConfigError, match="deleteOnRemoval"):
        config(**{key: {**FLAKE, "deleteOnRemoval": True}})


def test_the_keys_that_went_say_what_replaced_them():
    config(managementTag="created-by-qixos-admin")
    with pytest.raises(ConfigError, match="created-by-qixos-admin"):
        config(managementTag="mine")
    with pytest.raises(ConfigError, match="seedTemplate.name"):
        config(baseTemplate="qixos-admin-base-template")


@pytest.fixture
def switched(monkeypatch):
    """Run switch_templates on a config and return what happened, in order."""
    def run(c, **kwargs):
        events = []
        monkeypatch.setattr(admin_switch, "ping_template", lambda name, family, *a, **kw: events.append(("template", name, kw)))
        monkeypatch.setattr(admin_switch, "ping_standalone", lambda name, standalone, *a, **kw: events.append(("standalone", name, kw)))
        monkeypatch.setattr(admin_switch, "activate_admin", lambda: events.append(("activate",)))
        domains = {
            name: SimpleNamespace(shutdown=lambda name=name: events.append(("shutdown", name)))
            for name in [*c.nube_families, *c.standalone_nubes]
        }
        admin_switch.switch_templates(c, SimpleNamespace(domains=domains, local_name=ADMIN), "./realm#x", **kwargs)
        return events
    return run


def test_the_seed_template_switches_after_the_nubes_and_the_admin_last(switched):
    """The seed template matters least, since only a later clone reads it. The admin goes
    last because activating its new configuration can stop the run that is doing it."""
    c = config(
        admin=INLINE_ADMIN,
        seedTemplate={"inline": True, "inputs": PINS},
        nubeFamilies={"t": {"template": FLAKE, "appVms": {}}},
        standaloneNubes={"s": FLAKE},
    )

    events = switched(c)

    assert [e[:2] for e in events] == [
        ("template", "t"), ("shutdown", "t"),
        ("standalone", "s"), ("shutdown", "s"),
        ("template", SEED), ("shutdown", SEED),
        ("standalone", ADMIN), ("activate",),
    ]
    seed, admin = events[4][2], events[6][2]
    assert seed["template_nube_expr"] == "config.seedTemplate.nube"
    assert admin == {"nube_expr": "config.admin.nube", "local": True, "print_log": False}


def test_only_can_pick_the_seed_template_or_the_admin(switched):
    c = config(
        admin=INLINE_ADMIN,
        seedTemplate={"inline": True, "inputs": PINS},
        nubeFamilies={"t": {"template": FLAKE, "appVms": {}}},
        standaloneNubes={"s": FLAKE},
    )

    assert [e[:2] for e in switched(c, only=[SEED])] == [("template", SEED), ("shutdown", SEED)]
    assert [e[:2] for e in switched(c, only=[ADMIN])] == [("standalone", ADMIN), ("activate",)]


def test_a_seed_template_that_cannot_switch_does_not_keep_the_admin_from_switching(monkeypatch):
    """A seed template from before inline nubes refuses an inline config. The run still
    fails, after the admin has switched."""
    events = []

    def refuse(name, *a, **kw):
        # Not a QixosSwitchError, like a full half of what a switch can raise.
        raise OomKillerError(f"[{name}] refused")

    monkeypatch.setattr(admin_switch, "ping_template", refuse)
    monkeypatch.setattr(admin_switch, "ping_standalone", lambda name, *a, **kw: events.append(name))
    monkeypatch.setattr(admin_switch, "activate_admin", lambda: events.append("activate"))
    domains = {SEED: SimpleNamespace(shutdown=lambda: events.append("shutdown"))}

    with pytest.raises(OomKillerError, match="refused"):
        admin_switch.switch_templates(config(admin=INLINE_ADMIN, seedTemplate={"inline": True, "inputs": PINS}), SimpleNamespace(domains=domains, local_name=ADMIN), "./realm#x")

    assert events == [ADMIN, "activate"]


def test_their_own_nubes_are_read_from_their_own_keys(switched):
    c = config(seedTemplate={"inline": True, "inputs": PINS}, nixDvm={"inline": True})

    (_, _, seed), _ = switched(c)

    assert seed == {"template_nube_expr": "config.seedTemplate.nube", "appvm_nube_exprs": {NIX_DVM: "config.nixDvm.nube"}, "print_log": False}


def test_a_seed_template_without_a_config_is_neither_switched_nor_shut_down(switched):
    assert switched(config()) == []
    assert switched(config(), only=[SEED]) == []


def test_a_nix_dvm_without_a_config_is_not_among_the_appvms_built(monkeypatch):
    """It then has no closure of its own and runs the seed template's root."""
    sent = {}
    monkeypatch.setattr(admin_switch, "switch_protocol", lambda name, blob, archives, local=False, print_log=False: sent.update(blob=blob))
    c = config(seedTemplate=FLAKE)

    admin_switch.ping_template(SEED, c.nube_families[SEED], ".", False, "qixosConfigurations.x")

    assert sent["blob"].remote_appvms == {} and sent["blob"].local_appvms == {}


def test_an_inline_seed_template_does_not_build_a_nix_dvm_without_a_config(monkeypatch):
    """Otherwise the template is asked to build `config.nixDvm.nube`, which is not there."""
    sent = {}
    monkeypatch.setattr(admin_switch, "_switch_inline", lambda name, inputs, template_nube_expr, appvm_nube_exprs, *a, **kw: sent.update(appvms=appvm_nube_exprs))
    c = config(seedTemplate={"inline": True, "inputs": PINS})

    admin_switch.switch_templates(c, SimpleNamespace(domains={SEED: SimpleNamespace(shutdown=lambda: None)}, local_name=ADMIN), "./realm#x")

    assert sent["appvms"] == {}


def test_the_admin_switches_itself_without_qrexec(monkeypatch):
    """Qubes refuses a qrexec call from a qube to itself, so the admin runs the service
    qrexec would have run, as the root that dom0's policy would have made it."""
    calls = []

    def popen(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdin=open("/dev/null", "wb"), wait=lambda: 0)

    monkeypatch.setattr(subprocess, "Popen", popen)
    blob = ProtocolJson(template_flake=Flake(source="s", output="o"), remote_appvms={}, local_appvms={}, tar_dirs=[], update_lockfile=False, standalone=True)

    admin_switch.switch_protocol(ADMIN, blob, [], local=True)
    admin_switch.switch_protocol("t", blob, [])

    assert calls == [["sudo", "/etc/qubes-rpc/qixos.Switch"], ["qrexec-client-vm", "t", "qixos.Switch+"]]
