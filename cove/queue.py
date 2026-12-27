"""Queue manager: tracks download tasks, enforces a concurrency cap, and
mediates between the UI and the aria2 RPC client.

State machine per task:
    queued -> active -> (paused -> active)* -> (completed | error | removed)

The QueueManager itself runs entirely on the Qt main thread. RPC calls
fan out to background QThreadPool workers; results come back via signals.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Optional
from urllib.parse import urlsplit

from PySide6.QtCore import QCoreApplication, QObject, QProcess, QProcessEnvironment, QRunnable, QThreadPool, QTimer, Signal, Slot

from . import db, debrid, dedup, diagnostics, extractor_group, gofile, netiface, torrent
from .aria2 import Aria2Error, Aria2RPC, Aria2RpcError, bittorrent_enabled, generate_gid
from .config import MAX_CONNECTIONS_PER_SERVER, Settings
from .debrid import DebridError
from .hls import referrer_origin
from .output_paths import (
    MissingEngineOutputError,
    OutputPathError,
    WorkDirectory,
    adopt_work_directory,
    cleanup_work_directory,
    create_work_directory,
    media_output_filename,
    media_requested_stem,
    precreate_sparse_output,
    publish_output,
    validate_engine_output,
    validate_public_filename,
)
from .torrent import TorrentError

URL_RE = re.compile(r"https?://\S+|ftp://\S+|magnet:\?\S+", re.IGNORECASE)
# How long a stopped extractor run may take to leave nothing alive, and how
# long quit waits for the same. Past either, termination is unconfirmed.
# The shutdown allowance covers the stops and then the cleanup attempts that follow them: nothing
# new is begun once it is spent, but a filesystem call already underway cannot be interrupted.
_EXTRACTOR_STOP_SECONDS = 5
_EXTRACTOR_SHUTDOWN_SECONDS = 3
# Windows ends a killed process asynchronously, so even a forced kill can stay pending behind I/O.
# This much longer, a tree stop is given up on: unconfirmed, its directory out of reuse.
_EXTRACTOR_STOP_GRACE_MS = 2000
# Windows keeps a killed process's files busy (a sharing violation) for a moment while the
# process is torn down, so cleaning right after a confirmed stop is retried for about 2.5 s.
_BUSY_WINERRORS = (32, 33)
_CLEANUP_BUSY_RETRY_MS = (50, 100, 200, 400, 800, 1000)


def _stop_cleanup_options(extractor_tree: bool) -> dict:
    """Keyword options for cleaning right after a stop: Windows waits out files a killed process still holds."""
    return {"busy_retries": _CLEANUP_BUSY_RETRY_MS} if extractor_tree and sys.platform == "win32" else {}


def _windows_taskkill_argv(pid: int) -> list[str] | None:
    """Command that ends a launcher and every process below it, or None if it cannot be built.

    taskkill finds the tree through the parent, so the launcher has to be alive when it runs.
    """
    root = os.environ.get("SystemRoot")
    if not pid or not root:
        return None
    return [os.path.join(root, "System32", "taskkill.exe"), "/F", "/T", "/PID", str(pid)]


_EXTRACTOR_UNSETTLED_MESSAGE = (
    "The download ended while parts of it were still running, so Cove kept its files "
    "and published nothing. Add it again to retry."
)
_EXTRACTOR_ISOLATION_MESSAGE = (
    "Cove cannot start video downloads in a process group of its own on this system, "
    "so it cannot stop them safely. Install util-linux (setsid) or update PySide6."
)
_MEDIA_URL_UNSUPPORTED_MESSAGE = (
    "Only standard YouTube video page addresses can be downloaded through a specific network interface. "
    'Select "Any interface" under Settings → BitTorrent, or use another source.'
)

# Suffixes yt-dlp leaves behind mid-run. None of these is ever the finished
# file, so they can never be the single legitimate publication candidate.
# Matched with a trailing word boundary rather than by equality because a
# fragmented download is written as "<target>.part-Frag3", which a plain
# ".part" comparison would let through - and publishing one fragment would
# present a broken download as a finished one. ".partial" and similar real
# extensions are left alone: the boundary only allows a non-word character
# after the known name.
_ENGINE_INTERMEDIATE_SUFFIX_RE = re.compile(r"^\.(?:part|ytdl|temp|aria2)\b", re.IGNORECASE)
# yt-dlp names per-format streams "<stem>.f137.<ext>" before merging them.
#
# This is deliberately a shape rule, not a proof: a user could in theory pick
# the basename "video.f137.mp4" themselves, and that file would be excluded
# too. That trade is intentional. Inside a yt-dlp work directory an f###-shaped
# name is not unambiguously the finished output, and the fallback exists only
# to recover ONE unambiguously legitimate final file. A false negative costs a
# failed task and leaves the file untouched - exactly what happened before this
# fallback existed. A false positive publishes an unmerged stream as the
# finished download and marks it completed. Prefer the false negative.
#
# Do not add special cases trying to tell a "real" video.f137.mp4 from an
# intermediate, and do not correlate against yt-dlp's format selection: both
# turn a cheap invariant into a guess.
_ENGINE_FRAGMENT_STEM_RE = re.compile(r"\.f\d+$")

# Sidecars yt-dlp writes alongside the media file. Cove never asks for these,
# but a user's own yt-dlp config can (--write-thumbnail, --write-info-json,
# --write-subs), and they land in the same private work directory. If the media
# output is what went missing, a lone sidecar would otherwise be the single
# "legitimate" candidate - and publishing a thumbnail as the completed download
# loses the download silently.
#
# Bounded to shapes yt-dlp actually produces, checked against the installed
# yt-dlp: .info.json/.live_chat.json/.description metadata, webp/jpg/png
# thumbnails, and the subtitle formats it writes or converts to (srt, vtt, ass,
# lrc, plus YouTube's native ttml/srv1-3/json3). Deliberately NOT a media
# allowlist: an unknown container must stay publishable. Note .webm is media
# and stays eligible - only the thumbnail's .webp is a sidecar.
_ENGINE_SIDECAR_SUFFIXES = frozenset({
    ".json", ".description",
    ".webp", ".jpg", ".jpeg", ".png",
    ".vtt", ".srt", ".ass", ".ssa", ".lrc",
    ".ttml", ".srv1", ".srv2", ".srv3", ".json3",
})


def _engine_work_files(work: WorkDirectory) -> list[str]:
    """Names of the top-level regular files in an owned private work directory.

    One directory level, no symlinks, and never anything outside the directory
    Cove created for this run.
    """
    root = str(getattr(work, "path", "") or "")
    if not root:
        return []
    names = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        names.append(entry.name)
                except OSError:
                    continue
    except OSError:
        return []
    return names


_VIDEO_SUFFIXES = frozenset(
    ".mp4 .m4v .mov .webm .mkv .avi .flv .ts .mpeg .mpg .wmv .ogv .3gp .3g2 .asf "
    ".f4v .mts .m2ts .mxf .rm .vob .divx .mp3 .m4a .aac .ogg .opus .wav .flac "
    ".weba .wma .aiff .ac3 .amr .mka".split()
)


class _UnplayableVideoError(OutputPathError):
    pass


class _WrongContainerError(OutputPathError):
    """The finished file is not the container the user explicitly asked for."""


def _video_conversion_message(container: str) -> str:
    from .extractor import CONTAINER_LABELS

    return (
        f"Cove could not save this video as {CONTAINER_LABELS[container]} without converting "
        "it, so nothing was kept. Add it again with another format, or use Auto."
    )


def _video_unavailable_message(height: int, container: str) -> str:
    """What to tell the user when the engine has no stream for an explicit choice."""
    from .extractor import CONTAINER_LABELS

    label = CONTAINER_LABELS.get(container, "")
    if height and label:
        return (
            f"This video has no {height}p version that can be saved as {label} without "
            "converting it. Add it again with another resolution or format, or use Auto."
        )
    if label:
        return (
            f"This video cannot be saved as {label} without converting it. "
            "Add it again with another format, or use Auto."
        )
    return (
        f"The selected {height}p resolution is not available for this "
        "video right now. Add it again to choose another resolution, or use Auto."
    )


_NO_AUDIO = "Cove found no audio it can download at this address."


def _audio_conversion_message(fmt: str) -> str:
    from .extractor import AUDIO_LABELS

    return (
        f"Cove could not save this audio as {AUDIO_LABELS[fmt]}, so nothing was kept. "
        "Add it again with another audio format."
    )


def _audio_failure_message(fmt: str, output: str, exit_code: int) -> str:
    """Explain a failed audio-only run; engine text is matched but never repeated."""
    if "Requested format is not available" in output or "unable to obtain file audio codec" in output:
        return _NO_AUDIO
    if "Postprocessing" in output:
        return _audio_conversion_message(fmt)
    return (
        f"The audio could not be downloaded (yt-dlp exit code {exit_code}). "
        "The site may require sign-in or block downloads."
    )


def _video_error_facts(exc: BaseException) -> dict:
    """Keep numeric OS codes across wrappers without formatting any exception."""
    facts = {"error_type": type(exc).__name__}
    for error in diagnostics._exception_chain(exc, limit=5):
        for key in ("errno", "winerror", "winerror_code"):
            value = getattr(error, key, None)
            if type(value) is int:
                facts.setdefault("winerror" if key == "winerror_code" else key, value)
    return facts


def _is_finished_media_file(path: str) -> bool:
    # The fixed yt-dlp template leaves scratch files such as movie.temp.mp4
    # and movie.f137.mp4 with a different stem from the finished download.
    stem, suffix = os.path.splitext(os.path.basename(path))
    return (
        stem == "movie"
        and re.fullmatch(r"\.[a-zA-Z0-9]{1,5}", suffix) is not None
        and not _ENGINE_INTERMEDIATE_SUFFIX_RE.match(suffix)
        and suffix.lower() not in _ENGINE_SIDECAR_SUFFIXES
        and suffix.lower() != ".meta"  # yt-dlp's FFmpegMetadata scratch file
    )


def _engine_output_candidates(work: WorkDirectory) -> list[str]:
    """Plausible finished media files in an owned private work directory.

    Everything yt-dlp writes that is not the finished media file is excluded:
    partials, resume state, remux scratch files, unmerged per-format streams,
    and the metadata/thumbnail/subtitle sidecars a user's own yt-dlp config may
    have asked for. What remains is either the finished file or nothing.
    """
    root = str(getattr(work, "path", "") or "")
    candidates = []
    for name in _engine_work_files(work):
        stem, suffix = os.path.splitext(name)
        suffix = suffix.lower()
        if _ENGINE_INTERMEDIATE_SUFFIX_RE.match(suffix):
            continue
        if suffix in _ENGINE_SIDECAR_SUFFIXES:
            continue
        if _ENGINE_FRAGMENT_STEM_RE.search(stem):
            continue
        candidates.append(os.path.join(root, name))
    return candidates

# Approved `source_type` values (see the v6 migration in cove/db.py).
SOURCE_PLAIN = ""
SOURCE_VIDEO = "video"
SOURCE_TORRENT = "torrent"
SOURCE_TORRENT_FILE = "torrent_file"
SOURCE_DEBRID_FILE = "debrid_file"
SOURCE_GOFILE_FILE = "gofile_file"
SOURCE_GOFILE_BROWSER = "gofile_browser"
SOURCE_TYPES = (SOURCE_PLAIN, SOURCE_VIDEO, SOURCE_TORRENT, SOURCE_TORRENT_FILE, SOURCE_DEBRID_FILE,
                SOURCE_GOFILE_FILE, SOURCE_GOFILE_BROWSER)

VIDEO_QUALITY_UNREADABLE = (
    "The saved video resolution for this download could not be read, so it was not started. "
    "Add the video again to choose a resolution."
)
VIDEO_FORMAT_UNREADABLE = (
    "The saved video format for this download could not be read, so it was not started. "
    "Add the video again to choose a format."
)
AUDIO_CHOICE_UNREADABLE = (
    "The saved audio format for this download could not be read, so it was not started. "
    "Add the video again to choose an audio format."
)
_AUDIO_FFMPEG_MISSING = "FFmpeg is required to save audio. Install FFmpeg, then retry this download."


def _checked_video_height(value) -> int:
    """A chosen pixel height, or 0 for Auto. Anything else is refused, never rounded."""
    from .extractor import MAX_VIDEO_HEIGHT, MIN_VIDEO_HEIGHT

    if type(value) is not int or not (value == 0 or MIN_VIDEO_HEIGHT <= value <= MAX_VIDEO_HEIGHT):
        raise ValueError("Invalid video height")
    return value


def _checked_video_container(value) -> str:
    """A chosen output container, or "" for Auto. Anything else is refused, never mapped."""
    from .extractor import VIDEO_CONTAINERS

    if type(value) is not str or not (value == "" or value in VIDEO_CONTAINERS):
        raise ValueError("Invalid video format")
    return value


def _checked_audio_choice(value, height: int = 0, container: str = "") -> str:
    """A chosen audio-only output, or "" for a video. Anything else is refused.

    An audio download has no picture, so a video choice next to it is a mistake
    rather than something to drop quietly.
    """
    from .extractor import AUDIO_CHOICES

    if type(value) is not str or not (value == "" or value in AUDIO_CHOICES):
        raise ValueError("Invalid audio choice")
    if value and (height or container):
        raise ValueError("An audio download cannot have a video choice")
    return value


def _chosen_extension(container: str, audio_choice: str) -> str:
    """The file extension an explicit choice promises, or "" when Auto promises none."""
    from .extractor import AUDIO_CHOICES

    return AUDIO_CHOICES[audio_choice][0] if audio_choice else container


# The stem of every file the extractor writes into its private work directory.
_EXTRACTOR_STEM = "movie"


def _final_output_present(work, container: str) -> bool:
    """Whether the run's final-named output already exists in its work directory.

    yt-dlp writes a remux straight to that name, so after an interrupted run it may
    be half written, and on a relaunch yt-dlp takes its mere presence as a finished
    download. If this cannot be established, assume it is present.
    """
    try:
        os.lstat(work.path / f"{_EXTRACTOR_STEM}.{container}")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _video_placeholder(container: str = "", audio_choice: str = "") -> str:
    """The provisional name shown before the title is known; the real file sets the suffix."""
    return f"{'audio' if audio_choice else 'video'}.{_chosen_extension(container, audio_choice) or 'mp4'}"


@dataclass(frozen=True)
class PreparedDownload:
    """A classified manual/legacy URL, ready to commit, with no side effects.

    Everything `add_url` used to compute before touching the database or the
    backend lives here, so a caller can prepare a request, inspect it (and,
    for a single manual direct HTTP request, let the user adjust the task-local
    destination), and only then commit. `commit_prepared` is the single
    authoritative task-creation path; `add_url` is prepare+commit so legacy
    callers keep their exact behavior. No Qt types ever reach this class.

    Immutable by design: the Download File Info coordinator overrides a
    request with `dataclasses.replace`, never in place, so two prepared
    requests can never share or cross-assign filename/directory state.
    """

    url: str
    backend: str = "aria2"
    category: str = "Other"
    out_dir: str = ""
    filename: Optional[str] = None
    connections: int = MAX_CONNECTIONS_PER_SERVER
    speed_limit_kbps: int = 0
    # A derived presence flag, never a cookie value.
    browser_cookies_seen: bool = False
    referrer: str = ""
    user_agent: str = ""
    source_type: str = SOURCE_PLAIN
    info_hash: str = ""
    torrent_name: str = ""
    torrent_path: str = ""
    debrid_route: str = ""
    intake: str = "unknown"
    # Chosen files, as 0-based indexes into the torrent's own manifest.
    # None is the absence of a choice and means every file, which is what
    # every non-torrent request and every pre-selection torrent carries.
    selected_files: Optional[tuple[int, ...]] = None
    # Resolution chosen in the video dialog; 0 is Auto. Separate from
    # source_type because a pasted YouTube link is also a video task.
    video_height: int = 0
    # Output container chosen in the same dialog; "" is Auto.
    video_container: str = ""
    # Audio-only output chosen in the same dialog; "" downloads the video.
    audio_choice: str = ""

    def __post_init__(self) -> None:
        if type(self.browser_cookies_seen) is not bool:
            raise TypeError("browser_cookies_seen must be a bool")
        _checked_video_height(self.video_height)
        _checked_video_container(self.video_container)
        _checked_audio_choice(self.audio_choice, self.video_height, self.video_container)


class _P2PConsentGrant:
    """An in-memory decision owned by one resolution/preflight, used once."""

    def __init__(self, granted: bool = False):
        self._granted = granted is True
        self._lock = threading.Lock()

    @property
    def allowed(self) -> bool:
        with self._lock:
            return self._granted

    def consume(self) -> bool:
        with self._lock:
            granted = self._granted
            self._granted = False
            return granted

    def revoke(self) -> None:
        self.consume()


@dataclass(frozen=True)
class TorrentPreflight:
    """One parsed local `.torrent`, awaiting an interactive file choice.

    Plain data, and request-local by construction: the manifest, the managed
    copy (through `prepared.torrent_path`) and the prepared request travel
    together in one immutable record, so two `.torrent` files being added at
    once can never be given each other's manifest or each other's selection.

    No Qt type ever reaches this class, and the queue never shows UI. An
    interactive caller receives one of these, decides which files it wants,
    and answers with `commit_torrent_preflight` or `discard_torrent_preflight`.
    """

    metadata: "torrent.TorrentMetadata"
    prepared: PreparedDownload
    p2p_consent_grant: Optional[_P2PConsentGrant] = field(
        default=None, repr=False, compare=False,
    )


# The six ways one magnet metadata request can end. Exactly one of them is
# delivered per request, exactly once. SUCCESS is the only one that produces
# a TorrentPreflight; the other five leave nothing behind at all.
MAGNET_SUCCESS = "success"
MAGNET_ERROR = "error"
MAGNET_TIMEOUT = "timeout"
MAGNET_CANCELLED = "cancelled"
MAGNET_DUPLICATE = "duplicate"
MAGNET_BLOCKED = "blocked"

ENGINE_UNAVAILABLE_TEXT = (
    "Cove couldn't start the download engine, so this download did not start. "
    "It is saved and will be tried again the next time Cove starts."
)
MAGNET_UNAVAILABLE_TEXT = (
    "Cove's download engine is not ready, so this magnet link was not added. "
    "Try again in a moment, or restart Cove if it failed to start."
)

P2P_ALLOW = "allow"
P2P_BLOCK_TORRENT_DISABLED = "block_torrent_disabled"
P2P_BLOCK_FALLBACK_POLICY = "block_fallback_policy"
P2P_BLOCK_PROXY_POLICY = "block_proxy_policy"
P2P_NEEDS_CONSENT = "needs_consent"

MAGNET_P2P_FALLBACK_BLOCKED = (
    "Cove cannot fetch this torrent's file list because Settings → BitTorrent → "
    "“When a torrent is not cached” is set to “Cancel the download”, which "
    "also blocks local BitTorrent for the file list."
)
MAGNET_P2P_PROXY_BLOCKED = (
    "Cove cannot fetch this torrent's file list because a proxy is enabled. "
    "To allow local BitTorrent anyway, tick “Allow local BitTorrent while "
    "proxy settings are enabled” in Settings → BitTorrent."
)
MAGNET_P2P_CONSENT_REQUIRED = (
    "Cove cannot fetch this torrent's file list without permission to use "
    "local BitTorrent."
)
MAGNET_P2P_CONSENT_DECLINED = (
    "Fetching this torrent's file list through local BitTorrent was declined."
)


class MagnetResolution:
    """One in-flight magnet metadata request, and everything it owns.

    Request-local by construction, which is the point: two magnets resolving
    at once each get their own gids, temporary directory and terminal state,
    so neither can clean up, complete or cancel the other. There is
    deliberately no queue-level "current resolution".

    Touched from two threads -- a worker drives it, the GUI thread may cancel
    it -- so every shared field is behind one lock. `state` is the arbiter:
    whoever sets it first decides how this request ended.
    """

    def __init__(self, info_hash: str, magnet_uri: str, *, p2p_consent_granted=False):
        self.info_hash = info_hash
        self.p2p_consent_grant = _P2PConsentGrant(p2p_consent_granted)
        self.failure_message = ""
        # The magnet exactly as it was accepted, trackers and all. It is the
        # future task's URL, so nothing here may reduce it to an info hash.
        self.magnet_uri = magnet_uri
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._state = ""
        self._pending_success = False
        self._delivered = False
        self._gids: set[str] = set()
        self._workspace = ""
        # Bounded-polling evidence: how many times the worker waited between
        # status calls. A busy loop would show up here as an absent wait.
        self.waits = 0

    # ---- terminal state ------------------------------------------------

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    @property
    def pending_success(self) -> bool:
        with self._lock:
            return self._pending_success

    def settle(self, state: str) -> bool:
        """Claim the terminal state. True only for the caller that won."""
        with self._lock:
            if self._state:
                return False
            self._state = state
            if state != MAGNET_SUCCESS:
                self.p2p_consent_grant.revoke()
            return True

    def begin_success(self) -> bool:
        """Close the cancellation window, without yet declaring the outcome.

        Separate steps because the last of a success - storing the managed
        copy, preparing the request - runs on the GUI thread and can still
        fail. Cancelling is refused from here on, but the terminal state
        stays open so it reports whichever of SUCCESS or ERROR really happens.
        """
        with self._lock:
            if self._state:
                return False
            self._pending_success = True
            return True

    def cancel(self) -> bool:
        """Ask for this resolution to stop. Idempotent, and never delivers.

        Cancellation only ever *claims the outcome*; the worker still owns
        announcing it, so there is one deliverer and no way to produce a
        cancel-then-success pair. A resolution that has already settled, or
        whose success is already being finished, is past cancelling and says
        so by returning False.
        """
        self._cancel.set()
        with self._lock:
            if self._state or self._pending_success:
                return False
            self._state = MAGNET_CANCELLED
            self.p2p_consent_grant.revoke()
            return True

    def abandon(self) -> None:
        """End this resolution outright, even one already finishing a success.

        The difference from `cancel` is that this cannot lose. `cancel`
        politely declines to interrupt a success whose last steps are already
        running, which is right while Cove is up; at shutdown there is nothing
        left to hand a preflight to, so the pending success is dropped and
        delivery is claimed here so that no callback can publish afterwards.
        """
        self._cancel.set()
        with self._lock:
            self._pending_success = False
            if not self._state:
                self._state = MAGNET_CANCELLED
            self._delivered = True
            self.p2p_consent_grant.revoke()

    def claim_delivery(self) -> bool:
        """True for the first attempt to deliver this request's result."""
        with self._lock:
            if self._delivered:
                return False
            self._delivered = True
            return True

    # ---- owned resources -----------------------------------------------

    def note_gid(self, gid) -> None:
        """Record an aria2 job this request is responsible for."""
        if isinstance(gid, str) and gid:
            with self._lock:
                self._gids.add(gid)

    def note_children(self, followed_by) -> None:
        """Record whatever `followedBy` this request's own status reported.

        Against aria2 1.37.0 a metadata-only magnet never reports one; if a
        build ever does, the child is owned and cleaned like the root. Only
        gids named by *this* request's status, never a global sweep.
        """
        if isinstance(followed_by, (list, tuple)):
            for gid in followed_by:
                self.note_gid(gid)

    def note_workspace(self, path: str) -> None:
        with self._lock:
            self._workspace = path

    # Ownership is given up per resource, and only once that resource is
    # actually gone. Clearing the bookkeeping first would make the retry pass
    # a no-op: a removal that failed would be forgotten, and the job or
    # directory it named would survive with nothing left pointing at it.

    def owned_gids(self) -> list[str]:
        with self._lock:
            return sorted(self._gids)

    def release_gid(self, gid: str) -> None:
        with self._lock:
            self._gids.discard(gid)

    @property
    def workspace(self) -> str:
        with self._lock:
            return self._workspace

    def release_workspace(self) -> None:
        with self._lock:
            self._workspace = ""

    # ---- bounded waiting -----------------------------------------------

    def wait(self, seconds: float) -> None:
        """Sleep between status calls, returning early once cancelled.

        An Event rather than `time.sleep`, so a cancel lands promptly instead
        of after one more full poll interval, and so the wait is countable.
        """
        self.waits += 1
        self._cancel.wait(seconds)


# Where a URL entered Cove. Diagnostics only - never affects routing.
_INTAKE_SOURCES = ("manual", "clipboard", "extension", "api", "search", "unknown")

# Task failures on the local BitTorrent path. Every one of these is a fixed
# sentence: a torrent carries tracker passkeys and peer addresses, and none
# of that may reach a task row, a log line or an error dialog.
TORRENT_LOCAL_DISABLED = (
    "This torrent is not cached by an enabled debrid service, and local "
    "BitTorrent downloading is turned off in Settings."
)
TORRENT_PROXY_BLOCKED = (
    "Local BitTorrent is blocked while Cove's proxy is configured because "
    "peer, DHT and UDP tracker traffic may bypass the proxy. Enable the "
    "BitTorrent proxy override in Settings only after understanding this "
    "limitation."
)
TORRENT_NO_BITTORRENT = (
    "This aria2 build does not include BitTorrent support. Install or "
    "reinstall a BitTorrent-enabled aria2 build."
)
TORRENT_CONSENT_DECLINED = (
    "Local BitTorrent was declined, so this torrent was not downloaded."
)
TORRENT_CANCELLED_UNCACHED = (
    "This torrent is not cached by an enabled debrid service, and the "
    "download was cancelled."
)
TORRENT_METADATA_FAILED = "Cove could not read this torrent's metadata."
# Choosing files needs the file list to choose from, and only a .torrent Cove
# already holds provides one. A magnet's manifest arrives from the swarm long
# after the add, so a subset aimed at one is refused rather than ignored -
# ignoring it would download every file the user had just deselected.
TORRENT_SELECTION_UNSUPPORTED = (
    "Choosing individual files is only available for a torrent whose file "
    "list Cove already holds."
)
# An interactive file-choice preflight that could not be completed. Nothing
# was committed and Cove's own copy of the .torrent has been cleaned up, so
# the user can simply add it again. Never a silent whole-torrent download.
TORRENT_PREFLIGHT_FAILED = (
    "Cove could not show the file list for that torrent, so nothing was "
    "added."
)
# The same torrent submitted twice while the first copy is still waiting for
# the user to choose its files. Not yet a queued task, so the queued-torrent
# sentence would be untrue, but just as much of a duplicate.
TORRENT_PREFLIGHT_PENDING = (
    "That torrent is already waiting for you to choose its files."
)
# A restored row whose selection cannot be read. The row is failed rather
# than restarted: the alternative is treating "unreadable" as "all files".
TORRENT_SELECTION_UNREADABLE = (
    "Cove could not read which files were chosen for this torrent, so it "
    "was not restarted."
)
TORRENT_SUPPORT_DISABLED = (
    "BitTorrent support is turned off in Settings, so this magnet link was "
    "not added."
)
# aria2's own message for a failed torrent may quote the magnet it was
# given, a tracker announce URL (and therefore a private-tracker passkey)
# or a peer address, and a task error is persisted and shown in the UI. Only
# aria2's numeric code — which carries no torrent data — is kept.
TORRENT_ARIA2_FAILED = "Cove's BitTorrent engine could not download this torrent."

# A magnet's file list has to come from the swarm, and the swarm may simply
# not answer. None of these quotes the magnet, a tracker or a path: a
# resolution failure is as user-facing as any other task error.
MAGNET_METADATA_UNAVAILABLE = (
    "Cove could not read this torrent's file list from the network."
)
MAGNET_METADATA_TIMED_OUT = (
    "This torrent's file list did not arrive in time. The magnet may have no "
    "peers online right now."
)
# The metainfo that came back hashes to a different torrent than the magnet
# asked for. Peer-supplied data failing its own identity check is the one
# failure here that is never worth retrying quietly.
MAGNET_METADATA_MISMATCH = (
    "This magnet's file list is for a different torrent, so it was not used."
)
# The same magnet submitted twice while the first copy is still fetching. Not
# a held preflight yet - nobody has been asked to choose anything - so the
# preflight sentence would be untrue, but just as much of a duplicate.
MAGNET_ALREADY_RESOLVING = "Cove is already fetching this torrent's file list."

# How long a magnet may spend fetching metadata before the resolution is
# abandoned. Deliberately its own constant: this is a swarm round trip
# gated on finding a peer that holds the torrent, which has nothing to do
# with the RPC timeout or the queue's poll interval.
MAGNET_METADATA_TIMEOUT_S = 60.0
# Gap between status calls while waiting. Matches the queue's own poll
# cadence, and is a wait rather than a spin - see MagnetResolution.wait.
MAGNET_METADATA_POLL_S = 0.5
# Every artifact one resolution produces lives under one of these, and the
# whole directory is removed when the request ends however it ends. The
# name is generated: no part of it comes from the magnet, its `dn`, its
# trackers or the torrent's own name.
MAGNET_WORKSPACE_PREFIX = "cove-magnet-metadata-"

# Transient display phases, never database statuses.
PHASE_METADATA = "metadata"
PHASE_MERGING = "merging"
PHASE_CONVERTING = "converting"
PHASE_PAUSING = "pausing"
PHASE_PREPARING = "preparing"

# How often aria2 is asked for the state of every running transfer, in
# seconds. Also the horizon DownloadTask extrapolates over: the two have to
# agree, or the progress bar predicts further than the sample it is waiting
# for and gets pulled back when that sample arrives.
POLL_INTERVAL_S = 0.5


def _torrent_error_text(code) -> str:
    """A torrent failure the user can report, carrying no swarm data.

    aria2's numeric code is safe (it is an enum) and is worth keeping;
    everything else aria2 says about a torrent may quote the magnet, a
    tracker URL or a peer address.
    """
    try:
        numeric = int(code)
    except (TypeError, ValueError):
        return TORRENT_ARIA2_FAILED
    return f"{TORRENT_ARIA2_FAILED} (aria2 error {numeric})"


def _clean_header(value) -> str:
    """Strip CR/LF so a persisted or drop-file value can't inject extra
    headers into the ffmpeg/yt-dlp request it is forwarded to."""
    if not isinstance(value, str):
        return ""
    return value.replace("\r", "").replace("\n", "").strip()


def _safe_torrent_name(value) -> str:
    """A magnet's `dn` reduced to a usable folder name, or ""."""
    try:
        return torrent.safe_component(value)
    except TorrentError:
        return ""


def _cached_file_link(f) -> str:
    """The stable URL a cached provider file is persisted under."""
    if f.locked_link:
        return f.locked_link
    return f"https://torbox.app/torrent/{f.item_id}/{f.file_id}"


def _selected_provider_files(meta, selection, cached):
    """The provider's files for `selection`, or None if that is unprovable.

    A selection names files in the *torrent's* manifest; a provider returns
    its own view of the same torrent, in its own order. Only the complete
    relative path is allowed to bridge the two, because it is the only
    identity both sides derive from the same source. List position is not:
    a provider is free to reorder, and matching by position would silently
    hand the user a different file than the one they ticked.

    None is the only failure answer, and it means one thing: this provider
    result cannot be narrowed to this selection, so the caller must create
    no provider rows at all. Returning the files that happened to match
    would download a subset of a subset; returning everything would
    download what the user deselected. Both are worse than falling back to
    the local route, which can still honour the selection exactly.

    Everything here is a comparison. No path built below is ever written
    to: publication still goes through `destination_parts` and `_within`
    on the untouched provider entry.
    """
    if meta is None:
        # The managed .torrent is gone, replaced or unreadable. Without it
        # there is no authority on what index 1 refers to.
        return None
    if meta.multi_file and not cached.multi_file:
        # The provider collapsed a multi-file torrent into a single
        # top-level deliverable -- Real-Debrid's packed archive is the one
        # that reaches here. That file is the whole torrent, not any one
        # of its files, so no subset can be honestly served from it.
        return None

    wanted = {}
    for f in meta.files:
        if f.path in wanted:
            # Two manifest entries sharing one canonical path. The parser
            # already refuses this, and if it ever stopped, a selection
            # could not say which of them it meant.
            return None
        wanted[f.path] = f
    by_index = {f.index: f for f in meta.files}

    provider: dict = {}
    ambiguous = set()
    for f in cached.files:
        if f.path in provider:
            ambiguous.add(f.path)
        provider[f.path] = f

    picked = []
    for index in selection:
        chosen = by_index.get(index)
        if chosen is None:
            # A syntactically valid index that this torrent does not have.
            return None
        match = provider.get(chosen.path)
        if match is None or chosen.path in ambiguous:
            return None
        if chosen.size and match.size and chosen.size != match.size:
            # Both sides took the size from the same torrent, so a
            # disagreement means they are not describing the same file.
            # A provider that omits sizes reports 0, which claims nothing.
            return None
        picked.append(match)
    return tuple(picked)


def _within(base: str, target: str) -> bool:
    """True when `target` is `base` itself or sits underneath it.

    realpath, not abspath: a symlink already sitting inside the output
    directory would otherwise let a textually-contained provider path
    resolve to somewhere else entirely. realpath on a path that does not
    exist yet still resolves the part that does, which is the part a
    symlink could be hiding in.
    """
    base_abs = os.path.realpath(base)
    target_abs = os.path.realpath(target)
    return target_abs == base_abs or target_abs.startswith(base_abs + os.sep)


def _row_get(row, key, default=None):
    """sqlite3.Row has no .get(); look up a column, falling back to
    default if it's absent (e.g. an older DB missing an additive column)."""
    return row[key] if key in row.keys() else default


