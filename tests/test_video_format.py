"""Explicit output format (MP4, MKV, WebM) for the Download video dialog."""

import json
import shutil
import subprocess
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QComboBox

from cove import db, dialogs, extractor, main_window, output_paths, queue
from cove.extractor import (
    _ebml_number,
    CONTAINER_LABELS,
    VIDEO_CONTAINERS,
    container_format_selector,
    container_head_matches,
    container_matches,
    quality_format_selector,
    ytdlp_command,
)
from tests.test_queue import _row, _running, _sync_spawn, fake_process, queue_env  # noqa: F401
from tests.test_video_download import (  # noqa: F401
    TITLE, URL, YOUTUBE, _extractor_private_path, finish, manager, progress, resumable_stop,
)
from tests.test_video_quality import (  # noqa: F401
    AUTO, AUTO_BOUND, _engine_pick, _selector, _stream, fake_lookup, make_dialog,
)

MP4_HEAD = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
MOV_HEAD = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  " + b"\x00" * 64


def ebml_head(doctype: str) -> bytes:
    name = doctype.encode()
    payload = b"\x42\x86\x81\x01" + b"\x42\x82" + bytes([0x80 | len(name)]) + name
    return b"\x1a\x45\xdf\xa3" + bytes([0x80 | len(payload)]) + payload + b"\x00" * 64


HEADERS = {"mp4": MP4_HEAD, "mkv": ebml_head("matroska"), "webm": ebml_head("webm")}


def finish_as(proc, container, content=None, *, suffix=None):
    """Complete a run whose engine left one file of the given container."""
    target = _extractor_private_path(proc).with_suffix(suffix or f".{container}")
    target.write_bytes(HEADERS[container] if content is None else content)
    proc.emit_output(extractor.FINAL_PATH_MARKER + str(target) + "\n")
    proc.finish()


# --- selection ----------------------------------------------------------------


def test_containers_are_exactly_the_three_offered():
    assert VIDEO_CONTAINERS == ("mp4", "mkv", "webm")
    assert CONTAINER_LABELS == {"mp4": "MP4", "mkv": "MKV", "webm": "WebM"}


def test_matroska_auto_selector_is_the_existing_auto_selector():
    # Matroska carries every codec, so it needs no constraint beyond Auto's own.
    assert container_format_selector("mkv", 0) == AUTO
    assert container_format_selector("mkv", 0, direct_only=True) == AUTO_BOUND
    assert container_format_selector("mkv", 1080) == quality_format_selector(1080)
    assert container_format_selector("mkv", 360, direct_only=True) == quality_format_selector(360, direct_only=True)


@pytest.mark.parametrize("container", ["mp4", "webm"])
@pytest.mark.parametrize("direct", [False, True])
def test_explicit_height_with_a_container_has_no_other_height_and_no_unconstrained_fallback(container, direct):
    selector = container_format_selector(container, 720, direct_only=direct)
    assert "<=" not in selector and "[height=720]" in selector
    assert all("[height=720]" in alternative for alternative in selector.split("/"))
    assert ("[protocol~='^https?$']" in selector) is direct


@pytest.mark.parametrize("bad", ["", "avi", "MP4", "mp4;x", None, 1])
def test_container_choice_is_validated_before_it_reaches_the_engine(bad):
    with pytest.raises(ValueError):
        container_format_selector(bad)
    if bad:
        with pytest.raises(ValueError):
            ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", container=bad)


@pytest.mark.parametrize("container", VIDEO_CONTAINERS)
def test_command_asks_the_engine_for_that_container_and_nothing_else(container):
    baseline = ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", height=1080)
    command = ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", height=1080, container=container)
    assert command[command.index("--merge-output-format") + 1] == container
    assert command[command.index("--remux-video") + 1] == container
    assert _selector(command) == container_format_selector(container, 1080)
    drop = {_selector(command), _selector(baseline), "mp4", container, "--remux-video"}
    assert [a for a in command if a not in drop] == [a for a in baseline if a not in drop]
    # Quality and format are independent: neither one rewrites the other's argument.
    assert "--recode-video" not in command and "--audio-format" not in command
    assert not {"-x", "--postprocessor-args", "--exec"} & set(command)


def test_no_container_leaves_the_command_exactly_as_it_was():
    command = ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp")
    assert "--remux-video" not in command and _selector(command) == AUTO
    assert command[command.index("--merge-output-format") + 1] == "mp4"
    assert ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", container="") == command


# --- the installed engine ----------------------------------------------------------

ENGINE = [
    _stream("m4a", vcodec="none", acodec="mp4a.40.2", ext="m4a"),
    _stream("aopus", vcodec="none", acodec="opus", ext="webm"),
    _stream("h264_1080", 1080, "avc1.640028"), _stream("vp9_1080", 1080, "vp9", ext="webm"),
    _stream("h264_360", 360, "avc1.4D401E"),
    _stream("mp4_720", 720, "avc1.4D401F", "mp4a.40.2"),
    _stream("webm_480", 480, "vp9", "opus", ext="webm"),
    _stream("webm_240", 240, "vp9", "vorbis", ext="webm"),
    _stream("hls_1440", 1440, "avc1", protocol="m3u8_native"),
    _stream("sb", 90, "none", "none", "mhtml", "mhtml"),
]


# Any compatible audio may be paired: Cove does not rank audio codecs, yt-dlp does.
MP4_1080 = {f"{v}+{a}" for v in ("h264_1080", "vp9_1080") for a in ("m4a", "aopus")}
MP4_360 = {f"h264_360+{a}" for a in ("m4a", "aopus")}


def _pick(tmp_path, container, height, formats=ENGINE, direct=False):
    return _engine_pick(tmp_path, container_format_selector(container, height, direct_only=direct), formats)


