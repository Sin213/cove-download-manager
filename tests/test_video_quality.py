"""Video metadata lookup and explicit resolution selection."""

import json
import os
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialogButtonBox, QLineEdit

from cove import db, dialogs, extractor, main_window, netiface, queue, video_info
from cove.extractor import (
    FORMATS_MARKER,
    INFO_MARKER,
    VideoChoice,
    VideoInfo,
    VideoInfoUnavailable,
    parse_ytdlp_video_info,
    quality_format_selector,
    ytdlp_command,
    ytdlp_info_command,
)
from tests.test_queue import _row, _running, _sync_spawn, fake_process, queue_env  # noqa: F401
from tests.test_video_download import (  # noqa: F401
    TITLE, URL, YOUTUBE, finish, manager, progress, resumable_stop,
)

AUTO = "bv*[height<=1080]+ba/b[height<=1080]/b"
AUTO_BOUND = (
    "bv*[height<=1080][protocol~='^https?$']+ba[protocol~='^https?$']/"
    "b[height<=1080][protocol~='^https?$']/b[protocol~='^https?$']"
)


def fmt(height=None, vcodec="avc1.640028", protocol="https", ext="mp4"):
    entry = {"vcodec": vcodec, "protocol": protocol, "ext": ext}
    if height is not None:
        entry["height"] = height
    return entry


def printed(title="A video", duration=635, formats=None):
    summary = {"title": title}
    if duration is not None:
        summary["duration"] = duration
    return (
        f"{INFO_MARKER}{json.dumps(summary)}\n"
        f"{FORMATS_MARKER}{json.dumps(formats if formats is not None else [])}\n"
    )


# --- parsing and filtering --------------------------------------------------


def test_choices_are_deduplicated_descending_and_video_only():
    formats = [
        {"vcodec": "none", "acodec": "mp4a", "protocol": "https", "ext": "m4a"},  # audio only
        fmt(27, "none", "mhtml", "mhtml"),  # storyboard
        fmt(90, "none", "mhtml", "mhtml"),
        fmt(360), fmt(360, "vp9", ext="webm"), fmt(360, "av01", "m3u8_native"),  # equivalent choices
        fmt(1080), fmt(1080, "vp9", ext="webm"), fmt(720),
        fmt(2160, "vp09"), fmt(1440, "av01"),
        fmt(None),  # no picture size
    ]
    info = parse_ytdlp_video_info(printed(formats=formats))
    assert info.heights == (2160, 1440, 1080, 720, 360)
    assert info.title == "A video" and info.duration == 635


def test_bound_lookup_offers_only_direct_http_resolutions():
    formats = [fmt(360), fmt(720, protocol="m3u8_native"), fmt(1080, protocol="http_dash_segments"),
               fmt(480, protocol="http")]
    assert parse_ytdlp_video_info(printed(formats=formats)).heights == (1080, 720, 480, 360)
    assert parse_ytdlp_video_info(printed(formats=formats), direct_only=True).heights == (480, 360)


@pytest.mark.parametrize("formats", [None, "NA", [], {}, [1, "x", None], [{"height": True, "vcodec": "avc1"}],
                                     [{"height": "720", "vcodec": "avc1"}], [{"height": 0}],
                                     [{"height": 10 ** 9}]])
def test_unusable_formats_offer_no_choices(formats):
    output = f"{INFO_MARKER}{json.dumps({'title': 't'})}\n{FORMATS_MARKER}{json.dumps(formats)}\n"
    assert parse_ytdlp_video_info(output) == VideoInfo("t", None, ())


def test_each_choice_shows_its_widest_picture():
    formats = [fmt(818) | {"width": 1920}, fmt(818) | {"width": 1280}, fmt(1080) | {"width": 1920.0},
               fmt(720) | {"width": "wide"}, fmt(480) | {"width": 10 ** 9}, fmt(360)]
    info = parse_ytdlp_video_info(printed(formats=formats))
    assert info.choices == (VideoChoice(1080, 1920), VideoChoice(818, 1920), VideoChoice(720),
                            VideoChoice(480), VideoChoice(360))
    assert [c.label for c in info.choices] == [
        "1080p (1920×1080)", "818p (1920×818)", "720p", "480p", "360p"]


def test_whole_number_float_heights_are_accepted():
    formats = [{"height": 720.0, "vcodec": "avc1"}, {"height": 719.5}]
    assert parse_ytdlp_video_info(printed(formats=formats)).heights == (720,)


@pytest.mark.parametrize("output", [
    "", "garbage\n", INFO_MARKER + "not json\n", INFO_MARKER + "[]\n", INFO_MARKER + "NA\n",
    pytest.param("x" * (extractor.MAX_INFO_OUTPUT + 1), id="oversized"),
])
def test_unparseable_output_is_no_info(output):
    assert parse_ytdlp_video_info(output) is None


