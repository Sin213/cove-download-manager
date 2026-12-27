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
_POSTPROCESS_STATUS = {"Merger started": "merging", "ExtractAudio started": "converting"}
MAX_PROGRESS_LINE = 32768
FINAL_PATH_MARKER = "__COVE_FINAL_FILE__:"
TITLE_MARKER = "__COVE_TITLE__:"
INFO_MARKER = "__COVE_INFO__:"
FORMATS_MARKER = "__COVE_FORMATS__:"
MAX_INFO_OUTPUT = 512 * 1024
MAX_INFO_TITLE = 200
MAX_INFO_FORMATS = 2000
MIN_VIDEO_HEIGHT, MAX_VIDEO_HEIGHT = 32, 16384
# Output containers a user can ask for. "" is Auto: the engine's own choice.
VIDEO_CONTAINERS = ("mp4", "mkv", "webm")
CONTAINER_LABELS = {"mp4": "MP4", "mkv": "MKV", "webm": "WebM"}
# Audio-only downloads a user can ask for, as (file format, kbps). One value holds
# both, so a format can never be paired with another format's bitrate. M4A and Opus
# copy compatible audio untouched. Their bitrate is only a target for when it must be
# encoded: the source and the encoder may give less, and "Best available" promises no number.
AUDIO_CHOICES = {
    "mp3-320": ("mp3", 320),
    "mp3-256": ("mp3", 256),
    "mp3-192": ("mp3", 192),
    "mp3-128": ("mp3", 128),
    "m4a": ("m4a", 256),
    "opus": ("opus", 192),
}
AUDIO_LABELS = {"mp3": "MP3", "m4a": "M4A", "opus": "Opus"}
# Suffixes that mean audio when a site reports no codecs, as listed by yt-dlp.
_AUDIO_SUFFIXES = (
    "3ga|aac|ac3|adts|aiff?|alac|ape|au|dts|f4a|f4b|flac|m4a|m4b|m4r|mka|mp1|mp2|mp3|mp4a|"
    "mpa|mpga|oga|ogg|ogx|opus|ra|shn|spx|vorbis|wav|weba|wma"
)
# Codec families each container can carry by stream copy, as (video, audio).
# Matroska takes any. Cove does not rank compatible audio codecs: yt-dlp does.
# "mp4a" is the MPEG-4 audio family, but a few of its object types are codecs
# MP4 is not offered here: 0xDD is Vorbis and 0xA9-0xAC are DTS.
_CONTAINER_CODECS = {
    "mp4": (
        "avc[13]|h264|hvc1|hev1|hevc|h265|av0?1|vp0?9",
        "mp4a(?!(?i:[.](?:dd|a[9abc])$))|aac|opus|ac-3|ec-3|mp3",
    ),
    "webm": ("vp0?[89]|av0?1", "opus|vorbis"),
    "mkv": None,
}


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


def container_format_selector(
    container: str, height: int = 0, *, direct_only: bool = False,
) -> str:
    """Streams that can be copied into `container`, never converted.

    Separate video and audio are merged; one combined stream is used as it is
    when it already is that container, or remuxed when its codecs fit. With an
    explicit `height` it is exactly that height. Auto (0) keeps the usual cap
    of 1080p. Nothing here falls back to another container or height.
    """
    if container not in _CONTAINER_CODECS:
        raise ValueError("Invalid video container")
    protocol = "[protocol~='^https?$']" if direct_only else ""
    codecs = _CONTAINER_CODECS[container]
    video = f"[vcodec~='^({codecs[0]})']" if codecs else ""
    audio = f"[acodec~='^({codecs[1]})']" if codecs else ""
    # A combined-stream alternative also takes a video with no audio at all. yt-dlp's
    # "b" only falls back to video-only when no format of the video carries audio, so
    # available audio in an unsupported codec is never silently dropped this way.
    silent_ok = f"[acodec~='^({codecs[1]}|none$)']" if codecs else ""

    # A site's own label for a combined stream is trusted only where the codecs
    # are compatible or not reported; a known incompatible codec is refused.
    native = ""
    if codecs:
        native = (
            f"[ext={container}][vcodec~=?'^({codecs[0]}|unknown)']"
            f"[acodec~=?'^({codecs[1]}|unknown|none$)']{protocol}"
        )

    # As in Auto, "bv*" ranks combined and video-only streams together, so a
    # compatible 1080p combined stream is not passed over for 240p separate ones.
    # Where codecs matter, a combined stream is only a candidate when its own audio
    # fits: yt-dlp keeps that audio and drops the separately paired one.
    combined_audio = f"[acodec~='^({codecs[1]}|none$)']" if codecs else ""

    def alternatives(size: str, separate: bool) -> list[str]:
        found = [f"bv*{size}{video}{combined_audio}{protocol}+ba{audio}{protocol}"] if separate else []
        found.append(f"b{size}{video}{silent_ok}{protocol}")
        return found + ([f"b{size}{native}"] if native else [])

    size = f"[height={height}]" if height else "[height<=1080]"
    choices = alternatives(size, True)
    if not height:
        # As in Auto: a combined stream of any size beats having nothing.
        choices += alternatives("", False)
    return "/".join(choices)