@pytest.mark.parametrize("container,height,picked", [
    ("mp4", 1080, MP4_1080),           # AAC and Opus both copy into MP4
    ("webm", 1080, {"vp9_1080+aopus"}),  # VP9 and Opus for WebM, never H.264 or AAC
    ("mkv", 1080, None),               # Matroska takes whatever the engine ranks best
    ("mp4", 360, MP4_360),
    ("mp4", 720, {"mp4_720"}),         # one combined stream that is already MP4
    ("webm", 480, {"webm_480"}),       # one combined stream that is already WebM
    ("mp4", 480, {"webm_480"}),        # VP9 and Opus both copy into MP4
    ("webm", 240, {"webm_240"}),
    ("mkv", 480, {"webm_480"}),        # a combined WebM stream copied into Matroska
])
def test_engine_picks_streams_that_fit_the_container(tmp_path, container, height, picked):
    code, out, err = _pick(tmp_path, container, height)
    assert code == 0, err
    if picked:
        assert out in picked


@pytest.mark.parametrize("container,height", [
    ("mp4", 240),    # the only 240p stream carries Vorbis, which MP4 cannot hold by copying
    ("webm", 720),   # the only 720p stream is H.264/AAC, which WebM cannot hold
    ("webm", 360),   # H.264 only
    ("mp4", 2160),   # no such height at all
    ("mkv", 2160),
    ("webm", 1440),  # streaming-only height, and not VP9 either
])
def test_engine_reports_unavailable_combinations_and_never_substitutes(tmp_path, container, height):
    code, out, err = _pick(tmp_path, container, height)
    assert code != 0 and out == "" and "Requested format is not available" in err


@pytest.mark.parametrize("audio", ["m4a", "aopus"])
def test_mp4_pairs_video_with_whichever_compatible_audio_exists(tmp_path, audio):
    formats = [f for f in ENGINE if f["format_id"] in (audio, "h264_1080", "vp9_1080")]
    code, out, _ = _pick(tmp_path, "mp4", 1080, formats)
    assert code == 0 and out in {f"h264_1080+{audio}", f"vp9_1080+{audio}"}


def test_explicit_container_never_trades_height_for_container_or_back(tmp_path):
    only_hd = [f for f in ENGINE if f["format_id"] in ("m4a", "h264_1080", "vp9_1080", "aopus")]
    assert _pick(tmp_path, "mp4", 720, only_hd)[0] != 0     # not 1080p, not another container
    assert _pick(tmp_path, "mkv", 1080, only_hd)[0] == 0


def test_auto_height_with_a_container_keeps_the_1080p_cap(tmp_path):
    assert _pick(tmp_path, "mp4", 0)[1] in MP4_1080
    assert _pick(tmp_path, "webm", 0)[:2] == (0, "vp9_1080+aopus")
    taller = ENGINE + [_stream("h264_2160", 2160, "avc1")]
    assert _pick(tmp_path, "mp4", 0, taller)[1] in MP4_1080


def test_bound_selection_still_refuses_streaming_formats(tmp_path):
    hls_only = [f for f in ENGINE if f["format_id"] in ("m4a", "hls_1440")]
    assert _pick(tmp_path, "mp4", 1440, hls_only, direct=False)[0] == 0
    assert _pick(tmp_path, "mp4", 1440, hls_only, direct=True)[0] != 0
    assert _pick(tmp_path, "mp4", 1080, direct=True)[1] in MP4_1080


def test_a_sites_container_label_never_overrides_known_incompatible_codecs(tmp_path):
    h264_labelled_webm = [_stream("a", 480, "avc1", "mp4a", ext="webm")]
    vp8_labelled_mp4 = [_stream("b", 480, "vp8", "vorbis", ext="mp4")]
    assert _pick(tmp_path, "webm", 480, h264_labelled_webm)[0] != 0
    assert _pick(tmp_path, "mp4", 480, vp8_labelled_mp4)[0] != 0
    # The codecs, not the label, decide: each is a valid copy into the other container.
    assert _pick(tmp_path, "mp4", 480, h264_labelled_webm)[:2] == (0, "a")
    assert _pick(tmp_path, "webm", 480, vp8_labelled_mp4)[:2] == (0, "b")


def test_a_sites_container_label_is_trusted_when_codecs_are_not_reported(tmp_path):
    unknown = _stream("u", 720, "unknown", "unknown", ext="webm")
    missing = _stream("m", 360, None, None, ext="mp4")
    del missing["vcodec"], missing["acodec"]
    assert _pick(tmp_path, "webm", 720, [unknown])[:2] == (0, "u")
    assert _pick(tmp_path, "mp4", 360, [missing])[:2] == (0, "m")
    assert _pick(tmp_path, "mp4", 720, [unknown])[0] != 0  # an unreported WebM is not an MP4
    assert _pick(tmp_path, "webm", 360, [missing])[0] != 0


COMPATIBLE_MP4_AUDIO = ["mp4a.40.2", "mp4a.40.5", "aac", "opus", "mp4a.6B", "mp4a.40.34", "mp4a", "ac-3", "ec-3", "mp3"]
INCOMPATIBLE_MP4_AUDIO = ["vorbis", "flac", "pcm_s16le", "dts"]


@pytest.mark.parametrize("identifier", COMPATIBLE_MP4_AUDIO)
def test_mp4_keeps_every_compatible_audio_family_selectable(tmp_path, identifier):
    separate = [_stream("video", 480, "avc1"), _stream("audio", vcodec="none", acodec=identifier, ext="m4a")]
    assert _pick(tmp_path, "mp4", 480, separate)[:2] == (0, "video+audio")
    assert _pick(tmp_path, "mp4", 480, [_stream("both", 480, "avc1", identifier)])[:2] == (0, "both")


