import logging
import time

from pydantic import BaseModel, model_validator

# Where qixos.Switch logs on the template. Shared because the admin cannot read that log
# but has to be able to say where it is.
SWITCH_LOG_PATH = "/var/qixos/switch.log"
SWITCH_LOG_TAG = "qixos.Switch"


class SinceLast(logging.Filter):
    """Gives each record a `since_last`: how long ago the one before it was logged.

    A switch is a few long steps with a line either side of each, so this is how long the
    step took. Here because both ends of the switch log with it.
    """

    def __init__(self):
        super().__init__()
        self.last = time.monotonic()

    def filter(self, record):
        now = time.monotonic()
        record.since_last = f"+{now - self.last:.0f}s"
        self.last = now
        return True


# If a FlakePath is local it MUST be relative to the tarred directory root
type FlakeSource = str
type VmName = str
type DirName = str
type Output = str
# A nix expression, written into a generated flake as it is.
type NixExpr = str


class Flake(BaseModel):
    source: FlakeSource
    output: Output


class FlakeAndDir(BaseModel):
    dir_name: DirName
    flake: Flake


class InlineInput(BaseModel):
    """One input of an inline cluster's generated flakes: a url, or a shipped dir that is
    the input whole."""
    url: str | None = None
    dir_name: DirName | None = None
    flake: bool = True
    # A url that names a tree someone edits in place, a config vault's live ref: read
    # again on every switch, as a shipped dir is, where any other url holds until --update.
    live: bool = False


class InlineNubes(BaseModel):
    """An inline cluster: where the outer config is, its inputs, and for each nube the nix
    expression that reaches its `nube` function from `config`, the outer config's applied
    output."""
    # The shipped dir holding the outer config's flake.nix, and its lock if it has one.
    outer_dir: DirName
    # The `qixosConfigurations.<name>` being applied.
    outer_output: Output
    inputs: dict[str, InlineInput]
    # The inputs the template itself is built with, beside nixpkgs and qixCore. None for
    # all of them.
    template_uses_inputs: list[str] | None = None
    template: NixExpr
    appvms: dict[VmName, NixExpr]


class ProtocolJson(BaseModel):
    # None if not local
    template_dirname: DirName | None = None
    # The template's flake, for a cluster built from flakes. An inline cluster has none.
    template_flake: Flake | None = None
    remote_appvms: dict[VmName, Flake]
    local_appvms: dict[VmName, FlakeAndDir]
    # List of dirnames in the order they are sent as tars
    tar_dirs: list[DirName]
    update_lockfile: bool
    standalone: bool = False
    # v1. Set when the cluster's nubes are written in the outer config, and the AppVM
    # dicts above are then empty. A v0 switch does not know the field and pydantic would
    # drop it, so a blob that has it goes as v1 and an old switch refuses it.
    inline: "InlineNubes | None" = None

    @model_validator(mode="after")
    def a_template_flake_or_inline(self) -> "ProtocolJson":
        if (self.template_flake is None) == (self.inline is None):
            raise ValueError("a switch has a template flake or inline nubes, one of the two")
        return self


# What a current qixos.Switch takes. A blob without inline nubes is a v0 blob and is sent
# as one, so a template whose switch predates v1 keeps taking every other switch, among
# them the one that installs a current switch.
VERSIONS = (0, 1)


def version(blob: ProtocolJson) -> int:
    return 1 if blob.inline is not None else 0


# Exit statuses are 8 bits, so anything at or above 256 is truncated on the way out and
# arrives as something else. 125, 126 and 128+n are qrexec's and the shell's, so these stay
# below that. The status is the only thing that crosses from the template, so it has to
# survive the trip.

# For the catch-all in qixos_switch.main
class UnknownError(Exception):
    ERROR_CODE = 10


class BreakingProtocolError(Exception):
    ERROR_CODE = 11


class VersionNotSupportedError(Exception):
    ERROR_CODE = 12


class UntarError(Exception):
    ERROR_CODE = 13


class MissingAttributeError(Exception):
    ERROR_CODE = 14


class NixosRebuildError(Exception):
    ERROR_CODE = 15


class MakeGitError(Exception):
    ERROR_CODE = 16


class OomKillerError(Exception):
    ERROR_CODE = 17


# The template itself switched. Which AppVMs did not build is in the template's log.
class AppVmBuildError(Exception):
    ERROR_CODE = 18
