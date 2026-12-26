"""Cove Download Manager main window.

Layout matches the cove-screen-recorder shell:
    * frameless QMainWindow + custom Titlebar
    * Hero (h1 + subtitle + status pill)
    * StatsStrip
    * Two columns: downloads list (stage) | controls (panel)
    * Bottom action bar (Add, Add From Clipboard, Pause/Start Queue, ...)
    * Footer with hotkey hints + platform tag
"""
from __future__ import annotations

import logging
import os
import platform as _platform
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import replace
from math import ceil
from pathlib import Path

from PySide6.QtCore import QEvent, QMimeData, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QAction,
    QColor,
    QDrag,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QSystemTrayIcon,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, __version__, debrid, dedup, gofile, magnet_handler, theme
from .clipboard import extract_urls
from .config import Settings
from .dialogs import (
    AddDownloadDialog,
    AddVideoDialog,
    CachedTorrentCheckDialog,
    ClipboardBatchDialog,
    DownloadFileInfoDialog,
    GofileFilesDialog,
    MagnetMetadataDialog,
    MegaFolderDialog,
    SchedulerDialog,
    SettingsDialog,
    SourceDetailsDialog,
    TorrentContentsDialog,
    torrent_file_problem,
)
from .queue import (
    MAGNET_BLOCKED,
    MAGNET_P2P_CONSENT_DECLINED,
    P2P_ALLOW,
    P2P_NEEDS_CONSENT,
    PHASE_CONVERTING,
    PHASE_MERGING,
    PHASE_METADATA,
    PHASE_PAUSING,
    PHASE_PREPARING,
    SOURCE_VIDEO,
    TORRENT_PREFLIGHT_FAILED,
    DownloadTask,
    PreparedDownload,
    QueueManager,
)
from .scheduler import Scheduler
from .search.models import SearchResult
from .search.service import SearchService
from .search.widget import SearchWidget
from .speed_limit import (
    SPEED_LIMIT_UNITS,
    configure_speed_spin,
    speed_value_to_kbps,
)
from .browser_extension import (
    CHROME_EXTENSION_URL,
    EXTENSION_HELP_TEXT,
    EXTENSION_SETUP_FAILED_TEXT,
    FIREFOX_EXTENSION_URL,
)
from .system_open import child_env, open_url
from .widgets import (
    Footer,
    FramelessResizer,
    Section,
    StatsStrip,
    StatusPill,
    Titlebar,
    _hex_to_bits,
    find_icon,
)

# Tree column indices.
COL_NAME = 0
COL_STATUS = 1
COL_PROGRESS = 2
COL_SIZE = 3
COL_SPEED = 4


def build_panel_scroll_area(content: QWidget) -> QScrollArea:
    """Put the controls column in a scroller instead of a bare layout.

    A QVBoxLayout that runs out of height shrinks its children below their
    sensible size rather than overflowing, which renders as hint labels
    sitting on top of the widgets above them. Scrolling keeps every section
    at its own height and makes the overflow reachable. Horizontal scrolling
    stays off: the column is width-driven by the two-column split.
    """
    area = QScrollArea()
    area.setWidget(content)
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    # The sections draw their own surfaces; the viewport must not paint a
    # second background over the window's.
    area.setStyleSheet("QScrollArea { background: transparent; }")
    area.viewport().setAutoFillBackground(False)
    content.setAutoFillBackground(False)
    return area


def torrent_drop_paths(local_paths, enabled: bool) -> list[str]:
    """Local `.torrent` files Cove will accept from a drag-and-drop.

    Local files are otherwise ignored entirely by the drop handler; a
    `.torrent` is the single exception, and only while torrent support is
    switched on. Directories and every other local file still fail
    torrent_file_problem and stay ignored.
    """
    if not enabled:
        return []
    return [p for p in local_paths if p and not torrent_file_problem(p)]


# Shown once, immediately before Cove's first local BitTorrent transfer.
# Every sentence here is something Cove can actually stand behind: it does
# not claim anonymity, VPN protection or proxy coverage it cannot deliver.
P2P_DISCLOSURE_TITLE = "Torrent is not cached"
P2P_DISCLOSURE_TEXT = (
    "This torrent is not available through any enabled debrid service. Cove "
    "is configured to download uncached torrents directly through "
    "BitTorrent.\n\n"
    "Local BitTorrent exposes your IP address to peers and trackers. You "
    "can bind Cove to a VPN network interface or cancel uncached torrents "
    "under Settings → BitTorrent.\n\n"
    "Cove cannot verify that your VPN is active."
)

P2P_METADATA_DISCLOSURE_TITLE = "Get torrent file list"
P2P_METADATA_DISCLOSURE_TEXT = (
    "Cove needs BitTorrent metadata to show this torrent's file list. "
    "Retrieving it may contact trackers, DHT and peers. Your IP address can "
    "be exposed before any file download begins.\n\n"
    "You can change local BitTorrent preferences in Settings → BitTorrent. "
    "Cove cannot verify that your VPN is active."
)
P2P_REMEMBER_FAILED = (
    "Cove could not save your choice. Permission applies only to this "
    "torrent request; the notice will appear again next time."
)


def build_p2p_consent_box(parent, *, metadata=False):
    """Build the post-commit uncached-torrent notice by default.
    With metadata=True, build the metadata (file-list) notice instead.

    Cancel is the default: a user who dismisses this dialog has not agreed
    to join a swarm. The checkbox is only ever honoured alongside the
    download button, so dismissing can never record consent either.

    Returns (box, download_button, settings_button, remember_checkbox).
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle(P2P_METADATA_DISCLOSURE_TITLE if metadata else P2P_DISCLOSURE_TITLE)
    box.setText(P2P_METADATA_DISCLOSURE_TEXT if metadata else P2P_DISCLOSURE_TEXT)
    remember = QCheckBox(
        "Don't ask again before Cove uses local BitTorrent"
        if metadata else "Don't show this notice again", box,
    )
    box.setCheckBox(remember)
    settings_button = box.addButton("Open Settings", QMessageBox.ActionRole)
    cancel_button = box.addButton("Cancel" if metadata else "Cancel download", QMessageBox.RejectRole)
    download_button = box.addButton("Get file list" if metadata else "Download locally", QMessageBox.AcceptRole)
    box.setDefaultButton(cancel_button)
    box.setEscapeButton(cancel_button)
    return box, download_button, settings_button, remember


def _human_bytes(n: int) -> str:
    if n <= 0:
        return "—"
    units = ["B", "KB", "MB", "GB", "TB"]
    f = float(n)
    for u in units:
        if f < 1024:
            return f"{int(f)} {u}" if u == "B" else f"{f:.1f} {u}"
        f /= 1024
    return f"{f:.1f} PB"


def _human_speed(bps: int) -> str:
    if bps <= 0:
        return "—"
    return f"{_human_bytes(bps)}/s"


def _human_eta(seconds: int) -> str:
    if seconds <= 0:
        return "—"
    if seconds < 60:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}h"


def _speed_eta(task: DownloadTask, completed: int) -> str:
    if task.status == "active" and getattr(task, "phase", "") == PHASE_PAUSING:
        return "0 B/s"
    if task.status != "active" or task.download_speed <= 0:
        return "—"
    speed = _human_speed(task.download_speed)
    if task.total_bytes <= 0:
        return speed
    remaining = max(0, task.total_bytes - completed)
    if remaining <= 0:
        return speed
    eta = _human_eta(ceil(remaining / task.download_speed))
    return f"{speed} · ETA {eta}"


def _human_cap(kbps: int) -> str:
    """Friendly speed-cap display: 'Off' / 'N KB/s' / 'X.Y MB/s'."""
    if kbps <= 0:
        return "Off"
    if kbps >= 1024:
        return f"{kbps / 1024:.1f} MB/s"
    return f"{kbps} KB/s"


def _truncate_path(p: str, max_chars: int = 36) -> str:
    """Shorten an absolute path for display: keep the last ~max_chars
    characters with a leading ellipsis. The full path goes in a tooltip."""
    home = str(Path.home())
    s = p
    if s.startswith(home):
        s = "~" + s[len(home):]
    if len(s) <= max_chars:
        return s
    return "…" + s[-(max_chars - 1):]


def _search_status_text(summary) -> str:
    """One line describing a finished search, from its summary and nothing else.

    Both counts are read off the SearchSummary rather than tallied as events
    arrive, so the sentence cannot drift from the search it describes. A source
    that could not answer is reported only as a count: which one it was, and
    whether it failed or ran out of time, is a support question rather than
    something to put in front of someone looking at their results.
    """
    count = len(summary.results)
    if count == 0:
        text = "No results"
    elif count == 1:
        text = "1 result"
    else:
        text = f"{count} results"
    issues = len(summary.failures)
    if issues:
        text += f" · {issues} source issue{'' if issues == 1 else 's'}"
    return text


def _platform_label() -> str:
    sys = _platform.system()
    if sys != "Linux":
        return sys
    import os

    session = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if session == "wayland":
        return "Linux · Wayland"
    if session == "x11":
        return "Linux · X11"
    return "Linux"


def _open_path(path: Path) -> bool:
    """Open `path` with the OS default handler. Returns True on success."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
            return True
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
        # Linux / *BSD
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(path)], env=child_env())
            return True
    except Exception:
        return False
    return False


def _reveal_in_folder(path: Path) -> bool:
    """Reveal `path` in the OS file manager (highlight it inside its
    parent folder). Falls back to opening the parent directory."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
            return True
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", str(path)])
            return True
        # Linux: most file managers don't support a portable "reveal" flag,
        # so open the containing directory. (DBus FileManager1 would work
        # but is not universal.) When `path` is itself a directory (rare:
        # someone right-clicked a folder), open it directly; otherwise
        # always hand xdg-open the parent — for in-progress downloads the
        # file may not exist on disk yet, but the parent does (the context
        # menu's enablement check guarantees that).
        target = path if path.is_dir() else path.parent
        if not target.exists():
            return False
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(target)], env=child_env())
            return True
    except Exception:
        return False
    return False


class DownloadTree(QTreeWidget):
    """QTreeWidget that paints a centered placeholder when empty."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._empty_title = "No downloads yet"
        self._empty_sub = (
            "Press Ctrl+N to add a URL, or drop a link onto this window.\n"
            "Install the Cove browser extension to capture downloads "
            "automatically."
        )
        self._get_task = None  # set by MainWindow after construction
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragOnly)

    def startDrag(self, supported_actions):
        if not self._get_task:
            return
        file_paths = []
        for item in self.selectedItems():
            tid = item.data(0, Qt.UserRole)
            task = self._get_task(tid)
            if task and task.status == "completed" and task.filename:
                p = Path(task.out_dir) / task.filename
                if p.exists():
                    file_paths.append(p)
        if not file_paths:
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in file_paths])
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.CopyAction)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.topLevelItemCount() != 0:
            return
        p = QPainter(self.viewport())
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = self.viewport().rect()
        title_color = QColor(theme.TEXT_DIM)
        sub_color = QColor(theme.TEXT_FAINT)

        title_font = self.font()
        title_font.setPointSizeF(12.0)
        title_font.setWeight(QFont.Medium)
        sub_font = self.font()
        sub_font.setPointSizeF(9.5)

        cy = rect.center().y() - 14
        p.setFont(title_font)
        p.setPen(title_color)
        title_rect = rect.adjusted(0, 0, 0, 0)
        title_rect.setHeight(rect.height())
        title_metrics = p.fontMetrics()
        tw = title_metrics.horizontalAdvance(self._empty_title)
        p.drawText(int(rect.center().x() - tw / 2), cy, self._empty_title)

        p.setFont(sub_font)
        p.setPen(sub_color)
        sub_metrics = p.fontMetrics()
        # Each hint gets its own centered line; drawText(point, ...) does not
        # break on newlines itself.
        line_y = cy + 24
        for line in self._empty_sub.split("\n"):
            sw = sub_metrics.horizontalAdvance(line)
            p.drawText(int(rect.center().x() - sw / 2), line_y, line)
            line_y += sub_metrics.height() + 2
        p.end()


class _MagnetRequest:
    """One manual magnet's interactive metadata request, and only its own.

    Request-local on purpose: the resolver handle, the preflight it produces
    and the modal showing it live here rather than on the window, so two
    magnets can never be given each other's metadata, destination, selection
    or cancellation. Everything on it runs on the GUI thread, where the
    queue delivers worker completions.
    """

    def __init__(self, owner):
        self._owner = owner
        self.resolution = None
        self.dialog = None
        self.preflight = None
        self.settled = False

    def resolve(self, request) -> None:
        """Take ownership of a resolved preflight, once."""
        if self.settled:
            if request is not self.preflight:
                self._owner._discard_stale_preflight(request)
            return
        self.preflight = request
        self._finish()

    def fail(self, resolution) -> None:
        """Cancelled, refused, timed out or failed: nothing was produced.

        The queue emits the failure sentence and says nothing for a cancel.
        Policy refusals also need a visible explanation: the queue's error
        pill does not display its text. Never fall back to the raw magnet.
        """
        if self.settled:
            return
        self._finish()
        if resolution.state == MAGNET_BLOCKED and not self._owner._preflights_closed:
            QMessageBox.information(
                self._owner, "Torrent file list unavailable", resolution.failure_message,
            )

    def cancel(self) -> None:
        """Ask the resolution to stop. The result still closes the dialog."""
        if self.resolution is not None:
            self.resolution.cancel()

    def abandon(self) -> None:
        """End this request outright, whatever it has already produced.

        Settling *before* cancelling is the point: cancellation politely
        loses to a success whose last steps are already running, so a request
        given up on here can still be handed a preflight afterwards. Marking
        it settled first sends that late delivery down `resolve`'s stale
        path, which gives the preflight back to be cleaned instead of leaving
        its managed copy and held info hash owned by nobody.
        """
        self.settled = True
        self.cancel()
        preflight, self.preflight = self.preflight, None
        if preflight is not None:
            self._owner._discard_stale_preflight(preflight)
        dlg, self.dialog = self.dialog, None
        if dlg is not None:
            dlg.finish()

    def _finish(self) -> None:
        self.settled = True
        dlg, self.dialog = self.dialog, None
        if dlg is not None:
            dlg.finish()