@pytest.mark.parametrize("identifier", INCOMPATIBLE_MP4_AUDIO)
def test_mp4_excludes_audio_it_cannot_copy(tmp_path, identifier):
    separate = [_stream("video", 480, "avc1"), _stream("audio", vcodec="none", acodec=identifier, ext="m4a")]
    assert _pick(tmp_path, "mp4", 480, separate)[0] != 0
    assert _pick(tmp_path, "mp4", 480, [_stream("both", 480, "avc1", identifier)])[0] != 0
    # Neither does the container label rescue it.
    assert _pick(tmp_path, "mp4", 480, [_stream("labelled", 480, "avc1", identifier, ext="mp4")])[0] != 0


@pytest.mark.parametrize("identifier", ["mp4a.40.2", "aac", "mp3", "ac-3"])
def test_webm_excludes_audio_it_cannot_copy(tmp_path, identifier):
    separate = [_stream("video", 480, "vp9", ext="webm"),
                _stream("audio", vcodec="none", acodec=identifier, ext="m4a")]
    assert _pick(tmp_path, "webm", 480, separate)[0] != 0
    assert _pick(tmp_path, "webm", 480, [_stream("both", 480, "vp9", identifier, ext="webm")])[0] != 0


def test_a_combined_stream_is_never_paired_with_separate_audio_it_would_replace(tmp_path):
    # An incompatible-audio combined stream must not be chosen as "video" with other audio.
    formats = [_stream("both", 480, "avc1", "vorbis", ext="mp4"),
               _stream("audio", vcodec="none", acodec="mp4a.40.2", ext="m4a")]
    assert _pick(tmp_path, "mp4", 480, formats)[0] != 0


# Object types the "mp4a" family also uses for codecs MP4 is not offered here.
VORBIS_AND_DTS_ALIASES = ["mp4a.DD", "mp4a.dd", "mp4a.A9", "mp4a.a9", "mp4a.AA", "mp4a.AB", "mp4a.AC"]


@pytest.mark.parametrize("identifier", VORBIS_AND_DTS_ALIASES)
def test_mp4_excludes_vorbis_and_dts_however_they_are_spelled(tmp_path, identifier):
    separate = [_stream("video", 480, "avc1"), _stream("audio", vcodec="none", acodec=identifier, ext="m4a")]
    assert _pick(tmp_path, "mp4", 480, separate)[0] != 0
    assert _pick(tmp_path, "mp4", 480, [_stream("both", 480, "avc1", identifier)])[0] != 0
    assert _pick(tmp_path, "mp4", 480, [_stream("labelled", 480, "avc1", identifier, ext="mp4")])[0] != 0


@pytest.mark.parametrize("identifier", ["mp4a.40.2", "mp4a.6B", "mp4a", "mp4a.DDX", "mp4a.40.DD", "mp4a.A5", "mp4a.A6"])
def test_other_mp4a_identifiers_stay_selectable(tmp_path, identifier):
    separate = [_stream("video", 480, "avc1"), _stream("audio", vcodec="none", acodec=identifier, ext="m4a")]
    assert _pick(tmp_path, "mp4", 480, separate)[:2] == (0, "video+audio")


# --- combined and separate streams are ranked together ---------------------------------------


@pytest.mark.parametrize("container,video,audio,ext", [
    ("mp4", "avc1", "mp4a.40.2", "mp4"),
    ("webm", "vp9", "opus", "webm"),
])
@pytest.mark.parametrize("direct", [False, True])
def test_auto_height_prefers_a_compatible_1080p_combined_stream_to_240p_separate_ones(
        tmp_path, container, video, audio, ext, direct):
    formats = [
        _stream("both_1080", 1080, video, audio, ext=ext),
        _stream("v240", 240, video, ext=ext),
        _stream("a", vcodec="none", acodec=audio, ext="m4a" if container == "mp4" else "webm"),
    ]
    assert _pick(tmp_path, container, 0, formats, direct=direct)[:2] == (0, "both_1080")


def test_auto_height_still_pairs_separate_streams_when_they_are_the_best(tmp_path):
    formats = [
        _stream("both_360", 360, "avc1", "mp4a.40.2"),
        _stream("v1080", 1080, "avc1"),
        _stream("a", vcodec="none", acodec="mp4a.40.2", ext="m4a"),
    ]
    assert _pick(tmp_path, "mp4", 0, formats)[:2] == (0, "v1080+a")


def test_a_combined_1080p_stream_in_an_unsupported_codec_does_not_outrank_a_compatible_one(tmp_path):
    formats = [
        _stream("both_1080", 1080, "avc1", "vorbis"),
        _stream("v480", 480, "avc1"),
        _stream("a", vcodec="none", acodec="mp4a.40.2", ext="m4a"),
    ]
    assert _pick(tmp_path, "mp4", 0, formats)[:2] == (0, "v480+a")


# --- silent videos ------------------------------------------------------------------------------

SILENT_MP4 = [_stream("silent", 480, "avc1")]
SILENT_WEBM = [_stream("silent", 480, "vp9", ext="webm")]


@pytest.mark.parametrize("container,formats", [("mp4", SILENT_MP4), ("webm", SILENT_WEBM), ("mkv", SILENT_MP4)])
@pytest.mark.parametrize("height", [480, 0])
@pytest.mark.parametrize("direct", [False, True])
def test_a_genuinely_silent_video_is_selectable_in_every_container(tmp_path, container, formats, height, direct):
    assert _pick(tmp_path, container, height, formats, direct=direct)[:2] == (0, "silent")