def _task_from_persisted_row(row) -> "DownloadTask":
    """Rebuild a DownloadTask from a persisted 'downloads' row on startup.

    Raises TorrentError when the row claims a file selection that cannot be
    read; the caller fails that row rather than restoring it, because the
    only other reading of an unreadable subset is "all files".
    """
    return DownloadTask(
        id=row["id"],
        url=row["url"],
        out_dir=row["out_dir"],
        connections=row["connections"],
        speed_limit_kbps=row["speed_limit_kbps"],
        filename=row["filename"],
        gid=None,
        # "paused" is a decision the user made and must outlive the process;
        # everything else restored here represents work a shutdown interrupted,
        # which is what "queued" means. Normalising the two together silently
        # resumed downloads someone had deliberately stopped - on a metered or
        # restricted connection, the exact thing they were avoiding.
        status="paused" if _row_get(row, "status", "") == "paused" else "queued",
        total_bytes=row["total_bytes"],
        # Delivery totals are admission proofs or the engine's last observation.
        # Zero stays unknown; positive restored totals still get size/HTML guards.
        expected_size=(row["total_bytes"] if row["total_bytes"] > 0
                       and ((_row_get(row, "source_type", "") or "") == SOURCE_GOFILE_BROWSER
                            or (not (_row_get(row, "source_type", "") or "")
                                and gofile.is_delivery_url(row["url"]))) else None),
        completed_bytes=row["completed_bytes"],
        created_at=row["created_at"],
        segments=row["segments"],
        backend=_row_get(row, "backend", "aria2"),
        work_dir=_row_get(row, "work_dir", "") or "",
        output_path=_row_get(row, "output_path", "") or "",
        # Legacy stored Cookie values are intentionally never restored (S08B-1).
        # Historical stored referrer text is intentionally not rewritten.
        referrer=referrer_origin(_row_get(row, "referrer", "")),
        user_agent=_clean_header(_row_get(row, "user_agent", "")),
        source_type=_row_get(row, "source_type", "") or "",
        info_hash=_row_get(row, "info_hash", "") or "",
        torrent_name=_row_get(row, "torrent_name", "") or "",
        torrent_path=_row_get(row, "torrent_path", "") or "",
        # Deliberately no `or ""` fallback: that would turn a falsey stored
        # value such as an empty BLOB into the legacy all-files reading
        # instead of letting it fail closed. Only a genuinely absent column
        # gets the legacy default.
        selected_files=torrent.parse_file_selection(
            _row_get(row, "selected_files", "")
        ),
        debrid_route=_row_get(row, "debrid_route", "") or "",
        debrid_item_id=_row_get(row, "debrid_item_id", "") or "",
        debrid_file_id=_row_get(row, "debrid_file_id", "") or "",
        video_height=_stored_video_height(row),
        video_container=_stored_video_container(row),
        audio_choice=_stored_audio_choice(row),
    )


def _stored_video_height(row) -> int:
    value = _row_get(row, "video_height", 0)
    try:
        return _checked_video_height(value)
    except ValueError:
        raise VideoQualityUnreadable from None


def _stored_video_container(row) -> str:
    value = _row_get(row, "video_container", "")
    try:
        return _checked_video_container(value)
    except ValueError:
        raise VideoFormatUnreadable from None


def _stored_audio_choice(row) -> str:
    try:
        choice = _checked_audio_choice(
            _row_get(row, "audio_choice", ""), _stored_video_height(row), _stored_video_container(row))
    except ValueError:
        raise AudioChoiceUnreadable from None
    if choice and (_row_get(row, "source_type", ""), _row_get(row, "backend", "")) != (SOURCE_VIDEO, "yt-dlp"):
        raise AudioChoiceUnreadable  # nothing else would honour it
    return choice


class AudioChoiceUnreadable(Exception):
    """A saved audio choice that cannot be read; a video must not be downloaded instead."""


class VideoQualityUnreadable(Exception):
    """A saved resolution that cannot be read; Auto must not be guessed instead."""


class VideoFormatUnreadable(Exception):
    """A saved output format that cannot be read; Auto must not be guessed instead."""


@dataclass
class DownloadTask:
    id: int
    url: str
    out_dir: str
    connections: int = 16
    speed_limit_kbps: int = 0
    filename: Optional[str] = None
    gid: Optional[str] = None
    status: str = "queued"  # queued | active | paused | completed | error | removed
    total_bytes: int = 0
    completed_bytes: int = 0
    download_speed: int = 0
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    segments: int = 0
    bitfield: str = ""
    num_pieces: int = 0
    last_status_at: float = 0.0
    backend: str = "aria2"
    work_dir: str = ""
    output_path: str = ""
    output_identity: tuple[int, int] | None = field(default=None, init=False, repr=False)
    # Admission filename, before a probe/backend fills display metadata.
    aria2_filename: Optional[str] = field(default=None, init=False, repr=False)
    # Identity reserved before an add is dispatched; gid remains confirmed-only.
    launch_gid: str = field(default="", init=False, repr=False)
    # Browser-supplied headers, used by the ffmpeg/yt-dlp backends for
    # authenticated or anti-hotlink media. Empty for plain aria2 tasks
    # (the direct extension -> aria2 path passes headers via RPC instead).
    cookies: str = ""
    # Memory-only presence for new downloads; never persisted or restored.
    browser_cookies_seen: bool = field(default=False, init=False, repr=False)
    referrer: str = ""
    user_agent: str = ""
    # Torrent provenance, persisted by the v6 schema.
    #   source_type == "torrent"       this row is the magnet / .torrent the
    #                                  user added; it probes the providers
    #                                  and then becomes the first file.
    #   source_type == "torrent_file"  an ordinary HTTPS download whose `url`
    #                                  is the provider's account-bound locked
    #                                  link, unlocked afresh on every launch.
    source_type: str = ""
    info_hash: str = ""
    torrent_name: str = ""
    torrent_path: str = ""
    # The files this torrent should download, as 0-based indexes into its own
    # manifest, persisted in the v6 `selected_files` column. None means no
    # choice was made and every file downloads - the behaviour of every task
    # created before per-file selection existed. Cove owns this intent: it is
    # never re-derived from aria2, which forgets it with every recreated gid.
    selected_files: Optional[tuple[int, ...]] = None
    debrid_route: str = ""
    # Third-party provider identifiers, persisted by the v7 schema. Empty
    # for AllDebrid/Real-Debrid, which have no such identity to reuse.
    #   debrid_item_id  TorBox web-download ID (T1) this task is pinned to,
    #                   so a retry/restart reuses it instead of creating
    #                   another one.
    #   debrid_file_id  reserved for TorBox torrent files (T2); always ''
    #                   for an ordinary hoster row.
    debrid_item_id: str = ""
    debrid_file_id: str = ""
    # Pixel height the user chose for a video download; 0 is Auto. Persisted
    # by the v9 schema and never changed after the task is created.
    video_height: int = 0
    # Output container the user chose ("mp4", "mkv" or "webm"); "" is Auto.
    # Persisted by the v10 schema and never changed after the task is created.
    video_container: str = ""
    # Audio-only output the user chose (a key of extractor.AUDIO_CHOICES); "" is a
    # video. Persisted by the v11 schema and never changed after the task is created.
    audio_choice: str = ""
    # Transient debrid state, deliberately absent from the 'downloads'
    # table and from _task_from_persisted_row. `resolved_url` is a
    # short-lived secret on the provider's delivery node: it is handed to
    # aria2 and nowhere else, and is re-derived from `url` on every
    # relaunch because the previous one expires.
    resolved_url: str = field(default="", repr=False)
    debrid_provider: str = ""
    debrid_max_chunks: int = 0
    # Gofile only, and equally transient: the size Gofile reported, which the
    # finished file must match. None means no size was learned; 0 is a size.
    # The account cookie is never held here: aria2 gets it from its own jar.
    expected_size: int | None = None
    # Transient engine activity shown while the task is active.
    phase: str = ""
    # Ephemeral display memory owned by interpolated_completed_bytes: the
    # highest count already shown, and the progress identity it belongs to.
    # Never persisted and never reported by the API - the raw fields above
    # remain the truth about the transfer.
    shown_bytes: int = 0
    shown_identity: tuple = ()
    # Memory-only: saved work remains recoverable after an engine-start failure.
    startup_held: bool = field(default=False, init=False, repr=False)

    def reset_display_progress(self) -> None:
        """Forget the byte count already shown for this task.

        A fresh attempt is a new progress identity even when the identity key
        in interpolated_completed_bytes cannot see it: the ffmpeg and yt-dlp
        backends carry no gid, and a retry reuses the same total, so the two
        attempts are indistinguishable from the display's point of view.
        """
        self.shown_bytes = 0
        self.shown_identity = ()

    def clear_debrid(self) -> None:
        self.resolved_url = ""
        self.debrid_provider = ""
        self.debrid_max_chunks = 0
        if not (self.source_type == SOURCE_GOFILE_BROWSER
                or (self.source_type == SOURCE_PLAIN and gofile.is_delivery_url(self.url))):
            self.expected_size = None

    @property
    def progress(self) -> float:
        completed = self.interpolated_completed_bytes()
        return (completed / self.total_bytes) if self.total_bytes else 0.0

    def interpolated_completed_bytes(self) -> int:
        """Byte count to display between aria2 polls.

        We poll aria2 a few times a second, but the UI repaints at ~30 fps;
        between samples we extrapolate `completed_bytes + speed * elapsed`
        so the progress bar moves smoothly instead of stepping.

        Two corrections keep that smoothing from reading as a download going
        backwards. The speed aria2 reports is an average, not the rate of the
        next half second, so the prediction routinely lands ahead of the
        sample that follows it - hence 53% -> 54% -> 53%.

        * The prediction reaches at most one poll period ahead. It exists to
          bridge the gap to the next sample; past that it is guesswork, and
          the further it guesses the harder the correction.
        * Whatever residue is left never renders as a step backwards: the
          highest count already shown is held as a floor. The floor belongs
          to one progress identity - one gid, one total - so a gid swap
          (a retry, a magnet's metadata gid giving way to its payload) or a
          change of content scope starts it over. It is display memory only;
          `completed_bytes` stays exactly what aria2 said.
        """
        predicted = self.completed_bytes
        if self.status == "active" and self.last_status_at > 0 and self.download_speed > 0:
            elapsed = min(time.time() - self.last_status_at, POLL_INTERVAL_S)
            if elapsed > 0:
                predicted += int(self.download_speed * elapsed)
                if self.total_bytes > 0:
                    # A prediction may approach the total but never assert it.
                    # Completion is aria2's to declare, and the floor below
                    # would make a speculative 100% permanent - a transfer
                    # that stalls a byte short would read as finished for
                    # good. `completed_bytes` reaching the total is a
                    # measurement, not a prediction, so it is left alone.
                    predicted = max(self.completed_bytes,
                                    min(predicted, self.total_bytes - 1))
        identity = (self.gid, self.total_bytes)
        if identity != self.shown_identity:
            self.shown_identity = identity
            self.shown_bytes = 0
        shown = max(predicted, self.shown_bytes)
        if self.total_bytes > 0:
            shown = min(shown, self.total_bytes)
        self.shown_bytes = shown
        return shown


class _RpcCall(QRunnable):
    """Run a single RPC call off the UI thread.

    autoDelete is disabled — the QueueManager pins the runnable until its
    signal lands so the QObject carrying `done`/`failed` outlives any
    queued cross-thread metacall. (Letting the pool reap a runnable whose
    Python `signals` attribute the C++ side still references segfaults.)
    """

    class _Sig(QObject):
        done = Signal(object)
        failed = Signal(str)
        finished = Signal()

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self.setAutoDelete(False)
        self.signals = self._Sig()
        self._fn = fn
        self._args = args
        self._kwargs = kwargs

    def run(self):
        try:
            result = self._fn(*self._args, **self._kwargs)
        except (Aria2Error, DebridError, TorrentError, gofile.GofileError) as e:
            # Each already carries a message written for the user; prefixing
            # the class name would only leak implementation detail into the
            # task row.
            self.signals.failed.emit(str(e))
        except Exception as e:  # pragma: no cover - defensive
            self.signals.failed.emit(f"{type(e).__name__}: {e}")
        else:
            self.signals.done.emit(result)
        self.signals.finished.emit()


