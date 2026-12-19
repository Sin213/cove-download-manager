"""Linux ownership of one video-extractor run by process group.

yt-dlp spawns FFmpeg to merge streams, and stopping only the yt-dlp launcher
leaves FFmpeg writing into a work directory Cove then treats as quiet. Each
run is therefore started as the leader of its own session, so the group id is
the launcher's PID and every descendant stays in that group.

Three separate facts are kept apart, and only the last authorizes anything:
  1. termination was requested (a signal was sent) - proves nothing;
  2. the launcher definitively exited (`exited`: Qt reaped it);
  3. the group was then seen empty (`empty`, sticky) - this is "confirmed".
A work directory is published, reused or cleaned only on fact 3. An absent
group (ESRCH) while the launcher has not exited proves nothing, because the
launcher may not have become a group leader yet.

Signals. SIGKILL goes to the group only while the launcher is unreaped, which
keeps its PID, and so the group id, reserved to this run. Once the launcher has
exited, or the group was seen empty, nothing is signalled any more, so a
recycled id is never touched; the group is only probed with signal 0, which
never harms. Nothing here scans processes or relies on environment markers.

Limitation: a descendant that deliberately leaves the group (setsid or
setpgid) is outside this model. yt-dlp and FFmpeg do not do that.
"""
from __future__ import annotations

import os
import shutil
import signal

from PySide6.QtCore import QProcess


class IsolationUnavailable(RuntimeError):
    """Raised when a run cannot be started in a group of its own."""


def _native_isolation(proc) -> bool:
    """Qt 6.6+ can start a child as a session leader. Both the method and the flag must exist."""
    return (hasattr(proc, "setUnixProcessParameters")
            and hasattr(getattr(QProcess, "UnixProcessFlag", None), "CreateNewSession"))


def isolation_available() -> bool:
    return _native_isolation(QProcess) or shutil.which("setsid") is not None


def isolate(proc, program: str, args: list[str]) -> tuple[str, list[str]]:
    """Return the command that starts `program` as a session leader.

    Native Qt does it before the program runs. Older PySide6 falls back to
    setsid(1), which execs the program in place, so the PID is unchanged. A
    program that cannot be found is started directly so Qt still reports
    FailedToStart instead of a launcher exit code.
    """
    if _native_isolation(proc):
        proc.setUnixProcessParameters(QProcess.UnixProcessFlag.CreateNewSession)
        return program, list(args)
    setsid = shutil.which("setsid")
    if setsid is None:
        raise IsolationUnavailable("setsid is not available")
    resolved = shutil.which(program)
    if resolved is None:
        return program, list(args)
    return setsid, [resolved, *args]


class RunGroup:
    """Ownership record and single settlement for one run's process group."""

    def __init__(self) -> None:
        self.pgid = 0  # the launcher's PID; 0 means no identity, which can never be confirmed
        self.exited = False  # fact 2: the launcher was reaped
        self.empty = False  # fact 3 (sticky): the group was seen empty after the launcher exited
        self.verdict: bool | None = None  # settled: True only when confirmed
        self.waiters: list = []
        self.polling = False

    def adopt(self, proc) -> None:
        """Record the launcher's PID as the group id right after start."""
        try:
            pid = int(proc.processId())
        except (RuntimeError, TypeError, ValueError):
            pid = 0
        self.pgid = pid if pid > 1 else 0

    def note_state(self, proc) -> None:
        """Fact 2 from Qt's state. A deleted QProcess has been killed and reaped by Qt's destructor."""
        try:
            state = proc.state()
            if getattr(state, "value", state) == 0:  # QProcess.NotRunning, whatever enum flavour
                self.exited = True
        except RuntimeError:
            self.exited = True

    def kill(self, proc) -> bool:
        """Request termination of an UNREAPED launcher and its group. False: the group refused the signal.

        Only sends signals; it never decides that anything is gone. Does nothing
        once the launcher exited or the group was seen empty.
        """
        if self.exited or self.empty:
            return True
        clean = True
        if self.pgid > 1 and self.pgid != os.getpgrp():
            try:
                os.killpg(self.pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                clean = False
        try:
            proc.kill()
        except RuntimeError:
            pass
        return clean

    def probe(self) -> bool | None:
        """True: confirmed (launcher exited and the group is empty). False: not (yet) confirmed.

        None: cannot be decided (no identity, or a member cannot be signalled).
        Signal 0 is only an existence/permission check. A zombie launcher still
        counts as a member of its group.
        """
        if self.empty:
            return True
        if self.pgid <= 1:
            return None
        try:
            os.killpg(self.pgid, 0)
        except ProcessLookupError:
            if not self.exited:
                return False  # the launcher may not lead a group yet: absence proves nothing
            self.empty = True
            return True
        except PermissionError:
            return None
        return False
