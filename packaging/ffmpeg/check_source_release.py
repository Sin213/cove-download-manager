#!/usr/bin/env python3
"""Verify the pinned FFmpeg source assets locally or on a published release."""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path


SOURCE_ASSET_ROLES = ("ffmpeg", "builder", "dependencies", "manifest", "checksums")


def source_asset_pins(manifest: dict) -> dict[str, tuple[int, str]]:
    source = manifest.get("source") if isinstance(manifest, dict) else None
    assets = source.get("assets") if isinstance(source, dict) else None
    if not isinstance(assets, dict) or assets.keys() != set(SOURCE_ASSET_ROLES):
        raise ValueError(f"source manifest must have exactly these asset roles: {', '.join(SOURCE_ASSET_ROLES)}")

    pins = {}
    for role in SOURCE_ASSET_ROLES:
        asset = assets[role]
        if not isinstance(asset, dict) or asset.keys() != {"name", "size", "sha256"}:
            raise ValueError(f"source asset role {role} needs a name, size and SHA-256")
        name, size, digest = asset["name"], asset["size"], asset["sha256"]
        if (
            not isinstance(name, str) or not name.strip() or name in {".", ".."}
            or Path(name).name != name or "\\" in name or "\0" in name
        ):
            raise ValueError(f"source asset role {role} needs a non-empty filename")
        if name in pins:
            raise ValueError(f"duplicate source asset filename: {name}")
        if (
            type(size) is not int or size < 1 or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
        ):
            raise ValueError(f"source asset {name} needs a pinned size and SHA-256")
        pins[name] = size, digest.lower()
    return pins


def _check_asset(name: str, pin: tuple[int, str], size: int | None, digest: str | None) -> None:
    expected_size, expected_digest = pin
    if type(size) is not int or size != expected_size:
        raise ValueError(f"source asset {name} size mismatch")
    if digest != f"sha256:{expected_digest}":
        raise ValueError(f"source asset {name} SHA-256 digest mismatch")


def check_source_release(manifest: dict, release: dict | None) -> None:
    pins = source_asset_pins(manifest)
    tag = manifest["source"]["release_tag"]
    if not isinstance(release, dict) or release.get("tag_name") != tag:
        raise ValueError(f"source release {tag} is missing")
    if release.get("draft") is not False:
        raise ValueError(f"source release {tag} must be published")

    uploaded = {asset["name"]: asset for asset in release.get("assets", [])}
    for name, pin in pins.items():
        asset = uploaded.get(name)
        if asset is None:
            raise ValueError(f"source asset {name} is missing from {tag}")
        _check_asset(name, pin, asset.get("size"), asset.get("digest"))


def check_local_source_assets(manifest: dict, directory: Path) -> None:
    for name, pin in source_asset_pins(manifest).items():
        path = directory / name
        if not path.is_file():
            raise ValueError(f"source asset {name} is missing from {directory}")
        sha256 = hashlib.sha256()
        with path.open("rb") as asset:
            size = os.fstat(asset.fileno()).st_size
            if size == pin[0]:
                for block in iter(lambda: asset.read(1024 * 1024), b""):
                    sha256.update(block)
        _check_asset(name, pin, size, f"sha256:{sha256.hexdigest()}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("release_json", nargs="?", help="GitHub release JSON file, or - for stdin")
    mode.add_argument("--local-dir", type=Path, help="directory containing the five source assets")
    args = parser.parse_args()
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        if args.local_dir is not None:
            check_local_source_assets(manifest, args.local_dir)
        else:
            if args.release_json == "-":
                release = json.load(sys.stdin)
            else:
                release = json.loads(Path(args.release_json).read_text(encoding="utf-8"))
            check_source_release(manifest, release)
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"FFmpeg source check failed: {error}")


if __name__ == "__main__":
    main()
