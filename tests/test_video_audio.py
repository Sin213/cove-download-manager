"""Audio-only downloads (MP3, M4A, Opus) from the Download video dialog."""

import functools
import json
import shutil
import sqlite3
import subprocess
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cove import db, extractor, main_window, queue
from cove.extractor import (
    AUDIO_CHOICES,
    audio_format_selector,
    container_head_matches,
    ytdlp_command,
)
from tests.test_queue import _row, _running, _sync_spawn, fake_process, queue_env  # noqa: F401
from tests.test_video_download import (  # noqa: F401
    TITLE, URL, YOUTUBE, manager, progress, resumable_stop,
)
from tests.test_video_format import HEADERS, MP4_HEAD
from tests.test_video_quality import (  # noqa: F401
    INFO, _engine_pick, _selector, _stream, fake_lookup, make_dialog,
)

NL = "\n"
CONVERTING = "__COVE_POSTPROCESS__:ExtractAudio started" + NL
OPUS_HEAD = b"OggS\x00\x02" + b"\x00" * 20 + b"\x01\x13" + b"OpusHead\x01\x02" + b"\x00" * 64
AUDIO_HEADS = {
    "mp3": b"ID3\x04\x00\x00\x00\x00\x00\x23TSSE" + b"\x00" * 64,
    "m4a": b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00M4A isomiso2" + b"\x00" * 64,
    "opus": OPUS_HEAD,
}
CHOICES = tuple(AUDIO_CHOICES)


@pytest.fixture(autouse=True)
def ffmpeg_present(monkeypatch, request):
    if "real_engine" not in request.fixturenames:
        monkeypatch.setattr("cove.hls.resolve_ffmpeg", lambda **_: "/usr/bin/ffmpeg")


def add(manager, choice="mp3-320", **options):
    task = manager.tasks[manager.add_url(URL, source_type="video", audio_choice=choice, **options)]
    manager._launch(task)
    return task, manager._extractor_procs.get(task.id)


def work_of(proc):
    return Path(proc.environment.value("COVE_YTDLP_WORK"))


def deliver(proc, name, content):
    target = work_of(proc) / name
    target.write_bytes(content)
    proc.emit_output(extractor.FINAL_PATH_MARKER + str(target) + NL)
    proc.finish()


# --- choices and selection ------------------------------------------------------


def test_choices_are_exactly_the_offered_formats_and_bitrates():
    assert {k: v for k, v in AUDIO_CHOICES.items() if k.startswith("mp3")} == {
        "mp3-128": ("mp3", 128), "mp3-192": ("mp3", 192), "mp3-256": ("mp3", 256), "mp3-320": ("mp3", 320)}
    assert {v[0] for v in AUDIO_CHOICES.values()} == {"mp3", "m4a", "opus"} and len(AUDIO_CHOICES) == 6


@pytest.mark.parametrize("bad", ["mp3", "mp3-64", "MP3-320", "flac", "mp3-320 --exec x", None, 1])
def test_choice_is_validated_before_it_reaches_the_engine(bad):
    with pytest.raises(ValueError):
        ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", audio=bad or "0")


@pytest.mark.parametrize("options", [{"height": 720}, {"container": "mkv"}])
def test_an_audio_command_refuses_video_restrictions(options):
    with pytest.raises(ValueError):
        ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", audio="m4a", **options)


def test_no_audio_choice_leaves_the_video_command_exactly_as_it_was():
    command = ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", height=720, container="mkv")
    assert command == ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", height=720, container="mkv", audio="")
    assert not {"-x", "--audio-format", "--ppa", "--replace-in-metadata"} & set(command)


ENGINE = [
    _stream("a_m4a", vcodec="none", acodec="mp4a.40.2", ext="m4a"),
    _stream("a_opus", vcodec="none", acodec="opus", ext="webm"),
    _stream("v1080", 1080, "avc1.640028"),
    _stream("both360", 360, "avc1", "mp4a.40.2"),
    _stream("both2160", 2160, "vp9", "opus", ext="webm"),
    _stream("sb", 90, "none", "none", "mhtml", "mhtml"),
]
SILENT = [_stream("v1080", 1080), _stream("v360", 360, "vp9", ext="webm")]


def _without(*names):
    return [f for f in ENGINE if f["format_id"] not in names]


def _hls(entry):
    return dict(entry, protocol="m3u8_native")