def test_missing_format_record_is_not_fatal():
    info = parse_ytdlp_video_info(INFO_MARKER + json.dumps({"title": "t", "duration": 5}) + "\n")
    assert info == VideoInfo("t", 5, ())


@pytest.mark.parametrize("duration", [None, True, "10", -1, 0, float("nan"), float("inf"), 10 ** 12])
def test_untrustworthy_duration_is_dropped(duration):
    assert parse_ytdlp_video_info(printed(duration=duration)).duration is None


def test_title_is_display_safe_and_bounded():
    hostile = "A\x00B\x1b[31m\u202eC\u200bD\n\tE" + "x" * 500
    info = parse_ytdlp_video_info(printed(title=hostile))
    assert info.title.startswith("AB[31mCD E") and len(info.title) == extractor.MAX_INFO_TITLE
    assert info.title.endswith("\u2026")
    assert not any(ord(c) < 32 or c in "\u202e\u200b" for c in info.title)
    assert parse_ytdlp_video_info(printed(title=7)).title == ""


def test_parsed_result_retains_no_engine_payload():
    secret = "https://rr1.example/videoplayback?sig=SECRET"
    formats = [dict(fmt(720), url=secret, http_headers={"Cookie": "SECRET"}), fmt(360)]
    info = parse_ytdlp_video_info(printed(formats=formats) + "WARNING: " + secret + "\n")
    assert "SECRET" not in repr(info) and set(vars(info)) == {"title", "duration", "choices"}


def test_duration_text():
    assert [extractor.format_duration(s) for s in (5, 65, 3600, 3725)] == ["0:05", "1:05", "1:00:00", "1:02:05"]


# --- commands -----------------------------------------------------------------


def _selector(cmd):
    return cmd[cmd.index("-f") + 1]


@pytest.mark.parametrize("url", [YOUTUBE, URL, "https://archive.org/details/item"])
@pytest.mark.parametrize("address", ["", "127.0.0.2"])
@pytest.mark.parametrize("title", [False, True])
def test_auto_command_is_unchanged(url, address, title):
    options = {"source_address": address, "print_title": title}
    explicit_zero = ytdlp_command(url, "o.%(ext)s", "yt-dlp", height=0, **options)
    assert explicit_zero == ytdlp_command(url, "o.%(ext)s", "yt-dlp", **options)
    assert _selector(explicit_zero) == (AUTO_BOUND if address else AUTO)


def test_explicit_selector_is_exact_with_no_fallback():
    assert quality_format_selector(1080) == "bv*[height=1080]+ba/b[height=1080]"
    bound = quality_format_selector(360, direct_only=True)
    assert bound == ("bv*[height=360][protocol~='^https?$']+ba[protocol~='^https?$']/"
                     "b[height=360][protocol~='^https?$']")
    for selector in (quality_format_selector(1080), bound):
        assert "<=" not in selector and not selector.endswith("/b") and "/b*" not in selector
    command = ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", height=2160)
    assert _selector(command) == quality_format_selector(2160)
    baseline = ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp")
    assert [a for a in command if a != _selector(command)] == [a for a in baseline if a != _selector(baseline)]
    bound_command = ytdlp_command(YOUTUBE, "o.%(ext)s", "yt-dlp", source_address="127.0.0.2", height=720)
    assert _selector(bound_command) == quality_format_selector(720, direct_only=True)


def test_info_command_never_downloads_and_prints_only_bounded_records():
    cmd = ytdlp_info_command(YOUTUBE, "yt-dlp")
    assert cmd[0] == "yt-dlp" and cmd[-1] == YOUTUBE
    assert {"--simulate", "--no-playlist", "--ignore-config", "--no-plugin-dirs"} <= set(cmd)
    assert not {"-f", "-o", "--add-header", "--cookies", "--merge-output-format"} & set(cmd)
    templates = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--print"]
    assert len(templates) == 2 and all("url" not in t and "headers" not in t for t in templates)


def test_info_command_keeps_bound_and_media_page_options():
    bound = ytdlp_info_command(YOUTUBE, "yt-dlp", source_address="127.0.0.2")
    assert bound[1:9] == ["--ignore-config", "--no-plugin-dirs", "--use-extractors", "youtube.*,end",
                          "--source-address", "127.0.0.2", "--break-match-filters", "!is_live"]
    page = ytdlp_info_command("https://ARCHIVE.org/details/item#x", "yt-dlp")
    assert page[-1] == "https://archive.org/details/item" and "archive.org,wikimedia.org,end" in page


# --- the installed engine -----------------------------------------------------


def _engine_pick(tmp_path, selector, formats):
    exe = extractor.resolve_ytdlp()
    if not exe:
        pytest.skip("yt-dlp is not installed")
    info = {"id": "x", "title": "t", "extractor": "generic", "webpage_url": "https://h/x",
            "formats": [dict(f, url="https://h/" + f["format_id"]) for f in formats]}
    path = tmp_path / "info.json"
    path.write_text(json.dumps(info))
    result = subprocess.run(
        [exe, "--ignore-config", "--no-plugin-dirs", "--load-info-json", str(path), "-f", selector,
         "--print", "%(format_id)s", "--simulate"],
        capture_output=True, text=True, errors="replace", timeout=60,
    )
    return result.returncode, result.stdout.strip(), result.stderr


