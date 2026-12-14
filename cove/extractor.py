"""Page-based video extraction handled by yt-dlp."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from .hls import referrer_origin


_YOUTUBE_PATH = re.compile(r"^/(?:shorts|live|embed)/[^/]+")
_ARCHIVE_DETAILS_PATH = re.compile(r"/details/[A-Za-z0-9][A-Za-z0-9._-]*(?:/([^/]+))?")
_CONTROL_CHAR = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_PROGRESS = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
_SPEED = re.compile(r"\bat\s+(\d+(?:\.\d+)?)\s*([KMG]iB)/s", re.IGNORECASE)
FINAL_PATH_MARKER = "__COVE_FINAL_FILE__:"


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


def ytdlp_request_handlers(executable: str) -> tuple[str, ...] | None:
    """Inspect the actual engine without supplying a URL or user config."""
    try:
        result = subprocess.run(
            [executable, "--ignore-config", "--no-plugin-dirs", "-v"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            errors="replace", timeout=10, check=False, env=os.environ.copy(),
        )
        # With no URL yt-dlp normally exits 2 after printing its debug header.
        for line in (result.stdout + "\n" + result.stderr).splitlines():
            match = re.fullmatch(r"(?:\[debug\]\s*)?Request Handlers:\s*(.*)", line.strip())
            if match:
                handlers = tuple(name.strip() for name in match[1].split(",") if name.strip())
                return handlers or None
    except Exception:
        return None
    return None


def ytdlp_command(
    url: str,
    output_template: str,
    executable: str | None = None,
    *,
    source_address: str = "",
    cookies: str = "",
    referrer: str = "",
    user_agent: str = "",
) -> list[str]:
    cmd = [executable or resolve_ytdlp() or "yt-dlp"]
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
    cmd += [
        "--newline",
        "--no-playlist",
        "--merge-output-format",
        "mp4",
        "--no-overwrites",
        "--no-post-overwrites",
        "--progress",
        "--print",
        f"after_move:{FINAL_PATH_MARKER}%(filepath)s",
        "-f",
        (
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


def parse_ytdlp_final_path(line: str) -> str | None:
    if not line.startswith(FINAL_PATH_MARKER):
        return None
    value = line[len(FINAL_PATH_MARKER) :].strip()
    return value or None


def parse_ytdlp_progress(line: str) -> dict[str, float]:
    match = _PROGRESS.search(line)
    if not match:
        return {}
    result = {"percent": min(100.0, float(match.group(1)))}
    speed = _SPEED.search(line)
    if speed:
        scale = {"kib": 1024, "mib": 1024**2, "gib": 1024**3}
        result["speed_bps"] = float(speed.group(1)) * scale[speed.group(2).lower()]
    return result
