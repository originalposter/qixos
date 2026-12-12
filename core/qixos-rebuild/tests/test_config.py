"""Invariants VmProperties enforces before anything is written to qubes."""
import json
import os
import subprocess

import pytest

from qixos_rebuild.config import (
    REALM_PROJECTION,
    AppVMConfig,
    NubeFamilyConfig,
    QixosConfig,
    StandaloneVMConfig,
    TemplateVMConfig,
    VmProperties,
    Volumes,
)
from pydantic import ValidationError

from qixos_rebuild.errors import ConfigError


def props(**kwargs):
    return VmProperties.model_validate({"label": "red", **kwargs})


def test_memory_above_maxmem_is_refused():
    """qubes takes both writes in any order and only bites at VM start."""
    with pytest.raises(ConfigError):
        props(memory=8000, maxmem=4000)


@pytest.mark.parametrize("kwargs", [
    {"memory": 600, "maxmem": 4000},
    {"memory": 600, "maxmem": 0},      # 0 disables ballooning, it is not a ceiling
    {"memory": 600},                   # maxmem unmanaged
    {"maxmem": 400},                   # memory unmanaged
    {"memory": 600, "maxmem": 600},    # equal is fine
])
def test_workable_combinations_are_accepted(kwargs):
    assert props(**kwargs) is not None


def test_an_unknown_property_is_refused():
    """A misspelled or not-yet-supported property, which pydantic would otherwise drop."""
    with pytest.raises(ValidationError):
        props(memroy=600)


@pytest.mark.parametrize("spelling", ["providesNetwork", "provides_network"])
def test_both_spellings_of_a_field_are_still_accepted(spelling):
    """populate_by_name makes these names rather than extras, so forbid does not bite."""
    assert props(**{spelling: True}).provides_network is True


def volumes(**kwargs):
    return Volumes.model_validate(kwargs)


@pytest.mark.parametrize("written,expected", [
    ("20 GiB", 20 * 1024 ** 3),
    ("20GiB", 20 * 1024 ** 3),
    ("20 gib", 20 * 1024 ** 3),
    ("20 GB", 20 * 1000 ** 3),      # decimal and binary units are not the same size
    ("3 MiB", 3 * 1024 ** 2),
    ("1.5 GiB", 1536 * 1024 ** 2),  # qubes takes bytes, so a fraction of a unit is fine
])
def test_a_size_is_read_as_bytes(written, expected):
    assert volumes(root=written).root == expected


@pytest.mark.parametrize("written", [
    "20",           # bytes would be a typo for something a billion times smaller
    20,             # what a nix config writing `root = 20;` sends
    20.5,
    "20 furlongs",
    "GiB",
    "",
    "20 GiB extra",
])
def test_an_unreadable_size_is_refused(written):
    with pytest.raises(ConfigError):
        volumes(root=written)


def test_an_explicit_null_leaves_the_volume_unmanaged():
    """What the nix config sends for a volume it mentions but does not size."""
    assert volumes(root=None).root is None


def test_an_unset_volume_is_unmanaged():
    assert volumes(root="20 GiB").private is None
    assert volumes().root is None


def nube(cls, **volume_sizes):
    return cls.model_validate({
        "properties": {"label": "red"},
        "volumes": volume_sizes,
        "remoteFlake": {"url": "github:example/nube", "output": "qixosAppConfigurations.x"},
    })


def test_an_appvm_cannot_set_a_root_size():
    """Its root is a snapshot of its template's, which qubes will not resize."""
    with pytest.raises(ConfigError):
        nube(AppVMConfig, root="20 GiB")


@pytest.mark.parametrize("cls", [TemplateVMConfig, StandaloneVMConfig])
def test_a_template_or_standalone_can(cls):
    assert nube(cls, root="20 GiB").volumes.root == 20 * 1024 ** 3


def test_an_appvm_can_still_set_a_private_size():
    assert nube(AppVMConfig, private="3 GiB").volumes.private == 3 * 1024 ** 3


INLINE = {"properties": {"label": "red"}, "inline": True}
PINS = {"nixpkgs": "nixpkgs/nixos-unstable", "qixCore": "github:example/qixos"}


