#!/usr/bin/env bash
# Recover FFmpeg source assets locally. See README.md for the release process.
set -euo pipefail
umask 022
export LC_ALL=C

if [[ $# != 1 ]]; then
    echo "Usage: $0 OUTPUT_DIRECTORY" >&2
    exit 1
fi
for tool in docker git tar xz cargo python3 sha256sum; do
    command -v "$tool" >/dev/null || { echo "Required tool missing: $tool" >&2; exit 1; }
done

packaging_dir="$(cd -- "$(dirname -- "$0")" && pwd)"
manifest="$packaging_dir/manifest.json"
settings="$(PYTHONPATH="$packaging_dir" python3 -B - "$manifest" <<'PY'
import json
import sys
from pathlib import Path

from check_source_release import source_asset_pins

manifest = json.loads(Path(sys.argv[1]).read_text())
source = manifest["source"]
pins = source_asset_pins(manifest)
for key in ("builder_tag", "builder_commit", "ffmpeg_commit"):
    print(source[key])
print(source["rav1e_cc"]["version"])
for name in pins:
    print(name)
PY
)"
mapfile -t settings <<< "$settings"
builder_tag="${settings[0]}"
builder_commit="${settings[1]}"
ffmpeg_commit="${settings[2]}"
rav1e_cc="${settings[3]}"
ffmpeg_asset="${settings[4]}"
builder_asset="${settings[5]}"
dependencies_asset="${settings[6]}"
manifest_asset="${settings[7]}"
checksums_asset="${settings[8]}"

mkdir -p -- "$1"
output="$(cd -- "$1" && pwd)"
for asset in "${settings[@]:4}"; do
    if [[ -e "$output/$asset" || -L "$output/$asset" ]]; then
        echo "Output already exists: $output/$asset" >&2
        exit 1
    fi
done

work="$(mktemp -d "${TMPDIR:-/tmp}/cove-ffmpeg-source.XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
builder="$work/builder"
payload="$work/dependencies"
assets="$work/assets"
mkdir -- "$payload" "$assets"

git clone --depth=1 --branch "$builder_tag" https://github.com/yt-dlp/FFmpeg-Builds.git "$builder"
if [[ "$(git -C "$builder" rev-parse HEAD)" != "$builder_commit" ]]; then
    echo "FFmpeg builder tag $builder_tag does not match $builder_commit" >&2
    exit 1
fi
if [[ -n "${COVE_FFMPEG_SRC_CACHE:-}" ]]; then
    cache="$(cd -- "$COVE_FFMPEG_SRC_CACHE" && pwd -P)"
    mkdir -p -- "$builder/.cache"
    ln -s -- "$cache" "$builder/.cache/downloads"
fi
(
    cd -- "$builder"
    export GITHUB_REPOSITORY=yt-dlp/FFmpeg-Builds
    ./generate.sh linux64 gpl
    ./download.sh
)

python3 - "$manifest" "$builder" "$payload" > "$assets/$manifest_asset" <<'PY'
import json
import re
import subprocess
import sys
from pathlib import Path

manifest, builder, payload = map(Path, sys.argv[1:])
source = json.loads(manifest.read_text())["source"]
dockerfile = (builder / "Dockerfile").read_text()
stages = set(re.findall(r'SELF="(scripts\.d/[^"\n]+)"', dockerfile))
caches = dict(re.findall(
    r"--mount=src=(scripts\.d/[^,\s]+),dst=/stage\.sh "
    r"--mount=src=(\.cache/downloads/[^,\s]+),dst=/cache\.tar\.xz",
    dockerfile,
))
if not caches.keys() <= stages or len(caches) != source["dependency_source_stages"]:
    sys.exit("Unexpected linux64-gpl source closure in the generated Dockerfile")

print(f"""Cove FFmpeg Corresponding Source

FFmpeg commit {source['ffmpeg_commit']}
yt-dlp/FFmpeg-Builds tag {source['builder_tag']} at {source['builder_commit']}
The linux64-gpl closure contains {len(caches)} stages with source downloads.
The generated Dockerfile identifies the stages and their exact cache filenames.
The fdk-aac, zvbi, whisper, and mingw stages are outside this source closure.

Use the upstream builder with the pinned FFmpeg commit and builder recipes.
To reuse a dependency tree, archive the contents of its member directory
at the tar root under the listed cache filename in .cache/downloads.
Use the included rav1e Cargo.lock and vendor directory for offline crate
resolution. Omit the builder's cargo update cc step when using that lock.
The rav1e cc {source['rav1e_cc']['version']} pin is inferred from availability at
build time. The bundle omits toolchain and system libraries under GPLv3 section 1.

Stage\tRepository\tPin\tCheckout\tArchive member directory\tCache filename""")
sparse = {"45-opencl", "50-amf", "50-ffnvcodec"}
for script, archive_name in sorted(caches.items()):
    archive = builder / archive_name
    stage = Path(script).stem
    target = payload / stage
    target.mkdir()
    subprocess.run(
        ["tar", "--extract", "--xz", "--exclude=.git", "--exclude=*/.git",
         "--file", str(archive), "--directory", str(target)],
        check=True,
    )
    recipe = (builder / script).read_text()
    variables = dict(re.findall(r'^SCRIPT_(\w+)="([^"\n]+)"$', recipe, re.MULTILINE))
    repos = [key for key in variables if re.fullmatch(r"REPO\d*", key)]
    if not repos:
        sys.exit(f"Missing repository metadata in {script}")
    for key in repos:
        suffix = key.removeprefix("REPO")
        svn = "REV" + suffix in variables
        pin = variables[("REV" if svn else "COMMIT") + suffix]
        kind = "svn" if svn else ("sparse" if stage in sparse else "git")
        print(f"{script}\t{variables[key]}\t{pin}\t{kind}\t{stage}/\t{archive.name}")
PY

(
    cd -- "$payload/50-rav1e"
    cargo update cc --precise "$rav1e_cc"
    mkdir -p .cargo
    cargo vendor --locked --versioned-dirs > .cargo/config.toml
)

# Fetch just the exact FFmpeg commit to create a shallow checkout for archiving.
git init -q "$work/ffmpeg"
git -C "$work/ffmpeg" fetch --depth=1 https://github.com/FFmpeg/FFmpeg.git "$ffmpeg_commit"
if [[ "$(git -C "$work/ffmpeg" rev-parse FETCH_HEAD)" != "$ffmpeg_commit" ]]; then
    echo "Fetched FFmpeg commit does not match $ffmpeg_commit" >&2
    exit 1
fi

git -c tar.umask=0022 -C "$work/ffmpeg" archive --format=tar --prefix="${ffmpeg_asset%.tar.xz}/" "$ffmpeg_commit" |
    xz -T2 -6 > "$assets/$ffmpeg_asset"
git -c tar.umask=0022 -C "$builder" archive --format=tar --prefix="${builder_asset%.tar.xz}/" "$builder_commit" |
    xz -T2 -6 > "$assets/$builder_asset"
tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner --format=gnu \
    --mode='a=rX,u+w' -cf - -C "$payload" . |
    xz -T2 -6 > "$assets/$dependencies_asset"
(
    cd -- "$assets"
    sha256sum "$ffmpeg_asset" "$builder_asset" "$dependencies_asset" "$manifest_asset" > "$checksums_asset"
)
for asset in "${settings[@]:4}"; do
    mv -- "$assets/$asset" "$output/$asset"
done
# Leave the reconstructed files for inspection if verification fails.
python3 "$packaging_dir/check_source_release.py" "$manifest" --local-dir "$output"
