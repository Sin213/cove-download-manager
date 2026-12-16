"""Explicit video intake, extraction and publication without an external engine."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QDialogButtonBox, QLineEdit

from cove import db, debrid, diagnostics, dialogs, extractor, gofile, main_window, output_paths, queue
from cove.api_server import task_snapshot
from cove.output_paths import validate_public_filename
from tests.test_queue import _extractor_private_path, _row, fake_process, queue_env


URL = "http://h/watch?token=SECRET"
YOUTUBE = "https://www.youtube.com/watch?v=fake"
TITLE = "__COVE_TITLE__:"
PRINT = "before_dl:" + TITLE + "%(title)j"
INVALID = ["ftp://h/watch", "magnet:?xt=urn:btih:" + "a" * 40, "file:///C:/video",
           "https://h:abc/x", "http://h:65536",
           "  ", "https://", "http://[invalid", URL + " https://h/other", URL + "\n" + URL]


@pytest.fixture
def manager(queue_env, fake_process, tmp_path, monkeypatch):
    monkeypatch.setattr(extractor, "resolve_ytdlp", lambda: "fake-yt-dlp")
    q, _, _ = queue_env(torrent_support_enabled=True)
    q.settings.category_dirs.Videos = str(tmp_path / "videos")
    return q


@pytest.mark.parametrize("url", INVALID + ["https://mega.nz/folder/abc", "https://gofile.io/d/abc"])
def test_refuse_video(manager, url):
    errors = []
    manager.error.connect(errors.append)
    assert manager.add_url(url, source_type="video") is None
    assert len(errors) == 1 and not manager.tasks
    if "mega.nz" in url:
        assert errors == [debrid.MEGA_FOLDER_INTAKE_MESSAGE]
    elif "gofile.io" in url:
        assert errors == [gofile.INTAKE_MESSAGE]
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM downloads").fetchone()[0] == 0


def test_missing_engine(manager, monkeypatch):
    monkeypatch.setattr(extractor, "resolve_ytdlp", lambda: None)
    errors = []
    manager.error.connect(errors.append)
    assert manager.prepare_url(URL, source_type="video") is None
    assert errors == ["yt-dlp is required for this video download"]


@pytest.mark.parametrize("url", [URL, YOUTUBE, "https://h/a.m3u8", "https://h/a.zip",
                                 "https://archive.org/details/item"])
def test_video_prepare_commit_restart(manager, url):
    p = manager.prepare_url(url, source_type="video", cookies="private")
    assert p is not None
    assert (p.backend, p.filename, p.category) == ("yt-dlp", "video.mp4", "Videos")
    assert p.out_dir == manager.settings.category_dirs.Videos
    tid = manager.commit_prepared(p)
    assert manager.tasks[tid].cookies == ""
    assert manager.find_duplicate(url, source_type="video")
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM downloads WHERE id=?", (tid,)).fetchone()
    task = manager.tasks[tid] = queue._task_from_persisted_row(row)
    assert (task.source_type, task.backend, task.cookies) == ("video", "yt-dlp", "")
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    assert PRINT in proc.args
    proc.finish(1)


def test_completed_video_history_after_restart(manager, queue_env):
    tid = manager.add_url(URL + "#first", source_type="video")
    manager._launch(manager.tasks[tid])
    finish(manager._extractor_procs[tid])
    assert manager.tasks[tid].status == "completed"
    restarted, _, _ = queue_env()
    assert tid not in restarted.tasks
    match = restarted.find_duplicate("http://H:80/watch?token=SECRET#other", source_type="video")
    assert (match.category, match.task_id, match.filename) == ("completed", tid, "video.mp4")
    assert restarted.find_duplicate("http://h/watch?token=other", source_type="video") is None


def test_ordinary_routes_ignore_title(manager):
    assert manager.prepare_url(URL).backend == "aria2"
    tid = manager.add_url(YOUTUBE, filename="original.mp4")
    task = manager.tasks[tid]
    assert task.backend == "yt-dlp"
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    assert PRINT not in proc.args
    proc.emit_output(TITLE + '"Other"\n')
    assert task.filename == "original.mp4"
    proc.finish(1)


def test_pasted_youtube_title_survives_restart_and_retry(manager):
    prepared = manager.prepare_url(YOUTUBE, cookies="discard-this", intake="manual")
    assert (prepared.backend, prepared.category) == ("yt-dlp", "Videos")
    assert prepared.out_dir == manager.settings.download_dir
    dedicated = manager.prepare_url(YOUTUBE, source_type="video")
    assert dedicated.out_dir == manager.settings.category_dirs.Videos
    tid = manager.commit_prepared(prepared)
    assert manager.find_duplicate(YOUTUBE).task_id == tid
    assert manager.find_duplicate(YOUTUBE, source_type="video").task_id == tid
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM downloads WHERE id=?", (tid,)).fetchone()
    task = manager.tasks[tid] = queue._task_from_persisted_row(row)
    assert row["category"] == "Videos"
    assert (task.source_type, task.out_dir, task.cookies) == ("video", manager.settings.download_dir, "")
    manager._launch(task)
    first = manager._extractor_procs[tid]
    assert PRINT in first.args and "--add-header" not in first.args
    first.emit_output(TITLE + '"Old title"\n')
    first.finish(1)
    manager._launch(task)
    assert task.filename == "video.mp4"
    second = manager._extractor_procs[tid]
    second.emit_output(TITLE + '"New   title"\n')
    finish(second, ".webm")
    assert task.status == "completed" and Path(task.output_path).name == "New title.webm"


@pytest.mark.parametrize("success", [True, False])
def test_pasted_youtube_title_privacy(manager, monkeypatch, caplog, success):
    log = diagnostics.DiagLogger()
    monkeypatch.setattr(diagnostics, "emit", log.emit)
    caplog.set_level("DEBUG")
    tid = manager.add_url(YOUTUBE, intake="manual")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output(TITLE + '"Private title"\n')
    if not success:
        monkeypatch.setattr(queue, "publish_output", Mock(side_effect=PermissionError("Private title")))
    finish(proc)
    window = SimpleNamespace(_notified_status={}, _tray=Mock(),
                             settings=SimpleNamespace(notify_on_complete=True, notify_on_error=True))
    main_window.MainWindow._maybe_notify(window, task)
    body = window._tray.showMessage.call_args.args[1]
    assert log.records() and "Private title" not in json.dumps(log.records()) + caplog.text
    if success:
        assert task.status == "completed" and body == task.filename == "Private title.mp4"
    else:
        assert task.status == "error" and body.startswith("Video\n") and "Private title" not in body


@pytest.mark.parametrize("url,explicit,expected", [
    (YOUTUBE, "chosen.mp4", "chosen.mp4"),
    ("https://archive.org/details/Example_item", None, "Example_item.webm"),
    ("https://commons.wikimedia.org/wiki/File:Example.webm", None, "Example.webm"),
])
def test_plain_extractor_keeps_requested_or_page_name(manager, url, explicit, expected):
    tid = manager.add_url(url, filename=explicit)
    task = manager.tasks[tid]
    assert (task.source_type, task.backend) == (queue.SOURCE_PLAIN, "yt-dlp")
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    assert PRINT not in proc.args
    proc.emit_output(TITLE + '"Other"\n')
    finish(proc, ".webm")
    assert task.status == "completed" and Path(task.output_path).name == expected


@pytest.mark.parametrize("url,backend,filename,category", [
    ("https://h/files/a.zip", "aria2", None, "Archives"),
    ("https://h/live/feed.m3u8", "ffmpeg", "feed.mp4", "Videos"),
])
def test_plain_non_extractor_routes(manager, monkeypatch, url, backend, filename, category):
    monkeypatch.setattr("shutil.which", lambda name: name)
    p = manager.prepare_url(url)
    assert (p.url, p.source_type, p.backend, p.filename, p.category) == (
        url, queue.SOURCE_PLAIN, backend, filename, category,
    )
    assert p.out_dir == manager._resolve_category_dir(url)


@pytest.mark.parametrize("url,address", [(URL, ""), (YOUTUBE, "10.0.0.1"),
                                         ("https://archive.org/details/item", ""),
                                         ("https://commons.wikimedia.org/wiki/File:A.webm", "")])
def test_title_argv(url, address):
    def command(**kwargs):
        return extractor.ytdlp_command(url, "output", "engine", source_address=address, **kwargs)

    original = command()
    assert command(print_title=False) == original
    args = command(print_title=True)
    index = args.index(PRINT)
    assert args.pop(index) == PRINT and args.pop(index - 1) == "--print"
    if url == URL:
        assert args[1:5] == ["--ignore-config", "--no-plugin-dirs", "--playlist-items", "1"]
        del args[1:5]
    assert args == original


def test_title_parser():
    for line in ['"outside"', TITLE + "oops", TITLE + "null", TITLE + "[]", TITLE + "42"]:
        assert extractor.parse_ytdlp_title(line) is None
    title = 'A "quote"\n\U0001f600'
    assert extractor.parse_ytdlp_title(TITLE + json.dumps(title)) == title
    stem = extractor.video_title_stem(' .A  B<>:"/\\|?*\u202e\ud800\n. ')
    assert stem.startswith("A B") and not set('<>:"/\\|?*\u202e\ud800\n').intersection(stem)
    assert extractor.video_title_stem(" .. \u202e") == "video"


@pytest.fixture
def running(manager):
    with db.connect() as conn:
        row = _row(conn, source_type="video", backend="yt-dlp", url=URL,
                   out_dir=manager.settings.category_dirs.Videos, filename="video.mp4")
    task = queue._task_from_persisted_row(row)
    manager.tasks[task.id] = task
    task.cookies = "never-send-this"
    manager._launch(task)
    return task, manager._extractor_procs[task.id]


def finish(proc, suffix=".mp4", reported=True):
    target = _extractor_private_path(proc).with_suffix(suffix)
    target.write_bytes(b"media")
    if reported:
        proc.emit_output(extractor.FINAL_PATH_MARKER + str(target) + "\n")
    proc.finish()


def progress(done, total="NA", *, estimate="NA", speed="NA", stream="movie.f395.mp4",
             status="downloading"):
    return (f"__COVE_PROGRESS__:{status}\t{done}\t{total}\t{estimate}\t{speed}\t"
            f"{json.dumps(stream)}\n")


MERGING = "__COVE_POSTPROCESS__:Merger started\n"


def test_resume_counts_already_downloaded_video(manager, running):
    task, first = running
    work = _extractor_private_path(first).parent
    (work / "movie.f395.mp4").write_bytes(b"x" * 1000)
    manager.pause(task.id)
    manager._launch(task)
    proc = manager._extractor_procs[task.id]
    assert _extractor_private_path(proc).parent == work
    proc.emit_output("__COVE_SIZE__:1500\n" + progress("NA", 1000, status="finished"))
    proc.emit_output(progress(200, 500, stream="movie.f251.webm"))
    assert (task.completed_bytes, task.total_bytes) == (1200, 1500)


def render_row(task):
    item, bar = Mock(), Mock()
    window = SimpleNamespace(_items={task.id: item}, _bars={task.id: bar})
    main_window.MainWindow._render(window, task)
    return dict(call.args for call in item.setText.call_args_list), bar


def test_active_percentage_floors_large_byte_counts(running):
    task, proc = running
    proc.emit_output(progress(2**60 - 1, 2**60))
    _, bar = render_row(task)
    assert bar.setValue.call_args.args == (99,)
    assert bar.setFormat.call_args.args == ("99%",)


def test_completed_unknown_size_cell_and_snapshot(running):
    task, proc = running
    proc.emit_output(progress(512))
    assert render_row(task)[0][main_window.COL_SIZE] == "512 B"
    task.status = "completed"
    task.completed_bytes = task.total_bytes = 0
    assert task_snapshot(task)["progress_percent"] == 0.0
    cells, bar = render_row(task)
    assert cells[main_window.COL_SIZE] == "—"
    bar.setValue.assert_called_once_with(100)


def test_completed_aria2_without_total_keeps_received_size(running):
    task, _ = running
    task.backend, task.status = "aria2", "completed"
    task.completed_bytes, task.total_bytes = 512, 0
    cells, _ = render_row(task)
    assert cells[main_window.COL_SIZE] == "512 B"


@pytest.mark.parametrize("outcome", ["completed", "publish_error", "engine_error"])
def test_snapshot_never_rounds_unpublished_video_to_complete(running, outcome):
    task, proc = running
    proc.emit_output(progress(475960, 475961))
    downloading = task_snapshot(task)["progress_percent"]
    proc.emit_output(progress(475961, 475961, status="finished") + MERGING)
    merging = task_snapshot(task)["progress_percent"]
    if outcome == "engine_error":
        proc.finish(1)
    else:
        finish(proc, ".zip" if outcome == "publish_error" else ".mp4")
    final = task_snapshot(task)["progress_percent"]
    if outcome == "completed":
        assert task.status == "completed" and final == 100
    else:
        assert task.status == "error" and final < 100
    assert (downloading, merging) == (99.99, 99.99)


@pytest.mark.parametrize("backend", ["aria2", "ffmpeg"])
def test_other_snapshot_rounding_unchanged(running, backend):
    task, _ = running
    task.backend = backend
    task.completed_bytes, task.total_bytes = 475960, 475961
    assert task_snapshot(task)["progress_percent"] == 100


@pytest.mark.parametrize("done,total", [(2**63 - 1, "NA"), (10, 2**63 - 1)])
def test_overflowing_stream_does_not_poison_next_update(running, done, total):
    task, proc = running
    proc.emit_output(progress(100, 500, speed=12))
    proc.emit_output(progress(done, total, speed=999, stream="movie.f251.webm"))
    rejected = (task.completed_bytes, task.total_bytes, task.download_speed)
    proc.emit_output(progress(200, 500, speed=24))
    assert (task.completed_bytes, task.total_bytes, task.download_speed) == (200, 500, 24)
    assert rejected == (100, 500, 12)
    # The rejected sample must not become the baseline for B's next valid delta.
    proc.emit_output(progress(50, 100, speed=36, stream="movie.f251.webm"))
    assert (task.completed_bytes, task.total_bytes, task.download_speed) == (250, 600, 36)


@pytest.mark.parametrize("total,estimate,expected", [
    ("NA", "null", 0), ("null", 8000, 8000), (9000, 8000, 9000),
])
def test_stream_bytes_and_nullable_speed(running, total, estimate, expected):
    task, proc = running
    proc.emit_output("__COVE_SIZE__:null\r\n")
    line = progress(2048, total, estimate=estimate, speed=512.0)
    proc.emit_output(line[:23])
    assert task.completed_bytes == 0
    proc.emit_output(line[23:].rstrip("\n") + "\r")
    assert (task.completed_bytes, task.total_bytes, task.download_speed) == (2048, expected, 512)
    proc.emit_output("\n" + progress(3000, total, estimate=estimate, speed="null"))
    assert (task.completed_bytes, task.total_bytes, task.download_speed) == (3000, expected, 0)


def test_hls_video_estimates_with_audio_only_combined_size(running):
    task, proc = running
    audio_size = 11783129
    proc.emit_output(f"__COVE_SIZE__:{audio_size}\n")
    before_stream = task.total_bytes
    # Format 616+251. Replay the observed estimates with representative byte samples.
    for count, estimate, expected in [
        (712, 712, 0),
        (1024, 199360, 199360),
        (100000, 19900000, 19900000),
        (12000000, 96000000, 96000000),
        (60000000, 170000000, 170000000),
        (90000000, 134000000, 134000000),
        (160000000, 134000000, 0),
        (190000000, "NA", 0),
    ]:
        proc.emit_output(progress(count, estimate=estimate, stream="movie.f616.mp4"))
        assert task.total_bytes != audio_size
        assert (task.completed_bytes, task.total_bytes) == (count, expected)
        assert task.status == "active" and task_snapshot(task)["progress_percent"] < 100
    assert before_stream == 0
    proc.emit_output(progress(190000000, stream="movie.f616.mp4", status="finished"))
    for count in (1024, audio_size):
        proc.emit_output(progress(count, audio_size, stream="movie.f251.webm"))
        assert (task.completed_bytes, task.total_bytes) == (190000000 + count, 0)
        assert task.status == "active" and task_snapshot(task)["progress_percent"] < 100
    proc.emit_output(MERGING)
    assert task.phase == "merging" and task.total_bytes == 0 and task.status == "active"
    finish(proc)
    assert (task.status, task.completed_bytes, task.total_bytes) == ("completed", 5, 5)


@pytest.mark.parametrize("estimate", [8000, 7999, "NA"])
def test_exhausted_or_missing_estimate_becomes_unknown(running, estimate):
    task, proc = running
    proc.emit_output(progress(2000, estimate=12000))
    assert task.total_bytes == 12000
    proc.emit_output(progress(8000, estimate=estimate))
    assert (task.completed_bytes, task.total_bytes) == (8000, 0)


def test_mixed_stream_sizes_ignore_combined_until_all_exact(running):
    task, proc = running
    proc.emit_output("__COVE_SIZE__:20000\n")
    assert task.total_bytes == 0
    proc.emit_output(progress(6000, 6000, status="finished"))
    assert task.total_bytes == 20000
    audio = "movie.f251.webm"
    proc.emit_output(progress(500, estimate=4000, stream=audio))
    assert (task.completed_bytes, task.total_bytes) == (6500, 10000)
    proc.emit_output(progress(1000, 15000, stream=audio))
    assert (task.completed_bytes, task.total_bytes) == (7000, 21000)


def test_combined_bytes_across_video_and_audio(running):
    task, proc = running
    proc.emit_output("__COVE_SIZE__:475961\n")
    audio = "movie.f251.webm"
    for line, done in [
        (progress(120000, 223779), 120000),
        (progress(223779, 223779, status="finished"), 223779),
        (progress(1024, 252182, stream=audio), 224803),
        (progress(252182, 252182, stream=audio), 475960),
        (progress(252182, 252182, stream=audio, status="finished"), 475960),
    ]:
        proc.emit_output(line)
        assert (task.completed_bytes, task.total_bytes) == (done, 475961)
        assert task.status == "active"
        assert task.interpolated_completed_bytes() < task.total_bytes


def test_new_stream_expands_unknown_combined_total(running):
    task, proc = running
    proc.emit_output("__COVE_SIZE__:NA\n" + progress(6000, 6000, status="finished"))
    assert (task.completed_bytes, task.total_bytes) == (5999, 6000)
    # A newly discovered stream changes the denominator, never the bytes already received.
    proc.emit_output(progress(50, 4000, stream="movie.f251.webm"))
    assert (task.completed_bytes, task.total_bytes) == (6050, 10000)


def test_progress_resists_garbage_and_bounds_unterminated_input(manager, running):
    task, proc = running
    proc.emit_output(progress(2000, 5000))
    proc.emit_output("[download] 100% of 5MiB\n__COVE_PROGRESS__:garbage\n")
    proc.emit_output('__COVE_PROGRESS__:downloading\t4000\t5000\tNA\tNA\t"' + "x" * 100000)
    assert len(manager._extractor_line_buffer[task.id]) < 65536
    proc.emit_output('"\n')
    assert (task.completed_bytes, task.total_bytes) == (2000, 5000)
    proc.emit_output(progress(2500, 5000))
    assert task.completed_bytes == 2500


@pytest.mark.parametrize("fragmented", [False, True])
def test_oversized_final_report_blocks_single_file_fallback(manager, running, fragmented):
    task, proc = running
    target = _extractor_private_path(proc)
    target.write_bytes(b"legitimate fallback")
    record = extractor.FINAL_PATH_MARKER + "x" * 70000 + ".zip\n"
    if fragmented:
        proc.emit_output(record[:8])
        proc.emit_output(record[8:50000])
        assert len(manager._extractor_line_buffer[task.id]) <= extractor.MAX_PROGRESS_LINE
        proc.emit_output(record[50000:])
    else:
        proc.emit_output(record)
    proc.finish()
    assert task.status == "error" and not task.output_path
    assert not (Path(task.out_dir) / task.filename).exists()


def test_last_progress_record_drained_before_publish(manager, running, monkeypatch):
    task, proc = running
    publish = manager._publish_extractor_output
    observed = []

    def capture(*args, **kwargs):
        observed.append((task.status, task.completed_bytes, task.total_bytes))
        return publish(*args, **kwargs)

    monkeypatch.setattr(manager, "_publish_extractor_output", capture)
    proc.emit_output(progress(8192, 8192, status="finished").rstrip("\n"))
    finish(proc, reported=False)
    assert observed == [("active", 8191, 8192)]


@pytest.mark.parametrize("metadata", [False, True])
def test_single_stream_postprocessors_never_show_merging(running, metadata):
    task, proc = running
    records = []
    if metadata:
        records.extend(["__COVE_POSTPROCESS__:MetadataParser started\n",
                        "__COVE_POSTPROCESS__:MetadataParser finished\n"])
    records.extend([progress(100, 500), progress(500, 500, status="finished"),
                    "__COVE_POSTPROCESS__:MoveFiles started\n", "__COVE_POSTPROCESS__:MoveFiles finished\n"])
    for line in records:
        proc.emit_output(line)
        assert (task.phase, main_window.task_status_label(task)) == ("", "Downloading")
    finish(proc)
    assert task.status == "completed" and not task.phase


@pytest.mark.parametrize("status, count, expected", [("downloading", 200, 1200), ("finished", 500, 1499)])
def test_only_accepted_download_clears_merging(running, status, count, expected):
    task, proc = running
    proc.emit_output(progress(1000, 1000, status="finished") + MERGING)
    for line in ("__COVE_PROGRESS__:bad\n", progress(1, 2**63 - 1, stream="audio"), "__COVE_SIZE__:1500\n"):
        proc.emit_output(line)
        assert (task.phase, main_window.task_status_label(task)) == ("merging", "Merging")
    proc.emit_output(progress(count, 500, stream="audio", status=status))
    assert (task.phase, main_window.task_status_label(task)) == ("", "Downloading")
    assert task.completed_bytes == expected
    finish(proc)
    assert task.status == "completed" and not task.phase


def test_merging_until_publication(running):
    task, proc = running
    proc.emit_output(progress(8192, 8192, status="finished") + MERGING)
    assert (task.status, task.phase, main_window.task_status_label(task)) == ("active", "merging", "Merging")
    proc.emit_output("__COVE_POSTPROCESS__:Merger finished\n")
    assert task.status == "active" and task.completed_bytes < task.total_bytes
    finish(proc)
    assert task.status == "completed" and not task.phase


@pytest.mark.parametrize("reported", [True, False])
def test_completed_bytes_match_published_stat(running, reported):
    task, proc = running
    proc.emit_output("__COVE_SIZE__:475961\n" + progress(475961, 475961, status="finished"))
    finish(proc, reported=reported)
    size = Path(task.output_path).stat().st_size
    assert size == 5
    assert (task.status, task.completed_bytes, task.total_bytes) == ("completed", size, size)
    with db.connect() as conn:
        row = conn.execute("SELECT status, completed_bytes, total_bytes FROM downloads WHERE id=?",
                           (task.id,)).fetchone()
    assert tuple(row) == ("completed", size, size)


@pytest.mark.parametrize("reported", [True, False])
def test_completed_size_follows_source_pinned_by_publisher(running, monkeypatch, reported):
    task, proc = running
    private = _extractor_private_path(proc)
    original_stat = Path.stat
    original_publish = queue.publish_output
    lookups = []

    def stale_stat(path, *args, **kwargs):
        info = original_stat(path, *args, **kwargs)
        if path == private and not publish.called:
            lookups.append(path)
            return SimpleNamespace(st_mode=info.st_mode, st_size=999)
        return info

    def swap_then_publish(*args, **kwargs):
        replacement = private.with_suffix(".new")
        replacement.write_bytes(b"replacement")
        replacement.replace(private)
        return original_publish(*args, **kwargs)

    publish = Mock(side_effect=swap_then_publish)
    monkeypatch.setattr(queue, "publish_output", publish)
    monkeypatch.setattr(Path, "stat", stale_stat)
    finish(proc, reported=reported)
    assert task.status == "completed" and Path(task.output_path).read_bytes() == b"replacement"
    assert task.completed_bytes == task.total_bytes == len(b"replacement")
    assert not lookups


def test_missing_published_file_keeps_committed_download(running, monkeypatch):
    task, proc = running
    publish = queue.publish_output

    def disappear(*args, **kwargs):
        path, identity = publish(*args, **kwargs)
        path.unlink()
        return path, identity

    monkeypatch.setattr(queue, "publish_output", disappear)
    proc.emit_output(progress(8192, 8192, status="finished") + MERGING)
    finish(proc)
    # The private file's measured size survives disappearance of the committed public path.
    assert task.status == "completed" and not task.phase and task.error is None
    assert task.output_path and task.output_identity is not None
    assert task.completed_bytes == task.total_bytes == 5


@pytest.mark.parametrize("reported", [True, False])
def test_published_size_stat_failure(running, monkeypatch, reported):
    task, proc = running
    log = diagnostics.DiagLogger()
    monkeypatch.setattr(diagnostics, "emit", log.emit)
    # Only the pinned metadata's optional size is unavailable. Identity must still work.
    private = _extractor_private_path(proc)
    denied = []

    class NoSize:
        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            if name in ("file_size_high", "file_size_low", "st_size"):
                denied.append(name)
                raise PermissionError(f"private stat error {private}")
            return getattr(self.info, name)

    proc.emit_output(TITLE + '"Private title"\n' + progress(8192, 8192, status="finished"))
    private.write_bytes(b"media")
    if reported:
        proc.emit_output(extractor.FINAL_PATH_MARKER + str(private) + "\n")
    if sys.platform == "win32":
        api = output_paths._WindowsPublicationApi
        original = api._file_information
        monkeypatch.setattr(api, "_file_information", lambda *args: NoSize(original(*args)))
    else:
        original = output_paths.os.fstat
        monkeypatch.setattr(output_paths.os, "fstat", lambda fd: NoSize(original(fd)))
    proc.finish()
    assert task.status == "completed" and task.error is None
    assert task.output_path == str(Path(task.out_dir) / "Private title.mp4")
    assert task.output_identity is not None and Path(task.output_path).read_bytes() == b"media"
    assert denied and task.total_bytes == task.completed_bytes == 0
    events = [r["event"] for r in log.records()]
    assert "task_completed" in events and "task_failed" not in events and "engine_output_rejected" not in events
    assert not any(s in json.dumps(log.records()) for s in ("Private title", "private stat error", private.parent.name))


def test_publish_failure_after_last_stream(manager, running, monkeypatch):
    task, proc = running
    statuses = []
    manager.task_changed.connect(lambda tid: statuses.append(task.status))
    monkeypatch.setattr(queue, "publish_output", Mock(side_effect=PermissionError("blocked")))
    proc.emit_output(progress(8192, 8192, status="finished") + MERGING)
    assert 0 < task.completed_bytes < task.total_bytes == 8192
    finish(proc)
    assert task.status == "error" and not task.phase and "completed" not in statuses
    assert task.total_bytes in (0, 8192)
    assert task.completed_bytes == 0 or task.completed_bytes < task.total_bytes


@pytest.mark.parametrize("stop", ["pause", "retry", "cancel"])
def test_progress_is_scoped_to_one_attempt(manager, running, stop):
    task, first = running
    work = _extractor_private_path(first).parent
    first.emit_output(progress(6000, 6000, status="finished") + MERGING)
    assert task.phase == "merging"
    if stop == "cancel":
        manager.remove(task.id)
        first.emit_output(progress(9999, 10000))
        assert task.id not in manager.tasks and not task.phase
        assert not work.exists()
        return
    if stop == "pause":
        manager.pause(task.id)
        assert task.status == "paused"
    else:
        first.finish(1)
        assert task.status == "error"
    assert not task.phase and (not task.total_bytes or task.completed_bytes < task.total_bytes)
    manager._launch(task)
    second = manager._extractor_procs[task.id]
    if stop == "pause":
        assert _extractor_private_path(second).parent == work
    first.emit_output(progress(9999, 10000) + MERGING)
    assert (task.completed_bytes, task.total_bytes, task.download_speed, task.phase) == (0, 0, 0, "")
    second.emit_output(progress(32, stream="movie.f251.webm"))
    assert (task.completed_bytes, task.total_bytes) == (32, 0)


def test_first_title_and_private_launch(manager, running):
    task, proc = running
    assert proc.args[-1] == URL and PRINT in proc.args
    assert "--use-extractors" not in proc.args and "--add-header" not in proc.args
    assert "never-send-this" not in str(proc.args)
    changed = []
    manager.task_changed.connect(changed.append)
    proc.emit_output(TITLE + '"Ti')
    assert task.filename == "video.mp4"
    proc.emit_output('tle"\n' + TITLE + '"Second"\n')
    assert task.filename == "Title.mp4" and changed == [task.id]
    finish(proc, ".webm")
    assert task.status == "completed" and task.filename == "Title.webm"
    assert (Path(task.out_dir) / task.filename).read_bytes() == b"media"


def test_final_title_without_newline(running):
    task, proc = running
    proc.emit_output(TITLE + '"Final title"')
    finish(proc, reported=False)
    assert task.status == "completed" and task.filename == "Final title.mp4"
    assert Path(task.output_path).read_bytes() == b"media"


def test_pending_title_does_not_replace_first(running):
    task, proc = running
    proc.emit_output(TITLE + '"First"\n' + TITLE + '"Last"')
    finish(proc, reported=False)
    assert task.status == "completed" and task.filename == "First.mp4"


def test_retry_without_title(manager, running):
    task, first = running
    first.emit_output(TITLE + '"Stale"\n')
    first.finish(1)
    assert task.status == "error" and task.filename == "Stale.mp4"
    manager._launch(task)
    finish(manager._extractor_procs[task.id])
    assert task.status == "completed" and task.filename == "video.mp4"
    assert Path(task.output_path).name == "video.mp4"


def test_pause_and_relaunch(manager, running):
    task, first = running
    manager.pause(task.id)
    first.emit_output(TITLE + '"Late"\n')
    assert task.filename == "video.mp4"
    manager._launch(task)
    second = manager._extractor_procs[task.id]
    second.emit_output(TITLE + '"Second"\n')
    assert task.filename == "Second.mp4"
    second.finish(1)
    manager._launch(task)
    third = manager._extractor_procs[task.id]
    third.emit_output(TITLE + '"Third"\n')
    finish(third)
    assert task.filename == "Third.mp4"


@pytest.mark.parametrize("title,stem", [
    ("CON", "video"), ("A\u202eB", "AB"), ("../..\\outside", "outside"),
    pytest.param("\U0001f600" * 200, "\U0001f600" * (251 // output_paths._filename_component_length("\U0001f600")),
                 id="astral-over-255-utf16"),
    ("x" * 300, "x" * 251), ("\U0001f600\ud800", "\U0001f600"), ("A\nB", "AB"),
])
def test_safe_published_title(running, title, stem):
    task, proc = running
    proc.emit_output(TITLE + json.dumps(title) + "\n")
    finish(proc)
    assert task.status == "completed"
    path = Path(task.output_path)
    assert path.parent == Path(task.out_dir) and path.read_bytes() == b"media"
    assert validate_public_filename(path.name) == task.filename
    assert path.stem.endswith(stem) and path.suffix == ".mp4"


@pytest.mark.parametrize("reported", [True, False])
@pytest.mark.parametrize("suffix", [".gif", ".unknown_video", ".zip", ".exe", ""])
def test_reject_non_media(running, suffix, reported):
    task, proc = running
    finish(proc, suffix, reported)
    assert task.status == "error"
    assert task.error == "The address did not give a playable video file."
    assert not task.output_path and not list(Path(task.out_dir).iterdir())


@pytest.mark.parametrize("suffix", [".mp4", ".wmv", ".FLAC"])
def test_no_title_fallback(running, suffix):
    task, proc = running
    finish(proc, suffix, reported=False)
    assert task.status == "completed" and task.filename == "video" + suffix
    assert Path(task.output_path).read_bytes() == b"media"


def test_video_publish_failure_diagnostics(running, monkeypatch):
    task, proc = running
    log = diagnostics.DiagLogger()
    monkeypatch.setattr(diagnostics, "emit", log.emit)

    def fail_publish(work, reported, requested, **kwargs):
        assert requested == "SECRET.mp4"
        error = PermissionError(13, f"Cannot publish {work.destination / requested}")
        error.winerror = 5
        raise error

    monkeypatch.setattr(queue, "publish_output", fail_publish)
    proc.emit_output(TITLE + '"SECRET"\n')
    finish(proc)
    assert task.status == "error"
    records = log.records()
    assert "SECRET" not in json.dumps(records)
    rejected, = [r for r in records if r["event"] == "engine_output_rejected"]
    assert "exc" not in rejected and "traceback" not in json.dumps(rejected)
    fields = rejected["fields"]
    assert (fields["error_type"], fields["errno"], fields["winerror"]) == ("PermissionError", 13, 5)
    assert fields["within_expected_root"] and fields["is_file"]
    assert not {"path", "expected_root", "message"}.intersection(fields)


@pytest.mark.parametrize("deep", [False, True], ids=["wrapped", "three-deep"])
def test_video_publish_and_cleanup_diagnostics(manager, running, monkeypatch, deep):
    task, proc = running
    log = diagnostics.DiagLogger()
    monkeypatch.setattr(diagnostics, "emit", log.emit)
    errors = []
    manager.error.connect(errors.append)

    def fail_publish(work, reported, requested, **kwargs):
        assert requested == "Private title SECRET.mp4"
        native = output_paths._WindowsApiError("rename", 32, work.destination / requested)
        try:
            raise native
        except OSError as cause:
            if deep:
                try:
                    raise output_paths.OutputPathError("middle SECRET")
                except output_paths.OutputPathError as middle:
                    raise output_paths.OutputPathError(requested) from middle
            raise output_paths.OutputPathError(requested) from cause

    def fail_cleanup(work):
        raise PermissionError(13, "cleanup SECRET" if deep else "cleanup")

    monkeypatch.setattr(queue, "publish_output", fail_publish)
    monkeypatch.setattr(queue, "cleanup_work_directory", fail_cleanup)
    _extractor_private_path(proc).with_suffix(".SECRET").write_bytes(b"sidecar")
    proc.emit_output(TITLE + '"Private title SECRET"\n')
    finish(proc)
    assert task.status == "error" and task.error == "Could not publish the downloaded video."
    records = log.records()
    leaks = [r["event"] for r in records
             if any(token in json.dumps(r).lower() for token in ("secret", "private title", "traceback"))]
    assert not leaks
    assert all("exc" not in r for r in records)
    events = {r["event"]: r["fields"] for r in records}
    assert events["publish_begin"]["reported"] and events["work_shape"]["entries"] == 2
    assert events["engine_output_rejected"]["winerror"] == 32
    assert events["work_cleanup"]["result"] == "failure"
    assert events["work_cleanup"]["errno"] == 13
    assert "winerror" not in events["work_cleanup"]  # No inherited publication code.
    assert events["task_failed"]["reason"] == "extractor_publish_failed"
    assert errors and "SECRET" not in str(errors)


def test_video_wrapped_native_codes(running, monkeypatch):
    task, proc = running
    log = diagnostics.DiagLogger()
    monkeypatch.setattr(diagnostics, "emit", log.emit)

    def fail_publish(*args, **kwargs):
        raise output_paths.OutputPathError("wrapped") from output_paths._WindowsApiError("rename", 32, "private")

    monkeypatch.setattr(queue, "publish_output", fail_publish)
    finish(proc)
    rejected, = [r for r in log.records() if r["event"] == "engine_output_rejected"]
    assert task.status == "error" and rejected["fields"].get("winerror") == 32


@pytest.mark.parametrize("stop", ["retired", "failed_start", "failed_exit"])
def test_video_cleanup_diagnostics_on_stop(manager, running, monkeypatch, stop):
    task, proc = running
    log = diagnostics.DiagLogger()
    monkeypatch.setattr(diagnostics, "emit", log.emit)
    monkeypatch.setattr(queue, "cleanup_work_directory", Mock(side_effect=PermissionError(13, "SECRET")))
    if stop == "retired":
        manager._retire_extractor_run(task.id)
    elif stop == "failed_start":
        proc.fail_to_start()
    else:
        proc.finish(1)
    cleanup, = [r for r in log.records() if r["event"] == "work_cleanup"]
    assert "SECRET" not in json.dumps(log.records()) and "exc" not in cleanup
    assert cleanup["fields"]["errno"] == 13


@pytest.mark.parametrize("case", ["complete", "fragmented", "unterminated", "late_marker", "split_marker"])
def test_oversized_extractor_error_tail(manager, case):
    tid = manager.add_url(YOUTUBE, filename="chosen.mp4")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output("ERROR: previous\n")
    prefix = "x" * 33000
    message = "ERROR: retry with a different format"
    if case == "complete":
        proc.emit_output(prefix + message + "\n")
    else:
        proc.emit_output(prefix[:20000])
        proc.emit_output(prefix[20000:] + ("__CO" if case == "split_marker" else ""))
        assert manager._extractor_output[tid] == "ERROR: previous\n"
        assert len(manager._extractor_line_buffer[tid]) <= 12000
        if case == "late_marker":
            proc.emit_output("late __COVE_PROGRESS__:private")
        elif case == "split_marker":
            proc.emit_output("VE_PROGRESS__:private")
        proc.emit_output("y" * 13000 + message)
        assert manager._extractor_output[tid] == "ERROR: previous\n"
        if case != "unterminated":
            proc.emit_output("\n")
    proc.finish(1)
    assert task.status == "error"
    if case in ("late_marker", "split_marker"):
        assert task.error == "ERROR: previous"
    else:
        assert task.error.endswith(message) and len(task.error) <= 12000


@pytest.mark.parametrize("case", [
    "markers", "markers_only", "bound", "cut", "oversized", "malformed", "split", "partial",
])
def test_plain_extractor_error_tail(manager, monkeypatch, case):
    if case == "bound":
        monkeypatch.setattr(manager, "_media_engine_source_address", lambda task: "10.0.0.1")
        monkeypatch.setattr(extractor, "ytdlp_request_handlers", lambda exe: ("requests",))
    tid = manager.add_url(YOUTUBE, filename="chosen.mp4")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    private = _extractor_private_path(proc)
    markers = ("__COVE_SIZE__:1500\n" + progress(300, 1500, stream=str(private))
               + MERGING + "__COVE_POSTPROCESS__:Merger finished\n"
               + "prefix " + TITLE + '"Private title"\n' + extractor.FINAL_PATH_MARKER + str(private) + "\n")
    error = "ERROR: Requested format is not available" if case == "bound" else "ERROR: download stopped"
    if case == "partial":
        proc.emit_output(markers + error)
        assert manager._extractor_output[tid] == ""
    elif case == "markers_only":
        proc.emit_output(markers)
    else:
        proc.emit_output(error + "\r\n")
        if case == "cut":
            # The old raw 12,000-character tail began inside this record's filename.
            proc.emit_output(progress(10, 20, stream=str(private.parent / ("x" * 12000 + "secret.mp4"))))
        elif case == "oversized":
            proc.emit_output("__COVE_PROGRESS__:" + "x" * 40000)
            proc.emit_output("private fragment\n")
        elif case == "malformed":
            proc.emit_output("prefix __COVE_BROKEN__:private fragment\n")
        elif case == "split":
            proc.emit_output("prefix __CO")
            assert manager._extractor_output[tid].splitlines() == [error]
            proc.emit_output("VE_PROGRESS__:bad private fragment\n")
        else:
            proc.emit_output(markers * 100)
        assert manager._extractor_output[tid].splitlines() == [error]
    proc.finish(1)
    assert task.status == "error"
    if case == "markers_only":
        assert task.error == "yt-dlp exited with code 1"
    elif case == "bound":
        assert task.error.startswith(error + "\nOnly direct HTTP formats")
    else:
        assert task.error == error
    with db.connect() as conn:
        assert conn.execute("SELECT error FROM downloads WHERE id=?", (tid,)).fetchone()[0] == task.error


def test_ordinary_extractor_keeps_publication_and_cleanup_exceptions(manager, monkeypatch):
    tid = manager.add_url(YOUTUBE, filename="original.mp4")
    task = manager.tasks[tid]
    manager._launch(task)
    log = diagnostics.DiagLogger()
    monkeypatch.setattr(diagnostics, "emit", log.emit)
    monkeypatch.setattr(queue, "publish_output", Mock(side_effect=output_paths.OutputPathError("ordinary")))
    monkeypatch.setattr(queue, "cleanup_work_directory", Mock(side_effect=PermissionError(13, "cleanup")))
    finish(manager._extractor_procs[tid])
    events = {r["event"]: r for r in log.records()}
    assert task.error == "Could not publish extractor output: ordinary"
    assert events["engine_output_rejected"]["exc"]["msg"] == "ordinary"
    assert events["work_shape"]["fields"]["exts"] == [".mp4"]
    cleanup = events["work_cleanup"]["exc"]
    assert (cleanup["type"], cleanup["cause"], cleanup["errno"]) == ("PermissionError", "OutputPathError", 13)
    assert "ordinary" in cleanup["traceback"]


def test_empty_video_output(running):
    task, proc = running
    proc.finish()
    assert task.status == "error" and not task.output_path
    assert not list(Path(task.out_dir).iterdir())


def test_video_name_collision(running):
    task, proc = running
    original = Path(task.out_dir) / "Existing.mp4"
    original.write_bytes(b"original")
    proc.emit_output(TITLE + '"Existing"\n')
    finish(proc)
    assert original.read_bytes() == b"original"
    assert task.status == "completed" and task.filename == "Existing (1).mp4"
    assert Path(task.output_path).read_bytes() == b"media"


def test_video_rejects_outside_final_path(running, tmp_path):
    task, proc = running
    outside = tmp_path / "movie.mp4"
    outside.write_bytes(b"outside")
    _extractor_private_path(proc).write_bytes(b"inside")
    proc.emit_output(extractor.FINAL_PATH_MARKER + str(outside) + "\n")
    proc.finish()
    assert task.status == "error" and not task.output_path
    assert outside.read_bytes() == b"outside" and not list(Path(task.out_dir).iterdir())


@pytest.mark.parametrize("prefix, padding, ending", [
    ("ERROR: ", 12500, "\n"),
    ("ERROR: ", 40000, "\n"),
    ("ERROR: ", 40000, ""),
    ("x" * 33000, 40000, "\n"),
], ids=["normal", "oversized", "unterminated", "split_after_limit"])
def test_unsupported_url_before_retained_tail(manager, running, prefix, padding, ending):
    task, proc = running
    manager._diag_task_failed = Mock()
    proc.emit_output(prefix + "Unsupp")
    proc.emit_output("orted URL: " + URL.ljust(padding, "x") + ending)
    assert len(manager._extractor_output[task.id]) <= 12000
    proc.finish(1)
    assert task.error == "No downloadable video was found at this address."
    manager._diag_task_failed.assert_called_once_with(task, "video_unsupported")


@pytest.mark.parametrize("case", ["late_marker", "split_marker", "unterminated_marker", "no_phrase"])
def test_oversized_line_does_not_misclassify_video_failure(manager, running, case):
    task, proc = running
    manager._diag_task_failed = Mock()
    prefix = "ERROR: Unsupported URL" if case != "no_phrase" else "ERROR: download failed"
    proc.emit_output(prefix + "x" * 40000)
    assert manager._extractor_output[task.id] == ""
    if case != "no_phrase":
        if case == "split_marker":
            proc.emit_output("__CO")
            proc.emit_output("VE_PROGRESS__:private")
        else:
            proc.emit_output("__COVE_PROGRESS__:private")
        proc.emit_output("y" * 13000)
    if case != "unterminated_marker":
        proc.emit_output("\nERROR: retry later\n")
        if case != "no_phrase":
            assert manager._extractor_output[task.id] == "ERROR: retry later\n"
    proc.finish(1)
    assert task.error.startswith("The video could not be downloaded (yt-dlp exit code 1).")
    manager._diag_task_failed.assert_called_once_with(task, "video_failed")


def test_plain_oversized_unsupported_url_keeps_only_engine_tail(manager):
    tid = manager.add_url(YOUTUBE, filename="chosen.mp4")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output("ERROR: Unsupported URL: " + "x" * 40000 + "\nERROR: retry later\n")
    proc.finish(1)
    assert task.error.endswith("ERROR: retry later") and "Unsupported URL" not in task.error


@pytest.mark.parametrize("line,reason,message", [
    ("ERROR: Unsupported URL: " + URL, "video_unsupported",
     "No downloadable video was found at this address."),
    ("ERROR: [generic] h/watch?token=SECRET: Unable to download webpage", "video_failed",
     "The video could not be downloaded (yt-dlp exit code 1). The site may require sign-in or block downloads."),
])
def test_failure_notification(manager, running, line, reason, message):
    task, proc = running
    manager._diag_task_failed = Mock()
    proc.emit_output(TITLE + json.dumps(URL) + "\n" + line + "\n")
    proc.finish(1)
    assert task.status == "error" and task.error == message
    manager._diag_task_failed.assert_called_once_with(task, reason)
    window = SimpleNamespace(_notified_status={}, _tray=Mock(), settings=SimpleNamespace(notify_on_error=True))
    main_window.MainWindow._maybe_notify(window, task)
    body = window._tray.showMessage.call_args.args[1]
    assert message in body and "SECRET" not in body and URL not in body


@pytest.mark.parametrize("code,line,expected", [
    (101, "", "Live streams are not supported"),
    (2, "no such option", "too old to bind"),
    (1, "Requested format is not available", "Only direct HTTP formats"),
])
def test_bound_video_failures(manager, monkeypatch, code, line, expected):
    monkeypatch.setattr(manager, "_media_engine_source_address", lambda task: "10.0.0.1")
    monkeypatch.setattr(extractor, "ytdlp_request_handlers", lambda exe: ("requests",))
    tid = manager.add_url(YOUTUBE, source_type="video")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    assert PRINT in proc.args and "--source-address" in proc.args
    proc.emit_output(f"{line} {URL}\n")
    proc.finish(code)
    assert task.status == "error" and expected in task.error and "SECRET" not in task.error


@pytest.mark.parametrize("url", [YOUTUBE, URL])
def test_windows_bound_video_refused(manager, fake_process, monkeypatch, url):
    manager.settings.torrent_network_interface = "test"
    monkeypatch.setattr(sys, "platform", "win32")
    tid = manager.add_url(url, source_type="video")
    task = manager.tasks[tid]
    manager._launch(task)
    assert task.status == "error" and "only supported on Linux" in task.error
    assert not fake_process.instances and not manager._extractor_procs


def test_bound_non_youtube_refused(manager, monkeypatch):
    tid = manager.add_url(URL, source_type="video")
    assert tid is not None
    manager.settings.torrent_network_interface = "test"
    monkeypatch.setattr(sys, "platform", "linux")
    manager._launch(manager.tasks[tid])
    assert manager.tasks[tid].error == queue._MEDIA_URL_UNSUPPORTED_MESSAGE
    assert not manager._extractor_procs


def test_dialog(monkeypatch):
    warning = Mock()
    monkeypatch.setattr(dialogs.QMessageBox, "warning", warning)
    dialog = dialogs.AddVideoDialog()
    field, = dialog.findChildren(QLineEdit)
    buttons = dialog.findChild(QDialogButtonBox)
    download = buttons.button(QDialogButtonBox.Ok)
    assert download.text() == "Download" and buttons.button(QDialogButtonBox.Cancel)
    for value in INVALID:
        field.setText(value)
        download.click()
        assert dialog.result() != dialogs.AddVideoDialog.Accepted
    assert warning.call_count == len(INVALID)
    field.setText("  " + URL + "  ")
    download.click()
    assert dialog.result() == dialogs.AddVideoDialog.Accepted and dialog.get_url() == URL


def test_video_button_duplicate_and_cancel(monkeypatch):
    dialog = Mock(Accepted=1)
    dialog.return_value.get_url.return_value = URL
    monkeypatch.setattr(main_window, "AddVideoDialog", dialog, raising=False)
    window = Mock()
    window._download_video = lambda: main_window.MainWindow._download_video(window)
    bar = main_window.MainWindow._build_actionbar(window)
    button = bar.itemAt(1).widget()
    assert button.text() == "Download video"
    dialog.return_value.exec.return_value = 0
    button.click()
    window.queue.find_duplicate.assert_not_called()
    dialog.return_value.exec.return_value = 1
    window._confirm_duplicate.return_value = False
    button.click()
    window.queue.find_duplicate.assert_called_once_with(URL, source_type="video")
    window._confirm_duplicate.assert_called_once_with(window.queue.find_duplicate.return_value, "h/watch")
    window.queue.add_url.assert_not_called()
    window._confirm_duplicate.return_value = True
    button.click()
    window.queue.add_url.assert_called_once_with(URL, source_type="video", intake="manual")
    window.queue.find_duplicate.return_value = None
    button.click()
    assert window.queue.add_url.call_count == 2 and window._confirm_duplicate.call_count == 2
