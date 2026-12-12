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
# A nix expression that is written into a generated flake unchanged.
type NixExpr = str


class Flake(BaseModel):
    source: FlakeSource
    output: Output


class FlakeAndDir(BaseModel):
    dir_name: DirName
    flake: Flake


class InlineInput(BaseModel):
    """One input of an inline family's generated flake. It is a url, or the name of a
    shipped directory that is the whole input."""
    url: str | None = None
    dir_name: DirName | None = None
    flake: bool = True
    # True for a url on a config vault's live ref, which is a tree someone edits in place.
    # The switch reads it again every time, as it does a shipped directory. Any other url
    # stays at what the lock says until --update.
    live: bool = False


class InlineNubes(BaseModel):
    """An inline family as the template receives it. It says where the realm config is and
    lists the family's inputs. For each nube it gives the nix expression that reaches the
    nube's `nube` function from `config`, which is the realm config's output being applied."""
    # The shipped directory that holds the realm config's flake.nix, and its flake.lock if
    # it has one.
    realm_dir: DirName
    # The `qixosConfigurations.<name>` being applied.
    realm_output: Output
    inputs: dict[str, InlineInput]
    # The inputs the template itself is built with, besides nixpkgs and qixCore. None
    # means all of them.
    template_uses_inputs: list[str] | None = None
    template: NixExpr
    appvms: dict[VmName, NixExpr]
    # The family's lock from the admin, as a path inside realm_dir, or None when it has
    # none. A switch from before this field drops it and keeps its own lock.
    lock: str | None = None


class ProtocolJson(BaseModel):
    # None if not local
    template_dirname: DirName | None = None
    # The template's flake, for a family built from flakes. An inline family has none.
    template_flake: Flake | None = None
    remote_appvms: dict[VmName, Flake]
    local_appvms: dict[VmName, FlakeAndDir]
    # List of dirnames in the order they are sent as tars
    tar_dirs: list[DirName]
    update_lockfile: bool
    standalone: bool = False
    # Set when the family's nubes are written in the realm config. The AppVM dicts above
    # are then empty. A v0 switch does not know this field and pydantic would drop it
    # silently, so a blob that has it is sent as v1, which an old switch refuses.
    inline: "InlineNubes | None" = None

    @model_validator(mode="after")
    def a_template_flake_or_inline(self) -> "ProtocolJson":
        if (self.template_flake is None) == (self.inline is None):
            raise ValueError("a switch has a template flake or inline nubes, one of the two")
        return self


# The versions a current qixos.Switch accepts. A blob without inline nubes is sent as v0,
# so a template with an older switch still takes it. That includes the switch that
# installs a current qixos.Switch.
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


# A lock or build failed, and its output says a download could not reach its host.
class NetworkError(Exception):
    ERROR_CODE = 19


# Something failed and the template's root volume was nearly full afterwards.
class DiskFullError(Exception):
    ERROR_CODE = 20