def test_silent_selection_matches_auto_and_exact_height_for_the_same_source(tmp_path):
    assert _engine_pick(tmp_path, AUTO, SILENT_MP4)[:2] == (0, "silent")
    assert _engine_pick(tmp_path, quality_format_selector(480), SILENT_MP4)[:2] == (0, "silent")


@pytest.mark.parametrize("container,video,audio_codec,audio_ext", [
    ("mp4", _stream("v", 480, "avc1"), "vorbis", "webm"),
    ("mp4", _stream("v", 480, "avc1"), "mp4a.DD", "m4a"),
    ("webm", _stream("v", 480, "vp9", ext="webm"), "mp4a.40.2", "m4a"),
    ("webm", _stream("v", 480, "vp9", ext="webm"), "mp3", "mp3"),
])
def test_available_audio_in_an_unsupported_codec_is_never_silently_dropped(
        tmp_path, container, video, audio_codec, audio_ext):
    formats = [video, _stream("a", vcodec="none", acodec=audio_codec, ext=audio_ext)]
    assert _pick(tmp_path, container, 480, formats)[0] != 0
    assert _pick(tmp_path, container, 0, formats)[0] != 0
    # Audio carried by the source anywhere in the format list also rules out the silent fallback.
    combined = [video, dict(video, format_id="c", acodec=audio_codec)]
    assert _pick(tmp_path, container, 480, combined)[1] != "v"


def test_compatible_audio_is_still_preferred_to_the_silent_fallback(tmp_path):
    formats = SILENT_MP4 + [_stream("a", vcodec="none", acodec="mp4a.40.2", ext="m4a")]
    assert _pick(tmp_path, "mp4", 480, formats)[:2] == (0, "silent+a")
    formats = SILENT_WEBM + [_stream("a", vcodec="none", acodec="opus", ext="webm")]
    assert _pick(tmp_path, "webm", 480, formats)[:2] == (0, "silent+a")


# --- the finished file ----------------------------------------------------------------


@pytest.mark.parametrize("container", VIDEO_CONTAINERS)
def test_container_is_read_from_the_file_not_its_name(tmp_path, container):
    for actual, head in HEADERS.items():
        path = tmp_path / f"{actual}.bin"
        path.write_bytes(head)
        assert container_matches(path, container) is (actual == container)


@pytest.mark.parametrize("head", [b"", b"media", MOV_HEAD, b"\x1a\x45\xdf\xa3", b"\x1a\x45\xdf\xa3\x80",
                                  ebml_head("matroskb"), ebml_head("")[:6], b"\xff" * 4096])
def test_foreign_or_damaged_files_match_nothing(tmp_path, head):
    path = tmp_path / "x"
    path.write_bytes(head)
    assert not any(container_matches(path, container) for container in VIDEO_CONTAINERS)
    assert not container_matches(tmp_path / "missing", "mp4")


def test_headers_must_be_complete_not_just_start_correctly():
    assert not container_head_matches(b"\x00\x00\x00\x18ftyp", "mp4")            # truncated box
    assert not container_head_matches(b"\x00\x00\x00\x18ftyp3gp5\x00\x00\x00\x00" + b"\x00" * 64, "mp4")
    assert not container_head_matches(b"\x00\x00\x00\x08ftypisom" + b"\x00" * 64, "mp4")  # box too small
    assert not container_head_matches(b"\x00\x00\xff\xffftypisom" + b"\x00" * 16, "mp4")  # box overruns the data
    assert container_head_matches(MP4_HEAD, "mp4")
    whole = ebml_head("webm")
    assert container_head_matches(whole, "webm")
    for cut in range(5, 16):
        assert not container_head_matches(whole[:cut], "webm")
    # A DocType element that claims more bytes than its header holds.
    lying = bytes.fromhex("1a45dfa3" "88" "42868101" "428288" "7765626d")
    assert not container_head_matches(lying + b"\x00" * 32, "webm")
    good = bytes.fromhex("1a45dfa3" "8b" "4282847765626d" "42868101") + bytes(32)
    assert container_head_matches(good, "webm")
    # A DocType found first does not excuse what follows it.
    assert not container_head_matches(bytes.fromhex("1a45dfa3" "8a" "4282847765626d" "428681") + bytes(32), "webm")
    assert not container_head_matches(
        bytes.fromhex("1a45dfa3" "8e" "4282847765626d" "4282847765626d") + bytes(32), "webm")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
@pytest.mark.parametrize("container,codec", [("mp4", "mpeg4"), ("mkv", "mpeg4"), ("webm", "libvpx")])
def test_real_ffmpeg_output_is_recognised(tmp_path, container, codec):
    out = tmp_path / f"t.{container}"
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.2", "-c:v", codec, str(out)],
        capture_output=True, timeout=60,
    )
    if result.returncode:
        pytest.skip("encoder unavailable")
    assert [c for c in VIDEO_CONTAINERS if container_matches(out, c)] == [container]


# --- queue --------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [True, 1, None, "MKV", "avi", "mp4 ", b"mp4", ["mp4"]])
def test_invalid_container_is_refused_not_mapped(manager, bad):
    errors = []
    manager.error.connect(errors.append)
    assert manager.add_url(URL, source_type="video", video_container=bad) is None
    assert errors == ["Choose a valid video format."] and not manager.tasks


@pytest.mark.parametrize("url", [YOUTUBE, URL, "https://h/a.mp4"])
def test_container_needs_the_video_dialog(manager, url):
    errors = []
    manager.error.connect(errors.append)
    assert manager.add_url(url, video_container="mkv") is None
    assert errors == ["A video format can only be chosen for a video download."] and not manager.tasks