@pytest.mark.parametrize("fmt,formats,picked", [
    ("m4a", ENGINE, "a_m4a"), ("opus", ENGINE, "a_opus"),
    # Another audio-only stream is converted before any video is transferred.
    ("m4a", _without("a_m4a"), "a_opus"), ("opus", _without("a_opus"), "a_m4a"),
    # Only combined streams: a compatible codec first, and 4K only when nothing smaller exists.
    ("m4a", _without("a_m4a", "a_opus"), "both360"),
    ("opus", _without("a_m4a", "a_opus"), "both360"),
    ("mp3", _without("a_m4a", "a_opus"), "both360"),
    ("mp3", _without("a_m4a", "a_opus", "both360"), "both2160"),
])
def test_engine_prefers_audio_only_streams_then_the_smallest_sufficient_source(tmp_path, fmt, formats, picked):
    assert _engine_pick(tmp_path, audio_format_selector(fmt), formats)[:2] == (0, picked)


def test_mp3_takes_an_audio_only_stream(tmp_path):
    assert _engine_pick(tmp_path, audio_format_selector("mp3"), ENGINE)[1] in {"a_m4a", "a_opus"}


@pytest.mark.parametrize("fmt", ["mp3", "m4a", "opus"])
def test_a_silent_video_is_refused_before_anything_is_transferred(tmp_path, fmt):
    code, _, error = _engine_pick(tmp_path, audio_format_selector(fmt), SILENT)
    assert code != 0 and "Requested format is not available" in error


@pytest.mark.parametrize("fmt", ["mp3", "m4a", "opus"])
def test_a_source_with_unreported_codecs_is_still_tried(tmp_path, fmt):
    unknown = [{"format_id": "source", "ext": "webm", "protocol": "https", "height": 1080}]
    assert _engine_pick(tmp_path, audio_format_selector(fmt), unknown)[:2] == (0, "source")


@pytest.mark.parametrize("fmt", ["mp3", "m4a", "opus"])
@pytest.mark.parametrize("ext", ["mp3", "MP3", "ape", "m4b", "ogg", "wma", "shn", "aif", "ac3"])
def test_an_audio_file_without_reported_codecs_still_beats_a_video(tmp_path, fmt, ext):
    """Archive.org lists its audio files next to the videos and reports no codecs for either."""
    listed = [{"format_id": "sound", "ext": ext, "protocol": "https"},
              {"format_id": "original", "ext": "mp4", "protocol": "https", "height": 360}]
    assert _engine_pick(tmp_path, audio_format_selector(fmt), listed)[:2] == (0, "sound")


@pytest.mark.parametrize("fmt", ["mp3", "m4a", "opus"])
@pytest.mark.parametrize("known", [{"vcodec": "theora", "acodec": "vorbis"}, {"height": 480}, {"width": 640}])
def test_an_audio_suffix_does_not_hide_a_known_video(tmp_path, fmt, known):
    listed = [{"format_id": "sound", "ext": "oga", "protocol": "https"},
              {"format_id": "film", "ext": "ogg", "protocol": "https", **known}]
    assert _engine_pick(tmp_path, audio_format_selector(fmt), listed)[:2] == (0, "sound")
    assert _engine_pick(tmp_path, audio_format_selector(fmt), listed[1:])[:2] == (0, "film")  # when it is all there is


@pytest.mark.parametrize("fmt", ["mp3", "m4a", "opus"])
def test_bound_selection_uses_only_direct_http(tmp_path, fmt):
    bound = audio_format_selector(fmt, direct_only=True)
    streaming = [_hls(f) for f in ENGINE if f["format_id"] != "sb"] + [_hls({"format_id": "sound", "ext": "oga"})]
    assert _engine_pick(tmp_path, bound, streaming)[0] != 0
    direct = dict(ENGINE[3], format_id="direct360")
    assert _engine_pick(tmp_path, bound, [*streaming, direct])[1] == "direct360"
    command = ytdlp_command(YOUTUBE, "o", "yt-dlp", source_address="127.0.0.2", audio=f"{fmt}-320" if fmt == "mp3" else fmt)
    assert _selector(command) == bound and command[command.index("--source-address") + 1] == "127.0.0.2"


