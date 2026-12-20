"""qixos.Switch is a one-way channel: nothing the template writes reaches the admin.

A template evaluates and builds the inner configs of every AppVM in its family, and those
are not trusted (desiderata 3). The exit status is the only thing the admin is meant to
learn from a switch, so the service's stdout, which is the one stream qrexec connects back
to the caller, is closed rather than inherited.

The handle below refuses to be read from, so a switch_protocol that reached for the far
side fails here naming what it touched instead of passing against a mock that happened to
provide it.
"""
import contextlib
import io
import json
import logging
import subprocess
import sys
import types

import pytest

from qixos_rebuild.errors import QixosSwitchError
from qixos_rebuild.qrexec import protocol
from qixos_rebuild.qrexec.protocol import Flake, ProtocolJson, SWITCH_LOG_PATH
from qixos_rebuild.qrexec.lock_flakes import LOG_CAP
from qixos_rebuild.switch import switch_protocol

BLOB = ProtocolJson(
    template_dirname=None,
    template_flake=Flake(source="github:example/nube", output="qixosTemplateConfigurations.x"),
    remote_appvms={},
    local_appvms={},
    tar_dirs=[],
    update_lockfile=False,
)


class Stdin(io.BytesIO):
    """A BytesIO that remembers being closed but keeps what was written, so a test can read it back."""

    def __init__(self):
        super().__init__()
        self.was_closed = False

    def close(self):
        self.was_closed = True

    @property
    def closed(self):
        return self.was_closed


class Handle:
    """Stands in for the Popen handle, answering only stdin and wait."""

    def __init__(self, returncode):
        self.accessed = set()
        self._stdin = Stdin()
        self._returncode = returncode

    def __getattr__(self, name):
        self.accessed.add(name)
        if name == "stdin":
            return self._stdin
        if name == "wait":
            return lambda: self._returncode
        raise AssertionError(
            f"switch_protocol touched {name!r} on the qrexec handle. The exit status is "
            "the only thing the admin may learn from a template."
        )