def test_auto_adds_nothing_new(manager):
    tid = manager.add_url(URL, source_type="video")
    task = manager.tasks[tid]
    assert task.video_container == "" and task.filename == "video.mp4"
    with db.connect() as conn:
        assert conn.execute("SELECT video_container FROM downloads WHERE id=?", (tid,)).fetchone()[0] == ""
    manager._launch(task)
    command = manager._extractor_procs[tid].args
    assert _selector(command) == AUTO and "--remux-video" not in command


@pytest.mark.parametrize("container", VIDEO_CONTAINERS)
@pytest.mark.parametrize("height", [0, 1080])
def test_choice_reaches_the_engine_and_the_database(manager, container, height):
    options = {"video_height": height} if height else {}
    tid = manager.add_url(URL, source_type="video", video_container=container, **options)
    task = manager.tasks[tid]
    assert (task.source_type, task.backend, task.video_container) == ("video", "yt-dlp", container)
    assert task.filename == f"video.{container}"  # provisional; the finished file decides
    with db.connect() as conn:
        row = conn.execute("SELECT video_height, video_container FROM downloads WHERE id=?", (tid,)).fetchone()
    assert (row[0], row[1]) == (height, container)
    manager._launch(task)
    command = manager._extractor_procs[tid].args
    assert _selector(command) == container_format_selector(container, height)
    assert command[command.index("--remux-video") + 1] == container and URL in command


def test_format_survives_pause_resume_retry_and_restart(manager, queue_env, resumable_stop):
    _sync_spawn(_running(manager))
    tid = manager.add_url(URL, source_type="video", video_height=360, video_container="webm")
    task = manager.tasks[tid]
    expected = container_format_selector("webm", 360)
    manager._launch(task)
    first = manager._extractor_procs[tid]
    first.emit_output(progress(50, 100))
    manager.pause(tid)
    manager.resume(tid)
    second = manager._extractor_procs[tid]
    assert second is not first and _selector(second.args) == expected
    second.finish(1)
    assert task.status == "error" and (task.video_height, task.video_container) == (360, "webm")
    assert task.filename == "video.webm"
    manager.resume(tid)
    third = manager._extractor_procs[tid]
    assert third is not second and _selector(third.args) == expected
    manager.pause(tid)
    restarted, _, _ = queue_env()
    restored = restarted.tasks[tid]
    assert (restored.status, restored.video_height, restored.video_container) == ("paused", 360, "webm")
    _running(restarted)
    _sync_spawn(restarted)
    restarted.resume(tid)
    assert _selector(restarted._extractor_procs[tid].args) == expected


@pytest.mark.parametrize("container", VIDEO_CONTAINERS)
def test_title_and_published_name_follow_the_real_file(manager, container):
    tid = manager.add_url(URL, source_type="video", video_container=container)
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output(TITLE + json.dumps("Clip") + "\n" + progress(40, 100) + progress(100, 100, status="finished"))
    assert task.filename == f"Clip.{container}"
    finish_as(proc, container)
    assert task.status == "completed" and task.filename == f"Clip.{container}"
    assert task.output_path.endswith(f"Clip.{container}") and task.error is None


@pytest.mark.parametrize("container,actual,suffix", [
    ("mkv", "mp4", None),     # right suffix, wrong container inside
    ("webm", "mkv", None),    # Matroska pretending to be WebM
    ("mp4", "webm", None),
    ("mkv", "mkv", ".mp4"),   # right container, wrong suffix
    ("mp4", "mp4", ".mkv"),
])
def test_explicit_container_is_verified_before_publication(manager, container, actual, suffix):
    tid = manager.add_url(URL, source_type="video", video_container=container)
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output(TITLE + json.dumps("Clip") + "\n")
    wrong_suffix = suffix or f".{container}"
    content = HEADERS[actual]
    target = _extractor_private_path(proc).with_suffix(wrong_suffix)
    target.write_bytes(content)
    proc.emit_output(extractor.FINAL_PATH_MARKER + str(target) + "\n")
    proc.finish()
    assert task.status == "error" and task.output_path == ""
    assert task.error == (
        f"Cove could not save this video as {CONTAINER_LABELS[container]} without converting it, "
        "so nothing was kept. Add it again with another format, or use Auto."
    )
    assert not list(Path(task.out_dir).glob("Clip*"))


def test_auto_publication_is_not_inspected(manager):
    tid = manager.add_url(URL, source_type="video")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output(TITLE + json.dumps("Clip") + "\n")
    finish(proc, ".webm")  # whatever the engine produced, as before
    assert task.status == "completed" and task.filename == "Clip.webm"


@pytest.mark.parametrize("height,container,expected", [
    (1080, "mkv", "This video has no 1080p version that can be saved as MKV without converting it. "
                  "Add it again with another resolution or format, or use Auto."),
    (0, "mp4", "This video cannot be saved as MP4 without converting it. "
               "Add it again with another format, or use Auto."),
    (720, "", "The selected 720p resolution is not available for this video right now. "
              "Add it again to choose another resolution, or use Auto."),
])
def test_unavailable_choice_is_a_clear_error(manager, height, container, expected):
    options = {**({"video_height": height} if height else {}),
               **({"video_container": container} if container else {})}
    tid = manager.add_url(URL, source_type="video", **options)
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output("ERROR: [x] " + URL + ": Requested format is not available\n")
    proc.finish(1)
    assert task.status == "error" and task.error == expected
    assert "SECRET" not in task.error and not manager._extractor_procs and task.output_path == ""


def test_failed_conversion_is_reported_honestly(manager):
    tid = manager.add_url(URL, source_type="video", video_container="webm")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output("ERROR: Postprocessing: Conversion failed!\n")
    proc.finish(1)
    assert task.status == "error" and task.error == (
        "Cove could not save this video as WebM without converting it, so nothing was kept. "
        "Add it again with another format, or use Auto."
    )