# --- real engines -----------------------------------------------------------------


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    """Short local sources served over HTTP; skipped without the real engines."""
    ffmpeg, ffprobe, engine = shutil.which("ffmpeg"), shutil.which("ffprobe"), shutil.which("yt-dlp")
    if not (ffmpeg and ffprobe and engine):
        pytest.skip("yt-dlp and FFmpeg are not installed")
    root = tmp_path_factory.mktemp("media")
    sound = ["-f", "lavfi", "-i", "anoisesrc=color=pink:duration=2:sample_rate=48000"]
    picture = ["-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=2"]
    video = ["-c:v", "mpeg4"]
    for name, args in {
        "aac.mp4": [*sound, *picture, *video, "-ac", "2", "-c:a", "aac"],
        "opus.mkv": [*sound, *picture, *video, "-ac", "2", "-c:a", "libopus"],
        "native.mp3": [*sound, "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k"],
        "native.m4a": [*sound, "-ac", "2", "-c:a", "aac"],
        "surround.mkv": [*sound, *picture, *video, "-af", "aformat=channel_layouts=5.1(side)", "-c:a", "ac3"],
        "silent.mp4": [*picture, *video],
        "low.mkv": ["-f", "lavfi", "-i", "sine=duration=2:sample_rate=22050", *picture, *video, "-c:a", "flac"],
        # An audio track that is announced but never has any sound in it.
        "empty.mkv": ["-i", str(root / "aac.mp4"), "-c", "copy", "-bsf:a", "noise=drop=1"],
    }.items():
        done = subprocess.run([ffmpeg, "-y", "-v", "error", *args, str(root / name)], capture_output=True, text=True)
        if done.returncode:
            pytest.skip("this FFmpeg build cannot make the fixtures: " + done.stderr[-200:])
    # A combined video that calls itself an M4A.
    shutil.copy(root / "aac.mp4", root / "mislabelled.m4a")
    # The same four seconds in one-second segments: whole, with one gone for good, and with one refused at first.
    subprocess.run([ffmpeg, "-y", "-v", "error", "-stream_loop", "1", "-i", str(root / "aac.mp4"), "-c:v", "mpeg2video", "-g", "10",
                    "-c:a", "aac", "-hls_time", "1", "-hls_list_size", "0", str(root / "whole.m3u8")], check=True)
    playlist = (root / "whole.m3u8").read_text()
    assert playlist.count("#EXTINF") >= 4
    (root / "missing.m3u8").write_text(playlist.replace("whole2.ts", "gone.ts"))
    (root / "flaky.m3u8").write_text(playlist.replace("whole2.ts", "flaky.ts"))
    shutil.copy(root / "whole2.ts", root / "flaky.ts")

    class Handler(SimpleHTTPRequestHandler):
        refused = 0

        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path == "/flaky.ts" and Handler.refused < 2:
                Handler.refused += 1
                return self.send_error(503)
            super().do_GET()

        def guess_type(self, path):
            return "application/octet-stream"

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", root, Handler
    server.shutdown()
    server.server_close()


@pytest.fixture
def real_engine(media, tmp_path):
    base, root, site = media
    work = tmp_path / "work"
    work.mkdir()

    def run(name, choice, *extra):
        command = ytdlp_command(base + name, str(work / "movie.%(ext)s"), shutil.which("yt-dlp"),
                                print_title=True, audio=choice)
        command[1:1] = extra
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=90)

    run.work, run.root, run.site = work, root, site
    return run


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-of", "json", "-show_streams", "-show_format", str(path)],
                         capture_output=True, text=True)
    info = json.loads(out.stdout)
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"], check=True)
    return [(s["codec_type"], s["codec_name"]) for s in info["streams"]], info


@pytest.mark.parametrize("source,choice,codec,kbps", [
    ("aac.mp4", "mp3-320", "mp3", 320), ("aac.mp4", "mp3-128", "mp3", 128),
    ("aac.mp4", "m4a", "aac", None), ("aac.mp4", "opus", "opus", None),
    ("opus.mkv", "opus", "opus", None), ("opus.mkv", "m4a", "aac", None),
    ("native.mp3", "mp3-128", "mp3", 128),   # a smaller target is honoured even for MP3 audio
    ("native.mp3", "mp3-320", "mp3", 192),   # nothing is gained by encoding MP3 audio upwards
    ("native.m4a", "m4a", "aac", None),
    ("mislabelled.m4a", "m4a", "aac", None),
    ("surround.mkv", "opus", "opus", None),  # libopus refuses this layout unless it is mixed down
    ("low.mkv", "mp3-320", "mp3", 320), ("low.mkv", "mp3-256", "mp3", 256),  # MP3 caps low sample rates at 160
    ("low.mkv", "m4a", "aac", None),         # best available: whatever this source and the encoder allow
])
def test_real_engine_leaves_one_genuine_audio_file(real_engine, source, choice, codec, kbps):
    result = real_engine(source, choice)
    suffix = AUDIO_CHOICES[choice][0]
    assert result.returncode == 0, result.stderr
    (target,) = real_engine.work.iterdir()  # no source or scratch file is left
    assert target.suffix == f".{suffix}"
    assert extractor.FINAL_PATH_MARKER + str(target) in result.stdout
    assert CONVERTING.strip() in result.stdout + result.stderr
    streams, info = probe(target)
    assert streams == [("audio", codec)] and 1.8 < float(info["format"]["duration"]) < 2.3
    if kbps:
        assert info["streams"][0]["bit_rate"] == str(kbps * 1000)
    assert container_head_matches(target.read_bytes()[:extractor.HEAD_BYTES], suffix)


