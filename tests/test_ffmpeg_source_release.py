"""Offline checks for the AppImage FFmpeg source distribution gate."""

import hashlib
import json
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest


ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging" / "ffmpeg"
MANIFEST = PACKAGING / "manifest.json"
CHECKER = PACKAGING / "check_source_release.py"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
GATE_STEP = "name: Verify published FFmpeg source release\n"
checker = runpy.run_path(str(CHECKER))
check_source_release = checker["check_source_release"]
check_local_source_assets = checker["check_local_source_assets"]


@pytest.fixture
def source_release():
    manifest = json.loads(MANIFEST.read_text())
    source = manifest["source"]
    assets = [
        {"name": entry["name"], "size": entry["size"], "digest": f"sha256:{entry['sha256']}"}
        for entry in source["assets"].values()
    ]
    release = {"tag_name": source["release_tag"], "draft": False, "assets": assets}
    return manifest, release


@pytest.mark.parametrize(("problem", "message"), [
    ("missing release", "source release .* is missing"),
    ("draft", "must be published"),
    ("missing asset", "source asset .* is missing"),
    ("wrong size", "size mismatch"),
    ("wrong digest", "SHA-256 digest mismatch"),
    ("missing digest", "SHA-256 digest mismatch"),
])
def test_rejects_unavailable_or_mismatched_source(source_release, problem, message):
    manifest, release = source_release
    if problem == "missing release":
        release = None
    elif problem == "draft":
        release["draft"] = True
    elif problem == "missing asset":
        release["assets"].pop()
    elif problem == "wrong size":
        release["assets"][0]["size"] += 1
    elif problem == "wrong digest":
        release["assets"][0]["digest"] = "sha256:" + "0" * 64
    else:
        del release["assets"][0]["digest"]

    with pytest.raises(ValueError, match=message):
        check_source_release(manifest, release)


@pytest.mark.parametrize(("edit", "message"), [
    (lambda assets: assets.clear(), "exactly these asset roles"),
    (lambda assets: assets.pop("checksums"), "exactly these asset roles"),
    (lambda assets: assets.update(extra=assets["checksums"]), "exactly these asset roles"),
    (lambda assets: assets["ffmpeg"].clear(), "role ffmpeg needs a name, size and SHA-256"),
    (lambda assets: assets["ffmpeg"].pop("sha256"), "role ffmpeg needs a name, size and SHA-256"),
    (lambda assets: assets["ffmpeg"].update(name=""), "non-empty filename"),
    (lambda assets: assets["ffmpeg"].update(name=assets["builder"]["name"]), "duplicate source asset filename"),
    (lambda assets: assets["ffmpeg"].update(size=0), "needs a pinned size and SHA-256"),
    (lambda assets: assets["ffmpeg"].update(size=-1), "needs a pinned size and SHA-256"),
    (lambda assets: assets["ffmpeg"].update(size=True), "needs a pinned size and SHA-256"),
    (lambda assets: assets["ffmpeg"].update(sha256=""), "needs a pinned size and SHA-256"),
    (lambda assets: assets["ffmpeg"].update(sha256="a" * 63), "needs a pinned size and SHA-256"),
    (lambda assets: assets["ffmpeg"].update(sha256="z" * 64), "needs a pinned size and SHA-256"),
])
def test_both_checks_reject_invalid_asset_pins(source_release, tmp_path, edit, message):
    manifest, release = source_release
    edit(manifest["source"]["assets"])

    with pytest.raises(ValueError, match=message):
        check_source_release(manifest, release)
    with pytest.raises(ValueError, match=message):
        check_local_source_assets(manifest, tmp_path)


def test_cli_accepts_matching_published_source_assets(source_release, tmp_path):
    manifest, release = source_release
    check_source_release(manifest, release)
    pinned = tmp_path / "manifest.json"
    pinned.write_text(json.dumps(manifest))

    result = subprocess.run(
        [sys.executable, str(CHECKER), str(pinned), "-"],
        input=json.dumps(release), text=True, capture_output=True,
    )

    assert result.returncode == 0, result.stderr


@pytest.fixture
def local_source_assets(source_release, tmp_path):
    manifest, _ = source_release
    directory = tmp_path / "assets"
    directory.mkdir()
    for asset in manifest["source"]["assets"].values():
        content = asset["name"].encode()
        (directory / asset["name"]).write_bytes(content)
        asset.update(size=len(content), sha256=hashlib.sha256(content).hexdigest())
    return manifest, directory


def test_cli_accepts_matching_local_source_assets(local_source_assets):
    manifest, directory = local_source_assets
    pinned = directory.parent / "manifest.json"
    pinned.write_text(json.dumps(manifest))
    result = subprocess.run(
        [sys.executable, str(CHECKER), str(pinned), "--local-dir", str(directory)],
        text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("problem", "message"), [
    ("missing", "source asset .* is missing"),
    ("size", "size mismatch"),
    ("digest", "SHA-256 digest mismatch"),
])
def test_local_check_rejects_missing_or_mismatched_files(local_source_assets, problem, message):
    manifest, directory = local_source_assets
    asset = directory / manifest["source"]["assets"]["checksums"]["name"]
    if problem == "missing":
        asset.unlink()
    elif problem == "size":
        asset.write_bytes(asset.read_bytes() + b"x")
    else:
        asset.write_bytes(b"X" + asset.read_bytes()[1:])

    with pytest.raises(ValueError, match=message):
        check_local_source_assets(manifest, directory)


