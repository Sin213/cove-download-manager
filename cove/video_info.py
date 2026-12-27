"""Cancellable, non-blocking video metadata lookup through the external yt-dlp.

The lookup runs the same engine the download uses, in a child process the GUI
never waits on, and keeps only a bounded display summary of what it prints.
Raw engine output is parsed once and discarded.
"""

import os
import signal
import sys

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .extractor import (
    MAX_INFO_OUTPUT,
    VideoInfo,
    parse_ytdlp_request_handlers,
    parse_ytdlp_video_info,
    ytdlp_handler_probe_command,
    ytdlp_info_command,
)

LOOKUP_TIMEOUT_MS = 60_000
FAILED_TEXT = "Could not get video info for this address."
TIMEOUT_TEXT = "Getting video info took too long."
UNVERIFIED_TEXT = (
    "Cove could not verify that yt-dlp binds all of its network requests to the selected "
    "interface, so it will not look this video up."
)


# Engines being stopped. Kept alive here, not by the dialog: closing the dialog
# destroys the lookup immediately, and a half-finished cleanup must outlive it.
_REAPING: set = set()
REAP_TIMEOUT_MS = 5000


def process_descendants(pid: int, proc_root: str = "/proc") -> list[int]:
    """Every descendant of `pid`, deepest last, read from a Linux-style /proc."""
    children: dict[int, list[int]] = {}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return []
    for name in names:
        if not name.isdecimal():
            continue
        try:
            with open(os.path.join(proc_root, name, "stat"), encoding="utf-8", errors="replace") as stat:
                # "pid (comm) state ppid ...": the name may hold spaces and parentheses.
                parent = int(stat.read().rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(parent, []).append(int(name))
    found, queue = [], [pid]
    while queue:
        for child in children.get(queue.pop(0), []):
            if child not in found:
                found.append(child)
                queue.append(child)
    return found


def _reap(proc: QProcess) -> None:
    """Stop an engine and everything it started, without waiting on the GUI thread."""
    if proc.state() == QProcess.NotRunning:
        proc.deleteLater()
        return
    proc.setParent(None)
    _REAPING.add(proc)

    def gone(*_args) -> None:
        _REAPING.discard(proc)
        proc.deleteLater()

    def force() -> None:
        try:
            if proc in _REAPING and proc.state() != QProcess.NotRunning:
                proc.kill()
        except RuntimeError:
            _REAPING.discard(proc)

    proc.finished.connect(gone)
    pid = proc.processId()
    root = os.environ.get("SystemRoot")
    if sys.platform == "win32" and pid and root:
        # yt-dlp can start a JavaScript helper. taskkill finds the tree through
        # the parent, so the parent must stay alive until it has finished.
        helper = QProcess()
        _REAPING.add(helper)

        def settled(*_args) -> None:
            if helper not in _REAPING:
                return
            _REAPING.discard(helper)
            helper.deleteLater()
            force()

        helper.setStandardOutputFile(QProcess.nullDevice())
        helper.setStandardErrorFile(QProcess.nullDevice())
        helper.finished.connect(settled)
        helper.errorOccurred.connect(lambda err: settled() if err == QProcess.FailedToStart else None)
        helper.start(os.path.join(root, "System32", "taskkill.exe"), ["/F", "/T", "/PID", str(pid)])
        QTimer.singleShot(REAP_TIMEOUT_MS, lambda: (settled(), force()))
        return
    if pid:
        for child in reversed(process_descendants(pid)):
            try:
                os.kill(child, signal.SIGKILL)
            except (OSError, AttributeError):
                pass
    proc.kill()
    QTimer.singleShot(REAP_TIMEOUT_MS, force)


class VideoInfoLookup(QObject):
    """One lookup at a time. `done(serial, info, error)` fires once per started lookup.

    A lookup that is cancelled or replaced never reports; its serial lets the
    owner discard anything that still arrives for a superseded request.
    """

    done = Signal(int, object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._proc: QProcess | None = None
        self._serial = 0
        self._output = bytearray()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self._finish(None, TIMEOUT_TEXT))
        self._request: tuple[str, str, str] | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None

    def start(self, serial: int, executable: str, url: str, source_address: str = "") -> None:
        self.cancel()
        self._serial = serial
        self._request = (executable, url, source_address)
        self._timer.start(LOOKUP_TIMEOUT_MS)
        if source_address:
            # Optional request handlers can change without the binary changing,
            # so a bound lookup inspects the engine every time, like a download.
            self._run(ytdlp_handler_probe_command(executable), self._probe_done, merge_errors=True)
        else:
            self._lookup()

    def cancel(self) -> None:
        self._timer.stop()
        self._request = None
        self._kill()

    def _lookup(self) -> None:
        executable, url, source_address = self._request
        self._run(ytdlp_info_command(url, executable, source_address=source_address), self._lookup_done)

    def _run(self, cmd: list[str], on_finished, merge_errors: bool = False) -> None:
        proc = QProcess(self)
        environment = QProcessEnvironment.systemEnvironment()
        # Titles are printed as JSON text; keep them intact through the pipe.
        environment.insert("PYTHONIOENCODING", "utf-8")
        environment.insert("PYTHONUTF8", "1")
        proc.setProcessEnvironment(environment)
        if merge_errors:
            # The engine prints its debug header, with the handler list, to stderr.
            proc.setProcessChannelMode(QProcess.MergedChannels)
        else:
            proc.setStandardErrorFile(QProcess.nullDevice())
        proc.setStandardInputFile(QProcess.nullDevice())
        self._output = bytearray()
        self._proc = proc

        def on_read() -> None:
            if self._proc is not proc:
                return
            self._output += bytes(proc.readAllStandardOutput())
            if len(self._output) > MAX_INFO_OUTPUT:
                self._finish(None, FAILED_TEXT)

        def on_end(exit_code, _status) -> None:
            if self._proc is not proc:
                proc.deleteLater()
                return
            on_read()
            if self._proc is proc:
                on_finished(exit_code, bytes(self._output).decode("utf-8", errors="replace"))

        def on_error(err) -> None:
            if err == QProcess.FailedToStart and self._proc is proc:
                self._finish(None, FAILED_TEXT)

        proc.readyReadStandardOutput.connect(on_read)
        proc.finished.connect(on_end)
        proc.errorOccurred.connect(on_error)
        proc.start(cmd[0], cmd[1:])

    def _probe_done(self, _exit_code, output: str) -> None:
        self._kill()
        handlers = parse_ytdlp_request_handlers(output)
        if not handlers or "requests" not in handlers:
            self._finish(None, UNVERIFIED_TEXT)
            return
        self._lookup()

    def _lookup_done(self, exit_code, output: str) -> None:
        bound = bool(self._request and self._request[2])
        info = parse_ytdlp_video_info(output, direct_only=bound) if exit_code == 0 else None
        self._finish(info, "" if info is not None else FAILED_TEXT)

    def _finish(self, info: VideoInfo | None, error: str) -> None:
        serial = self._serial
        self.cancel()
        self.done.emit(serial, info, error)

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        self._output = bytearray()
        if proc is None:
            return
        for emitter in (proc.readyReadStandardOutput, proc.finished, proc.errorOccurred):
            try:
                emitter.disconnect()
            except (RuntimeError, TypeError):
                pass
        _reap(proc)
