"""A switch killed for memory is reported as one.

The kernel usually takes the nix build underneath `nixos-rebuild` rather than
`nixos-rebuild` itself, so the process qixos.Switch waits on exits with an ordinary
non-zero status that says nothing about memory. Reading the kernel's own count of what it
killed is what separates the two, and the distinction is the whole point: one failure
tells the reader to give the template more memory, the other tells them nothing.
"""
import subprocess

import pytest

from qixos_rebuild.qrexec import qixos_switch
from qixos_rebuild.qrexec.protocol import Flake, NixosRebuildError, OomKillerError, ProtocolJson


def runner(args, **kwargs):
    """Stands in for subprocess.run: the lock succeeds, the rebuild fails."""
    if args[0] == "nixos-rebuild":
        raise subprocess.CalledProcessError(1, args, stderr=b"build failed")
    return subprocess.CompletedProcess(args, 0, b"", b"")


def switch(monkeypatch, kills_before, kills_after):
    """Drive build_and_switch to a failed rebuild, then ask cause_of what it was, with the
    kernel's kill count known at the start of the switch and after it failed."""
    monkeypatch.setattr(qixos_switch.subprocess, "run", runner)
    # The lock, which runs in a unit, succeeds.
    monkeypatch.setattr(qixos_switch, "run_in_unit", lambda *args: (b"", b""))
    monkeypatch.setattr(qixos_switch, "oom_kills", lambda: kills_after)
    monkeypatch.setattr(qixos_switch, "disk_free", lambda: 1 << 40)
    with pytest.raises(NixosRebuildError) as failure:
        qixos_switch.build_and_switch(ProtocolJson(
            template_dirname=None,
            template_flake=Flake(source="github:example/nube", output="qixosStandaloneConfigurations.x"),
            remote_appvms={},
            local_appvms={},
            tar_dirs=[],
            update_lockfile=False,
            standalone=True,
        ))
    return qixos_switch.cause_of(failure.value, kills_before)


def test_a_kill_during_the_switch_is_an_oom(monkeypatch):
    """The case the exit status cannot show: the kernel took a child, not the parent."""
    assert isinstance(switch(monkeypatch, 7, 8), OomKillerError)


def test_a_failure_with_no_kill_is_not_an_oom(monkeypatch):
    """Otherwise every broken config would be reported as an out-of-memory."""
    assert isinstance(switch(monkeypatch, 7, 7), NixosRebuildError)


def test_a_kernel_that_will_not_say_is_not_an_oom(monkeypatch):
    assert isinstance(switch(monkeypatch, None, None), NixosRebuildError)


def test_oom_kills_reads_the_counter(tmp_path, monkeypatch):
    vmstat = tmp_path / "vmstat"
    vmstat.write_text("nr_dirty 12\noom_kill 4\npgfault 99\n")
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: vmstat.open())

    assert qixos_switch.oom_kills() == 4