def audio_format_selector(fmt: str, *, direct_only: bool = False) -> str:
    """The source for an audio-only download of `fmt`. No video choice applies to it.

    An audio-only stream always comes first, so video is transferred only when the
    site has nothing else. Audio that can be copied into `fmt` is preferred. A video
    known to be silent is never a candidate; one whose codecs are not reported is.
    `ba` needs the site to say there is no video, so a file without reported codecs
    is recognised as audio by its suffix, unless a video codec or a picture size is known.
    """
    protocol = "[protocol~='^https?$']" if direct_only else ""
    codec = {"m4a": "[acodec~='^(mp4a|aac)']", "opus": "[acodec~='^opus']"}.get(fmt, "")
    audible = "[acodec!=?none]"
    audio_file = f"[ext~='(?i)^({_AUDIO_SUFFIXES})$'][vcodec=?none][height<?1][width<?1]"
    choices = [
        f"ba{protocol}", f"b{audio_file}{protocol}",
        f"b[height<=1080]{audible}{protocol}", f"b{audible}{protocol}",
    ]
    if codec:
        choices.insert(2, f"b[height<=1080]{codec}{protocol}")
        choices.insert(0, f"ba{codec}{protocol}")
    return "/".join(choices)


def _audio_extraction_options(audio: str) -> list[str]:
    """Have the engine leave exactly one file, holding only the chosen audio."""
    fmt, kbps = AUDIO_CHOICES[audio]
    # The engine reads the codec of the first audio stream, but FFmpeg on its own
    # takes the one with the most channels: make both mean the same stream.
    # A track that holds no sound at all would otherwise succeed with an empty file.
    output = "-map 0:a:0 -abort_on empty_output"
    if fmt == "mp3":
        # MP3 cannot go above 160 kbps at low sample rates. Copied audio keeps its own.
        output += " -ar 48000"
        if kbps < 320:
            # The engine copies audio that is already MP3, whatever its bitrate. That is
            # right for the top bitrate, where encoding again could only lose quality,
            # but a smaller file that was asked for has to be encoded.
            output += f" -acodec libmp3lame -b:a {kbps}k"
    elif fmt == "opus":
        # libopus refuses some surround layouts. Copied audio keeps its channels.
        output += " -ac 2"
    return [
        "--extract-audio", "--audio-format", fmt, "--audio-quality", f"{kbps}K",
        "--postprocessor-args", f"ExtractAudio+ffmpeg_o:{output}",
        # A source that already has the requested suffix is otherwise accepted as it
        # is, whatever is inside. Under another suffix it always goes through FFmpeg,
        # and only FFmpeg ever creates a file with the final one.
        "--replace-in-metadata", "video:ext", f"(?i)^({'|'.join(AUDIO_LABELS)})$", "mka",
    ]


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
    container: str = "",
    audio: str = "",
) -> list[str]:
    if container and container not in VIDEO_CONTAINERS:
        raise ValueError("Invalid video container")
    if audio and (audio not in AUDIO_CHOICES or height or container):
        raise ValueError("Invalid audio choice")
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
        container or "mp4",
        "--no-overwrites",
        "--no-post-overwrites",
        # The engine otherwise skips a segment it cannot get and reports success.
        # Its normal retries still come first.
        "--abort-on-unavailable-fragments",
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
            audio_format_selector(AUDIO_CHOICES[audio][0], direct_only=bool(source_address))
            if audio else
            container_format_selector(container, height, direct_only=bool(source_address))
            if container else
            quality_format_selector(height, direct_only=bool(source_address)) if height else
            "bv*[height<=1080][protocol~='^https?$']+ba[protocol~='^https?$']/"
            "b[height<=1080][protocol~='^https?$']/b[protocol~='^https?$']"
            if source_address else "bv*[height<=1080]+ba/b[height<=1080]/b"
        ),
    ]
    if container:
        # A single stream that is not already this container is copied into it.
        cmd += ["--remux-video", container]
    if audio:
        cmd += _audio_extraction_options(audio)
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


