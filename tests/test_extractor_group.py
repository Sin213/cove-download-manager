"""Linux extractor process-group ownership, with real processes."""
import os
import signal
import subprocess
import sys
import time

import pytest
from PySide6.QtCore import QCoreApplication, QProcess

from cove import extractor_group
from cove.extractor_group import IsolationUnavailable, RunGroup, isolate, isolation_available

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process groups")

TREE = ["-c", "sleep 60 & echo $!; wait"]


class NoNativeQt:
    """Stands in for PySide6 older than 6.6: no setUnixProcessParameters."""


def _app():
    return QCoreApplication.instance() or QCoreApplication([])


def _start(proc, program, args, native=True):
    if native:
        program, args = isolate(proc, program, args)
    else:
        program, args = isolate(NoNativeQt(), program, args)
    proc.setProcessChannelMode(QProcess.MergedChannels)
    proc.start(program, args)
    return program


def _child_pid(proc):
    assert proc.waitForReadyRead(5000)
    return int(bytes(proc.readAllStandardOutput()).split()[0])


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _wait(predicate, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _settle(proc, group):
    assert proc.waitForFinished(5000)
    group.note_state(proc)  # the launcher is reaped (fact 2); only now can the group be confirmed
    assert _wait(lambda: group.probe() is True)


@pytest.fixture
def app():
    return _app()


@pytest.fixture
def sentinels():
    """Unrelated processes: one in its own session, one in the test's own group."""
    other = subprocess.Popen(["sleep", "60"], start_new_session=True)
    same = subprocess.Popen(["sleep", "60"])
    yield other, same
    for p in (other, same):
        p.kill()
        p.wait()


@pytest.mark.parametrize("native", [True, False], ids=["native-qt", "setsid-fallback"])
def test_group_kill_ends_launcher_and_descendants_and_spares_others(app, sentinels, native):
    proc = QProcess()
    if native and not hasattr(proc, "setUnixProcessParameters"):
        pytest.skip("this PySide6 has no native session support")
    _start(proc, "/bin/sh", TREE, native=native)
    assert proc.waitForStarted(5000)
    child = _child_pid(proc)  # the group exists once the launcher has spawned
    group = RunGroup()
    group.adopt(proc)
    assert group.pgid == proc.processId() > 1
    assert _alive(child)

    assert group.kill(proc) is True

    _settle(proc, group)
    assert not _alive(child)
    assert group.empty is True
    other, same = sentinels
    assert other.poll() is None and same.poll() is None


@pytest.mark.parametrize("native", [True, False], ids=["native-qt", "setsid-fallback"])
def test_stopping_right_after_start_always_ends_with_an_empty_group(app, native):
    """The startup boundary: however the stop lands relative to the launcher's startup, the group is
    judged by what is actually left. Nothing may survive a stop that reports an empty group."""
    if native and not hasattr(QProcess(), "setUnixProcessParameters"):
        pytest.skip("this PySide6 has no native session support")
    for _ in range(40):
        proc = QProcess()
        _start(proc, "/bin/sh", TREE, native=native)
        group = RunGroup()
        group.adopt(proc)  # the pid is known while the launcher is still Starting
        group.kill(proc)  # immediately, whatever state the launcher is in
        _settle(proc, group)


def test_a_stop_that_misses_the_group_is_caught_by_the_probe_not_assumed(app, monkeypatch):
    """The signal to the group lands as ESRCH (the launcher did not lead a group yet) while the launcher
    went on to start a worker. Killing the launcher alone leaves the worker, and the probe must say so."""
    proc = QProcess()
    _start(proc, "/bin/sh", TREE)
    assert proc.waitForStarted(5000)
    child = _child_pid(proc)
    real = os.killpg

    def missed(pgid, sig):
        if sig == signal.SIGKILL:
            raise ProcessLookupError
        return real(pgid, sig)

    monkeypatch.setattr(os, "killpg", missed)
    group = RunGroup()
    group.adopt(proc)
    try:
        assert group.kill(proc) is True
        assert proc.waitForFinished(5000)  # launcher gone, its worker is not
        group.note_state(proc)
        assert _alive(child)
        assert group.probe() is False  # never "empty" because a signal was sent
    finally:
        monkeypatch.undo()
        os.kill(child, signal.SIGKILL)
    assert _wait(lambda: group.probe() is True)


def test_a_launcher_outside_any_group_of_its_own_is_stopped_without_touching_cove_group(app, monkeypatch):
    plain = QProcess()
    plain.start("/bin/sleep", ["30"])
    assert plain.waitForStarted(5000)
    sent = []
    real = os.killpg
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: sent.append(pgid) or real(pgid, sig))
    group = RunGroup()
    group.adopt(plain)
    try:
        assert group.kill(plain) is True
        assert plain.waitForFinished(5000)  # the launcher itself was stopped
        group.note_state(plain)
        assert group.probe() is True  # and, the launcher being reaped, no group of that id exists
    finally:
        monkeypatch.undo()
    assert os.getpgrp() not in sent  # Cove's own group was never signalled


