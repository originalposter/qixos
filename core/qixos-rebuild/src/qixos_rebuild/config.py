from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit
import re
import subprocess
from .errors import ConfigError, NixError
from typing import ClassVar
from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator, model_validator
from pydantic.alias_generators import to_camel


# Values a config can give a property in place of a qube name. Both are translated at the
# write boundary rather than passed through: QUBES_DEFAULT becomes qubesadmin.DEFAULT, and
# QUBES_NONE becomes None. A qube actually named "default" or "none" is unreferenceable,
# which is the price of spelling these in the same field as the name.
QUBES_DEFAULT = "default"
QUBES_NONE = "none"


class CamelModel(BaseModel):
    # extra="forbid" so an unknown key is an error rather than a silent drop: a misspelled
    # property, or one this qixos does not know yet, otherwise leaves a config that
    # quietly does less than it says. Both spellings of a field stay valid, since
    # populate_by_name makes them names rather than extras.
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class VmProperties(CamelModel):
    # Order is the order `apply` reconciles them in. Only netvm cares: it is skipped by
    # the generic loop and handled separately, because setting it can require starting
    # the qube it names.
    label: str
    memory: int | None = None
    maxmem: int | None = None
    vcpus: int | None = None
    autostart: bool | None = None
    include_in_backups: bool | None = None
    qrexec_timeout: int | None = None
    shutdown_timeout: int | None = None
    provides_network: bool | None = None
    template_for_dispvms: bool | None = None
    # After template_for_dispvms: qubes refuses a defaultDispvm whose target does not
    # carry that flag, and the target may be getting it in this same reconcile.
    default_dispvm: str | None = None
    # Three states, like every other property here: unset means qixos does not manage it,
    # QUBES_DEFAULT means the qubes default, QUBES_NONE means no network at all.
    netvm: str | None = None

    @field_validator("netvm", mode="before")
    @classmethod
    def empty_string_means_none(cls, v):
        return QUBES_NONE if v == "" else v

    @model_validator(mode="after")
    def memory_fits_under_maxmem(self) -> "VmProperties":
        # qubes takes either write in any order and only bites at VM start, so the config
        # is the last place this can be caught with a sentence rather than with a qube
        # that will not boot. maxmem 0 disables ballooning and is not a ceiling.
        if self.memory is not None and self.maxmem not in (None, 0) and self.memory > self.maxmem:
            raise ConfigError(
                f"memory {self.memory} is above maxmem {self.maxmem}, so this qube "
                "could not balloon down to its own starting size"
            )
        return self


_SIZE_UNITS = {
    "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4,
    "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3, "tb": 1000 ** 4,
}

_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]+)\s*$")


def _parse_size(v: object) -> int | None:
    """Bytes from a size like "20 GiB".

    A number is refused rather than read as bytes, whether the config writes it as one or
    quotes it. Nobody sizing a disk means bytes, so the one config that would be taken
    literally is a typo for something a billion times smaller than it looks.

    None is the volume being unmanaged, which is not this function's business.
    """
    if v is None:
        return None
    match = _SIZE.match(v) if isinstance(v, str) else None
    if match is None or match.group(2).lower() not in _SIZE_UNITS:
        raise ConfigError(
            f"could not read {v!r} as a size. Write a number and a unit, like "
            f"'20 GiB', using one of: {', '.join(sorted(_SIZE_UNITS))}"
        )
    return int(float(match.group(1)) * _SIZE_UNITS[match.group(2).lower()])


class Volumes(CamelModel):
    """Sizes qixos keeps a VM's volumes at or above.

    A volume left unset is not managed. Both are floors rather than exact sizes: qubes
    rounds an allocation up to the pool's own granularity, and only growth is supported
    anyway.
    """
    # An AppVM's root is a snapshot of its template's, which qubes will not resize, so
    # AppVMConfig refuses this below and a family's root size is the template's.
    root: int | None = None
    private: int | None = None

    _to_bytes = field_validator("root", "private", mode="before")(_parse_size)


class LocalFlake(CamelModel):
    path: Path
    output: str
    copy_dir: Path | None = None


class RemoteFlake(CamelModel):
    url: str
    output: str