def _stream(format_id, height=None, vcodec="avc1", acodec="none", protocol="https", ext="mp4"):
    entry = {"format_id": format_id, "ext": ext, "protocol": protocol, "vcodec": vcodec, "acodec": acodec}
    if height:
        entry.update(height=height, width=height * 16 // 9)
    return entry


ENGINE_FORMATS = [
    _stream("audio", vcodec="none", acodec="mp4a"),
    _stream("v360", 360), _stream("v1080", 1080), _stream("v1080hls", 1080, protocol="m3u8_native"),
    _stream("v2160", 2160, "vp9", ext="webm"), _stream("both720", 720, acodec="mp4a"),
    _stream("sb", 90, "none", "none", "mhtml", "mhtml"),
]


@pytest.mark.parametrize("height,picked", [
    (360, "v360+audio"), (1080, "v1080+audio"), (2160, "v2160+audio"),  # separate streams are merged
    (720, "both720"),  # one combined stream already carries audio
])
def test_engine_selects_exactly_the_requested_height(tmp_path, height, picked):
    selector = _selector(ytdlp_command(YOUTUBE, "o", "yt-dlp", height=height))
    assert _engine_pick(tmp_path, selector, ENGINE_FORMATS)[:2] == (0, picked)


def test_engine_bound_selector_ignores_streaming_formats(tmp_path):
    selector = _selector(ytdlp_command(YOUTUBE, "o", "yt-dlp", source_address="127.0.0.2", height=1080))
    assert _engine_pick(tmp_path, selector, ENGINE_FORMATS)[:2] == (0, "v1080+audio")
    only_hls = [f for f in ENGINE_FORMATS if f["format_id"] in ("audio", "v1080hls")]
    assert _engine_pick(tmp_path, selector, only_hls)[0] != 0


@pytest.mark.parametrize("height", [480, 1440, 2161])
def test_engine_never_substitutes_another_height(tmp_path, height):
    code, out, err = _engine_pick(tmp_path, quality_format_selector(height), ENGINE_FORMATS)
    assert code != 0 and out == "" and "Requested format is not available" in err


def test_engine_auto_selector_still_caps_at_1080(tmp_path):
    assert _engine_pick(tmp_path, AUTO, ENGINE_FORMATS)[:2] == (0, "v1080+audio")


@pytest.mark.parametrize("address", ["", "127.0.0.2"], ids=["unbound", "bound"])
def test_engine_output_parses_with_the_installed_printer(tmp_path, address):
    exe = extractor.resolve_ytdlp()
    if not exe:
        pytest.skip("yt-dlp is not installed")
    title = "Titre \u00e9t\u00e9 \u2603"
    info = {"id": "x", "title": title, "duration": 125.5, "extractor": "generic",
            "webpage_url": "https://h/x",
            "formats": [dict(f, url="https://h/" + f["format_id"]) for f in ENGINE_FORMATS]}
    path = tmp_path / "info.json"
    path.write_text(json.dumps(info), encoding="utf-8")
    cmd = ytdlp_info_command("https://h/x", exe, source_address=address)[:-1] + ["--load-info-json", str(path)]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=60, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    assert result.returncode == 0, result.stderr
    parsed = parse_ytdlp_video_info(result.stdout)
    assert (parsed.title, parsed.duration, parsed.heights) == (title, 125, (2160, 1080, 720, 360))
    assert parsed.choices[1] == VideoChoice(1080, 1920)
    assert "https://h/" not in result.stdout


# --- queue: validation, persistence and failure -----------------------------


@pytest.mark.parametrize("bad", [True, "1080", 1080.0, -1, 5, 10 ** 6, None])
def test_invalid_height_is_refused_not_rounded(manager, bad):
    errors = []
    manager.error.connect(errors.append)
    assert manager.add_url(URL, source_type="video", video_height=bad) is None
    assert errors == ["Choose a valid video resolution."] and not manager.tasks


@pytest.mark.parametrize("url", [YOUTUBE, URL, "https://h/a.mp4"])
def test_height_needs_the_video_dialog(manager, url):
    errors = []
    manager.error.connect(errors.append)
    assert manager.add_url(url, video_height=720) is None
    assert errors == ["A video resolution can only be chosen for a video download."] and not manager.tasks


def test_pasted_youtube_is_a_video_task_without_a_quality(manager):
    tid = manager.add_url(YOUTUBE)
    task = manager.tasks[tid]
    assert task.source_type == "video" and task.video_height == 0
    manager._launch(task)
    assert _selector(manager._extractor_procs[tid].args) == AUTO


def test_auto_video_adds_nothing_new(manager):
    prepared = manager.prepare_url(URL, source_type="video")
    assert prepared.video_height == 0
    tid = manager.commit_prepared(prepared)
    with db.connect() as conn:
        assert conn.execute("SELECT video_height FROM downloads WHERE id=?", (tid,)).fetchone()[0] == 0
    manager._launch(manager.tasks[tid])
    assert _selector(manager._extractor_procs[tid].args) == AUTO


def test_chosen_height_reaches_the_engine_and_the_database(manager):
    tid = manager.add_url(URL, source_type="video", video_height=1080)
    task = manager.tasks[tid]
    assert (task.source_type, task.backend, task.video_height) == ("video", "yt-dlp", 1080)
    with db.connect() as conn:
        assert conn.execute("SELECT video_height FROM downloads WHERE id=?", (tid,)).fetchone()[0] == 1080
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    assert _selector(proc.args) == quality_format_selector(1080) and URL in proc.args


def test_chosen_height_survives_pause_resume_retry_and_restart(manager, queue_env, resumable_stop):
    _sync_spawn(_running(manager))
    tid = manager.add_url(URL, source_type="video", video_height=360)
    task = manager.tasks[tid]
    manager._launch(task)
    first = manager._extractor_procs[tid]
    first.emit_output(progress(50, 100))
    manager.pause(tid)
    manager.resume(tid)
    second = manager._extractor_procs[tid]
    assert second is not first and _selector(second.args) == quality_format_selector(360)
    second.finish(1)  # a failed attempt, then the user's retry
    assert task.status == "error" and task.video_height == 360
    manager.resume(tid)
    third = manager._extractor_procs[tid]
    assert third is not second and _selector(third.args) == quality_format_selector(360)
    manager.pause(tid)
    restarted, _, _ = queue_env()
    restored = restarted.tasks[tid]
    assert (restored.status, restored.video_height, restored.source_type) == ("paused", 360, "video")
    _running(restarted)
    _sync_spawn(restarted)
    restarted.resume(tid)
    assert _selector(restarted._extractor_procs[tid].args) == quality_format_selector(360)


def test_unavailable_height_is_a_clear_error_not_a_substitute(manager):
    tid = manager.add_url(URL, source_type="video", video_height=1080)
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output(TITLE + json.dumps("A title") + "\nERROR: [x] " + URL + ": Requested format is not available\n")
    proc.finish(1)
    assert task.status == "error"
    assert task.error == ("The selected 1080p resolution is not available for this video right now. "
                          "Add it again to choose another resolution, or use Auto.")
    assert "SECRET" not in task.error and URL not in task.error
    assert not manager._extractor_procs and task.output_path == ""


def test_auto_unavailable_format_message_is_unchanged(manager):
    tid = manager.add_url(URL, source_type="video")
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output("ERROR: Requested format is not available\n")
    proc.finish(1)
    assert task.error == ("The video could not be downloaded (yt-dlp exit code 1). "
                          "The site may require sign-in or block downloads.")


def test_explicit_height_completes_through_the_normal_publication(manager):
    tid = manager.add_url(URL, source_type="video", video_height=720)
    task = manager.tasks[tid]
    manager._launch(task)
    proc = manager._extractor_procs[tid]
    proc.emit_output(TITLE + json.dumps("Clip") + "\n" + progress(40, 100) + progress(100, 100, status="finished"))
    finish(proc)
    proc.finish(0)
    assert task.status == "completed" and task.filename == "Clip.mp4" and task.video_height == 720


# --- schema -----------------------------------------------------------------


def test_v8_database_upgrades_with_every_row_on_auto(tmp_path):
    import sqlite3
    path = tmp_path / "v8.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(db.SCHEMA)
        for migration in db._MIGRATIONS[:8]:
            for sql in migration:
                try:
                    conn.execute(sql)
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):
                        raise
        conn.execute("PRAGMA user_version=8")
        conn.execute("INSERT INTO downloads (url,out_dir,created_at,source_type,backend) VALUES (?,?,?,?,?)",
                     (URL, str(tmp_path), 1.0, "video", "yt-dlp"))
    db.init(path)
    with db.connect(path) as conn:
        columns = {r["name"]: r for r in conn.execute("PRAGMA table_info(downloads)")}
        assert columns["video_height"]["notnull"] == 1 and columns["video_height"]["dflt_value"] == "0"
        row = conn.execute("SELECT * FROM downloads").fetchone()
        assert row["video_height"] == 0
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
        assert queue._task_from_persisted_row(row).video_height == 0