@pytest.mark.parametrize("source,choice", [("aac.mp4", "m4a"), ("opus.mkv", "opus")])
def test_compatible_audio_is_copied_not_converted(real_engine, source, choice):
    def packets(path):
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=size",
                              "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True)
        return [line.strip(",") for line in out.stdout.split()]

    assert real_engine(source, choice).returncode == 0
    (target,) = real_engine.work.iterdir()
    assert packets(target) == packets(real_engine.root / source)


def test_real_engine_reports_a_source_without_audio(real_engine):
    result = real_engine("silent.mp4", "mp3-320")
    assert result.returncode != 0 and not list(real_engine.work.glob("*.mp3"))
    assert "unable to obtain file audio codec" in result.stderr


@pytest.mark.parametrize("choice", ["mp3-320", "mp3-128", "m4a", "opus"])
def test_real_engine_refuses_an_audio_track_without_any_sound(real_engine, choice):
    result = real_engine("empty.mkv", choice)
    assert result.returncode != 0 and extractor.FINAL_PATH_MARKER not in result.stdout
    assert "Postprocessing" in result.stderr


@pytest.mark.parametrize("choice", ["", "mp3-320", "m4a", "opus"])  # "" is an ordinary video
def test_a_missing_segment_fails_instead_of_leaving_a_shorter_file(real_engine, choice):
    suffix = AUDIO_CHOICES[choice][0] if choice else "mp4"
    result = real_engine("missing.m3u8", choice)
    assert result.returncode != 0 and extractor.FINAL_PATH_MARKER not in result.stdout
    assert not (real_engine.work / f"movie.{suffix}").exists()


@pytest.mark.parametrize("choice", ["", "mp3-320"])
@pytest.mark.parametrize("playlist", ["whole.m3u8", "flaky.m3u8"])  # flaky: one segment is refused twice, then served
def test_a_segmented_source_is_complete_even_when_a_segment_needs_a_retry(real_engine, playlist, choice):
    real_engine.site.refused = 0
    result = real_engine(playlist, choice)
    assert result.returncode == 0, result.stderr
    assert real_engine.site.refused == (2 if playlist == "flaky.m3u8" else 0)
    (target,) = real_engine.work.iterdir()
    streams, info = probe(target)
    assert ("audio", "mp3" if choice else "aac") in streams and len(streams) == (1 if choice else 2)
    assert 3.8 < float(info["format"]["duration"]) < 4.4


def test_a_source_the_engine_transfers_with_ffmpeg_still_works(real_engine):
    """Clips and some streams are cut by FFmpeg, which has to know the working suffix."""
    result = real_engine("native.m4a", "mp3-320", "--downloader", "ffmpeg")
    assert result.returncode == 0, result.stderr
    (target,) = real_engine.work.iterdir()
    assert target.suffix == ".mp3" and probe(target)[0] == [("audio", "mp3")]


# --- headers ----------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["mp3", "m4a", "opus"])
def test_audio_headers_are_told_apart_from_each_other_and_from_video(fmt):
    heads = {**AUDIO_HEADS, "video-mp4": MP4_HEAD, "mkv": HEADERS["mkv"], "webm": HEADERS["webm"],
             "vorbis": OPUS_HEAD.replace(b"OpusHead", b"\x01vorbis\x00"),
             "m4v": AUDIO_HEADS["m4a"].replace(b"ftypM4A ", b"ftypM4V "),
             "adts": b"\xff\xf1\x50\x80" + b"\x00" * 64, "empty": b"", "short": AUDIO_HEADS[fmt][:3]}
    assert [name for name, head in heads.items() if container_head_matches(head, fmt)] == [fmt]


def test_a_bare_mpeg_layer_three_frame_is_mp3():
    assert container_head_matches(b"\xff\xfb\xe0\x64" + b"\x00" * 64, "mp3")


# --- queue ---------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["mp3", "mp3-64", "MP3-320", "mp4", 320, None, True, b"m4a", ["m4a"]])
def test_invalid_choice_is_refused_not_mapped(manager, bad):
    errors = []
    manager.error.connect(errors.append)
    assert manager.add_url(URL, source_type="video", audio_choice=bad) is None
    assert errors == ["Choose a valid audio format."] and not manager.tasks


