"""Page-based video extraction handled by yt-dlp."""

import json
import math
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from .hls import referrer_origin, resolve_ffmpeg


_YOUTUBE_PATH = re.compile(r"^/(?:shorts|live|embed)/[^/]+")
_ARCHIVE_DETAILS_PATH = re.compile(r"/details/[A-Za-z0-9][A-Za-z0-9._-]*(?:/([^/]+))?")
_CONTROL_CHAR = re.compile(r"[\x00-\x1f\x7f-\x9f]")
PROGRESS_MARKER = "__COVE_PROGRESS__:"
SIZE_MARKER = "__COVE_SIZE__:"
POSTPROCESS_MARKER = "__COVE_POSTPROCESS__:"
MAX_PROGRESS_LINE = 32768
FINAL_PATH_MARKER = "__COVE_FINAL_FILE__:"
TITLE_MARKER = "__COVE_TITLE__:"
INFO_MARKER = "__COVE_INFO__:"
FORMATS_MARKER = "__COVE_FORMATS__:"
MAX_INFO_OUTPUT = 512 * 1024
MAX_INFO_TITLE = 200
MAX_INFO_FORMATS = 2000
MIN_VIDEO_HEIGHT, MAX_VIDEO_HEIGHT = 32, 16384


def is_single_http_url(url: str) -> bool:
    """Validate one address without trying to identify a video provider."""
    if _CONTROL_CHAR.search(url) or any(c.isspace() for c in url):
        return False
    try:
        parts = urlsplit(url)
        _ = parts.port  # urlsplit validates the port only when it is read.
        return parts.scheme in {"http", "https"} and bool(parts.hostname)
    except ValueError:
        return False


def is_youtube_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if host == "youtu.be":
            return bool(parsed.path.strip("/"))
        if host not in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
            return False
        if parsed.path == "/watch":
            return bool(parse_qs(parsed.query).get("v"))
        return bool(_YOUTUBE_PATH.match(parsed.path))
    except (TypeError, ValueError):
        return False


def _is_media_page_url(url: str) -> bool:
    try:
        # urlsplit removes some raw control characters before parsing.
        if _CONTROL_CHAR.search(url):
            return False
        parsed = urlsplit(url)
        # Lowercasing can turn a non-ASCII authority (e.g. K) into an allowed one.
        if parsed.scheme not in {"http", "https"} or not parsed.netloc.isascii():
            return False
        host = parsed.netloc.lower()
        if host == "commons.wikimedia.org":
            match = re.fullmatch(r"/wiki/File:([^/]+)", parsed.path)
            if not match:
                return False
            name = unquote(match[1])
            return "/" not in name and not _CONTROL_CHAR.search(name)
        if host in {"archive.org", "www.archive.org"}:
            match = _ARCHIVE_DETAILS_PATH.fullmatch(parsed.path)
            if not match:
                return False
            name = unquote(match[1] or "")
            return (
                name not in {".", ".."}
                and "/" not in name
                and "\\" not in name
                and not _CONTROL_CHAR.search(name)
            )
    except (TypeError, ValueError):
        pass
    return False


def is_extractor_url(url: str) -> bool:
    return is_youtube_url(url) or _is_media_page_url(url)


def resolve_ytdlp() -> str | None:
    name = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"
    candidates: list[Path] = []
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        candidates.append(Path(bundle_dir) / name)
    if getattr(sys, "frozen", False):
        executable_dir = Path(sys.executable).resolve().parent
        candidates.extend((executable_dir / name, executable_dir / "_internal" / name))
    appdir = os.environ.get("APPDIR")
    if appdir:
        candidates.append(Path(appdir) / "usr" / "bin" / name)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which("yt-dlp")


def parse_ytdlp_request_handlers(output: str) -> tuple[str, ...] | None:
    # With no URL yt-dlp normally exits 2 after printing its debug header.
    for line in output.splitlines():
        match = re.fullmatch(r"(?:\[debug\]\s*)?Request Handlers:\s*(.*)", line.strip())
        if match:
            handlers = tuple(name.strip() for name in match[1].split(",") if name.strip())
            return handlers or None
    return None


def ytdlp_request_handlers(executable: str) -> tuple[str, ...] | None:
    """Inspect the actual engine without supplying a URL or user config."""
    try:
        result = subprocess.run(
            ytdlp_handler_probe_command(executable),
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            errors="replace", timeout=10, check=False, env=os.environ.copy(),
        )
        return parse_ytdlp_request_handlers(result.stdout + "\n" + result.stderr)
    except Exception:
        return None


def ytdlp_handler_probe_command(executable: str) -> list[str]:
    return [executable, "--ignore-config", "--no-plugin-dirs", "-v"]


