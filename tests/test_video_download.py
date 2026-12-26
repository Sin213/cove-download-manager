"""Explicit video intake, extraction and publication without an external engine."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock

import pytest
from PySide6.QtWidgets import QDialogButtonBox, QLineEdit

from cove import db, debrid, diagnostics, dialogs, extractor, gofile, main_window, output_paths, queue
from cove.api_server import task_snapshot
from cove.output_paths import validate_public_filename
from tests.test_queue import (
    _DeferredSpawn, _extractor_private_path, _row, _running, _sync_spawn, fake_process, queue_env,
)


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
    seen = []
    manager.task_changed.connect(lambda _: seen.append((task.status, task.phase, task.completed_bytes, task.total_bytes)))
    manager._launch(task)
    assert seen[0] == ("active", "preparing", 0, 0)
    first = manager._extractor_procs[tid]
    assert PRINT in first.args and "--add-header" not in first.args
    first.emit_output(TITLE + '"Old title"\n')
    first.emit_output(MERGING)
    assert main_window.task_status_label(task) == "Merging"
    first.finish(1)
    seen.clear()
    manager._launch(task)
    assert seen[0] == ("active", "preparing", 0, 0)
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


@pytest.mark.parametrize("platform", ["win32", "linux"])
@pytest.mark.parametrize("wide", [False, True])
def test_pause_feedback_precedes_exit(manager, running, monkeypatch, platform, wide):
    task, proc = running
    _running(manager)
    _sync_spawn(manager)
    manager.rpc.pause_all = lambda: None
    monkeypatch.setattr(queue, "sys", SimpleNamespace(platform=platform))
    proc.finish_on_terminate = False
    proc.kill = Mock()  # Keep exit asynchronous even on Windows.
    proc.emit_output(progress(42, 100, speed=123))
    changes = []
    manager.task_changed.connect(lambda tid: changes.append(
        (task.status, main_window.task_status_label(task), task.download_speed)))

    def persisted():
        with db.connect() as conn:
            return conn.execute("SELECT status FROM downloads WHERE id=?", (task.id,)).fetchone()[0]

    if wide:
        manager.stop_queue()
    else:
        manager.pause(task.id)
    assert changes == [("active", "Pausing", 0)]
    assert persisted() == "active"
    assert render_row(task)[0][main_window.COL_SPEED] == "0 B/s"
    assert (proc.kill.call_count, proc.terminate_calls) == ((1, 0) if platform == "win32" else (0, 1))
    manager.resume(task.id)
    assert task.id not in manager._extractor_procs
    proc.emit_output(TITLE + '"Late"\n' + progress(99, 100))
    assert (task.filename, task.completed_bytes) == ("video.mp4", 42)
    proc.finish(-9)
    assert changes[1:] == [("paused", "Paused", 0)]
    assert persisted() == "paused" and not task.phase
    # The Windows fake has no PID, so its worker's exit is unconfirmed.
    assert (task.id in manager._extractor_paused_work) == (platform == "linux")


@pytest.mark.parametrize("result", [0, 1, "failed_start"])
@pytest.mark.parametrize("engine_first", [True, False])
def test_windows_pause_dispatches_tree_stop(manager, running, monkeypatch, result, engine_first):
    task, proc = running
    monkeypatch.setattr(queue, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("SystemRoot", "C:/Windows")
    monkeypatch.setattr(proc, "processId", lambda: 12345)
    proc.kill = Mock()  # Engine exit is a separate event from helper exit.
    manager.pause(task.id)
    manager.pause(task.id)
    engine, helper = queue.QProcess.instances
    assert engine is proc and helper.parent is manager
    assert helper.program == os.path.join("C:/Windows", "System32", "taskkill.exe")
    assert helper.args == ["/F", "/T", "/PID", "12345"]
    assert proc.terminate_calls == 0 and not proc.kill.called
    work = manager._extractor_work[task.id]
    if engine_first:
        proc.finish(-9)
        assert task.status == "active" and task.phase == "pausing"
    if result == "failed_start":
        helper.fail_to_start()
    else:
        helper.finish(result)
    assert helper.deleted and proc.kill.call_count == int(result != 0 and not engine_first)
    if not engine_first:
        assert task.status == "active" and task.phase == "pausing"
        proc.finish(-9)
    assert task.status == "paused"
    assert (task.id in manager._extractor_paused_work) == (result == 0)
    assert (manager._extractor_work.get(task.id) is work) == (result == 0)
    manager.remove(task.id)
    assert work.path.exists() == (result != 0)


def test_remove_while_windows_tree_stop_unconfirmed(manager, running, monkeypatch):
    task, proc = running
    monkeypatch.setattr(queue, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("SystemRoot", "C:/Windows")
    monkeypatch.setattr(proc, "processId", lambda: 12345)
    work = manager._extractor_work[task.id]
    manager.pause(task.id)
    helper = queue.QProcess.instances[-1]
    proc.finish(-9)
    manager.remove(task.id)
    helper.finish(1)
    assert work.path.exists() and task.id not in manager._extractor_pause_pending


@pytest.mark.parametrize("action", ["pause", "remove", "shutdown"])
def test_pending_pause_owns_work_until_exit(manager, running, monkeypatch, action):
    task, proc = running
    monkeypatch.setattr(queue, "sys", SimpleNamespace(platform="linux"))
    proc.finish_on_terminate = False
    partial = _extractor_private_path(proc).with_suffix(".mp4.part")
    partial.write_bytes(b"partial")
    manager.pause(task.id)
    if action == "remove":
        manager.remove(task.id)
    elif action == "shutdown":
        _running(manager)
        _sync_spawn(manager)
        manager.rpc.pause_all = lambda: None
        manager.stop_queue()
        manager.start_queue()
        manager._drain_publications()
    else:
        manager.pause(task.id)
    assert partial.exists() and proc.state() == proc.Running
    assert (proc.terminate_calls, proc.kill_calls) == (1, 0)
    changed = []
    manager.task_changed.connect(changed.append)
    proc.finish(-15)
    proc.finished.emit(-15, 0)
    assert task.id not in manager._extractor_pause_pending
    if action == "remove":
        assert task.id not in manager.tasks and not partial.parent.exists() and not changed
    else:
        assert partial.read_bytes() == b"partial"
        assert task.status == "paused" and changed == [task.id]


@pytest.fixture
def resumable_stop(monkeypatch):
    # The ordinary fake has no Windows PID. Model an orderly POSIX exit.
    monkeypatch.setattr(queue, "sys", SimpleNamespace(platform="linux"))


@pytest.mark.parametrize("restart", [True, False], ids=["automatic", "manual"])
def test_pause_slot_order(manager, running, resumable_stop, restart):
    a, proc = running
    _sync_spawn(_running(manager))
    manager.settings.max_concurrent = 1
    b = manager.tasks[manager.add_url(URL + "&new", source_type="video")]
    b.created_at = a.created_at + 1
    counts = []
    manager.task_changed.connect(lambda _: counts.append(manager._active_count()))
    proc.finish_on_terminate = False
    if restart:
        manager.stop_queue()
        manager.start_queue()
    else:
        manager.pause(a.id)
    assert (a.status, b.status) == ("active", "queued")
    proc.finish(-15)
    assert (a.status, b.status) == (("active", "queued") if restart else ("paused", "active"))
    assert list(manager._extractor_procs) == [a.id if restart else b.id] and max(counts) == 1


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_queued_video_title_after_restart(manager, running, monkeypatch, queue_env, platform):
    monkeypatch.setattr(queue, "sys", SimpleNamespace(platform=platform))
    task, proc = running
    assert task.filename == "video.mp4"
    proc.emit_output(TITLE + '"Known"\n' + progress(75, 100))
    assert task.interpolated_completed_bytes() == 75
    manager.pause(task.id)
    assert (task.id in manager._extractor_paused_work) == (platform == "linux")
    manager._running = False
    manager.resume(task.id)
    restarted, _, _ = queue_env()
    restored = restarted.tasks[task.id]
    assert task.shown_bytes == 0
    for row in (task, restored):
        assert (row.status, row.filename, row.completed_bytes, row.total_bytes) == ("queued", "Known.mp4", 0, 0)
    restarted.force_start(task.id)
    assert (restored.filename, restored.completed_bytes, restored.total_bytes) == ("Known.mp4", 0, 0)
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM downloads WHERE id=?", (task.id,)).fetchone()
    assert row["status"] == "active" and row["filename"] == "Known.mp4"
    restarted._extractor_procs[task.id].finish(1)
    restarted.resume(task.id)
    assert restored.status == "queued" and restored.filename == "video.mp4"


@pytest.mark.parametrize("work_state", ["reused", "missing", "restored", "replaced"])
def test_resume_measurements(manager, running, work_state, resumable_stop):
    task, first = running
    _running(manager)
    work = _extractor_private_path(first).parent
    first.emit_output(TITLE + '"Known"\n' + progress(75, 100, speed=50))
    manager.pause(task.id)
    reuse = work_state == "reused"
    if work_state == "replaced":
        work.rename(work.with_name("moved"))
        work.mkdir()
    elif not reuse:
        work.rmdir()
    if work_state == "restored":
        manager._retire_extractor_run(task.id)
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM downloads WHERE id=?", (task.id,)).fetchone()
        task = manager.tasks[task.id] = queue._task_from_persisted_row(row)
    snapshots = []
    manager.task_changed.connect(lambda tid: snapshots.append(
        (task.filename, task.completed_bytes, task.total_bytes, task.phase)) if task.status == "active" else None)
    manager.resume(task.id)
    second = manager._extractor_procs[task.id]
    assert (_extractor_private_path(second).parent == work) == reuse
    cells, bar = render_row(task)
    assert snapshots[0] == ("Known.mp4", 0, 0, "preparing")
    assert cells[main_window.COL_STATUS] == "Preparing"
    bar.setFormat.assert_called_once_with("—")
    first.emit_output(TITLE + '"Late"\n' + progress(99, 100))
    second.emit_output('__COVE_SIZE__:100\n__COVE_PROGRESS__:broken\n')
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM downloads WHERE id=?", (task.id,)).fetchone()
    restored = queue._task_from_persisted_row(row)
    assert row["status"] == "active"
    assert (restored.filename, restored.completed_bytes, restored.total_bytes) == ("Known.mp4", 0, 0)
    assert all(s == snapshots[0] for s in snapshots)
    second.emit_output(progress(30, 100))
    assert snapshots[-1] == ("Known.mp4", 30, 100, "")
    assert main_window.task_status_label(task) == "Downloading"
    assert task.interpolated_completed_bytes() == 30


@pytest.mark.parametrize("failed_start", [True, False])
def test_failed_resume_queued_retry_has_no_progress(manager, running, resumable_stop, queue_env, failed_start):
    task, first = running
    _sync_spawn(_running(manager))
    first.emit_output(progress(75, 100))
    manager.pause(task.id)
    manager.resume(task.id)
    second = manager._extractor_procs[task.id]
    assert task.phase == "preparing"
    if failed_start:
        second.fail_to_start()
    else:
        second.finish(1)
    assert task.status == "error"
    manager.stop_queue()
    manager.resume(task.id)
    restarted, _, _ = queue_env()
    restored = restarted.tasks[task.id]
    assert (restored.status, restored.completed_bytes, restored.total_bytes) == ("queued", 0, 0)


@pytest.mark.parametrize("failed", [False, True])
def test_delayed_pause_all_preserves_live_extractor(manager, running, failed, resumable_stop):
    task, first = running
    _running(manager)
    spawn = _DeferredSpawn(manager)
    manager.stop_queue()
    held = spawn.take("pause_all")
    assert task.status == "paused"
    manager.resume(task.id)
    manager.force_start(task.id)
    live = manager._extractor_procs[task.id]
    work = manager._extractor_work[task.id]
    partial = work.path / "movie.mp4.part"
    partial.write_bytes(b"live")
    (spawn.fail if failed else spawn.run)(held)
    assert task.status == "active"
    manager._launch(task)
    manager._launch_extractor(task)
    assert queue.QProcess.instances == [first, live] and live.state() == live.Running
    assert manager._extractor_procs[task.id] is live
    assert manager._extractor_work[task.id] is work and partial.read_bytes() == b"live"


@pytest.mark.parametrize("fail_at", [1, 2])
@pytest.mark.parametrize("reuse", [True, False])
def test_resume_has_one_guarded_active_write(manager, running, monkeypatch, fail_at, reuse, resumable_stop):
    task, first = running
    first.emit_output(progress(75, 100))
    manager.pause(task.id)
    if not reuse:
        _extractor_private_path(first).parent.rmdir()
    manager.resume(task.id)  # Parked scheduler leaves it queued.
    effects = [DEFAULT] * (fail_at - 1) + [OSError("database unavailable")]
    persist = Mock(wraps=manager._persist, side_effect=effects)
    monkeypatch.setattr(manager, "_persist", persist)
    if fail_at == 1:
        with pytest.raises(OSError, match="database unavailable"):
            manager.force_start(task.id)
        assert task.status == "queued" and task.id not in manager._extractor_procs
    else:
        manager.force_start(task.id)
        assert task.status == "active" and task.id in manager._extractor_procs
    assert task.completed_bytes == task.total_bytes == 0
    persist.assert_called_once_with(task)


@pytest.mark.parametrize("failure", ["interface", "unverified", "filename"])
def test_failed_video_resume_retries_fresh(manager, running, monkeypatch, failure, resumable_stop):
    task, first = running
    _running(manager)
    first.emit_output(TITLE + '"Old"\n' + progress(75, 100))
    work = _extractor_private_path(first).parent
    manager.pause(task.id)
    with monkeypatch.context() as patch:
        if failure == "interface":
            patch.setattr(manager, "_media_engine_source_address",
                          Mock(side_effect=queue.netiface.NetworkInterfaceUnavailable("offline")))
        elif failure == "unverified":
            patch.setattr(manager, "_media_engine_source_address", lambda _: "127.0.0.1")
            patch.setattr(extractor, "ytdlp_request_handlers", lambda _: None)
        else:
            task.filename = "../invalid.mp4"
        manager.resume(task.id)
    assert task.status == "error" and task.id not in manager._extractor_paused_work
    assert work.exists()
    manager.resume(task.id)
    assert not work.exists() and task.id in manager._extractor_procs
    assert (task.filename, task.completed_bytes, task.total_bytes, task.phase) == ("video.mp4", 0, 0, "preparing")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows engine process tree")
@pytest.mark.parametrize("fail_helper", [False, True], ids=["tree_stop", "missing_helper"])
def test_windows_pause_stops_child_before_reuse(manager, monkeypatch, fake_process, tmp_path, fail_helper):
    import _winapi
    from PySide6.QtCore import QProcess
    from PySide6.QtTest import QSignalSpy

    monkeypatch.setattr(queue, "QProcess", QProcess)
    script = (
        "import subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)']); "
        "print('__COVE_TITLE__:\"%d\"' % child.pid, flush=True); time.sleep(10)"
    )
    monkeypatch.setattr(extractor, "ytdlp_command", lambda *a, **kw: [sys.executable, "-c", script])
    tid = manager.add_url(URL, source_type="video")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    stopped = QSignalSpy(proc.finished)
    child = None
    try:
        assert proc.waitForReadyRead(3000)
        child = _winapi.OpenProcess(0x100001, False, int(Path(task.filename).stem))
        assert _winapi.WaitForSingleObject(child, 0) == _winapi.WAIT_TIMEOUT
        work = manager._extractor_work[tid].path
        partial = work / "movie.mp4.part"
        partial.write_bytes(b"owned")
        title = task.filename
        task.completed_bytes, task.total_bytes = 75, 100
        if fail_helper:
            monkeypatch.setenv("SystemRoot", str(tmp_path))
        exit_states = []
        manager.task_changed.connect(lambda _: exit_states.append(
            (task.status, _winapi.WaitForSingleObject(child, 0))))
        changed = QSignalSpy(manager.task_changed)
        manager.pause(tid)
        assert task.status == "paused" or changed.wait(2000)
        assert stopped.count() and task.status == "paused"
        expected = _winapi.WAIT_TIMEOUT if fail_helper else _winapi.WAIT_OBJECT_0
        assert exit_states == [("active", _winapi.WAIT_TIMEOUT), ("paused", expected)]
        assert (tid in manager._extractor_paused_work) == (not fail_helper)
        assert partial.read_bytes() == b"owned"
        # Resume through the real queue without launching another child tree.
        monkeypatch.setattr(queue, "QProcess", fake_process)
        _running(manager)
        manager.resume(tid)
        assert (manager._extractor_work[tid].path == work) == (not fail_helper)
        assert task.filename == title and partial.read_bytes() == b"owned"
        assert (task.completed_bytes, task.total_bytes) == (0, 0)
        if fail_helper:
            assert _winapi.WaitForSingleObject(child, 0) == _winapi.WAIT_TIMEOUT
    finally:
        if child is not None and _winapi.WaitForSingleObject(child, 0) == _winapi.WAIT_TIMEOUT:
            _winapi.TerminateProcess(child, 1)
            _winapi.WaitForSingleObject(child, 2000)
        if not stopped.count() and proc.state() != QProcess.NotRunning:
            proc.kill()
            proc.waitForFinished(2000)
        # The parent's finished callback still queries the child handle.
        if child is not None:
            _winapi.CloseHandle(child)


def test_resume_counts_already_downloaded_video(manager, running, resumable_stop):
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
        assert main_window.task_status_label(task) == ("Downloading" if task.completed_bytes else "Preparing")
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
def test_progress_is_scoped_to_one_attempt(manager, running, stop, resumable_stop):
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
    expected = (0, 0, 0, "preparing")
    assert (task.completed_bytes, task.total_bytes, task.download_speed, task.phase) == expected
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


def test_pause_and_relaunch(manager, running, resumable_stop):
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
        monkeypatch.setattr(queue, "sys", SimpleNamespace(platform="linux"))  # an orderly POSIX stop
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
    dialog.return_value.get_video_height.return_value = 0
    dialog.return_value.get_video_container.return_value = ""
    dialog.return_value.get_audio_choice.return_value = ""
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


# --- Windows: Cancel/Remove and Quit stop the whole extractor tree ----------------------------
#
# yt-dlp.exe is a launcher that starts a second yt-dlp, which starts FFmpeg. Ending only the
# launcher left both writing for the length of the merge and made the directory cleanup fail.

TASKKILL = os.path.join("C:/Windows", "System32", "taskkill.exe")


@pytest.fixture
def windows_tree(manager, fake_process, monkeypatch):
    """A Windows host: launchers have PIDs, and quit runs its own taskkill instead of a Qt helper."""
    monkeypatch.setattr(queue, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("SystemRoot", "C:/Windows")
    calls, outcome = [], SimpleNamespace(code=0, start_error=False)

    class Popen:
        def __init__(self, argv, **kwargs):
            if outcome.start_error:
                raise OSError("taskkill cannot start")
            self.argv, self.kwargs, self.timeout = argv, kwargs, None
            calls.append(self)

        def wait(self, timeout=None):
            self.timeout = timeout
            if outcome.code is None:
                raise subprocess.TimeoutExpired(self.argv, timeout)
            self.returncode = outcome.code
            return outcome.code

    monkeypatch.setattr(queue, "subprocess", SimpleNamespace(
        Popen=Popen, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
        CREATE_NO_WINDOW=0x08000000))
    # What a finished taskkill helper reports, for a stop whose outcome quit has to read itself.
    monkeypatch.setattr(fake_process, "NormalExit", 0, raising=False)
    monkeypatch.setattr(fake_process, "exitStatus", lambda self: self.NormalExit, raising=False)
    monkeypatch.setattr(fake_process, "exitCode", lambda self: getattr(self, "exit_code", 0), raising=False)

    def wait_for_finished(self, _ms):
        # Like Qt: true (and finished is emitted) only if it finishes now; false on a timeout and
        # false if it had already finished.
        code = getattr(self, "finishes_with", None)
        if code is not None and self.state_value != self.NotRunning:
            self.exit_code = code
            self.finish(code)
            return True
        return False

    monkeypatch.setattr(fake_process, "waitForFinished", wait_for_finished, raising=False)
    return SimpleNamespace(calls=calls, outcome=outcome)


def _launcher(monkeypatch, proc, pid=4242):
    monkeypatch.setattr(proc, "processId", lambda: pid)
    proc.kill = Mock()  # exit stays a separate event, as for a real launcher
    return proc


def _visible_files(work):
    return [p.name for p in work.destination.iterdir() if not p.name.startswith(".cove-work-")]


def _diag_events(monkeypatch):
    log = diagnostics.DiagLogger()
    monkeypatch.setattr(diagnostics, "emit", log.emit)
    return lambda name: [r for r in log.records() if r["event"] == name]


@pytest.mark.parametrize("phase", ["extracting", "merging"])
def test_windows_cancel_ends_the_tree_then_cleans_and_the_queue_continues(
    manager, running, windows_tree, monkeypatch, phase
):
    task, proc = running
    _sync_spawn(_running(manager))
    manager.settings.max_concurrent = 1
    waiting = manager.tasks[manager.add_url(URL + "&next", source_type="video")]
    _launcher(monkeypatch, proc)
    proc.emit_output(progress(42, 100) if phase == "extracting" else MERGING)
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"partial merge")
    published = Mock()
    monkeypatch.setattr(queue, "publish_output", published)

    manager.remove(task.id)

    _engine, helper, _next_run = queue.QProcess.instances
    assert (helper.program, helper.args) == (TASKKILL, ["/F", "/T", "/PID", "4242"])
    assert proc.terminate_calls == 0 and not proc.kill.called
    assert task.id not in manager.tasks and work.path.exists()  # not cleaned before the tree is gone
    assert manager._extractor_stopping == {proc: {"helper": helper, "work": work, "verdict": None}}
    assert waiting.status == "active" and list(manager._extractor_procs) == [waiting.id]
    helper.finish(0)
    assert work.path.exists()  # the launcher itself has not been reaped yet
    proc.finish(-9)
    assert not work.path.exists() and manager._extractor_stopping == {}
    assert _visible_files(work) == [] and not published.called


@pytest.mark.parametrize("failure", ["exit_code", "failed_start", "no_pid"])
def test_windows_cancel_with_an_unconfirmed_tree_stop_keeps_the_directory(
    manager, running, windows_tree, monkeypatch, failure
):
    task, proc = running
    events = _diag_events(monkeypatch)
    _launcher(monkeypatch, proc, pid=0 if failure == "no_pid" else 4242)
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"a writer may still own this")

    manager.remove(task.id)

    assert task.id not in manager.tasks
    if failure == "no_pid":
        assert proc.kill.call_count == 1  # nothing could be dispatched: killed, never confirmed
        assert manager._extractor_stopping[proc]["verdict"] is False  # and quit can still see it
    else:
        helper = queue.QProcess.instances[1]
        helper.finish(1) if failure == "exit_code" else helper.fail_to_start()
        assert proc.kill.call_count == 1  # the launcher alone is ended as a last resort
    proc.finish(-9)
    assert (work.path / "movie.temp.mp4").exists() and manager._extractor_stopping == {}
    assert len(events("stop_unconfirmed")) == 1 and not events("work_cleanup")


def test_windows_quit_ends_an_active_merge_tree_and_cleans_its_directory(
    manager, running, windows_tree, monkeypatch
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    proc.emit_output(MERGING)
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"merge in progress")
    published = Mock()
    monkeypatch.setattr(queue, "publish_output", published)

    manager.stop_extractors_for_shutdown()

    killer, = windows_tree.calls
    assert killer.argv == [TASKKILL, "/F", "/T", "/PID", "4242"]
    assert 0 < killer.timeout <= queue._EXTRACTOR_SHUTDOWN_SECONDS
    assert not work.path.exists() and not proc.kill.called
    assert [(r["fields"]["result"], r["fields"]["at"]) for r in events("work_cleanup")] == [("success", "shutdown")]
    # Qt no longer runs callbacks once Cove is leaving: late events from the launcher are ignored.
    proc.emit_output(progress(99, 100))
    proc.finish(0)
    assert task.status == "active" and not published.called and not events("shutdown_unconfirmed")


@pytest.mark.parametrize("failure", ["not_found", "timeout", "cannot_start"])
def test_windows_quit_never_treats_a_failed_tree_stop_as_confirmed(
    manager, running, windows_tree, monkeypatch, failure
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    windows_tree.outcome.code = {"not_found": 128, "timeout": None, "cannot_start": 0}[failure]
    windows_tree.outcome.start_error = failure == "cannot_start"
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"a writer may still own this")

    manager.stop_extractors_for_shutdown()

    assert (work.path / "movie.temp.mp4").exists() and proc.kill.call_count == 1
    assert [r["fields"]["runs"] for r in events("shutdown_unconfirmed")] == [1]
    assert not events("work_cleanup")


@pytest.mark.parametrize("state", ["launcher_alive", "launcher_alive_already_ended_by_the_stop",
                                   "launcher_alive_already_ended_but_stop_failed", "launcher_gone_stop_succeeded",
                                   "launcher_gone_stop_failed", "launcher_gone_stop_unfinished"])
def test_windows_cancel_followed_at_once_by_quit_keeps_accounting(
    manager, running, windows_tree, monkeypatch, state
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"merge in progress")
    manager.remove(task.id)
    helper = queue.QProcess.instances[1]
    assert task.id not in manager._extractor_procs and proc in manager._extractor_stopping
    if state.startswith("launcher_alive_already"):
        windows_tree.outcome.code = 128  # our taskkill finds nothing: the stop underway got there first
        helper.finishes_with = 0 if state.endswith("by_the_stop") else 1
    elif state != "launcher_alive":
        proc.finish(-9)  # the tree stop is still outstanding
        helper.finishes_with = {"launcher_gone_stop_succeeded": 0, "launcher_gone_stop_failed": 1}.get(state)
    cleanups = Mock(wraps=queue.cleanup_work_directory)
    monkeypatch.setattr(queue, "cleanup_work_directory", cleanups)

    manager.stop_extractors_for_shutdown()
    manager._maybe_start_next = Mock()  # nothing queued may start while leaving
    helper.finish(0)
    proc.finish(-9)

    assert [c.argv[-1] for c in windows_tree.calls] == (["4242"] if state.startswith("launcher_alive") else [])
    cleaned = state in ("launcher_alive", "launcher_alive_already_ended_by_the_stop", "launcher_gone_stop_succeeded")
    assert work.path.exists() != cleaned and cleanups.call_count == int(cleaned)
    assert not manager._maybe_start_next.called and manager._extractor_stopping == {}
    # A stop whose outcome is not a success is reported, even when its launcher is already gone.
    assert [r["fields"]["runs"] for r in events("shutdown_unconfirmed")] == ([] if cleaned else [1])


@pytest.mark.parametrize("remove_first", [False, True], ids=["pause", "pause_then_remove"])
@pytest.mark.parametrize("tree_stop", ["confirmed", "not_found"])
def test_windows_pause_followed_at_once_by_quit(
    manager, running, windows_tree, monkeypatch, remove_first, tree_stop
):
    task, proc = running
    _launcher(monkeypatch, proc)
    windows_tree.outcome.code = 0 if tree_stop == "confirmed" else 128
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"merge in progress")
    published = Mock()
    monkeypatch.setattr(queue, "publish_output", published)
    manager.pause(task.id)
    if remove_first:
        manager.remove(task.id)  # detaches the directory from the pending pause

    manager.stop_extractors_for_shutdown()

    assert [c.argv[-1] for c in windows_tree.calls] == ["4242"]
    # Nothing can resume it after Cove exits, so its directory goes - but only once the tree is confirmed gone.
    assert work.path.exists() == (tree_stop == "not_found") and not published.called


def test_windows_quit_signals_only_owned_launchers_and_cleans_paused_work_too(
    manager, running, windows_tree, monkeypatch
):
    active, proc = running
    _launcher(monkeypatch, proc, pid=4242)
    active_work = manager._extractor_work[active.id]
    _sync_spawn(_running(manager))
    manager.settings.max_concurrent = 2
    paused = manager.tasks[manager.add_url(URL + "&paused", source_type="video")]
    manager._launch(paused)
    paused_proc = _launcher(monkeypatch, manager._extractor_procs[paused.id], pid=777)
    paused_work = manager._extractor_work[paused.id]
    manager.pause(paused.id)
    queue.QProcess.instances[-1].finish(0)
    paused_proc.finish(-9)
    assert paused.status == "paused" and paused.id in manager._extractor_paused_work

    manager.stop_extractors_for_shutdown()

    assert [c.argv[-1] for c in windows_tree.calls] == ["4242"]  # no PID of anyone else is passed
    assert not paused_work.path.exists() and not active_work.path.exists()


def _busy(count):
    """cleanup_work_directory failing `count` times with the sharing violation a just-killed process leaves."""
    real = queue.cleanup_work_directory
    state = SimpleNamespace(left=count, calls=0)

    def cleanup(work):
        state.calls += 1
        if state.left:
            state.left -= 1
            error = PermissionError(13, "in use")
            error.winerror = 32
            raise error
        return real(work)

    return state, cleanup


@pytest.mark.parametrize("busy", [2, 99], ids=["released", "never_released"])
def test_windows_cleanup_waits_out_files_the_killed_processes_still_hold(
    manager, running, windows_tree, monkeypatch, busy
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    timers = []
    monkeypatch.setattr(queue.QTimer, "singleShot", lambda ms, callback: timers.append((ms, callback)))
    state, cleanup = _busy(busy)
    monkeypatch.setattr(queue, "cleanup_work_directory", cleanup)
    errors = []
    manager.error.connect(errors.append)
    work = manager._extractor_work[task.id]
    manager.remove(task.id)
    queue.QProcess.instances[1].finish(0)
    proc.finish(-9)
    assert work.path.exists() and manager._busy_cleanups == [work] and not errors  # busy: no failure yet
    while len(timers) and timers[-1][0] != 5000:
        ms, callback = timers.pop()
        callback()
    delays = [ms for ms, _ in timers if ms != 5000]
    if busy == 2:
        assert not work.path.exists() and manager._busy_cleanups == [] and not errors
        assert [r["fields"]["result"] for r in events("work_cleanup")] == ["success"]
    else:
        assert work.path.exists() and manager._busy_cleanups == [] and len(errors) == 1
        assert state.calls == 1 + len(queue._CLEANUP_BUSY_RETRY_MS)
        assert [r["fields"]["result"] for r in events("work_cleanup")] == ["failure"]
    assert delays == []


def test_windows_quit_finishes_a_cleanup_that_was_waiting_for_busy_files(
    manager, running, windows_tree, monkeypatch
):
    task, proc = running
    _launcher(monkeypatch, proc)
    monkeypatch.setattr(queue.QTimer, "singleShot", lambda ms, callback: None)  # the retry never gets to run
    state, cleanup = _busy(1)
    monkeypatch.setattr(queue, "cleanup_work_directory", cleanup)
    work = manager._extractor_work[task.id]
    manager.remove(task.id)
    queue.QProcess.instances[1].finish(0)
    proc.finish(-9)
    assert work.path.exists() and manager._busy_cleanups == [work]

    manager.stop_extractors_for_shutdown()

    assert not work.path.exists() and manager._busy_cleanups == []


@pytest.mark.parametrize("busy", [3, 10 ** 6], ids=["released", "never_released"])
def test_windows_quit_waits_for_busy_files_only_within_its_budget(
    manager, running, windows_tree, monkeypatch, busy
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(queue, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds)))
    state, cleanup = _busy(busy)
    monkeypatch.setattr(queue, "cleanup_work_directory", cleanup)
    work = manager._extractor_work[task.id]

    manager.stop_extractors_for_shutdown()

    assert (not work.path.exists()) == (busy == 3)
    assert clock.now - 1000.0 <= queue._EXTRACTOR_SHUTDOWN_SECONDS + 0.1  # never waits past the shutdown budget
    # A directory still busy at the deadline is kept, and reported as such.
    assert [r["fields"]["result"] for r in events("work_cleanup")] == (["success"] if busy == 3 else ["retained"])


def test_windows_quit_keeps_directories_once_its_budget_is_spent(manager, running, windows_tree, monkeypatch):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(queue, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds)))
    spent = windows_tree.calls  # the stop succeeds, but takes the whole budget
    original_wait = queue.subprocess.Popen.wait

    def slow_wait(self, timeout=None):
        clock.now += queue._EXTRACTOR_SHUTDOWN_SECONDS
        return original_wait(self, timeout)

    monkeypatch.setattr(queue.subprocess.Popen, "wait", slow_wait)
    work = manager._extractor_work[task.id]

    manager.stop_extractors_for_shutdown()

    assert [c.argv[-1] for c in spent] == ["4242"] and work.path.exists()
    assert [r["fields"]["result"] for r in events("work_cleanup")] == ["retained"]


def test_windows_quit_dispatches_nothing_once_its_budget_is_spent(manager, running, windows_tree, monkeypatch):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    monkeypatch.setattr(queue, "_EXTRACTOR_SHUTDOWN_SECONDS", 0)
    work = manager._extractor_work[task.id]

    manager.stop_extractors_for_shutdown()

    assert windows_tree.calls == [] and proc.kill.call_count == 1 and work.path.exists()
    assert [r["fields"]["runs"] for r in events("shutdown_unconfirmed")] == [1]


@pytest.mark.parametrize("exit_first", ["launcher", "helper"])
def test_windows_cancel_settles_once_whichever_process_ends_last(
    manager, running, windows_tree, monkeypatch, exit_first
):
    task, proc = running
    _launcher(monkeypatch, proc)
    changed = []
    manager.task_changed.connect(changed.append)
    work = manager._extractor_work[task.id]
    manager.remove(task.id)
    helper = queue.QProcess.instances[1]
    first, second = (proc, helper) if exit_first == "launcher" else (helper, proc)

    first.finish(-9 if first is proc else 0)
    assert work.path.exists() and proc in manager._extractor_stopping  # one outcome is not a settled stop
    second.finish(-9 if second is proc else 0)

    assert not work.path.exists() and manager._extractor_stopping == {}
    second.finished.emit(0, 0)  # a late duplicate event changes nothing
    assert changed.count(task.id) == 0 and manager._busy_cleanups == []


@pytest.mark.parametrize("helper_result", [0, 1], ids=["stop_succeeded", "stop_failed"])
def test_windows_quit_uses_the_result_of_a_stop_that_had_already_settled(
    manager, running, windows_tree, monkeypatch, helper_result
):
    # Qt reports a finished process only once: waitForFinished is false afterwards, so the verdict is kept.
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    windows_tree.outcome.code = 128  # our own taskkill finds the tree already gone
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"merge in progress")
    manager.remove(task.id)
    queue.QProcess.instances[1].finish(helper_result)  # the launcher's own exit has not been delivered yet
    assert proc in manager._extractor_stopping

    manager.stop_extractors_for_shutdown()

    ended = helper_result == 0
    assert work.path.exists() != ended
    assert [r["fields"]["runs"] for r in events("shutdown_unconfirmed")] == ([] if ended else [1])


def test_windows_cancel_that_cannot_dispatch_a_tree_stop_is_still_accounted_for_at_quit(
    manager, running, windows_tree, monkeypatch
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    monkeypatch.delenv("SystemRoot")  # no taskkill.exe path can be built
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"a writer may still own this")
    manager.remove(task.id)
    assert proc.kill.call_count == 1 and proc in manager._extractor_stopping

    manager.stop_extractors_for_shutdown()
    proc.finish(-9)  # a callback after Qt teardown must find nothing attached

    assert work.path.exists() and manager._extractor_stopping == {}
    assert [r["fields"]["runs"] for r in events("shutdown_unconfirmed")] == [1]


def test_windows_quit_spends_one_budget_however_many_stops_stall(manager, windows_tree, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(queue, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds)))
    events = _diag_events(monkeypatch)
    created = []

    class Stalled:
        def __init__(self, argv, **kwargs):
            created.append(argv)

        def wait(self, timeout=None):
            clock.now += timeout  # the whole wait is spent
            raise subprocess.TimeoutExpired("taskkill", timeout)

    monkeypatch.setattr(queue.subprocess, "Popen", Stalled)
    launchers = []
    for number in range(16):  # the most the settings allow at once
        launcher = queue.QProcess(manager)
        launcher.start("yt-dlp", [])
        monkeypatch.setattr(launcher, "processId", lambda number=number: 5000 + number)
        launcher.kill = Mock()
        manager._extractor_procs[100 + number] = launcher
        launchers.append(launcher)

    manager.stop_extractors_for_shutdown()

    assert len(created) == 16 and all(launcher.kill.call_count == 1 for launcher in launchers)
    assert clock.now - 1000.0 <= queue._EXTRACTOR_SHUTDOWN_SECONDS
    assert [r["fields"]["runs"] for r in events("shutdown_unconfirmed")] == [16]


@pytest.mark.parametrize("retry", ["confirmed", "failed"])
@pytest.mark.parametrize("action", ["remove", "pause"])
def test_windows_tree_stop_that_never_settles_ends_unconfirmed(
    manager, running, windows_tree, monkeypatch, action, retry
):
    task, proc = running
    _sync_spawn(_running(manager))
    manager.settings.max_concurrent = 1
    waiting = manager.tasks[manager.add_url(URL + "&next", source_type="video")]
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    timers = []
    monkeypatch.setattr(queue.QTimer, "singleShot", lambda ms, callback: timers.append((ms, callback)))
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"a writer may still own this")
    getattr(manager, action)(task.id)
    queue.QProcess.instances[1].kill = Mock()  # termination stays pending, as it can behind I/O
    assert proc in manager._extractor_stopping

    for ms, callback in sorted(t for t in timers if t[0] >= 5000):
        callback()

    assert [ms for ms, _ in timers if ms >= 5000] == [5000, 5000 + queue._EXTRACTOR_STOP_GRACE_MS]
    assert len(events("stop_unconfirmed")) == 1 and not events("work_cleanup")
    assert (work.path / "movie.temp.mp4").exists()
    # The queue operation is over, but the live launcher is still owned: quit must find it again.
    assert proc in manager._extractor_stopping
    if action == "pause":
        assert task.status == "paused" and task.id not in manager._extractor_paused_work
        assert task.id not in manager._extractor_work  # not reusable: a writer may still use it
    else:
        assert waiting.status == "active"

    others = len(manager._extractor_procs)  # the queue moved on: its run belongs to quit as well
    windows_tree.outcome.code = 0 if retry == "confirmed" else 1  # what quit's own taskkill then finds
    manager.stop_extractors_for_shutdown()

    confirmed = retry == "confirmed"
    assert [c.argv[-1] for c in windows_tree.calls if c.argv[-1] == "4242"] == ["4242"]
    assert proc.kill.call_count == (1 if confirmed else 2)  # the 5 s force-kill, and quit's own if unconfirmed
    # A later confirmation may clean what the stalled stop kept (a paused run's directory included); a failure never does.
    assert [r["fields"]["runs"] for r in events("shutdown_unconfirmed")] == ([others] if confirmed else [1 + others])
    assert (work.path / "movie.temp.mp4").exists() != confirmed and manager._extractor_stopping == {}


@pytest.mark.parametrize("failure", ["exit_code", "failed_start"])
@pytest.mark.parametrize("helper_result", [0, 1, None], ids=["helper_ended_it", "helper_failed", "helper_pending"])
def test_windows_quit_trusts_the_stop_underway_when_its_own_taskkill_fails(
    manager, running, windows_tree, monkeypatch, failure, helper_result
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"merge in progress")
    manager.remove(task.id)
    helper = queue.QProcess.instances[1]
    helper.finishes_with = helper_result  # what the first taskkill reports when quit waits for it
    windows_tree.outcome.code, windows_tree.outcome.start_error = 1, failure == "failed_start"

    manager.stop_extractors_for_shutdown()

    ended = helper_result == 0
    assert work.path.exists() != ended
    assert [r["fields"]["runs"] for r in events("shutdown_unconfirmed")] == ([] if ended else [1])
    assert proc.kill.call_count == int(not ended)


@pytest.mark.parametrize("remove", [False, True], ids=["pause", "pause_then_remove"])
@pytest.mark.parametrize("launcher_first", [False, True], ids=["helper_first", "launcher_first"])
def test_windows_failed_pause_stop_reports_the_directory_it_kept_whatever_ends_first(
    manager, running, windows_tree, monkeypatch, remove, launcher_first
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"merge in progress")
    manager.pause(task.id)
    if remove:
        manager.remove(task.id)  # detaches the pending pause's directory
    helper = queue.QProcess.instances[1]

    for ending in ((lambda: proc.finish(-9), lambda: helper.finish(1)) if launcher_first
                   else (lambda: helper.finish(1), lambda: proc.finish(-9))):
        ending()

    assert work.path.exists() and manager._extractor_stopping == {}
    assert [r["fields"]["work_kept"] for r in events("stop_unconfirmed")] == [True]
    assert task.id not in manager._extractor_paused_work and not events("work_cleanup")


def test_windows_quit_makes_no_cleanup_attempt_after_the_deadline_even_if_a_sleep_overruns(
    manager, running, windows_tree, monkeypatch
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(queue, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + queue._EXTRACTOR_SHUTDOWN_SECONDS + 1)))
    state, cleanup = _busy(10 ** 6)
    monkeypatch.setattr(queue, "cleanup_work_directory", cleanup)
    work = manager._extractor_work[task.id]

    manager.stop_extractors_for_shutdown()

    assert state.calls == 1 and work.path.exists()
    assert [r["fields"]["result"] for r in events("work_cleanup")] == ["retained"]


def test_windows_stall_that_delays_the_helpers_result_does_not_turn_a_finished_stop_into_a_failure(
    manager, running, windows_tree, monkeypatch
):
    # Seen natively: the GUI thread was blocked for ~48 s (a synchronous aria2 call behind a disk stall).
    # The stop had long succeeded, but the 5 s and 7 s timers ran before Qt delivered the helper's result.
    task, proc = running
    _sync_spawn(_running(manager))
    manager.settings.max_concurrent = 1
    waiting = manager.tasks[manager.add_url(URL + "&next", source_type="video")]
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    timers = []
    monkeypatch.setattr(queue.QTimer, "singleShot", lambda ms, callback: timers.append((ms, callback)))
    work = manager._extractor_work[task.id]
    (work.path / "movie.temp.mp4").write_bytes(b"merge in progress")
    manager.remove(task.id)
    helper = queue.QProcess.instances[1]
    helper.finishes_with, proc.finishes_with = 0, -9  # both finished long ago, their signals still queued

    for _ms, callback in sorted(t for t in timers if t[0] >= 5000):
        callback()

    assert not events("stop_unconfirmed") and not work.path.exists()
    assert waiting.status == "active" and manager._extractor_stopping == {}


def _two_runs(manager, monkeypatch):
    """Two active launchers, each with a directory of its own."""
    first, first_proc = next(iter(manager._extractor_procs.items()))
    first_proc = _launcher(monkeypatch, first_proc, pid=4242)
    _sync_spawn(_running(manager))
    manager.settings.max_concurrent = 2
    second = manager.tasks[manager.add_url(URL + "&second", source_type="video")]
    manager._launch(second)
    second_proc = _launcher(monkeypatch, manager._extractor_procs[second.id], pid=777)
    return [(manager._extractor_work[tid], tid) for tid in (first, second.id)], (first_proc, second_proc)


def test_windows_quit_settles_every_stop_before_it_cleans_any_directory(
    manager, running, windows_tree, monkeypatch
):
    works, _procs = _two_runs(manager, monkeypatch)
    order = []
    wait = queue.subprocess.Popen.wait
    monkeypatch.setattr(queue.subprocess.Popen, "wait", lambda self, timeout=None: (
        order.append(("stop", self.argv[-1])), wait(self, timeout))[1])
    clean = queue.cleanup_work_directory
    monkeypatch.setattr(queue, "cleanup_work_directory", lambda work: (order.append(("clean", work.path.name)), clean(work))[1])

    manager.stop_extractors_for_shutdown()

    assert order == [("stop", "4242"), ("stop", "777")] + [("clean", w.path.name) for w, _ in works]
    assert not any(w.path.exists() for w, _ in works)


def test_windows_quit_cleans_within_the_allowance_it_has_left_and_keeps_the_rest(
    manager, running, windows_tree, monkeypatch
):
    works, _procs = _two_runs(manager, monkeypatch)
    events = _diag_events(monkeypatch)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(queue, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds)))
    clean = queue.cleanup_work_directory

    def slow_cleanup(work):  # one call that runs past the allowance cannot be interrupted
        clean(work)
        clock.now += queue._EXTRACTOR_SHUTDOWN_SECONDS + 1

    monkeypatch.setattr(queue, "cleanup_work_directory", slow_cleanup)

    manager.stop_extractors_for_shutdown()

    assert [w.path.exists() for w, _ in works] == [False, True]  # nothing new is begun once it is spent
    assert [r["fields"]["result"] for r in events("work_cleanup")] == ["success", "retained"]


def test_windows_directory_is_not_reused_while_its_earlier_stop_is_unsettled(
    manager, running, windows_tree, monkeypatch
):
    # The tree stop succeeded but the launcher is still unreaped when the stop is given up on.
    task, proc = running
    _sync_spawn(_running(manager))
    _launcher(monkeypatch, proc)
    timers = []
    monkeypatch.setattr(queue.QTimer, "singleShot", lambda ms, callback: timers.append((ms, callback)))
    old = manager._extractor_work[task.id]
    (old.path / "movie.fvideo.mp4").write_bytes(b"downloaded")
    manager.pause(task.id)
    queue.QProcess.instances[1].finish(0)
    for _ms, callback in sorted(t for t in timers if t[0] >= 5000):
        callback()

    assert task.status == "paused" and task.id not in manager._extractor_paused_work
    manager.resume(task.id)  # nothing may reuse the directory: it gets a fresh private one
    new = manager._extractor_work[task.id]
    assert new.path != old.path and (old.path / "movie.fvideo.mp4").exists()
    newer = _launcher(monkeypatch, manager._extractor_procs[task.id], pid=5151)
    (new.path / "movie.fvideo.mp4").write_bytes(b"newer run still writing")
    windows_tree.outcome.code = 1
    manager.pause(task.id)  # its own stop fails
    queue.QProcess.instances[-1].finish(1)
    newer.finish(-9)
    assert task.id not in manager._extractor_work and new.path.exists()
    cleaned = []
    clean = queue.cleanup_work_directory
    monkeypatch.setattr(queue, "cleanup_work_directory", lambda work: (cleaned.append(work), clean(work))[1])

    manager.stop_extractors_for_shutdown()

    # The earlier stop is confirmed and owns only its own directory; the newer run's is never touched.
    assert cleaned == [old] and not old.path.exists() and new.path.exists()


def test_windows_confirmed_pause_with_everything_settled_still_reuses_its_directory(
    manager, running, windows_tree, monkeypatch
):
    task, proc = running
    _sync_spawn(_running(manager))
    _launcher(monkeypatch, proc)
    work = manager._extractor_work[task.id]
    (work.path / "movie.fvideo.mp4").write_bytes(b"downloaded")
    manager.pause(task.id)
    queue.QProcess.instances[1].finish(0)
    proc.finish(-9)

    assert task.id in manager._extractor_paused_work and manager._extractor_stopping == {}
    manager.resume(task.id)

    assert manager._extractor_work[task.id] == work and (work.path / "movie.fvideo.mp4").exists()


def test_windows_cleanup_retry_is_not_begun_once_the_allowance_ran_out_during_the_attempt(
    manager, running, windows_tree, monkeypatch
):
    task, proc = running
    _launcher(monkeypatch, proc)
    events = _diag_events(monkeypatch)
    clock = SimpleNamespace(now=1000.0, sleeps=0)

    def sleep(seconds):
        clock.sleeps += 1
        clock.now += seconds

    monkeypatch.setattr(queue, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now, sleep=sleep))
    state, cleanup = _busy(10 ** 6)

    def slow_busy(work):  # a deletion that starts in time, runs past the deadline, then reports busy files
        clock.now += queue._EXTRACTOR_SHUTDOWN_SECONDS + 0.2
        cleanup(work)

    monkeypatch.setattr(queue, "cleanup_work_directory", slow_busy)
    work = manager._extractor_work[task.id]

    manager.stop_extractors_for_shutdown()

    assert state.calls == 1 and clock.sleeps == 0 and work.path.exists()
    assert [r["fields"]["result"] for r in events("work_cleanup")] == ["retained"]
