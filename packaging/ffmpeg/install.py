"""Verify and install the pinned FFmpeg tools into the build's AppDir."""

import hashlib
import json
import os
import platform
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen


PACKAGING_DIR = Path(__file__).resolve().parent
DOC_DIR = Path("usr/share/doc/cove-download-manager/ffmpeg")
ARCHIVE_FILES = {
    "bin/ffmpeg": Path("usr/bin/ffmpeg"),
    "bin/ffprobe": Path("usr/bin/ffprobe"),
    "LICENSE.txt": DOC_DIR / "GPLv3.txt",
}


def extract_files(archive: Path, archive_root: str, staging: Path) -> None:
    pending = {
        f"{archive_root}/{name}": destination.name
        for name, destination in ARCHIVE_FILES.items()
    }
    selected = set(pending)
    with tarfile.open(archive, "r|xz") as tar:
        for member in tar:
            if member.name not in selected:
                continue
            name = pending.pop(member.name, None)
            if name is None or not member.isfile() or not member.size:
                raise ValueError(f"invalid archive member: {member.name}")
            # The output names come from our allowlist, never from tar paths.
            with tar.extractfile(member) as source, (staging / name).open("wb") as target:
                shutil.copyfileobj(source, target)
    if pending:
        raise ValueError(f"missing archive members: {', '.join(pending)}")


def install_file(source: Path, destination: Path, mode: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    target = tempfile.NamedTemporaryFile(dir=destination.parent, delete=False)
    temporary = Path(target.name)
    try:
        with target, source.open("rb") as content:
            shutil.copyfileobj(content, target)
        temporary.chmod(mode)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def install(appdir: Path) -> None:
    manifest = json.loads((PACKAGING_DIR / "manifest.json").read_text())
    if platform.machine() != manifest["architecture"]:
        raise ValueError(f"the pinned FFmpeg archive requires {manifest['architecture']}")
    with tempfile.TemporaryDirectory(prefix="cove-ffmpeg-") as directory:
        staging = Path(directory)
        archive = staging / "ffmpeg.tar.xz"
        cached = os.environ.get("COVE_FFMPEG_ARCHIVE")
        # Verify a private copy so extraction reads the same bytes we hashed.
        source = open(cached, "rb") if cached else urlopen(manifest["url"], timeout=60)
        digest = hashlib.sha256()
        expected_size = manifest["size"]
        size = 0
        with source, archive.open("wb") as target:
            while block := source.read(min(1024 * 1024, expected_size - size + 1)):
                size += len(block)
                if size > expected_size:
                    raise ValueError(f"archive size exceeds {expected_size} bytes")
                digest.update(block)
                target.write(block)
        if size != expected_size:
            raise ValueError(f"archive size mismatch (expected {expected_size} bytes, got {size})")
        actual = digest.hexdigest()
        expected = manifest["sha256"]
        if actual != expected:
            raise ValueError(f"SHA-256 mismatch (expected {expected}, got {actual})")

        extract_files(archive, manifest["archive_root"], staging)
        for destination in ARCHIVE_FILES.values():
            mode = 0o755 if destination.parent == Path("usr/bin") else 0o644
            install_file(staging / destination.name, appdir / destination, mode)
        install_file(
            PACKAGING_DIR / "THIRD-PARTY-FFmpeg.txt",
            appdir / DOC_DIR / "THIRD-PARTY-FFmpeg.txt",
            0o644,
        )


if __name__ == "__main__":
    try:
        install(Path(sys.argv[1]))
    except (OSError, ValueError, tarfile.TarError) as error:
        sys.exit(f"Could not bundle FFmpeg: {error}")