@pytest.mark.parametrize("options", [{"video_height": 720}, {"video_container": "mkv"}])
def test_audio_is_never_combined_with_a_video_choice(manager, options):
    errors = []
    manager.error.connect(errors.append)
    assert manager.add_url(URL, source_type="video", audio_choice="m4a", **options) is None
    assert errors == ["Choose a valid audio format."] and not manager.tasks


@pytest.mark.parametrize("url", [YOUTUBE, URL, "https://h/a.mp3"])
def test_audio_needs_the_video_dialog(manager, url):
    errors = []
    manager.error.connect(errors.append)
    assert manager.add_url(url, audio_choice="m4a") is None
    assert errors == ["Audio only can only be chosen for a video download."] and not manager.tasks


@pytest.mark.parametrize("choice", CHOICES)
def test_choice_reaches_the_engine_the_database_and_the_music_folder(manager, tmp_path, choice):
    manager.settings.category_dirs.Music = str(tmp_path / "music")
    task, proc = add(manager, choice)
    fmt, kbps = AUDIO_CHOICES[choice]
    assert (task.source_type, task.backend, task.audio_choice) == ("video", "yt-dlp", choice)
    assert (task.video_height, task.video_container) == (0, "")
    assert task.filename == f"audio.{fmt}" and task.out_dir == str(tmp_path / "music")
    with db.connect() as conn:
        row = conn.execute("SELECT audio_choice, category FROM downloads WHERE id=?", (task.id,)).fetchone()
    assert tuple(row) == (choice, "Music")
    assert _selector(proc.args) == audio_format_selector(fmt) and "[height=" not in _selector(proc.args)
    assert proc.args[proc.args.index("--audio-format") + 1] == fmt
    assert proc.args[proc.args.index("--audio-quality") + 1] == f"{kbps}K"
    assert "--remux-video" not in proc.args


def test_a_video_download_is_unchanged(manager):
    task = manager.tasks[manager.add_url(URL, source_type="video")]
    manager._launch(task)
    args = manager._extractor_procs[task.id].args
    assert task.audio_choice == "" and task.filename == "video.mp4" and "-x" not in args


def test_choice_survives_pause_resume_retry_and_restart(manager, queue_env, resumable_stop):
    _sync_spawn(_running(manager))
    task, first = add(manager, "mp3-192")
    first.emit_output(progress(50, 100))
    manager.pause(task.id)
    manager.resume(task.id)
    second = manager._extractor_procs[task.id]
    assert second is not first and second.args[1:] == first.args[1:]
    second.finish(1)
    assert (task.status, task.audio_choice, task.filename) == ("error", "mp3-192", "audio.mp3")
    manager.resume(task.id)
    third = manager._extractor_procs[task.id]
    assert third is not second and "192K" in third.args
    manager.pause(task.id)
    restarted, _, _ = queue_env()
    restored = restarted.tasks[task.id]
    assert (restored.status, restored.audio_choice) == ("paused", "mp3-192")
    _sync_spawn(_running(restarted))
    restarted.resume(task.id)
    assert "192K" in restarted._extractor_procs[task.id].args


@pytest.mark.parametrize("choice,label", [("mp3-320", "Converting"), ("m4a", "Extracting"), ("opus", "Extracting")])
def test_progress_then_processing_then_completion(manager, choice, label):
    task, proc = add(manager, choice)
    fmt = AUDIO_CHOICES[choice][0]
    proc.emit_output(TITLE + json.dumps("Song / Live") + NL + progress(40, 100, stream="movie.webm"))
    assert task.filename == f"Song _ Live.{fmt}"
    assert main_window.task_status_label(task) == "Downloading" and task.completed_bytes == 40
    proc.emit_output(progress(100, 100, stream="movie.webm", status="finished") + CONVERTING)
    assert (task.phase, main_window.task_status_label(task)) == ("converting", label)
    assert task.download_speed == 0 and task.completed_bytes < task.total_bytes  # never shown as finished
    deliver(proc, f"movie.{fmt}", AUDIO_HEADS[fmt])
    assert (task.status, task.filename, task.phase, task.error) == ("completed", f"Song _ Live.{fmt}", "", None)
    assert Path(task.output_path).read_bytes() == AUDIO_HEADS[fmt]
    assert task.total_bytes == task.completed_bytes == len(AUDIO_HEADS[fmt])
    assert not list(Path(task.out_dir).glob(".cove-work-*"))