def workflow_job(name):
    workflow = WORKFLOW.read_text()
    job = re.split(r"\n  [a-z_]+:\n", workflow.split(f"\n  {name}:\n", 1)[1], maxsplit=1)[0]
    header, steps = job.split("    steps:\n", 1)
    return header, re.split(r"(?m)^      - ", steps)[1:]


def gate_shell(steps):
    (gate,) = [step for step in steps if step.startswith(GATE_STEP)]
    assert "continue-on-error:" not in gate and "\n        if:" not in gate
    return dedent(gate.split("        run: |\n", 1)[1])


def test_source_checks_precede_every_appimage_upload():
    workflow = WORKFLOW.read_text()
    triggers = workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert "  push:" in triggers and "  workflow_dispatch:" in triggers
    appimage_header, appimage_steps = workflow_job("appimage")
    publish_header, publish_steps = workflow_job("publish")
    assert "if:" not in appimage_header
    for header, steps, uploads in (
        (appimage_header, appimage_steps, r"uses: actions/upload-artifact@"),
        (publish_header, publish_steps, r"gh release (?:upload|create)\b"),
    ):
        assert "continue-on-error:" not in header
        (gate_index,) = [index for index, step in enumerate(steps) if step.startswith(GATE_STEP)]
        publish_indexes = [index for index, step in enumerate(steps) if re.search(uploads, step)]
        assert publish_indexes and gate_index < min(publish_indexes)
        for index in publish_indexes:
            assert "\n        if:" not in steps[index]
    assert gate_shell(appimage_steps) == gate_shell(publish_steps)


@pytest.mark.parametrize("failure", [None, "github", "digest"])
def test_workflow_gate_shell_blocks_upload_on_failure(source_release, failure):
    manifest, release = source_release
    source_tag = manifest["source"]["release_tag"]
    if failure == "digest":
        release["assets"][0]["digest"] = "sha256:" + "0" * 64
    # A valid body with a failing gh exit also exercises pipefail.
    stub = """gh() {
    [[ "$#" == 2 && "$1" == api && "$2" == "$TEST_ENDPOINT" ]] || return 99
    printf '%s\\n' "$TEST_RELEASE"
    return "$TEST_GH_EXIT"
}
"""
    command = stub + gate_shell(workflow_job("appimage")[1]) + "\necho upload-reached\n"
    result = subprocess.run(
        ["bash", "-c", command], cwd=ROOT, text=True, capture_output=True,
        env={
            **os.environ,
            "GITHUB_REPOSITORY": "Sin213/cove-download-manager",
            "TEST_ENDPOINT": f"repos/Sin213/cove-download-manager/releases/tags/{source_tag}",
            "TEST_RELEASE": json.dumps(release),
            "TEST_GH_EXIT": "42" if failure == "github" else "0",
        },
    )
    if failure is None:
        assert result.returncode == 0, result.stderr
        assert "upload-reached" in result.stdout
    else:
        assert result.returncode == (42 if failure == "github" else 1)
        assert "upload-reached" not in result.stdout


def test_source_pins_and_publication_references_agree():
    source = json.loads(MANIFEST.read_text())["source"]
    assert source["builder_tag"] == "autobuild-2026-11-29-21-54"
    assert source["builder_commit"] == "2b1ff36a6947f76cfbd987bc2b4da4fd9c18e96a"
    assert source["ffmpeg_commit"] == "bfce5ca571a79b413a9e10f901f0ba23f342c6c9"
    assert source["release_tag"] == "ffmpeg-source-N-129398-gbfce5ca571"
    assert source["dependency_source_stages"] == 122
    assert source["rav1e_cc"] == {"version": "1.12.0", "inferred": True}
    expected_names = {
        "ffmpeg": "ffmpeg-N-129398-gbfce5ca571-source.tar.xz",
        "builder": "ffmpeg-builds-autobuild-2026-11-29-21-54-source.tar.xz",
        "dependencies": "ffmpeg-N-129398-gbfce5ca571-dependencies-source.tar.xz",
        "manifest": "SOURCE-MANIFEST.txt",
        "checksums": "SHA256SUMS",
    }
    assert {key: asset["name"] for key, asset in source["assets"].items()} == expected_names
    for asset in source["assets"].values():
        assert type(asset["size"]) is int and asset["size"] > 0
        assert re.fullmatch(r"[0-9a-f]{64}", asset["sha256"])

    (create,) = [step for step in workflow_job("publish")[1] if step.startswith("name: Create GitHub release\n")]
    notes = create.split("<<'NOTESEOF'\n", 1)[1].split("\n          NOTESEOF", 1)[0]
    source_url = f"https://github.com/Sin213/cove-download-manager/releases/tag/{source['release_tag']}"
    notice = (PACKAGING / "THIRD-PARTY-FFmpeg.txt").read_text()
    for text in (notice, (ROOT / "README.md").read_text(), notes):
        assert source_url in text
        assert "GPLv3" in text
        assert all(name in text for name in expected_names.values())
    for asset in source["assets"].values():
        assert f"{asset['sha256']}  {asset['name']}" in notice
