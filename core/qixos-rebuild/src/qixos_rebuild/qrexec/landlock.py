"""Run a command that cannot connect to an abstract unix socket outside its own sandbox.

qixos.Switch runs nix in an AppVM's unit through this. A template's X server listens on an
abstract socket and accepts any local client, and an abstract socket has no path for the
unit's settings to hide. The kernel enforces the rule on the command and everything it
starts, and it cannot be lifted.

usage: landlock.py <command> [<arg>...]

Run with the interpreter's -I and by path, so it imports nothing but the standard library.
It runs nothing when the kernel cannot enforce the rule.
"""
import ctypes
import os
import struct
import sys

# The kernel's numbers, the same on every architecture.
SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0
PR_SET_NO_NEW_PRIVS = 38

# Abstract unix sockets came with version 6.
MIN_ABI = 6


def restrict():
    libc = ctypes.CDLL(None, use_errno=True)

    def call(*args):
        result = libc.syscall(*args)
        if result < 0:
            errno = ctypes.get_errno()
            raise OSError(errno, os.strerror(errno))
        return result

    abi = libc.syscall(SYS_LANDLOCK_CREATE_RULESET, None, 0, LANDLOCK_CREATE_RULESET_VERSION)
    if abi < MIN_ABI:
        found = "no Landlock" if abi < 0 else f"Landlock version {abi}"
        raise OSError(f"the kernel has {found}, and AppVMs are built only under version {MIN_ABI} or later")

    # Neither files nor network handled, only the scope.
    ruleset = struct.pack("QQQ", 0, 0, LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET)
    fd = call(SYS_LANDLOCK_CREATE_RULESET, ctypes.create_string_buffer(ruleset, len(ruleset)), len(ruleset), 0)
    # Required before restricting. The unit has it already.
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))
    call(SYS_LANDLOCK_RESTRICT_SELF, fd, 0)
    os.close(fd)


if __name__ == "__main__":
    try:
        restrict()
    except OSError as e:
        sys.exit(f"could not keep the command off abstract unix sockets: {e}")
    os.execvp(sys.argv[1], sys.argv[1:])