def test_adopt_refuses_missing_and_unsafe_identities():
    class Fake:
        def __init__(self, pid):
            self.pid = pid

        def processId(self):
            if isinstance(self.pid, Exception):
                raise self.pid
            return self.pid

    for pid in (0, 1, -5, RuntimeError("deleted")):
        group = RunGroup()
        group.adopt(Fake(pid))
        group.exited = True
        assert group.pgid == 0
        assert group.probe() is None  # no identity can never be confirmed


def test_kill_without_an_owned_group_never_signals_a_group(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "killpg", lambda *a: calls.append(a))

    class Launcher:
        killed = 0

        def kill(self):
            self.killed += 1

    launcher = Launcher()
    group = RunGroup()
    assert group.kill(launcher) is True
    assert launcher.killed == 1 and calls == []


def test_permission_failure_is_reported_and_probe_is_undecidable(monkeypatch):
    def refuse(pgid, sig):
        raise PermissionError

    monkeypatch.setattr(os, "killpg", refuse)

    class Launcher:
        def kill(self):
            pass

    group = RunGroup()
    group.pgid = 4242
    assert group.kill(Launcher()) is False
    assert group.probe() is None
    assert group.pgid == 4242  # undecidable is not "gone"


def test_probe_ends_ownership_so_a_recycled_id_is_never_signalled(app, monkeypatch):
    proc = QProcess()
    _start(proc, "/bin/sh", TREE)
    assert proc.waitForStarted(5000)
    _child_pid(proc)
    group = RunGroup()
    group.adopt(proc)
    group.kill(proc)
    _settle(proc, group)
    calls = []
    monkeypatch.setattr(os, "killpg", lambda *a: calls.append(a))
    group.kill(proc)  # a late second stop is harmless
    assert group.probe() is True
    assert calls == []


def test_probe_sees_a_surviving_member_after_the_launcher_is_reaped(app):
    proc = QProcess()
    _start(proc, "/bin/sh", ["-c", "sleep 60 & echo $!; exit 0"])
    assert proc.waitForStarted(5000)
    group = RunGroup()
    group.adopt(proc)
    child = _child_pid(proc)
    assert proc.waitForFinished(5000)  # launcher reaped, descendant still running
    group.note_state(proc)
    try:
        assert group.probe() is False
    finally:
        os.kill(child, signal.SIGKILL)
    assert _wait(lambda: group.probe() is True)


def test_fallback_keeps_output_and_exit_code(app):
    proc = QProcess()
    _start(proc, "/bin/sh", ["-c", "echo hello; exit 7"], native=False)
    assert proc.waitForFinished(5000)
    assert bytes(proc.readAllStandardOutput()).decode().strip() == "hello"
    assert proc.exitCode() == 7