def _ask_magnet_offer(parent) -> bool:
    """Ask whether Cove should handle magnet links. True when accepted."""
    answer = QMessageBox.question(
        parent,
        "Magnet links",
        "Open magnet links with Cove from now on?\n\n"
        "You can change this later in Settings.",
        QMessageBox.Yes | QMessageBox.No,
        QMessageBox.Yes,
    )
    return answer == QMessageBox.Yes


# Fixed text for a cache lookup that failed for a reason with no sentence of
# its own. Local BitTorrent is never tried instead.
CACHE_CHECK_FAILED = (
    "Cove could not check your debrid provider for this torrent. "
    "Try again shortly."
)

LEGACY_COOKIE_CLEANUP_NOTICE = (
    "Cove could not finish clearing old browser cookie data from its download history, "
    "or could not confirm that it did, so some of that data may still be stored. "
    "Cove will try again the next time it starts. Cove only clears the cookie field "
    "in the database this copy of Cove uses, and does not erase the database file, backups or snapshots."
)


class MainWindow(QMainWindow):
    def __init__(
        self,
        settings: Settings,
        queue: QueueManager,
        scheduler: Scheduler,
    ):
        super().__init__()
        self.settings = settings
        self.queue = queue
        self.scheduler = scheduler
        # Set before _build_ui: the extension indicator is built from them.
        self._extension_seen = False
        self._extension_setup_error = ""
        # Local `.torrent` file-choice preflights waiting for their turn.
        # Parsing is asynchronous, so two dropped torrents can finish while
        # the first one's modal is up; these serialise the modals without
        # letting either request lose its own manifest or selection.
        self._torrent_preflights: deque = deque()
        self._torrent_preflight_open = False
        # The Torrent Contents modal currently on screen, if any. Only an
        # explicit Quit reads it, to end its event loop.
        self._torrent_contents_dialog = None
        # Latched by the shutdown sweep. Both interactive preflights refuse
        # to start once it is set, so no order in which nested modal event
        # loops happen to unwind can put a new one on screen after Cove has
        # started leaving.
        self._preflights_closed = False
        # Manual magnets waiting for their metadata to be fetched, and the
        # requests currently doing so. The same one-at-a-time discipline as
        # above, for the same reason: a magnet submitted while another one's
        # modal is up must wait rather than stack a second interactive
        # preflight on top of it.
        self._magnet_requests: deque = deque()
        self._magnet_preflight_open = False
        self._magnet_loading: list = []

        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
        self.setWindowTitle(f"{APP_NAME} Download Manager")
        icon_path = find_icon()
        if icon_path:
            self.setWindowIcon(QIcon(str(icon_path)))
        self.resize(1180, 720)
        self.setMinimumSize(880, 540)
        self._resizer = FramelessResizer(self)
        # Visible SE-corner resize grip so the user has a discoverable
        # affordance to grab. FramelessResizer handles invisible edge drag.
        self._size_grip = QSizeGrip(self)
        self._size_grip.setFixedSize(16, 16)
        self._size_grip.raise_()
        self.setAcceptDrops(True)

        self._build_ui()
        self._wire_signals()

        # The scheduler may have already settled into "outside window"
        # before we connected its signal — push the current state into
        # the queue so launches respect the schedule from boot, not just
        # from the next transition.
        self.queue.set_scheduler_allowed(self.scheduler.allowed)

        for tid in self.queue.tasks:
            self._on_task_added(tid)

        # 1 Hz: stats strip + status pill (low-frequency overview).
        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._slow_tick)
        self._tick.start()
        # ~30 Hz: re-render only the active rows so progress bars
        # interpolate smoothly between aria2 status samples.
        self._smooth = QTimer(self)
        self._smooth.setInterval(33)
        self._smooth.timeout.connect(self._smooth_tick)
        self._smooth.start()
        self._refresh_stats()
        self._refresh_status_pill()
        self._refresh_schedule_section()

        # System tray for download-outcome notifications.
        self._tray: QSystemTrayIcon | None = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            icon = self.windowIcon()
            if icon.isNull():
                icon_path = find_icon()
                if icon_path:
                    icon = QIcon(str(icon_path))
            self._tray = QSystemTrayIcon(icon, self)
            self._tray.setToolTip(APP_NAME)
            self._tray.show()
        self._notified_status: dict[int, str] = {}
        # Set by an explicit Quit (tray menu or application quit) so a close
        # event raised during that quit is never turned back into a hide -
        # otherwise close-to-tray would trap the app in a hide loop.
        self._force_quit = False
        self._install_tray_menu()

    def set_engine_starting(self, starting: bool) -> None:
        """Present startup progress without changing engine or queue state."""
        message = (
            "Starting download engine…\n"
            "Downloads remain queued until the engine is ready."
        )
        self._hero_sub.setText(message if starting else self._hero_subtitle)
        self._hero_sub.setWordWrap(starting)
        self._hero_sub.setAccessibleName(message if starting else "")

    # ---- system tray ------------------------------------------------------

    def _system_tray_available(self) -> bool:
        """True only if this process owns a tray icon the platform still
        shows. Both halves matter: the icon may have been created at startup
        on a desktop whose tray has since gone away, and hiding the window
        with no icon to restore it from would strand the user."""
        return self._tray is not None and QSystemTrayIcon.isSystemTrayAvailable()

    def _install_tray_menu(self) -> None:
        """Attach Open/Quit to the existing notification tray icon.

        Reuses `self._tray` rather than creating a second QSystemTrayIcon -
        Cove has shown one for download notifications since long before
        close-to-tray existed, and a second icon would just duplicate it.
        Idempotent, so re-running it never installs a second menu.
        """
        if self._tray is None or getattr(self, "_tray_menu", None) is not None:
            return
        menu = QMenu(self)
        open_action = menu.addAction("Open Cove")
        open_action.triggered.connect(self.show_from_tray)
        menu.addSeparator()
        # Permanent, so the extension stays reachable from a running app
        # rather than only from README.md.
        extension_action = menu.addAction("Get the browser extension")
        extension_action.triggered.connect(self._open_extension_help)
        menu.addSeparator()
        quit_action = menu.addAction("Quit Cove")
        quit_action.triggered.connect(self.request_quit)
        self._tray_menu = menu
        self._tray.setContextMenu(menu)
        # A plain click (or double-click, which some platforms send instead)
        # restores the existing window; neither ever constructs a new one.
        try:
            self._tray.activated.connect(self._on_tray_activated)
        except (AttributeError, TypeError):
            pass

    def _on_tray_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_from_tray()

    def show_from_tray(self) -> None:
        """Restore and raise the one existing main window."""
        # Imported here, not at module scope: cove.app imports this
        # module, so a top-level import would be circular.
        from .app import activate_window

        activate_window(self)

    def request_quit(self) -> None:
        """Explicit Quit: leave for good, whatever close-to-tray says.

        Sets the bypass flag first so the close event Qt delivers while
        quitting cannot be intercepted back into a hide, drops the tray icon,
        then quits - which runs the app's single `aboutToQuit` cleanup
        (API server, aria2, queue timers, single-instance IPC) exactly once.
        Future browser downloads are then the browser's own business.
        """
        self._force_quit = True
        if self._tray is not None:
            self._tray.hide()
        # A modal runs its own event loop, and `QApplication.quit()` does not
        # unwind one -- measured on Qt 6.11.1, and true of a stock QDialog
        # too. So the metadata modal has to be ended here or the quit exits
        # no loop at all: the tray icon is already hidden by this point, and
        # on a magnet with no peers that window lasts the full metadata
        # timeout. Cancelling first also means nothing is left resolving.
        self.close_interactive_preflights()
        QApplication.quit()

    def close_interactive_preflights(self) -> None:
        """End whichever interactive preflight modal is on screen.

        Both phases of the torrent preflight are modal, and each runs its own
        event loop that `QApplication.quit()` does not unwind -- measured on
        Qt 6.11.1, and true of a stock QDialog too. Either one left open
        would therefore swallow an explicit Quit outright.

        Rejecting rather than closing behind their backs is what keeps this
        safe: each dialog's own return path then runs, so the resolution is
        cancelled or the preflight discarded through the ordinary lifecycle
        and nothing is committed or left held.

        The latch is what makes this final rather than a snapshot. Closing
        the dialogs that happen to be open is not enough on its own: work
        already in flight can still deliver a preflight as those nested loops
        unwind, and each unwind order is another way for one more modal to
        appear after Cove has started leaving. Refusing to open any is the
        only version of this that does not depend on the order.
        """
        self._preflights_closed = True
        getattr(self, "_mega_requests", deque()).clear()
        mega_dialog = getattr(self, "_mega_dialog", None)
        if mega_dialog is not None:
            mega_dialog.reject()
        getattr(self, "_gofile_requests", deque()).clear()
        gofile_dialog = getattr(self, "_gofile_dialog", None)
        if gofile_dialog is not None:
            gofile_dialog.reject()
        cache_check = getattr(self, "_cached_check_dialog", None)
        if cache_check is not None:
            cache_check.reject()
        self.discard_magnet_requests()
        browser_fetch = getattr(self, "_browser_fetch_coordinator", None)
        if browser_fetch is not None:
            browser_fetch.cancel()
        # Queued preflights are dropped *before* the open dialog is rejected:
        # unwinding it returns to the drain loop, which would otherwise take
        # the next one straight out of the queue and put another modal up.
        self.discard_torrent_preflights()
        dlg = self._torrent_contents_dialog
        if dlg is not None:
            dlg.reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        """Hide to the tray instead of exiting, only when opted in.

        Default (`close_to_tray` off), an explicit Quit, or a platform with
        no usable tray all fall through to the normal full shutdown, so X
        behaves exactly as it always has unless the user asked otherwise.
        Hiding runs no cleanup at all: aria2, the queue, the single-instance
        endpoint and browser interception must all keep working.
        """
        if (
            not self._force_quit
            and getattr(self.settings, "close_to_tray", False) is True
            and self._system_tray_available()
        ):
            event.ignore()
            self.hide()
            return
        if self._tray is not None:
            self._tray.hide()
        # A preflight nobody will answer now owns a managed copy belonging to
        # no task, so it would be left behind. One sweep serves both exits:
        # keeping the quit path and this one identical is what stops them
        # drifting apart and leaking on whichever one was forgotten.
        self.close_interactive_preflights()
        QMainWindow.closeEvent(self, event)

    # ---- UI construction ------------------------------------------------

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # Reposition the SE-corner QSizeGrip on every resize so it stays
        # pinned to the bottom-right of the window.
        s = self._size_grip.sizeHint()
        self._size_grip.move(self.width() - s.width(), self.height() - s.height())

    def _build_ui(self) -> None:
        chrome = QWidget()
        chrome.setObjectName("chrome")
        outer = QVBoxLayout(chrome)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Titlebar
        self.titlebar = Titlebar(
            self,
            f"{APP_NAME} Download Manager",
            __version__,
            theme_name=self.settings.theme,
        )
        outer.addWidget(self.titlebar)

        # Body
        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(28, 24, 28, 16)
        body_lay.setSpacing(18)

        # Hero — single tagline + status pill (titlebar already shows the
        # product name; a duplicate H1 here just steals vertical space).
        hero = QHBoxLayout()
        hero.setSpacing(16)
        sub = QLabel(
            "Multi-connection downloads with a queue, schedule, and a global speed cap."
        )
        sub.setProperty("role", "hero-sub")
        sub.setTextFormat(Qt.PlainText)
        self._hero_sub = sub
        self._hero_subtitle = sub.text()
        hero.addWidget(sub, 1, Qt.AlignVCenter)
        self.status_pill = StatusPill("Idle")
        hero.addWidget(self.status_pill, 0, Qt.AlignVCenter)
        body_lay.addLayout(hero)

        # Stats strip
        self.stats = StatsStrip()
        self.stats.add_cell("Active", "0")
        self.stats.add_cell("Queued", "0")
        self.stats.add_cell("Total", "—")
        self.stats.add_cell("Speed limit", "Off", last=True)
        body_lay.addWidget(self.stats)

        # The two-column downloads area, as its own page. Everything about it
        # is unchanged - it is simply no longer the only thing the body can
        # show, so it is a widget the stack can hold rather than a bare layout.
        downloads = QWidget()
        cols = QHBoxLayout(downloads)
        cols.setContentsMargins(0, 0, 0, 0)
        cols.setSpacing(16)
        cols.addLayout(self._build_stage(), 7)
        panel_host = QWidget()
        panel_host.setLayout(self._build_panel())
        cols.addWidget(build_panel_scroll_area(panel_host), 4)

        body_lay.addWidget(self._build_pages(downloads), 1)

        # Bottom action bar
        body_lay.addLayout(self._build_actionbar())

        outer.addWidget(body, 1)

        # Footer
        self.footer = Footer()
        self.footer.add_hotkey("Add", "Ctrl + N")
        self.footer.add_hotkey("Paste", "Ctrl + V")
        self.footer.add_hotkey("Pause/Resume", "Space")
        self.footer.add_hotkey("Toggle Queue", "Ctrl + P")
        self.footer.set_platform(_platform_label())
        self.footer.folder_clicked.connect(self._open_downloads_folder)
        outer.addWidget(self.footer)
        self._refresh_folder_chip()

        self.setCentralWidget(chrome)

        # Shortcuts
        self._add_shortcut("Ctrl+N", self._add_download)
        self._add_shortcut("Ctrl+Shift+V", self._add_from_clipboard)
        self._add_shortcut("Ctrl+P", self._toggle_queue)
        self._add_shortcut("Ctrl+V", self._paste_urls)
        self._add_shortcut("Ctrl+A", self.tree.selectAll)

    def _build_pages(self, downloads: QWidget) -> QWidget:
        """The body's destinations, behind one nav row.

        Downloads is page 0 and stays the page Cove opens on: Search is an
        additional destination, not a new front door. The nav row replaces the
        plain "Downloads" section label that used to sit here, so nothing moves
        and nothing else in the body changes.
        """
        host = QWidget()
        lay = QVBoxLayout(host)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self.pages = QStackedWidget()
        self.pages.addWidget(downloads)
        self.pages.addWidget(self._build_search_page())

        nav = QHBoxLayout()
        nav.setSpacing(8)
        self.nav_downloads = QPushButton("Downloads")
        self.nav_search = QPushButton("Search")
        for button, page in (
            (self.nav_downloads, downloads),
            (self.nav_search, self.search_widget),
        ):
            button.setProperty("role", "nav")
            button.setCheckable(True)
            # Auto-exclusive rather than a button group: the two buttons share
            # one parent, so Qt already keeps exactly one of them checked.
            button.setAutoExclusive(True)
            button.setCursor(Qt.PointingHandCursor)
            # Showing a page is all a nav button does. It must never start a
            # search: opening Search is not asking for one.
            button.clicked.connect(
                lambda _checked=False, target=page: self._show_page(target)
            )
            nav.addWidget(button)
        nav.addStretch(1)
        self._show_page(downloads)

        lay.addLayout(nav)
        lay.addWidget(self.pages, 1)
        return host

    def _show_page(self, target: QWidget) -> None:
        """Show one destination, and mark its nav button as the current one.

        Showing a page is all this does - a destination is not a request for
        whatever lives on it, so nothing here starts a search.

        The highlight is the existing accent button style rather than a checked
        state: the theme has no rule for :checked, so a nav that relied on it
        would leave both buttons looking identical.
        """
        self.pages.setCurrentWidget(target)
        for button, page in (
            (self.nav_downloads, self.pages.widget(0)),
            (self.nav_search, self.search_widget),
        ):
            current = page is target
            button.setChecked(current)
            button.setProperty("kind", "accent" if current else None)
            # A property the stylesheet selects on only takes effect once the
            # widget is re-polished.
            button.style().unpolish(button)
            button.style().polish(button)

    def _build_search_page(self) -> QWidget:
        """The Search destination: one durable widget, one service behind it.

        Both are built once and owned for the window's lifetime. The service is
        parented to the window rather than to the page because its result cache
        is worth keeping across searches, and because a search left running
        when the user navigates away is allowed to finish.

        The window adds no Search behaviour of its own. It forwards what the
        user asked for, and renders what the service reports back.
        """
        self.search_widget = SearchWidget(
            custom_source_names=lambda: {
                record.id: record.name
                for record in getattr(self.settings, "custom_indexers", ())
            },
        )
        # Search traffic is Cove's traffic: it leaves through the interface the
        # user chose in Settings, the same as aria2's downloads, debrid
        # resolution and update checks. Read once here, because that setting
        # applies on restart everywhere else it is used too.
        self.search_service = SearchService(
            self,
            interface=str(
                getattr(self.settings, "torrent_network_interface", "") or ""
            ),
            custom_indexers=lambda: getattr(self.settings, "custom_indexers", ()),
        )
        self.search_widget.search_requested.connect(self._on_search_requested)
        self.search_widget.download_requested.connect(
            self._on_search_download_requested
        )
        self.search_service.results_updated.connect(self._on_search_results)
        self.search_service.search_finished.connect(self._on_search_finished)
        return self.search_widget

    def _on_search_requested(self, query: str, category) -> None:
        """The user asked for a search. Hand it straight to the service.

        Every display change happens before start(), and nothing follows it.
        A search whose sources all answer from cache - or one with a blank
        query, or a category no source covers - finishes inside start(), so
        anything set afterwards would undo the final state the service has
        already published.

        The text is forwarded exactly as typed and the category exactly as
        chosen: trimming, casefolding and source selection are the service's,
        and a second opinion here is how the two would drift apart.
        """
        self.search_widget.set_results(())
        self.search_widget.set_status("Searching…")
        self.search_widget.set_searching(True)
        self.search_service.start(query, category)

    def _on_search_download_requested(self, result: SearchResult) -> None:
        """The user chose one result. Hand it to the one Search intake there is.

        Everything a download needs already lives behind add_search_result:
        duplicate checking, consent, debrid resolution and the torrent
        fallback. Reading the magnet here to save a call would be a second
        intake path, and the two would drift.

        The search itself is untouched - it keeps running, keeps its
        generation, and keeps the rows and status it published. Downloading a
        result is not an answer to the search that found it.
        """
        self.add_search_result(result)

    def _on_search_results(self, generation: int, results) -> None:
        """Show one search's rows, if it is still the search being shown."""
        if generation != self.search_service.generation:
            # A superseded search may not repaint the current one. Ignoring it
            # is the whole response: clearing rows or touching the searching
            # state here would let an old search speak after all.
            return
        self.search_widget.set_results(results)

    def _on_search_finished(self, summary) -> None:
        """One search is over. Show what it amounted to, if it is still current."""
        if summary.generation != self.search_service.generation:
            return
        # The summary's rows are the authoritative final snapshot, so they are
        # rendered rather than whatever the last partial update happened to be.
        self.search_widget.set_results(summary.results)
        self.search_widget.set_searching(False)
        self.search_widget.set_status(_search_status_text(summary))

    def _build_stage(self) -> QVBoxLayout:
        stage = QVBoxLayout()
        stage.setContentsMargins(0, 0, 0, 0)
        stage.setSpacing(0)

        stage.addWidget(self._build_extension_banner())

        self.tree = DownloadTree()
        self.tree.setColumnCount(5)
        self.tree.setHeaderLabels(["Name", "Status", "Progress", "Size", "Speed"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._open_context_menu)

        header = self.tree.header()
        header.setStretchLastSection(False)
        for col in range(self.tree.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.Interactive)
        header.resizeSection(COL_NAME, 380)
        header.resizeSection(COL_STATUS, 100)
        header.resizeSection(COL_PROGRESS, 220)
        header.resizeSection(COL_SIZE, 160)
        header.resizeSection(COL_SPEED, 160)
        stage.addWidget(self.tree, 1)
        self.tree._get_task = lambda tid: self.queue.tasks.get(tid)

        self._items: dict[int, QTreeWidgetItem] = {}
        self._bars: dict[int, QProgressBar] = {}

        # Delete key removes the selected rows. WidgetShortcut so it only
        # fires when the tree has focus.
        del_sc = QShortcut(QKeySequence(Qt.Key_Delete), self.tree)
        del_sc.setContext(Qt.WidgetShortcut)
        del_sc.activated.connect(lambda: self._remove_selected(delete_file=False))
        space_sc = QShortcut(QKeySequence(Qt.Key_Space), self.tree)
        space_sc.setContext(Qt.WidgetShortcut)
        space_sc.activated.connect(self._toggle_selected)
        return stage

    def _build_panel(self) -> QVBoxLayout:
        panel = QVBoxLayout()
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(10)

        # Concurrent
        sec_conc = Section("Concurrent downloads")
        self.concurrent_spin = QSpinBox()
        self.concurrent_spin.setRange(1, 16)
        self.concurrent_spin.setValue(self.settings.max_concurrent)
        self.concurrent_spin.valueChanged.connect(self.queue.set_max_concurrent)
        hint_conc = QLabel("How many files run at once.")
        hint_conc.setProperty("role", "muted")
        sec_conc.body().addWidget(self.concurrent_spin)
        sec_conc.body().addWidget(hint_conc)
        panel.addWidget(sec_conc)

        # Speed cap
        sec_speed = Section("Global speed limit")
        # Header row: value, display unit, and small (i) info badge.
        head = QHBoxLayout()
        head.setSpacing(8)
        self.speed_spin = QDoubleSpinBox()
        self.speed_unit = QComboBox()
        self.speed_unit.addItems(SPEED_LIMIT_UNITS)
        self.speed_unit.setCurrentText(self.settings.speed_limit_unit)
        configure_speed_spin(
            self.speed_spin,
            self.settings.speed_limit_unit,
            self.settings.overall_speed_limit_kbps,
        )
        self.speed_spin.valueChanged.connect(self._on_speed_value_changed)
        self.speed_unit.currentTextChanged.connect(self._on_speed_unit_changed)
        head.addWidget(self.speed_spin, 1)
        head.addWidget(self.speed_unit, 0)

        info = QLabel("i")
        info.setObjectName("infoBadge")
        info.setAlignment(Qt.AlignCenter)
        info.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        info.setFixedSize(20, 20)
        info.setToolTip(
            "Internet servers may break the connection when speed is too "
            "limited. It's not recommended to use the Speed Limiter to "
            "download from servers that don't support resume."
        )
        head.addWidget(info, 0)
        sec_speed.body().addLayout(head)

        self.speed_always_on = QCheckBox("Enable speed limiter")
        self.speed_always_on.setChecked(self.settings.speed_limiter_enabled)
        self.speed_always_on.toggled.connect(self._on_speed_enabled_toggled)
        sec_speed.body().addWidget(self.speed_always_on)

        speed_hint = QLabel("Total downstream cap across all files.")
        speed_hint.setProperty("role", "muted")
        sec_speed.body().addWidget(speed_hint)
        panel.addWidget(sec_speed)

        # Schedule
        sec_sched = Section("Schedule")
        self.schedule_state_label = QLabel("Off")
        self.schedule_state_label.setProperty("role", "mono")
        self.schedule_window_label = QLabel("Downloads run any time.")
        self.schedule_window_label.setProperty("role", "muted")
        self.schedule_window_label.setWordWrap(True)
        edit = QPushButton("Edit schedule")
        edit.clicked.connect(self._open_scheduler)
        sec_sched.body().addWidget(self.schedule_state_label)
        sec_sched.body().addWidget(self.schedule_window_label)
        sec_sched.body().addWidget(edit)
        panel.addWidget(sec_sched)

        panel.addWidget(self._build_extension_section())

        panel.addStretch(1)
        return panel

    def _build_extension_banner(self) -> QWidget:
        """One-time first-run prompt for the browser extension.

        The tray entry and the empty-state hint only reach a user who goes
        looking; this reaches one who does not. It is answered exactly once -
        dismissed, acted on, or made moot by an extension that connects - and
        never returns.
        """
        self.extension_banner = Section("Browser extension")
        text = QLabel(
            "Install the Cove browser extension to capture downloads "
            "automatically."
        )
        text.setProperty("role", "muted")
        text.setWordWrap(True)
        self.extension_banner.body().addWidget(text)

        row = QHBoxLayout()
        row.setSpacing(8)
        firefox = QPushButton("Firefox add-on")
        firefox.setProperty("kind", "accent")
        firefox.clicked.connect(
            lambda: self._open_extension_store(FIREFOX_EXTENSION_URL)
        )
        row.addWidget(firefox)
        chrome = QPushButton("Chrome Web Store")
        chrome.clicked.connect(
            lambda: self._open_extension_store(CHROME_EXTENSION_URL)
        )
        row.addWidget(chrome)
        row.addStretch(1)
        later = QPushButton("Set up later")
        later.clicked.connect(self._dismiss_extension_banner)
        row.addWidget(later)
        self.extension_banner.body().addLayout(row)

        self.extension_banner.setVisible(not self.settings.extension_prompt_shown)
        return self.extension_banner

    def _open_extension_store(self, url: str) -> None:
        """Open one store listing and retire the banner: the user answered."""
        self._dismiss_extension_banner()
        open_url(url)

    def _dismiss_extension_banner(self) -> None:
        self.extension_banner.setVisible(False)
        if self.settings.extension_prompt_shown:
            return
        self.settings.extension_prompt_shown = True
        try:
            self.settings.save()
        except Exception:
            # An unwritable settings file means the banner comes back next
            # launch. That is a nuisance; refusing to hide it now would be
            # worse, and the save failure is reported through other paths.
            logging.getLogger("cove").warning("extension_prompt_save_failed")

    def _build_extension_section(self) -> Section:
        """Whether the browser extension has reached this process yet.

        Presence is per-session and never decays: the extension pings on
        browser startup, so an age-out would report "not detected" for a
        perfectly healthy setup whose browser has simply been open a while.
        """
        section = Section("Browser extension")
        self.extension_pill = StatusPill()
        self._set_extension_state(False)
        hint = QLabel("Reads 'connected' once the extension has talked to Cove.")
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)
        section.body().addWidget(self.extension_pill)
        section.body().addWidget(hint)

        # Hidden until registration actually fails, so a healthy setup shows
        # nothing. Non-modal by design: this is diagnostic, and Cove still
        # runs without the extension.
        self.extension_problem = QWidget()
        problem_row = QHBoxLayout(self.extension_problem)
        problem_row.setContentsMargins(0, 0, 0, 0)
        problem_row.setSpacing(8)
        problem_label = QLabel("Setup problem")
        problem_label.setProperty("role", "muted")
        problem_row.addWidget(problem_label, 1)
        details_btn = QPushButton("Details")
        details_btn.clicked.connect(self._show_extension_setup_details)
        problem_row.addWidget(details_btn, 0)
        self.extension_problem.setVisible(False)
        section.body().addWidget(self.extension_problem)
        return section

    def _set_extension_state(self, seen: bool) -> None:
        self.extension_pill.set_state(
            "ok" if seen else "off",
            "Connected" if seen else "Not detected",
        )

    def note_extension_seen(self) -> None:
        """The extension reached this process (heartbeat or download)."""
        if self._extension_seen:
            return
        self._extension_seen = True
        self._set_extension_state(True)
        # Nothing left to prompt for: it is installed and demonstrably working.
        self._dismiss_extension_banner()

    def note_extension_setup_failed(self, details: str) -> None:
        """Native-host registration failed; say so instead of only logging.

        Independent of the presence indicator: registration can fail for one
        browser while an extension in another is talking to Cove happily.
        """
        self._extension_setup_error = details
        self.extension_problem.setVisible(True)

    def note_legacy_cookie_cleanup_incomplete(self) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(f"{APP_NAME} - download history")
        box.setText(LEGACY_COOKIE_CLEANUP_NOTICE)
        box.setStandardButtons(QMessageBox.Ok)
        self._legacy_cookie_cleanup_notice = box
        box.open()

    def note_aria2_unavailable(self, message: str) -> None:
        """aria2 died mid-session; say it where it cannot be missed.

        Deliberately not `queue.error`: `_on_error` discards the message and
        flashes a generic "Error" in the status pill for four seconds, which
        is the right call for one download failing and the wrong one here.
        This outage is session-fatal - every download from now on fails the
        same way - and the recovery is a thing the user has to do, so the
        text has to actually arrive.
        """
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(f"{APP_NAME} - aria2 stopped")
        box.setText(message)
        box.exec()

    def _show_extension_setup_details(self) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Browser connector not registered")
        box.setText(EXTENSION_SETUP_FAILED_TEXT)
        box.setDetailedText(self._extension_setup_error)
        box.exec()

    def _build_actionbar(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 2, 0, 2)
        row.setSpacing(12)

        self.add_btn = QPushButton("Add download")
        self.add_btn.setProperty("kind", "accent")
        self.add_btn.clicked.connect(self._add_download)
        row.addWidget(self.add_btn)

        self.video_btn = QPushButton("Download video")
        self.video_btn.clicked.connect(self._download_video)
        row.addWidget(self.video_btn)

        self.clip_btn = QPushButton("Add from clipboard")
        self.clip_btn.clicked.connect(self._add_from_clipboard)
        row.addWidget(self.clip_btn)

        self.open_folder_btn = QPushButton("Open downloads folder")
        self.open_folder_btn.setToolTip("Open where new downloads are saved")
        self.open_folder_btn.clicked.connect(self._open_downloads_folder)
        row.addWidget(self.open_folder_btn)

        self.settings_btn = QPushButton("Settings")
        self.settings_btn.clicked.connect(self._open_settings)
        row.addWidget(self.settings_btn)

        self.clear_btn = QPushButton("Clear completed")
        self.clear_btn.clicked.connect(lambda: self._clear_completed(False))
        row.addWidget(self.clear_btn)

        self.logs_btn = QPushButton("Logs")
        self.logs_btn.setToolTip("Open sanitized diagnostics for support")
        self.logs_btn.clicked.connect(lambda: self._open_diagnostics())
        row.addWidget(self.logs_btn)

        row.addStretch(1)

        self.queue_btn = QPushButton("Pause queue")
        self.queue_btn.clicked.connect(self._toggle_queue)
        row.addWidget(self.queue_btn)
        return row

    def _add_shortcut(self, key: str, slot) -> None:
        act = QAction(self)
        act.setShortcut(QKeySequence(key))
        act.triggered.connect(slot)
        self.addAction(act)

    def _wire_signals(self) -> None:
        self.queue.task_added.connect(self._on_task_added)
        self.queue.task_changed.connect(self._on_task_changed)
        self.queue.task_removed.connect(self._on_task_removed)
        self.queue.queue_running_changed.connect(self._on_queue_running_changed)
        self.queue.error.connect(self._on_error)
        self.queue.torrent_consent_needed.connect(self._on_torrent_consent_needed)
        self.scheduler.allowed_changed.connect(self._on_scheduler_changed)

    # ---- duplicate-aware adding -----------------------------------------
    #
    # Video checks its single candidate directly. Other manual adds go
    # through `add_urls_checked` (or, for
    # a `.torrent`, through the queue's `duplicate_check` callback, since
    # the info hash only exists after the file has been parsed). Automated
    # paths - the local API, native messaging, queue restore, retry/resume,
    # `_check_external`, `_materialize_cached_torrent` - keep calling the
    # queue directly and are never prompted.

    @staticmethod
    def _candidate(url: str) -> dedup.Candidate:
        text = (url or "").strip()
        return dedup.Candidate(url=text, info_hash=dedup.magnet_info_hash(text))

    @staticmethod
    def _debrid_provider_host(url: str) -> str:
        """A debrid share/landing host, or "" — for Download File Info eligibility.

        Debrid routing in this version resolves only at launch; preparation is
        network-free. Share links are the shapes that are never an ordinary
        direct download, and they can be recognised locally with the queue's
        own gate: AllDebrid `/f/` and Real-Debrid `/d/` apex share links are
        excluded, while generated delivery subdomains (`*.debrid.it/dl/...`,
        `*.download.real-debrid.com/d/...`) stay eligible — exactly the
        distinction `debrid.share_link_reason` already makes at launch.
        """
        from .debrid import share_link_reason

        reason = share_link_reason(url)
        if reason:
            host = debrid._hostname(url)
            return host or url
        return ""

    def _focus_task(self, tid: int | None) -> None:
        item = self._items.get(tid) if tid is not None else None
        if item is None:
            return
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)
        self.tree.setFocus()

    @staticmethod
    def _duplicate_target(match: dedup.DuplicateMatch) -> Path | None:
        """Where "Open Folder" should point, or None if nothing survives.

        The file itself when it is still there, otherwise the directory it
        was saved into - a user who moved or deleted the file still wants
        to land somewhere useful.
        """
        if not match.out_dir:
            return None
        try:
            folder = Path(match.out_dir)
            if match.filename:
                target = folder / match.filename
                if target.exists():
                    return target
            return folder if folder.is_dir() else None
        except OSError:
            return None

    def _confirm_duplicate(
        self, match: dedup.DuplicateMatch, label: str = ""
    ) -> bool:
        """Warn about one duplicate. True only if the user chose to proceed.

        Cancel is both the default and the Escape button, so dismissing the
        dialog can never start a download. "Download Anyway" applies to this
        add and nothing else: no suppression is stored anywhere.
        """
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        folder: Path | None = None
        focus_btn = None
        open_btn = None
        proceed_btn = None
        if match.category == dedup.COMPLETED:
            box.setWindowTitle("Already downloaded")
            box.setText("This download appears to have already been completed.")
            folder = self._duplicate_target(match)
            if folder is not None:
                open_btn = box.addButton("Open Folder", QMessageBox.ActionRole)
            proceed_btn = box.addButton("Download Again", QMessageBox.AcceptRole)
        else:
            live_torrent = match.identity == dedup.ID_INFO_HASH
            box.setWindowTitle("Already in queue")
            box.setText(
                "This torrent is already in your queue."
                if live_torrent
                else "This download is already in your queue."
            )
            focus_btn = box.addButton("Focus Existing", QMessageBox.ActionRole)
            if not live_torrent:
                # A live torrent cannot be offered "Download Anyway": the
                # engine's own info-hash guard would refuse it, and an
                # action that cannot be honoured is worse than no action.
                proceed_btn = box.addButton(
                    "Download Anyway", QMessageBox.AcceptRole
                )
        detail = label or match.name
        if detail:
            box.setInformativeText(detail)
        cancel_btn = box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        clicked = box.clickedButton()
        if focus_btn is not None and clicked is focus_btn:
            self._focus_task(match.task_id)
            return False
        if open_btn is not None and clicked is open_btn and folder is not None:
            _reveal_in_folder(folder)
            return False
        return proceed_btn is not None and clicked is proceed_btn

    def _confirm_duplicate_batch(
        self, checked: list[tuple[dedup.Candidate, dedup.DuplicateMatch | None]]
    ) -> list[str]:
        """One summary for the whole batch; never one modal per item.

        Returns the URLs to add, in the order they were submitted. Only
        short labels are shown - a signed link's query carries its token
        and a private-tracker magnet carries its passkey, so no full URL
        is ever rendered here.
        """
        dups = [(c, m) for c, m in checked if m is not None]
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("Duplicate downloads")
        box.setText(
            f"{len(dups)} of {len(checked)} downloads already exist in your "
            "queue or completed history."
        )
        shown = [dedup.safe_label(c) for c, _ in dups[:8]]
        if len(dups) > len(shown):
            shown.append(f"...and {len(dups) - len(shown)} more")
        box.setInformativeText("\n".join(shown))
        skip_btn = box.addButton("Skip Duplicates", QMessageBox.AcceptRole)
        all_btn = box.addButton("Add All Anyway", QMessageBox.ActionRole)
        cancel_btn = box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(skip_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is all_btn:
            # Live same-info-hash torrents stay skipped even here: the
            # engine cannot run one twice, whatever the user picks.
            return [c.url for c, m in checked if m is None or m.can_duplicate]
        if clicked is skip_btn:
            return [c.url for c, m in checked if m is None]
        return []

    def _preflight_download_info(
        self, prepared: "PreparedDownload"
    ) -> "PreparedDownload | None":
        """One Download File Info preflight for an eligible manual direct HTTP request.

        Eligibility is mechanical and narrow: exactly one manual request whose
        prepared classification is plain direct HTTP (aria2 backend, no torrent
        provenance, no provider-owned host, no video/HLS engine). Everything
        else — extension, Search, yt-dlp, HLS, torrent, debrid, batch,
        clipboard — returns the prepared request unchanged, so the caller
        commits it through the same single authoritative path the dialog
        uses.

        Returns the request to commit, or None when the user cancelled
        (Cancel/X/Escape: no task, no row, no backend job, and the
        Don't-show-again checkbox is deliberately not persisted). `filename`
        is None when the user left the field blank, which preserves the
        server/backend naming (no URL-basename is ever forced into aria2
        `out`). The chosen `out_dir` replaces only this prepared request's
        destination; the global default and category destinations are never
        mutated here.
        """
        if prepared.backend != "aria2":
            return prepared
        if prepared.source_type != "":
            return prepared
        if not (
            prepared.url.lower().startswith("http://")
            or prepared.url.lower().startswith("https://")
        ):
            # FTP and any other scheme aria2 accepts stay on the legacy path:
            # the preflight is a direct-HTTP feature only. Scheme compare is
            # case-insensitive, matching the queue's own URL acceptance.
            return prepared
        if debrid_provider_host := self._debrid_provider_host(prepared.url):
            return prepared
        dlg = DownloadFileInfoDialog(prepared.url, prepared.out_dir, self)
        if dlg.exec() != DownloadFileInfoDialog.Accepted:
            return None
        if dlg.result_dont_show_again():
            previous = self.settings.show_download_options
            self.settings.show_download_options = False
            try:
                self.settings.save()
            except Exception:
                # The preference is optional; a failed write (unwritable
                # config, transient FS error) must not lose the accepted
                # download. Revert the in-memory value so runtime state does
                # not claim a dismissal that never persisted.
                self.settings.show_download_options = previous
        return replace(
            prepared,
            out_dir=dlg.result_dir() or prepared.out_dir,
            filename=dlg.result_filename(),
        )

    # ---- local .torrent file-choice preflight ---------------------------
    #
    # The queue hands one of these over after it has parsed the `.torrent`,
    # stored Cove's own copy and prepared the request, and before anything
    # durable exists. Everything below runs on the GUI thread, because that
    # is where the queue's worker-completion callback is delivered — the same
    # place the duplicate prompt has always run.

    def _torrent_preflight(self, request) -> "int | None":
        """Show Torrent Contents for one parsed local `.torrent`, in turn.

        FIFO by the order the parses finished, and strictly one modal at a
        time: a second `.torrent` whose parse lands while the first dialog is
        open joins the queue instead of stacking a nested modal on top of it.
        Each request keeps its own manifest, managed copy and prepared
        request, so waiting cannot mix two torrents up.
        """
        if self._preflights_closed:
            # Cove is leaving. Nobody will answer this, so it is discarded
            # rather than shown -- the same end its queued siblings met.
            self.queue.discard_torrent_preflight(request)
            return None
        self._torrent_preflights.append(request)
        if self._torrent_preflight_open:
            # A drain is already running (we are inside its dialog's event
            # loop); it will reach this request when the current one closes.
            return None
        self._torrent_preflight_open = True
        # The task `request` itself produced, if any. A drain can commit
        # several, and the caller asked about exactly one of them -- a drop
        # that reported someone else's task as its own would be a lie.
        committed = None
        try:
            while self._torrent_preflights:
                queued = self._torrent_preflights.popleft()
                tid = self._resolve_torrent_preflight(queued)
                if queued is request:
                    committed = tid
        finally:
            self._torrent_preflight_open = False
        return committed

    def _resolve_torrent_preflight(self, request) -> "int | None":
        """Run one Torrent Contents dialog and answer the queue with it.

        Returns the task the user confirmed, or None for every way this can
        end without one. Callers use it to tell a drop that really did add a
        download from one that added nothing.

        Rejecting (Cancel, Escape, closing the window) commits nothing and
        hands the managed copy back to be cleaned. So does anything that
        fails outright, the commit included: an exception must never be read
        as "download every file", and it must not strand whatever is queued
        behind it either. Everything from constructing the dialog to creating
        the task is therefore inside one guard, and the drain keeps going.
        """
        try:
            dlg = TorrentContentsDialog(
                request.metadata, request.prepared.out_dir, self
            )
            # Tracked only so an explicit Quit can end this modal's event
            # loop; nothing else reads it, and it is cleared the moment the
            # dialog returns.
            self._torrent_contents_dialog = dlg
            try:
                accepted = dlg.exec() == TorrentContentsDialog.Accepted
            finally:
                self._torrent_contents_dialog = None
            selection = dlg.result_selection() if accepted else None
            if not accepted:
                self.queue.discard_torrent_preflight(request)
                return None
            return self.queue.commit_torrent_preflight(request, selection)
        except Exception:
            # `discard_torrent_preflight` still defers to `_info_hash_in_use`,
            # so a task that did get created keeps its managed copy.
            self.queue.discard_torrent_preflight(request)
            self.queue.error.emit(TORRENT_PREFLIGHT_FAILED)
            return None

    def discard_torrent_preflights(self) -> None:
        """Drop every preflight that never got to open, on the way out.

        Only queued requests: one whose dialog is on screen is owned by the
        `exec` above and answers for itself. The user's own `.torrent` files
        are untouched — the queue only ever removes copies from its store.
        """
        while self._torrent_preflights:
            self.queue.discard_torrent_preflight(self._torrent_preflights.popleft())

    # ---- manual magnet metadata preflight -------------------------------
    #
    # A magnet is only an info hash until the swarm answers, so choosing its
    # files needs the metainfo first. The reviewed queue already fetches and
    # verifies it and hands back the *same* `TorrentPreflight` a local
    # `.torrent` produces; everything here is coordination:
    #
    #     manual magnet -> resolver (worker) -> loading modal
    #       -> the existing Torrent Contents preflight -> commit / discard
    #
    # Nothing below parses metainfo, publishes a managed copy, verifies a
    # hash, touches a resolver gid or rebuilds a magnet. Resolution happens
    # once per request; the preflight it returns is what gets committed.

    def _interactive_magnet(self, url: str) -> bool:
        """True for a magnet this window may resolve interactively.

        Narrow on purpose. Only single-URL gestures a person made in the GUI
        reach here at all -- one pasted magnet, one chosen Search result --
        and the queue surface is checked because test doubles and minimal
        callers without the resolver keep their exact prior route.
        """
        from . import torrent

        return bool(torrent.is_magnet(url)) and hasattr(
            self.queue, "resolve_magnet_preflight"
        )

    def _magnet_preflight(
        self, url: str, out_dir: str | None, intake: str = "manual"
    ) -> list[int]:
        """Resolve one magnet's file list, in turn, and act on it.

        FIFO and strictly one interactive preflight at a time: a magnet that
        arrives while another one's modal is up -- a second instance, a
        magnet-handler click, a Search result -- joins the queue rather than
        opening a nested one.

        `intake` is the request's origin, carried through unchanged. It is
        the one thing that differs between the callers: everything else --
        the resolver, both dialogs, the commit and this queue -- is shared,
        which is what stops a Search download and a pasted magnet drifting
        into two workflows.

        Returns the tasks this call's drain actually committed, which is what
        tells a caller like `dropEvent` whether anything was added. It is
        empty whenever the user declined, the metadata never arrived, or the
        request is still queued behind another -- in every one of those cases
        no download exists yet, and saying otherwise would be a lie.
        """
        if self._preflights_closed:
            return []
        request = (url, out_dir, intake)
        self._magnet_requests.append(request)
        if self._magnet_preflight_open:
            # A drain is already running (we are inside its modal's event
            # loop); it will reach this request when the current one ends.
            return []
        self._magnet_preflight_open = True
        committed: list[int] = []
        try:
            while self._magnet_requests:
                request = self._magnet_requests.popleft()
                served = self._provider_served_magnet(*request)
                if served is not None:
                    committed.extend(served)
                    continue
                tid = self._resolve_magnet_request(*request)
                if tid is not None:
                    committed.append(tid)
        finally:
            self._magnet_preflight_open = False
        return committed

    def _provider_served_magnet(
        self, url: str, out_dir: str | None, intake: str
    ) -> "list[int] | None":
        """Serve a magnet from an enabled debrid provider's cache, if held.

        Runs before every local-BitTorrent gate. Those gates (fallback
        preference, proxy honesty, IP disclosure) exist to protect the
        user from peer traffic, and a provider-served torrent has none:
        only the provider is asked, by info hash, and nothing is fetched
        from the swarm. The file list the user chooses from is the
        provider's, so the choice is kept without any metadata fetch.

        Returns None when the ordinary route should continue: no provider
        is enabled, the request is one the resolver already refuses, or the
        provider confirmed it does not hold the torrent. Otherwise the
        request is finished here and the committed task ids are returned
        (empty for Cancel and for every failure). A provider failure is a
        failure, never permission: it ends the request and does not fall
        through to local BitTorrent.
        """
        if self._preflights_closed or not debrid.is_enabled(self.settings):
            return None
        magnet, state, _message = self.queue.magnet_intake_check(url)
        if state or magnet is None:
            # Network-free refusals keep their existing sentence and owner.
            return None
        info_hash = magnet.info_hash
        # Spoken for from here until the rows exist or the request ends, so
        # an API or extension add of the same torrent cannot slip in while a
        # dialog is open. Released before returning None, because the
        # ordinary route claims the hash for itself.
        self.queue.hold_info_hash(info_hash)
        try:
            return self._serve_magnet_from_provider(
                url, out_dir, intake, info_hash,
            )
        finally:
            self.queue.release_info_hash(info_hash)

    def _serve_magnet_from_provider(
        self, url: str, out_dir: str | None, intake: str, info_hash: str,
    ) -> "list[int] | None":
        loading = CachedTorrentCheckDialog(self)
        answer = {"settled": False, "cancelled": False, "cached": None, "error": ""}

        def cancel():
            answer["settled"] = answer["cancelled"] = True
            loading.finish()

        def done(result):
            if answer["settled"] or self._preflights_closed:
                return
            answer["settled"] = True
            answer["cached"], answer["error"] = result
            loading.finish()

        def fetch():
            if answer["settled"]:
                return None, ""
            try:
                return debrid.resolve_torrent(
                    info_hash, self.settings, session=self.queue._bound_session(),
                ), ""
            except debrid.DebridError as exc:
                return None, exc.user_message
            except Exception:
                return None, CACHE_CHECK_FAILED

        loading.cancelled.connect(cancel)
        self._cached_check_dialog = loading
        try:
            self.queue._spawn(
                fetch, on_done=done,
                on_fail=lambda _error: done((None, CACHE_CHECK_FAILED)),
            )
            if not answer["settled"]:
                loading.exec()
        finally:
            answer["settled"] = True
            self._cached_check_dialog = None
        if self._preflights_closed or answer["cancelled"]:
            return []
        if answer["error"]:
            self.queue.error.emit(answer["error"])
            QMessageBox.warning(self, "Torrent cache check failed", answer["error"])
            return []
        cached = answer["cached"]
        if cached is None:
            return None
        save_to = out_dir or self.queue._resolve_category_dir(url)
        try:
            dlg = TorrentContentsDialog(cached, save_to, self)
            self._torrent_contents_dialog = dlg
            try:
                accepted = dlg.exec() == TorrentContentsDialog.Accepted
            finally:
                self._torrent_contents_dialog = None
            if not accepted or self._preflights_closed:
                return []
            # Same thread as every other add, so nothing can claim the
            # torrent between this release and the rows existing.
            self.queue.release_info_hash(info_hash)
            return self.queue.add_cached_torrent_files(
                cached, dlg.result_selection(), save_to, url=url, intake=intake,
            )
        except Exception:
            logging.getLogger("cove").exception("cached_magnet_failed")
            self.queue.error.emit(TORRENT_PREFLIGHT_FAILED)
            return []

    def _resolve_magnet_request(
        self, url: str, out_dir: str | None, intake: str
    ) -> "int | None":
        """Fetch one magnet's metadata, then hand it to Torrent Contents.

        Authorization (policy check and consent) happens first, before any
        loading modal, request, workspace or RPC.

        Returns the task the user confirmed, or None for every way this can
        end without one.

        The modal is closed by whichever result the queue delivers, never by
        the Cancel button, and that is what makes the outcome single-valued.
        Cancel only *asks*; if it wins, the cancellation is the result that
        closes the dialog, and if it loses to a success already being
        finished, the success is. So a stale click cannot discard a preflight
        that was handed over, and a late success cannot reopen a request the
        user already stopped.
        """
        record = None
        try:
            granted = False
            while True:
                if self._preflights_closed:
                    return None
                _magnet, state, message = self.queue.magnet_preflight_check(url)
                if state:
                    # Skip authorization for existing network-free refusals.
                    # The resolver owns their state, sentence and callback.
                    break
                policy = self.queue.local_p2p_policy()
                if policy == P2P_ALLOW:
                    break
                if policy != P2P_NEEDS_CONSENT:
                    message = self.queue.magnet_p2p_policy_message(policy)
                    self.queue.error.emit(message)
                    QMessageBox.information(self, "Torrent file list unavailable", message)
                    return None
                box, accept, settings, remember = build_p2p_consent_box(self, metadata=True)
                box.exec()
                if self._preflights_closed:
                    return None
                clicked = box.clickedButton()
                if clicked is settings:
                    self._open_settings()
                    if self._preflights_closed:
                        return None
                    continue  # a fresh policy decision and a fresh checkbox
                if clicked is not accept:
                    self.queue.error.emit(MAGNET_P2P_CONSENT_DECLINED)
                    return None
                granted = True
                if remember.isChecked():
                    previous = self.settings.torrent_ip_disclosure_shown
                    self.settings.torrent_ip_disclosure_shown = True
                    try:
                        self.settings.save()
                    except Exception:
                        self.settings.torrent_ip_disclosure_shown = previous
                        QMessageBox.warning(self, "Choice could not be saved", P2P_REMEMBER_FAILED)
                        if self._preflights_closed:
                            return None
                break
            if self._preflights_closed:
                return None
            record = _MagnetRequest(self)
            record.resolution = self.queue.resolve_magnet_preflight(
                url, out_dir=out_dir, intake=intake,
                on_resolved=record.resolve, on_failed=record.fail,
                p2p_consent_granted=granted,
            )
            if not record.settled:
                # Refused outright (unparsable magnet, torrent already spoken
                # for) answers inline and never gets a modal.
                dlg = MagnetMetadataDialog(self)
                record.dialog = dlg
                dlg.cancelled.connect(record.cancel)
                self._magnet_loading.append(record)
                try:
                    dlg.exec()
                finally:
                    if record in self._magnet_loading:
                        self._magnet_loading.remove(record)
                    record.dialog = None
        except Exception:
            # Anything that goes wrong around the modal still has to leave
            # this request owning nothing: a resolution already in flight is
            # cancelled, a preflight already delivered is handed back to be
            # cleaned, and the exception is not allowed to escape and strand
            # whatever is queued behind this. Fail closed, exactly as the
            # local `.torrent` preflight does.
            #
            # The toast is deliberately generic, so the cause is logged
            # here or it is lost: this is the path a dead aria2 takes, and
            # without a record the only symptom is "ERROR, nothing
            # downloads" with nothing in the diagnostics to explain it.
            logging.getLogger("cove").exception("magnet_preflight_failed")
            if record is not None:
                record.abandon()
            self.queue.error.emit(TORRENT_PREFLIGHT_FAILED)
            return None
        if record.preflight is not None:
            # An ordinary torrent preflight from here on: the same dialog,
            # the same commit and the same discard as a local `.torrent`.
            return self._torrent_preflight(record.preflight)
        return None

    def _discard_stale_preflight(self, request) -> None:
        """Clean a preflight delivered to a request that had already ended.

        The reviewed resolver delivers exactly one result, so this is defence
        only. Dropping it silently would leak the managed copy and leave the
        info hash held forever; opening a dialog for a finished request would
        be worse.
        """
        self.queue.discard_torrent_preflight(request)

    def discard_magnet_requests(self) -> None:
        """Stop every manual magnet request, on the way out.

        Queued entries own nothing at all, so forgetting them is enough. The
        ones already resolving are stopped through the queue's own shutdown
        path, which claims their delivery before releasing their hold, so no
        completion can publish a preflight behind this. Their modals are then
        closed here, because the result that would normally close them has
        just been suppressed.
        """
        self._magnet_requests.clear()
        cancel = getattr(self.queue, "cancel_magnet_resolutions", None)
        if cancel is not None:
            cancel()
        for record in list(self._magnet_loading):
            # `abandon`, not merely closing the dialog: a request whose
            # `exec` is still trapped under an inner modal may already be
            # holding a delivered preflight, and that has to be given back
            # rather than dispatched once the inner loop unwinds.
            record.abandon()

    def _mega_folder_preflight(self, url: str, out_dir: str | None) -> list[int]:
        """Drain folder requests in turn, including arrivals during a modal."""
        return MainWindow._drain_listings(
            self, "_mega_requests", "_mega_open", self._resolve_mega_folder, url, out_dir)

    def _gofile_share_preflight(self, url: str, out_dir: str | None) -> list[int]:
        """The same turn-taking for Gofile shares."""
        return MainWindow._drain_listings(
            self, "_gofile_requests", "_gofile_open", self._resolve_gofile_share, url, out_dir)

    def _drain_listings(self, requests_attr, open_attr, resolve, url, out_dir) -> list[int]:
        if self._preflights_closed:
            return []
        if not hasattr(self, requests_attr):
            setattr(self, requests_attr, deque())
        pending = getattr(self, requests_attr)
        pending.append((url, out_dir))
        if getattr(self, open_attr, False):
            return []
        setattr(self, open_attr, True)
        created = []
        try:
            while pending and not self._preflights_closed:
                created.extend(resolve(*pending.popleft()))
        finally:
            setattr(self, open_attr, False)
            pending.clear()
        return created

    def _resolve_mega_folder(self, url: str, out_dir: str | None) -> list[int]:
        """List off-thread; cancelled or abandoned requests cannot commit."""
        return MainWindow._resolve_listing(self, url, out_dir, dict(
            title="MEGA Folder", loading="Loading MEGA folder...",
            detail="Cove is fetching the file list through AllDebrid so you can choose files.",
            dialog_attr="_mega_dialog", warning="MEGA folder unavailable",
            duplicate_notice=True,
            unavailable=debrid._MEGA_UNAVAILABLE, errors=(debrid.DebridError,),
            fetch=lambda target: debrid.list_mega_folder(
                target, self.settings, session=self.queue._bound_session()),
            dialog=lambda listing, dest: MegaFolderDialog(listing, dest, self),
            commit=lambda selection, dest: self.queue.add_debrid_files(selection, dest),
        ))

    def _resolve_gofile_share(self, url: str, out_dir: str | None) -> list[int]:
        """List a Gofile share off-thread, then queue only the chosen files."""
        return MainWindow._resolve_listing(self, url, out_dir, dict(
            title="Gofile Files", loading="Loading Gofile share...",
            detail="Cove is fetching the file list from Gofile so you can choose files.",
            dialog_attr="_gofile_dialog", warning="Gofile share unavailable",
            unavailable=gofile.UNAVAILABLE, errors=(gofile.GofileError,),
            fetch=lambda target: gofile.list_share(
                target, self.settings, session=self.queue._bound_session()),
            dialog=lambda listing, dest: GofileFilesDialog(listing, dest, self),
            commit=lambda selection, dest: self.queue.add_gofile_files(selection, dest),
        ))

    def _resolve_listing(self, url: str, out_dir: str | None, flow: dict) -> list[int]:
        """Shared listing flow: fetch off-thread, choose files, commit atomically."""
        loading = MagnetMetadataDialog(self)
        loading.setWindowTitle(flow["title"])
        loading.heading.setText(flow["loading"])
        loading.label.setText(flow["detail"])
        state = {"settled": False, "result": None, "error": ""}
        target = [url]
        errors = flow["errors"]

        def cancel():
            state["settled"] = True
            state["result"] = None
            loading.finish()

        def done(answer):
            if state["settled"] or self._preflights_closed:
                return
            state["settled"] = True
            state["result"], state["error"] = answer
            loading.finish()

        def fetch():
            try:
                if state["settled"]:
                    return None, ""
                return flow["fetch"](target[0]), ""
            except errors as exc:
                return None, exc.user_message
            except Exception:
                return None, flow["unavailable"]
            finally:
                target[0] = ""

        loading.cancelled.connect(cancel)
        setattr(self, flow["dialog_attr"], loading)
        try:
            self.queue._spawn(fetch, on_done=done,
                              on_fail=lambda _error: done((None, flow["unavailable"])))
            if not state["settled"]:
                loading.exec()
        finally:
            state["settled"] = True
            setattr(self, flow["dialog_attr"], None)
        if self._preflights_closed:
            return []
        if state["error"]:
            QMessageBox.warning(self, flow["warning"], state["error"])
            return []
        if state["result"] is None:
            return []
        dest = out_dir or self.settings.download_dir
        dialog = flow["dialog"](state["result"], dest)
        setattr(self, flow["dialog_attr"], dialog)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or self._preflights_closed:
                return []
            try:
                selection = dialog.result_selection()
                created = flow["commit"](selection, dest)
            except errors as exc:
                QMessageBox.warning(self, flow["warning"], exc.user_message)
                return []
            except Exception as exc:
                logging.getLogger("cove").warning("listing_commit_failed type=%s", type(exc).__name__)
                QMessageBox.warning(self, flow["warning"], flow["unavailable"])
                return []
            if (flow.get("duplicate_notice") and not self._preflights_closed
                    and len(created) < len(selection)):
                skipped = len(selection) - len(created)
                message = ("These files are already in your download list." if not created else
                           f"{skipped} of {len(selection)} selected files were already in your "
                           "download list and were skipped.")
                try:
                    box = QMessageBox(QMessageBox.Icon.Information, flow["title"], message,
                                      QMessageBox.StandardButton.Ok, self)
                    setattr(self, flow["dialog_attr"], box)
                    box.exec()
                except Exception as exc:
                    logging.getLogger("cove").warning("listing_notice_failed type=%s", type(exc).__name__)
            return created
        finally:
            setattr(self, flow["dialog_attr"], None)

    def add_urls_checked(
        self, urls: list[str], out_dir: str | None = None, intake: str = "manual"
    ) -> list[int]:
        """Add URLs interactively, warning about anything already present."""
        shares = [url for url in urls if gofile.is_share_url(url)]
        if shares:
            created = []
            for url in shares:
                created.extend(self._gofile_share_preflight(url, out_dir))
            remaining = [url for url in urls if not gofile.is_share_url(url)]
            if remaining and not self._preflights_closed:
                created.extend(self.add_urls_checked(remaining, out_dir, intake))
            return created
        folders = [url for url in urls if debrid.is_mega_folder_url(url)]
        if folders:
            created = []
            for url in folders:
                created.extend(self._mega_folder_preflight(url, out_dir))
            remaining = [url for url in urls if not debrid.is_mega_folder_url(url)]
            if remaining and not self._preflights_closed:
                created.extend(self.add_urls_checked(remaining, out_dir, intake))
            return created
        from .fuckingfast import parse_share_url
        browser_links, remaining = [], []
        for url in urls:
            link = parse_share_url(url)
            if link is None:
                remaining.append(url)
            else:
                browser_links.append(link)
        if browser_links:
            self._submit_browser_fetch(browser_links, out_dir=out_dir)
        urls = remaining
        if not urls:
            return []
        cands = [self._candidate(u) for u in urls if (u or "").strip()]
        if not cands:
            return []
        checked: list[tuple[dedup.Candidate, dedup.DuplicateMatch | None]] = []
        seen: dict[tuple[str, str], dedup.Candidate] = {}
        for cand in cands:
            ident = dedup.identity(cand)
            if ident is not None and ident in seen:
                # A repeat inside this very batch, which the queue cannot
                # know about yet because nothing has been added.
                match = dedup.DuplicateMatch(
                    category=dedup.LIVE,
                    identity=ident[0],
                    name=dedup.safe_label(seen[ident]),
                    can_duplicate=ident[0] != dedup.ID_INFO_HASH,
                )
            else:
                match = self.queue.find_duplicate(
                    cand.url, info_hash=cand.info_hash
                )
                if ident is not None:
                    seen[ident] = cand
            checked.append((cand, match))
        if all(m is None for _, m in checked):
            if len(checked) == 1:
                single = self._add_single_interactive(checked[0][0], out_dir, intake)
                if single is not None:
                    return single
            return self.queue.add_urls(
                [c.url for c, _ in checked], out_dir, intake=intake
            )
        if len(checked) == 1:
            cand, match = checked[0]
            if not self._confirm_duplicate(match, dedup.safe_label(cand)):
                return []
            # Duplicate status affects the confirmation, not the preflight:
            # an eligible single manual direct HTTP URL still gets the
            # Download File Info dialog after "Download Anyway", and a magnet
            # still goes to the metadata preflight -- where the queue's own
            # ownership guard has the final word on whether it may proceed.
            single = self._add_single_interactive(cand, out_dir, intake)
            if single is not None:
                return single
            tid = self.queue.add_url(cand.url, out_dir, intake=intake)
            return [] if tid is None else [tid]
        chosen = self._confirm_duplicate_batch(checked)
        return self.queue.add_urls(chosen, out_dir, intake=intake) if chosen else []

    def _submit_browser_fetch(self, links, out_dir=None):
        from . import config
        from .browser_fetch import BrowserFetchCoordinator
        if getattr(self, "_browser_fetch_coordinator", None) is None:
            self._browser_fetch_coordinator = BrowserFetchCoordinator(
                self.queue, config.DATA_DIR, open_url, self)
            self._browser_fetch_coordinator.finished.connect(self._browser_fetch_finished)
        return self._browser_fetch_coordinator.submit(links, out_dir=out_dir)

    def _browser_fetch_finished(self, failures):
        if failures:
            QMessageBox.warning(self, "Browser downloads", "\n".join(
                f"{failure['id']}: {failure['message']}" for failure in failures))

    def _add_single_interactive(
        self, cand: dedup.Candidate, out_dir: str | None, intake: str
    ) -> "list[int] | None":
        """Take one GUI gesture down its interactive route, or decline it.

        `None` means "not mine": the caller falls through to the exact
        non-interactive path it had before. Only the two single-URL gestures
        a person makes in the window are eligible, and they are eligible for
        different things -- Add Download can preflight a direct HTTP URL as
        well as a magnet, while a Search result is a magnet or nothing.

        The origin travels with the request rather than being re-derived
        later, because by the time the metadata arrives the row it was chosen
        from may be gone.
        """
        if intake == "manual":
            return self._add_single_manual(cand, out_dir)
        if intake == "search" and self._interactive_magnet(cand.url):
            # A Search result's files cannot be chosen until its metadata
            # exists, exactly as for a pasted magnet -- so it goes to the
            # same coordinator, and nothing durable is created until the
            # user has confirmed what to download.
            return self._magnet_preflight(cand.url, out_dir, intake)
        return None

    def _add_single_manual(
        self, cand: dedup.Candidate, out_dir: str | None
    ) -> list[int]:
        """Add one manual URL through the preflight-aware single path.

        With `show_download_options` enabled the Download File Info dialog
        runs; otherwise (or when the request is ineligible/rejected) the
        exact legacy `add_url` behavior is preserved. Exactly one task is
        ever committed.

        A magnet leaves here before either: its files cannot be chosen until
        its metadata exists, so it goes to the metadata preflight instead.
        """
        if self._interactive_magnet(cand.url):
            return self._magnet_preflight(cand.url, out_dir, "manual")
        if (
            getattr(getattr(self, "settings", None), "show_download_options", True)
            is not True
        ):
            # Setting off: the exact legacy path, no dialog and no double
            # preparation.
            tid = self.queue.add_url(
                cand.url, out_dir, intake="manual",
                source_type=cand.source_type,
                info_hash=cand.info_hash,
            )
            return [] if tid is None else [tid]
        if not hasattr(self.queue, "prepare_url"):
            # Test doubles and minimal callers without the prepare/commit
            # surface keep the exact legacy single-add behavior.
            tid = self.queue.add_url(
                cand.url, out_dir, intake="manual",
                source_type=cand.source_type,
                info_hash=cand.info_hash,
            )
            return [] if tid is None else [tid]
        prepared = self.queue.prepare_url(
            cand.url, out_dir=out_dir, source_type=cand.source_type,
            info_hash=cand.info_hash, intake="manual",
        )
        if prepared is None:
            # Rejected during classification: prepare_url already emitted
            # the error once; nothing to commit.
            return []
        prepared = self._preflight_download_info(prepared)
        if prepared is None:
            # The user cancelled the dialog: discard.
            return []
        tid = self.queue.commit_prepared(prepared)
        return [] if tid is None else [tid]

    def add_search_result(self, result: SearchResult) -> list[int]:
        """Download one selected built-in Search result.

        Search owns nothing past this line: only the magnet the source
        already normalised crosses over, and the ordinary intake gate keeps
        duplicate checking, consent, debrid resolution and the torrent
        fallback. No second download path is created for Search.

        Being a magnet, it now goes to the interactive metadata preflight the
        same way a pasted one does -- one resolution, the existing loading
        modal, the existing Torrent Contents dialog -- so a Search download
        is a choice of files rather than the whole torrent. What arrives here
        is the result object itself, captured when the user activated it, so
        the rows underneath may be re-sorted, replaced or cleared while its
        metadata loads without the request following them.
        """
        return self.add_urls_checked([result.magnet], intake="search")

    def add_url_interactive(self, url: str) -> None:
        """Entry point for command-line and second-instance magnets."""
        self.add_urls_checked([url])

    # ---- actions --------------------------------------------------------

    def _download_video(self) -> None:
        dlg = AddVideoDialog(self, lookup_plan=self.queue.video_lookup_plan)
        if dlg.exec() != AddVideoDialog.Accepted:
            return
        url = dlg.get_url()
        cand = dedup.Candidate(url, source_type=SOURCE_VIDEO)
        match = self.queue.find_duplicate(url, source_type=SOURCE_VIDEO)
        if match and not self._confirm_duplicate(match, dedup.safe_label(cand)):
            return
        # Auto is the absence of a choice, so it adds the same request as before.
        height, container = dlg.get_video_height(), dlg.get_video_container()
        audio = dlg.get_audio_choice()
        options = {
            **({"video_height": height} if height else {}),
            **({"video_container": container} if container else {}),
            **({"audio_choice": audio} if audio else {}),
        }
        self.queue.add_url(url, intake="manual", source_type=SOURCE_VIDEO, **options)

    def _add_download(self) -> None:
        dlg = AddDownloadDialog(self.settings, self)
        if dlg.exec() != AddDownloadDialog.Accepted:
            return
        if dlg.torrent_path:
            self.settings.download_dir = dlg.get_dir()
            self.settings.save()
            self._refresh_folder_chip()
            self.queue.add_torrent_file(
                dlg.torrent_path,
                dlg.get_dir(),
                duplicate_check=self._confirm_duplicate,
                precommit=self._torrent_preflight,
            )
            self._maybe_offer_magnet_handler()
            return
        urls = dlg.get_urls()
        if not urls:
            QMessageBox.information(self, "Nothing to add", "No URLs detected.")
            return
        self.settings.download_dir = dlg.get_dir()
        self.settings.save()
        self._refresh_folder_chip()
        self.add_urls_checked(urls)

        from . import torrent

        if any(torrent.is_magnet(u) for u in urls):
            self._maybe_offer_magnet_handler()

    def _maybe_offer_magnet_handler(self) -> bool:
        """Offer once, the first time the user adds a magnet or torrent.

        A first-run prompt would arrive before the user knows what Cove does.
        Someone who just pasted a magnet has demonstrated the exact need.
        Returns True when the offer was shown.
        """
        settings = self.settings
        if getattr(settings, "magnet_prompt_shown", False):
            return False
        try:
            state = magnet_handler.status()
        except Exception:
            return False
        if not state.supported or state.is_default:
            return False

        accepted = _ask_magnet_offer(self)
        settings.magnet_prompt_shown = True
        # The question has now been asked directly, so the startup migration
        # heuristic (which only exists to infer an answer nobody gave) must
        # never fire after this, whichever way the user answered.
        settings.magnet_setting_missing = False
        if accepted:
            try:
                magnet_handler.enable()
            except Exception:
                # The user already answered; a broken enable() must not
                # surface into the Add-dialog accept path or re-ask later.
                pass
            # Set regardless of whether enable() could confirm the default,
            # or raised outright. On Windows it never can: the user still
            # has to choose Cove in Settings. The preference means "keep the
            # registration repaired", which is what an accepting user wants
            # either way.
            settings.magnet_handler_enabled = True
        try:
            settings.save()
        except Exception:
            pass
        return True

    def _on_torrent_consent_needed(self, tid: int) -> None:
        """Ask once, before Cove's first local BitTorrent transfer.

        The queue emits this signal from the GUI thread and starts nothing
        until the answer comes back, so no worker ever waits on a modal and
        no peer connection is opened before the user has said yes.
        """
        box, download_button, settings_button, remember = build_p2p_consent_box(self)
        box.exec()
        clicked = box.clickedButton()
        if clicked is settings_button:
            # The task stays parked in the queue while Settings is open, so
            # the notice's checkbox is discarded here on purpose: the user
            # has not chosen to download yet.
            self._open_settings()
            self.queue.torrent_consent_reevaluate(tid)
            return
        self.queue.torrent_consent(
            tid,
            clicked is download_button,
            remember=remember.isChecked(),
        )

    def _add_from_clipboard(self) -> None:
        text = QGuiApplication.clipboard().text() or ""
        urls = extract_urls(text)
        if not urls:
            QMessageBox.information(
                self, "Clipboard empty", "No URLs found on the clipboard."
            )
            return
        dlg = ClipboardBatchDialog(urls, self.settings, self)
        if dlg.exec() == ClipboardBatchDialog.Accepted:
            chosen = dlg.selected()
            if chosen:
                selected_dir = dlg.get_dir()
                self.add_urls_checked(chosen, selected_dir, intake="clipboard")

    def _paste_urls(self) -> None:
        text = QGuiApplication.clipboard().text() or ""
        urls = extract_urls(text)
        if urls:
            self.add_urls_checked(urls)

    def _toggle_selected(self) -> None:
        for tid in self._selected_tids():
            t = self.queue.tasks.get(tid)
            if not t:
                continue
            if t.status in {"queued", "active"}:
                self.queue.pause(tid)
            elif t.status in {"paused", "error"}:
                self.queue.resume(tid)

    def _toggle_queue(self) -> None:
        if self.queue.is_running:
            self.queue.stop_queue()
        else:
            self.queue.start_queue()

    def _open_scheduler(self) -> None:
        dlg = SchedulerDialog(self.settings.schedule, self.settings, self)
        if dlg.exec() == SchedulerDialog.Accepted:
            self.settings.schedule = dlg.result_window()
            self.settings.time_format_24h = dlg.use_24h_format()
            self.settings.save()
            self.scheduler.update_window(self.settings.schedule)
            self._refresh_status_pill()
            self._refresh_schedule_section()

    def _open_extension_help(self) -> None:
        """Explain the browser extension and offer both store listings."""
        box = QMessageBox(self)
        box.setWindowTitle("Browser extension")
        box.setText(EXTENSION_HELP_TEXT)
        firefox = box.addButton("Firefox add-on", QMessageBox.ActionRole)
        chrome = box.addButton("Chrome Web Store", QMessageBox.ActionRole)
        box.addButton("Close", QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is firefox:
            open_url(FIREFOX_EXTENSION_URL)
        elif clicked is chrome:
            open_url(CHROME_EXTENSION_URL)

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.settings, self)
        if dlg.exec() == SettingsDialog.Accepted:
            self.concurrent_spin.blockSignals(True)
            self.concurrent_spin.setValue(self.settings.max_concurrent)
            self.concurrent_spin.blockSignals(False)
            self.speed_unit.blockSignals(True)
            self.speed_unit.setCurrentText(self.settings.speed_limit_unit)
            self.speed_unit.blockSignals(False)
            configure_speed_spin(
                self.speed_spin,
                self.settings.speed_limit_unit,
                self.settings.overall_speed_limit_kbps,
            )
            self.speed_always_on.blockSignals(True)
            self.speed_always_on.setChecked(self.settings.speed_limiter_enabled)
            self.speed_always_on.blockSignals(False)
            self.queue.set_max_concurrent(self.settings.max_concurrent)
            self._apply_speed_limit()
            self._refresh_schedule_section()
            self._refresh_folder_chip()

    def _clear_completed(self, delete_files: bool) -> None:
        completed = [t for t in self.queue.tasks.values() if t.status == "completed"]
        if not completed:
            return
        if delete_files:
            ans = QMessageBox.question(
                self,
                "Delete completed files?",
                f"This permanently deletes {len(completed)} file(s) from disk.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return
        self.queue.clear_completed(delete_files=delete_files)

    def _on_speed_value_changed(self, value: float) -> None:
        self.settings.overall_speed_limit_kbps = speed_value_to_kbps(
            value, self.speed_unit.currentText()
        )
        self.settings.save()
        self._apply_speed_limit()

    def _on_speed_unit_changed(self, unit: str) -> None:
        self.settings.speed_limit_unit = unit
        configure_speed_spin(
            self.speed_spin, unit, self.settings.overall_speed_limit_kbps
        )
        self.settings.save()

    def _on_speed_enabled_toggled(self, checked: bool) -> None:
        self.settings.speed_limiter_enabled = checked
        self.settings.save()
        self._apply_speed_limit()

    def _apply_speed_limit(self) -> None:
        """Push the effective limit (kbps if enabled, else 0) to aria2."""
        kbps = self.settings.overall_speed_limit_kbps
        effective = kbps if self.settings.speed_limiter_enabled else 0
        self.queue.set_overall_speed_limit(effective)
        cap = _human_cap(effective)
        self.stats.set_value("Speed limit", cap)

    # ---- context menu --------------------------------------------------

    def _selected_tids(self) -> list[int]:
        return [int(it.data(0, Qt.UserRole)) for it in self.tree.selectedItems()]

    def _remove_selected(self, *, delete_file: bool) -> None:
        tids = self._selected_tids()
        if not tids:
            return
        if delete_file:
            ans = QMessageBox.question(
                self,
                "Delete files?",
                f"This permanently deletes {len(tids)} file(s) from disk.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return
        for tid in tids:
            self.queue.remove(tid, delete_file=delete_file)

    def _clear_all(self) -> None:
        tids = list(self.queue.tasks.keys())
        if not tids:
            return
        ans = QMessageBox.question(
            self,
            "Clear all downloads?",
            f"Remove all {len(tids)} downloads from the list? Files on disk are kept.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return
        for tid in tids:
            # The prompt above promises files on disk are kept, so this must
            # not fall into the abandon-and-clean default that explicit
            # per-task removal uses.
            self.queue.remove(tid, delete_file=False, keep_incomplete=True)

    def _open_diagnostics(self, task_id: int | None = None) -> None:
        """Open the single Diagnostics window, optionally pre-filtered.

        Never changes task state: a failed row stays failed, this only shows
        what was already recorded about it.
        """
        try:
            from .diagnostics_window import show_diagnostics

            return show_diagnostics(parent=None, task_id=task_id)
        except Exception:
            logging.getLogger("cove").warning("diagnostics_window_failed")
            return None

    def _add_source_action(self, menu, task) -> None:
        """Add "View source" for `task`. Available in every status: the
        origin of a download is just as worth checking when it failed."""
        act = menu.addAction("View source")
        act.triggered.connect(
            lambda _=False, t=task: self._show_source_details(t)
        )

    def _show_source_details(self, task) -> None:
        SourceDetailsDialog(task, self).exec()

    def _open_context_menu(self, pos) -> None:
        menu = QMenu(self)
        item = self.tree.itemAt(pos)

        if item is not None:
            tid = item.data(0, Qt.UserRole)
            task = self.queue.tasks.get(tid)
            selected = self._selected_tids()
            if task is not None:
                # If the right-clicked row isn't part of the existing
                # selection, treat the click as selecting just that row.
                if tid not in selected:
                    self.tree.setCurrentItem(item)
                    selected = [tid]
                # Open / reveal — for finished or in-progress files.
                file_path = self._task_path(task)
                if task.status == "completed" and file_path is not None:
                    open_a = menu.addAction("Open file")
                    open_a.setEnabled(file_path.exists())
                    open_a.triggered.connect(
                        lambda _=False, p=file_path: _open_path(p)
                    )
                if file_path is not None:
                    reveal_a = menu.addAction("Show in folder")
                    reveal_a.setEnabled(
                        file_path.exists() or file_path.parent.exists()
                    )
                    reveal_a.triggered.connect(
                        lambda _=False, p=file_path: _reveal_in_folder(p)
                    )
                if task.status == "completed" or file_path is not None:
                    menu.addSeparator()
                if task.status in {"queued", "active"} and task.backend != "ffmpeg":
                    menu.addAction("Pause").triggered.connect(
                        lambda: [self.queue.pause(t) for t in selected]
                    )
                if task.status == "queued":
                    menu.addAction("Start now").triggered.connect(
                        lambda: [self.queue.force_start(t) for t in selected]
                    )
                if task.status == "paused" and task.backend != "ffmpeg":
                    menu.addAction("Resume").triggered.connect(
                        lambda: [self.queue.resume(t) for t in selected]
                    )
                if task.status == "error":
                    retry_a = menu.addAction("Retry")
                    retry_a.triggered.connect(
                        lambda: [self.queue.resume(t) for t in selected]
                    )
                    logs_a = menu.addAction("View logs")
                    logs_a.triggered.connect(
                        lambda _=False, i=tid: self._open_diagnostics(task_id=i)
                    )
                menu.addSeparator()
                self._add_source_action(menu, task)
                menu.addSeparator()
                menu.addAction("Remove\tDel").triggered.connect(
                    lambda: self._remove_selected(delete_file=False)
                )
                menu.addAction("Remove and delete file").triggered.connect(
                    lambda: self._remove_selected(delete_file=True)
                )
                menu.addSeparator()

        # Always-available bulk actions (shown on rows and on empty space).
        completed_count = sum(
            1 for t in self.queue.tasks.values() if t.status == "completed"
        )
        a = menu.addAction(f"Clear completed ({completed_count})")
        a.setEnabled(completed_count > 0)
        a.triggered.connect(lambda: self._clear_completed(False))
        b = menu.addAction("Clear all")
        b.setEnabled(bool(self.queue.tasks))
        b.triggered.connect(self._clear_all)

        menu.exec(self.tree.viewport().mapToGlobal(pos))

    # ---- queue handlers ------------------------------------------------

    def _on_task_added(self, tid: int) -> None:
        task = self.queue.tasks.get(tid)
        if not task:
            return
        item = QTreeWidgetItem(["", "", "", "", ""])
        item.setData(0, Qt.UserRole, tid)
        self.tree.addTopLevelItem(item)
        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setTextVisible(True)
        self.tree.setItemWidget(item, COL_PROGRESS, bar)
        self._items[tid] = item
        self._bars[tid] = bar
        self._render(task)
        self._refresh_status_pill()

    def _on_task_changed(self, tid: int) -> None:
        task = self.queue.tasks.get(tid)
        if task:
            self._maybe_notify(task)
            self._render(task)
            self._refresh_stats()
            self._refresh_status_pill()

    def _maybe_notify(self, task: DownloadTask) -> None:
        if task.status not in ("error", "completed"):
            # Task left a terminal state (e.g. retried) — allow re-notification.
            self._notified_status.pop(task.id, None)
            return
        if self._notified_status.get(task.id) == task.status:
            return
        self._notified_status[task.id] = task.status
        if self._tray is None:
            return
        name = task.filename or task.url
        if task.status == "error" and self.settings.notify_on_error:
            if task.source_type == SOURCE_VIDEO:
                # A page can supply a title containing its own signed address.
                name = "Video"
            self._tray.showMessage(
                "Download failed",
                f"{name}\n{task.error or 'Unknown error'}",
                QSystemTrayIcon.MessageIcon.Critical,
                8000,
            )
        elif task.status == "completed" and self.settings.notify_on_complete:
            self._tray.showMessage(
                "Download complete",
                name,
                QSystemTrayIcon.MessageIcon.Information,
                5000,
            )

    def _on_task_removed(self, tid: int) -> None:
        self._notified_status.pop(tid, None)
        item = self._items.pop(tid, None)
        self._bars.pop(tid, None)
        if item:
            idx = self.tree.indexOfTopLevelItem(item)
            if idx >= 0:
                self.tree.takeTopLevelItem(idx)
        self._refresh_stats()
        self._refresh_status_pill()

    def _on_queue_running_changed(self, running: bool) -> None:
        self.queue_btn.setText("Pause queue" if running else "Start queue")
        self.queue_btn.setProperty("kind", "" if running else "accent")
        self.queue_btn.style().unpolish(self.queue_btn)
        self.queue_btn.style().polish(self.queue_btn)
        self._refresh_status_pill()

    def _on_scheduler_changed(self, allowed: bool) -> None:
        self.queue.set_scheduler_allowed(allowed)
        self._refresh_status_pill()
        self._refresh_schedule_section()

    def _on_error(self, msg: str) -> None:
        # Don't be intrusive — flash it in the status pill briefly.
        self.status_pill.set_state("error", "Error")
        QTimer.singleShot(4000, self._refresh_status_pill)

    # ---- rendering -----------------------------------------------------

    def _render(self, task: DownloadTask) -> None:
        item = self._items.get(task.id)
        bar = self._bars.get(task.id)
        if not item or not bar:
            return
        name = task.filename or task.url
        item.setText(COL_NAME, name)
        item.setToolTip(COL_NAME, task.error or task.url)
        item.setText(COL_STATUS, task_status_label(task))
        # Persistent state coloring on the Status column so an error (or
        # paused) row stays visually distinct after the StatusPill flash
        # has reverted.
        if task.status == "error":
            item.setForeground(COL_STATUS, QColor(theme.REC))
            if task.error:
                item.setToolTip(COL_STATUS, task.error)
        elif task.status == "paused":
            item.setForeground(COL_STATUS, QColor(theme.WARN))
            item.setToolTip(COL_STATUS, "")
        elif task.status == "completed":
            item.setForeground(COL_STATUS, QColor(theme.ACCENT))
            item.setToolTip(COL_STATUS, "")
        else:
            item.setForeground(COL_STATUS, QColor(theme.TEXT_DIM))
            item.setToolTip(COL_STATUS, "")
        completed = task.interpolated_completed_bytes()
        if task.total_bytes > 0:
            pct = completed * 100 // task.total_bytes
            bar.setValue(pct)
            seg_hint = f" [{task.segments}x]" if task.segments > 1 and task.backend != "ffmpeg" else ""
            bar.setFormat(f"{pct}%{seg_hint}")
        else:
            bar.setValue(100 if task.status == "completed" else 0)
            bar.setFormat("100%" if task.status == "completed" else "—")
        if task.num_pieces > 0 and task.bitfield:
            done = sum(1 for b in _hex_to_bits(task.bitfield, task.num_pieces) if b)
            bar.setToolTip(f"Pieces: {done}/{task.num_pieces}")
        if task.backend == "ffmpeg":
            if task.total_bytes > 0:
                e, d = task.completed_bytes, task.total_bytes
                item.setText(COL_SIZE, f"{e // 60}:{e % 60:02d} / {d // 60}:{d % 60:02d}")
            else:
                item.setText(COL_SIZE, "--")
        elif task.backend == "yt-dlp" and task.status == "completed" and task.total_bytes == 0:
            item.setText(COL_SIZE, "—")
        else:
            size_text = (
                f"{_human_bytes(completed)} / {_human_bytes(task.total_bytes)}"
                if task.total_bytes
                else _human_bytes(completed)
            )
            item.setText(COL_SIZE, size_text)
        if task.backend == "ffmpeg" and task.status == "active":
            item.setText(COL_SPEED, task.error or "")
        else:
            item.setText(COL_SPEED, _speed_eta(task, completed))

    def _slow_tick(self) -> None:
        self._refresh_stats()
        self._refresh_status_pill()

    def _smooth_tick(self) -> None:
        # Re-render only active rows; everything else is static between
        # aria2 polls so re-rendering it would just be wasted work.
        for tid, task in list(self.queue.tasks.items()):
            if task.status == "active":
                self._render(task)

    def stop_ui_timers(self) -> None:
        """Stop the repaint timers before teardown so they can't fire on
        already-destroyed progress-bar widgets during shutdown."""
        self._tick.stop()
        self._smooth.stop()

    def changeEvent(self, event) -> None:
        # Keep the titlebar maximize glyph in sync when the window state
        # changes by any path (OS shortcut, snapping), not just our button.
        if event.type() == QEvent.WindowStateChange:
            self.titlebar.sync_max_glyph()
        super().changeEvent(event)

    def _refresh_stats(self) -> None:
        active = 0
        queued = 0
        speed = 0
        for t in self.queue.tasks.values():
            if t.status == "active":
                active += 1
                speed += t.download_speed
            elif t.status == "queued":
                queued += 1
        kbps = self.settings.overall_speed_limit_kbps
        if kbps == 0 or not self.settings.speed_limiter_enabled:
            cap_text = "Off"
        else:
            cap_text = _human_cap(kbps)
        self.stats.set_value("Active", str(active))
        self.stats.set_value("Queued", str(queued))
        self.stats.set_value("Total", _human_speed(speed) if speed > 0 else "—")
        self.stats.set_value("Speed limit", cap_text)

    def _refresh_status_pill(self) -> None:
        if not self.queue.is_running:
            self.status_pill.set_state("paused", "Queue paused")
            return
        if self.settings.schedule.enabled and not self.scheduler.allowed:
            self.status_pill.set_state("off", "Outside schedule")
            return
        active = any(t.status == "active" for t in self.queue.tasks.values())
        queued = any(t.status == "queued" for t in self.queue.tasks.values())
        if active:
            self.status_pill.set_state("ok", "Running")
        elif queued:
            self.status_pill.set_state("ok", "Queued")
        else:
            self.status_pill.set_state("ok", "Idle")

    def _refresh_schedule_section(self) -> None:
        s = self.settings.schedule
        if not s.enabled:
            self.schedule_state_label.setText("Off")
            self.schedule_window_label.setText("Downloads run any time.")
            return
        days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        on_days = ", ".join(days[d] for d in sorted(s.days)) or "no days"
        start = _fmt_time(s.start_hour, s.start_minute, self.settings.time_format_24h)
        end = _fmt_time(s.end_hour, s.end_minute, self.settings.time_format_24h)
        self.schedule_state_label.setText(f"{start} – {end}")
        tag = "within window" if self.scheduler.allowed else "outside window"
        self.schedule_window_label.setText(f"{on_days} · {tag}")

    # ── Output folder / file actions ──────────────────────────────

    def _task_path(self, task: DownloadTask) -> Path | None:
        """Best-effort path to a task's destination file. Returns None if
        the filename hasn't been resolved by aria2 yet."""
        if not task.filename:
            return None
        return Path(task.out_dir) / task.filename

    def _open_downloads_folder(self) -> None:
        """Open the configured default download folder. If it doesn't
        exist yet, fall back to the user's home directory."""
        path = Path(self.settings.download_dir)
        if not path.exists():
            path = Path.home()
        _open_path(path)

    def _refresh_folder_chip(self) -> None:
        path = self.settings.download_dir
        self.footer.set_folder(path, _truncate_path(path))

    # ── Drag-and-drop URL ingest ──────────────────────────────────

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # type: ignore[override]
        md = event.mimeData()
        if md.hasUrls() or md.hasText():
            event.acceptProposedAction()
        else:
            event.ignore()

    def _torrent_enabled(self) -> bool:
        return getattr(self.settings, "torrent_support_enabled", False) is True

    def dropEvent(self, event: QDropEvent) -> None:  # type: ignore[override]
        md = event.mimeData()
        urls: list[str] = []
        locals_: list[str] = []
        if md.hasUrls():
            for u in md.urls():
                s = u.toString()
                if s:
                    urls.append(s)
                locals_.append(u.toLocalFile())
        torrents = torrent_drop_paths(locals_, self._torrent_enabled())
        # Browsers usually also include text/plain — and on some Linux
        # setups that's the only thing they hand over. Fall back to it.
        if md.hasText():
            for line in md.text().splitlines():
                s = line.strip()
                if s and s not in urls:
                    urls.append(s)
        urls = [u for u in urls if not u.startswith("file://")]
        if not urls and not torrents:
            event.ignore()
            return
        for path in torrents:
            self.queue.add_torrent_file(
                path,
                self.settings.download_dir,
                duplicate_check=self._confirm_duplicate,
                precommit=self._torrent_preflight,
            )
        added = self.add_urls_checked(urls) if urls else []
        if added or torrents:
            event.acceptProposedAction()
        else:
            event.ignore()


def _fmt_time(hour: int, minute: int, use_24h: bool) -> str:
    if use_24h:
        return f"{hour:02d}:{minute:02d}"
    period = "AM" if hour < 12 else "PM"
    h12 = hour % 12 or 12
    return f"{h12}:{minute:02d} {period}"


def _status_label(s: str) -> str:
    return {
        "queued": "Queued",
        "active": "Downloading",
        "paused": "Paused",
        "completed": "Done",
        "error": "Error",
    }.get(s, s)


def task_status_label(task) -> str:
    """The status column for one task.

    A magnet whose metadata aria2 is still fetching is active but has no
    byte count yet; showing it as "Downloading" against an empty progress
    bar reads as a stall, and showing 0 of 0 bytes reads as finished.
    """
    if task.status == "active" and getattr(task, "phase", "") == PHASE_METADATA:
        return "Fetching metadata"
    if task.status == "active" and getattr(task, "phase", "") == PHASE_MERGING:
        return "Merging"
    if task.status == "active" and getattr(task, "phase", "") == PHASE_CONVERTING:
        # M4A and Opus normally take the site's own audio out unchanged.
        return "Converting" if task.audio_choice.startswith("mp3") else "Extracting"
    if task.status == "active" and getattr(task, "phase", "") == PHASE_PAUSING:
        return "Pausing"
    if task.status == "active" and getattr(task, "phase", "") == PHASE_PREPARING:
        return "Preparing"
    return _status_label(task.status)