def _ytdlp_scope(
    url: str, source_address: str, print_title: bool,
) -> tuple[list[str], str]:
    """Engine-scoping options shared by the download and the info lookup."""
    cmd: list[str] = []
    if source_address:
        # Ignore user configuration and plugins before all other options so
        # neither can replace the bound downloader. Older binaries fail closed:
        # an unknown option exits with code 2 before making network requests.
        cmd += [
            "--ignore-config", "--no-plugin-dirs", "--use-extractors", "youtube.*,end",
            "--source-address", source_address,
            "--break-match-filters", "!is_live",
        ]
    elif _is_media_page_url(url):
        # Archive.org can return a playlist even with --no-playlist. Cove
        # publishes one file per queue task.
        cmd += [
            "--ignore-config", "--no-plugin-dirs", "--use-extractors",
            "archive.org,wikimedia.org,end", "--playlist-items", "1",
        ]
        # The site extractors match literal hostnames and Archive.org can
        # reject a fragment pasted with the page URL.
        parsed = urlsplit(url)
        url = parsed._replace(netloc=parsed.netloc.lower(), fragment="").geturl()
    elif print_title:
        cmd += ["--ignore-config", "--no-plugin-dirs", "--playlist-items", "1"]
    return cmd, url


def quality_format_selector(height: int, *, direct_only: bool = False) -> str:
    """Exactly this height, never another one: there is no unconstrained fallback."""
    protocol = "[protocol~='^https?$']" if direct_only else ""
    return (
        f"bv*[height={height}]{protocol}+ba{protocol}/"
        f"b[height={height}]{protocol}"
    )


def ytdlp_command(
    url: str,
    output_template: str,
    executable: str | None = None,
    *,
    source_address: str = "",
    cookies: str = "",
    referrer: str = "",
    user_agent: str = "",
    print_title: bool = False,
    height: int = 0,
) -> list[str]:
    cmd = [executable or resolve_ytdlp() or "yt-dlp"]
    scope, url = _ytdlp_scope(url, source_address, print_title)
    cmd += scope
    bundled_ffmpeg = resolve_ffmpeg(bundled_only=True)
    if bundled_ffmpeg:
        cmd += ["--ffmpeg-location", str(Path(bundled_ffmpeg).parent)]
    if print_title:
        cmd += ["--print", f"before_dl:{TITLE_MARKER}%(title)j"]
    cmd += [
        "--newline",
        "--no-playlist",
        "--merge-output-format",
        "mp4",
        "--no-overwrites",
        "--no-post-overwrites",
        "--progress",
        "--print", f"before_dl:{SIZE_MARKER}%(filesize,filesize_approx)j",
        "--progress-template",
        f"download:{PROGRESS_MARKER}%(progress.status)s\t%(progress.downloaded_bytes)s\t"
        "%(progress.total_bytes)s\t%(progress.total_bytes_estimate)s\t%(progress.speed)s\t"
        "%(progress.filename)j",
        "--progress-template",
        f"postprocess:{POSTPROCESS_MARKER}%(progress.postprocessor)s %(progress.status)s",
        "--print",
        f"after_move:{FINAL_PATH_MARKER}%(filepath)s",
        "-f",
        (
            quality_format_selector(height, direct_only=bool(source_address)) if height else
            "bv*[height<=1080][protocol~='^https?$']+ba[protocol~='^https?$']/"
            "b[height<=1080][protocol~='^https?$']/b[protocol~='^https?$']"
            if source_address else "bv*[height<=1080]+ba/b[height<=1080]/b"
        ),
    ]
    # A browser's full cookie jar for a YouTube page is large enough that
    # YouTube answers yt-dlp's webpage/API requests with HTTP 413. Public
    # videos need no cookies, including the Commons and Archive.org pages.
    if cookies and not is_extractor_url(url):
        cmd += ["--add-header", f"Cookie: {cookies}"]
    origin = referrer_origin(referrer)
    if origin:
        cmd += ["--referer", origin]
    if user_agent:
        cmd += ["--user-agent", user_agent]
    cmd += ["-o", output_template, url]
    return cmd


def ytdlp_info_command(
    url: str, executable: str | None = None, *, source_address: str = "",
) -> list[str]:
    """Describe one video without downloading it, printing only bounded fields.

    The engine prints a title/duration record and a per-format record of
    dimensions, codecs and protocol. The format URLs, headers and cookies that
    make up most of the full metadata are never requested from the printer.
    """
    cmd = [executable or resolve_ytdlp() or "yt-dlp"]
    scope, url = _ytdlp_scope(url, source_address, True)
    cmd += scope
    cmd += [
        "--no-playlist", "--no-warnings", "--simulate",
        "--print", f"{INFO_MARKER}%(.{{title,duration}})j",
        "--print", f"{FORMATS_MARKER}%(formats.:.{{height,width,vcodec,protocol,ext}})j",
        url,
    ]
    return cmd


class VideoInfoUnavailable(Exception):
    """A lookup that must not run; the message is written for the user."""


@dataclass(frozen=True)
class VideoChoice:
    """One selectable resolution. Only `height` ever reaches the engine."""

    height: int
    width: int | None = None

    @property
    def label(self) -> str:
        # Wide-screen films are often 1920x800, which is not what "800p" suggests.
        return f"{self.height}p ({self.width}\u00d7{self.height})" if self.width else f"{self.height}p"