def _ebml_number(head: bytes, pos: int, *, keep_marker: bool) -> tuple[int, int] | None:
    if pos >= len(head):
        return None
    first, length, mask = head[pos], 1, 0x80
    while length <= 8 and not first & mask:
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(head):
        return None
    value = first if keep_marker else first & (mask - 1)
    for byte in head[pos + 1:pos + length]:
        value = (value << 8) | byte
    if not keep_marker and value == (1 << (7 * length)) - 1:
        return None  # All value bits set means "unknown size"; a header needs a definite one.
    return value, length


def _ebml_doctype(head: bytes) -> str | None:
    """The DocType a Matroska or WebM file declares in its EBML header."""
    if head[:4] != b"\x1a\x45\xdf\xa3":
        return None
    size = _ebml_number(head, 4, keep_marker=False)
    if size is None:
        return None
    pos = 4 + size[1]
    end = pos + size[0]
    if end > len(head):
        return None  # The declared header is not all here.
    doctype = None
    while pos < end:
        ident = _ebml_number(head, pos, keep_marker=True)
        if ident is None:
            return None
        length = _ebml_number(head, pos + ident[1], keep_marker=False)
        if length is None:
            return None
        start = pos + ident[1] + length[1]
        if start + length[0] > end:
            return None  # An element that overruns its parent is damaged.
        if ident[0] == 0x4282:
            if doctype is not None:
                return None  # Two DocTypes cannot both be the file's.
            doctype = head[start:start + length[0]].decode("ascii", errors="replace")
        pos = start + length[0]
    # Every element has been checked, so a good DocType is not a lucky prefix.
    return doctype


# Major brands of a complete MP4 file. QuickTime ("qt  ") and 3GPP are other
# formats, which an MP4 request does not promise.
_MP4_BRANDS = frozenset(
    (b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"iso7", b"iso8", b"iso9",
     b"mp41", b"mp42", b"avc1", b"M4V ")
)
HEAD_BYTES = 4096


def container_head_matches(head: bytes, container: str) -> bool:
    """Whether a file's first bytes show a complete header of `container`.

    `container` can also be an audio format. FFmpeg writes the "M4A " brand only for
    a file without video, and an Opus file names its codec in its first page.
    """
    if container in ("mp4", "m4a"):
        size = int.from_bytes(head[:4], "big")
        return (
            head[4:8] == b"ftyp" and 16 <= size <= len(head) and size % 4 == 0
            and (head[8:12] in _MP4_BRANDS if container == "mp4" else head[8:12] == b"M4A ")
        )
    if container == "mp3":
        # An ID3 tag, or a bare MPEG Layer III frame. AAC frames have other layer bits.
        return len(head) > 10 and (head[:3] == b"ID3" or (head[0] == 0xFF and head[1] & 0xE6 == 0xE2))
    if container == "opus":
        return head[:4] == b"OggS" and len(head) > 27 and head[27 + head[26]:][:8] == b"OpusHead"
    expected = {"mkv": "matroska", "webm": "webm"}.get(container)
    return expected is not None and _ebml_doctype(head) == expected


def container_matches(path, container: str) -> bool:
    """Whether the file really is `container`, by its own header, not its name."""
    try:
        with open(path, "rb") as stream:
            head = stream.read(HEAD_BYTES)
    except OSError:
        return False
    return container_head_matches(head, container)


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
        if line.startswith(POSTPROCESS_MARKER):
            status = _POSTPROCESS_STATUS.get(line[len(POSTPROCESS_MARKER):])
            return {"status": status} if status else {}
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