def test_legacy_row_without_the_column_is_auto():
    class Row(dict):
        def keys(self):
            return list(super().keys())

    row = Row(id=1, url=URL, out_dir="/d", connections=1, speed_limit_kbps=0, filename=None,
              status="queued", total_bytes=0, completed_bytes=0, created_at=1.0, segments=0)
    assert queue._task_from_persisted_row(row).video_height == 0


@pytest.mark.parametrize("stored", ["abc", 5, -720, 10 ** 7, 1080.5, b"\x01"])
def test_unreadable_saved_height_fails_closed(queue_env, stored):
    q, _, _ = queue_env()
    with db.connect() as conn:
        # SQLite's column affinity is advisory: a damaged file can hold any value.
        row = _row(conn, url=URL, backend="yt-dlp", source_type="video", video_height=stored)
    restarted, _, _ = queue_env()
    assert row["id"] not in restarted.tasks
    with db.connect() as conn:
        saved = conn.execute("SELECT status, error FROM downloads WHERE id=?", (row["id"],)).fetchone()
    assert (saved["status"], saved["error"]) == ("error", queue.VIDEO_QUALITY_UNREADABLE)


# --- network policy for the lookup --------------------------------------------


def test_lookup_plan_unbound(manager):
    assert manager.video_lookup_plan(URL) == ("fake-yt-dlp", "")