def test_an_existing_file_is_never_overwritten(manager):
    task, proc = add(manager, "m4a")
    Path(task.out_dir).mkdir(parents=True, exist_ok=True)
    (Path(task.out_dir) / "Clip.m4a").write_bytes(b"mine")
    proc.emit_output(TITLE + json.dumps("Clip") + NL)
    deliver(proc, "movie.m4a", AUDIO_HEADS["m4a"])
    assert task.status == "completed" and task.filename != "Clip.m4a" and task.filename.endswith(".m4a")
    assert (Path(task.out_dir) / "Clip.m4a").read_bytes() == b"mine"


@pytest.mark.parametrize("name,content", [
    ("movie.mp3", MP4_HEAD),               # a video wearing the right suffix
    ("movie.mp4", MP4_HEAD),               # the source itself
    ("movie.m4a", AUDIO_HEADS["m4a"]),     # another audio format
    ("movie.mp3", b""),
])
def test_only_the_requested_audio_format_is_published(manager, name, content):
    task, proc = add(manager, "mp3-320")
    proc.emit_output(TITLE + json.dumps("Clip") + NL)
    deliver(proc, name, content)
    assert task.status == "error" and task.output_path == ""
    assert task.error == ("Cove could not save this audio as MP3, so nothing was kept. "
                          "Add it again with another audio format.")
    assert not list(Path(task.out_dir).glob("Clip*")) and not list(Path(task.out_dir).glob(".cove-work-*"))


NO_AUDIO = "Cove found no audio it can download at this address."


@pytest.mark.parametrize("output,expected", [
    ("ERROR: [x] a: Requested format is not available", NO_AUDIO),
    ("ERROR: Postprocessing: WARNING: unable to obtain file audio codec with ffprobe", NO_AUDIO),
    ("ERROR: Postprocessing: audio conversion failed: Conversion failed!",
     "Cove could not save this audio as M4A, so nothing was kept. Add it again with another audio format."),
    ("ERROR: Unsupported URL: http://h/watch?token=SECRET", NO_AUDIO),
    ("ERROR: HTTP Error 403", "The audio could not be downloaded (yt-dlp exit code 1). "
                              "The site may require sign-in or block downloads."),
])
def test_failures_are_explained_without_leaking_the_address(manager, output, expected):
    task, proc = add(manager, "m4a")
    (work_of(proc) / "movie.webm").write_bytes(b"source")
    proc.emit_output(output + NL)
    proc.finish(1)
    assert (task.status, task.error, task.output_path) == ("error", expected, "")
    left = [p.name for p in Path(task.out_dir).iterdir() if not p.name.startswith("cove.db")]
    assert not left, "neither the source nor a partial file is left"


def test_missing_ffmpeg_fails_before_any_transfer(manager, monkeypatch):
    monkeypatch.setattr("cove.hls.resolve_ffmpeg", lambda **_: None)
    task, proc = add(manager)
    assert proc is None and task.status == "error"
    assert task.error == "FFmpeg is required to save audio. Install FFmpeg, then retry this download."
    video = manager.tasks[manager.add_url(URL + "&v", source_type="video")]
    manager._launch(video)
    assert video.id in manager._extractor_procs, "an ordinary video download is not affected"


# --- interruption ------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["movie.webm.part", "movie.webm", "movie.mka", "movie.{fmt}"])
@pytest.mark.parametrize("choice", ["mp3-320", "m4a", "opus"])
def test_an_interrupted_audio_download_never_reuses_its_bytes(manager, resumable_stop, choice, name):
    """By then the site may offer another source, and the engine would continue any file it finds."""
    _sync_spawn(_running(manager))
    fmt = AUDIO_CHOICES[choice][0]
    task, first = add(manager, choice)
    work = work_of(first)
    (work / name.format(fmt=fmt)).write_bytes(AUDIO_HEADS[fmt])  # looks valid, but is only the beginning
    first.emit_output(TITLE + json.dumps("Clip") + NL + progress(40, 100) + CONVERTING)
    first.finish_on_terminate = False
    manager.pause(task.id)
    assert work.exists() and task.status == "active", "nothing is touched while the engine may still write"
    first.finish(-15)
    assert task.status == "paused" and not work.exists()
    manager.resume(task.id)
    second = manager._extractor_procs[task.id]
    assert work_of(second) != work and list(work_of(second).iterdir()) == []
    assert (task.completed_bytes, task.total_bytes) == (0, 0)
    deliver(second, f"movie.{fmt}", AUDIO_HEADS[fmt])
    assert task.status == "completed" and task.filename == f"Clip.{fmt}"