# --- schema and persistence ----------------------------------------------------------------


def test_v9_database_upgrades_with_every_row_on_auto(tmp_path):
    import sqlite3
    path = tmp_path / "v9.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(db.SCHEMA)
        for migration in db._MIGRATIONS[:9]:
            for sql in migration:
                try:
                    conn.execute(sql)
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):
                        raise
        conn.execute("PRAGMA user_version=9")
        conn.execute("INSERT INTO downloads (url,out_dir,created_at,source_type,backend,video_height) "
                     "VALUES (?,?,?,?,?,?)", (URL, str(tmp_path), 1.0, "video", "yt-dlp", 720))
    db.init(path)
    with db.connect(path) as conn:
        columns = {r["name"]: r for r in conn.execute("PRAGMA table_info(downloads)")}
        assert columns["video_container"]["notnull"] == 1 and columns["video_container"]["dflt_value"] == "''"
        row = conn.execute("SELECT * FROM downloads").fetchone()
        assert (row["video_container"], row["video_height"]) == ("", 720)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db._MIGRATIONS) == 11
        task = queue._task_from_persisted_row(row)
        assert (task.video_container, task.video_height) == ("", 720)


def test_legacy_row_without_the_column_is_auto():
    class Row(dict):
        def keys(self):
            return list(super().keys())

    row = Row(id=1, url=URL, out_dir="/d", connections=1, speed_limit_kbps=0, filename=None,
              status="queued", total_bytes=0, completed_bytes=0, created_at=1.0, segments=0)
    assert queue._task_from_persisted_row(row).video_container == ""


@pytest.mark.parametrize("stored", ["avi", "MP4", 1, b"mp4", "mp4\x00", " mkv"])
def test_unreadable_saved_format_fails_closed(queue_env, stored):
    q, _, _ = queue_env()
    with db.connect() as conn:
        # SQLite's column affinity is advisory: a damaged file can hold any value.
        row = _row(conn, url=URL, backend="yt-dlp", source_type="video", video_container=stored)
    restarted, _, _ = queue_env()
    assert row["id"] not in restarted.tasks
    with db.connect() as conn:
        saved = conn.execute("SELECT status, error FROM downloads WHERE id=?", (row["id"],)).fetchone()
    assert (saved["status"], saved["error"]) == ("error", queue.VIDEO_FORMAT_UNREADABLE)


# --- dialog and main window -------------------------------------------------------------------


def test_dialog_offers_auto_mp4_mkv_webm_with_auto_default(fake_lookup):
    dialog, _, _ = make_dialog()
    assert isinstance(dialog.format, QComboBox)
    assert [dialog.format.itemText(i) for i in range(dialog.format.count())] == ["Auto", "MP4", "MKV", "WebM"]
    assert dialog.format.currentIndex() == 0 and dialog.get_video_container() == ""
    assert dialog.format.isEnabled()  # no lookup is needed to choose a format
    assert dialog.quality.currentText() == dialog.AUTO_LABEL and dialog.get_video_height() == 0


@pytest.mark.parametrize("index,container", [(0, ""), (1, "mp4"), (2, "mkv"), (3, "webm")])
def test_dialog_reports_only_an_application_owned_value(fake_lookup, index, container):
    dialog, _, _ = make_dialog()
    dialog.format.setCurrentIndex(index)
    assert dialog.get_video_container() == container
    dialog.format.setItemData(index, "mp4; --exec x")
    assert dialog.get_video_container() == ""


def test_format_and_quality_are_independent_in_the_dialog(fake_lookup):
    dialog, field, _ = make_dialog()
    dialog.quality.addItem("1080p (1920\u00d71080)", 1080)
    dialog.quality.setCurrentIndex(1)
    dialog.format.setCurrentIndex(2)
    assert (dialog.get_video_height(), dialog.get_video_container()) == (1080, "mkv")
    field.setText("https://h/other")  # a new address forgets the lookup, not the format
    assert dialog.get_video_height() == 0 and dialog.get_video_container() == "mkv"


@pytest.mark.parametrize("height,container,extra", [
    (0, "", {}),
    (0, "mkv", {"video_container": "mkv"}),
    (1080, "", {"video_height": 1080}),
    (1080, "webm", {"video_height": 1080, "video_container": "webm"}),
])
def test_download_button_passes_only_real_choices(monkeypatch, height, container, extra):
    dialog = Mock(Accepted=1)
    dialog.return_value.exec.return_value = 1
    dialog.return_value.get_url.return_value = URL
    dialog.return_value.get_video_height.return_value = height
    dialog.return_value.get_video_container.return_value = container
    dialog.return_value.get_audio_choice.return_value = ""
    monkeypatch.setattr(main_window, "AddVideoDialog", dialog, raising=False)
    window = Mock()
    window.queue.find_duplicate.return_value = None
    main_window.MainWindow._download_video(window)
    window.queue.add_url.assert_called_once_with(URL, source_type="video", intake="manual", **extra)


@pytest.mark.parametrize("container,video,audio,ext", [
    ("mp4", "avc1", "mp4a.40.2", "mp4"),
    ("webm", "vp9", "opus", "webm"),
])
def test_a_combined_stream_is_only_a_candidate_when_its_own_audio_fits(tmp_path, container, video, audio, ext):
    # yt-dlp keeps a combined stream's own audio and drops any separately chosen audio,
    # so a combined stream whose audio cannot be copied must not be picked as the video.
    separate_audio = _stream("a", vcodec="none", acodec=audio, ext="m4a")
    unfit = _stream("unfit_1080", 1080, video, "flac", ext=ext)
    fit = _stream("fit_480", 480, video, audio, ext=ext)
    assert _pick(tmp_path, container, 0, [unfit, separate_audio])[0] != 0
    assert _pick(tmp_path, container, 0, [unfit, fit, separate_audio])[:2] == (0, "fit_480")