# We prefer inheritance rather than composition because
# it cleanly lets us deserialize in a flat manner.
class VmConfigMixin(CamelModel):
    delete_on_removal: bool = False
    rename_from: str | None = None
    properties: VmProperties
    volumes: Volumes = Volumes()
    remote_flake: RemoteFlake | None = None
    local_flake: LocalFlake | None = None
    # True when the nube is configured by a `nube` function in the realm config.
    # REALM_PROJECTION removes that function uncalled and sets this flag in its place.
    inline: bool = False

    # Only the seed template and the nix-dvm can go without a config. Such a qube is
    # created and reconciled like any other, and no switch builds anything for it.
    needs_config: ClassVar[bool] = True

    @property
    def configured(self) -> bool:
        return self.inline or self.remote_flake is not None or self.local_flake is not None

    @model_validator(mode="after")
    def exactly_one_flake(self) -> "VmConfigMixin":
        if self.inline:
            if self.remote_flake or self.local_flake:
                raise ConfigError("a nube with `nube` set is configured inline and takes no flakes")
            return self
        if not self.configured and not self.needs_config:
            return self
        if self.remote_flake is None and self.local_flake is None:
            raise ConfigError("exactly one of remoteFlake or localFlake must be set")
        if self.remote_flake is not None and self.local_flake is not None:
            raise ConfigError("only one of remoteFlake or localFlake can be set")
        return self


class AppVMConfig(VmConfigMixin):
    @model_validator(mode="after")
    def no_root_volume(self) -> "AppVMConfig":
        # Refused rather than ignored: qubes rejects the resize, and a line that reads
        # like it sets the root size while doing nothing is worse than an error.
        if self.volumes.root is not None:
            raise ConfigError(
                "an AppVM's root volume is a snapshot of its template's and cannot be "
                "resized. Put the root size on the family's template instead."
            )
        return self


class TemplateVMConfig(VmConfigMixin):
    # Only for an inline family. These are the family inputs the template's own `nube`
    # uses. The template fetches them, nixpkgs and qixCore before it switches. It fetches
    # the family's other inputs after its new configuration is running. When this is
    # unset, it fetches every input before it switches.
    uses_inputs: list[str] | None = None


class FamilyInput(CamelModel):
    """One flake input of an inline family. It is a url, or a directory on the admin that
    is shipped to the template. A bare string is a url."""
    url: str | None = None
    path: Path | None = None
    flake: bool = True

    @model_validator(mode="before")
    @classmethod
    def a_string_is_a_url(cls, v):
        return {"url": v} if isinstance(v, str) else v

    @model_validator(mode="after")
    def url_or_path(self) -> "FamilyInput":
        if (self.url is None) == (self.path is None):
            raise ConfigError("a family input is a url, or a { path = ...; }, and not both")
        return self


# Every inline nube is built with these two, so an inline family must name them.
PINS = ("nixpkgs", "qixCore")
# The generated flake uses these names itself.
RESERVED_INPUTS = ("self", "realm")


# An input's name is written into the generated flake as a nix identifier.
_INPUT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_'-]*$")


def check_inline_inputs(what: str, inline: bool, inputs: dict[str, FamilyInput]):
    if not inline:
        # These are refused, because they read like the family's pins and would do nothing.
        if inputs:
            raise ConfigError(f"{what} has `inputs` but is built from flakes, which bring their own. `inputs` are for nubes configured with `nube`")
        return
    odd = [name for name in inputs if not _INPUT_NAME.match(name)]
    if odd:
        raise ConfigError(f"{what} has inputs whose names are not nix identifiers: {', '.join(odd)}")
    missing = [name for name in PINS if name not in inputs]
    if missing:
        raise ConfigError(f"{what} is configured inline, so its `inputs` must name {' and '.join(missing)}")
    reserved = [name for name in RESERVED_INPUTS if name in inputs]
    if reserved:
        raise ConfigError(f"{what} cannot name an input {' or '.join(reserved)}")


class StandaloneVMConfig(VmConfigMixin):
    # A standalone is a family of one.
    inputs: dict[str, FamilyInput] = {}

    @model_validator(mode="after")
    def inline_names_its_pins(self) -> "StandaloneVMConfig":
        check_inline_inputs("a standalone", self.inline, self.inputs)
        return self