def test_lookup_plan_uses_the_download_gate(manager, monkeypatch):
    seen = []
    monkeypatch.setattr(manager, "_media_engine_source_address", lambda t: seen.append(t) or "10.0.0.5")
    assert manager.video_lookup_plan(YOUTUBE) == ("fake-yt-dlp", "10.0.0.5")
    assert (seen[0].backend, seen[0].source_type, seen[0].url) == ("yt-dlp", "video", YOUTUBE)


@pytest.mark.parametrize("url,platform,expected", [
    (YOUTUBE, "win32", "only supported on Linux"),
    (URL, "linux", queue._MEDIA_URL_UNSUPPORTED_MESSAGE),
])
def test_bound_lookup_is_refused_never_run_unbound(manager, monkeypatch, url, platform, expected):
    manager.settings.torrent_network_interface = "test"
    monkeypatch.setattr(sys, "platform", platform)
    with pytest.raises(VideoInfoUnavailable) as refused:
        manager.video_lookup_plan(url)
    assert expected in str(refused.value)


def test_bound_lookup_requires_the_interface_to_exist(manager, monkeypatch):
    manager.settings.torrent_network_interface = "gone0"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(netiface, "interface_exists", lambda name: False)
    with pytest.raises(VideoInfoUnavailable, match="gone0"):
        manager.video_lookup_plan(YOUTUBE)


def test_lookup_needs_the_engine(manager, monkeypatch):
    monkeypatch.setattr(extractor, "resolve_ytdlp", lambda: None)
    with pytest.raises(VideoInfoUnavailable, match="yt-dlp is required"):
        manager.video_lookup_plan(URL)


# --- the lookup process -------------------------------------------------------


def _script(body):
    return [sys.executable, "-c", body]


class Calls:
    """Collects a signal's emissions; `wait` pumps the event loop until one arrives."""

    def __init__(self, signal):
        self.calls = []
        signal.connect(lambda *args: self.calls.append(args))

    def wait(self, timeout=20000):
        deadline = time.monotonic() + timeout / 1000
        while not self.calls and time.monotonic() < deadline:
            QTest.qWait(20)
        return bool(self.calls)

    def __len__(self):
        return len(self.calls)

    def __getitem__(self, index):
        return self.calls[index]

    def __iter__(self):
        return iter(self.calls)


@pytest.fixture
def lookup():
    item = video_info.VideoInfoLookup()
    yield item
    item.cancel()


GOOD = (
    "import json,sys;"
    f"print({INFO_MARKER!r}+json.dumps({{'title':'T','duration':65}}));"
    f"print({FORMATS_MARKER!r}+json.dumps([{{'height':1080,'vcodec':'avc1','protocol':'https','ext':'mp4'}},"
    "{'height':360,'vcodec':'avc1','protocol':'https','ext':'mp4'}]))"
)
REQUESTS_PROBE = ("import sys; print('[debug] Request Handlers: urllib, requests', file=sys.stderr); "
                  "sys.exit(2)")


def test_lookup_reports_one_summary(lookup, monkeypatch):
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: _script(GOOD))
    spy = Calls(lookup.done)
    lookup.start(3, "yt-dlp", URL)
    assert lookup.running and spy.wait(20000)
    serial, info, error = spy[0]
    assert (serial, error) == (3, "") and (info.title, info.duration, info.heights) == ("T", 65, (1080, 360))
    assert not lookup.running and len(spy) == 1


@pytest.mark.parametrize("body", ["import sys; sys.exit(1)", "print('hello')", "print('x'*700000)"],
                         ids=["exit", "no-records", "oversized"])
def test_failed_lookup_reports_a_generic_failure(lookup, monkeypatch, body):
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: _script(body))
    spy = Calls(lookup.done)
    lookup.start(1, "yt-dlp", URL)
    assert spy.wait(20000)
    assert spy[0][1:] == (None, video_info.FAILED_TEXT)


def test_missing_engine_is_a_failed_lookup(lookup, monkeypatch):
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: ["Z:/no/such/yt-dlp"])
    spy = Calls(lookup.done)
    lookup.start(1, "x", URL)
    assert spy.wait(20000) and spy[0][2] == video_info.FAILED_TEXT and not lookup.running