def test_the_admin_reads_an_inline_nube_without_calling_it(tmp_path):
    """The projection is all that keeps the admin from evaluating a nube's configuration.

    Each `nube` here throws when it is forced. The evaluation must still give the properties.
    """
    realm = """
      {
        managementTag = "t";
        baseTemplate = "b";
        nubeFamilies.c = {
          inputs = { nixpkgs = "nixpkgs/nixos-unstable"; qixCore = { path = "core"; }; };
          template = { properties.label = "black"; nube = throw "the template's nube was forced"; };
          appVms.a = { properties.label = "orange"; nube = throw "an AppVM's nube was forced"; };
        };
        standaloneNubes.s = { properties.label = "green"; inputs = { }; nube = throw "a standalone's nube was forced"; };
        # `inline` is not the config's to set.
        standaloneNubes.flake = { properties.label = "green"; inline = true; remoteFlake = { url = "u"; output = "o"; }; };
        # The other spelling of each key is as valid, and must not gain a second one.
        nube_families.snake = {
          template = { properties.label = "black"; nube = throw "forced"; };
          app_vms.b = { properties.label = "black"; nube = throw "forced"; };
        };
      }
    """
    result = subprocess.run(
        ["nix", "eval", "--extra-experimental-features", "nix-command", "--store", "dummy://",
         "--json", "--expr", f"({REALM_PROJECTION}) ({realm})"],
        capture_output=True, text=True, env={**os.environ, "HOME": str(tmp_path), "NIX_STATE_DIR": str(tmp_path / "state")},
    )
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    family = config["nubeFamilies"]["c"]
    assert family["template"] == {"properties": {"label": "black"}, "inline": True}
    assert family["appVms"]["a"] == {"properties": {"label": "orange"}, "inline": True}
    assert family["inputs"]["qixCore"] == {"path": "core"}
    assert config["standaloneNubes"]["s"]["inline"] is True
    assert "inline" not in config["standaloneNubes"]["flake"]
    assert config["nube_families"]["snake"] == {
        "template": {"properties": {"label": "black"}, "inline": True},
        "app_vms": {"b": {"properties": {"label": "black"}, "inline": True}},
    }
    assert "standalone_nubes" not in config


def test_an_inline_nube_takes_no_flakes():
    with pytest.raises(ConfigError):
        AppVMConfig.model_validate({**INLINE, "remoteFlake": {"url": "github:example/x", "output": "o"}})
    assert AppVMConfig.model_validate(INLINE).inline


def test_a_family_is_all_inline_or_all_flakes():
    """Inline AppVMs take nixpkgs and qixCore from their family's inputs, and flake AppVMs
    follow their template's flake. Neither kind has a pin in the other kind of family."""
    with pytest.raises(ConfigError):
        NubeFamilyConfig.model_validate({"inputs": PINS, "template": INLINE, "appVms": {"a": nube(AppVMConfig).model_dump()}})


@pytest.mark.parametrize("inputs", [
    {"nixpkgs": "nixpkgs/nixos-unstable"},              # no core to build with
    {**PINS, "realm": "github:example/realm"},          # the generated flake's own input
    {**PINS, "nixos-25.11": "nixpkgs/nixos-25.11"},     # written into the flake as an identifier
])
def test_an_inline_families_inputs_are_checked(inputs):
    with pytest.raises(ConfigError):
        NubeFamilyConfig.model_validate({"inputs": inputs, "template": INLINE, "appVms": {}})
    with pytest.raises(ConfigError):
        StandaloneVMConfig.model_validate({**INLINE, "inputs": inputs})


def test_inputs_on_a_family_built_from_flakes_are_refused():
    """Such inputs read like the family's pins and would do nothing."""
    flake_nube = nube(TemplateVMConfig).model_dump()
    with pytest.raises(ConfigError):
        NubeFamilyConfig.model_validate({"inputs": PINS, "template": flake_nube, "appVms": {}})


def test_a_templates_inputs_are_some_of_its_families():
    """`usesInputs` names the family inputs the template itself uses, so that it can switch
    before the others are fetched."""
    def family(template):
        return NubeFamilyConfig.model_validate({"inputs": {**PINS, "community": "github:example/community"}, "template": template, "appVms": {}})

    assert family({**INLINE, "usesInputs": ["community"]}).template.uses_inputs == ["community"]
    assert family(INLINE).template.uses_inputs is None
    with pytest.raises(ConfigError):
        family({**INLINE, "usesInputs": ["comunity"]})
    with pytest.raises(ConfigError):
        NubeFamilyConfig.model_validate({"template": {**nube(TemplateVMConfig).model_dump(), "uses_inputs": []}, "appVms": {}})


def test_an_inline_appvm_cannot_take_the_templates_name_in_the_flake():
    with pytest.raises(ConfigError):
        NubeFamilyConfig.model_validate({"inputs": PINS, "template": INLINE, "appVms": {"template": INLINE}})


@pytest.mark.parametrize("old_name", ["nubeClusters", "nube_clusters"])
def test_families_can_still_be_written_under_their_old_name(old_name):
    family = {"template": {"properties": {"label": "red"}, "remoteFlake": {"url": "u", "output": "o"}}, "appVms": {}}
    base = {"managementTag": "t", "baseTemplate": "b"}

    assert list(QixosConfig.model_validate({**base, old_name: {"old": family}}).nube_families) == ["old"]
    with pytest.raises(ConfigError):
        QixosConfig.model_validate({**base, old_name: {"old": family}, "nubeFamilies": {"new": family}})