@pytest.mark.parametrize("container,video,audio,wrong_ext,right_ext,audio_ext", [
    ("webm", "vp9", "opus", "mp4", "webm", "webm"),
    ("mp4", "vp9", "mp4a.40.2", "webm", "mp4", "m4a"),
])
@pytest.mark.parametrize("direct", [False, True])
def test_a_combined_stream_with_unreported_audio_does_not_displace_compatible_separate_streams(
        tmp_path, container, video, audio, wrong_ext, right_ext, audio_ext, direct):
    # Without acodec metadata yt-dlp assumes the stream carries audio and drops the paired audio.
    unreported = _stream("unreported_1080", 1080, video, ext=wrong_ext)
    del unreported["acodec"]
    formats = [
        unreported,
        _stream("v480", 480, video, ext=right_ext),
        _stream("a", vcodec="none", acodec=audio, ext=audio_ext),
    ]
    assert _pick(tmp_path, container, 0, formats, direct=direct)[:2] == (0, "v480+a")


# --- verification happens on the file that is published ---------------------------------------


def _work(tmp_path, content=b"x" * 5000):
    destination = tmp_path / "dest"
    destination.mkdir()
    work = output_paths.create_work_directory(destination)
    source = work.path / "movie.mkv"
    source.write_bytes(content)
    return work, source, destination


def test_publication_hands_the_pinned_files_header_to_the_verifier(tmp_path):
    work, source, destination = _work(tmp_path, HEADERS["mkv"] + b"y" * 5000)
    seen = []
    published = output_paths.publish_output(
        work, source, "Clip.mkv", verify_head=seen.append, head_bytes=64)
    assert seen == [HEADERS["mkv"][:64]]
    assert published.read_bytes().startswith(HEADERS["mkv"])


def test_a_refusing_verifier_publishes_nothing(tmp_path):
    work, source, destination = _work(tmp_path)

    def refuse(_head):
        raise queue._WrongContainerError("no")

    with pytest.raises(queue._WrongContainerError):
        output_paths.publish_output(work, source, "Clip.mkv", verify_head=refuse)
    assert source.exists() and [p.name for p in destination.iterdir() if not p.name.startswith(".")] == []


def test_stale_reported_name_still_falls_back_to_the_one_real_file(manager):
    tid = manager.add_url(URL, source_type="video", video_container="mkv")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output(TITLE + json.dumps("Clip") + "\n")
    real = _extractor_private_path(proc).with_suffix(".mkv")
    real.write_bytes(HEADERS["mkv"])
    # yt-dlp names a file that is not the one it left behind.
    proc.emit_output(extractor.FINAL_PATH_MARKER + str(real.with_suffix(".mp4")) + "\n")
    proc.finish()
    assert task.status == "completed" and task.filename == "Clip.mkv" and task.error is None


# --- EBML sizes ---------------------------------------------------------------------------------


def _vint(length, *, all_ones=False, value=0):
    """An EBML size of `length` bytes: all value bits set (unknown size) or a definite value."""
    bits = 7 * length
    number = (1 << bits) - 1 if all_ones else value
    return ((1 << bits) | number).to_bytes(length, "big")


@pytest.mark.parametrize("length", range(1, 9))
def test_every_width_of_unknown_size_is_refused_where_a_definite_size_is_required(length):
    unknown = _vint(length, all_ones=True)
    assert _ebml_number(unknown, 0, keep_marker=False) is None
    # One less than "all ones" is an ordinary, definite size.
    largest = _vint(length, value=(1 << (7 * length)) - 2)
    assert _ebml_number(largest, 0, keep_marker=False) == ((1 << (7 * length)) - 2, length)
    assert _ebml_number(_vint(length, value=1), 0, keep_marker=False) == (1, length)
    # An element ID may legitimately have every bit set; only sizes are special.
    assert _ebml_number(unknown, 0, keep_marker=True) == (int.from_bytes(unknown, "big"), length)


@pytest.mark.parametrize("length", range(1, 9))
def test_unknown_size_header_is_not_recognised_whatever_follows_it(length):
    children = bytes.fromhex("42868101" "4282847765626d") + bytes(64)
    whole = bytes.fromhex("1a45dfa3") + _vint(length, all_ones=True) + children
    assert not container_head_matches(whole, "webm")
    matroska = bytes.fromhex("1a45dfa3") + _vint(length, all_ones=True) + bytes.fromhex(
        "42868101" "428288") + b"matroska" + bytes(64)
    assert not container_head_matches(matroska, "mkv")


@pytest.mark.parametrize("length", range(1, 9))
def test_unknown_size_doctype_is_not_recognised(length):
    body = bytes.fromhex("42868101") + bytes.fromhex("4282") + _vint(length, all_ones=True) + b"webm" + bytes(64)
    header = bytes.fromhex("1a45dfa3") + bytes([0x80 | 12]) + body
    assert not container_head_matches(header, "webm")


@pytest.mark.parametrize("width", [1, 2, 3, 8])
def test_ordinary_headers_with_wider_definite_sizes_are_still_recognised(width):
    doctype = bytes.fromhex("4282") + _vint(width, value=4) + b"webm"
    children = bytes.fromhex("42868101") + doctype
    header = bytes.fromhex("1a45dfa3") + _vint(width, value=len(children)) + children + bytes(64)
    assert container_head_matches(header, "webm")
    assert not container_head_matches(header, "mkv")