def test_lookup_times_out_and_stops_the_engine(lookup, monkeypatch, tmp_path):
    marker = tmp_path / "survived"
    body = f"import time; time.sleep(5); open({str(marker)!r}, 'w').write('x')"
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: _script(body))
    monkeypatch.setattr(video_info, "LOOKUP_TIMEOUT_MS", 300)
    spy = Calls(lookup.done)
    lookup.start(1, "yt-dlp", URL)
    assert spy.wait(20000) and spy[0][1:] == (None, video_info.TIMEOUT_TEXT)
    time.sleep(6)
    assert not marker.exists()


def test_cancelled_lookup_never_reports_and_stops_the_engine(lookup, monkeypatch, tmp_path):
    marker = tmp_path / "survived"
    body = f"import time; time.sleep(4); open({str(marker)!r}, 'w').write('x')"
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: _script(body))
    spy = Calls(lookup.done)
    lookup.start(1, "yt-dlp", URL)
    time.sleep(0.5)
    lookup.cancel()
    assert not lookup.running and not spy.wait(1000) and len(spy) == 0
    time.sleep(5)
    assert not marker.exists()


def test_a_newer_lookup_replaces_the_older_one(lookup, monkeypatch):
    commands = iter([_script("import time; time.sleep(30)"), _script(GOOD)])
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: next(commands))
    spy = Calls(lookup.done)
    lookup.start(1, "yt-dlp", URL)
    lookup.start(2, "yt-dlp", URL + "2")
    assert spy.wait(20000)
    assert [call[0] for call in spy] == [2] and len(spy) == 1


def test_bound_lookup_verifies_the_engine_before_the_network_request(lookup, monkeypatch, tmp_path):
    marker = tmp_path / "ran"
    info = _script(f"open({str(marker)!r}, 'w').write('x'); " + GOOD)
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: info)
    no_requests = ("import sys; print('[debug] Request Handlers: urllib, websockets', file=sys.stderr); "
                   "sys.exit(2)")
    monkeypatch.setattr(video_info, "ytdlp_handler_probe_command", lambda exe: _script(no_requests))
    spy = Calls(lookup.done)
    lookup.start(1, "yt-dlp", YOUTUBE, "10.0.0.5")
    assert spy.wait(20000) and spy[0][1:] == (None, video_info.UNVERIFIED_TEXT)
    assert not marker.exists()


def test_bound_lookup_runs_after_verification_and_keeps_direct_formats_only(lookup, monkeypatch):
    seen = []
    streaming = _script(GOOD.replace("'https','ext'", "'m3u8_native','ext'", 1))
    monkeypatch.setattr(video_info, "ytdlp_info_command",
                        lambda url, exe, source_address="": seen.append(source_address) or streaming)
    monkeypatch.setattr(video_info, "ytdlp_handler_probe_command", lambda exe: _script(REQUESTS_PROBE))
    spy = Calls(lookup.done)
    lookup.start(1, "yt-dlp", YOUTUBE, "10.0.0.5")
    assert spy.wait(20000)
    assert seen == ["10.0.0.5"] and spy[0][1].heights == (360,)


# --- the dialog -----------------------------------------------------------------


class FakeLookup:
    """Records starts; the test delivers results itself."""

    instances = []

    def __init__(self, parent=None):
        self.started, self.cancelled, self.running, self.callback = [], 0, False, None
        type(self).instances.append(self)
        lookup = self

        class Signal:
            def connect(self, callback):
                lookup.callback = callback

        self.done = Signal()

    def start(self, serial, executable, url, source_address=""):
        self.started.append((serial, executable, url, source_address))
        self.running = True

    def cancel(self):
        self.cancelled += 1
        self.running = False

    def deliver(self, serial, info, error=""):
        self.running = False
        self.callback(serial, info, error)


@pytest.fixture
def fake_lookup(monkeypatch):
    FakeLookup.instances = []
    monkeypatch.setattr(dialogs, "VideoInfoLookup", FakeLookup)
    return FakeLookup


def make_dialog(plan=None):
    plan = plan or Mock(return_value=("yt-dlp", ""))
    dialog = dialogs.AddVideoDialog(lookup_plan=plan)
    return dialog, dialog.findChildren(QLineEdit)[0], plan


def download_button(dialog):
    return dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok)


