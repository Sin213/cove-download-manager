"""Explicit video intake, extraction and publication without an external engine."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QDialogButtonBox, QLineEdit

from cove import db, debrid, diagnostics, dialogs, extractor, gofile, main_window, output_paths, queue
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


def test_unsupported_url_before_retained_tail(manager, running):
    task, proc = running
    manager._diag_task_failed = Mock()
    proc.emit_output("ERROR: Unsupp")
    proc.emit_output("orted URL: " + URL.ljust(12500, "x") + "\n")
    proc.finish(1)
    assert task.error == "No downloadable video was found at this address."
    manager._diag_task_failed.assert_called_once_with(task, "video_unsupported")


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