class QueueManager(QObject):
    _ABSENCE_SETTLE_S = 0.25
    # How long a removal waits for aria2 to let go of the files after
    # aria2.remove answers, and how often it asks.
    _REMOVAL_SETTLE_S = 10.0
    _REMOVAL_POLL_S = 0.05
    _UNRECONCILED_TORRENT_ERROR = "Remove this download first; Cove could not confirm the previous attempt stopped."
    task_added = Signal(int)            # task id
    task_changed = Signal(int)          # task id
    task_removed = Signal(int)          # task id
    queue_running_changed = Signal(bool)
    error = Signal(str)
    # A task needs the one-time local-BitTorrent privacy disclosure before
    # it can start. Emitted on the GUI thread; the window answers with
    # torrent_consent(tid, accepted). No modal is ever raised from here.
    torrent_consent_needed = Signal(int)  # task id

    def __init__(self, settings: Settings, rpc: Aria2RPC, parent: QObject | None = None,
                 *, aria2_admission: str = "open"):
        super().__init__(parent)
        self._aria2_admission = aria2_admission
        self.settings = settings
        self.rpc = rpc
        from .gofile_relay import GofileRelay
        self.gofile_relay = GofileRelay(settings)
        self._gofile_caps = {}  # Capabilities are runtime-only, never task fields or DB state.
        self.tasks: dict[int, DownloadTask] = {}
        self._running = True
        self._scheduler_allows = True
        self._scheduling = False
        self._schedule_rerun = False
        self._pool = QThreadPool.globalInstance()
        self._inflight: set[_RpcCall] = set()
        self._auto_paused: set[int] = set()
        # Real dispatched adds, with any pause intent merged into that add.
        # Removal lives in _removing and SQLite before its callback lands.
        self._pending_launch: dict[int, dict] = {}
        # Pre-add torrent continuations belong to one attempt, never an add.
        self._torrent_attempt: dict[int, object] = {}
        # Publication owns the staging inode until its callback settles. Removal
        # is deferred here rather than racing a filesystem worker.
        self._publishing: dict[int, dict] = {}
        # Survives publication settlement until cancellation owns the row.
        self._deferred_removal: set[int] = set()
        self._publication_shutdown = False
        # Tasks whose cancellation aria2 has not confirmed yet. Maps tid ->
        # the removal intent captured when the user asked:
        #   {"gid": str, "path": str|None, "clean": bool, "private_run": bool}
        # The task stays in self.tasks and in the database for the whole of
        # this window, because until aria2 answers, the download is still
        # running and Cove is the only thing that knows about it.
        self._removing: dict[int, dict] = {}
        # A refused reconciliation still owns a possibly admitted identity.
        # Its slot survives the error state until resolution or same-GID retry.
        self._unreconciled: set[int] = set()
        # Removals a previous run left unfinished, held until the daemon is
        # confirmed up; filled by _load_persisted, drained by resume_persisted.
        self._recovered_removals: list[tuple[int, str, bool]] = []
        # Per-task command generation for pause/unpause. Two RPCs issued back
        # to back run on independent pool threads and can reach aria2 in the
        # opposite order, which would leave aria2 downloading a task Cove
        # shows and persists as paused. Every command captures the generation
        # it was issued under; a result whose generation has been superseded
        # means an older command won at the backend, so the current intent is
        # re-sent as a compensating command.
        self._cmd_gen: dict[int, int] = {}
        # tid -> (gid, paused). Scoped to the gid so an intent recorded for a
        # transfer a retry has since abandoned can never describe its
        # replacement.
        self._desired_paused: dict[int, tuple[str, bool]] = {}
        # tid -> (gid, paused): what aria2 was last observed to hold. Written
        # wherever that becomes known - a per-task command landing, or a
        # queue-wide pause_all, which pauses every gid at once. Reconciliation
        # compares this against `_desired_paused` rather than reasoning about
        # which command superseded which; see _converge.
        self._backend_state: dict[int, tuple[str, bool]] = {}
        # tid -> {generation: gid} for every command still in flight. A high-
        # water mark of the newest generation to resolve will not do: commands
        # complete out of order, so a newer one finishing says nothing about
        # whether older ones are still on their way. A failure removes an entry
        # just as surely as success - a command that will never land must stop
        # counting as pending. The gid is kept because serialisation is per
        # transfer: a command still outstanding against a gid a retry has
        # abandoned says nothing about its replacement and must not block it.
        self._cmd_pending: dict[int, dict[int, str]] = {}
        # tid -> (gid, paused, send) for an intent raised while a command was
        # already in flight. One slot: only the latest intent is worth issuing,
        # so a newer one replaces it. Released by _converge once the task has
        # nothing outstanding.
        self._cmd_queued: dict[int, tuple[str, bool, object, object]] = {}
        # The same idea one level up, for queue-wide transitions. Stop, Start
        # and each scheduler boundary bump this; a pause_all result carrying a
        # superseded epoch is discarded rather than applied to whatever is
        # running now.
        self._queue_epoch = 0
        # Every gid Cove has ever launched or adopted this session. External
        # downloads (browser extension) are discovered by polling aria2; this
        # guards against re-adopting one the user already cleared from the
        # list, and against adopting Cove's own downloads as "external".
        self._seen_gids: set[str] = set()
        # Whether this aria2 reports BitTorrent support. Asked once and
        # cached for the daemon's lifetime rather than on every poll.
        self._bt_capable: bool | None = None
        # Info hashes of local `.torrent` requests parked on an interactive
        # file choice. A preflight is an owner of its torrent exactly like a
        # task is: it holds the managed copy, and it is going to become a
        # task, so both the duplicate guard and managed-copy cleanup have to
        # see it. Without that, the wait this slice introduces between the
        # guard and the commit is a window a second copy of the same torrent
        # slips through.
        self._preflight_hashes: set[str] = set()
        # Canonical info hash -> the magnet resolution currently fetching its
        # metadata. An owner of the torrent in exactly the same sense as an
        # entry above, and held in `_preflight_hashes` for as long as it
        # lasts; this map exists only so a *second* magnet for the same
        # torrent can be told which kind of owner it collided with, and so
        # shutdown can find the resolutions it has to stop.
        self._magnet_resolutions: dict[str, MagnetResolution] = {}
        # Tasks parked on the one-time P2P disclosure.
        self._awaiting_consent: set[int] = set()
        # Tasks whose owner already accepted the notice this session. The
        # persisted "don't show again" flag is a global preference; this is
        # per task, so a paused-then-resumed torrent is not asked twice.
        self._consent_granted: set[int] = set()
        self._hls_procs: dict[int, QProcess] = {}
        self._hls_duration: dict[int, float] = {}
        self._hls_stderr: dict[int, str] = {}
        self._hls_work: dict[int, WorkDirectory] = {}
        self._hls_line_buffer: dict[int, str] = {}
        self._extractor_procs: dict[int, QProcess] = {}
        self._extractor_output: dict[int, str] = {}
        self._extractor_work: dict[int, WorkDirectory] = {}
        self._extractor_pause_pending: dict[int, QProcess] = {}
        self._extractor_paused_work: set[int] = set()
        self._extractor_final_path: dict[int, str] = {}
        self._extractor_line_buffer: dict[int, str] = {}
        # Linux: every extractor run still owned, until its group is settled.
        self._extractor_groups: dict[QProcess, extractor_group.RunGroup] = {}
        self._extractor_shutdown = False
        # Windows: launchers whose process tree is being stopped, with the taskkill helper doing
        # it and the private directory (if any) that goes once the tree is confirmed gone. A
        # Cancel or Remove has already dropped such a launcher from _extractor_procs, so quit
        # reads this to keep accounting for it until the stop settles.
        self._extractor_stopping: dict[QProcess, dict] = {}
        # Directories whose tree is confirmed gone but whose cleanup is waiting out busy files.
        self._busy_cleanups: list[WorkDirectory] = []
        # Tasks with a tellStatus outstanding. See _poll_active.
        self._polling: set[int] = set()
        self._poll = QTimer(self)
        self._poll.setInterval(int(POLL_INTERVAL_S * 1000))
        self._poll.timeout.connect(self._poll_active)
        self._poll.start()
        self._ext_poll = QTimer(self)
        self._ext_poll.setInterval(2000)
        self._ext_poll.timeout.connect(self._check_external)
        self._ext_poll.start()
        self._purge_legacy_drop_dir()
        db.init()
        self.legacy_cookie_cleanup = self._clear_legacy_cookies()
        self._load_persisted()
        app = QCoreApplication.instance()
        if app is not None:
            # First: no writer may outlive Cove, however long publication drains.
            app.aboutToQuit.connect(self.stop_extractors_for_shutdown)
            app.aboutToQuit.connect(self._drain_publications)

    def _clear_legacy_cookies(self):
        try:
            result = db.clear_legacy_cookies()
        except Exception as exc:
            name = type(exc).__name__
            result = db.CookieCleanup("blocked", "unexpected", error_type=(
                name if name.isidentifier() and len(name) <= 64 else "Exception"))
        facts = dict(status=result.status, reason=result.reason, rows=result.rows)
        if result.error_type:
            facts["error_type"] = result.error_type
        self._diag("queue", "legacy_cookie_cleanup",
                   "INFO" if result.status in ("complete", "not_needed") else "WARNING", **facts)
        return result

    # ---- persistence --------------------------------------------------

    def _load_persisted(self) -> None:
        with db.connect() as conn:
            # Databases from Cove 1.8.x may have rows left in the
            # now-removed 'converting' status; normalize them to error so
            # nothing stays stuck from an old install.
            conn.execute(
                "UPDATE downloads SET status='error', "
                "error='Conversion no longer supported', "
                "finished_at=? WHERE status='converting'",
                (time.time(),),
            )
            # A removal the previous run never saw confirmed. The user asked
            # for it and the row is only still here because Cove exited inside
            # the aria2 round trip, so it is never restored as a task and
            # never relaunched. It is not deleted here either: aria2 can
            # outlive Cove, and this row is the last record of the gid that
            # can stop the transfer. It is dropped in
            # _finish_recovered_removal, once aria2 confirms - so a launch
            # that happens before the daemon is up leaves the job for the
            # next one instead of discarding a transfer still running.
            conn.execute(
                "DELETE FROM downloads WHERE status='removing' "
                "AND (gid IS NULL OR gid='')"
            )
            pending_removals = [
                (row["id"], row["gid"],
                 _row_get(row, "source_type", "") == SOURCE_TORRENT,
                 # Carried so a recovered removal can finish the same way an
                 # uninterrupted one does: the managed .torrent is discarded
                 # once nothing needs it. Left behind it keeps a private
                 # tracker's passkey on disk for a download already removed.
                 _row_get(row, "torrent_path", "") or "",
                 _row_get(row, "info_hash", "") or "")
                for row in conn.execute(
                    "SELECT * FROM downloads WHERE status='removing'"
                ).fetchall()
            ]
            rows = conn.execute(
                "SELECT * FROM downloads WHERE status IN ('queued','active','paused')"
            ).fetchall()
        unreadable: list[int] = []
        unreadable_quality: list[int] = []
        unreadable_format: list[int] = []
        unreadable_audio: list[int] = []
        for row in rows:
            try:
                t = _task_from_persisted_row(row)
            except VideoQualityUnreadable:
                unreadable_quality.append(row["id"])
                continue
            except VideoFormatUnreadable:
                unreadable_format.append(row["id"])
                continue
            except AudioChoiceUnreadable:
                unreadable_audio.append(row["id"])
                continue
            except TorrentError:
                # The row says some files were chosen but no longer says
                # which. Restoring it would have to guess, and the only
                # available guess is "all of them" - the one outcome the
                # user ruled out. Fail the row instead; nothing is launched
                # and nothing the user deselected can start downloading.
                unreadable.append(row["id"])
                continue
            self.tasks[t.id] = t
        # Held, not sent: this runs inside __init__, before startup has even
        # begun starting the daemon, so cancelling here would fail on every
        # launch alike. `resume_persisted` is the first moment aria2 is known
        # to be reachable, and it is where these are drained.
        self._recovered_removals = pending_removals
        # These identities belong to cancellation, even before daemon startup
        # lets resume_persisted run. An external snapshot cannot adopt them.
        self._seen_gids.update(row[1] for row in pending_removals)
        for tid in unreadable:
            with db.connect() as conn:
                conn.execute(
                    "UPDATE downloads SET status='error', error=?, "
                    "finished_at=? WHERE id=?",
                    (TORRENT_SELECTION_UNREADABLE, time.time(), tid),
                )
            # The stored value may be arbitrary bytes from a damaged file;
            # only the row id, which Cove issued itself, is recorded.
            self._diag("queue", "selection_unreadable", "ERROR", task_id=tid)
        for tid in unreadable_quality:
            with db.connect() as conn:
                conn.execute(
                    "UPDATE downloads SET status='error', error=?, "
                    "finished_at=? WHERE id=?",
                    (VIDEO_QUALITY_UNREADABLE, time.time(), tid),
                )
            self._diag("queue", "video_quality_unreadable", "ERROR", task_id=tid)
        for tid in unreadable_format:
            with db.connect() as conn:
                conn.execute(
                    "UPDATE downloads SET status='error', error=?, "
                    "finished_at=? WHERE id=?",
                    (VIDEO_FORMAT_UNREADABLE, time.time(), tid),
                )
            self._diag("queue", "video_format_unreadable", "ERROR", task_id=tid)
        for tid in unreadable_audio:
            with db.connect() as conn:
                conn.execute(
                    "UPDATE downloads SET status='error', error=?, "
                    "finished_at=? WHERE id=?",
                    (AUDIO_CHOICE_UNREADABLE, time.time(), tid),
                )
            self._diag("queue", "audio_choice_unreadable", "ERROR", task_id=tid)

    # aria2 download status -> Cove task status. "waiting" is omitted on
    # purpose: a waiting download has a gid but isn't polled by _poll_active,
    # so we'd never see it transition. With max-concurrent-downloads lifted,
    # extension downloads start active rather than waiting anyway. "removed"
    # is skipped so cleared downloads don't reappear.
    _ARIA2_STATUS = {
        "active": "active",
        "paused": "paused",
        "complete": "completed",
        "error": "error",
    }

    def _purge_legacy_drop_dir(self) -> None:
        """Retire browser requests left behind by the old deferred-delivery bug.

        Up to and including 3.2.0 the native messaging host wrote a durable
        request file here and told the browser the download had been accepted
        even when no Cove process was running; this queue then consumed it at
        the next launch. That is the defect being repaired: browser delivery
        is now a synchronous handoff to the live process (see
        `single_instance.send_browser_download`) and nothing is ever
        persisted, so this directory has no remaining producer or consumer.

        An installation upgraded from a buggy version may still hold files
        written before the upgrade, and those must not suddenly download.
        They are deleted, never parsed - the contents are a URL with cookies
        and a referrer, so nothing here reads or logs them, and no filename
        is logged either. Only the host's own `download-*` naming convention
        is touched, so an unrelated file a user put in this directory is left
        alone. Idempotent, and a missing directory or an unreadable entry is
        simply skipped.
        """
        from .config import DATA_DIR
        drop_dir = DATA_DIR / "drop"
        try:
            if not drop_dir.is_dir():
                return
            entries = list(drop_dir.iterdir())
        except OSError:
            return
        for f in entries:
            # `download-<ms>-<hex>.json`, its `.tmp` half-write, and the
            # `.bad` sideline the retired consumer produced.
            if not f.name.startswith("download-"):
                continue
            if not (
                f.name.endswith(".json")
                or f.name.endswith(".json.bad")
                or f.name.endswith(".tmp")
            ):
                continue
            try:
                f.unlink()
            except OSError:
                # Permission-denied or a concurrent removal: leave it be.
                # Nothing consumes this directory any more, so a survivor is
                # inert rather than a deferred download.
                continue

    def _check_external(self) -> None:
        """Pick up downloads added to aria2 outside Cove's queue (e.g. the
        browser extension), including ones that already finished."""
        known_gids = {t.gid for t in self.tasks.values() if t.gid}

        def on_done(snapshot):
            for dl in snapshot:
                gid = dl.get("gid")
                if not gid or gid in known_gids or gid in self._seen_gids:
                    continue
                status = self._ARIA2_STATUS.get(dl.get("status"))
                if status is None:
                    continue
                if dl.get("infoHash") or dl.get("bittorrent") or dl.get("following"):
                    # A torrent job, not an ordinary download. Cove's own
                    # torrents already own their gids; a stranger's torrent
                    # cannot be represented by a single-file adopted row
                    # without lying about what it is, and a metadata child
                    # adopted here would appear as a ghost second task.
                    # Remember it so the guard runs once, then leave it be.
                    self._seen_gids.add(gid)
                    continue
                # Mark seen immediately so a gid appearing in both the active
                # and stopped lists of one snapshot is only adopted once.
                self._seen_gids.add(gid)

                files = dl.get("files") or []
                from .gofile_relay import is_relay_url
                server = self.gofile_relay._server
                if any(is_relay_url(uri.get("uri", ""), server.server_port if server else None)
                       or debrid.is_mega_folder_url(uri.get("uri", ""))
                       or gofile.is_share_url(uri.get("uri", ""))
                       for file in files for uri in (file.get("uris") or [])):
                    # A folder landing page cannot be an ordinary download.
                    # Check every URI before deriving any persisted metadata.
                    continue
                url = ""
                filename = None
                out_dir = self.settings.download_dir
                if files:
                    uris = files[0].get("uris") or []
                    if uris:
                        url = uris[0].get("uri", "")
                    path = files[0].get("path", "")
                    if path:
                        from pathlib import Path
                        p = Path(path)
                        filename = p.name
                        out_dir = str(p.parent)

                def _int(v):
                    try:
                        return int(v)
                    except (TypeError, ValueError):
                        return 0

                total = _int(dl.get("totalLength"))
                completed = _int(dl.get("completedLength"))
                speed = _int(dl.get("downloadSpeed"))
                finished = time.time() if status in ("completed", "error") else None

                effective_connections = min(
                    max(int(self.settings.connections_per_server), 1),
                    MAX_CONNECTIONS_PER_SERVER,
                )
                with db.connect() as conn:
                    cur = conn.execute(
                        """INSERT INTO downloads
                            (url, filename, out_dir, connections,
                             speed_limit_kbps, status, gid, total_bytes,
                             completed_bytes, created_at, finished_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (url, filename, out_dir,
                         effective_connections, 0,
                         status, gid, total, completed, time.time(), finished),
                    )
                    tid = cur.lastrowid
                t = DownloadTask(
                    id=tid, url=url, out_dir=out_dir,
                    connections=effective_connections,
                    filename=filename, gid=gid, status=status,
                    total_bytes=total, completed_bytes=completed,
                    download_speed=speed, finished_at=finished,
                )
                self.tasks[tid] = t
                self.task_added.emit(tid)

        self._spawn(
            self.rpc.tell_external_snapshot, on_done=on_done, on_fail=lambda *_: None
        )

    def _persist(self, t: DownloadTask) -> None:
        if t.source_type == SOURCE_GOFILE_BROWSER and t.status in ("error", "completed"):
            self._release_gofile(t)
        # A task waiting on aria2 to confirm its removal stays visible and
        # interactive, so pause/resume and a pause callback landing inside that
        # window all reach this method. None of them may overwrite the durable
        # removal marker: the row has to keep saying "on its way out" until
        # aria2 answers, or a crash in between restores a download the user
        # already removed. Everything else about the row still persists, and
        # _restore_removal clears _removing before it rewrites the true status.
        status = "removing" if (
            t.id in self._removing or t.id in self._unreconciled
            or t.id in self._deferred_removal
        ) else t.status
        with db.connect() as conn:
            conn.execute(
                """
                UPDATE downloads
                SET filename=?, status=?, gid=?, total_bytes=?, completed_bytes=?,
                    error=?, finished_at=?, segments=?, out_dir=?,
                    debrid_route=?, debrid_item_id=?, debrid_file_id=?,
                    work_dir=?, output_path=?
                WHERE id=?
                """,
                (
                    t.filename,
                    status,
                    t.gid or self._removing.get(t.id, {}).get("gid") or t.launch_gid or None,
                    (t.expected_size if t.expected_size is not None and (t.source_type == SOURCE_GOFILE_BROWSER
                     or (t.source_type == SOURCE_PLAIN and gofile.is_delivery_url(t.url))) else t.total_bytes),
                    t.completed_bytes,
                    t.error,
                    t.finished_at,
                    t.segments,
                    t.out_dir,
                    t.debrid_route,
                    t.debrid_item_id,
                    t.debrid_file_id,
                    t.work_dir,
                    t.output_path,
                    t.id,
                ),
            )

    # ---- public API ---------------------------------------------------

    def _resolve_category_dir(self, url: str, *, category: str | None = None) -> str:
        from .config import categorize
        from pathlib import Path
        if category is None:
            category = categorize(url)
        routed = getattr(self.settings.category_dirs, category, "") or ""
        if routed:
            return routed
        if self.settings.auto_sort_by_category and category != "Other":
            return str(Path(self.settings.download_dir) / category)
        return self.settings.download_dir

    # ---- duplicate detection -------------------------------------------

    # Statuses that count as "this download already exists". `error` and
    # `removed` are deliberately absent: a failed or discarded download is
    # exactly the one a user is most likely to legitimately re-add.
    _DUP_LIVE_STATUSES = frozenset({"queued", "active", "paused"})

    # Upper bound on the completed rows a URL-identity lookup will scan.
    # Newest first, because a user re-adding something is overwhelmingly
    # re-adding something recent.
    _DUP_HISTORY_LIMIT = 5000

    @staticmethod
    def _dup_candidate_from_task(t: "DownloadTask") -> dedup.Candidate:
        return dedup.Candidate(
            url=t.url,
            source_type=t.source_type,
            info_hash=t.info_hash,
            debrid_route=t.debrid_route,
            debrid_item_id=t.debrid_item_id,
            name=t.torrent_name or (t.filename or ""),
        )

    @staticmethod
    def _dup_candidate_from_row(row) -> dedup.Candidate:
        return dedup.Candidate(
            url=_row_get(row, "url", "") or "",
            source_type=_row_get(row, "source_type", "") or "",
            info_hash=_row_get(row, "info_hash", "") or "",
            debrid_route=_row_get(row, "debrid_route", "") or "",
            debrid_item_id=_row_get(row, "debrid_item_id", "") or "",
            name=_row_get(row, "torrent_name", "") or "",
        )

    def find_duplicate(
        self,
        url: str,
        *,
        source_type: str = SOURCE_PLAIN,
        info_hash: str = "",
        debrid_route: str = "",
        debrid_item_id: str = "",
        exclude_task_id: int | None = None,
    ) -> Optional[dedup.DuplicateMatch]:
        """Report an existing download that matches this submission.

        Read-only and side-effect free: nothing is mutated, no provider is
        resolved, aria2 is not touched and no network or content check is
        performed. The caller decides what, if anything, to say about the
        result - this method never raises a dialog.

        Live in-memory tasks are checked first, then completed rows in
        SQLite (so a warning still fires after a restart). Errored and
        removed tasks never match (an engine-start failure is not an error here).
        """
        cand = dedup.Candidate(
            url=url,
            source_type=source_type,
            info_hash=info_hash,
            debrid_route=debrid_route,
            debrid_item_id=debrid_item_id,
        )
        ident = dedup.identity(cand)
        if ident is None:
            return None

        completed_task: Optional[DownloadTask] = None
        for t in self.tasks.values():
            if exclude_task_id is not None and t.id == exclude_task_id:
                continue
            status = "queued" if t.status == "error" and t.startup_held else t.status
            if status not in self._DUP_LIVE_STATUSES and status != "completed":
                continue
            if dedup.identity(self._dup_candidate_from_task(t)) != ident:
                continue
            if status == "completed":
                # Keep looking: a live task is the more useful answer, and
                # "Focus Existing" beats "Open Folder" when both apply.
                if completed_task is None:
                    completed_task = t
                continue
            return dedup.DuplicateMatch(
                category=dedup.LIVE,
                identity=ident[0],
                task_id=t.id,
                status=status,
                name=t.torrent_name or (t.filename or ""),
                out_dir=t.out_dir,
                filename=t.filename or "",
                can_duplicate=ident[0] != dedup.ID_INFO_HASH,
            )
        if completed_task is not None:
            return dedup.DuplicateMatch(
                category=dedup.COMPLETED,
                identity=ident[0],
                task_id=completed_task.id,
                status="completed",
                name=completed_task.torrent_name or (completed_task.filename or ""),
                out_dir=completed_task.out_dir,
                filename=completed_task.filename or "",
            )
        return self._find_completed_duplicate(ident, exclude_task_id)

    def _find_completed_duplicate(
        self, ident: tuple[str, str], exclude_task_id: int | None
    ) -> Optional[dedup.DuplicateMatch]:
        """Completed history, from the same table the queue already uses.

        No schema change and no new index: the info-hash and provider
        lookups narrow in SQL, and the URL lookup falls back to a bounded
        newest-first scan because a canonical URL is not a stored column.
        Rows written before the torrent/provider columns existed simply
        have them empty, which lands them on the URL rule.
        """
        kind, key = ident
        base = (
            "SELECT id, url, filename, out_dir, source_type, info_hash, "
            "torrent_name, debrid_route, debrid_item_id "
            "FROM downloads WHERE status='completed'"
        )
        try:
            with db.connect() as conn:
                if kind == dedup.ID_INFO_HASH:
                    rows = conn.execute(
                        base + " AND info_hash!='' ORDER BY id DESC", ()
                    ).fetchall()
                elif kind == dedup.ID_PROVIDER:
                    route, item_id = key.split("\x00", 1)
                    rows = conn.execute(
                        base + " AND debrid_route=? AND debrid_item_id=? "
                        "ORDER BY id DESC",
                        (route, item_id),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        base + " ORDER BY id DESC LIMIT ?",
                        (self._DUP_HISTORY_LIMIT,),
                    ).fetchall()
        except Exception:
            # History is an optimisation on top of the live queue; a
            # malformed or unreadable row must never block a new add.
            return None
        for row in rows:
            try:
                if exclude_task_id is not None and row["id"] == exclude_task_id:
                    continue
                if dedup.identity(self._dup_candidate_from_row(row)) != ident:
                    continue
                filename = _row_get(row, "filename", "") or ""
                return dedup.DuplicateMatch(
                    category=dedup.COMPLETED,
                    identity=kind,
                    task_id=row["id"],
                    status="completed",
                    name=(_row_get(row, "torrent_name", "") or "") or filename,
                    out_dir=_row_get(row, "out_dir", "") or "",
                    filename=filename,
                )
            except Exception:
                continue
        return None

    def add_url(
        self,
        url: str,
        out_dir: str | None = None,
        filename: str | None = None,
        *,
        connections: int | None = None,
        speed_limit_kbps: int = 0,
        cookies: str = "",
        referrer: str = "",
        user_agent: str = "",
        source_type: str = SOURCE_PLAIN,
        info_hash: str = "",
        torrent_name: str = "",
        torrent_path: str = "",
        debrid_route: str = "",
        intake: str = "unknown",
        selected_files=None,
        video_height: int = 0,
        video_container: str = "",
        audio_choice: str = "",
    ) -> Optional[int]:
        """Add one URL to the queue.

        For new downloads, the browser cookie value is discarded at admission,
        before the prepared request or task is created.

        The `source_type`/`info_hash`/... arguments are internal: they are
        set by Cove's own torrent routing below and by `add_torrent_file`,
        never by anything that carries user input (the local API and the
        native-messaging drop directory both pass explicit kwargs only).

        This is the backward-compatible entry point: it prepares the request
        and immediately commits it. The queue itself never shows UI; the
        Download File Info preflight lives in the manual GUI coordinator,
        which prepares first and commits only after the user confirms.
        """
        prepared = self.prepare_url(
            url,
            out_dir=out_dir,
            filename=filename,
            connections=connections,
            speed_limit_kbps=speed_limit_kbps,
            cookies=cookies,
            referrer=referrer,
            user_agent=user_agent,
            source_type=source_type,
            info_hash=info_hash,
            torrent_name=torrent_name,
            torrent_path=torrent_path,
            debrid_route=debrid_route,
            intake=intake,
            selected_files=selected_files,
            video_height=video_height,
            video_container=video_container,
            audio_choice=audio_choice,
        )
        if prepared is None:
            return None
        return self.commit_prepared(prepared)

    def prepare_url(
        self,
        url: str,
        out_dir: str | None = None,
        filename: str | None = None,
        *,
        connections: int | None = None,
        speed_limit_kbps: int = 0,
        cookies: str = "",
        referrer: str = "",
        user_agent: str = "",
        source_type: str = SOURCE_PLAIN,
        info_hash: str = "",
        torrent_name: str = "",
        torrent_path: str = "",
        debrid_route: str = "",
        intake: str = "unknown",
        selected_files=None,
        video_height: int = 0,
        video_container: str = "",
        audio_choice: str = "",
    ) -> Optional[PreparedDownload]:
        """Classify one URL and compute its task specification.

        For new downloads, the browser cookie value is discarded at admission;
        the prepared request carries only its cleaned presence, never its value.
        Browser-provided referrers retain only a valid origin, or are omitted.

        Purely local and side-effect free: no database row, no DownloadTask,
        no aria2 call, no backend launch, no provider request and no
        persistent task state. Returns None for exactly the requests the
        legacy path rejected (unapproved source type, non-URL, magnet with
        BitTorrent disabled, missing video backend). A magnet whose parsing
        fails is also refused here, exactly where `_add_magnet` refused it.

        For an http(s) URL the returned value carries the classification
        (backend/category), the effective destination (`out_dir`), the
        optional explicit `filename` (None means the server/backend naming
        is preserved) and every commit-time kwarg, so `commit_prepared` can
        recreate the exact legacy task.
        """
        url = url.strip()
        if debrid.is_mega_folder_url(url):
            self.error.emit(debrid.MEGA_FOLDER_INTAKE_MESSAGE)
            return None
        if gofile.is_share_url(url):
            # A share page is a web app, not a file. Only the listing flow
            # (add_gofile_files) may create Gofile rows.
            self.error.emit(gofile.INTAKE_MESSAGE)
            return None
        browser_cookies_seen = bool(_clean_header(cookies))
        referrer = referrer_origin(referrer)
        user_agent = _clean_header(user_agent)
        if source_type not in SOURCE_TYPES:
            return None
        try:
            selection = torrent.normalize_file_selection(selected_files)
        except TorrentError as exc:
            self.error.emit(str(exc))
            return None
        dedicated_video = source_type == SOURCE_VIDEO
        try:
            video_height = _checked_video_height(video_height)
        except ValueError:
            self.error.emit("Choose a valid video resolution.")
            return None
        if video_height and not dedicated_video:
            # Only the video dialog offers a resolution. Dropping it would
            # download something other than what was asked for.
            self.error.emit("A video resolution can only be chosen for a video download.")
            return None
        try:
            video_container = _checked_video_container(video_container)
        except ValueError:
            self.error.emit("Choose a valid video format.")
            return None
        if video_container and not dedicated_video:
            self.error.emit("A video format can only be chosen for a video download.")
            return None
        try:
            audio_choice = _checked_audio_choice(audio_choice, video_height, video_container)
        except ValueError:
            self.error.emit("Choose a valid audio format.")
            return None
        if audio_choice and not dedicated_video:
            self.error.emit("Audio only can only be chosen for a video download.")
            return None
        if dedicated_video:
            from .extractor import is_single_http_url
            if not is_single_http_url(url):
                self.error.emit("Enter one HTTP or HTTPS URL.")
                return None
        elif not URL_RE.match(url):
            return None
        elif torrent.is_magnet(url):
            # A magnet is torrent work whatever the settings say. aria2
            # accepts one through addUri and answers with the *metadata*
            # download, which reports itself complete at 100% under a
            # "[METADATA]<hash>" file name with none of the torrent on
            # disk - indistinguishable, in the plain lifecycle, from a
            # finished file. So a magnet never reaches that lifecycle:
            # with BitTorrent support off there is nothing to route it to,
            # and the add is refused before any aria2 job exists.
            if not self._torrent_enabled():
                self.error.emit(TORRENT_SUPPORT_DISABLED)
                return None
            if source_type == SOURCE_PLAIN:
                try:
                    magnet = torrent.parse_magnet(url)
                except TorrentError as exc:
                    self.error.emit(str(exc))
                    return None
                if self._live_torrent(magnet.info_hash):
                    self.error.emit("That torrent is already in Cove's queue.")
                    return None
                source_type = SOURCE_TORRENT
                info_hash = magnet.info_hash
                torrent_name = _safe_torrent_name(magnet.display_name)
        if selection is not None and (
            source_type != SOURCE_TORRENT or not torrent_path
        ):
            # Nothing downstream of here can apply a subset without the
            # manifest a managed .torrent provides, and silently dropping
            # it would download every file instead of the chosen few.
            self.error.emit(TORRENT_SELECTION_UNSUPPORTED)
            return None
        import posixpath
        from urllib.parse import unquote, urlparse
        from .config import categorize
        from .extractor import _is_media_page_url, is_youtube_url
        from .hls import is_hls_url
        media_page = not dedicated_video and _is_media_page_url(url)
        if dedicated_video:
            backend = "yt-dlp"
        elif gofile.is_delivery_url(url):
            backend = "aria2"
        elif media_page:
            backend = "yt-dlp"
        else:
            backend = "ffmpeg" if is_hls_url(url) else (
                "yt-dlp" if is_youtube_url(url) else "aria2"
            )
            # Use video naming and privacy while retaining the paste's URL-based destination.
            if backend == "yt-dlp" and source_type == SOURCE_PLAIN and not filename:
                source_type = SOURCE_VIDEO
        if backend in {"ffmpeg", "yt-dlp"}:
            from .extractor import resolve_ytdlp
            from .hls import resolve_ffmpeg

            found = resolve_ffmpeg() if backend == "ffmpeg" else resolve_ytdlp()
            if not found:
                self.error.emit(f"{backend} is required for this video download")
                return None
            requested_name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
            requested_name = "".join(c for c in requested_name if ord(c) >= 32).strip()
            if source_type == SOURCE_VIDEO:
                stem = "audio" if audio_choice else "video"
            elif requested_name:
                stem = (
                    media_requested_stem(requested_name) if media_page
                    else requested_name.rsplit(".", 1)[0]
                )
            elif media_page:
                page = urlsplit(url)
                if page.netloc.lower() == "commons.wikimedia.org":
                    title = unquote(page.path.rsplit("/", 1)[-1])
                    stem = re.sub(r"^File:", "", title, flags=re.IGNORECASE).rsplit(".", 1)[0]
                else:
                    stem = unquote(page.path.split("/", 3)[2])
                stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f]+', "_", stem).strip(" ._")
            else:
                path_part = urlparse(url).path.rsplit("/", 1)[-1]
                stem = path_part.rsplit(".", 1)[0] if "." in path_part else "video"
            suffix = f".{_chosen_extension(video_container, audio_choice) or 'mp4'}"
            filename = media_output_filename(stem, suffix) if media_page else f"{stem}{suffix}"
            category = "Music" if audio_choice else "Videos"
        else:
            category = categorize(url)
            requested_name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
            requested_name = "".join(c for c in requested_name if ord(c) >= 32).strip()
            filename = requested_name or None
        effective_connections = (
            self.settings.connections_per_server if connections is None else connections
        )
        effective_connections = min(
            max(int(effective_connections), 1), MAX_CONNECTIONS_PER_SERVER
        )
        if out_dir:
            dest_dir = out_dir
        else:
            dest_dir = self._resolve_category_dir(url, category=category if dedicated_video or media_page else None)
        return PreparedDownload(
            url=url,
            backend=backend,
            category=category,
            out_dir=dest_dir,
            filename=filename,
            connections=effective_connections,
            speed_limit_kbps=speed_limit_kbps,
            browser_cookies_seen=browser_cookies_seen,
            referrer=referrer,
            user_agent=user_agent,
            source_type=source_type,
            info_hash=info_hash,
            torrent_name=torrent_name,
            torrent_path=torrent_path,
            debrid_route=debrid_route,
            intake=intake,
            selected_files=selection,
            video_height=video_height,
            video_container=video_container,
            audio_choice=audio_choice,
        )

    def commit_prepared(
        self, prepared: PreparedDownload, *, p2p_consent_granted=False,
    ) -> Optional[int]:
        """Create exactly one task from a prepared request.

        This is the single authoritative task-creation path: the legacy
        `add_url` and the Download File Info preflight both commit through
        here, so the two can never drift apart. The database insert, the
        in-memory DownloadTask, the diagnostic event, the task_added signal
        and the auto-start scheduling are exactly what the pre-feature
        `add_url` did after its classification step.
        Only literal True for `p2p_consent_granted` seeds per-task consent
        before the task can start.
        """
        t = DownloadTask(
            id=-1,
            url=prepared.url,
            out_dir=prepared.out_dir,
            connections=prepared.connections,
            speed_limit_kbps=prepared.speed_limit_kbps,
            backend=prepared.backend,
            filename=prepared.filename,
            referrer=prepared.referrer,
            user_agent=prepared.user_agent,
            source_type=prepared.source_type,
            info_hash=prepared.info_hash,
            torrent_name=prepared.torrent_name,
            torrent_path=prepared.torrent_path,
            selected_files=prepared.selected_files,
            debrid_route=prepared.debrid_route,
            video_height=prepared.video_height,
            video_container=prepared.video_container,
            audio_choice=prepared.audio_choice,
        )
        t.browser_cookies_seen = prepared.browser_cookies_seen
        with db.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO downloads
                    (url, out_dir, connections, speed_limit_kbps, status,
                     created_at, category, backend, filename,
                     referrer, user_agent,
                     source_type, info_hash, torrent_name, torrent_path,
                     selected_files, debrid_route, video_height, video_container, audio_choice)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    prepared.url,
                    prepared.out_dir,
                    prepared.connections,
                    prepared.speed_limit_kbps,
                    "queued",
                    time.time(),
                    prepared.category,
                    prepared.backend,
                    prepared.filename,
                    prepared.referrer,
                    prepared.user_agent,
                    prepared.source_type,
                    prepared.info_hash,
                    prepared.torrent_name,
                    prepared.torrent_path,
                    torrent.serialize_file_selection(prepared.selected_files),
                    prepared.debrid_route,
                    prepared.video_height,
                    prepared.video_container,
                    prepared.audio_choice,
                ),
            )
            t.id = cur.lastrowid
        if p2p_consent_granted is True and t.source_type == SOURCE_TORRENT:
            self._consent_granted.add(t.id)
        self.tasks[t.id] = t
        self._diag_url_added(t, prepared.intake)
        self.task_added.emit(t.id)
        self._maybe_start_next()
        return t.id

    def add_debrid_files(self, entries, out_dir: str) -> list[int]:
        """Commit a selected folder manifest atomically, storing virtual links only."""
        from .config import categorize

        base = os.path.abspath(out_dir)
        rows = []
        file_paths, directory_paths = set(), set()
        for entry in entries:
            parts = debrid._mega_path(entry.path)
            if entry.name != parts[-1]:
                raise debrid._mega_error(debrid._MEGA_BAD_LIST)
            link = debrid._mega_virtual_link(entry.locked_link)
            size = debrid._mega_filesize(entry.size)
            folded = tuple(part.casefold() for part in parts)
            prefixes = {folded[:i] for i in range(1, len(folded))}
            if (folded in file_paths or folded in directory_paths
                    or not prefixes.isdisjoint(file_paths)):
                raise debrid._mega_error("The selected MEGA files contain conflicting paths.")
            file_paths.add(folded)
            directory_paths.update(prefixes)
            dest = os.path.join(base, *parts[:-1])
            if not _within(base, dest):
                raise debrid._mega_error("This MEGA folder contains a path Cove will not write to.")
            rows.append((dest, parts[-1], size, link))
        connections = min(max(int(self.settings.connections_per_server), 1), MAX_CONNECTIONS_PER_SERVER)
        now, created = time.time(), []
        with db.connect() as conn:
            for dest, name, size, link in rows:
                existing = conn.execute(
                    "SELECT id FROM downloads WHERE url=? "
                    "AND status NOT IN ('completed','error','removed') LIMIT 1", (link,),
                ).fetchone()
                if existing is not None:
                    continue
                cur = conn.execute(
                    """INSERT INTO downloads
                       (url, out_dir, connections, speed_limit_kbps, status,
                        created_at, category, backend, filename, total_bytes,
                        source_type, debrid_route)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (link, dest, connections, 0, "queued", now, categorize(name),
                     "aria2", name, size, SOURCE_DEBRID_FILE, debrid.ALL_DEBRID),
                )
                created.append(DownloadTask(
                    id=cur.lastrowid, url=link, out_dir=dest, connections=connections,
                    filename=name, total_bytes=size, created_at=now,
                    source_type=SOURCE_DEBRID_FILE, debrid_route=debrid.ALL_DEBRID,
                ))
        for task in created:
            self.tasks[task.id] = task
            self._diag_url_added(task, "manual")
            self.task_added.emit(task.id)
        if created:
            self._maybe_start_next()
        return [task.id for task in created]

    def add_gofile_browser(self, request, capability):
        from .config import categorize
        if not gofile.is_relay_delivery_url(request.get("url")):
            return None
        name = validate_public_filename(request.get("filename") or "download")
        if any(t.url == request["url"] and t.status not in ("completed", "error") for t in self.tasks.values()):
            return None
        self.gofile_relay.local_url(capability)  # Must still be a live registration.
        dest = request.get("directory") or self._resolve_category_dir(request["url"])
        size, now = request["file_size"], time.time()
        connections = min(max(int(self.settings.connections_per_server), 1), MAX_CONNECTIONS_PER_SERVER)
        with db.connect() as conn:
            cur = conn.execute("""INSERT INTO downloads
                (url, filename, out_dir, connections, status, created_at, total_bytes, source_type, category)
                VALUES (?,?,?,?,?,?,?,?,?)""", (request["url"], name, dest, connections, "queued", now,
                                              size, SOURCE_GOFILE_BROWSER, categorize(name)))
            tid = cur.lastrowid
        self.tasks[tid] = DownloadTask(id=tid, url=request["url"], filename=name, out_dir=dest,
            connections=connections, created_at=now, source_type=SOURCE_GOFILE_BROWSER,
            expected_size=size or None, total_bytes=size)
        self._gofile_caps[tid] = capability
        self.task_added.emit(tid)
        QTimer.singleShot(0, self._maybe_start_next)
        return tid

    def _release_gofile(self, t):
        self.gofile_relay.unregister(self._gofile_caps.pop(t.id, None))
        t.resolved_url = ""

    def stop_gofile_relay(self):
        self.gofile_relay.stop()
        self._gofile_caps.clear()
        for t in self.tasks.values():
            if t.source_type == SOURCE_GOFILE_BROWSER:
                t.resolved_url = ""

    def _gofile_target(self, t):
        from .gofile_relay import FRESH_AUTHORIZATION
        if not gofile.is_delivery_url(t.url):
            raise ValueError(FRESH_AUTHORIZATION)
        return self.gofile_relay.local_url(self._gofile_caps.get(t.id))

    def _gofile_live(self, t):
        if t.source_type != SOURCE_GOFILE_BROWSER:
            return True
        from .gofile_relay import FRESH_AUTHORIZATION
        try:
            self._gofile_target(t)
            return True
        except ValueError:
            t.status, t.error, t.finished_at = "error", FRESH_AUTHORIZATION, time.time()
            self._persist(t)
            self.task_changed.emit(t.id)
            return False

    def add_gofile_files(self, entries, out_dir: str) -> list[int]:
        """Commit a selected Gofile manifest atomically.

        Rows store only a stable file reference. The download link and the
        account cookie are resolved again at every launch.
        """
        from .config import categorize

        base = os.path.abspath(out_dir)
        rows = []
        file_paths, directory_paths = set(), set()
        for entry in entries:
            parts = gofile._path(entry.path)
            if entry.name != parts[-1]:
                raise gofile.GofileError("unsafe_path", gofile.BAD_LISTING)
            ref = gofile.file_ref(entry.share, entry.file_id)
            size = gofile._size(entry.size)
            folded = tuple(part.casefold() for part in parts)
            prefixes = {folded[:i] for i in range(1, len(folded))}
            if (folded in file_paths or folded in directory_paths
                    or not prefixes.isdisjoint(file_paths)):
                raise gofile.GofileError(
                    "conflict", "The selected Gofile files contain conflicting paths.")
            file_paths.add(folded)
            directory_paths.update(prefixes)
            dest = os.path.join(base, *parts[:-1])
            if not _within(base, dest):
                raise gofile.GofileError(
                    "unsafe_path", "This Gofile share contains a path Cove will not write to.")
            rows.append((dest, parts[-1], size, ref))
        connections = min(max(int(self.settings.connections_per_server), 1), MAX_CONNECTIONS_PER_SERVER)
        now, created = time.time(), []
        with db.connect() as conn:
            for dest, name, size, ref in rows:
                existing = conn.execute(
                    "SELECT id FROM downloads WHERE url=? "
                    "AND status NOT IN ('completed','error','removed') LIMIT 1", (ref,),
                ).fetchone()
                if existing is not None:
                    continue
                cur = conn.execute(
                    """INSERT INTO downloads
                       (url, out_dir, connections, speed_limit_kbps, status,
                        created_at, category, backend, filename, total_bytes,
                        source_type)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (ref, dest, connections, 0, "queued", now, categorize(name),
                     "aria2", name, size, SOURCE_GOFILE_FILE),
                )
                created.append(DownloadTask(
                    id=cur.lastrowid, url=ref, out_dir=dest, connections=connections,
                    filename=name, total_bytes=size, created_at=now,
                    source_type=SOURCE_GOFILE_FILE,
                ))
        for task in created:
            self.tasks[task.id] = task
            self._diag_url_added(task, "manual")
            self.task_added.emit(task.id)
        if created:
            self._maybe_start_next()
        return [task.id for task in created]

    def add_cached_torrent_files(
        self, cached, selection, out_dir: str | None = None, *,
        url: str = "", intake: str = "unknown",
    ) -> list[int]:
        """Queue the chosen files of a torrent a provider already holds.

        For a magnet the user picked files from the *provider's* listing:
        no `.torrent` exists, so `selection` names `cached.files` by their
        `index` (None means every file) and is never an aria2 selection.
        Nothing here touches aria2's BitTorrent engine or the swarm, so none
        of the local-P2P policy applies; the rows are ordinary provider
        downloads, exactly what `_materialize_cached_torrent` makes, just
        created in one step because there is no source row to reuse.

        Either every row is created or none is. A selection that does not
        match the listing creates nothing.
        """
        from .config import categorize

        if self._live_torrent(cached.info_hash):
            self.error.emit("That torrent is already in Cove's queue.")
            return []
        by_index = {f.index: f for f in cached.files}
        if selection is None:
            files = list(cached.files)
        else:
            try:
                chosen = torrent.normalize_file_selection(selection)
            except TorrentError as exc:
                self.error.emit(str(exc))
                return []
            files = [by_index.get(i) for i in chosen]
            if any(f is None for f in files):
                self.error.emit(TORRENT_PREFLIGHT_FAILED)
                return []
        if not files:
            return []
        base = out_dir or self._resolve_category_dir(url)
        rows = []
        file_paths, directory_paths = set(), set()
        for f in files:
            parts = cached.destination_parts(f)
            dest_dir = os.path.join(base, *parts[:-1]) if len(parts) > 1 else base
            if not _within(base, dest_dir):
                self.error.emit("This torrent contains a file path Cove will not write to.")
                return []
            # One path can be neither two files nor a file and a folder; the
            # provider validated each component, not the set of them.
            folded = tuple(part.casefold() for part in parts)
            prefixes = {folded[:i] for i in range(1, len(folded))}
            if (folded in file_paths or folded in directory_paths
                    or not prefixes.isdisjoint(file_paths)):
                self.error.emit("This torrent contains conflicting file paths.")
                return []
            file_paths.add(folded)
            directory_paths.update(prefixes)
            rows.append((dest_dir, parts[-1], f))
        connections = min(
            max(int(self.settings.connections_per_server), 1), MAX_CONNECTIONS_PER_SERVER
        )
        now, created = time.time(), []
        with db.connect() as conn:
            for dest_dir, name, f in rows:
                link = _cached_file_link(f)
                cur = conn.execute(
                    """
                    INSERT INTO downloads
                        (url, out_dir, connections, speed_limit_kbps,
                         status, created_at, category, backend, filename,
                         total_bytes, source_type, info_hash,
                         torrent_name, debrid_route,
                         debrid_item_id, debrid_file_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        link, dest_dir, connections, 0, "queued", now,
                        categorize(name), "aria2", name, f.size,
                        SOURCE_TORRENT_FILE, cached.info_hash, cached.name,
                        cached.provider, f.item_id, f.file_id,
                    ),
                )
                created.append(DownloadTask(
                    id=cur.lastrowid, url=link, out_dir=dest_dir,
                    connections=connections, filename=name, total_bytes=f.size,
                    created_at=now, source_type=SOURCE_TORRENT_FILE,
                    info_hash=cached.info_hash, torrent_name=cached.name,
                    debrid_route=cached.provider,
                    debrid_item_id=f.item_id, debrid_file_id=f.file_id,
                ))
        for task in created:
            self.tasks[task.id] = task
            self._diag_url_added(task, intake)
            self.task_added.emit(task.id)
        self._maybe_start_next()
        return [task.id for task in created]

    # ---- diagnostics ---------------------------------------------------
    #
    # Observation only. Every helper below is best effort: it records what
    # happened and never influences routing, validation or task state.

    def _diag(self, component: str, event: str, level: str = "INFO", **kw) -> None:
        try:
            diagnostics.emit(component, event, level, **kw)
        except Exception:
            pass

    def _diag_url_added(self, t: DownloadTask, intake: str) -> None:
        facts = diagnostics.url_facts(t.url)
        self._diag(
            "queue", "url_added", "INFO", task_id=t.id,
            intake=intake if intake in _INTAKE_SOURCES else "unknown",
            scheme=facts["scheme"], host=facts["host"],
            classification=facts["classification"], backend=t.backend,
            source_type=t.source_type,
        )

    def _diag_task_failed(self, t: DownloadTask, reason: str) -> None:
        self._diag("queue", "task_failed", "ERROR", task_id=t.id,
                   backend=t.backend, reason=reason)

    def _diag_engine_output_rejected(self, t, reported, work, exc) -> None:
        """Record why a publication was refused, without echoing the path.

        Everything here is derived from values the queue already holds. The
        validation decision itself was made in cove/output_paths.py and is
        not re-run, re-interpreted or influenced by this call.
        """
        try:
            reported_text = str(reported or "")
            work_root = str(getattr(work, "path", "") or "")
            facts = diagnostics.path_facts(reported_text, expected_root=work_root)
            exists = is_file = None
            if reported_text:
                try:
                    exists = os.path.exists(reported_text)
                    is_file = os.path.isfile(reported_text) if exists else None
                except OSError:
                    exists = is_file = None
            if t.source_type == SOURCE_VIDEO:
                # Publication exceptions can include the title in the destination path.
                self._diag(
                    "extractor.publish", "engine_output_rejected", "ERROR",
                    task_id=t.id, engine="yt-dlp", stage="validate_engine_output",
                    **_video_error_facts(exc),
                    absolute=facts["absolute"], depth=facts["depth"],
                    same_drive=facts["same_drive"], within_expected_root=facts["within_expected_root"],
                    exists=exists, is_file=is_file,
                )
                return
            self._diag(
                "extractor.publish", "engine_output_rejected", "ERROR",
                task_id=t.id, exc=exc,
                engine="yt-dlp",
                stage="validate_engine_output",
                rule=diagnostics.classify_output_path_error(str(exc)),
                path=diagnostics.sanitize_path(reported_text) if reported_text else None,
                expected_root=diagnostics.sanitize_path(work_root) if work_root else None,
                absolute=facts["absolute"],
                drive=facts["drive"],
                depth=facts["depth"],
                ext=facts["ext"],
                same_drive=facts["same_drive"],
                within_expected_root=facts["within_expected_root"],
                exists=exists,
                is_file=is_file,
            )
        except Exception:
            pass

    def _diag_engine_work_shape(self, t, work, reported) -> None:
        """Record the shape of the private work directory before it is cleaned.

        Counts and extensions only. The names inside that directory come from
        the page title, so they never reach the log.
        """
        try:
            names = _engine_work_files(work)
            candidates = _engine_output_candidates(work)
            reported_exists = None
            if reported:
                try:
                    reported_exists = os.path.exists(str(reported))
                except OSError:
                    reported_exists = None
            self._diag(
                "extractor.publish", "work_shape", "INFO",
                task_id=t.id, engine="yt-dlp",
                entries=len(names),
                candidates=len(candidates),
                exts=[] if t.source_type == SOURCE_VIDEO else sorted(
                    {os.path.splitext(name)[1].lower() for name in names}
                ),
                reported_exists=reported_exists,
                single_candidate=len(candidates) == 1,
            )
        except Exception:
            pass

    def _publish_extractor_output(
        self, work: WorkDirectory, reported: str, requested: str, *,
        use_media_suffix: bool = False, video: bool = False, container: str = "",
    ):
        """Publish the run's finished file, tolerating a stale reported name.

        yt-dlp exits 0 and prints the path it believes it produced. On Windows
        that name is sometimes not the file actually left behind, which failed
        an otherwise complete download. When the run's own work directory holds
        exactly one legitimate finished file, publish that instead; ambiguity
        and emptiness both still fail closed, and the fallback candidate goes
        through the same validation as any reported path.
        """
        def media_name(path: str) -> str:
            suffix = os.path.splitext(path)[1]
            if video and suffix.lower() not in _VIDEO_SUFFIXES:
                raise _UnplayableVideoError("Unsupported media suffix")
            if not _is_finished_media_file(path):
                raise OutputPathError("yt-dlp output is not the finished media file")
            return media_output_filename(media_requested_stem(requested), suffix)

        def publish(source, name):
            options = {}
            if container:
                # An explicit format is a promise about the file, not its name:
                # the suffix and the file's own header must both agree. The header
                # is read from the same pinned file that is then published.
                from .extractor import HEAD_BYTES, container_head_matches

                # A stale reported name is still a missing file, which the caller
                # recovers from, so existence is settled before the suffix.
                if validate_engine_output(work, source).suffix.lower() != f".{container}":
                    raise _WrongContainerError("Output is not the requested video format")

                def verify_head(head: bytes) -> None:
                    if not container_head_matches(head, container):
                        raise _WrongContainerError("Output is not the requested video format")

                options = {"verify_head": verify_head, "head_bytes": HEAD_BYTES}
            size = [0]
            published, identity = publish_output(
                work, source, name, return_identity=True, size_out=size, **options,
            )
            return published, identity, size[0]

        if reported:
            public_name = media_name(reported) if use_media_suffix else requested
            try:
                return publish(reported, public_name)
            except MissingEngineOutputError as missing:
                rejection = missing
        else:
            rejection = OutputPathError("yt-dlp did not report a final output path")
        candidates = _engine_output_candidates(work)
        if use_media_suffix:
            candidates = [path for path in candidates if _is_finished_media_file(path)]
        if video and not candidates:
            raise _UnplayableVideoError("No finished media file")
        if len(candidates) != 1:
            raise rejection
        published_suffix = os.path.splitext(candidates[0])[1]
        fallback = (
            media_name(candidates[0]) if use_media_suffix
            else validate_public_filename(os.path.splitext(requested)[0] + published_suffix)
        )
        return publish(candidates[0], fallback)

    def _debrid_credential_facts(self) -> dict:
        """Configured-or-not, as booleans. Never the credential itself."""
        try:
            return {
                "rd_enabled": bool(getattr(self.settings, "real_debrid_enabled", False)),
                "rd_authenticated": bool(
                    getattr(self.settings, "real_debrid_api_token", "")
                ),
            }
        except Exception:
            return {"rd_enabled": False, "rd_authenticated": False}

    def add_urls(
        self, urls: list[str], out_dir: str | None = None, intake: str = "unknown"
    ) -> list[int]:
        return [
            tid
            for u in urls
            if (tid := self.add_url(u, out_dir, intake=intake)) is not None
        ]

    # ---- torrent input ------------------------------------------------

    def _torrent_enabled(self) -> bool:
        return getattr(self.settings, "torrent_support_enabled", False) is True

    def _live_torrent(self, info_hash: str) -> bool:
        """True when this info hash is already represented in the queue.

        Completed rows are deliberately not counted: re-adding a torrent
        you finished last month is a legitimate thing to do, and matches
        how the queue already treats a finished HTTP download.

        A local `.torrent` parked on its file-choice preflight counts as
        represented even though no task exists yet. It already holds the
        managed copy and it is going to become a task, and the commit that
        would otherwise have blocked a duplicate is sitting waiting for the
        user - so for exactly as long as that dialog is open, an identical
        magnet from Search, the extension, the API or a second instance has
        to be refused here instead.
        """
        if not info_hash:
            return False
        if info_hash in self._preflight_hashes:
            return True
        return any(
            t.info_hash == info_hash
            and t.source_type in (SOURCE_TORRENT, SOURCE_TORRENT_FILE)
            and t.status in {"queued", "active", "paused", "error"}
            for t in self.tasks.values()
        )

    def _add_magnet(
        self, url: str, *, out_dir: str | None = None, speed_limit_kbps: int = 0,
        intake: str = "unknown",
    ) -> Optional[int]:
        """Route a magnet to a torrent source task.

        Only the info hash survives parsing, but the original magnet is
        still what gets persisted as the task's URL: it is local-only, and
        the trackers in it are what Slice B's local downloader will need.
        """
        prepared = self.prepare_url(
            url,
            out_dir=out_dir,
            speed_limit_kbps=speed_limit_kbps,
            intake=intake,
        )
        if prepared is None:
            return None
        return self.commit_prepared(prepared)

    def add_torrent_file(
        self,
        path: str,
        out_dir: str | None = None,
        *,
        duplicate_check=None,
        precommit=None,
    ) -> None:
        """Queue a local `.torrent`.

        Reading, bencode parsing, the info-dictionary SHA-1 and the copy
        into Cove's own store all happen on a worker; the GUI thread only
        ever sees the finished metadata and the managed path.

        `duplicate_check` is how an interactive caller gets a say: the info
        hash is only known after parsing, so the check cannot happen before
        the call. It is invoked on the GUI thread with the match and the
        torrent's name, and returning False abandons the add. Automation
        passes nothing and is never prompted.

        `precommit` is the second and larger say, and it is opt-in for the
        same reason: with nothing passed this method commits immediately,
        exactly as it always has, so the API bridge, the drop directory and
        every test double keep the pre-feature behaviour and no background
        caller can be made to wait on a desktop dialog. An interactive caller
        that passes one gets a `TorrentPreflight` instead of a task -- the
        authoritative manifest and a side-effect-free prepared request, with
        no row, no DownloadTask, no provider probe and no aria2 job yet -- and
        owns answering with `commit_torrent_preflight` or
        `discard_torrent_preflight`. A callee that raises before taking
        ownership fails closed here: the managed copy is cleaned and nothing
        is committed.
        """
        if not self._torrent_enabled():
            return
        dest = out_dir or self.settings.download_dir
        source = str(path)

        def on_done(result) -> None:
            meta, managed_path = result
            if meta.info_hash in self._preflight_hashes:
                # An earlier copy of this torrent is still on screen or still
                # queued behind one. Refusing here rather than at commit time
                # means the user is never asked to choose files twice for one
                # torrent, and two preflights can never share the one managed
                # copy their common info hash names. Checked before
                # `_live_torrent`, which also covers held preflights, so this
                # case keeps its own accurate sentence.
                self.error.emit(TORRENT_PREFLIGHT_PENDING)
                return
            if self._live_torrent(meta.info_hash):
                self.error.emit("That torrent is already in Cove's queue.")
                return
            if duplicate_check is not None:
                match = self.find_duplicate(
                    torrent.minimal_magnet(meta.info_hash),
                    source_type=SOURCE_TORRENT,
                    info_hash=meta.info_hash,
                )
                if match is not None and not duplicate_check(match, meta.name):
                    return
            # The minimal magnet is the task URL: it identifies the torrent
            # without persisting anything the .torrent might carry. The
            # persisted path is Cove's own copy, not the user's file, so a
            # restart or a retry cannot depend on where they put it.
            kwargs = dict(
                out_dir=dest,
                source_type=SOURCE_TORRENT,
                info_hash=meta.info_hash,
                torrent_name=meta.name,
                torrent_path=managed_path,
            )
            url = torrent.minimal_magnet(meta.info_hash)
            if precommit is None:
                self.add_url(url, **kwargs)
                return
            prepared = self.prepare_url(url, **kwargs)
            if prepared is None:
                # Refused during classification, which already said why. The
                # copy was made for a request that will never exist.
                self._discard_managed_copy(meta.info_hash, managed_path)
                return
            request = TorrentPreflight(metadata=meta, prepared=prepared)
            self.hold_torrent_preflight(request)
            try:
                precommit(request)
            except Exception:
                # The callee never took ownership, so this still owns the
                # copy. Fail closed: no task, no fallback to "all files".
                self.discard_torrent_preflight(request)
                self.error.emit(TORRENT_PREFLIGHT_FAILED)

        self._spawn(
            self._read_and_store_torrent, source,
            on_done=on_done, on_fail=self.error.emit,
        )

    # ---- magnet metadata resolution ------------------------------------
    #
    # A magnet arrives with nothing but an info hash, so choosing files from
    # one needs the metainfo fetched from the swarm first - and fetched
    # *before* any commitment exists, or the choice would be happening after
    # the download it constrains had already started.
    #
    # The ordering is the whole design, and is deliberately the opposite way
    # round from the local `.torrent` path, which stores its managed copy
    # before it knows whether the torrent is a duplicate. A magnet publishes
    # its hash in the URI, so there is no excuse for writing anything first:
    #
    #     canonical info hash -> duplicate / live / held decision
    #       -> hold claimed -> metadata fetched -> hash verified
    #       -> managed copy published -> preflight handed over
    #
    # What comes back is an ordinary TorrentPreflight: the same record, held
    # hash, commit and discard as a local `.torrent`. There is no second
    # preflight model, and nothing here chooses files.

    def magnet_intake_check(self, url: str):
        """Eligibility that does not depend on the local download engine.

        Keep the existing refusal order: support, parsing, resolving, held,
        then live. This takes no hold and grants no network permission. A
        provider-served magnet needs only this much: no aria2 BitTorrent
        job is ever created for it.
        """
        if not self._torrent_enabled():
            return None, MAGNET_ERROR, TORRENT_SUPPORT_DISABLED
        try:
            magnet = torrent.parse_magnet(url)
        except TorrentError as exc:
            return None, MAGNET_ERROR, str(exc)
        if magnet.info_hash in self._magnet_resolutions:
            return magnet, MAGNET_DUPLICATE, MAGNET_ALREADY_RESOLVING
        if magnet.info_hash in self._preflight_hashes:
            return magnet, MAGNET_DUPLICATE, TORRENT_PREFLIGHT_PENDING
        if self._live_torrent(magnet.info_hash):
            return magnet, MAGNET_DUPLICATE, "That torrent is already in Cove's queue."
        return magnet, "", ""

    def magnet_preflight_check(self, url: str):
        """Read-only eligibility for the local metadata fetch.

        `magnet_intake_check`, then whether the engine can take the work.
        """
        magnet, state, message = self.magnet_intake_check(url)
        if state:
            return magnet, state, message
        if self._aria2_admission != "open":
            return magnet, MAGNET_BLOCKED, MAGNET_UNAVAILABLE_TEXT
        return magnet, "", ""

    def hold_info_hash(self, info_hash: str) -> None:
        """Mark a torrent as spoken for while a dialog about it is open."""
        if info_hash:
            self._preflight_hashes.add(info_hash)

    def release_info_hash(self, info_hash: str) -> None:
        self._preflight_hashes.discard(info_hash)

    def resolve_magnet_preflight(
        self,
        url: str,
        *,
        out_dir: str | None = None,
        intake: str = "unknown",
        on_resolved=None,
        on_failed=None,
        timeout_s: float | None = None,
        poll_s: float | None = None,
        p2p_consent_granted: bool = False,
    ) -> MagnetResolution:
        """Fetch a magnet's metainfo and turn it into a torrent preflight.

        Asynchronous: the swarm round trip, the parse and the info-hash
        verification all happen on a worker, and the returned handle is how
        the interactive caller cancels. Current local-P2P policy and either
        persistent consent or this request's explicit grant must authorize
        the metadata fetch, and are rechecked at RPC admission. It comes back
        already settled when the request is refused outright: a magnet that
        will not parse, or one whose torrent is already spoken for, never
        reaches aria2 at all.

        Exactly one of `on_resolved(request)` / `on_failed(resolution)` is
        called per request. `on_resolved` receives a `TorrentPreflight` and
        takes ownership of it, exactly as `add_torrent_file`'s `precommit`
        does; `on_failed` receives this handle, whose `state` says which
        failure it was. A refusal made before any work started calls back
        inline, from this method.
        """
        resolution = MagnetResolution("", str(url))
        if on_resolved is None:
            # A success always produces a held preflight, which always needs
            # an owner to commit or discard it. With nobody to hand it to,
            # nothing would release the hash or delete the managed copy - so
            # refuse here rather than after a wasted swarm round trip.
            return self._refuse_magnet_resolution(
                resolution, MAGNET_ERROR, TORRENT_PREFLIGHT_FAILED, on_failed
            )
        magnet, state, message = self.magnet_preflight_check(url)
        if magnet is not None:
            resolution = MagnetResolution(
                magnet.info_hash, magnet.original_uri,
                p2p_consent_granted=p2p_consent_granted,
            )
        if state:
            return self._refuse_magnet_resolution(resolution, state, message, on_failed)
        policy = self.local_p2p_policy(consent_granted=p2p_consent_granted)
        if policy != P2P_ALLOW:
            return self._refuse_magnet_resolution(
                resolution, MAGNET_BLOCKED, self.magnet_p2p_policy_message(policy),
                on_failed,
            )

        # The claim itself: one entry in the queue's one held-hash registry,
        # taken now and held continuously until either a preflight inherits
        # it or this request fails. Nothing else can own this torrent in
        # between, so no managed copy can be published under it twice.
        self._preflight_hashes.add(magnet.info_hash)
        self._magnet_resolutions[magnet.info_hash] = resolution

        dest = out_dir or self.settings.download_dir
        self._spawn(
            self._resolve_magnet_metadata,
            self.rpc,
            resolution,
            MAGNET_METADATA_TIMEOUT_S if timeout_s is None else timeout_s,
            MAGNET_METADATA_POLL_S if poll_s is None else poll_s,
            on_done=lambda meta, r=resolution: self._on_magnet_resolved(
                r, meta, dest, intake, on_resolved, on_failed
            ),
            on_fail=lambda msg, r=resolution: self._on_magnet_resolution_failed(
                r, msg, on_failed
            ),
        )
        return resolution

    def _refuse_magnet_resolution(
        self, resolution: MagnetResolution, state: str, message: str, on_failed
    ) -> MagnetResolution:
        """End a request that never started, delivering its one result."""
        resolution.failure_message = message
        resolution.settle(state)
        if resolution.claim_delivery():
            self.error.emit(message)
            if on_failed is not None:
                on_failed(resolution)
        return resolution

    def _resolve_magnet_metadata(
        self, rpc, resolution: MagnetResolution, timeout_s: float, poll_s: float
    ):
        """Fetch, contain, parse and verify one magnet's metainfo.

        Runs on a QThreadPool worker; never call it from the GUI thread. It
        does a network round trip, a bencode parse and a SHA-1.

        Returns validated `TorrentMetadata` whose bytes are already in
        memory. Deliberately *not* a path: by the time this returns, the
        directory the metainfo was written to no longer exists.
        """
        try:
            # Inside the try: a workspace that cannot be created is a failure
            # of this resolution like any other, and must leave it with a
            # terminal state rather than an empty one. The OSError is
            # translated because its message carries a filesystem path and
            # the generic worker handler would put that in front of the user.
            try:
                workspace = tempfile.mkdtemp(prefix=MAGNET_WORKSPACE_PREFIX)
            except OSError:
                raise TorrentError(MAGNET_METADATA_UNAVAILABLE) from None
            resolution.note_workspace(workspace)
            meta = self._fetch_magnet_metadata(
                rpc, resolution, workspace, timeout_s, poll_s
            )
            # Cleanup is part of the result, not an afterthought. A metainfo
            # that parsed while a resolver-owned aria2 job survived is not a
            # clean success, and reporting one would hand the caller a
            # preflight with a stranded backend job behind it.
            if not QueueManager._clean_magnet_resolution(rpc, resolution):
                raise TorrentError(MAGNET_METADATA_UNAVAILABLE)
            # Past cancelling, but not yet declared a success: the caller
            # still has to store the copy and prepare the request, and those
            # decide whether this ends as SUCCESS or ERROR.
            if not resolution.begin_success():
                # Cancelled while the last of this was running. The state is
                # already CANCELLED and cleanup has already happened.
                raise TorrentError(MAGNET_METADATA_UNAVAILABLE)
            return meta
        except BaseException:
            # Whatever went wrong, this request's aria2 jobs and its
            # directory go with it. The original failure stays authoritative:
            # cleanup here never raises over it.
            #
            # Two attempts, the same bounded retry the success path gets: a
            # transient RPC or filesystem failure must not be the difference
            # between a timeout that cleans up and one that strands a job.
            # Each resource stays owned until its own removal succeeds, so
            # the second pass retries exactly what the first could not free.
            resolution.settle(MAGNET_ERROR)
            if not QueueManager._clean_magnet_resolution(rpc, resolution):
                QueueManager._clean_magnet_resolution(rpc, resolution)
            raise

    def _fetch_magnet_metadata(
        self, rpc, resolution: MagnetResolution, workspace: str,
        timeout_s: float, poll_s: float,
    ):
        """The metadata-only aria2 job, bounded in both time and trust."""
        if resolution.cancelled:
            raise TorrentError(MAGNET_METADATA_UNAVAILABLE)
        policy = self.local_p2p_policy(
            consent_granted=resolution.p2p_consent_grant.allowed,
        )
        if policy != P2P_ALLOW:
            message = self.magnet_p2p_policy_message(policy)
            resolution.failure_message = message
            resolution.settle(MAGNET_BLOCKED)
            raise TorrentError(message)
        try:
            gid = rpc.add_magnet_metadata(resolution.magnet_uri, workspace)
        except Aria2Error:
            # aria2's message for a bad magnet tends to quote the magnet.
            raise TorrentError(MAGNET_METADATA_UNAVAILABLE) from None
        # Recorded before the next cancellation check, so a cancel that lands
        # in this instant still finds the gid to clean up.
        resolution.note_gid(gid)

        deadline = time.monotonic() + timeout_s
        while True:
            if resolution.cancelled:
                raise TorrentError(MAGNET_METADATA_UNAVAILABLE)
            try:
                status = rpc.tell_status(gid)
            except Aria2Error:
                raise TorrentError(MAGNET_METADATA_UNAVAILABLE) from None
            # Owned before it is inspected: a child this request produced is
            # this request's to remove even if the status is a failure.
            resolution.note_children(status.get("followedBy"))
            state = str(status.get("status") or "")
            if state == "complete":
                break
            if state in ("error", "removed"):
                raise TorrentError(MAGNET_METADATA_UNAVAILABLE)
            if time.monotonic() >= deadline:
                resolution.settle(MAGNET_TIMEOUT)
                raise TorrentError(MAGNET_METADATA_TIMED_OUT)
            resolution.wait(poll_s)

        path = QueueManager._magnet_metadata_artifact(
            workspace, resolution.info_hash
        )
        # Only now is anything read. `read_torrent_file` checks the file's
        # size before opening it and never reads past Cove's `.torrent`
        # ceiling, so peer-supplied bytes cannot be turned into unbounded
        # memory here, and the parse is the same hardened one every other
        # `.torrent` goes through - no faster path for aria2's output.
        meta = torrent.read_torrent_file(path)
        if meta.info_hash != resolution.info_hash:
            # The filename aria2 chose said otherwise, which is exactly why
            # the filename is not identity. Peer-supplied metainfo that
            # hashes to a different torrent is refused outright.
            raise TorrentError(MAGNET_METADATA_MISMATCH)
        return meta

    @staticmethod
    def _magnet_metadata_artifact(workspace: str, info_hash: str) -> str:
        """The one file this request is contracted to have produced.

        aria2's `bt-save-metadata` names its output after the info hash, so
        the expected path is known in advance and never guessed at: no
        newest-file rule, no first-match glob, no display name. Anything
        other than exactly that one file - none, an extra, a differently
        named one - is ambiguous, and ambiguity fails closed.
        """
        expected = f"{info_hash}.torrent"
        try:
            found = sorted(
                name for name in os.listdir(workspace)
                if name.endswith(".torrent")
            )
        except OSError:
            raise TorrentError(MAGNET_METADATA_UNAVAILABLE) from None
        if found != [expected]:
            raise TorrentError(MAGNET_METADATA_UNAVAILABLE)
        path = os.path.join(workspace, expected)
        # A symlink is refused rather than followed, and refused *without*
        # being read: the target may be any file this process can open. Only
        # the link inside the workspace is ever deleted, never what it points
        # at, because cleanup removes the workspace and nothing else.
        if os.path.islink(path) or not os.path.isfile(path):
            raise TorrentError(MAGNET_METADATA_UNAVAILABLE)
        # Unreachable as the code stands, and deliberately kept: the name is
        # built from this workspace and the two checks above refuse any link,
        # so nothing that gets here can resolve elsewhere. It is a backstop
        # against a future change to how the artifact is found, not the guard
        # that does the work - a mutation removing it alone stays green.
        root = os.path.realpath(workspace)
        if os.path.dirname(os.path.realpath(path)) != root:
            raise TorrentError(MAGNET_METADATA_UNAVAILABLE)
        return path

    @staticmethod
    def _gid_is_gone(rpc, gid: str) -> bool:
        """Whether aria2 has no record of `gid` at all.

        Asked only to tell an already-purged result apart from one a failure
        left behind. Only aria2 saying so counts: a transport error, a
        timeout, a malformed reply and an unreachable daemon are all "no
        answer", and every one of them keeps the gid owned for the retry
        rather than letting an outage look like a successful cleanup.
        """
        try:
            return not rpc.tell_status(gid)
        except Aria2RpcError as exc:
            return exc.gid_not_found()
        except Exception:
            return False

    @staticmethod
    def _clean_magnet_resolution(rpc, resolution: MagnetResolution) -> bool:
        """Remove exactly what this request owns. Idempotent; True if clean.

        Only gids this request recorded - the metadata job it added and any
        descendant its own status named. Never every stopped download, never
        every job on this info hash, and never anything a user started.
        """
        clean = True
        for gid in resolution.owned_gids():
            try:
                # Removes a running job, and falls back to purging the
                # result entry of one that already finished - which is what
                # a completed metadata gid always is.
                rpc.remove(gid)
            except Exception:
                # Still ours, so the next pass can try again.
                clean = False
                continue
            try:
                rpc.remove_download_result(gid)
            except Exception:
                # Usually benign: for a gid that had already completed,
                # `remove` above fell back to purging the result itself, so
                # this second ask reports "not found". But an active gid that
                # `remove` really did stop still has a result entry, and a
                # transient failure purging *that* would leak it. The two are
                # indistinguishable from the error text, so ask aria2
                # instead: a gid it no longer knows about is genuinely gone.
                if not QueueManager._gid_is_gone(rpc, gid):
                    clean = False
                    continue
            resolution.release_gid(gid)
        workspace = resolution.workspace
        if workspace:
            try:
                shutil.rmtree(workspace)
            except FileNotFoundError:
                resolution.release_workspace()
            except OSError:
                clean = False
            else:
                resolution.release_workspace()
        return clean

    def _on_magnet_resolved(
        self, resolution: MagnetResolution, meta, dest: str, intake: str,
        on_resolved, on_failed,
    ) -> None:
        """Turn verified metainfo into the ordinary torrent preflight."""
        if not resolution.pending_success:
            # Cancelled or timed out while this result was on its way. The
            # check is on the resolution's own state rather than on delivery
            # bookkeeping alone, so nothing can publish a preflight for a
            # request that already ended some other way.
            return
        if not resolution.claim_delivery():
            return
        try:
            managed_path = torrent.store_managed_torrent(meta)
        except TorrentError as exc:
            resolution.settle(MAGNET_ERROR)
            self._release_magnet_hold(resolution)
            self.error.emit(str(exc))
            if on_failed is not None:
                on_failed(resolution)
            return
        # The original magnet is the request's URL, trackers and all. The
        # torrent's name comes from the metainfo, never from the magnet's
        # `dn`, which is a hint a stranger wrote.
        prepared = self.prepare_url(
            resolution.magnet_uri,
            out_dir=dest,
            source_type=SOURCE_TORRENT,
            info_hash=meta.info_hash,
            torrent_name=meta.name,
            torrent_path=managed_path,
            intake=intake,
        )
        if prepared is None:
            # Refused during classification, which already said why.
            resolution.settle(MAGNET_ERROR)
            self._release_magnet_hold(resolution)
            self._discard_managed_copy(meta.info_hash, managed_path)
            if on_failed is not None:
                on_failed(resolution)
            return
        resolution.settle(MAGNET_SUCCESS)
        request = TorrentPreflight(
            metadata=meta, prepared=prepared,
            p2p_consent_grant=resolution.p2p_consent_grant,
        )
        # The hold does not change hands so much as change owner in place:
        # the hash has been in `_preflight_hashes` since before the metadata
        # was fetched, and this is the request that inherits it. There is no
        # instant in which the torrent is unowned - which is why the
        # resolution only stops being its owner *after* the preflight starts.
        self.hold_torrent_preflight(request)
        self._magnet_resolutions.pop(resolution.info_hash, None)
        try:
            if on_resolved is not None:
                on_resolved(request)
        except Exception:
            # The callee never took ownership, so this still owns the copy.
            # Fail closed, exactly as the local `.torrent` preflight does.
            self.discard_torrent_preflight(request)
            self.error.emit(TORRENT_PREFLIGHT_FAILED)

    def _on_magnet_resolution_failed(
        self, resolution: MagnetResolution, message: str, on_failed
    ) -> None:
        if not resolution.claim_delivery():
            return  # A shutdown already answered for this request.
        resolution.failure_message = message
        resolution.p2p_consent_grant.revoke()
        self._release_magnet_hold(resolution)
        if resolution.state != MAGNET_CANCELLED:
            # A cancellation is the caller's own doing and needs no sentence.
            self.error.emit(message)
        if on_failed is not None:
            on_failed(resolution)

    def _release_magnet_hold(self, resolution: MagnetResolution) -> None:
        """Give up this request's claim on its info hash.

        Safe to call for a hash that has already moved on to a preflight or
        a task: the registry entry is this resolution's or nobody's, and the
        held hash is only dropped while this resolution still owns it.
        """
        if self._magnet_resolutions.get(resolution.info_hash) is resolution:
            self._magnet_resolutions.pop(resolution.info_hash, None)
            self._preflight_hashes.discard(resolution.info_hash)

    def cancel_magnet_resolutions(self) -> None:
        """Stop every magnet resolution and release its hold.

        For window close and application shutdown, where there is nobody left
        to hand a preflight to. Each resolution is abandoned *before* its hold
        is released, and abandoning claims delivery, so there is no instant in
        which the hash is free while a queued completion could still publish
        under it. Ordinary `cancel` would not do: a resolution already
        finishing a success declines it, and releasing that one's hold anyway
        would leave the torrent unowned with a publication still in flight.

        Both this and the completion callback run on the GUI thread, so the
        abandon-then-release pair cannot be interleaved by the very callback
        it is suppressing.
        """
        for resolution in list(self._magnet_resolutions.values()):
            resolution.abandon()
            self._release_magnet_hold(resolution)

    def hold_torrent_preflight(self, request: TorrentPreflight) -> None:
        """Record that this torrent is spoken for while its dialog is open.

        Held from the moment the request exists until it is committed or
        discarded, so that for the whole of that window the duplicate guard
        and `_info_hash_in_use` both treat it as an owner of the torrent.
        """
        if request.metadata.info_hash:
            self._preflight_hashes.add(request.metadata.info_hash)

    def commit_torrent_preflight(
        self, request: TorrentPreflight, selected_files=None
    ) -> Optional[int]:
        """Commit one preflighted local `.torrent` with the chosen files.

        `None` is every file, and is deliberately the same value an
        untouched request already carries, so confirming without changing
        anything follows the exact route Cove took before this preflight
        existed. A proper subset is canonicalised here, which is also where
        an explicitly empty choice is refused: `normalize_file_selection`
        has never accepted one, and this seam must not become the way in.
        """
        try:
            selection = torrent.normalize_file_selection(selected_files)
        except TorrentError as exc:
            # An unusable answer is not a reason to keep holding the torrent:
            # nothing will ever commit this request, so it is discarded like
            # any other abandoned preflight.
            self.error.emit(str(exc))
            self.discard_torrent_preflight(request)
            return None
        try:
            prepared = replace(request.prepared, selected_files=selection)
            granted = (
                request.p2p_consent_grant.consume()
                if request.p2p_consent_grant is not None else False
            )
            if granted:
                return self.commit_prepared(prepared, p2p_consent_granted=True)
            return self.commit_prepared(prepared)
        finally:
            # Released only once the task exists, so the managed copy is
            # never momentarily ownerless between the two.
            self._release_torrent_preflight(request)

    def discard_torrent_preflight(self, request: TorrentPreflight) -> None:
        """Drop a preflight nobody committed, taking its managed copy with it.

        The hold is released first so this request stops counting as an owner
        of its own copy; anything else still holding that info hash -- a live
        task, or a task removal racing this -- keeps the file.

        Only Cove's own copy: `discard_managed_torrent` refuses any path
        outside the store, so the `.torrent` the user picked is never touched
        whatever happens here.
        """
        self._release_torrent_preflight(request)
        self._discard_managed_copy(
            request.metadata.info_hash, request.prepared.torrent_path
        )

    def _release_torrent_preflight(self, request: TorrentPreflight) -> None:
        if request.p2p_consent_grant is not None:
            request.p2p_consent_grant.revoke()
        self._preflight_hashes.discard(request.metadata.info_hash)

    def _discard_managed_copy(self, info_hash: str, path: str) -> None:
        """Delete a managed `.torrent` no task is relying on.

        The copy belongs to the torrent, not to one request: a live task for
        the same info hash still needs it, which is the same rule task
        removal applies.
        """
        if path and not self._info_hash_in_use(info_hash):
            torrent.discard_managed_torrent(path)

    @staticmethod
    def _read_and_store_torrent(source: str):
        """Parse the user's `.torrent` and copy it into Cove's store.

        Runs on a QThreadPool worker; never call it from the GUI thread.
        """
        meta = torrent.read_torrent_file(source)
        return meta, torrent.store_managed_torrent(meta)

    def _launch_torrent(self, t: DownloadTask) -> None:
        attempt = object()
        self._torrent_attempt[t.id] = attempt
        self._spawn(
            self._probe_torrent,
            t,
            on_done=lambda probed, tid=t.id: self._on_torrent_probed(tid, probed, attempt),
            on_fail=lambda msg, tid=t.id: self._fail_torrent_attempt(tid, attempt, msg),
        )

    def _current_torrent_attempt(self, tid: int, attempt: object) -> bool:
        t = self.tasks.get(tid)
        return (
            attempt is not None and self._torrent_attempt.get(tid) is attempt
            and t is not None and t.source_type == SOURCE_TORRENT and not t.gid
            and tid not in self._removing and tid not in self._unreconciled
        )

    def _void_torrent_attempt(self, tid: int) -> None:
        self._torrent_attempt.pop(tid, None)
        self._awaiting_consent.discard(tid)

    def _fail_torrent_attempt(self, tid: int, attempt: object, msg: str) -> None:
        if self._current_torrent_attempt(tid, attempt):
            self._fail_task(tid, msg)

    def _probe_torrent(self, t: DownloadTask):
        """Ask the providers whether they already hold this torrent.

        Returns the provider's answer *and* the torrent's own metadata,
        because a selected torrent needs both to decide anything and this
        is the only place the `.torrent` is read off the GUI thread. The
        metadata is None whenever it could not be trusted -- no managed
        copy, an unreadable one, or one whose info hash no longer matches
        the task -- which is exactly when a selection cannot be mapped.

        Runs on a QThreadPool worker; never call it from the GUI thread.
        """
        meta = None
        torrent_bytes = None
        info_hash = t.info_hash
        if t.torrent_path:
            try:
                meta = torrent.read_torrent_file(t.torrent_path)
            except TorrentError:
                # The user moved or deleted the .torrent since adding it.
                # The info hash is enough to ask with, so don't fail here.
                meta = None
            if meta is not None and info_hash and meta.info_hash != info_hash:
                # Something else lives at that path now. The persisted hash
                # is the task's durable identity, so a replaced file must
                # not be able to redirect the row at a different torrent.
                meta = None
            if meta is not None:
                info_hash = meta.info_hash
                # Never the user's original file: it carries the announce
                # URLs, and a private-tracker announce URL carries their
                # passkey. The info-only document hashes identically.
                torrent_bytes = meta.info_only_document()
        cached = debrid.resolve_torrent(
            info_hash, self.settings, torrent_bytes=torrent_bytes,
            session=self._bound_session(),
        )
        return cached, meta

    def _on_torrent_probed(self, tid: int, probed, attempt: object) -> None:
        if not self._current_torrent_attempt(tid, attempt):
            return
        t = self.tasks.get(tid)
        if t is None or t.source_type != SOURCE_TORRENT:
            return
        cached, meta = probed
        if cached is None:
            # No enabled provider holds it. Cove downloads it itself rather
            # than handing the user off to another torrent client.
            self._start_local_torrent(tid, attempt)
            return
        files = cached.files
        if t.selected_files is not None:
            files = _selected_provider_files(meta, t.selected_files, cached)
            if files is None:
                # Cached, but Cove cannot prove which provider file is
                # which chosen file. Nothing has been created yet, so this
                # takes the same route as "no provider has it": the local
                # torrent, which honours the selection exactly. The user's
                # fallback preference still decides whether that happens.
                self._diag(
                    "queue", "torrent_selection_unmapped", "WARNING",
                    task_id=t.id, provider=cached.provider,
                    selected=len(t.selected_files),
                    provider_files=len(cached.files),
                )
                self._start_local_torrent(tid, attempt)
                return
        try:
            self._materialize_cached_torrent(t, cached, files)
        except TorrentError as exc:
            self._fail_task(tid, str(exc))

    def _materialize_cached_torrent(self, t: DownloadTask, cached, files) -> None:
        """Turn a cached provider torrent into ordinary HTTPS tasks.

        The source row becomes the torrent's first file and the remaining
        files are inserted next to it, all inside one transaction. That is
        what makes the step idempotent: either every row exists or none
        does, and a second probe of the same info hash finds the rows and
        drops the redundant source instead of expanding twice.

        `files` is which of the provider's files to create rows for: every
        one of them, or the subset an explicit selection resolved to. The
        subset is decided in full before this method is called, so a
        selection that cannot be mapped never reaches the transaction
        below and cannot leave half a torrent behind. Layout is still read
        off `cached`, so a file keeps the destination it would have had
        with its siblings selected.

        Only the provider's account-bound *locked* link is stored for
        AllDebrid/Real-Debrid. TorBox has no such link: its rows persist
        `debrid_item_id`/`debrid_file_id` instead, and `url` is set to a
        stable, non-secret `https://` reference built from those IDs --
        never a magnet, because `_launch`'s http(s) check is what routes a
        SOURCE_TORRENT_FILE row through debrid resolution at all; a magnet
        `url` would instead be handed to aria2 as a raw BitTorrent add.
        Either way the short-lived delivery URL is generated per launch
        and never reaches the database.
        """
        if t.launch_gid or t.id in self._unreconciled:
            self._fail_task(t.id, self._UNRECONCILED_TORRENT_ERROR)
            self.error.emit(self._UNRECONCILED_TORRENT_ERROR)
            return
        self._void_torrent_attempt(t.id)
        from .config import categorize

        link_for = _cached_file_link

        base = t.out_dir
        rows = []
        for f in files:
            parts = cached.destination_parts(f)
            dest_dir = os.path.join(base, *parts[:-1]) if len(parts) > 1 else base
            # The components are already validated, so this is a second
            # gate rather than the only one — but the only one that knows
            # the actual destination.
            if not _within(base, dest_dir):
                raise TorrentError(
                    "This torrent contains a file path Cove will not write to."
                )
            rows.append((dest_dir, parts[-1], f))

        now = time.time()
        first_dir, first_name, first_file = rows[0]
        new_rows: list[tuple] = []
        with db.connect() as conn:
            # Terminal rows are excluded on purpose, matching _live_torrent:
            # idempotence has to stop a duplicate expansion that is still in
            # flight, not turn finished history into a permanent block on
            # re-downloading the same torrent.
            existing = conn.execute(
                "SELECT id FROM downloads WHERE source_type=? AND info_hash=? "
                "AND status NOT IN ('completed','removed') LIMIT 1",
                (SOURCE_TORRENT_FILE, cached.info_hash),
            ).fetchone()
            if existing is not None:
                # Already expanded by an earlier run. Drop the redundant
                # source row rather than leave a permanently stuck task.
                conn.execute("DELETE FROM downloads WHERE id=?", (t.id,))
            else:
                conn.execute(
                    """
                    UPDATE downloads
                    SET url=?, filename=?, out_dir=?, total_bytes=?,
                        completed_bytes=0, status='queued', error=NULL,
                        gid=NULL, finished_at=NULL, category=?,
                        source_type=?, info_hash=?, torrent_name=?,
                        torrent_path='', debrid_route=?,
                        debrid_item_id=?, debrid_file_id=?
                    WHERE id=?
                    """,
                    (
                        link_for(first_file), first_name, first_dir,
                        first_file.size, categorize(first_name),
                        SOURCE_TORRENT_FILE, cached.info_hash, cached.name,
                        cached.provider, first_file.item_id, first_file.file_id,
                        t.id,
                    ),
                )
                for dest_dir, name, f in rows[1:]:
                    cur = conn.execute(
                        """
                        INSERT INTO downloads
                            (url, out_dir, connections, speed_limit_kbps,
                             status, created_at, category, backend, filename,
                             total_bytes, source_type, info_hash,
                             torrent_name, debrid_route,
                             debrid_item_id, debrid_file_id)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            link_for(f), dest_dir, t.connections,
                            t.speed_limit_kbps, "queued", now,
                            categorize(name), "aria2", name, f.size,
                            SOURCE_TORRENT_FILE, cached.info_hash,
                            cached.name, cached.provider,
                            f.item_id, f.file_id,
                        ),
                    )
                    new_rows.append((cur.lastrowid, dest_dir, name, f))

        self._consent_granted.discard(t.id)
        if existing is not None:
            self.tasks.pop(t.id, None)
            self.task_removed.emit(t.id)
            self._maybe_start_next()
            return

        t.url = link_for(first_file)
        t.filename = first_name
        t.out_dir = first_dir
        t.total_bytes = first_file.size
        t.completed_bytes = 0
        t.status = "queued"
        t.error = None
        t.gid = None
        t.finished_at = None
        t.source_type = SOURCE_TORRENT_FILE
        t.info_hash = cached.info_hash
        t.torrent_name = cached.name
        t.torrent_path = ""
        t.debrid_route = cached.provider
        t.clear_debrid()
        t.debrid_item_id = first_file.item_id
        t.debrid_file_id = first_file.file_id
        self.task_changed.emit(t.id)

        for tid, dest_dir, name, f in new_rows:
            nt = DownloadTask(
                id=tid,
                url=link_for(f),
                out_dir=dest_dir,
                connections=t.connections,
                speed_limit_kbps=t.speed_limit_kbps,
                filename=name,
                total_bytes=f.size,
                created_at=now,
                source_type=SOURCE_TORRENT_FILE,
                info_hash=cached.info_hash,
                torrent_name=cached.name,
                debrid_route=cached.provider,
                debrid_item_id=f.item_id,
                debrid_file_id=f.file_id,
            )
            self.tasks[tid] = nt
            self.task_added.emit(tid)
        self._maybe_start_next()

    # ---- local BitTorrent ---------------------------------------------
    #
    # Reached only when no enabled provider has the torrent cached. Three
    # gates stand in front of the first byte of peer traffic — the user's
    # fallback preference, the proxy honesty check, and the one-time IP
    # disclosure — and a fourth (aria2's own BitTorrent support) in front
    # of the RPC call itself.

    def _proxy_configured(self) -> bool:
        return (
            getattr(self.settings, "proxy_type", "none") != "none"
            and bool(getattr(self.settings, "proxy_host", ""))
        )

    def _local_fallback_allowed(self) -> bool:
        from .config import TORRENT_FALLBACK_AUTOMATIC

        mode = getattr(self.settings, "torrent_fallback_mode", TORRENT_FALLBACK_AUTOMATIC)
        return mode == TORRENT_FALLBACK_AUTOMATIC

    def local_p2p_policy(self, *, consent_granted=False, require_enabled=True):
        """The current policy for any local swarm contact, in precedence order."""
        if require_enabled and not self._torrent_enabled():
            return P2P_BLOCK_TORRENT_DISABLED
        if not self._local_fallback_allowed():
            return P2P_BLOCK_FALLBACK_POLICY
        if self._proxy_configured() and not getattr(
            self.settings, "torrent_allow_with_proxy", False,
        ):
            return P2P_BLOCK_PROXY_POLICY
        if getattr(self.settings, "torrent_ip_disclosure_shown", False) or consent_granted is True:
            return P2P_ALLOW
        return P2P_NEEDS_CONSENT

    @staticmethod
    def magnet_p2p_policy_message(policy):
        return {
            P2P_BLOCK_TORRENT_DISABLED: TORRENT_SUPPORT_DISABLED,
            P2P_BLOCK_FALLBACK_POLICY: MAGNET_P2P_FALLBACK_BLOCKED,
            P2P_BLOCK_PROXY_POLICY: MAGNET_P2P_PROXY_BLOCKED,
            P2P_NEEDS_CONSENT: MAGNET_P2P_CONSENT_REQUIRED,
        }[policy]

    def _start_local_torrent(self, tid: int, attempt: object) -> None:
        if not self._current_torrent_attempt(tid, attempt):
            return
        t = self.tasks.get(tid)
        if t is None or t.source_type != SOURCE_TORRENT:
            return
        policy = self.local_p2p_policy(
            consent_granted=tid in self._consent_granted, require_enabled=False,
        )
        if policy == P2P_BLOCK_FALLBACK_POLICY:
            # "Cancel the download" in Settings. The task stays visible as a
            # failure with a reason rather than vanishing, and the notice
            # below is skipped entirely: the user already answered it.
            self._fail_task(tid, TORRENT_CANCELLED_UNCACHED)
            return
        if policy == P2P_BLOCK_PROXY_POLICY:
            # aria2's --all-proxy covers HTTP(S) trackers and web seeds; it
            # says nothing about peer connections, DHT or UDP announces. A
            # user who set a proxy did not agree to leak around it.
            self._fail_task(tid, TORRENT_PROXY_BLOCKED)
            return
        if policy == P2P_NEEDS_CONSENT:
            # Park the task and ask the window. Nothing has been sent to
            # aria2 yet, so declining costs the swarm nothing.
            self._awaiting_consent.add(tid)
            self.torrent_consent_needed.emit(tid)
            return
        self._verify_bittorrent_then_add(tid, attempt)

    def torrent_consent(self, tid: int, accepted: bool, remember: bool = False) -> None:
        """The user's answer to the uncached-torrent notice.

        Called from the GUI thread by the window that showed the modal.
        Consent is persisted *before* anything reaches aria2, and only when
        the user both proceeded and asked not to be shown the notice again:
        cancelling or dismissing the dialog must never record consent.
        """
        if tid not in self._awaiting_consent:
            return
        attempt = self._torrent_attempt.get(tid)
        if not self._current_torrent_attempt(tid, attempt):
            return
        self._awaiting_consent.discard(tid)
        if not accepted:
            self._fail_task(tid, TORRENT_CONSENT_DECLINED)
            return
        self._consent_granted.add(tid)
        if remember:
            self.settings.torrent_ip_disclosure_shown = True
            self.settings.save()
        self._start_local_torrent(tid, attempt)

    def torrent_consent_reevaluate(self, tid: int) -> None:
        """Re-run the local-torrent checks after the user visited Settings.

        The task stayed parked while Settings was open — nothing reached
        aria2 — so the freshly saved settings decide its fate: the notice
        may reappear, or "Cancel the download" may now fail it outright.
        """
        if tid not in self._awaiting_consent:
            return
        attempt = self._torrent_attempt.get(tid)
        if not self._current_torrent_attempt(tid, attempt):
            return
        self._awaiting_consent.discard(tid)
        self._start_local_torrent(tid, attempt)

    def _verify_bittorrent_then_add(self, tid: int, attempt: object) -> None:
        if not self._current_torrent_attempt(tid, attempt):
            return
        if self._bt_capable is True:
            self._add_local_torrent(tid, attempt)
            return
        if self._bt_capable is False:
            self._fail_task(tid, TORRENT_NO_BITTORRENT)
            return
        self._spawn(
            self._bittorrent_capable,
            on_done=lambda ok, tid=tid: self._on_bittorrent_capability(tid, ok, attempt),
            # A capability check that cannot complete is not permission to
            # start a torrent anyway.
            on_fail=lambda _msg, tid=tid: self._fail_torrent_attempt(tid, attempt, TORRENT_NO_BITTORRENT),
        )

    def _bittorrent_capable(self) -> bool:
        """Runs on a QThreadPool worker; never call it from the GUI thread."""
        return bittorrent_enabled(self.rpc.get_version())

    def _on_bittorrent_capability(self, tid: int, ok: bool, attempt: object) -> None:
        if not self._current_torrent_attempt(tid, attempt):
            return
        self._bt_capable = bool(ok)
        if ok:
            self._start_local_torrent(tid, attempt)
        else:
            self._fail_task(tid, TORRENT_NO_BITTORRENT)

    def _begin_aria2_launch(self, t: DownloadTask) -> dict:
        """Reserve ownership on the GUI thread before an add can be admitted."""
        gid = t.launch_gid
        if not gid:
            gid = generate_gid()
            while gid in self._seen_gids:
                gid = generate_gid()
        t.launch_gid = gid
        self._seen_gids.add(gid)
        pending = {"gid": gid, "unreconciled": t.id in self._unreconciled}
        self._unreconciled.discard(t.id)
        self._pending_launch[t.id] = pending
        self._persist(t)
        return pending

    def _add_in_flight(self, tid: int) -> bool:
        return bool(self._pending_launch.get(tid, {}).get("gid"))

    def _take_aria2_launch(self, tid: int, launch: dict) -> dict | None:
        """Consume one terminal callback, rejecting duplicates/old generations."""
        pending = self._pending_launch.get(tid)
        if pending is not launch:
            return None
        return self._pending_launch.pop(tid)

    def _on_aria2_add_failed(self, tid: int, launch: dict, msg: str) -> None:
        pending = self._take_aria2_launch(tid, launch)
        t = self.tasks.get(tid)
        if pending is None or t is None:
            return
        if t.source_type == SOURCE_GOFILE_BROWSER:
            from .gofile_relay import FRESH_AUTHORIZATION, TRANSFER_FAILED
            msg = FRESH_AUTHORIZATION if msg == FRESH_AUTHORIZATION else TRANSFER_FAILED
        was_paused = t.status == "paused"
        t.status = "error"
        t.error = msg
        t.finished_at = time.time()
        entry = self._removing.get(tid)
        if entry is not None:
            entry["add_error"] = msg
            entry["pause"] = bool(pending.get("pause") or was_paused)
            self._persist(t)
            self.task_changed.emit(tid)
            self._start_removal(tid)
            return
        # Keep launch_gid: a lost reply can leave the identity live in aria2.
        if pending.get("unreconciled"):
            self._unreconciled.add(tid)
        self._persist(t)
        self.task_changed.emit(tid)
        self._maybe_start_next()

    def _add_local_torrent(self, tid: int, attempt: object) -> None:
        if not self._current_torrent_attempt(tid, attempt):
            return
        t = self.tasks.get(tid)
        if (
            t is None or t.source_type != SOURCE_TORRENT or tid in self._removing
            or self._add_in_flight(tid)
        ):
            return
        # The disclosure and the capability check both take time, and the
        # user may have stopped the queue (or the scheduler window may have
        # closed, or they may have paused this task) while they ran. This
        # RPC is where peer and tracker exposure begins, so it stays behind
        # the same lifecycle gates as any other download: defer, and let
        # start_queue / the scheduler / resume relaunch it.
        queue_held = not self._running or not self._scheduler_allows
        if queue_held or t.status == "paused":
            # No add is dispatched. Retire this pre-add attempt so resume
            # can start a new one after the queue or task is released.
            self._void_torrent_attempt(tid)
            t.status = "paused"
            if queue_held:
                # Queue-driven, not user-driven, so start_queue and the
                # scheduler resume it the way they resume anything else.
                self._auto_paused.add(tid)
            self._persist(t)
            self.task_changed.emit(tid)
            return
        t.status = "active"
        t.error = None
        if not t.filename and t.torrent_name:
            # One row stands for the whole torrent, so the row is named
            # after the torrent rather than after a file inside it.
            t.filename = t.torrent_name
        self._void_torrent_attempt(tid)
        launch = self._begin_aria2_launch(t)
        if t.torrent_path:
            t.phase = ""
            self._spawn(
                self._add_managed_torrent,
                t,
                on_done=lambda gid, tid=tid: self._on_local_torrent_gid(tid, gid, launch),
                on_fail=lambda msg, tid=tid: self._on_aria2_add_failed(tid, launch, msg),
            )
            return
        # A magnet has no metadata yet: aria2 fetches it as its own download
        # and reports the real torrent through followedBy.
        t.phase = PHASE_METADATA
        self._persist(t)
        self.task_changed.emit(tid)
        self._spawn(
            self._add_local_magnet,
            t,
            on_done=lambda gid, tid=tid: self._on_local_torrent_gid(tid, gid, launch),
            on_fail=lambda msg, tid=tid: self._on_aria2_add_failed(tid, launch, msg),
        )

    def _require_local_payload_policy(self, t: DownloadTask) -> None:
        """Recheck on the worker immediately before the peer-capable RPC."""
        policy = self.local_p2p_policy(
            consent_granted=t.id in self._consent_granted, require_enabled=False,
        )
        if policy != P2P_ALLOW:
            raise TorrentError({
                P2P_BLOCK_FALLBACK_POLICY: TORRENT_CANCELLED_UNCACHED,
                P2P_BLOCK_PROXY_POLICY: TORRENT_PROXY_BLOCKED,
                P2P_NEEDS_CONSENT: TORRENT_CONSENT_DECLINED,
            }[policy])

    def _add_local_magnet(self, t: DownloadTask) -> str:
        """Hand the magnet to aria2, keeping its failures unquotable.

        Runs on a QThreadPool worker. aria2's error text for a bad magnet
        tends to include the magnet, so it is replaced with a fixed sentence
        before it can reach a task row.
        """
        if t.selected_files is not None:
            # There is no manifest to select against on this route, and
            # adding the magnet anyway would download every file - the
            # opposite of what the selection asked for. prepare_url already
            # refuses this combination; this is the launch-side backstop.
            raise TorrentError(TORRENT_SELECTION_UNSUPPORTED)
        try:
            self._require_local_payload_policy(t)
            return self.rpc.add_magnet(
                t.url, t.out_dir, t.speed_limit_kbps, gid=t.launch_gid or None
            )
        except Aria2Error:
            raise TorrentError(TORRENT_ARIA2_FAILED) from None

    def _add_managed_torrent(self, t: DownloadTask) -> str:
        """Re-read Cove's own `.torrent` copy and hand it to aria2.

        Runs on a QThreadPool worker. The stored copy is re-hashed every
        time: a replaced or corrupted file must fail the task, never start
        a different torrent.
        """
        # A TorrentError from the read is one of Cove's own fixed sentences
        # and is the more useful diagnosis, so it is left alone; only
        # aria2's message is replaced.
        data = torrent.read_managed_torrent(t.torrent_path, t.info_hash)
        # The one place Cove's 0-based selection becomes aria2's 1-based
        # select-file. No selection stays None, so the whole-torrent add is
        # byte for byte the call it was before selection existed.
        select_file = torrent.aria2_select_file(t.selected_files)
        try:
            self._require_local_payload_policy(t)
            return self.rpc.add_torrent(
                data, t.out_dir, t.speed_limit_kbps, select_file=select_file,
                gid=t.launch_gid or None,
            )
        except Aria2Error:
            raise TorrentError(TORRENT_ARIA2_FAILED) from None

    def _on_local_torrent_gid(self, tid: int, gid: str, launch: dict) -> None:
        # Record the gid before anything else so the external-download poll
        # can never adopt Cove's own torrent as a stranger's.
        if not isinstance(gid, str) or not gid:
            self._on_aria2_add_failed(tid, launch, "aria2 returned no download identity")
            return
        pending = self._take_aria2_launch(tid, launch)
        t = self.tasks.get(tid)
        if pending is None or t is None:
            return
        self._seen_gids.add(gid)
        self._unreconciled.discard(tid)
        t.gid = gid
        t.launch_gid = ""  # Confirmed ownership has moved to the returned gid.
        entry = self._removing.get(tid)
        if entry is not None:
            entry["gid"] = gid
            entry["pause"] = bool(pending.get("pause") or t.status == "paused")
            self._persist(t)
            self.task_changed.emit(tid)
            self._start_removal(tid)
            return
        if (
            pending.get("pause")
            or t.status == "paused"
            or not self._running
            or not self._scheduler_allows
        ):
            # Paused, or the queue stopped, while the add was in flight.
            t.status = "paused"
            self._spawn(self.rpc.pause, gid, on_fail=lambda *_: None)
        else:
            # Covers a pause-then-resume during the add: resume left the
            # task "queued", which _maybe_start_next skips once a gid
            # exists and _poll_active ignores entirely. The gid callback is
            # where Cove reconciles with aria2, so put it back in a
            # pollable state.
            t.status = "active"
            t.error = None
        self._persist(t)
        self.task_changed.emit(tid)

    def _on_torrent_metadata(self, t: DownloadTask, status: dict) -> bool:
        """Follow a magnet's metadata gid onto the real torrent gid.

        Returns True when this status was the metadata transition and the
        caller must not treat it as ordinary progress — in particular, the
        metadata download completing is not the task completing.
        """
        followed = status.get("followedBy")
        children = [
            g for g in followed if isinstance(g, str) and g
        ] if isinstance(followed, list) else []
        if children:
            child = children[0]
            self._seen_gids.add(child)
            t.gid = child
            t.phase = ""
            t.error = None
            t.finished_at = None
            t.completed_bytes = 0
            # The metadata gid's length, rate and sample time describe the
            # torrent file, not the payload. Left in place they are the
            # progress bar's denominator and extrapolation anchor until the
            # payload's first status lands - a percentage computed from a
            # thirty-kilobyte transfer that has nothing to do with this one.
            t.total_bytes = 0
            t.download_speed = 0
            t.last_status_at = 0.0
            # The child gid is the actual transfer, and aria2 starts it
            # running. A pause taken during the metadata fetch — by the
            # user, by stop_queue or by the scheduler — has to be re-applied
            # here, or the swarm would resume behind the user's back.
            queue_held = not self._running or not self._scheduler_allows
            if t.status == "paused" or queue_held:
                t.status = "paused"
                if queue_held:
                    self._auto_paused.add(t.id)
                self._spawn(self.rpc.pause, child, on_fail=lambda *_: None)
            else:
                t.status = "active"
            self._persist(t)
            self.task_changed.emit(t.id)
            return True
        if t.phase == PHASE_METADATA and status.get("status") in ("complete", "error"):
            # aria2 finished with the metadata download but named no
            # torrent to follow. There is nothing to download.
            self._fail_task(t.id, TORRENT_METADATA_FAILED)
            return True
        return False

    def _apply_torrent_status(self, t: DownloadTask, status: dict) -> None:
        """Torrent-shaped fields of a status poll: name and info hash."""
        info_hash = status.get("infoHash")
        if isinstance(info_hash, str) and info_hash:
            try:
                t.info_hash = torrent.normalize_info_hash(info_hash)
            except TorrentError:
                pass
        bt = status.get("bittorrent") if isinstance(status.get("bittorrent"), dict) else {}
        info = bt.get("info") if isinstance(bt.get("info"), dict) else {}
        safe = _safe_torrent_name(info.get("name"))
        if safe:
            t.torrent_name = safe
            t.filename = safe

    def _fail_task(self, tid: int, msg: str) -> None:
        t = self.tasks.get(tid)
        if not t:
            return
        if t.backend == "yt-dlp" and t.source_type == SOURCE_VIDEO:
            # A refused resume ends the attempt. Retry retires its old work.
            self._extractor_paused_work.discard(tid)
        if t.phase == PHASE_PREPARING:
            t.phase = ""
        # Retire pre-add work, but never lose a dispatched add's ownership.
        self._void_torrent_attempt(tid)
        if not self._add_in_flight(tid):
            self._pending_launch.pop(tid, None)
        t.status = "error"
        t.error = msg
        t.finished_at = time.time()
        self._persist(t)
        self.task_changed.emit(tid)
        self._maybe_start_next()

    def _cleanup_engine_work(
        self, work: WorkDirectory | None, task_id: int | None = None, *, video: bool = False,
        busy_retries: tuple[int, ...] = (),
    ) -> None:
        if work is None:
            return
        try:
            cleanup_work_directory(work)
        except (OSError, OutputPathError) as exc:
            if busy_retries and _video_error_facts(exc).get("winerror") in _BUSY_WINERRORS:
                if work not in self._busy_cleanups:
                    self._busy_cleanups.append(work)
                QTimer.singleShot(busy_retries[0], lambda: self._cleanup_engine_work(
                    work, task_id, video=video, busy_retries=busy_retries[1:]))
                return
            self._busy_cleanups[:] = [item for item in self._busy_cleanups if item != work]
            if video:
                self._diag("extractor.publish", "work_cleanup", "WARNING",
                           task_id=task_id, result="failure", **_video_error_facts(exc))
                self.error.emit("Could not clean private output directory.")
                return
            self._diag("extractor.publish", "work_cleanup", "WARNING",
                       task_id=task_id, result="failure", exc=exc)
            self.error.emit(f"Could not clean private output directory: {exc}")
        else:
            self._busy_cleanups[:] = [item for item in self._busy_cleanups if item != work]
            self._diag("extractor.publish", "work_cleanup", "INFO",
                       task_id=task_id, result="success")

    def _group_settled(self, proc, group, on_settled) -> None:
        """Call on_settled(confirmed) once the run's process group is settled.

        One settlement per group, shared by every waiter (stop, cancel, natural
        exit). Confirmed only when the launcher exited AND the group was then
        seen empty. A deadline or an undecidable group settles as unconfirmed,
        which finishes the queue operation but keeps the ownership record: only
        a confirmation (here) or the launcher's own exit finding the group empty
        (launcher_ended) releases it. Only the group is polled, never a Qt object.
        """
        if group.verdict is not None:
            on_settled(group.verdict)
            return
        group.waiters.append(on_settled)
        if group.polling:
            return
        group.polling = True
        deadline = time.monotonic() + _EXTRACTOR_STOP_SECONDS

        def finish(confirmed: bool) -> None:
            group.verdict = confirmed
            group.polling = False
            if confirmed:
                self._extractor_groups.pop(proc, None)
            waiters, group.waiters = group.waiters, []
            for waiter in waiters:
                waiter(group.verdict)

        def poll() -> None:
            state = group.probe()
            if state is True:
                finish(True)
            elif state is None or time.monotonic() >= deadline:
                finish(False)
            else:
                QTimer.singleShot(25, poll)

        poll()

    def _stop_engine_process(
        self,
        proc: QProcess | tuple[QProcess | None, ...] | None,
        work: WorkDirectory | None,
        on_stopped=None,
        *,
        video: bool = False,
        extractor_tree: bool = False,
        keep_work: bool = False,
    ) -> None:
        """Stop engine processes, then clean `work` once nothing can still be writing to it.

        extractor_tree marks yt-dlp launchers. On Windows their whole process tree is ended: the
        launcher starts a second yt-dlp, which starts FFmpeg, and ending only the launcher leaves
        both writing. In that mode on_stopped receives whether the tree is confirmed gone.
        keep_work leaves a confirmed-stopped directory alone (Pause). `work` is the directory the
        run owns either way; an unconfirmed stop never cleans it.
        """
        completed = False
        tree_confirmed = True
        windows_tree = extractor_tree and sys.platform == "win32"
        recorded: list[QProcess] = []
        processes = proc if isinstance(proc, tuple) else (proc,)
        remaining: list[QProcess] = []
        for candidate in processes:
            if candidate is not None and all(candidate is not item for item in remaining):
                remaining.append(candidate)

        def _complete(*_args) -> None:
            nonlocal completed
            if completed:
                return
            completed = True
            if not remaining:
                # Settled in full: nothing is left for quit to account for. A stop given up on keeps
                # its record (and its directory out of reuse) until quit.
                for engine in recorded:
                    self._extractor_stopping.pop(engine, None)
            if not tree_confirmed:
                # A writer may still own this directory: never clean it.
                self._diag("extractor", "stop_unconfirmed", "WARNING", work_kept=work is not None)
            elif keep_work:
                pass
            elif video:
                self._cleanup_engine_work(work, video=True, **_stop_cleanup_options(extractor_tree))
            else:
                self._cleanup_engine_work(work, **_stop_cleanup_options(extractor_tree))
            if extractor_tree:
                on_stopped(tree_confirmed)
            elif on_stopped is not None:
                on_stopped()

        if not remaining:
            _complete()
            return

        def _process_stopped(candidate: QProcess) -> None:
            for index, item in enumerate(remaining):
                if item is candidate:
                    remaining.pop(index)
                    break
            if not remaining:
                _complete()

        def _stop_windows_extractor(engine):
            nonlocal tree_confirmed
            tree_confirmed = False
            # The stop record is what quit reads while this stop is unsettled, so it exists before
            # anything can go wrong. Its verdict stays False when no tree stop could be dispatched,
            # and holds the helper's result once it has settled (Qt reports a finished process once).
            record = {"helper": None, "work": work, "verdict": False}
            self._extractor_stopping[engine] = record
            recorded.append(engine)
            argv = _windows_taskkill_argv(engine.processId())
            if argv is None:
                engine.kill()
                return
            # Either process can exit first. Keep the helper in the stop
            # until its outcome is known, even if the launcher is gone.
            helper = QProcess(self)
            remaining.append(helper)
            record["helper"], record["verdict"] = helper, None

            def settled(code, *_args):
                nonlocal tree_confirmed
                if helper not in remaining:
                    return
                tree_confirmed = code == 0
                record["verdict"] = tree_confirmed
                helper.deleteLater()
                if not tree_confirmed and engine in remaining:
                    engine.kill()
                _process_stopped(helper)

            helper.finished.connect(settled)
            helper.errorOccurred.connect(lambda err: settled(1) if err == QProcess.FailedToStart else None)
            helper.start(argv[0], argv[1:])

        group_stops: list[QProcess] = []

        def _stop_group(engine, group) -> None:
            # Linux: the run leads a process group of its own. The group, not
            # the launcher, must be gone before anything may reuse or clean
            # its directory, and every waiter shares one verdict.
            nonlocal tree_confirmed
            group_stops.append(engine)
            group.note_state(engine)
            if not group.kill(engine):
                tree_confirmed = False

            def settle(confirmed: bool) -> None:
                nonlocal tree_confirmed
                if engine not in remaining:
                    return
                if not confirmed:
                    tree_confirmed = False
                _process_stopped(engine)

            self._group_settled(engine, group, settle)

        for candidate in tuple(remaining):
            group = self._extractor_groups.get(candidate)
            if group is not None:
                _stop_group(candidate, group)
                continue
            candidate.finished.connect(
                lambda *_args, stopped=candidate: _process_stopped(stopped)
            )
            if candidate.state() == QProcess.NotRunning:
                _process_stopped(candidate)
            elif windows_tree:
                _stop_windows_extractor(candidate)
            else:
                candidate.terminate()

        def _collect_late_results() -> None:
            # A busy GUI thread delays Qt's delivery of results that already exist; asking settles them.
            if windows_tree:
                for candidate in tuple(remaining):
                    try:
                        candidate.waitForFinished(0)
                    except RuntimeError:
                        pass

        def _force_kill() -> None:
            _collect_late_results()  # a process that has already finished is not killed
            for candidate in tuple(remaining):
                if any(candidate is stop for stop in group_stops):
                    continue  # the group settlement alone completes (and bounds) its stop
                try:
                    if candidate.state() != QProcess.NotRunning:
                        candidate.kill()
                    else:
                        _process_stopped(candidate)
                except RuntimeError:
                    _process_stopped(candidate)

        def _give_up() -> None:
            nonlocal tree_confirmed
            _collect_late_results()
            if not completed:
                # The tree is not known to be gone or its launcher is not reaped, so the directory
                # stays out of reuse and cleanup; the stop record keeps it for quit.
                tree_confirmed = False
                _complete()

        QTimer.singleShot(5000, _force_kill)
        if windows_tree:
            QTimer.singleShot(5000 + _EXTRACTOR_STOP_GRACE_MS, _give_up)

    def _retire_hls_run(self, tid: int) -> None:
        proc = self._hls_procs.pop(tid, None)
        self._hls_duration.pop(tid, None)
        self._hls_stderr.pop(tid, None)
        self._hls_line_buffer.pop(tid, None)
        work = self._hls_work.pop(tid, None)
        self._stop_engine_process(proc, work)

    def _retire_extractor_run(self, tid: int) -> None:
        self._extractor_paused_work.discard(tid)
        proc = self._extractor_procs.pop(tid, None)
        pending_proc = self._extractor_pause_pending.get(tid)
        self._extractor_output.pop(tid, None)
        self._extractor_final_path.pop(tid, None)
        self._extractor_line_buffer.pop(tid, None)
        work = self._extractor_work.pop(tid, None)

        def _retired(*_confirmed) -> None:
            if self._extractor_pause_pending.get(tid) is pending_proc:
                self._extractor_pause_pending.pop(tid, None)
            self._maybe_start_next()

        task = self.tasks.get(tid)
        if task is not None and (proc is not None or pending_proc is not None):
            task.phase = ""
            task.download_speed = 0
        if pending_proc is not None and proc is None:
            # The pending stop already owns the process. Detaching its work
            # above asks that same callback to clean it instead of preserving it.
            return
        self._stop_engine_process((proc, pending_proc), work, _retired,
                                  video=task is not None and task.source_type == SOURCE_VIDEO,
                                  extractor_tree=sys.platform == "win32")

    @Slot()
    def stop_extractors_for_shutdown(self) -> None:
        """Quit: no extractor run may keep writing once Cove has gone.

        Covers every run still owned: starting, running, pausing or being
        cancelled. Handlers are detached first, because a callback into a
        torn-down queue would touch deleted Qt objects.
        """
        self._extractor_shutdown = True
        deadline = time.monotonic() + _EXTRACTOR_SHUTDOWN_SECONDS
        unconfirmed = 0
        for proc, group in list(self._extractor_groups.items()):
            group.waiters.clear()  # nothing may act on a settlement once quit has begun
            try:
                for notify in (proc.readyReadStandardOutput, proc.finished, proc.errorOccurred):
                    try:
                        notify.disconnect()
                    except (RuntimeError, TypeError):
                        pass
            except RuntimeError:
                pass  # the Qt object is already gone
            group.note_state(proc)
            if not group.exited:  # still unreaped, so its identity is still ours to signal
                group.kill(proc)
                try:
                    proc.waitForFinished(max(1, int((deadline - time.monotonic()) * 1000)))
                except RuntimeError:
                    pass
                group.note_state(proc)
            while group.probe() is False and time.monotonic() < deadline:
                time.sleep(0.01)
            if group.probe() is not True:
                unconfirmed += 1
        self._extractor_groups.clear()
        if sys.platform == "win32":
            unconfirmed += self._stop_windows_extractors_for_shutdown(deadline)
        if unconfirmed:
            self._diag("extractor", "shutdown_unconfirmed", "WARNING", runs=unconfirmed)

    def _stop_windows_extractors_for_shutdown(self, deadline: float) -> int:
        """Windows quit: settle every extractor tree Cove still owns, then clean what cannot outlive it.

        Runs while Cove is leaving, when Qt no longer delivers signals, so it starts its own
        taskkill processes and waits for them directly. Every stop is settled before any directory
        is touched. Only a taskkill that reported success, or an in-flight stop that did, confirms
        a tree gone; a directory whose tree is not confirmed gone is kept. Confirmed directories are
        then cleaned within what is left of the allowance (a paused run's included: nothing can reuse
        it after Cove exits, since Resume after a restart starts a new run in a new directory), and
        cleanup verifies each is still the directory Cove created. Returns how many launchers could
        not be confirmed gone.
        """
        # Active runs, plus runs whose stop Cancel, Remove or Pause already started. A stop record
        # holds the helper, its verdict and the directory whatever became of the queue's own state.
        owned = {proc: {"work": self._extractor_work.get(tid)} for tid, proc in self._extractor_procs.items()}
        for proc, record in self._extractor_stopping.items():
            owned.setdefault(proc, {}).update(record)
        self._extractor_stopping.clear()
        # Runs paused earlier: their tree was confirmed gone when they paused and no launcher is left.
        paused = [self._extractor_work[tid] for tid in self._extractor_paused_work
                  if tid in self._extractor_work and tid not in self._extractor_procs
                  and tid not in self._extractor_pause_pending]

        def detach(*signals) -> None:
            for signal in signals:
                try:
                    signal.disconnect()
                except (RuntimeError, TypeError):
                    pass

        launches = []
        for proc, item in owned.items():
            running, argv = False, None
            try:
                # A callback into a torn-down queue would touch deleted Qt objects.
                detach(proc.readyReadStandardOutput, proc.finished, proc.errorOccurred)
                helper = item.get("helper")
                if helper is not None:
                    detach(helper.finished, helper.errorOccurred)
                running = proc.state() != QProcess.NotRunning
                argv = _windows_taskkill_argv(proc.processId()) if running else None
            except RuntimeError:
                pass  # the Qt object is already gone
            killer = None
            if argv is not None and time.monotonic() < deadline:
                try:
                    killer = subprocess.Popen(
                        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except OSError:
                    killer = None
            launches.append((proc, item, running, killer))

        unconfirmed, cleanable = 0, []
        for proc, item, running, killer in launches:
            code, helper, verdict = None, item.get("helper"), item.get("verdict")
            if killer is not None:
                try:
                    code = killer.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass  # left to finish on its own; nothing is confirmed
            # The stop already underway may have ended the tree before our own taskkill ran.
            gone = code == 0 or verdict is True
            if not gone and verdict is None and helper is not None:
                try:
                    gone = (helper.waitForFinished(max(0, int((deadline - time.monotonic()) * 1000)))
                            and helper.exitStatus() == QProcess.NormalExit and helper.exitCode() == 0)
                except RuntimeError:
                    pass
            if not gone and (running or "verdict" in item):
                unconfirmed += 1
            if running and not gone:
                try:
                    proc.kill()
                except RuntimeError:
                    pass
            if gone and item["work"] is not None:
                cleanable.append(item["work"])
        # Directories whose stop had confirmed the tree gone and were waiting out busy files.
        cleanable += [work for work in paused + self._busy_cleanups if work not in cleanable]
        self._busy_cleanups.clear()
        for work in cleanable:
            self._clean_work_at_shutdown(work, deadline)
        return unconfirmed

    def _clean_work_at_shutdown(self, work: WorkDirectory, deadline: float) -> None:
        """Remove a directory whose writers are confirmed gone, waiting out busy files within the allowance."""
        while True:
            if time.monotonic() >= deadline:  # leaving matters more than tidying: keep it, say so
                self._diag("extractor.publish", "work_cleanup", "WARNING", result="retained", at="shutdown")
                return
            try:
                cleanup_work_directory(work)
            except (OSError, OutputPathError) as exc:
                facts = _video_error_facts(exc)
                busy = facts.get("winerror") in _BUSY_WINERRORS
                if busy and time.monotonic() + 0.05 < deadline:
                    time.sleep(0.05)
                    continue
                self._diag("extractor.publish", "work_cleanup", "WARNING",
                           result="retained" if busy else "failure", at="shutdown", **facts)
            else:
                self._diag("extractor.publish", "work_cleanup", "INFO", result="success", at="shutdown")
            return

    def pause(self, tid: int) -> None:
        t = self.tasks.get(tid)
        if not t or t.status not in {"active", "queued"} or tid in self._extractor_pause_pending:
            return
        if t.status == "queued" and tid in self._extractor_paused_work:
            # A queued resume has not acquired a new writer yet.
            self._mark_paused(tid)
            return
        proc = None
        work = None
        if tid in self._hls_procs or tid in self._hls_work:
            proc = self._hls_procs.pop(tid, None)
            self._hls_duration.pop(tid, None)
            self._hls_stderr.pop(tid, None)
            self._hls_line_buffer.pop(tid, None)
            work = self._hls_work.pop(tid, None)
        elif tid in self._extractor_procs or tid in self._extractor_work:
            t.phase = ""
            t.download_speed = 0
            proc = self._extractor_procs.pop(tid, None)
            self._extractor_output.pop(tid, None)
            self._extractor_final_path.pop(tid, None)
            self._extractor_line_buffer.pop(tid, None)
            work = self._extractor_work.get(tid)
            if proc is not None and work is not None:
                self._extractor_pause_pending[tid] = proc
                t.phase = PHASE_PAUSING
                self.task_changed.emit(tid)

                def _paused_after_stop(tree_confirmed):
                    if self._extractor_pause_pending.get(tid) is not proc:
                        return
                    self._extractor_pause_pending.pop(tid, None)
                    if self.tasks.get(tid) is not t or self._extractor_work.get(tid) is not work:
                        if tree_confirmed:
                            if t.source_type == SOURCE_VIDEO:
                                self._cleanup_engine_work(work, video=True, **_stop_cleanup_options(True))
                            else:
                                self._cleanup_engine_work(work, **_stop_cleanup_options(True))
                        if not self._publication_shutdown:
                            self._maybe_start_next()
                        return
                    t.phase = ""
                    if tree_confirmed and t.audio_choice:
                        # The engine continues a partial file purely by its name, and by the
                        # time this resumes the site may offer another source. Nothing can
                        # show that the bytes still belong together, so audio starts again.
                        self._extractor_work.pop(tid, None)
                        self._cleanup_engine_work(work, video=True, **_stop_cleanup_options(True))
                    elif tree_confirmed:
                        self._extractor_paused_work.add(tid)
                    else:
                        # The launcher alone exited. A surviving worker may
                        # still own this directory, so never reuse or clean it.
                        self._extractor_work.pop(tid, None)
                    self._mark_paused(tid)

                self._stop_engine_process(proc, work, _paused_after_stop, extractor_tree=True, keep_work=True)
                return
        if proc is not None or work is not None:
            # ffmpeg can't be suspended: pause kills the process and resume
            # relaunches from scratch.
            self._stop_engine_process(proc, work, video=t.source_type == SOURCE_VIDEO)
            self._mark_paused(tid)
            return
        if t.status == "active" and not t.gid and t.backend == "aria2":
            # A dispatched add owns deferred pause intent. Pre-add work only
            # needs the local paused state until it reaches the add gate.
            if self._add_in_flight(tid):
                self._pending_launch[tid]["pause"] = True
            self._mark_paused(tid)
            return
        if t.gid and t.status == "active":
            def _send(gen, gid=t.gid):
                def _paused(_result):
                    # Local state follows the intent, not the generation. A
                    # pause landing after the user has resumed must not persist
                    # "paused" over that newer wish - and the newer wish may be
                    # held rather than issued, in which case it has no
                    # generation of its own to compare against yet.
                    if self._desired_for(tid, gid) is True:
                        self._mark_paused(tid)
                    self._on_cmd_landed(tid, gen, gid, True)

                self._spawn(
                    self.rpc.pause, gid,
                    on_done=_paused,
                    on_fail=lambda msg: self._on_pause_failed(tid, gen, gid, msg),
                )

            self._issue_state(
                tid, t.gid, True, _send,
                settle=lambda: self._mark_paused(tid),
            )
        else:
            self._mark_paused(tid)

    # ---- pause/unpause command ordering --------------------------------

    def _issue_state(self, tid: int, gid: str, paused: bool, send, settle=None) -> None:
        """Put one state-changing command per task in flight, and only one.

        Two commands running against the same gid are independent HTTP requests
        on independent worker threads: aria2 can apply them in one order and
        their callbacks can arrive in the other. Nothing downstream can then
        say which command the backend actually ended up applying, and
        `_note_backend_state` would record the wrong answer - after which
        `_converge` sees false agreement and never corrects it.

        Serialising removes the ambiguity at the source. While a command is
        outstanding the newer intent is recorded and its send is held; it
        replaces any previously held send, because only the latest intent is
        worth issuing. `_converge` releases it once the outstanding command
        resolves.

        `send(gen)` spawns the RPC with its own callbacks, so each caller keeps
        its own success and failure handling. `settle` carries whatever local
        state that command would have applied on success, for the case where
        the wish is later dropped as redundant: aria2 needs no command then,
        but Cove still has to agree with it.
        """
        self._desired_paused[tid] = (gid, paused)
        if tid in self._removing:
            return
        if self._in_flight(tid, gid):
            self._cmd_queued[tid] = (gid, paused, send, settle)
            return
        send(self._next_cmd_gen(tid, gid, paused=paused))

    def _state_sender(self, tid: int, gid: str, paused: bool):
        """A send for a command Cove issued itself rather than the user.

        Failures are repairs that did not take: reported, and the belief about
        aria2 dropped rather than kept as if it had worked.
        """
        def _send(gen):
            fn = self.rpc.pause if paused else self.rpc.unpause
            self._spawn(
                fn, gid,
                on_done=lambda _: self._on_cmd_landed(tid, gen, gid, paused),
                on_fail=lambda msg: self._on_compensation_failed(
                    tid, gen, gid, paused, msg
                ),
            )

        return _send

    def _release_queued(self, tid: int, gid: str) -> bool:
        """Send the wish held back while a command was in flight.

        Held for the same transfer only, and only when aria2 is not already in
        the state it asks for. A user who clicks pause twice raises the same
        wish twice; once the first command has landed, the second describes
        what the backend already holds and sending it would be the duplicate
        this whole mechanism exists to avoid.
        """
        entry = self._cmd_queued.get(tid)
        if entry is None or entry[0] != gid:
            return False
        self._cmd_queued.pop(tid, None)
        _gid, paused, send, settle = entry
        t = self.tasks.get(tid)
        if t is None or t.gid != gid or tid in self._removing:
            return False
        if self._backend_for(tid, gid) == paused:
            # No RPC needed, but the wish was still granted: aria2 is already
            # in the state it asked for. Its local effect has to happen anyway,
            # or the UI and the persisted row keep describing the state the
            # user moved away from.
            self._desired_paused[tid] = (gid, paused)
            if settle is not None:
                settle()
            return False
        send(self._next_cmd_gen(tid, gid, paused=paused))
        return True

    def _next_cmd_gen(self, tid: int, gid: str, paused: bool) -> int:
        """Record the newest pause/unpause intent and return its generation.

        The intent is scoped to the gid it was issued for. A retry abandons a
        gid and relaunches under a new one, and an intent left over from the
        old transfer says nothing about the new one - carrying it forward would
        both suppress reconciliation and describe a download that no longer
        exists.
        """
        gen = self._cmd_gen.get(tid, 0) + 1
        self._cmd_gen[tid] = gen
        self._desired_paused[tid] = (gid, paused)
        # Every caller spawns the command immediately, so issuing it and
        # putting it in flight are the same moment.
        self._cmd_pending.setdefault(tid, {})[gen] = gid
        return gen

    def _desired_for(self, tid: int, gid: str):
        """The recorded intent for `gid`, or None if there is none for it."""
        record = self._desired_paused.get(tid)
        if not record or record[0] != gid:
            return None
        return record[1]

    def _backend_for(self, tid: int, gid: str):
        """What aria2 is known to hold for `gid`, or None if unobserved."""
        record = self._backend_state.get(tid)
        if not record or record[0] != gid:
            return None
        return record[1]

    def _note_backend_state(self, tid: int, gid: str, paused: bool) -> None:
        """Record what a command that just reached aria2 left behind.

        Callback order is the only evidence of the order commands landed in, so
        the most recent callback describes the backend. No generation check
        belongs here: an older command whose result arrives last is precisely
        the one aria2 applied last.
        """
        self._backend_state[tid] = (gid, paused)

    def _note_resolved(self, tid: int, gen: int) -> None:
        """Mark a command as no longer in flight, whether it landed or failed.

        Failures count. A command that will never land must stop being treated
        as pending, or convergence waits forever for a result that is not
        coming.
        """
        pending = self._cmd_pending.get(tid)
        if pending is None:
            return
        pending.pop(gen, None)
        if not pending:
            self._cmd_pending.pop(tid, None)

    def _in_flight(self, tid: int, gid: str) -> bool:
        """Whether a command is outstanding against this exact transfer."""
        return gid in self._cmd_pending.get(tid, {}).values()

    def _on_cmd_landed(self, tid: int, gen: int, gid: str, paused: bool) -> None:
        """A pause/unpause reached aria2."""
        self._note_resolved(tid, gen)
        self._note_backend_state(tid, gid, paused)
        self._converge(tid, gid)

    def _converge(self, tid: int, gid: str) -> None:
        """Send the current intent if aria2 is known to hold something else.

        This is the whole reconciliation rule. Rather than reasoning about
        which command superseded which, it compares two facts: the state the
        user asked for (`_desired_paused`) and the state aria2 was last
        observed in (`_backend_state`). If they disagree and no command is
        still in flight to close the gap, the intent is sent again.

        Waiting for in-flight commands is what keeps this from racing itself: a
        command already on its way to aria2 targets the current intent, so
        compensating before it lands would just issue a duplicate. Once every
        command has resolved, one of two things is true - either the backend
        matches the intent and there is nothing to do, or it does not and
        exactly one corrective command is issued. That command's own landing
        re-runs this check, which then finds agreement and stops.

        This is also where a command held back by `_issue_state` is released,
        since that is the same moment: the task now has nothing outstanding.
        """
        if tid in self._removing:
            return
        t = self.tasks.get(tid)
        if t is None or t.gid != gid:
            return
        if self._in_flight(tid, gid):
            return
        if self._release_queued(tid, gid):
            # The intent held during the last command is now on its way, and it
            # is by definition the current one. Its own landing runs this again.
            return
        desired = self._desired_for(tid, gid)
        if desired is None:
            return
        known = self._backend_for(tid, gid)
        if known is None or known == desired:
            # Unobserved is not the same as wrong. Asserting a state over a
            # backend nothing has reported on would be a guess, and the next
            # explicit command or queue transition will settle it anyway.
            return
        self._state_sender(tid, gid, desired)(
            self._next_cmd_gen(tid, gid, paused=desired)
        )

    def _on_compensation_failed(
        self, tid: int, gen: int, gid: str, paused: bool, msg: str
    ) -> None:
        """A corrective pause/unpause did not reach aria2.

        Discarding a stale result is not enough if the command meant to repair
        it also fails, so this must not be swallowed. The error is surfaced and
        the recorded intent for this gid is dropped: Cove no longer claims to
        know what aria2 holds, which stops that stale belief from suppressing
        the next reconciliation. Convergence then comes from the next explicit
        pause/resume or queue transition - nothing here pretends it succeeded.

        A repair the user has already overtaken is not their problem, so it is
        neither reported nor allowed to clear the newer intent. The test is
        against the intent rather than the generation, because the newer wish
        may be held rather than issued and so have no generation yet.
        """
        self._note_resolved(tid, gen)
        if self._desired_for(tid, gid) != paused:
            self._converge(tid, gid)
            return
        self.error.emit(msg)
        if self._desired_paused.get(tid, (None,))[0] == gid:
            self._desired_paused.pop(tid, None)
        # Still release anything held behind this command, or a wish raised
        # while it was in flight would never be sent.
        self._converge(tid, gid)

    def _on_pause_failed(self, tid: int, gen: int, gid: str, msg: str) -> None:
        """Retract a pause intent aria2 refused to act on.

        `_desired_paused` records the state aria2 is believed to be converging
        on. A failed pause never reached it, so leaving the intent set would
        claim a pause is still pending forever - and anything that defers to a
        pending pause (queue-wide reconciliation in particular) would keep
        skipping this task while it is in fact still downloading.

        Retracting is only half of it. Something else may already have put
        aria2 into the paused state this command failed to reach - a queue-wide
        pause, or an earlier pause of this same task that did succeed. The
        retraction is therefore followed by a convergence check, which sends
        the unpause if aria2 is known to be holding a pause nobody wants now.
        """
        if self.tasks.get(tid) and self.tasks[tid].source_type == SOURCE_GOFILE_BROWSER:
            from .gofile_relay import TRANSFER_FAILED
            msg = TRANSFER_FAILED
        self.error.emit(msg)
        self._note_resolved(tid, gen)
        if self._desired_for(tid, gid) is not True or tid in self._cmd_queued:
            # Something newer wants a different state, or a wish is held behind
            # this command and is about to be sent. Either way a pause is not
            # what is outstanding any more, so there is nothing to retract -
            # and retracting would overwrite the newer wish. Neither has a
            # generation to compare against yet, which is why the test is on
            # the intent rather than the generation.
            self._converge(tid, gid)
            return
        self._desired_paused[tid] = (gid, False)
        self._converge(tid, gid)

    def _refuse_unreconciled_torrent_retry(self, t: DownloadTask) -> bool:
        if t.source_type != SOURCE_TORRENT or t.id not in self._unreconciled:
            return False
        t.status = "error"
        self._persist(t)
        self.task_changed.emit(t.id)
        self.error.emit(self._UNRECONCILED_TORRENT_ERROR)
        return True

    def resume(self, tid: int) -> None:
        t = self.tasks.get(tid)
        if not t or t.status not in {"paused", "error"}:
            return
        if not self._gofile_live(t):
            return
        if tid in self._removing and t.status == "error":
            return
        if self._refuse_unreconciled_torrent_retry(t):
            return
        if t.gid and t.status == "paused":
            # Optimistic flip to active — unpause is just telling aria2 to
            # resume the existing gid, no new add_uri needed.
            t.status = "active"
            t.error = None
            self._persist(t)
            self.task_changed.emit(tid)
            def _send(gen, gid=t.gid):
                self._spawn(
                    self.rpc.unpause, gid,
                    on_done=lambda _: self._on_cmd_landed(tid, gen, gid, False),
                    on_fail=lambda msg: self._on_unpause_failed(tid, msg, gen, gid),
                )

            self._issue_state(tid, t.gid, False, _send)
        elif not t.gid and (self._add_in_flight(tid) or tid in self._torrent_attempt):
            # The add or its pre-add attempt still owns the continuation.
            # Resume it locally rather than dispatching a second attempt.
            if self._add_in_flight(tid):
                self._pending_launch[tid].pop("pause", None)
            t.status = "active"
            t.error = None
            self._persist(t)
            self.task_changed.emit(tid)
        else:
            if t.gid:
                # Errored aria2 download: _maybe_start_next skips tasks that
                # already have a gid, so drop the dead one from aria2 and
                # relaunch fresh — otherwise Retry leaves it stuck "queued".
                self._spawn(self.rpc.remove, t.gid, on_fail=lambda *_: None)
                t.gid = None
            if t.status == "error" and t.source_type == SOURCE_VIDEO:
                t.filename = _video_placeholder(t.video_container, t.audio_choice)
            if t.backend == "yt-dlp":
                t.completed_bytes = t.total_bytes = 0
                t.reset_display_progress()
            t.status = "queued"
            t.error = None
            self._persist(t)
            self.task_changed.emit(tid)
            self._maybe_start_next()

    def force_start(self, tid: int) -> None:
        t = self.tasks.get(tid)
        if not t or t.status != "queued":
            return
        self._launch(t)

    def _cleans_incomplete_data(
        self,
        t: DownloadTask,
        delete_file: bool,
        keep_incomplete: bool,
        private_run: bool,
    ) -> bool:
        """Whether removing `t` should also clean what it left on disk.

        Explicitly removing an unfinished aria2 download means "abandon this
        download", so its partial payload and matching .aria2 resume file go
        with the row - otherwise the only thing that knew about those files is
        deleted and they stay behind forever, unresumable.

        A finished file is never touched without an explicit delete, private
        engine runs (yt-dlp/ffmpeg) keep their own work-directory cleanup, and
        callers that promise on-disk files are kept - Clear all, Clear
        completed, the API - opt out with `keep_incomplete`.
        """
        if delete_file:
            return True
        if keep_incomplete or private_run:
            return False
        return t.backend == "aria2" and t.status != "completed"

    def remove(
        self, tid: int, delete_file: bool = False, keep_incomplete: bool = False
    ) -> None:
        t = self.tasks.get(tid)
        if not t:
            return
        if t.source_type == SOURCE_GOFILE_BROWSER:
            self._release_gofile(t)
        if tid in self._removing:
            return

        # Torrents first: a torrent has its own removal path, and it also
        # covers the two states the generic in-flight handling below cannot
        # see — an add_magnet/addTorrent RPC still on its way back, and a
        # task parked on the privacy disclosure.
        if t.source_type == SOURCE_TORRENT:
            self._remove_torrent(t, delete_file)
            return

        publishing = self._publishing.get(tid)
        if publishing is not None:
            # Keep the row and ownership until the worker can no longer write.
            publishing["remove"] = (delete_file, keep_incomplete)
            self._deferred_removal.add(tid)
            self._persist(t)
            self.task_changed.emit(tid)
            return

        # Normal path: stop any private engine run, then ask aria2 to forget
        # the gid. Local state, the database row and anything on disk are
        # only touched once aria2 has confirmed - see _finish_removal.
        private_run = False
        if tid in self._hls_procs or tid in self._hls_work:
            private_run = True
            self._retire_hls_run(tid)
        if tid in self._extractor_procs or tid in self._extractor_work:
            private_run = True
            self._retire_extractor_run(tid)
        gid = t.gid or (t.launch_gid if t.backend == "aria2" else None)
        cleanup = None if private_run else self._owned_cleanup(t)
        clean = self._cleans_incomplete_data(t, delete_file, keep_incomplete, private_run)

        if not gid:
            # Nothing to cancel: there is no backend transfer to outlive us.
            self._finish_removal(tid, cleanup if clean else None)
            return

        # A gid means aria2 may still be writing. Until it answers, the task
        # is still real: it stays visible, keeps its gid mapping and keeps
        # occupying a concurrency slot. Deleting files here would race aria2
        # into recreating them.
        self._removing[tid] = {
            "gid": gid, "clean": clean,
            "cleanup": cleanup if clean else None,
            "launch": not bool(t.gid), "add_error": t.error,
            "pause": t.status == "paused",
        }
        self._deferred_removal.discard(tid)
        # The row does have to record that it is on its way out, though. Before
        # this was two-phase the delete was synchronous, so a crash could never
        # resurrect a removed download; leaving the row untouched until aria2
        # answers would restore an active task on the next launch and start it
        # downloading again. The marker is durable and deliberately not applied
        # to `t.status`, which the UI and _restore_removal still need - being
        # in `_removing` is what makes _persist write it.
        self._persist(t)
        self.task_changed.emit(tid)

        # An unresolved add can still land after a not-found removal answer.
        # Its terminal callback starts teardown; no absence probe runs earlier.
        if not self._add_in_flight(tid):
            self._start_removal(tid)

    def is_pending_removal(self, tid: int) -> bool:
        """Whether `tid` is still tracked only so its cancellation can finish.

        True both while aria2 has yet to confirm a removal and while a task
        removed before its add_uri returned is waiting for the gid. Callers
        that hide removed tasks need this to tell "on its way out" from "the
        backend refused, so it is live again".
        """
        return tid in self._removing or tid in self._deferred_removal

    @staticmethod
    def _confirm_removal(result) -> str:
        """Only an explicit backend acknowledgement can authorize retirement."""
        if not isinstance(result, str) or not result:
            raise Aria2Error("aria2 did not confirm removal")
        return result

    def _start_removal(self, tid: int) -> None:
        """Run the shared cancellation transaction once the add has resolved."""
        entry = self._removing.get(tid)
        t = self.tasks.get(tid)
        if entry is None or t is None or entry.get("started") or self._add_in_flight(tid):
            return
        entry["started"] = True
        entry["ambiguous"] = not bool(t.gid)
        entry["admitted"] = bool(t.gid)
        is_torrent = t.source_type == SOURCE_TORRENT

        def confirmed(paths=()):
            if self._removing.get(tid) is not entry:
                return
            if not is_torrent and not entry["ambiguous"]:
                try:
                    self._confirm_removal(paths)
                except Aria2Error as exc:
                    refused(str(exc))
                    return
            if is_torrent:
                self._finish_torrent_removal(tid, paths)
            else:
                self._finish_removal(tid, entry.get("cleanup"))

        def refused(*args):
            if self._removing.get(tid) is not entry:
                return
            if is_torrent:
                self._refuse_torrent_removal(tid, *args)
            else:
                self.error.emit(*args)
                self._restore_removal(tid)

        if entry["ambiguous"]:
            self._spawn(
                self._cancel_ambiguous_transfer, entry,
                is_torrent, t.phase == PHASE_METADATA,
                on_done=confirmed, on_fail=refused,
            )
        elif is_torrent:
            self._spawn(
                self._cancel_torrent_transfer, entry,
                t.phase == PHASE_METADATA, bool(entry.get("delete_file")),
                on_done=confirmed, on_fail=refused,
            )
        else:
            self._spawn(self._remove_settled, entry["gid"], on_done=confirmed, on_fail=refused)

    def _remove_settled(self, gid: str) -> str:
        """Remove ``gid``, then wait (on the worker) for aria2 to let go.

        aria2.remove answers before aria2 has closed the file and written its
        control file. On Windows a file deleted while aria2 still holds it is
        left "delete pending", so cleanup's emptiness check fails and the
        work directory stays behind. The wait is best effort: an answer that
        is not a live status, or no answer at all, ends it and cleanup goes
        ahead as before.
        """
        result = self.rpc.remove(gid)
        deadline = time.monotonic() + self._REMOVAL_SETTLE_S
        while time.monotonic() < deadline:
            try:
                status = self.rpc.tell_status(gid)
            except Exception:
                break
            if not isinstance(status, dict) or status.get("status") not in {"active", "waiting", "paused"}:
                break
            time.sleep(self._REMOVAL_POLL_S)
        return result

    def _cancel_ambiguous_transfer(
        self, entry: dict, is_torrent: bool, follow_children: bool
    ) -> tuple[str, ...]:
        """Reconcile the exact add identity after its terminal failure callback.

        Only two consecutive aria2 not-found answers, separated by a finite
        settle interval, establish absence. A found identity is cancelled via
        the ordinary transaction; every other answer/error refuses removal.
        """
        gid = entry["gid"]
        for attempt in range(2):
            try:
                status = self.rpc.tell_status(gid)
            except Aria2RpcError as answered:
                if not answered.gid_not_found():
                    raise
            else:
                if not isinstance(status, dict) or status.get("gid") != gid or status.get("status") not in {
                    "active", "waiting", "paused", "complete", "error", "removed"
                }:
                    raise Aria2Error("Could not establish download ownership from aria2 status.")
                entry["admitted"] = True
                break
            if attempt == 0:
                if self._ABSENCE_SETTLE_S:
                    time.sleep(self._ABSENCE_SETTLE_S)
            else:
                entry["absent"] = True
        if is_torrent:
            # Even a missing metadata parent may have an admitted payload.
            return self._cancel_torrent_transfer(
                entry, follow_children, bool(entry.get("delete_file"))
            )
        if not entry.get("absent"):
            self._confirm_removal(self._remove_settled(gid))
        return ()

    def _finish_removal(self, tid: int, cleanup) -> None:
        """Let go of a task aria2 has confirmed it no longer owns."""
        if tid not in self.tasks:
            return
        self._unreconciled.discard(tid)
        self._deferred_removal.discard(tid)
        self._void_torrent_attempt(tid)
        self._removing.pop(tid, None)
        self._pending_launch.pop(tid, None)
        self._extractor_paused_work.discard(tid)
        self.tasks.pop(tid, None)
        self._cmd_gen.pop(tid, None)
        self._desired_paused.pop(tid, None)
        self._backend_state.pop(tid, None)
        self._cmd_pending.pop(tid, None)
        self._cmd_queued.pop(tid, None)
        with db.connect() as conn:
            conn.execute("DELETE FROM downloads WHERE id=?", (tid,))
        if cleanup:
            cleanup()
        self.task_removed.emit(tid)
        self._maybe_start_next()

    def _finish_recovered_removal(
        self, tid: int, torrent_path: str = "", info_hash: str = ""
    ) -> None:
        """Drop a marked row once aria2 confirms its transfer is stopped.

        The counterpart to keeping it in _load_persisted: the row exists only
        to carry the gid across a restart, so confirmation is the one thing
        that retires it.
        """
        with db.connect() as conn:
            conn.execute("DELETE FROM downloads WHERE id=?", (tid,))
        # The same terminal cleanup an uninterrupted removal performs. Checked
        # after the row is gone so it cannot count itself as a user, and
        # through the shared in-use guard so a second task on the same info
        # hash still keeps the copy.
        self._discard_managed_copy(info_hash, torrent_path)

    def _restore_removal(self, tid: int) -> None:
        """Put a task back after aria2 refused to cancel it.

        The transfer is still running and Cove is still the only thing that
        knows about it, so nothing was deleted and the row never left the
        database. All that is needed is to stop treating it as doomed - and to
        clear the durable removal marker, or the next launch would drop a task
        aria2 is still running.
        """
        entry = self._removing.pop(tid, {})
        self._deferred_removal.discard(tid)
        t = self.tasks.get(tid)
        if t is None:
            return
        if entry.get("launch"):
            if entry.get("admitted"):
                t.gid = entry["gid"]
                t.launch_gid = ""
                self._seen_gids.add(t.gid)
            if t.gid:
                self._unreconciled.discard(tid)
                queue_held = not self._running or not self._scheduler_allows
                t.status = "paused" if entry.get("pause") or queue_held else "active"
                t.error = None
                t.finished_at = None
                if queue_held:
                    self._auto_paused.add(tid)
            else:
                t.status = "error"
                t.error = entry.get("add_error") or t.error
                self._unreconciled.add(tid)
        self._persist(t)
        self.task_changed.emit(tid)
        self._reassert_intent(t)

    def _reassert_intent(self, t: DownloadTask) -> None:
        """Re-send this task's pause/unpause intent to aria2.

        Reconciliation is deliberately suppressed while a removal is in flight,
        so a pause or unpause that completed during that window was never
        checked against the current intent. A refused removal leaves the
        transfer live, which means aria2 may now hold the opposite of what Cove
        shows - so the intent is asserted again rather than assumed.
        """
        gid = t.gid
        if not gid:
            return
        desired = self._desired_for(t.id, gid)
        if desired is None:
            # No per-task command to replay, but the task was also excluded
            # from any queue-wide pause that ran during the removal window, so
            # aria2's state for it is simply unknown. Assert what the queue
            # wants for it now rather than assuming the two agree.
            desired = (
                t.status == "paused"
                or not (self._running and self._scheduler_allows)
            )
            if desired and t.status == "active":
                # Only the stopped-queue branch reaches here, and this is the
                # auto-pause the task missed by being mid-removal when
                # _mark_all_active_paused ran. Recording it is what makes Start
                # resume the task: start_queue only resumes members of
                # _auto_paused that are locally paused, so leaving the status
                # at "active" would strand the download paused in aria2 behind
                # a queue the UI shows as running.
                t.status = "paused"
                self._persist(t)
                self._auto_paused.add(t.id)
                self.task_changed.emit(t.id)
        self._issue_state(t.id, gid, desired, self._state_sender(t.id, gid, desired))

    # ---- torrent removal ----------------------------------------------

    def _remove_torrent(self, t: DownloadTask, delete_file: bool) -> None:
        """Drop a local torrent task, optionally deleting what it wrote.

        A torrent is a tree, not a file, so the paths to delete come from
        aria2 rather than from anything Cove reconstructed — and even those
        are re-checked against the task's destination before anything is
        unlinked. The torrent's own folder is never handed to rmtree: only
        the files aria2 named, their `.aria2` control files, and directories
        that those deletions left empty.
        """
        tid = t.id
        gid = t.gid or t.launch_gid
        base = t.out_dir

        # A second click while aria2 is still deciding must not start a
        # second teardown for the same task.
        if tid in self._removing:
            return

        self._void_torrent_attempt(tid)
        if not gid:
            # No add was dispatched (queued, consent, or paused before launch).
            self._unreconciled.discard(tid)
            self._deferred_removal.discard(tid)
            self.tasks.pop(tid, None)
            self._pending_launch.pop(tid, None)
            self._awaiting_consent.discard(tid)
            self._consent_granted.discard(tid)
            with db.connect() as conn:
                conn.execute("DELETE FROM downloads WHERE id=?", (tid,))
            self.task_removed.emit(tid)
            # The managed .torrent belongs to this torrent, not to this row;
            # another live task for the same info hash still needs it.
            if t.torrent_path and not self._info_hash_in_use(t.info_hash):
                torrent.discard_managed_torrent(t.torrent_path)
            self._maybe_start_next()
            return

        # A gid means aria2 may still be writing, and this row holds the only
        # identity that can stop it. Everything stays owned - the task, the
        # database row, the gid and the managed .torrent copy - until aria2
        # confirms the cancellation. Deleting the payload here would race
        # aria2 into recreating it, and dropping the gid would leave a live
        # transfer with nothing left pointing at it.
        self._removing[tid] = {
            "gid": gid,
            "delete_file": bool(delete_file),
            "out_dir": base,
            "launch": not bool(t.gid), "add_error": t.error,
            "pause": t.status == "paused",
        }
        self._deferred_removal.discard(tid)
        # The row still has to record that it is on its way out: being in
        # `_removing` is what makes _persist write the durable marker, so a
        # crash inside the round trip cannot restore a removed download.
        self._persist(t)
        self.task_changed.emit(tid)
        if not self._add_in_flight(tid):
            self._start_removal(tid)

    def _cancel_torrent_transfer(
        self, entry: dict, follow_children: bool, delete_file: bool
    ) -> tuple[str, ...]:
        """Stop the transfer `entry` owns, and anything it spawned.

        Runs on a QThreadPool worker, which is why it reads as a straight
        sequence: aria2 has to be asked what exists *before* the removal,
        because afterwards it no longer knows. Raising is the whole error
        contract - the caller keeps the task whenever this does not return -
        and `entry["gid"]` is kept pointing at whatever still needs stopping,
        so a failure part-way through hands ownership back naming a live
        transfer rather than one that is already gone.
        """
        parent = entry["gid"]
        parent_absent = bool(entry.get("absent"))
        # Only a removal that deletes files has to wait for aria2 to close them.
        remove = self._remove_settled if delete_file else self.rpc.remove
        children = self._torrent_children(parent, parent_absent) if follow_children else []
        paths: tuple[str, ...] = ()
        if delete_file:
            for owned in [parent, *children]:
                paths += self._owned_file_paths(owned)
        # The parent goes first, always. A parent that already has a child is
        # terminal and can spawn no more, so nothing is lost by stopping it
        # first; a parent that has none can still create one, and removing it
        # is what closes that window. Doing it in this order also means a
        # failure here has destroyed nothing: the task keeps the parent it
        # already owns, its children are untouched, and the parent still names
        # them for the retry. Stopping the children first left the opposite -
        # a task restored in the metadata phase whose payload was already gone.
        if not parent_absent:
            self._confirm_removal(remove(parent))
        if not follow_children:
            return paths
        # aria2 can finish the metadata and create the payload child in the
        # gap between the look above and the removal just issued, so a single
        # pre-removal snapshot is no proof that no child exists. The parent is
        # gone now and can spawn nothing further, which is exactly what makes
        # one re-check enough rather than a loop.
        if children:
            # The parent is gone and these are still running, so ownership
            # moves now - before the re-check, which can fail. A failure after
            # this point hands the task back naming a live transfer instead of
            # a gid aria2 has already forgotten.
            entry["gid"] = children[0]
            entry["admitted"] = True
        owned = list(children)
        for child in self._torrent_children(parent, parent_absent):
            if child not in owned:
                owned.append(child)
        for child in owned:
            entry["gid"] = child
            entry["admitted"] = True
            if delete_file and child not in children:
                # The children known before the removal were inventoried above.
                paths += self._owned_file_paths(child)
            self._confirm_removal(remove(child))
        return paths

    def _torrent_children(self, parent: str, known_absent: bool = False) -> list[str]:
        """Transfers aria2 itself attributes to `parent`.

        Two sources, both aria2's own statement about this one gid: the
        parent's `followedBy`, and any transfer reporting that it is
        `following` it. Never a match on info hash, output directory or
        filename - those would cancel jobs this task does not own.
        """
        status = None
        try:
            if not known_absent:
                status = self.rpc.tell_status(parent)
        except Aria2RpcError as answered:
            # Only "GID is not found" is aria2 stating there is no such
            # download; not knowing the parent is not knowing there is no
            # child, so the relationship scan below still runs. Any other RPC
            # error is aria2 declining to answer this question, and a
            # transport failure is no answer at all - neither can establish a
            # cancellation boundary, so both are left to propagate.
            if not answered.gid_not_found():
                raise
            status = None
        kids: list[str] = []
        if isinstance(status, dict):
            followed = status.get("followedBy")
            if isinstance(followed, list):
                kids = [g for g in followed if isinstance(g, str) and g]
        if kids:
            return kids
        # Every non-terminal download in one snapshot: a child created at the
        # removal boundary can be queued or paused rather than running, and
        # asking for the two listings separately would lose one promoted
        # between the answers. Missing it retires the task while the payload
        # lives on.
        for job in self.rpc.tell_all_downloads():
            if not isinstance(job, dict) or job.get("following") != parent:
                continue
            gid = job.get("gid")
            if isinstance(gid, str) and gid and gid not in kids:
                kids.append(gid)
        return kids

    def _owned_file_paths(self, gid: str) -> tuple[str, ...]:
        """What aria2 says it writes for `gid`, or nothing at all.

        No inventory is no authority to delete: the removal still goes ahead,
        and only paths aria2 actually named are ever unlinked.
        """
        try:
            return self._torrent_file_paths(self.rpc.get_files(gid))
        except Aria2Error:
            return ()

    def _finish_torrent_removal(self, tid: int, paths=()) -> None:
        """Let go of a torrent aria2 has confirmed it no longer runs."""
        entry = self._removing.pop(tid, None)
        if entry is None:
            return
        self._unreconciled.discard(tid)
        self._deferred_removal.discard(tid)
        self._void_torrent_attempt(tid)
        t = self.tasks.pop(tid, None)
        self._pending_launch.pop(tid, None)
        self._awaiting_consent.discard(tid)
        self._consent_granted.discard(tid)
        self._cmd_gen.pop(tid, None)
        self._desired_paused.pop(tid, None)
        self._backend_state.pop(tid, None)
        self._cmd_pending.pop(tid, None)
        self._cmd_queued.pop(tid, None)
        with db.connect() as conn:
            conn.execute("DELETE FROM downloads WHERE id=?", (tid,))
        self.task_removed.emit(tid)
        # The managed .torrent belongs to this torrent, not to this row;
        # another live task for the same info hash still needs it. Checked
        # once the task is gone, so this row no longer counts as a user.
        if t is not None and t.torrent_path and not self._info_hash_in_use(t.info_hash):
            torrent.discard_managed_torrent(t.torrent_path)
        # Ordering below is load-bearing: aria2 has forgotten every owned gid,
        # so nothing can recreate what is about to be deleted.
        if entry.get("delete_file"):
            self._delete_torrent_files(paths, entry.get("out_dir") or "")
        self._maybe_start_next()

    def _refuse_torrent_removal(self, tid: int, *args) -> None:
        """Put a torrent back when aria2 did not confirm the cancellation.

        Nothing was deleted and nothing was forgotten, so the task simply
        stops being treated as doomed. The failure is surfaced through the
        existing error convention rather than retried: an unattended retry
        loop against a daemon that is not answering is worse than a removal
        the user can see failed and ask for again.
        """
        entry = self._removing.get(tid, {})
        anchor = entry.get("gid")
        t = self.tasks.get(tid)
        if t is not None and anchor and (t.gid or entry.get("admitted")) and t.gid != anchor:
            # Ownership moved during the teardown: the metadata parent was
            # stopped and its payload child was not. The task takes the gid
            # that still names a running transfer, or the only thing pointing
            # at it would be a gid aria2 has already forgotten.
            previous = t.gid or t.launch_gid
            t.gid = anchor
            self._seen_gids.add(anchor)
            if t.phase == PHASE_METADATA and anchor != previous:
                # This is the same parent-to-child handoff the poll performs,
                # so it has to leave the same state behind. A payload gid still
                # wearing the metadata phase is read as a metadata fetch, and
                # the child's eventual completion - which names nothing to
                # follow, because it is itself the torrent - would be recorded
                # as a metadata failure on a download that finished. The
                # parent's length and rate describe the torrent file, not this
                # transfer, so they are cleared rather than left as the
                # progress bar's denominator.
                self._seen_gids.add(anchor)
                t.phase = ""
                t.completed_bytes = 0
                t.total_bytes = 0
                t.download_speed = 0
                t.last_status_at = 0.0
        self.error.emit(*args)
        self._restore_removal(tid)

    def _info_hash_in_use(self, info_hash: str) -> bool:
        """Whether anything still needs the managed copy for this torrent.

        A local `.torrent` waiting on its file-choice preflight counts: it
        already holds that copy and is going to become a task, so removing an
        unrelated task for the same torrent must not delete the file out from
        under it.
        """
        if not info_hash:
            return False
        if info_hash in self._preflight_hashes:
            return True
        return any(t.info_hash == info_hash for t in self.tasks.values())

    @staticmethod
    def _torrent_file_paths(files) -> tuple[str, ...]:
        if not isinstance(files, list):
            return ()
        return tuple(
            f["path"] for f in files
            if isinstance(f, dict) and isinstance(f.get("path"), str) and f["path"]
        )

    @staticmethod
    def _delete_torrent_files(paths, base: str) -> None:
        """Unlink aria2's files for a torrent, staying under `base`.

        Every path is checked with realpath containment, which also rejects
        a symlink that points out of the tree: deleting the link itself
        would be harmless, but a link Cove followed would not be, so
        anything whose real location escapes is skipped entirely.
        """
        from pathlib import Path

        deleted_dirs: set[str] = set()
        for raw in paths:
            if not _within(base, raw):
                continue
            p = Path(raw)
            for candidate in (p, p.with_name(p.name + ".aria2")):
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass
            deleted_dirs.add(str(p.parent))

        # Deepest first, so a directory emptied by its children's removal is
        # itself considered. rmdir only ever removes an empty directory, so
        # an unrelated file left in one keeps it.
        base_real = os.path.realpath(base)
        for directory in sorted(deleted_dirs, key=lambda d: -d.count(os.sep)):
            current = Path(directory)
            while _within(base, str(current)) and os.path.realpath(current) != base_real:
                try:
                    current.rmdir()
                except OSError:
                    break
                current = current.parent

    @staticmethod
    def _make_unlinker(path):
        """Return a callable that deletes `path` and its `.aria2` control
        file, ignoring missing files. No-op if path is None."""
        def _unlink() -> None:
            if not path:
                return
            ctrl = path.with_name(path.name + ".aria2")
            for p in (path, ctrl):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
        return _unlink

    def resume_persisted(self) -> None:
        """Kick off any tasks restored from SQLite.

        Call this once aria2's RPC is confirmed up. Without it, items left
        queued/active/paused at the previous shutdown would sit forever
        until the user touched the queue.
        """
        # Removals interrupted by a crash go first, and unconditionally: a
        # transfer the user already asked to stop must not be left running
        # because the queue happens to be paused or stopped. One attempt per
        # launch and no retry loop - a failure leaves the marked row in place,
        # so the next launch tries again and the gid is never discarded.
        # Files are kept: the delete intent was never durable, and keeping the
        # payload is the safe half of that contract.
        for tid, gid, is_torrent, torrent_path, info_hash in (
            self._recovered_removals
        ):
            self._spawn(
                self._cancel_torrent_transfer,
                {"gid": gid},
                is_torrent,
                False,
                on_done=lambda _paths, tid=tid, path=torrent_path,
                ih=info_hash: self._finish_recovered_removal(tid, path, ih),
                on_fail=lambda *_: None,
            )
        self._recovered_removals = []
        if self._running and self._scheduler_allows:
            self._maybe_start_next()

    def clear_completed(self, delete_files: bool = False) -> None:
        # Completed rows only, and explicitly never the incomplete-data
        # cleanup: this is a list operation, not an abandon-download one.
        for tid in [t.id for t in self.tasks.values() if t.status == "completed"]:
            self.remove(tid, delete_file=delete_files, keep_incomplete=True)

    def start_queue(self) -> None:
        if self._running:
            return
        self._running = True
        # Supersede any queue-wide pause still in flight from the Stop this
        # is undoing, so its result cannot pause what is about to resume.
        self._queue_epoch += 1
        self.queue_running_changed.emit(True)
        # Resume only items that stop_queue paused (not user-paused ones).
        for tid in list(self._auto_paused):
            t = self.tasks.get(tid)
            if t and t.status == "paused":
                self.resume(tid)
        self._auto_paused.intersection_update(self._extractor_pause_pending)
        self._maybe_start_next()

    def stop_queue(self) -> None:
        if not self._running:
            return
        self._running = False
        self._queue_epoch += 1
        self.queue_running_changed.emit(False)
        self._auto_paused = {t.id for t in self.tasks.values() if t.status == "active"}
        self._pause_everything()

    def set_overall_speed_limit(self, kbps: int) -> None:
        """Push the *active* aria2 cap. Settings persistence is the
        caller's responsibility — this method must not write the configured
        kbps back to settings, otherwise toggling the limiter off would
        clobber the user's chosen value.
        """
        self._spawn(self.rpc.set_overall_speed_limit_kbps, kbps)

    def set_max_concurrent(self, n: int) -> None:
        self.settings.max_concurrent = max(1, n)
        self.settings.save()
        self._maybe_start_next()

    def set_scheduler_allowed(self, allowed: bool) -> None:
        if allowed == self._scheduler_allows:
            return
        self._scheduler_allows = allowed
        # Same reasoning as start_queue/stop_queue: crossing a schedule
        # boundary supersedes any queue-wide pause still in flight.
        self._queue_epoch += 1
        if allowed:
            for tid in list(self._auto_paused):
                t = self.tasks.get(tid)
                if t and t.status == "paused":
                    self.resume(tid)
            self._auto_paused.intersection_update(self._extractor_pause_pending)
            if self._running:
                self._maybe_start_next()
        else:
            self._auto_paused |= {t.id for t in self.tasks.values() if t.status == "active"}
            self._pause_everything()

    def _pause_everything(self) -> None:
        """Extractors settle on their own exit, independently of aria2's pause_all."""
        for tid in set(self._hls_procs) | set(self._hls_work):
            self._retire_hls_run(tid)
        for tid in list(self._extractor_procs):
            self.pause(tid)
        self._hls_duration.clear()
        self._hls_stderr.clear()
        self._hls_line_buffer.clear()

        epoch = self._queue_epoch

        def _settled(landed: bool) -> None:
            if landed:
                # pause_all pauses every transfer aria2 holds, so this is the
                # one place a queue-wide command teaches the per-task backend
                # record what the backend now contains. Without it, a task the
                # stale-result path steps over has no observed state at all,
                # and nothing can tell that aria2 is holding a pause.
                for t in self.tasks.values():
                    if t.gid:
                        self._note_backend_state(t.id, t.gid, True)
            if not self._settle_pause_all(epoch):
                self._mark_all_active_paused()

        def _on_fail(msg: str) -> None:
            self.error.emit(msg)
            _settled(False)

        self._spawn(
            self.rpc.pause_all,
            on_done=lambda _result=None: _settled(True),
            on_fail=_on_fail,
        )

    def _settle_pause_all(self, epoch: int) -> bool:
        """Handle a pause_all result that a later decision superseded.

        Returns True when the result was stale and has been dealt with here.

        A Stop immediately followed by a Start leaves a pause_all in flight
        across the restart. Marking tasks paused then would stop downloads the
        UI shows as running. The RPC still reaches aria2 whenever it reaches
        it, though, so discarding the result is only half the job: anything
        Cove currently considers active has to be unpaused again, or aria2
        stays paused behind a running-looking queue.
        """
        if epoch == self._queue_epoch:
            return False
        if not (self._running and self._scheduler_allows):
            return False
        for t in self.tasks.values():
            if t.status != "active" or not t.gid or t.id in self._removing:
                continue
            # A task the user paused while this queue-wide result was in
            # flight is still "active" locally until its own pause callback
            # lands. Compensating it here would overwrite that newer, more
            # specific intent and resume a download the user just stopped.
            if self._desired_for(t.id, t.gid) is True:
                # Stepping aside is safe now: the backend state recorded above
                # means that if this pause fails, _on_pause_failed's own
                # convergence check will send the unpause withheld here.
                continue
            self._issue_state(
                t.id, t.gid, False, self._state_sender(t.id, t.gid, False)
            )
        return True

    @property
    def is_running(self) -> bool:
        return self._running

    # ---- internals ----------------------------------------------------

    def _spawn(self, fn, *args, on_done=None, on_fail=None, **kwargs):
        from .gofile_relay import FRESH_AUTHORIZATION, TRANSFER_FAILED
        def relay_arg(value):
            if isinstance(value, DownloadTask):
                return value.source_type == SOURCE_GOFILE_BROWSER
            if isinstance(value, dict):
                return any(relay_arg(v) for v in value.values())
            if isinstance(value, (tuple, list)):
                return any(relay_arg(v) for v in value)
            return isinstance(value, str) and bool(value) and any(
                t.source_type == SOURCE_GOFILE_BROWSER and value in (t.gid, t.launch_gid, t.resolved_url)
                for t in self.tasks.values())
        if relay_arg(args) or relay_arg(kwargs):
            original = fn
            def guarded():
                try:
                    return original(*args, **kwargs)
                except Exception as exc:
                    raise Aria2Error(FRESH_AUTHORIZATION if str(exc) == FRESH_AUTHORIZATION
                                     else TRANSFER_FAILED) from None
            call = _RpcCall(guarded)
        else:
            call = _RpcCall(fn, *args, **kwargs)
        if on_done is not None:
            call.signals.done.connect(on_done)
        if on_fail is not None:
            call.signals.failed.connect(on_fail)
        else:
            call.signals.failed.connect(self.error.emit)
        self._inflight.add(call)
        call.signals.finished.connect(lambda c=call: self._inflight.discard(c))
        self._pool.start(call)

    def _active_count(self) -> int:
        return sum(1 for t in self.tasks.values() if (
            t.status == "active" or t.id in self._removing or t.id in self._unreconciled
        ))

    @property
    def aria2_admission(self) -> str:
        return self._aria2_admission

    @staticmethod
    def _aria2_bound(t: DownloadTask) -> bool:
        return t.backend not in ("ffmpeg", "yt-dlp")

    def set_aria2_admission(self, state: str) -> None:
        """Only leave pending; a failed admission never reopens."""
        if self._aria2_admission != "pending" or state not in ("open", "failed"):
            return
        self._aria2_admission = state
        if state == "failed":
            self._fail_queued_aria2()

    def _fail_for_startup(self, t: DownloadTask) -> None:
        t.status = "error"
        t.error = ENGINE_UNAVAILABLE_TEXT
        t.startup_held = True
        self.task_changed.emit(t.id)

    def _fail_queued_aria2(self) -> None:
        for t in list(self.tasks.values()):
            if t.status == "queued" and self._aria2_bound(t):
                self._fail_for_startup(t)

    def _maybe_start_next(self) -> None:
        if self._scheduling:
            self._schedule_rerun = True
            return

        def run_pass() -> None:
            if self._aria2_admission == "failed":
                self._fail_queued_aria2()
            if not self._running or not self._scheduler_allows:
                return
            slots = max(0, self.settings.max_concurrent - self._active_count())
            ready = sorted(
                # `not t.gid` guards against relaunching a task that already has
                # an aria2 gid (e.g. an adopted external download) — doing so
                # would start a duplicate download. A task whose add RPC is
                # still in flight has no gid *yet* and needs the same guard:
                # resuming it before the gid lands would otherwise add it to
                # aria2 twice.
                (
                    t for t in self.tasks.values()
                    if t.status == "queued"
                    and (self._aria2_admission == "open" or not self._aria2_bound(t))
                    and not t.gid
                    and t.id not in self._pending_launch
                    and t.id not in self._removing
                    and t.id not in self._extractor_pause_pending
                ),
                key=lambda t: t.created_at,
            )
            for t in ready:
                if t.id in self._unreconciled:
                    # Retry reuses this task's already occupied backend slot.
                    if not self._refuse_unreconciled_torrent_retry(t):
                        self._launch(t)
                elif slots > 0:
                    self._launch(t)
                    slots = max(0, self.settings.max_concurrent - self._active_count())

        self._scheduling = True
        try:
            # Unproductive reruns must not monopolize the Qt thread.
            for _ in range(len(self.tasks) + 2):
                self._schedule_rerun = False
                run_pass()
                if not self._schedule_rerun:
                    break
        finally:
            self._scheduling = False
            self._schedule_rerun = False

    def _media_engine_source_address(self, t: DownloadTask) -> str:
        """Validate current named-interface policy before touching engine work."""
        name = str(getattr(self.settings, "torrent_network_interface", "") or "")
        if not name:
            return ""

        def refuse(reason: str, message: str) -> None:
            # Only a reason code: proxy values and browser data are secrets.
            self._diag_task_failed(t, reason)
            raise netiface.NetworkInterfaceUnavailable(message)

        if t.backend == "ffmpeg":
            refuse(
                "media_hls_binding_unsupported",
                "Streaming (HLS/.m3u8) downloads cannot use a specific network interface: "
                "ffmpeg cannot bind their playlist, key and segment requests, so Cove will not "
                'start the download. Select "Any interface" under Settings → BitTorrent, or use another source.',
            )
        if not sys.platform.startswith("linux"):
            refuse(
                "media_extractor_platform_unsupported",
                "yt-dlp downloads through a specific network interface are only supported on Linux. "
                'Select "Any interface" under Settings → BitTorrent, or use another source.',
            )
        try:
            scheme = urlsplit(t.url).scheme.lower()
        except (AttributeError, TypeError, ValueError):
            scheme = ""
        if scheme not in {"http", "https"}:
            refuse(
                "media_url_scheme_unsupported",
                "Only HTTP and HTTPS addresses can be downloaded through a specific network interface. "
                'Select "Any interface" under Settings → BitTorrent, or use another source.',
            )
        from .extractor import is_youtube_url

        if t.backend == "yt-dlp" and not is_youtube_url(t.url):
            refuse("media_url_unsupported", _MEDIA_URL_UNSUPPORTED_MESSAGE)
        if not netiface.interface_exists(name):
            refuse(
                "media_interface_missing",
                f"Network interface '{name}' was not found. Cove is configured "
                "to bind all downloads to it and will not fall back to another "
                "interface. Reconnect it, or pick a different interface under "
                "Settings → BitTorrent.",
            )
        address = netiface.interface_address(name)
        if not address:
            refuse(
                "media_interface_no_address",
                f"Network interface '{name}' has no usable address right now. "
                "Reconnect it, or pick a different interface under Settings → BitTorrent.",
            )
        proxies = [
            key for key in (
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "ftp_proxy",
            ) if os.environ.get(key)
        ]
        if proxies:
            refuse(
                "media_proxy_conflict",
                "Proxy environment variables (" + ", ".join(proxies) + ") conflict with "
                "binding downloads to a specific network interface. Unset them and restart Cove, "
                'or select "Any interface" under Settings → BitTorrent.',
            )
        return address

    def video_lookup_plan(self, url: str) -> tuple[str, str]:
        """Engine and bound source address for one video info lookup.

        A lookup is network traffic like the download it precedes, so it passes
        the same named-interface policy. A refusal is final: there is no
        unbound fallback, and a lookup that is refused leaves Auto unaffected.
        """
        from .extractor import VideoInfoUnavailable, resolve_ytdlp

        executable = resolve_ytdlp()
        if not executable:
            raise VideoInfoUnavailable("yt-dlp is required to get video info.")
        probe = DownloadTask(id=-1, url=url, out_dir="", backend="yt-dlp", source_type=SOURCE_VIDEO)
        try:
            return executable, self._media_engine_source_address(probe)
        except netiface.NetworkInterfaceUnavailable as exc:
            raise VideoInfoUnavailable(str(exc)) from None

    def _launch_hls(self, t: DownloadTask) -> None:
        try:
            self._media_engine_source_address(t)
        except netiface.NetworkInterfaceUnavailable as exc:
            self._fail_task(t.id, str(exc))
            return
        from .hls import browser_login_failure_hint, ffmpeg_command, parse_ffmpeg_progress

        requested = t.filename or "stream.mp4"
        try:
            requested = validate_public_filename(requested)
        except OutputPathError as exc:
            self._fail_task(t.id, f"Could not prepare private output directory: {exc}")
            return
        self._retire_hls_run(t.id)
        try:
            os.makedirs(t.out_dir, exist_ok=True)
            run_work = create_work_directory(t.out_dir)
        except (OSError, OutputPathError) as exc:
            self._fail_task(t.id, f"Could not prepare private output directory: {exc}")
            return

        output_path = run_work.path / requested
        cmd = ffmpeg_command(
            t.url,
            str(output_path),
            referrer=t.referrer,
            user_agent=t.user_agent,
        )

        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        self._hls_procs[t.id] = proc
        self._hls_duration[t.id] = 0.0
        self._hls_stderr[t.id] = ""
        self._hls_work[t.id] = run_work

        def on_read():
            if self._hls_procs.get(t.id) is not proc:
                return
            data = proc.readAllStandardOutput().data().decode("utf-8", errors="replace")
            self._hls_stderr[t.id] = (self._hls_stderr.get(t.id, "") + data)[-12000:]
            # QProcess delivers whatever bytes have arrived, so one ffmpeg
            # progress record can straddle two readyRead events. Splitting each
            # chunk on its own parsed the halves as two malformed records and
            # dropped the update; the incomplete tail is carried to the next
            # chunk instead. Same pattern as the extractor reader below.
            #
            # Both delimiters count. ffmpeg rewrites its status line in place
            # and ends each one with a bare carriage return, so splitting on
            # "\n" alone would hold every progress update in the buffer until
            # some unrelated log line arrived - and the regexes below, which
            # search rather than match, would then report the oldest record in
            # the accumulated blob rather than the newest.
            pending = self._hls_line_buffer.get(t.id, "") + data
            lines = re.split(r"[\r\n]", pending)
            self._hls_line_buffer[t.id] = lines.pop()
            for line in lines:
                info = parse_ffmpeg_progress(line, self._hls_duration.get(t.id, 0.0))
                if "duration_secs" in info:
                    self._hls_duration[t.id] = info["duration_secs"]
                if "time_secs" in info:
                    t.completed_bytes = int(info["time_secs"])
                    t.download_speed = 0
                    t.error = info.get("speed", "")
                    dur = self._hls_duration.get(t.id, 0.0)
                    if dur > 0:
                        t.total_bytes = int(dur)
                    self.task_changed.emit(t.id)

        def on_finished(exit_code, _exit_status):
            if self._hls_procs.get(t.id) is not proc:
                proc.deleteLater()
                self._cleanup_engine_work(run_work)
                return
            proc.deleteLater()
            self._hls_procs.pop(t.id, None)
            self._hls_duration.pop(t.id, None)
            self._hls_line_buffer.pop(t.id, None)
            stderr = self._hls_stderr.pop(t.id, "")
            work = self._hls_work.pop(t.id, None) or run_work
            if t.id not in self.tasks:
                self._cleanup_engine_work(work)
                return
            if exit_code == 0:
                try:
                    published, identity = publish_output(work, output_path, requested, return_identity=True)
                except (OSError, OutputPathError) as exc:
                    self._cleanup_engine_work(work)
                    t.status = "error"
                    t.error = f"Could not publish HLS output: {exc}"
                    t.finished_at = time.time()
                else:
                    t.filename = published.name
                    t.output_path = str(published)
                    t.output_identity = identity
                    t.status = "completed"
                    t.finished_at = time.time()
                    t.error = None
            else:
                self._cleanup_engine_work(work)
                t.status = "error"
                last_lines = "\n".join(stderr.splitlines()[-5:])
                t.error = last_lines or f"ffmpeg exited with code {exit_code}"
                hint = browser_login_failure_hint(exit_code, stderr)
                if hint:
                    t.error += "\n" + hint
                t.finished_at = time.time()
            self._persist(t)
            self.task_changed.emit(t.id)
            self._maybe_start_next()

        def on_error(err):
            # FailedToStart never emits finished; without this the task
            # would sit "active" forever.
            if err != QProcess.FailedToStart:
                return
            if self._hls_procs.get(t.id) is not proc:
                proc.deleteLater()
                self._cleanup_engine_work(run_work)
                return
            proc.deleteLater()
            self._hls_procs.pop(t.id, None)
            self._hls_duration.pop(t.id, None)
            self._hls_stderr.pop(t.id, None)
            work = self._hls_work.pop(t.id, None) or run_work
            self._cleanup_engine_work(work)
            if t.id not in self.tasks:
                return
            t.status = "error"
            t.error = f"{cmd[0]} failed to start"
            t.finished_at = time.time()
            self._persist(t)
            self.task_changed.emit(t.id)
            self._maybe_start_next()

        proc.readyReadStandardOutput.connect(on_read)
        proc.finished.connect(on_finished)
        proc.errorOccurred.connect(on_error)
        proc.start(cmd[0], cmd[1:])

    def _reusable_extractor_work(self, t: DownloadTask) -> WorkDirectory | None:
        candidate = self._extractor_work.get(t.id)
        if candidate is None or t.id not in self._extractor_paused_work:
            return None
        try:
            work_info = candidate.path.lstat()
            destination_info = candidate.destination.stat()
            if (stat.S_ISDIR(work_info.st_mode)
                    and stat.S_ISDIR(destination_info.st_mode)
                    and (work_info.st_dev, work_info.st_ino) == (candidate.device, candidate.inode)
                    and (destination_info.st_dev, destination_info.st_ino)
                    == (candidate.destination_device, candidate.destination_inode)
                    and os.path.realpath(t.out_dir) == str(candidate.destination)):
                return candidate
        except OSError:
            pass
        return None

    def _launch_extractor(self, t: DownloadTask) -> None:
        if (t.id in self._extractor_procs or t.id in self._extractor_pause_pending
                or self._extractor_shutdown):
            return
        try:
            source_address = self._media_engine_source_address(t)
        except netiface.NetworkInterfaceUnavailable as exc:
            self._fail_task(t.id, str(exc))
            return
        from .extractor import (
            FINAL_PATH_MARKER,
            MAX_PROGRESS_LINE,
            _is_media_page_url,
            parse_ytdlp_final_path,
            parse_ytdlp_progress,
            parse_ytdlp_title,
            resolve_ytdlp,
            video_title_stem,
            ytdlp_command,
            ytdlp_request_handlers,
        )

        executable = resolve_ytdlp() or "yt-dlp"
        if source_address:
            # Inspect synchronously at the launch boundary: optional handlers
            # can change without the binary changing, so cached/async results
            # cannot authorize this launch.
            handlers = ytdlp_request_handlers(executable)
            if not handlers or "requests" not in handlers:
                self._diag_task_failed(t, "media_ytdlp_unverified")
                self._fail_task(
                    t.id,
                    "Cove could not verify that yt-dlp binds all of its network requests to the selected "
                    'interface (its "requests" HTTP handler is missing or yt-dlp could not be inspected). '
                    'Update yt-dlp and its dependencies, or select "Any interface" under Settings → BitTorrent.',
                )
                return
        if t.audio_choice:
            from .hls import resolve_ffmpeg

            if not resolve_ffmpeg():
                # The engine would only notice after transferring everything.
                self._diag_task_failed(t, "audio_ffmpeg_missing")
                self._fail_task(t.id, _AUDIO_FFMPEG_MISSING)
                return

        video = t.source_type == SOURCE_VIDEO
        use_media_suffix = video or _is_media_page_url(t.url)
        # What an explicit choice promises the finished file to be; "" when Auto.
        extension = _chosen_extension(t.video_container, t.audio_choice)
        requested = t.filename or _video_placeholder(t.video_container, t.audio_choice)
        try:
            requested = validate_public_filename(requested)
        except OutputPathError as exc:
            self._fail_task(t.id, f"Could not prepare private output directory: {exc}")
            return
        isolated = sys.platform.startswith("linux")
        if isolated and not extractor_group.isolation_available():
            self._diag_task_failed(t, "extractor_isolation_unavailable")
            self._fail_task(t.id, _EXTRACTOR_ISOLATION_MESSAGE)
            return
        # Recheck ownership at the point of use after the launch gates.
        run_work = self._reusable_extractor_work(t)
        self._extractor_paused_work.discard(t.id)
        if run_work is not None and t.video_container and _final_output_present(run_work, t.video_container):
            # The previous run may have been stopped while writing that file, and
            # yt-dlp would call it finished. Do not reuse this directory: start in a
            # fresh private one and let the old one be retired and cleaned as usual.
            self._diag("extractor", "fresh_work_after_unfinished_output", "INFO", task_id=t.id)
            run_work = None

        if run_work is None:
            self._retire_extractor_run(t.id)
            try:
                os.makedirs(t.out_dir, exist_ok=True)
                run_work = create_work_directory(t.out_dir)
            except (OSError, OutputPathError) as exc:
                self._fail_task(t.id, f"Could not prepare private output directory: {exc}")
                return

        # An absolute -o overrides configured home/temp paths without changing
        # where relative config files live. yt-dlp expands variables once,
        # then interprets % fields, so dollars in the value stay literal.
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("COVE_YTDLP_WORK", str(run_work.path).replace("%", "%%"))
        cmd = ytdlp_command(
            t.url,
            os.path.join("${COVE_YTDLP_WORK}", f"{_EXTRACTOR_STEM}.%(ext)s"),
            executable=executable,
            source_address=source_address,
            print_title=video,
            cookies="" if video else t.cookies,
            referrer=t.referrer,
            user_agent=t.user_agent,
            **({"height": t.video_height} if t.video_height else {}),
            **({"container": t.video_container} if t.video_container else {}),
            **({"audio": t.audio_choice} if t.audio_choice else {}),
        )

        proc = QProcess(self)
        proc.setProcessEnvironment(environment)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        program, arguments = cmd[0], cmd[1:]
        if isolated:
            try:
                program, arguments = extractor_group.isolate(proc, program, arguments)
            except extractor_group.IsolationUnavailable:
                proc.deleteLater()
                self._extractor_work.pop(t.id, None)
                self._cleanup_engine_work(run_work, video=video)
                self._diag_task_failed(t, "extractor_isolation_unavailable")
                self._fail_task(t.id, _EXTRACTOR_ISOLATION_MESSAGE)
                return
        group = extractor_group.RunGroup() if isolated else None
        self._extractor_procs[t.id] = proc
        self._extractor_output[t.id] = ""
        self._extractor_work[t.id] = run_work
        self._extractor_final_path[t.id] = ""
        self._extractor_line_buffer[t.id] = ""
        title_seen = False
        unsupported_seen = False
        oversized_tail = None
        oversized_unsupported = False
        invalid_final_report = False
        combined = 0
        done = known_total = 0
        streams = {}

        def consume_line(line):
            nonlocal title_seen, combined, done, known_total, unsupported_seen
            # Exclude machine records before truncation can separate a path from its marker.
            if "__COVE_" not in line:
                if line:
                    if video and (oversized_unsupported or "Unsupported URL" in line):
                        unsupported_seen = True
                    self._extractor_output[t.id] = (self._extractor_output[t.id] + line + "\n")[-12000:]
                return
            if video and not title_seen:
                title = parse_ytdlp_title(line)
                if title is not None:
                    title_seen = True
                    t.filename = media_output_filename(
                        video_title_stem(title), f".{extension or 'mp4'}")
                    self.task_changed.emit(t.id)
                    return
            final_path = parse_ytdlp_final_path(line)
            if final_path:
                self._extractor_final_path[t.id] = final_path
                return
            info = parse_ytdlp_progress(line)
            if not info:
                return
            if "combined" in info:
                combined = info["combined"] or combined
            elif info["status"] in (PHASE_MERGING, PHASE_CONVERTING):
                t.phase = info["status"]
                t.download_speed = 0
            else:
                # Each stream starts at zero. Retain its last measurement exactly
                # once, including when yt-dlp repeats it in a finished record.
                name = info["filename"]
                previous, known, _ = streams.get(name, (0, 0, False))
                count = max(previous, info["downloaded_bytes"])
                exact = info["total_bytes"]
                estimate = info["total_bytes_estimate"]
                size = exact or (estimate if estimate > count else 0)
                next_done = done - previous + count
                next_total = known_total - known + size
                if max(next_done, next_total) >= 2**63:
                    return
                streams[name] = (count, size, bool(exact))
                done, known_total = next_done, next_total
                t.phase = ""
                t.download_speed = info["speed_bps"]
            # before_dl can report only the audio size when video uses HLS.
            # Use it as a lower bound only once every seen stream has an exact size.
            total = 0
            if streams and all(size for _, size, _ in streams.values()):
                total = known_total
                if all(is_exact for _, _, is_exact in streams.values()):
                    total = max(total, combined)
            t.total_bytes = total
            t.completed_bytes = min(done, total - 1) if total else done
            self.task_changed.emit(t.id)

        def on_read():
            nonlocal oversized_tail, oversized_unsupported, invalid_final_report
            if self._extractor_procs.get(t.id) is not proc:
                return
            data = proc.readAllStandardOutput().data().decode("utf-8", errors="replace")
            pending = self._extractor_line_buffer.get(t.id, "") + data
            lines = pending.replace("\r", "\n").split("\n")
            self._extractor_line_buffer[t.id] = ""
            for index, line in enumerate(lines):
                if self._extractor_procs.get(t.id) is not proc:
                    return
                complete = index < len(lines) - 1
                if oversized_tail is not None or len(line) > MAX_PROGRESS_LINE:
                    if oversized_tail is None and line.startswith(FINAL_PATH_MARKER):
                        invalid_final_report = True
                    # Keep enough overlap to see split markers. An empty tail
                    # discards the rest of a marked line, even after the marker rolls off.
                    if oversized_tail != "":
                        line = (oversized_tail or "") + line
                        # A later marker can still disqualify the whole line.
                        if video and "Unsupported URL" in line:
                            oversized_unsupported = True
                        oversized_tail = "" if "__COVE_" in line else line[-12000:]
                    if complete:
                        if oversized_tail:
                            consume_line(oversized_tail)
                        oversized_tail = None
                        oversized_unsupported = False
                elif complete:
                    consume_line(line)
                else:
                    self._extractor_line_buffer[t.id] = line

        def on_finished(exit_code, _exit_status):
            if self._extractor_procs.get(t.id) is not proc:
                proc.deleteLater()
                return
            on_read()
            if self._extractor_procs.get(t.id) is not proc:
                return
            pending = self._extractor_line_buffer.pop(t.id, "") or oversized_tail
            if pending:
                consume_line(pending)
                if self._extractor_procs.get(t.id) is not proc:
                    return
            if proc in self._extractor_groups:
                # The launcher is gone but its group is still owned (not yet seen empty): a
                # writer may remain. Decide nothing about the directory until it is settled.
                self._group_settled(proc, group, lambda confirmed: conclude(exit_code, confirmed))
                return
            conclude(exit_code, True)

        def conclude(exit_code, confirmed):
            if self._extractor_procs.get(t.id) is not proc:
                return  # a stop took over while the group settled
            proc.deleteLater()
            self._extractor_procs.pop(t.id, None)
            self._extractor_pause_pending.pop(t.id, None)
            self._extractor_paused_work.discard(t.id)
            output = self._extractor_output.pop(t.id, "")
            reported = self._extractor_final_path.pop(t.id, "")
            work = self._extractor_work.pop(t.id, None) or run_work
            if t.id not in self.tasks:
                if confirmed:
                    self._cleanup_engine_work(work, video=video)
                return
            if not confirmed:
                # A writer may still own the directory: keep it, publish nothing, say so.
                self._diag("extractor", "run_unsettled", "WARNING", task_id=t.id)
                self._diag_task_failed(t, "extractor_unsettled")
                t.status = "error"
                t.error = _EXTRACTOR_UNSETTLED_MESSAGE
                t.finished_at = time.time()
            elif exit_code == 0:
                self._diag("extractor.publish", "publish_begin", "INFO",
                           task_id=t.id, engine="yt-dlp",
                           reported=bool(reported) or invalid_final_report)
                try:
                    if invalid_final_report:
                        raise OutputPathError("Extractor final path report exceeded the line limit")
                    published, identity, published_size = self._publish_extractor_output(
                        work, reported, t.filename if video else requested,
                        use_media_suffix=use_media_suffix, video=video,
                        container=extension if video else "",
                    )
                except (OSError, OutputPathError) as exc:
                    t.completed_bytes = t.total_bytes = 0
                    self._diag_engine_work_shape(t, work, reported)
                    self._diag_engine_output_rejected(t, reported, work, exc)
                    if not video:
                        self._cleanup_engine_work(work, task_id=t.id)
                    t.status = "error"
                    if t.audio_choice and isinstance(exc, (_WrongContainerError, _UnplayableVideoError)):
                        t.error = _audio_conversion_message(extension)
                    elif t.audio_choice:
                        t.error = "Could not publish the downloaded audio."
                    elif isinstance(exc, _WrongContainerError):
                        t.error = _video_conversion_message(t.video_container)
                    elif isinstance(exc, _UnplayableVideoError):
                        t.error = "The address did not give a playable video file."
                    elif video:
                        t.error = "Could not publish the downloaded video."
                    else:
                        t.error = f"Could not publish extractor output: {exc}"
                    t.finished_at = time.time()
                    self._diag_task_failed(t, "extractor_publish_failed")
                else:
                    t.filename = published.name
                    t.output_path = str(published)
                    t.output_identity = identity
                    t.status = "completed"
                    t.finished_at = time.time()
                    t.total_bytes = t.completed_bytes = published_size
                    t.error = None
                    self._diag("extractor.publish", "publish_success", "INFO",
                               task_id=t.id, engine="yt-dlp",
                               ext=os.path.splitext(published.name)[1].lower() or None)
                    self._diag("queue", "task_completed", "INFO", task_id=t.id,
                               backend=t.backend)
                if video and t.status == "error":
                    # A cleanup failure must not inherit the publication error as its context.
                    self._cleanup_engine_work(work, task_id=t.id, video=True)
            else:
                self._cleanup_engine_work(work, video=video)
                t.status = "error"
                unsupported = unsupported_seen if video else "Unsupported URL" in output
                if video:
                    self._diag_task_failed(t, "video_unsupported" if unsupported else "video_failed")
                if source_address and exit_code == 101:
                    t.error = (
                        "Live streams are not supported through a specific network interface. "
                        'Select "Any interface" under Settings → BitTorrent, or use another source.'
                    )
                elif source_address and exit_code == 2 and "no such option" in output.lower():
                    t.error = (
                        "This yt-dlp is too old to bind to a specific network interface. "
                        'Update yt-dlp or select "Any interface" under Settings → BitTorrent.'
                    )
                else:
                    if t.audio_choice:
                        t.error = _NO_AUDIO if unsupported else _audio_failure_message(extension, output, exit_code)
                    elif video and (t.video_height or t.video_container) and (
                        "Requested format is not available" in output
                    ):
                        t.error = _video_unavailable_message(t.video_height, t.video_container)
                    elif video and t.video_container and "Postprocessing" in output:
                        t.error = _video_conversion_message(t.video_container)
                    elif video:
                        t.error = (
                            "No downloadable video was found at this address." if unsupported else
                            f"The video could not be downloaded (yt-dlp exit code {exit_code}). "
                            "The site may require sign-in or block downloads."
                        )
                    else:
                        t.error = "\n".join(output.splitlines()[-5:]) or f"yt-dlp exited with code {exit_code}"
                    if source_address and "Requested format is not available" in output:
                        t.error += (
                            "\nOnly direct HTTP formats are available through a specific network interface. "
                            'Select "Any interface" under Settings → BitTorrent, or use another source.'
                        )
                    if source_address and unsupported:
                        t.error += "\n" + _MEDIA_URL_UNSUPPORTED_MESSAGE
                t.finished_at = time.time()
            t.phase = ""
            t.download_speed = 0
            self._persist(t)
            self.task_changed.emit(t.id)
            self._maybe_start_next()

        def on_error(err):
            # FailedToStart never emits finished; without this the task
            # would sit "active" forever.
            if err != QProcess.FailedToStart:
                return
            if self._extractor_procs.get(t.id) is not proc:
                proc.deleteLater()
                return
            proc.deleteLater()
            self._extractor_procs.pop(t.id, None)
            self._extractor_pause_pending.pop(t.id, None)
            self._extractor_paused_work.discard(t.id)
            self._extractor_output.pop(t.id, None)
            self._extractor_final_path.pop(t.id, None)
            self._extractor_line_buffer.pop(t.id, None)
            work = self._extractor_work.pop(t.id, None) or run_work
            self._cleanup_engine_work(work, video=video)
            if t.id not in self.tasks:
                return
            t.phase = ""
            t.download_speed = 0
            t.status = "error"
            t.error = f"{cmd[0]} failed to start"
            t.finished_at = time.time()
            self._persist(t)
            self.task_changed.emit(t.id)
            self._maybe_start_next()

        if group is not None:
            def launcher_ended(*_args) -> None:
                # Fact 2: the launcher is reaped. If its group is already empty nothing is
                # left to own; otherwise the record stays for a later settlement or quit.
                group.exited = True
                if group.probe() is True:
                    self._extractor_groups.pop(proc, None)

            def launch_failed(err) -> None:
                # Qt's own report that the program never ran: nothing was ever in the group.
                if err == QProcess.FailedToStart:
                    group.exited = group.empty = True
                    self._extractor_groups.pop(proc, None)

            proc.finished.connect(launcher_ended)
            proc.errorOccurred.connect(launch_failed)
        proc.readyReadStandardOutput.connect(on_read)
        proc.finished.connect(on_finished)
        proc.errorOccurred.connect(on_error)
        proc.start(program, arguments)
        if group is not None:
            group.adopt(proc)
            if group.pgid and not group.empty:  # no PID, or already reported FailedToStart: nothing to own
                self._extractor_groups[proc] = group

    def _launch(self, t: DownloadTask) -> None:
        if t.id in self._extractor_procs or t.id in self._extractor_pause_pending:
            return
        if not self._gofile_live(t):
            return
        if self._aria2_admission != "open" and self._aria2_bound(t):
            if self._aria2_admission == "failed":
                self._fail_for_startup(t)
            return
        if self._refuse_unreconciled_torrent_retry(t):
            return
        if (
            t.id in self._publishing or t.id in self._removing
            or self._add_in_flight(t.id)
        ):
            return
        if t.status == "error" and t.source_type == SOURCE_VIDEO:
            t.filename = _video_placeholder(t.video_container, t.audio_choice)
        t.status = "active"
        t.error = None
        # Every fresh attempt - a retry, a force-start, a resume that has to
        # relaunch - passes through here, and starts its progress over. An
        # aria2 unpause continues the same attempt and does not come this way,
        # so resuming a transfer keeps what it has already shown.
        #
        # ffmpeg and yt-dlp state an absolute position on their own first
        # progress line, and nothing else writes their count. Until that line
        # arrives - seconds, while ffmpeg probes a manifest or yt-dlp resolves
        # a page - the failed attempt's count is all the row has, and the
        # task_changed below puts it straight back on screen. Clearing the
        # anchor as well as the display memory stops the row advertising a
        # percentage no running process stands behind. aria2 tasks keep
        # theirs: their gid already tells the attempts apart, and a status
        # poll corrects the count inside one poll period.
        if t.backend == "yt-dlp":
            t.total_bytes = 0
            t.phase = PHASE_PREPARING
        if t.backend in ("ffmpeg", "yt-dlp"):
            t.completed_bytes = 0
            t.download_speed = 0
            t.last_status_at = 0.0
        t.reset_display_progress()
        # Any previously generated debrid link has expired by now; a fresh
        # one is resolved from t.url below.
        browser_gofile = (t.source_type == SOURCE_GOFILE_BROWSER
                         or (t.source_type == SOURCE_PLAIN and gofile.is_delivery_url(t.url)))
        t.clear_debrid()
        if browser_gofile:
            t.backend = "aria2"
        try:
            self._persist(t)
        except Exception:
            # Nothing was dispatched yet: keep the row queued, without a phantom active slot.
            if t.phase == PHASE_PREPARING:
                t.phase = ""
            t.status = "queued"
            self.task_changed.emit(t.id)
            raise
        self.task_changed.emit(t.id)
        self._diag("queue", "task_launched", "INFO", task_id=t.id,
                   backend=t.backend, source_type=t.source_type)
        if t.backend == "ffmpeg":
            self._launch_hls(t)
            return
        if t.backend == "yt-dlp":
            self._launch_extractor(t)
            return
        if t.source_type == SOURCE_TORRENT:
            self._launch_torrent(t)
            return
        # An account-bound provider share link would otherwise "succeed" by
        # saving the provider's forbidden HTML page as the file. Fail the
        # task instead so the row carries a reason the user can act on.
        #
        # A materialised torrent file row is the one exception: its URL is
        # an account-bound provider link *by construction*, issued to this
        # user's own account and unlocked through the API below. The bypass
        # is keyed on source_type, which only Cove's own materialisation
        # sets — a pasted share link still lands in the branch below.
        delivery = t.source_type == SOURCE_PLAIN and gofile.is_delivery_url(t.url)
        share_reason = (
            "" if delivery or t.source_type in (SOURCE_TORRENT_FILE, SOURCE_DEBRID_FILE)
            else debrid.share_link_reason(t.url, self.settings)
        )
        from .fuckingfast import share_link_reason as browser_share_reason
        browser_reason = browser_share_reason(t.url) if t.source_type == SOURCE_PLAIN else ""
        gofile_reason = (gofile.INTAKE_MESSAGE
                         if t.source_type == SOURCE_PLAIN and gofile.is_share_url(t.url) else "")
        share_reason = browser_reason or gofile_reason or share_reason
        if delivery:
            try:
                self._require_gofile_cookie()
            except gofile.GofileError as exc:
                share_reason = exc.user_message
        if share_reason:
            facts = diagnostics.url_facts(t.url)
            if gofile_reason:
                self._diag("gofile", "share_link_rejected", "WARNING", task_id=t.id,
                           classification=facts["classification"])
            elif browser_reason:
                self._diag("browser_fetch", "share_link_rejected", "WARNING", task_id=t.id,
                           classification=facts["classification"])
            else:
                self._diag(
                    "debrid", "share_link_rejected", "WARNING", task_id=t.id,
                    host=facts["host"], route=facts["route"],
                    provider=facts["provider"] or "unknown",
                    classification=facts["classification"],
                    resolver="unsupported_share_link",
                    **self._debrid_credential_facts(),
                )
            t.status = "error"
            t.error = share_reason
            t.finished_at = time.time()
            self._diag_task_failed(t, "share_link_rejected")
            self._persist(t)
            self.task_changed.emit(t.id)
            self._maybe_start_next()
            return
        try:
            work = self._prepare_aria2_work(t)
        except (OutputPathError, OSError) as exc:
            t.status = "error"
            t.error = str(exc)
            self._persist(t)
            self.task_changed.emit(t.id)
            self._maybe_start_next()
            return
        t.aria2_filename = t.filename
        launch = self._begin_aria2_launch(t)
        identity = launch["gid"]

        def on_done(gid: str, tid: int = t.id) -> None:
            if not isinstance(gid, str) or not gid:
                self._on_aria2_add_failed(tid, launch, "aria2 returned no download identity")
                return
            pending = self._take_aria2_launch(tid, launch)
            tt = self.tasks.get(tid)
            if pending is None or tt is None:
                return
            # Record our own gid immediately (before any remove/pause branch)
            # so the external-download poll never re-adopts it.
            self._seen_gids.add(gid)
            self._unreconciled.discard(tid)

            tt.gid = gid
            tt.launch_gid = ""  # The returned gid now owns this operation.
            entry = self._removing.get(tid)
            if entry is not None:
                entry["gid"] = gid
                entry["pause"] = bool(pending.get("pause") or tt.status == "paused")
                self._persist(tt)
                self.task_changed.emit(tid)
                self._start_removal(tid)
                return

            if pending.get("pause") or tt.status == "paused":
                # User paused before gid landed (or stop_queue's pause_all
                # already ran and marked it) — local state is already
                # "paused"; tell aria2 to actually pause the download.
                self._spawn(self.rpc.pause, gid)
                self._persist(tt)
                self._maybe_start_next()
                return

            if not self._running or not self._scheduler_allows:
                # stop_queue/scheduler sent pause_all while add_uri was in
                # flight; that couldn't see this gid, so pause it now and
                # mark it auto-paused so start_queue resumes it.
                tt.status = "paused"
                self._auto_paused.add(tid)
                self._spawn(self.rpc.pause, gid)
                self._persist(tt)
                self.task_changed.emit(tid)
                return

            self._persist(tt)
            self.task_changed.emit(tid)

        def on_fail(msg: str, tid: int = t.id) -> None:
            self._on_aria2_add_failed(tid, launch, msg)

        is_http = t.url.startswith("http://") or t.url.startswith("https://")
        # _probe_and_add is the only off-GUI-thread path that can do network
        # work, so debrid resolution has to route through it too — otherwise
        # turning off intelligent segments would silently disable debrid.
        # A torrent file row always needs the worker: its stored link has to
        # be unlocked before aria2 can be handed anything.
        needs_worker = (
            self.settings.intelligent_segments
            or self._debrid_enabled()
            or t.source_type in (SOURCE_TORRENT_FILE, SOURCE_DEBRID_FILE, SOURCE_GOFILE_FILE, SOURCE_GOFILE_BROWSER)
        )
        if t.source_type == SOURCE_GOFILE_BROWSER or (is_http and needs_worker):
            self._spawn(
                self._probe_and_add,
                t,
                on_done=on_done,
                on_fail=on_fail,
            )
        else:
            self._spawn(
                self.rpc.add_uri,
                [t.url],
                str(work.path),
                t.connections,
                t.speed_limit_kbps,
                t.filename,
                gid=identity,
                on_done=on_done,
                on_fail=on_fail,
            )

    @staticmethod
    def _compute_segments(supports_range: bool, content_length: int, max_conn: int) -> int:
        if not supports_range:
            return 1
        if content_length < 1_048_576:
            return 1
        if content_length < 10_485_760:
            return min(4, max_conn)
        if content_length < 104_857_600:
            return min(8, max_conn)
        return max_conn

    def _debrid_enabled(self) -> bool:
        return debrid.is_enabled(self.settings)

    def _bound_session(self):
        """requests.Session for the debrid/probe calls aria2 never sees.

        Lazily built and cached: the interface setting only takes effect on
        restart (see Settings), so there is no need to rebuild this per
        call. Bound to the same interface aria2 is launched with, so a VPN
        binding covers this traffic too, not only aria2-managed downloads.
        """
        if getattr(self, "_debrid_session", None) is None:
            self._debrid_session = netiface.bound_requests_session(
                str(getattr(self.settings, "torrent_network_interface", "") or "")
            )
        return self._debrid_session

    def _require_gofile_cookie(self) -> None:
        """Fail closed unless aria2 provably holds the current Gofile token.

        The token reaches aria2 only through a cookie jar the daemon loaded at
        its own startup, where aria2 scopes it to HTTPS Gofile hosts. An
        engine Cove did not start cannot be shown to do that, and one that
        started with a different token would send the wrong cookie. Neither
        is repaired here: restarting aria2 would disturb running transfers.
        """
        token = gofile._token(self.settings)
        provider = getattr(self.rpc, "gofile_cookie_fingerprint", None)
        held = provider() if callable(provider) else None
        if held is None:
            raise gofile.GofileError("cookie_external", gofile.COOKIE_EXTERNAL)
        if held != gofile.token_fingerprint(token):
            raise gofile.GofileError("cookie_stale", gofile.COOKIE_RESTART)

    def _resolve_debrid(self, t: DownloadTask) -> str:
        """Swap the original hoster URL for a provider node URL, if any.

        Returns the URL aria2 should actually fetch. Raises DebridError
        when a configured provider should have handled the link but
        couldn't — that reaches the user through the normal task-failure
        path rather than being papered over with a direct download.

        Runs on a QThreadPool worker; never call it from the GUI thread.
        """
        if t.source_type == SOURCE_GOFILE_BROWSER:
            t.resolved_url = self._gofile_target(t)
            return t.resolved_url
        if t.source_type == SOURCE_PLAIN and gofile.is_delivery_url(t.url):
            self._require_gofile_cookie()
            return t.url
        if t.source_type == SOURCE_GOFILE_FILE:
            # The stored URL only names the file. Its download link is
            # fetched, proven to serve file bytes, and used for this launch.
            ref = gofile.parse_file_ref(t.url)
            if ref is None:
                raise gofile.GofileError("bad_identity", gofile.BAD_LISTING)
            self._require_gofile_cookie()
            result = gofile.resolve_file(
                ref[0], ref[1], t.filename or "", self.settings,
                session=self._bound_session(),
            )
            t.resolved_url = result.url
            t.debrid_provider = "gofile"
            t.expected_size = result.size
            if result.size > 0:
                t.total_bytes = result.size
            return result.url
        if t.source_type in (SOURCE_TORRENT_FILE, SOURCE_DEBRID_FILE):
            if (
                t.source_type == SOURCE_TORRENT_FILE
                and t.debrid_route == debrid.TORBOX
                and t.debrid_item_id
                and t.debrid_file_id
                and debrid.TORBOX_FEATURE_AVAILABLE
            ):
                # TorBox has no account-bound per-file link to unlock: the
                # persisted identity is the item/file ID pair, and every
                # launch asks requestdl for a fresh delivery URL from them.
                # t.url (the synthetic https reference) is left untouched.
                #
                # The availability-gate check keeps this authoritative,
                # matching the pinned TorBox hoster branch below: with the
                # gate off, a row materialised during earlier development
                # testing must not silently keep calling into a hidden,
                # unsupported provider.
                token = getattr(self.settings, "torbox_api_token", "")
                download = debrid.torbox_refresh_torrent_file(
                    t.debrid_item_id, t.debrid_file_id, token,
                    session=self._bound_session(),
                )
                t.resolved_url = download
                t.debrid_provider = debrid.TORBOX
                return download
            # The persisted URL is the provider's stable account-bound link
            # for this file. It is not fetchable as-is and is not a hoster
            # link either, so it bypasses both the share-link guard and the
            # provider-domain exclusion and goes straight to the provider
            # that issued it. t.url is left untouched: the generated node
            # URL expires, this link doesn't.
            try:
                result = debrid.unlock_torrent_file(
                    t.url, t.debrid_route, self.settings,
                    session=self._bound_session(),
                )
            except (ValueError, OverflowError):
                if t.source_type != SOURCE_DEBRID_FILE:
                    raise
                raise debrid._mega_error(debrid._MEGA_BAD_LIST) from None
            # Unlock metadata is independent of the earlier folder listing.
            # Validate before mutating the task or allowing an aria2 add.
            filesize = (debrid._mega_filesize(result.filesize)
                        if t.source_type == SOURCE_DEBRID_FILE else result.filesize)
            t.resolved_url = result.download
            t.debrid_provider = result.provider
            if t.source_type == SOURCE_DEBRID_FILE:
                t.debrid_max_chunks = result.max_chunks
            if filesize > 0:
                t.total_bytes = filesize
            return result.download
        if (
            t.source_type == SOURCE_PLAIN
            and t.debrid_route == debrid.TORBOX
            and t.debrid_item_id
            and debrid.TORBOX_FEATURE_AVAILABLE
        ):
            # Pinned to a TorBox web-download item from an earlier launch:
            # reuse/refresh it instead of asking resolve() to create
            # another one. A missing remote item soft-recreates once inside
            # torbox_refresh_web_download and comes back with a replacement
            # item_id, which is persisted here exactly like the original.
            #
            # The availability-gate check keeps this authoritative: with the
            # gate off (the shipped T1 default), a row pinned during earlier
            # development testing falls through to the branches below
            # instead of calling into a hidden, unsupported provider.
            result = debrid.torbox_refresh_web_download(
                t.debrid_item_id, t.url, self.settings,
                session=self._bound_session(),
            )
            t.resolved_url = result.download
            t.debrid_provider = result.provider
            if result.item_id:
                t.debrid_item_id = result.item_id
            if not t.filename and result.filename:
                t.filename = result.filename
            if result.filesize > 0:
                t.total_bytes = result.filesize
            return result.download
        if not self._debrid_enabled():
            return t.url
        result = debrid.resolve(t.url, self.settings, session=self._bound_session())
        if result is None:
            return t.url
        # t.url stays the original hoster link: it is the task's identity,
        # it is what gets persisted, and it is what a later relaunch
        # re-resolves. Only the transient fields learn about the node URL.
        t.resolved_url = result.download
        t.debrid_provider = result.provider
        if result.provider == debrid.TORBOX and result.item_id:
            # First-time TorBox hoster success: pin this task to the
            # created item so a retry/restart reuses it instead of creating
            # another one. t.url (the original hoster link) is untouched.
            t.debrid_route = debrid.TORBOX
            t.debrid_item_id = result.item_id
            t.debrid_file_id = ""
        if not t.filename and result.filename:
            # Empty means nobody chose a name: add_url stores None unless the
            # user (or the extension) explicitly supplied one, so a non-empty
            # filename here is always an explicit choice and is left alone.
            t.filename = result.filename
        if result.filesize > 0:
            t.total_bytes = result.filesize
        return result.download

    def _probe_and_add(self, t: DownloadTask) -> str:
        # Launch prepared/persisted staging on the main thread. The probe may
        # only revalidate that reference, never create directories or write DB.
        work = adopt_work_directory(t.out_dir, t.work_dir)
        target = self._resolve_debrid(t)
        requested = t.filename  # Resolution can supply the admission filename.
        t.aria2_filename = requested
        probed = False
        supports_range = False
        content_length = 0
        # A provider that reported a size has already told us everything the
        # probe would; skip it rather than send the node URL a second time.
        if (not (t.resolved_url and t.total_bytes > 0) and t.source_type not in (SOURCE_GOFILE_FILE, SOURCE_GOFILE_BROWSER)
                and not gofile.is_delivery_url(t.url)):
            try:
                resp = self._bound_session().head(target, timeout=5, allow_redirects=True)
                if resp.ok:
                    probed = True
                    supports_range = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
                    try:
                        content_length = int(resp.headers.get("Content-Length", 0))
                    except (TypeError, ValueError):
                        content_length = 0
            except Exception:
                pass
        if probed:
            segments = self._compute_segments(supports_range, content_length, t.connections)
        else:
            segments = t.connections
        if t.source_type == SOURCE_DEBRID_FILE and t.debrid_max_chunks > 0:
            segments = min(segments, t.debrid_max_chunks)
        t.segments = segments
        # Seed the progress denominator so the bar moves before aria2's first
        # status poll. Never overwrite a size the provider or user already set.
        if content_length > 0 and t.total_bytes <= 0:
            t.total_bytes = content_length
        if requested:
            # Windows only: a sparse file stops NTFS zero-filling a multi-GB
            # segmented download, which would block aria2. An existing file
            # (a resume) is left alone.
            precreate_sparse_output(work, requested)
        gid = self.rpc.add_uri(
            [target], str(work.path), segments,
            t.speed_limit_kbps, requested,
            gid=t.launch_gid or None,
            **({"options": {"no-proxy": "127.0.0.1"}} if t.source_type == SOURCE_GOFILE_BROWSER else {}),
        )
        # Runs on the probe worker thread; DiagLogger.emit is thread safe.
        # Host class and segment count only - never the URL handed to aria2.
        self._diag("aria2", "add", "INFO", task_id=t.id, gid=gid,
                   segments=segments,
                   target=diagnostics.url_facts(target)["classification"],
                   provider=t.debrid_provider or None)
        return gid

    def _on_unpause_failed(
        self, tid: int, msg: str, gen: int | None = None, gid: str | None = None
    ) -> None:
        """Recover a task whose unpause aria2 refused, by relaunching it.

        This is destructive - it drops the gid and requeues - so it must only
        ever run for the command it belongs to. A failure arriving after the
        user has paused again, or after a retry replaced the gid, would
        otherwise detach and restart a task nobody asked to restart.
        """
        t = self.tasks.get(tid)
        if not t:
            return
        if gen is not None:
            # Ends this command's flight either way, so convergence stops
            # waiting on it even when the recovery below is declined.
            self._note_resolved(tid, gen)
        if gid is not None and t.gid != gid:
            return
        if tid in self._removing:
            return
        if gen is not None and gid is not None and self._desired_for(tid, gid) is not False:
            # The user has asked for something else since - possibly a pause
            # held behind this very command. Relaunching is destructive, so it
            # only ever runs for a resume that is still wanted; releasing the
            # newer wish is the right recovery instead.
            self._converge(tid, gid)
            return
        if t.gid:
            # Clean the dead download out of aria2 before relaunching, or
            # it lingers there and can be re-adopted as an "external" one.
            self._spawn(self.rpc.remove, t.gid, on_fail=lambda *_: None)
        t.gid = None
        t.status = "queued"
        t.error = None
        self._persist(t)
        self.task_changed.emit(tid)
        self._maybe_start_next()

    def _mark_paused(self, tid: int) -> None:
        t = self.tasks.get(tid)
        if not t:
            return
        t.status = "paused"
        self._persist(t)
        self.task_changed.emit(tid)
        if t.backend == "yt-dlp":
            if self._publication_shutdown:
                return
            if tid in self._auto_paused and self._running and self._scheduler_allows:
                self._auto_paused.discard(tid)
                return self.resume(tid)
        self._maybe_start_next()

    def _mark_all_active_paused(self) -> None:
        for t in self.tasks.values():
            # A task whose cancellation is in flight was excluded from the
            # pause_all itself, so recording it as paused would describe a
            # backend state nothing ever asked for. If the removal is refused,
            # _restore_removal asserts its state explicitly instead.
            if (t.id in self._removing or t.id in self._extractor_pause_pending
                    or t.id in self._extractor_procs):
                continue
            if t.status == "active":
                t.status = "paused"
                self._persist(t)
                self.task_changed.emit(t.id)

    def _poll_active(self) -> None:
        active = [t for t in self.tasks.values() if t.status in {"active", "paused"} and t.gid]
        if not active:
            return
        for t in active:
            # One status request per task at a time. The timer fires on a
            # fixed period rather than on the previous answer, so an unguarded
            # poll of a busy or slow daemon puts two tellStatus calls for one
            # gid on the pool at once. They sample aria2 in whatever order
            # they reach it - which is not the order they were submitted in -
            # so the older snapshot can land last and walk the task's byte
            # count backwards. Ordering two concurrent answers after the fact
            # is guesswork; not making the second call is not.
            if t.id in self._removing or t.id in self._polling or t.id in self._publishing:
                continue
            self._polling.add(t.id)
            self._spawn(
                self.rpc.tell_status,
                t.gid,
                on_done=lambda status, tid=t.id, gid=t.gid: self._on_poll_status(
                    tid, gid, status
                ),
                on_fail=lambda *_, tid=t.id: self._polling.discard(tid),
            )

    def _on_poll_status(self, tid: int, gid: str, status: dict) -> None:
        """Apply a poll result only if it still describes the live transfer.

        A retry replaces a task's gid while a tellStatus for the old one may
        still be in flight. The answer is addressed to the task by id, so
        without this check the old transfer's progress, error or completion
        would be written onto its replacement.

        Freeing the slot is unconditional and comes first: _spawn always ends
        in exactly one of done or failed, so every task added to _polling is
        removed from it, whatever the answer turns out to say.
        """
        self._polling.discard(tid)
        t = self.tasks.get(tid)
        if t is None or t.gid != gid:
            return
        self._apply_status(tid, status)

    def _apply_status(self, tid: int, status: dict) -> None:
        t = self.tasks.get(tid)
        if not t:
            return
        if tid in self._removing or tid in self._publishing:
            # Cancellation is already in flight. Completing, failing or
            # cleaning up here would act on a task that is on its way out.
            return
        if t.source_type == SOURCE_GOFILE_BROWSER:
            if t.status in ("completed", "error") or not self._gofile_live(t):
                return
        is_torrent = t.source_type == SOURCE_TORRENT
        if is_torrent:
            # The metadata gid completing is a transition, not a finished
            # download, so this has to run before anything below can read
            # status == "complete" as success.
            if self._on_torrent_metadata(t, status):
                return
            self._apply_torrent_status(t, status)
        try:
            # aria2 reports totalLength=0 until it has read the response
            # headers, and permanently for servers that send no length.
            # Overwriting unconditionally wiped out a size seeded from the
            # debrid provider or the HEAD probe, leaving the progress bar
            # stuck at 0%.
            total = int(status.get("totalLength", 0))
            if total > 0:
                t.total_bytes = total
            t.completed_bytes = int(status.get("completedLength", 0))
            t.download_speed = int(status.get("downloadSpeed", 0))
            t.last_status_at = time.time()
        except (TypeError, ValueError):
            pass
        t.bitfield = status.get("bitfield", "")
        t.num_pieces = int(status.get("numPieces", 0) or 0)
        files = status.get("files") or []
        if files and not t.filename and not is_torrent:
            path = files[0].get("path") or ""
            if path:
                from pathlib import Path
                work = self._adopt_task_work(t)
                if work:
                    try:
                        t.filename = validate_public_filename(validate_engine_output(work, path).name)
                    except (OutputPathError, OSError):
                        pass
                elif not t.work_dir:
                    # External rows remain display-only, with no ownership.
                    t.filename = Path(path).name
        a2_status = status.get("status")
        if a2_status == "complete":
            if t.status == "completed":
                return
            if t.source_type == SOURCE_GOFILE_BROWSER and not t.work_dir:
                from .gofile_relay import TRANSFER_FAILED
                t.status, t.error = "error", TRANSFER_FAILED
                self._persist(t)
                self.task_changed.emit(tid)
                return
            if not is_torrent and t.work_dir:
                self._publish_aria2_output(t, files[0].get("path", "") if files else "")
                return
            t.status = "completed"
            t.finished_at = time.time()
            t.clear_debrid()
            self._diag("aria2", "final_success", "INFO", task_id=tid, gid=t.gid)
            self._diag("queue", "task_completed", "INFO", task_id=tid,
                       backend=t.backend)
            self._persist(t)
            self.task_changed.emit(tid)
            self._maybe_start_next()
        elif a2_status == "error":
            t.status = "error"
            if t.source_type == SOURCE_GOFILE_BROWSER:
                from .gofile_relay import TRANSFER_FAILED
                t.error = TRANSFER_FAILED
            elif is_torrent:
                # Never aria2's own text for a torrent: see TORRENT_ARIA2_FAILED.
                t.error = _torrent_error_text(status.get("errorCode"))
            else:
                t.error = status.get("errorMessage") or f"aria2 error {status.get('errorCode')}"
            t.finished_at = time.time()
            t.clear_debrid()
            # aria2's own error code and message: no URL, no command line.
            self._diag("aria2", "final_error", "ERROR", task_id=tid, gid=t.gid,
                       code=None if t.source_type == SOURCE_GOFILE_BROWSER else status.get("errorCode"),
                       message=t.error if t.source_type == SOURCE_GOFILE_BROWSER else status.get("errorMessage"))
            self._diag_task_failed(t, "aria2_error")
            self._persist(t)
            self.task_changed.emit(tid)
            self._maybe_start_next()
        else:
            # Progress-only update. Don't let poll responses overwrite local
            # pause/active intent — Cove drives those transitions via explicit
            # RPC calls and waits for the on_done callback.
            self.task_changed.emit(tid)

    def _task_path(self, t: DownloadTask):
        # Display/duplicate routing only. NEVER removal authority.
        if not t.filename:
            return None
        from pathlib import Path
        return Path(t.out_dir) / t.filename

    def _adopt_task_work(self, t: DownloadTask) -> WorkDirectory | None:
        if not t.work_dir:
            return None
        try:
            return adopt_work_directory(t.out_dir, t.work_dir)
        except (OutputPathError, OSError):
            return None

    def _prepare_aria2_work(self, t: DownloadTask) -> WorkDirectory:
        work = self._adopt_task_work(t)
        if work is None:
            os.makedirs(t.out_dir, exist_ok=True)
            work = create_work_directory(t.out_dir)
            t.work_dir = str(work.path)
        self._persist(t)  # Durable BEFORE add_uri, including probe admission.
        return work

    def _owned_cleanup(self, t: DownloadTask):
        work = self._adopt_task_work(t)
        if work:
            return lambda: self._cleanup_engine_work(work)
        # A requested name and an engine path are never publication evidence.
        if not t.output_path or t.output_identity is None:
            return None
        from pathlib import Path
        path = Path(t.output_path)
        destination, identity = t.out_dir, t.output_identity

        def cleanup():
            try:
                root = Path(destination).resolve(strict=True)
                if path.parent != root:
                    return  # Publications are direct children of the resolved destination.
                if (os.unlink in os.supports_dir_fd and os.stat in os.supports_dir_fd
                        and os.stat in os.supports_follow_symlinks
                        and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")):
                    expected = root.stat()
                    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        pinned = os.fstat(fd)
                        if (pinned.st_dev, pinned.st_ino) != (expected.st_dev, expected.st_ino):
                            return
                        current = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                        if stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == identity:
                            # Pinning prevents ancestor redirection; a leaf swap
                            # between this stat and unlink remains a POSIX race.
                            os.unlink(path.name, dir_fd=fd)
                    finally:
                        os.close(fd)
                elif _within(destination, str(path)):
                    # Platforms without dir_fd retain pathname/ancestor races.
                    current = path.lstat()
                    if stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == identity:
                        path.unlink()
            except OSError:
                pass
        return cleanup

    def _publish_aria2_output(self, t: DownloadTask, reported: str) -> None:
        tid, gid = t.id, t.gid
        flight = {"done": threading.Event()}
        self._publishing[tid] = flight
        destination, work_path = t.out_dir, t.work_dir
        requested = t.aria2_filename
        # Gofile rows only: other sources keep exactly the behaviour they had,
        # including legitimately downloading an HTML file.
        guarded = (t.source_type in (SOURCE_GOFILE_FILE, SOURCE_GOFILE_BROWSER)
                   or (t.source_type == SOURCE_PLAIN and gofile.is_delivery_url(t.url)))
        verify_name = (t.filename or requested or "") if t.source_type == SOURCE_GOFILE_FILE else ""
        verify = (t.expected_size, verify_name) if guarded else None
        browser_guard = t.source_type == SOURCE_GOFILE_BROWSER

        def publish():
            # Filesystem work only. No task state or Qt objects on this worker.
            try:
                work = adopt_work_directory(destination, work_path)
                source = validate_engine_output(work, reported)
                if verify is not None:
                    try:
                        gofile.verify_download(source, verify[0], verify[1],
                                              **({"browser": True} if browser_guard else {}))
                    except gofile.GofileError:
                        # Never leave the bad bytes for a retry to "resume".
                        for stray in (str(source), f"{source}.aria2"):
                            try:
                                os.unlink(stray)
                            except OSError:
                                pass
                        raise
                flight["result"] = publish_output(work, source, requested or source.name,
                                                 allow_copy=True, return_identity=True)
                return flight["result"]
            except Exception as exc:
                if browser_guard:
                    from .gofile_relay import TRANSFER_FAILED
                    flight["error"] = TRANSFER_FAILED
                    raise Aria2Error(TRANSFER_FAILED) from None
                flight["error"] = (getattr(exc, "user_message", None)
                                   or f"{type(exc).__name__}: {exc}")
                raise
            finally:
                flight["done"].set()

        def settle(published=None, error=None):
            if self._publishing.get(tid) is not flight:
                return
            self._publishing.pop(tid, None)
            if self.tasks.get(tid) is not t or tid in self._removing:
                return
            if error is None:
                published, t.output_identity = published
                t.output_path = str(published)
                t.work_dir = ""
                t.filename = published.name
                t.status = "completed"
                t.error = None
                self._diag("aria2", "final_success", "INFO", task_id=tid, gid=gid)
                self._diag("queue", "task_completed", "INFO", task_id=tid, backend=t.backend)
            else:
                t.status = "error"
                t.error = error
                self._diag_task_failed(t, "aria2_error")
            t.finished_at = time.time()
            t.clear_debrid()
            self._persist(t)
            self.task_changed.emit(tid)
            if "remove" in flight:
                delete, keep = flight["remove"]
                if self._publication_shutdown:
                    # Recover cancellation next launch; quit grants no deletion.
                    self._removing[tid] = {"gid": t.gid, "clean": False}
                    self._deferred_removal.discard(tid)
                    self._persist(t)
                else:
                    self.remove(tid, delete_file=delete, keep_incomplete=keep)
            if not self._publication_shutdown:
                self._maybe_start_next()

        flight["settle"] = settle
        self._spawn(publish, on_done=lambda path: settle(published=path),
                    on_fail=lambda msg: settle(error=msg))

    @Slot()
    def _drain_publications(self) -> None:
        # Main-thread quit drain: two minutes TOTAL, without event processing.
        # A timed-out worker remains live; a later commit can still miss durable
        # settlement. Staging survives only until that worker actually commits.
        self._publication_shutdown = True
        deadline = time.monotonic() + 120
        for flight in list(self._publishing.values()):
            if flight["done"].wait(max(0, deadline - time.monotonic())):
                flight["settle"](published=flight.get("result"), error=flight.get("error"))