INFO = VideoInfo("Big Buck Bunny", 635, tuple(
    VideoChoice(h, h * 16 // 9) for h in (2160, 1440, 1080, 360)))


def test_dialog_is_auto_and_needs_no_lookup(fake_lookup):
    dialog = dialogs.AddVideoDialog()
    field, = dialog.findChildren(QLineEdit)
    assert dialog.get_video_height() == 0 and dialog.quality.currentText() == dialog.AUTO_LABEL
    assert not dialog.quality.isEnabled() and not dialog.info_btn.isEnabled()
    field.setText(URL)
    assert not dialog.info_btn.isEnabled()  # no policy gate, so no lookup
    download_button(dialog).click()
    assert dialog.result() == dialogs.AddVideoDialog.Accepted and dialog.get_video_height() == 0
    assert not fake_lookup.instances[0].started


def test_enter_in_the_url_field_still_means_download(fake_lookup):
    dialog, field, plan = make_dialog()
    field.setText(URL)
    dialog.show()
    field.setFocus()
    QTest.keyClick(field, Qt.Key_Return)
    assert dialog.result() == dialogs.AddVideoDialog.Accepted
    plan.assert_not_called()
    assert not fake_lookup.instances[0].started


def test_lookup_populates_resolutions_and_selection_is_reported(fake_lookup):
    dialog, field, plan = make_dialog()
    assert not dialog.info_btn.isEnabled()
    field.setText("  " + URL + " ")
    assert dialog.info_btn.isEnabled()
    dialog.info_btn.click()
    plan.assert_called_once_with(URL)
    lookup = fake_lookup.instances[0]
    serial, exe, url, address = lookup.started[0]
    assert (exe, url, address) == ("yt-dlp", URL, "") and dialog.info_btn.text() == "Cancel lookup"
    lookup.deliver(serial, INFO)
    assert dialog.info_title.text() == "Big Buck Bunny" and dialog.info_meta.text() == "Duration 10:35"
    assert [dialog.quality.itemText(i) for i in range(dialog.quality.count())] == [
        dialog.AUTO_LABEL, "2160p (3840×2160)", "1440p (2560×1440)", "1080p (1920×1080)", "360p (640×360)"]
    assert dialog.quality.currentIndex() == 0 and dialog.get_video_height() == 0  # Auto stays the default
    dialog.quality.setCurrentIndex(dialog.quality.findText("1080p (1920×1080)"))
    assert dialog.get_video_height() == 1080 and dialog.quality.isEnabled()
    assert dialog.info_btn.text() == "Get video info"


def test_title_from_the_site_is_inert_text(fake_lookup):
    dialog, field, _ = make_dialog()
    field.setText(URL)
    dialog.info_btn.click()
    lookup = fake_lookup.instances[0]
    lookup.deliver(lookup.started[0][0], VideoInfo("<a href='https://evil'>click</a>", None, (VideoChoice(720),)))
    assert dialog.info_title.textFormat() == Qt.PlainText and dialog.status.textFormat() == Qt.PlainText
    assert dialog.info_title.text() == "<a href='https://evil'>click</a>"
    assert dialog.info_meta.text() == "Duration unavailable"


def test_changing_the_url_discards_choices_and_stale_results(fake_lookup):
    dialog, field, _ = make_dialog()
    field.setText(URL)
    dialog.info_btn.click()
    lookup = fake_lookup.instances[0]
    first = lookup.started[0][0]
    field.setText(URL + "2")  # while the lookup is in flight
    assert lookup.cancelled and not lookup.running
    lookup.deliver(first, INFO)  # a late answer for the old address
    assert dialog.quality.count() == 1 and dialog.info_title.isHidden() and dialog.get_video_height() == 0
    dialog.info_btn.click()
    second = lookup.started[1][0]
    assert second != first
    lookup.deliver(second, INFO)
    dialog.quality.setCurrentIndex(3)
    assert dialog.get_video_height() == 1080
    field.setText(URL + "3")  # a finished lookup no longer applies either
    assert dialog.get_video_height() == 0 and dialog.quality.count() == 1 and not dialog.quality.isEnabled()


def test_failed_lookup_leaves_auto_download_available(fake_lookup):
    dialog, field, _ = make_dialog()
    field.setText(URL)
    dialog.info_btn.click()
    lookup = fake_lookup.instances[0]
    lookup.deliver(lookup.started[0][0], None, "Could not get video info for this address.")
    assert dialog.status.text() == "Could not get video info for this address. You can still download with Auto."
    assert dialog.status.property("role") == "error" and dialog.info_btn.text() == "Get video info"
    download_button(dialog).click()
    assert dialog.result() == dialogs.AddVideoDialog.Accepted and dialog.get_video_height() == 0


def test_lookup_with_no_resolutions_says_so(fake_lookup):
    dialog, field, _ = make_dialog()
    field.setText(URL)
    dialog.info_btn.click()
    lookup = fake_lookup.instances[0]
    lookup.deliver(lookup.started[0][0], VideoInfo("Clip", None, ()))
    assert not dialog.quality.isEnabled() and "Auto will be used" in dialog.status.text()


def test_refused_lookup_never_starts_and_explains(fake_lookup):
    plan = Mock(side_effect=VideoInfoUnavailable("Network interface 'x' was not found."))
    dialog, field, _ = make_dialog(plan)
    field.setText(YOUTUBE)
    dialog.info_btn.click()
    assert not fake_lookup.instances[0].started
    assert dialog.status.text() == "Network interface 'x' was not found. You can still download with Auto."
    assert dialog.status.property("role") == "error"


def test_invalid_address_is_not_looked_up(fake_lookup):
    dialog, field, plan = make_dialog()
    field.setText("ftp://h/x")
    dialog.info_btn.click()
    plan.assert_not_called()
    assert dialog.status.text() == "Enter one HTTP or HTTPS URL."


def test_the_lookup_can_be_cancelled_by_the_user(fake_lookup):
    dialog, field, _ = make_dialog()
    field.setText(URL)
    dialog.info_btn.click()
    lookup = fake_lookup.instances[0]
    serial = lookup.started[0][0]
    dialog.info_btn.click()
    assert lookup.cancelled and dialog.status.text() == "Lookup cancelled."
    assert dialog.info_btn.text() == "Get video info"
    lookup.deliver(serial, INFO)
    assert dialog.quality.count() == 1


@pytest.mark.parametrize("how", ["reject", "accept"])
def test_closing_the_dialog_cancels_the_lookup(fake_lookup, how):
    dialog, field, _ = make_dialog()
    field.setText(URL)
    dialog.info_btn.click()
    lookup = fake_lookup.instances[0]
    before = lookup.cancelled
    getattr(dialog, how)()
    assert lookup.cancelled > before
    lookup.deliver(lookup.started[0][0], INFO)  # arrives after closing
    assert dialog.get_video_height() == 0


# --- main window ----------------------------------------------------------------


@pytest.mark.parametrize("height,extra", [(0, {}), (1080, {"video_height": 1080})])
def test_download_button_passes_only_a_real_choice(monkeypatch, height, extra):
    dialog = Mock(Accepted=1)
    dialog.return_value.exec.return_value = 1
    dialog.return_value.get_url.return_value = URL
    dialog.return_value.get_video_height.return_value = height
    dialog.return_value.get_video_container.return_value = ""
    dialog.return_value.get_audio_choice.return_value = ""
    monkeypatch.setattr(main_window, "AddVideoDialog", dialog, raising=False)
    window = Mock()
    window.queue.find_duplicate.return_value = None
    main_window.MainWindow._download_video(window)
    dialog.assert_called_once_with(window, lookup_plan=window.queue.video_lookup_plan)
    window.queue.add_url.assert_called_once_with(URL, source_type="video", intake="manual", **extra)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process tree")
def test_cancelled_lookup_takes_the_engines_child_process_too(lookup, monkeypatch, tmp_path):
    marker = tmp_path / "child-survived"
    child = f"import time; time.sleep(4); open({str(marker)!r}, 'w').write('x')"
    parent = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)"
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: _script(parent))
    lookup.start(1, "yt-dlp", URL)
    QTest.qWait(1500)  # the engine has started its helper
    lookup.cancel()
    QTest.qWait(5000)
    assert not marker.exists()


def test_stopping_the_engine_never_waits_and_outlives_the_lookup(monkeypatch):
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: _script("import time; time.sleep(30)"))
    lookup = video_info.VideoInfoLookup()
    lookup.start(1, "yt-dlp", URL)
    QTest.qWait(500)
    engine = lookup._proc
    started = time.monotonic()
    lookup.cancel()
    assert time.monotonic() - started < 1.0
    assert engine in video_info._REAPING  # cleanup is finishing on the event loop, not the caller
    lookup.deleteLater()  # a closing dialog destroys its lookup right away
    deadline = time.monotonic() + 15
    while video_info._REAPING and time.monotonic() < deadline:
        QTest.qWait(50)
    assert not video_info._REAPING