class NubeFamilyConfig(CamelModel):
    app_vms: dict[str, AppVMConfig]
    template: TemplateVMConfig
    inputs: dict[str, FamilyInput] = {}

    @model_validator(mode="after")
    def inline_or_not_as_one(self) -> "NubeFamilyConfig":
        # Inline AppVMs take nixpkgs and qixCore from the family's inputs, and flake AppVMs
        # follow their template's flake. A family therefore cannot mix the two.
        if any(vm.inline != self.template.inline for vm in self.app_vms.values() if vm.configured):
            raise ConfigError("a family's template and AppVMs are either all inline (`nube`) or all built from flakes")
        check_inline_inputs("a family", self.template.inline, self.inputs)
        # The generated flake holds every nube of the family, and it names the template's
        # nixosConfiguration `template`.
        if self.template.inline and "template" in self.app_vms:
            raise ConfigError("an AppVM of a family configured inline cannot be called `template`")
        if self.template.uses_inputs is not None:
            if not self.template.inline:
                raise ConfigError("a template's `usesInputs` say which of its family's inputs its `nube` uses, and this template is built from a flake")
            unknown = [name for name in self.template.uses_inputs if name not in self.inputs]
            if unknown:
                raise ConfigError(f"a template's `usesInputs` name what its family's `inputs` do not have: {', '.join(unknown)}")
        return self


class BuiltInNubeProperties(VmProperties):
    # The seed template exists before any config names it, so its label is only managed
    # when the config gives one. The nix-dvm has a label to fall back on.
    label: str | None = None


class SeedTemplateConfig(TemplateVMConfig):
    """The template every new template and standalone is cloned from. The installer makes
    it, so qixos never creates it."""
    needs_config: ClassVar[bool] = False
    # `<admin>-seed-template` when unset.
    name: str | None = None
    properties: BuiltInNubeProperties = BuiltInNubeProperties()
    # As a family's: the seed template and the nix-dvm are a family.
    inputs: dict[str, FamilyInput] = {}


def nix_dvm_name(admin: str) -> str:
    return f"{admin}-nix-dvm"


class NixDvmConfig(AppVMConfig):
    """`<admin>-nix-dvm`, the AppVM of the seed template that `relock`'s disposables are
    started from. Without a config of its own it runs the seed template's root."""
    needs_config: ClassVar[bool] = False
    properties: BuiltInNubeProperties = BuiltInNubeProperties()

    @model_validator(mode="after")
    def is_a_networked_disposable_template(self) -> "NixDvmConfig":
        # These are what it is for, so a config that writes other properties keeps them. A
        # copy, because the default above is one object.
        given = self.properties
        if given.template_for_dispvms is False:
            raise ConfigError("`nixDvm` cannot set `templateForDispvms = false`: `relock` starts its disposables from the nix-dvm")
        self.properties = given.model_copy(update={
            "label": given.label or "black",
            "template_for_dispvms": True,
            "netvm": given.netvm or QUBES_DEFAULT,
        })
        return self


class QixosConfig(CamelModel):
    nube_families: dict[str, NubeFamilyConfig] = {}
    standalone_nubes: dict[str, StandaloneVMConfig] = {}
    # The built-in nubes, which a realm has without declaring them. `built_in_nubes` below
    # adds them to the two dicts above, as a family and a standalone.
    seed_template: SeedTemplateConfig = SeedTemplateConfig()
    nix_dvm: NixDvmConfig = NixDvmConfig()
    # The admin is switched only when it is declared.
    admin: StandaloneVMConfig | None = None
    # Always `created-by-<admin>` once validated, the tag dom0 puts on what the admin creates.
    management_tag: str | None = None

    @model_validator(mode="before")
    @classmethod
    def families_were_called_clusters(cls, v):
        # `nubeClusters` is the name families had before, and a config may still use it.
        # FAMILIES_EXPR reads the same two names on the template.
        old = [key for key in ("nubeClusters", "nube_clusters") if isinstance(v, dict) and key in v]
        if old:
            if len(old) > 1 or "nubeFamilies" in v or "nube_families" in v:
                raise ConfigError("a config has `nubeFamilies` or its old name `nubeClusters`, and not both")
            v = {key: value for key, value in v.items() if key != old[0]} | {"nubeFamilies": v[old[0]]}
        return v

    @model_validator(mode="before")
    @classmethod
    def base_template_is_the_seed_template(cls, v):
        if isinstance(v, dict) and ("baseTemplate" in v or "base_template" in v):
            raise ConfigError("`baseTemplate` is now `seedTemplate.name`, and can be left out when the qube is called <admin>-seed-template")
        return v

    @model_validator(mode="after")
    def built_in_nubes(self, info: ValidationInfo) -> "QixosConfig":
        """Add the seed template's family and the admin to the nubes of the config.

        The admin's name comes with the validation context. It is the name of the qube
        this runs in, which the config does not know.
        """
        admin = info.context["admin"]

        tag = f"created-by-{admin}"
        if self.management_tag not in (None, tag):
            raise ConfigError(f"`managementTag` is always {tag}, the tag dom0 puts on every qube [{admin}] creates. Remove it from the config")
        self.management_tag = tag

        seed = self.seed_template
        seed.name = seed.name or f"{admin}-seed-template"
        nix_dvm = nix_dvm_name(admin)
        declared = set(self.standalone_nubes) | set(self.nube_families) | {
            name for family in self.nube_families.values() for name in family.app_vms
        }
        for name in (admin, seed.name, nix_dvm):
            if name in declared:
                raise ConfigError(f"no nube can be called {name}: that is the admin, its seed template or its nix-dvm, which are configured under `admin`, `seedTemplate` and `nixDvm`")

        # The admin carries its own tag, so it would be deleting itself.
        if seed.delete_on_removal or self.nix_dvm.delete_on_removal or (self.admin is not None and self.admin.delete_on_removal):
            raise ConfigError("`deleteOnRemoval` cannot be set on `seedTemplate`, `nixDvm` or `admin`")

        template, inputs = seed, seed.inputs
        if not seed.configured:
            if inputs:
                raise ConfigError("`seedTemplate` has `inputs` and no `nube` to build with them")
            if self.admin is not None and self.admin.inline:
                # The default: core alone, at the admin's own pins. switch_templates
                # supplies the nube, which the realm config does not have.
                template = seed.model_copy(update={"inline": True})
                inputs = {pin: self.admin.inputs[pin] for pin in PINS}
        if self.nix_dvm.configured and not template.configured:
            raise ConfigError("`nixDvm` has a config, which the seed template builds, and the seed template has none. Give `seedTemplate` a config, or declare an inline `admin`, whose pins the seed template then defaults to")

        self.nube_families[seed.name] = NubeFamilyConfig(template=template, app_vms={nix_dvm: self.nix_dvm}, inputs=inputs)
        if self.admin is not None:
            self.standalone_nubes[admin] = self.admin
        return self