def test_an_unconfirmed_stop_leaves_the_directory_alone_and_still_starts_fresh(manager, monkeypatch):
    """The Windows fake has no PID, so the exit of its worker cannot be confirmed."""
    monkeypatch.setattr(queue, "sys", SimpleNamespace(platform="win32"))
    _sync_spawn(_running(manager))
    task, first = add(manager, "m4a")
    work = work_of(first)
    (work / "movie.webm.part").write_bytes(b"maybe still written")
    manager.pause(task.id)
    assert task.status == "paused" and (work / "movie.webm.part").exists()
    manager.resume(task.id)
    assert work_of(manager._extractor_procs[task.id]) != work


def test_pausing_a_resumed_audio_download_that_still_waits_keeps_it_paused(manager, resumable_stop):
    _sync_spawn(_running(manager))
    manager.settings.max_concurrent = 1
    task, _ = add(manager)
    manager.pause(task.id)
    other = manager.tasks[manager.add_url(URL + "&other", source_type="video")]
    manager._launch(other)
    manager.resume(task.id)
    assert task.status == "queued"
    manager.pause(task.id)
    assert task.status == "paused" and list(manager._extractor_procs) == [other.id]


# --- schema ---------------------------------------------------------------------------------


def test_v10_database_upgrades_with_every_row_still_a_video(tmp_path):
    path = tmp_path / "v10.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(db.SCHEMA)
        for migration in db._MIGRATIONS[:10]:
            for sql in migration:
                try:
                    conn.execute(sql)
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):
                        raise
        conn.execute("PRAGMA user_version=10")
        # A row from the removed MP3 conversion feature must not become an audio download.
        conn.execute("INSERT INTO downloads (url,out_dir,created_at,source_type,backend,video_height,"
                     "video_container,convert_mp3) VALUES (?,?,?,?,?,?,?,?)",
                     (URL, str(tmp_path), 1.0, "video", "yt-dlp", 720, "mkv", 1))
    db.init(path)
    with db.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db._MIGRATIONS) == 11
        task = queue._task_from_persisted_row(conn.execute("SELECT * FROM downloads").fetchone())
    assert (task.audio_choice, task.video_height, task.video_container) == ("", 720, "mkv")


@pytest.mark.parametrize("stored", [
    {"audio_choice": "mp3"}, {"audio_choice": "mp3-999"}, {"audio_choice": "M4A"}, {"audio_choice": 1},
    {"audio_choice": b"m4a"}, {"audio_choice": " opus"},
    {"audio_choice": "m4a", "video_height": 720}, {"audio_choice": "m4a", "video_container": "mp4"},
    # Only the video dialog's engine can honour a choice.
    {"audio_choice": "m4a", "backend": "ffmpeg", "source_type": ""}, {"audio_choice": "m4a", "backend": "aria2"},
    {"audio_choice": "m4a", "source_type": ""},
])
def test_unreadable_saved_choice_fails_closed(queue_env, stored):
    queue_env()
    with db.connect() as conn:
        row = _row(conn, **{"url": URL, "backend": "yt-dlp", "source_type": "video", **stored})
    restarted, _, _ = queue_env()
    assert row["id"] not in restarted.tasks
    with db.connect() as conn:
        saved = conn.execute("SELECT status, error FROM downloads WHERE id=?", (row["id"],)).fetchone()
    assert tuple(saved) == ("error", queue.AUDIO_CHOICE_UNREADABLE)


# --- dialog -----------------------------------------------------------------------------------


def _items(combo):
    return [combo.itemText(i) for i in range(combo.count())]


def _pick_item(combo, text):
    combo.setCurrentIndex(combo.findText(text))
    assert combo.currentText() == text


def _visible(dialog):
    return [name for name in ("quality", "format", "audio_format", "audio_quality")
            if not getattr(dialog, name).isHidden()]


def test_dialog_opens_on_video(fake_lookup):
    dialog, _, _ = make_dialog()
    assert _items(dialog.mode) == ["Video", "Audio only"] and dialog.mode.currentText() == "Video"
    assert _visible(dialog) == ["quality", "format"] and dialog.get_audio_choice() == ""


def test_audio_mode_offers_formats_and_honest_quality_without_a_lookup(fake_lookup):
    dialog, _, plan = make_dialog()
    _pick_item(dialog.mode, "Audio only")
    assert _visible(dialog) == ["audio_format", "audio_quality"]
    assert _items(dialog.audio_format) == ["MP3", "M4A", "Opus"]
    assert _items(dialog.audio_quality) == ["320 kbps", "256 kbps", "192 kbps", "128 kbps"]
    assert dialog.audio_quality.isEnabled() and dialog.get_audio_choice() == "mp3-320"
    _pick_item(dialog.audio_quality, "192 kbps")
    assert dialog.get_audio_choice() == "mp3-192"
    for text, choice in (("M4A", "m4a"), ("Opus", "opus")):
        _pick_item(dialog.audio_format, text)
        assert _items(dialog.audio_quality) == ["Best available"] and dialog.get_audio_choice() == choice
    _pick_item(dialog.audio_format, "MP3")
    assert dialog.get_audio_choice() == "mp3-192", "the chosen bitrate is remembered"
    plan.assert_not_called()
    assert not fake_lookup.instances[0].started


