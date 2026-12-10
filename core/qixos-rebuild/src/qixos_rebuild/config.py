from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit
import re
import subprocess
from .errors import ConfigError, NixError
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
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
    # AppVMConfig refuses this below and a cluster's root size is the template's.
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
    # The nube's config is written in the outer config itself, as the function under the
    # nube's `nube` attribute. The admin never calls it: OUTER_PROJECTION drops it and
    # leaves this flag in its place.
    inline: bool = False

    @model_validator(mode="after")
    def exactly_one_flake(self) -> "VmConfigMixin":
        if self.inline:
            if self.remote_flake or self.local_flake:
                raise ConfigError("a nube with `nube` set is configured inline and takes no flakes")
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
                "resized. Put the root size on the cluster's template instead."
            )
        return self


class TemplateVMConfig(VmConfigMixin):
    # For an inline cluster: the cluster inputs the template's own `nube` uses. The
    # template then fetches only these, and nixpkgs and qixCore, before it switches, and
    # the cluster's other inputs after, when what its new configuration provides is
    # running. Unset, it fetches every input first.
    uses_inputs: list[str] | None = None


class ClusterInput(CamelModel):
    """One flake input of a cluster's inline nubes: a url, or a directory on the admin
    that is shipped like a localFlake. Written as a bare string, it is a url."""
    url: str | None = None
    path: Path | None = None
    flake: bool = True

    @model_validator(mode="before")
    @classmethod
    def a_string_is_a_url(cls, v):
        return {"url": v} if isinstance(v, str) else v

    @model_validator(mode="after")
    def url_or_path(self) -> "ClusterInput":
        if (self.url is None) == (self.path is None):
            raise ConfigError("a cluster input is a url, or a { path = ...; }, and not both")
        return self


# What an inline nube is built with, so every inline cluster names them.
PINS = ("nixpkgs", "qixCore")
# Taken by the generated flake itself.
RESERVED_INPUTS = ("self", "outer")


# An input's name is written into the generated flake as a nix identifier.
_INPUT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_'-]*$")


def check_inline_inputs(what: str, inline: bool, inputs: dict[str, ClusterInput]):
    if not inline:
        # Refused rather than ignored: it reads like it pins the cluster and would do nothing.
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
    # A standalone is a cluster of one.
    inputs: dict[str, ClusterInput] = {}

    @model_validator(mode="after")
    def inline_names_its_pins(self) -> "StandaloneVMConfig":
        check_inline_inputs("a standalone", self.inline, self.inputs)
        return self


class NubeClusterConfig(CamelModel):
    app_vms: dict[str, AppVMConfig]
    template: TemplateVMConfig
    inputs: dict[str, ClusterInput] = {}

    @model_validator(mode="after")
    def inline_or_not_as_one(self) -> "NubeClusterConfig":
        # An inline template is what pins nixpkgs and qixCore for inline AppVMs, and a
        # flake template is what flake AppVMs follow, so a cluster is one or the other.
        if any(vm.inline != self.template.inline for vm in self.app_vms.values()):
            raise ConfigError("a cluster's template and AppVMs are either all inline (`nube`) or all built from flakes")
        check_inline_inputs("a cluster", self.template.inline, self.inputs)
        # An inline cluster's nubes are one flake's nixosConfigurations, and the template's
        # is called `template`.
        if self.template.inline and "template" in self.app_vms:
            raise ConfigError("an AppVM of a cluster configured inline cannot be called `template`")
        if self.template.uses_inputs is not None:
            if not self.template.inline:
                raise ConfigError("a template's `usesInputs` say which of its cluster's inputs its `nube` uses, and this template is built from a flake")
            unknown = [name for name in self.template.uses_inputs if name not in self.inputs]
            if unknown:
                raise ConfigError(f"a template's `usesInputs` name what its cluster's `inputs` do not have: {', '.join(unknown)}")
        return self


class QixosConfig(CamelModel):
    nube_clusters: dict[str, NubeClusterConfig] = {}
    standalone_nubes: dict[str, StandaloneVMConfig] = {}
    management_tag: str
    base_template: str


# Applied to the outer config before it is serialised, so that the admin never sees a
# nube's configuration.
#
# A nube configured inline has a function under `nube`. A function cannot be serialised,
# and must not be called here: calling it is evaluating the nube. So the whole config is
# walked, and wherever an attribute set has a `nube` it is removed uncalled and
# `inline = true` put beside where it was, which is all the admin learns of it. An `inline`
# the config wrote itself is removed first, so the flag only ever means "had a `nube`".
#
# Everything else passes through as it is. A cluster's `inputs` are strings, so they are
# data here and nothing they name is fetched.
OUTER_PROJECTION = '''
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


# A config vault's worktree as it is now, which the vault snapshots under this ref when
# it is fetched.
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
    """The outer config's url and its output, `qixosConfigurations.` added if left out."""
    try:
        url, output = flake.rsplit('#', 1)
    except ValueError as e:
        raise NixError("flake url must contain a #") from e
    if not output.startswith("qixosConfigurations"):
        output = "qixosConfigurations." + output
    return url, output


def eval_config(flake: str) -> QixosConfig:
    url, output = split_flake_argument(flake)

    command = ["nix", "eval", f"{url}#{output}", "--refresh", "--json", "--apply", OUTER_PROJECTION]

    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        raise NixError(f"could not evaluate flake: {e.stderr}") from e

    qixos_config = QixosConfig.model_validate_json(result.stdout)
    return qixos_config