def test_fallback_still_reports_a_missing_program_as_failed_to_start(app):
    proc = QProcess()
    errors = []
    proc.errorOccurred.connect(errors.append)
    program, args = isolate(NoNativeQt(), "/nonexistent/yt-dlp-for-test", ["--version"])
    assert program == "/nonexistent/yt-dlp-for-test"  # not wrapped, so Qt reports it itself
    proc.start(program, args)
    proc.waitForFinished(2000)
    assert QProcess.FailedToStart in errors


def test_unavailable_isolation_is_an_explicit_condition(monkeypatch):
    monkeypatch.setattr(extractor_group.shutil, "which", lambda name: None)
    with pytest.raises(IsolationUnavailable):
        isolate(NoNativeQt(), "/bin/sh", [])
    monkeypatch.setattr(extractor_group, "QProcess", NoNativeQt)
    assert isolation_available() is False
    monkeypatch.setattr(extractor_group.shutil, "which", lambda name: "/usr/bin/setsid")
    assert isolation_available() is True


def test_an_absent_group_is_not_confirmation_while_the_launcher_has_not_exited(monkeypatch):
    """L3-1: ESRCH may only mean the launcher has not become a group leader yet."""
    sent = []

    def absent(pgid, sig):
        sent.append(sig)
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", absent)
    group = RunGroup()
    group.pgid = 4242
    assert group.probe() is False and group.empty is False  # launcher unreaped: nothing proven
    group.exited = True
    assert group.probe() is True and group.empty is True  # launcher reaped and no group: confirmed
    sent.clear()
    assert group.probe() is True and sent == []  # sticky: the (possibly recycled) id is never looked at again


def test_nothing_is_signalled_once_the_launcher_exited_or_the_group_was_seen_empty(monkeypatch):
    sent = []
    monkeypatch.setattr(os, "killpg", lambda *a: sent.append(a))

    class Launcher:
        killed = 0

        def kill(self):
            self.killed += 1

    for flag in ("exited", "empty"):
        group = RunGroup()
        group.pgid = 4242
        setattr(group, flag, True)
        launcher = Launcher()
        assert group.kill(launcher) is True
        assert sent == [] and launcher.killed == 0


def test_note_state_treats_a_deleted_qprocess_as_exited():
    class Gone:
        def state(self):
            raise RuntimeError("libshiboken: Internal C++ object already deleted")

    group = RunGroup()
    group.note_state(Gone())
    assert group.exited is True


def test_native_isolation_needs_both_the_method_and_the_createnewsession_flag(monkeypatch):
    """Compatibility: a Qt/PySide6 that has setUnixProcessParameters but not UnixProcessFlag.CreateNewSession
    must take the setsid(1) fallback, not fail when the flag is looked up."""
    class FlaglessQProcess:
        class UnixProcessFlag:  # present, but without CreateNewSession
            CloseFileDescriptors = 1

        def setUnixProcessParameters(self, flags):
            raise AssertionError("must not be called without the flag")

    monkeypatch.setattr(extractor_group, "QProcess", FlaglessQProcess)
    monkeypatch.setattr(extractor_group.shutil, "which", lambda name: "/usr/bin/" + name)
    program, args = isolate(FlaglessQProcess(), "yt-dlp", ["--version"])
    assert program == "/usr/bin/setsid" and args == ["/usr/bin/yt-dlp", "--version"]
    assert isolation_available() is True
    monkeypatch.setattr(extractor_group.shutil, "which", lambda name: None)
    assert isolation_available() is False
    with pytest.raises(IsolationUnavailable):
        isolate(FlaglessQProcess(), "yt-dlp", [])

    class NoEnumQProcess(FlaglessQProcess):
        UnixProcessFlag = None  # an older PySide6 without the enum at all

    monkeypatch.setattr(extractor_group, "QProcess", NoEnumQProcess)
    monkeypatch.setattr(extractor_group.shutil, "which", lambda name: "/usr/bin/" + name)
    assert isolate(NoEnumQProcess(), "yt-dlp", [])[0] == "/usr/bin/setsid"