def test_descendants_are_listed_from_proc(tmp_path):
    for pid, name, parent in [(10, "yt-dlp", 1), (11, "deno (js) x", 10), (12, "node", 11), (13, "other", 1),
                              (14, "sib", 10)]:
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} 0 0 0")
    (tmp_path / "self").mkdir()
    (tmp_path / "99").mkdir()  # vanished before its stat was read
    assert video_info.process_descendants(10, str(tmp_path)) == [11, 14, 12]
    assert video_info.process_descendants(13, str(tmp_path)) == []
    assert video_info.process_descendants(10, str(tmp_path / "missing")) == []


def test_posix_stop_kills_helpers_before_the_engine(lookup, monkeypatch):
    monkeypatch.setattr(video_info, "ytdlp_info_command", lambda *a, **k: _script("import time; time.sleep(30)"))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(video_info, "process_descendants", lambda pid: [201, 202, 203])
    killed = []
    monkeypatch.setattr(video_info.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(video_info.signal, "SIGKILL", 9, raising=False)
    lookup.start(1, "yt-dlp", URL)
    QTest.qWait(500)
    lookup.cancel()
    assert killed == [203, 202, 201]  # deepest first
    deadline = time.monotonic() + 15
    while video_info._REAPING and time.monotonic() < deadline:
        QTest.qWait(50)
    assert not video_info._REAPING