def _ftyp(size, brand=b"isom", extra=64):
    box = size.to_bytes(4, "big") + b"ftyp" + brand + bytes(4) + b"mp42"
    return box + bytes(max(0, size - len(box))) + bytes(extra)


@pytest.mark.parametrize("size", [16, 20, 24, 32, 64])
def test_ftyp_boxes_made_of_whole_brand_entries_are_recognised(size):
    assert container_head_matches(_ftyp(size), "mp4")


@pytest.mark.parametrize("size", [17, 18, 19, 21, 22, 23, 30, 33])
def test_ftyp_box_that_ends_inside_a_brand_entry_is_refused(size):
    assert not container_head_matches(_ftyp(size), "mp4")


# --- an interrupted remux is never resumed into -----------------------------------------------

NL = chr(10)


def _paused_remux(manager, container="mp4", *, final=True):
    """A task paused while its remux was writing: kept stream next to a final-named partial file."""
    tid = manager.add_url(URL, source_type="video", video_height=240, video_container=container)
    task = manager.tasks[tid]
    manager._launch(task)
    first = manager._extractor_procs[tid]
    first.emit_output(TITLE + json.dumps("Clip") + NL)
    work = _extractor_private_path(first).parent
    (work / "movie.webm").write_bytes(b"the downloaded stream")
    if final:
        (work / f"movie.{container}").write_bytes(b"half a remux")
    return task, first, work


def _stop(manager, task, proc):
    manager.pause(task.id)
    proc.finish(-15)
    assert task.status == "paused" and task.id in manager._extractor_paused_work


@pytest.mark.parametrize("container", ["mp4", "mkv"])
def test_resume_starts_fresh_when_the_final_named_output_exists(manager, resumable_stop, container):
    _sync_spawn(_running(manager))
    task, first, work = _paused_remux(manager, container)
    _stop(manager, task, first)
    manager.resume(task.id)
    second = manager._extractor_procs[task.id]
    fresh = _extractor_private_path(second).parent
    assert second is not first and task.status == "active"
    assert fresh != work and fresh.is_dir() and list(fresh.iterdir()) == []
    assert not work.exists(), "the old private directory is retired and cleaned"
    assert manager._extractor_work[task.id].path == fresh
    assert task.filename == "Clip." + container, "the title found by the first run is kept"
    # And that run completes normally, leaving nothing behind.
    second.emit_output(TITLE + json.dumps("Clip") + NL)
    target = fresh / f"movie.{container}"
    target.write_bytes(HEADERS[container])
    second.emit_output(extractor.FINAL_PATH_MARKER + str(target) + NL)
    second.finish(0)
    assert task.status == "completed" and task.output_path.endswith("Clip." + container)
    assert not list(Path(task.out_dir).glob(".cove-work-*"))


@pytest.mark.parametrize("scratch", ["movie.temp.mp4", "movie.fv.mp4", "movie.fa.m4a", "movie.fv.mp4.part",
                                     "movie.fv.mp4.ytdl"])
def test_resume_reuses_the_directory_when_only_streams_and_scratch_files_exist(manager, resumable_stop, scratch):
    _sync_spawn(_running(manager))
    task, first, work = _paused_remux(manager, "mp4", final=False)
    (work / scratch).write_bytes(b"kept")
    _stop(manager, task, first)
    manager.resume(task.id)
    second = manager._extractor_procs[task.id]
    assert _extractor_private_path(second).parent == work
    assert (work / scratch).read_bytes() == b"kept" and (work / "movie.webm").exists()


def test_a_final_named_file_of_another_container_does_not_force_a_restart(manager, resumable_stop):
    _sync_spawn(_running(manager))
    task, first, work = _paused_remux(manager, "mp4", final=False)
    (work / "movie.mkv").write_bytes(b"not this task's target")
    _stop(manager, task, first)
    manager.resume(task.id)
    assert _extractor_private_path(manager._extractor_procs[task.id]).parent == work


def test_auto_resume_reuses_the_directory_exactly_as_before(manager, resumable_stop):
    _sync_spawn(_running(manager))
    tid = manager.add_url(URL, source_type="video")
    task = manager.tasks[tid]
    manager._launch(task)
    first = manager._extractor_procs[tid]
    work = _extractor_private_path(first).parent
    (work / "movie.mp4").write_bytes(b"whatever is here")
    _stop(manager, task, first)
    manager.resume(tid)
    second = manager._extractor_procs[tid]
    assert _extractor_private_path(second).parent == work and (work / "movie.mp4").exists()


def test_an_uninspectable_directory_is_not_reused(manager, resumable_stop, monkeypatch):
    _sync_spawn(_running(manager))
    task, first, work = _paused_remux(manager, "mp4", final=False)
    _stop(manager, task, first)
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if os.fspath(path).endswith("movie.mp4"):
            raise PermissionError("cannot tell")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(queue.os, "lstat", lstat)
    manager.resume(task.id)
    fresh = _extractor_private_path(manager._extractor_procs[task.id]).parent
    assert fresh != work


@pytest.mark.parametrize("how", ["queue", "scheduler"])
def test_queue_wide_and_scheduled_pauses_share_the_protection(manager, resumable_stop, how):
    _sync_spawn(_running(manager))
    task, first, work = _paused_remux(manager, "mp4")
    if how == "queue":
        manager.stop_queue()
    else:
        manager.set_scheduler_allowed(False)
    first.finish(-15)
    assert task.status == "paused" and task.id in manager._extractor_paused_work
    if how == "queue":
        manager.start_queue()
    else:
        manager.set_scheduler_allowed(True)
    second = manager._extractor_procs[task.id]
    assert second is not first and _extractor_private_path(second).parent != work and not work.exists()