@dataclass(frozen=True)
class VideoInfo:
    """Display-only facts about one video; nothing here is used as a command."""

    title: str
    duration: int | None
    choices: tuple[VideoChoice, ...]

    @property
    def heights(self) -> tuple[int, ...]:
        return tuple(choice.height for choice in self.choices)


def _display_text(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    clean = " ".join(value.split())
    clean = "".join(c for c in clean if unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Co", "Cn"})
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _json_record(output: str, marker: str):
    for line in output.splitlines():
        if line.startswith(marker):
            try:
                return json.loads(line[len(marker):])
            except (ValueError, RecursionError):
                return None
    return None


def _pixels(value) -> int | None:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int else None


def selectable_choices(formats, *, direct_only: bool = False) -> tuple[VideoChoice, ...]:
    """Distinct video heights, tallest first, each with its widest picture.

    Audio-only entries, storyboards and anything without a picture size are
    not choices. `direct_only` keeps only plain HTTP(S) formats, the only ones
    a network-interface-bound download may use.
    """
    if not isinstance(formats, list):
        return ()
    widths: dict[int, int | None] = {}
    for entry in formats[:MAX_INFO_FORMATS]:
        if not isinstance(entry, dict):
            continue
        height = _pixels(entry.get("height"))
        if height is None or not MIN_VIDEO_HEIGHT <= height <= MAX_VIDEO_HEIGHT:
            continue
        if entry.get("vcodec") in ("none", ""):
            continue
        if entry.get("protocol") == "mhtml" or entry.get("ext") == "mhtml":
            continue
        if direct_only and entry.get("protocol") not in ("http", "https"):
            continue
        width = _pixels(entry.get("width"))
        if width is not None and not MIN_VIDEO_HEIGHT <= width <= MAX_VIDEO_HEIGHT:
            width = None
        widths[height] = max(widths.get(height) or 0, width or 0) or None
    return tuple(VideoChoice(height, widths[height]) for height in sorted(widths, reverse=True))


def parse_ytdlp_video_info(output: str, *, direct_only: bool = False) -> VideoInfo | None:
    """Reduce the engine's printed records to display-safe facts, or None."""
    if len(output) > MAX_INFO_OUTPUT:
        return None
    summary = _json_record(output, INFO_MARKER)
    if not isinstance(summary, dict):
        return None
    duration = summary.get("duration")
    if (
        isinstance(duration, bool) or not isinstance(duration, (int, float))
        or not math.isfinite(duration) or not 0 < duration < 10 * 365 * 86400
    ):
        duration = None
    return VideoInfo(
        title=_display_text(summary.get("title"), MAX_INFO_TITLE),
        duration=int(duration) if duration is not None else None,
        choices=selectable_choices(_json_record(output, FORMATS_MARKER), direct_only=direct_only),
    )


def format_duration(seconds: int) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def parse_ytdlp_title(line: str) -> str | None:
    if not line.startswith(TITLE_MARKER):
        return None
    try:
        value = json.loads(line[len(TITLE_MARKER):])
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, str) else None


def video_title_stem(title: str) -> str:
    clean = "".join(c for c in title if unicodedata.category(c) not in {"Cc", "Cf", "Cs"})
    clean = re.sub(r'[<>:"/\\|?*]+', "_", clean)
    return " ".join(clean.split()).strip(" .") or "video"


def parse_ytdlp_final_path(line: str) -> str | None:
    if not line.startswith(FINAL_PATH_MARKER):
        return None
    value = line[len(FINAL_PATH_MARKER) :].strip()
    return value or None


def _byte_count(value: str) -> int:
    if value in ("NA", "null", "None"):
        return 0
    # Estimates and speeds can be fractional. Keep exact byte counts as integers.
    number = int(value) if value.isdecimal() else float(value)
    if not 0 <= number < 2**63:
        raise ValueError("Invalid byte count")
    return int(number)


def parse_ytdlp_progress(line: str) -> dict[str, int | str]:
    """Accept only our bounded machine records, never percentages from engine logs."""
    if len(line) > MAX_PROGRESS_LINE:
        return {}
    try:
        if line.startswith(SIZE_MARKER):
            return {"combined": _byte_count(line[len(SIZE_MARKER):])}
        if line == POSTPROCESS_MARKER + "Merger started":
            return {"status": "merging"}
        if not line.startswith(PROGRESS_MARKER):
            return {}
        status, done, total, estimate, speed, raw_name = line[len(PROGRESS_MARKER):].split("\t")
        # Reusing an already downloaded stream reports only its exact final size.
        if status == "finished" and done == "NA" and total.isdecimal():
            done = total
        if status not in ("downloading", "finished") or not done.isdecimal():
            return {}
        name = json.loads(raw_name)
        if not isinstance(name, str) or not name:
            return {}
        return {
            "status": status, "filename": name, "downloaded_bytes": _byte_count(done),
            "total_bytes": _byte_count(total),
            "total_bytes_estimate": _byte_count(estimate),
            "speed_bps": _byte_count(speed),
        }
    except (ValueError, RecursionError):
        return {}