class FakeQrexec:
    """Records how qrexec-client-vm was opened, and hands back a Handle."""

    def __init__(self, returncode):
        self.handle = Handle(returncode)
        self.args = None
        self.kwargs = None

    def __call__(self, args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        return self.handle


@pytest.fixture
def qrexec(monkeypatch):
    def install(returncode=0):
        fake = FakeQrexec(returncode)
        monkeypatch.setattr(subprocess, "Popen", fake)
        return fake
    return install


def test_both_service_streams_are_closed(qrexec):
    fake = qrexec()

    switch_protocol("test-template", BLOB, [])

    # qrexec carries both: MSG_DATA_STDOUT and MSG_DATA_STDERR (qrexec.h), and
    # qrexec-client-vm has --filter-escape-chars-stderr because what arrives there is the
    # remote's, not its own.
    for stream in ("stdout", "stderr"):
        assert fake.kwargs.get(stream) is subprocess.DEVNULL, (
            f"the template's {stream} is inherited, so whatever it writes there lands on "
            "the admin's terminal"
        )


def test_a_templates_log_is_printed_filtered_and_capped_when_asked(qrexec, monkeypatch):
    fake = qrexec()
    fake.handle.stderr = io.BytesIO(b"x" * (LOG_CAP + 1000))
    printed = io.BytesIO()
    monkeypatch.setattr(sys, "stderr", types.SimpleNamespace(buffer=printed))

    switch_protocol("test-template", BLOB, [], print_log=True)

    # What a template writes is text from a qube that builds configs the admin does not
    # trust, so it must not reach a terminal with its escape sequences.
    assert fake.args == ["qrexec-client-vm", "--filter-escape-chars-stderr", "test-template", "qixos.Switch+"]
    assert fake.kwargs.get("stdout") is subprocess.DEVNULL
    assert printed.getvalue().startswith(b"x" * LOG_CAP)
    assert len(printed.getvalue()) < LOG_CAP + 1000


def test_nothing_but_the_exit_status_is_read(qrexec):
    fake = qrexec()

    switch_protocol("test-template", BLOB, [])

    # stdin is the outbound half of the protocol. wait is the exit status. Nothing else on
    # that handle is a channel the admin is allowed to have.
    assert fake.handle.accessed == {"stdin", "wait"}


@pytest.mark.parametrize("returncode", [0, 1])
def test_the_log_path_is_announced_either_way(qrexec, caplog, returncode):
    qrexec(returncode)

    # Announced before the call, so a switch that fails, hangs or is interrupted has said
    # it too. The service's own output never crosses, so this is the only account of it.
    with caplog.at_level(logging.INFO), contextlib.suppress(QixosSwitchError):
        switch_protocol("test-template", BLOB, [])

    assert SWITCH_LOG_PATH in caplog.text


def test_a_failed_switch_raises(qrexec):
    qrexec(returncode=1)

    with pytest.raises(QixosSwitchError) as raised:
        switch_protocol("test-template", BLOB, [])

    assert "test-template" in str(raised.value)


def test_a_clean_switch_returns(qrexec):
    qrexec(returncode=0)

    switch_protocol("test-template", BLOB, [])


def test_error_codes_survive_a_process_exit():
    """Every protocol code has to fit in the 8 bits an exit status gets.

    The status is the only thing that crosses from the template, so a code that truncates
    arrives as a different number and matches the wrong branch, or none.
    """
    codes = {
        cls.__name__: cls.ERROR_CODE
        for cls in vars(protocol).values()
        if isinstance(cls, type) and issubclass(cls, Exception) and hasattr(cls, "ERROR_CODE")
    }
    assert codes, "no protocol errors found, so this test proves nothing"

    for name, code in codes.items():
        assert code == code & 0xFF, f"{name} is {code}, which exits as {code & 0xFF}"
        # 125 and 126 are qrexec-client-vm's own, 128+n is a signal, 127 is the shell's.
        assert code not in (125, 126, 127) and code < 128, f"{name} collides at {code}"

    assert len(set(codes.values())) == len(codes), f"duplicate codes: {codes}"


# BLOB as the switch of a family whose nubes are written in the realm config.
INLINE_BLOB = ProtocolJson(
    remote_appvms={}, local_appvms={}, tar_dirs=[], update_lockfile=False,
    inline=protocol.InlineNubes(
        realm_dir="realm-config-c", realm_output="qixosConfigurations.x",
        inputs={"nixpkgs": protocol.InlineInput(url="n"), "qixCore": protocol.InlineInput(url="q")},
        template='config.nubeFamilies."c".template.nube', appvms={},
    ),
)


def sent_version(handle):
    version, length, rest = handle._stdin.getvalue().split(b"\n", 2)
    assert json.loads(rest[:int(length)])
    return version


def test_only_an_inline_family_is_sent_as_v1(qrexec):
    """An old switch drops a field it does not know. It would then try to build a template
    flake, which an inline family does not have. Sending v1 makes it refuse instead.
    Everything else still goes as v0, so an old switch takes every switch that does not
    need a new one. That includes the switch that installs the new one."""
    for blob, version in ((BLOB, b"v0"), (INLINE_BLOB, b"v1")):
        fake = qrexec()
        switch_protocol("test-template", blob, [])
        assert sent_version(fake.handle) == version


class RefusingStdin(Stdin):
    """Behaves like the admin's end of the pipe after the service has exited on the version
    line. Every further write fails, and so does the close that flushes."""

    def write(self, data):
        if self.getvalue():
            raise BrokenPipeError(32, "Broken pipe")
        return super().write(data)

    def close(self):
        # Raises only once, because the interpreter closes a BytesIO again when it collects it.
        if self.getvalue() and not self.was_closed:
            self.was_closed = True
            raise BrokenPipeError(32, "Broken pipe")
        super().close()


def test_a_template_refusing_v1_is_told_what_to_do(qrexec, tmp_path):
    """An old switch exits 12 right after the version line, while the admin still has the
    blob and a tar to write. Those writes fail, and the exit status says why."""
    fake = qrexec(returncode=protocol.VersionNotSupportedError.ERROR_CODE)
    fake.handle._stdin = RefusingStdin()
    archive = tmp_path / "realm.tar"
    archive.write_bytes(b"x" * 100_000)

    with pytest.raises(QixosSwitchError) as raised:
        switch_protocol("test-template", INLINE_BLOB, [archive])

    assert "inline nubes" in str(raised.value)


def test_an_exit_0_after_an_incomplete_send_is_not_a_switch(qrexec, tmp_path):
    """A service that stopped reading did not switch to what was sent, whatever it exited."""
    fake = qrexec(returncode=0)
    fake.handle._stdin = RefusingStdin()
    archive = tmp_path / "realm.tar"
    archive.write_bytes(b"x" * 100_000)

    with pytest.raises(QixosSwitchError):
        switch_protocol("test-template", INLINE_BLOB, [archive])