def test_switching_modes_keeps_the_address_the_preview_and_both_sets_of_choices(fake_lookup):
    dialog, field, plan = make_dialog()
    field.setText(URL)
    dialog.info_btn.click()
    lookup = fake_lookup.instances[0]
    lookup.deliver(lookup.started[0][0], INFO)
    _pick_item(dialog.quality, INFO.choices[2].label)
    _pick_item(dialog.format, "MKV")
    _pick_item(dialog.mode, "Audio only")
    assert (dialog.get_video_height(), dialog.get_video_container()) == (0, ""), "no old restriction leaks"
    assert dialog.get_url() == URL and not dialog.info_title.isHidden() and not dialog.info_meta.isHidden()
    assert "resolution" not in dialog.status.text()
    _pick_item(dialog.audio_format, "Opus")
    _pick_item(dialog.mode, "Video")
    assert (dialog.get_video_height(), dialog.get_video_container()) == (1080, "mkv")
    assert dialog.get_audio_choice() == "" and dialog.status.text() == "Choose a resolution below."
    _pick_item(dialog.mode, "Audio only")
    assert dialog.get_audio_choice() == "opus"
    assert len(lookup.started) == 1 and plan.call_count == 1, "switching modes makes no request"


def test_switching_modes_does_not_stretch_the_dialog(fake_lookup):
    dialog, _, _ = make_dialog()
    dialog.show()
    QApplication.processEvents()
    height = dialog.height()
    for mode in ("Audio only", "Video", "Audio only", "Video"):
        _pick_item(dialog.mode, mode)
        QApplication.processEvents()
        assert dialog.height() == height
    dialog.close()


def test_a_failed_lookup_leaves_audio_available_and_says_so(fake_lookup):
    dialog, field, _ = make_dialog()
    _pick_item(dialog.mode, "Audio only")
    field.setText(URL)
    dialog.info_btn.click()
    lookup = fake_lookup.instances[0]
    lookup.deliver(lookup.started[0][0], None, "It failed.")
    assert dialog.status.text() == "It failed. You can still download the audio."
    _pick_item(dialog.mode, "Video")
    assert dialog.status.text() == "It failed. You can still download with Auto."
    field.setText(URL + "&other")
    _pick_item(dialog.mode, "Audio only")
    assert dialog.status.text() == "", "an old address's result is not brought back"
    assert dialog.get_audio_choice() == "mp3-320"


def test_an_unexpected_dialog_value_is_refused_rather_than_becoming_a_video(fake_lookup, manager):
    dialog, _, _ = make_dialog()
    _pick_item(dialog.mode, "Audio only")
    dialog.audio_quality.setItemData(0, "mp3-320 --exec x")
    assert manager.add_url(URL, source_type="video", audio_choice=dialog.get_audio_choice()) is None
    assert not manager.tasks


def test_tab_order_follows_the_visible_controls(fake_lookup):
    dialog, field, _ = make_dialog()
    field.setText(URL)
    dialog.show()
    dialog.activateWindow()
    dialog.mode.setFocus()
    _pick_item(dialog.mode, "Audio only")
    assert dialog.focusWidget() is dialog.mode, "changing the mode does not move the focus"
    order = []
    for _ in range(2):
        QTest.keyClick(dialog.focusWidget(), Qt.Key_Tab)
        order.append(dialog.focusWidget())
    assert order == [dialog.audio_format, dialog.audio_quality]


@pytest.mark.parametrize("choice,extra", [("", {}), ("mp3-256", {"audio_choice": "mp3-256"})])
def test_download_button_passes_only_a_real_choice(monkeypatch, choice, extra):
    dialog = Mock(Accepted=1)
    dialog.return_value.exec.return_value = 1
    dialog.return_value.get_url.return_value = URL
    dialog.return_value.get_video_height.return_value = 0
    dialog.return_value.get_video_container.return_value = ""
    dialog.return_value.get_audio_choice.return_value = choice
    monkeypatch.setattr(main_window, "AddVideoDialog", dialog, raising=False)
    window = Mock()
    window.queue.find_duplicate.return_value = None
    main_window.MainWindow._download_video(window)
    window.queue.add_url.assert_called_once_with(URL, source_type="video", intake="manual", **extra)