# The nix expression for a config's families, whichever of the two names it uses. `config`
# is the realm config's output as the template evaluates it, which no validator has seen.
FAMILIES_EXPR = "(config.nubeFamilies or config.nubeClusters)"


# eval_config applies this to the realm config before nix serialises it. It keeps the
# admin from evaluating a nube's configuration.
#
# An inline nube has a function under `nube`, and calling that function would evaluate
# the nube. The walk removes every `nube` attribute without calling it and sets
# `inline = true` beside it. It first removes any `inline` the config wrote itself, so the
# flag always means that the attribute set had a `nube`.
#
# Everything else passes through unchanged. A family's `inputs` are strings, so the admin
# fetches nothing they name.
REALM_PROJECTION = '''
config:
let
  walk = value:
    if builtins.isAttrs value then
      builtins.mapAttrs (_: walk) (removeAttrs value [ "nube" "inline" ])
      // (if value ? nube then { inline = true; } else { })
    else if builtins.isList value then
      map walk value
    else
      value;
in
walk config
'''


# A config vault snapshots its worktree under this ref each time it is fetched.
LIVE_REF = "refs/qixos/live"


def _query(query: str) -> dict[str, str]:
    # The first of a repeated key, and `+` left as it is, both as nix reads a url.
    params: dict[str, str] = {}
    for part in query.split("&"):
        key, _, value = part.partition("=")
        params.setdefault(unquote(key), unquote(value))
    return params


def live_vault_flake(flake_url: str) -> tuple[str, str, str] | str:
    """(vault, repo, dir) for the url of a flake in a config vault's live ref, or why it is not one."""
    url = urlsplit(flake_url)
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


def split_flake_argument(flake: str) -> tuple[str, str]:
    """Split the flake argument into the realm config's url and its output. The output
    gets `qixosConfigurations.` in front when it lacks it."""
    try:
        url, output = flake.rsplit('#', 1)
    except ValueError as e:
        raise NixError("flake url must contain a #") from e
    if not output.startswith("qixosConfigurations"):
        output = "qixosConfigurations." + output
    return url, output


def eval_config(flake: str, admin: str) -> QixosConfig:
    url, output = split_flake_argument(flake)

    command = ["nix", "eval", f"{url}#{output}", "--refresh", "--json", "--apply", REALM_PROJECTION]

    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        raise NixError(f"could not evaluate flake: {e.stderr}") from e

    qixos_config = QixosConfig.model_validate_json(result.stdout, context={"admin": admin})
    return qixos_config
