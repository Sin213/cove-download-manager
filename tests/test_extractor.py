import pytest

from cove.extractor import (
    FINAL_PATH_MARKER,
    is_extractor_url,
    is_youtube_url,
    parse_ytdlp_final_path,
    parse_ytdlp_progress,
    ytdlp_command,
)


def test_recognizes_supported_youtube_pages():
    assert is_youtube_url("https://www.youtube.com/watch?v=BMcJirSZACw")
    assert is_extractor_url("https://www.youtube.com/watch?v=BMcJirSZACw")
    assert is_extractor_url("https://youtu.be/BMcJirSZACw")
    assert is_extractor_url("https://www.youtube.com/shorts/BMcJirSZACw")
    assert not is_extractor_url("https://www.youtube.com/")
    assert not is_extractor_url("https://example.com/watch?v=BMcJirSZACw")


@pytest.mark.parametrize("url", [
    "https://commons.wikimedia.org/wiki/File:Earthworm_moving.webm",
    "http://COMMONS.WIKIMEDIA.ORG/wiki/File:Earthworm%20moving.webm",
    "https://commons.wikimedia.org/wiki/File:世界.webm",
    "https://archive.org/details/Popeye_forPresident",
    "https://www.archive.org/details/Popeye_forPresident/popeye.ogv?x=1#play",
    "https://WWW.ARCHIVE.ORG/details/A0._-valid/vid%C3%A9o.ogv",
])
def test_recognizes_allowlisted_media_pages(url):
    assert is_extractor_url(url)
    assert not is_youtube_url(url)


@pytest.mark.parametrize("url", [
    "https://commons.wikimedia.org/wiki/File:",
    "https://commons.wikimedia.org/wiki/Earthworm",
    "https://upload.wikimedia.org/wiki/File:Earthworm_moving.webm",
    "https://commons.wi\u212aimedia.org/wiki/File:Earthworm_moving.webm",
    "https://commons.wíkimedia.org/wiki/File:Earthworm_moving.webm",
    "https://commons.ｗikimedia.org/wiki/File:Earthworm_moving.webm",
    "https://commons.xn--wkimedia-c2a.org/wiki/File:Earthworm_moving.webm",
    "https://commons.wikimedia.org.evil.com/wiki/File:Earthworm_moving.webm",
    "https://commons.wikimedia.org:443/wiki/File:Earthworm_moving.webm",
    "https://commons.wikimedia.org./wiki/File:Earthworm_moving.webm",
    "https://commons.wikimedia.org/wiki/File:title%2fpart.webm",
    "https://commons.wikimedia.org/wiki/File:title%00.webm",
    "https://commons.wikimedia.org/wiki/File:title%7f.webm",
    "https://commons.wikimedia.org/wiki/File:ti\ttle.webm",
    "https://commons.wikimedia.org/wiki/File:%E4%B8%96%E7%95%8C%3A%2F%5C%3C%3E%22%7C%3F%2A%01%7Fdemo%2Ewebm",
    "https://archive.org/details/",
    "https://archive.org/details/item/file/extra",
    "https://www.archive.org/details/edition.2%3Afinal/video.ogv",
    "https://archive.org/download/item/file.mp4",
    "https://evilarchive.org/details/item",
    "https://ａｒｃｈｉｖｅ.org/details/item",
    "https://archive.org.evil.com/details/item",
    "https://archive.org:443/details/item",
    "https://www.archive.org./details/item",
    "https://archive.org@evil.com/details/item",
    "https://user:pass@archive.org/details/item",
    "https://@commons.wikimedia.org/wiki/File:Earthworm_moving.webm",
    "ftp://archive.org/details/item",
    "//archive.org/details/item",
])
def test_rejects_other_media_urls(url):
    assert not is_extractor_url(url)
    cmd = ytdlp_command(url, "movie.%(ext)s", executable="yt-dlp")
    assert "--use-extractors" not in cmd
    assert cmd[-1] == url


@pytest.mark.parametrize("item_id", [
    ".", "..", "%2e%2e", "item%2fother", "item%5cother", "item%3fquery",
    "item%23fragment", "%69tem", "_item",
])
def test_rejects_invalid_archive_ids(item_id):
    assert not is_extractor_url(f"https://archive.org/details/{item_id}")


@pytest.mark.parametrize("filename", [
    ".", "..", "%2e%2e", "part%2ffile.ogv", "part%5cfile.ogv", "part\\file.ogv",
    "file%0a.ogv", "file%C2%85.ogv",
])
def test_rejects_invalid_archive_file_segments(filename):
    assert not is_extractor_url(f"https://archive.org/details/item/{filename}")


@pytest.mark.parametrize(("url", "engine_url"), [
    ("https://COMMONS.WIKIMEDIA.ORG/wiki/File:Earthworm_moving.webm",
     "https://commons.wikimedia.org/wiki/File:Earthworm_moving.webm"),
    ("https://archive.org/details/Popeye_forPresident?x=1#play",
     "https://archive.org/details/Popeye_forPresident?x=1"),
])
def test_media_page_command_restricts_extractors_and_drops_cookies(url, engine_url):
    output = "/tmp/Title.%(ext)s"
    cmd = ytdlp_command(url, output, executable="yt-dlp", cookies="session=abc")
    youtube = ytdlp_command("https://youtu.be/id", output, executable="yt-dlp")
    assert "--playlist-items" not in youtube
    assert cmd == [
        "yt-dlp", "--ignore-config", "--no-plugin-dirs", "--use-extractors",
        "archive.org,wikimedia.org,end", "--playlist-items", "1", *youtube[1:-1], engine_url,
    ]
    assert "--add-header" not in cmd

    bound = {"executable": "yt-dlp", "source_address": "127.0.0.2"}
    bound_youtube = ytdlp_command("https://youtu.be/id", output, **bound)
    assert "--playlist-items" not in bound_youtube
    assert ytdlp_command(url, output, **bound) == [*bound_youtube[:-1], url]


def test_command_uses_mp4_output_template():
    command = ytdlp_command(
        "https://youtu.be/id", "/tmp/Title.%(ext)s", executable="yt-dlp"
    )
    assert command[0] == "yt-dlp"
    assert "--cookies-from-browser" not in command
    assert "--merge-output-format" in command
    assert "--no-overwrites" in command
    assert "--no-post-overwrites" in command
    assert f"after_move:{FINAL_PATH_MARKER}%(filepath)s" in command
    assert "/tmp/Title.%(ext)s" in command


def test_ytdlp_uses_bundled_ffmpeg_directory_without_changing_binding_options(tmp_path, monkeypatch):
    appdir = tmp_path / "Cove AppDir"
    bin_dir = appdir / "usr" / "bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setenv("APPDIR", str(appdir))
    url = "https://youtu.be/id"
    options = {"executable": "yt-dlp", "source_address": "127.0.0.2"}
    monkeypatch.setattr("shutil.which", lambda name: f"/host/bin/{name}")
    baseline = ytdlp_command(url, "movie.%(ext)s", **options)
    assert "--ffmpeg-location" not in baseline

    for name in ("ffmpeg", "ffprobe"):
        tool = bin_dir / name
        tool.touch()
        tool.chmod(0o755)
    command = ytdlp_command(url, "movie.%(ext)s", **options)
    option = command.index("--ffmpeg-location")
    assert command[option + 1] == str(bin_dir)
    assert option > command.index("--source-address")
    assert command[:option] + command[option + 2:] == baseline


def test_parses_machine_readable_final_path():
    assert parse_ytdlp_final_path(f"{FINAL_PATH_MARKER}/tmp/final.mp4") == "/tmp/final.mp4"
    assert parse_ytdlp_final_path("[download] 100% of 1.00MiB") is None


def test_command_forwards_browser_headers():
    command = ytdlp_command(
        "https://youtu.be/id",
        "/tmp/Title.%(ext)s",
        executable="yt-dlp",
        cookies="session=abc",
        referrer="https://example.com/page",
        user_agent="TestUA/1.0",
    )
    assert command[command.index("--referer") + 1] == "https://example.com/"
    assert command[command.index("--user-agent") + 1] == "TestUA/1.0"
    assert command[-1] == "https://youtu.be/id"


BIG_COOKIE = "SID=" + "dummy-cookie-data" * 400


def test_youtube_command_drops_browser_cookie_header():
    """Regression: a raw browser Cookie header made YouTube return HTTP 413."""
    url = "https://www.youtube.com/watch?v=SCD2tB1qILc"
    command = ytdlp_command(
        url,
        "/tmp/Title.%(ext)s",
        executable="yt-dlp",
        cookies=BIG_COOKIE,
        referrer=url,
        user_agent="dummy-firefox-user-agent",
    )
    assert not any("Cookie:" in arg for arg in command)
    assert not any("dummy-cookie-data" in arg for arg in command)
    assert command[command.index("--referer") + 1] == "https://www.youtube.com/"
    assert command[command.index("--user-agent") + 1] == "dummy-firefox-user-agent"
    assert command[command.index("-o") + 1] == "/tmp/Title.%(ext)s"
    assert command[command.index("-f") + 1] == "bv*[height<=1080]+ba/b[height<=1080]/b"
    assert "--merge-output-format" in command
    assert command[-1] == url


def test_all_supported_youtube_forms_drop_cookie_header():
    urls = [
        "https://www.youtube.com/watch?v=SCD2tB1qILc",
        "https://youtu.be/SCD2tB1qILc",
        "https://www.youtube.com/shorts/SCD2tB1qILc",
        "https://www.youtube.com/live/SCD2tB1qILc",
        "https://www.youtube.com/embed/SCD2tB1qILc",
        "https://m.youtube.com/watch?v=SCD2tB1qILc",
        "https://music.youtube.com/watch?v=SCD2tB1qILc",
    ]
    for url in urls:
        assert is_extractor_url(url), url
        command = ytdlp_command(
            url, "/tmp/Title.%(ext)s", executable="yt-dlp", cookies=BIG_COOKIE
        )
        assert "--add-header" not in command, url
        assert not any("dummy-cookie-data" in arg for arg in command), url


def test_building_command_does_not_mutate_the_cookie_value():
    cookies = BIG_COOKIE
    ytdlp_command(
        "https://www.youtube.com/watch?v=SCD2tB1qILc",
        "/tmp/Title.%(ext)s",
        executable="yt-dlp",
        cookies=cookies,
    )
    assert cookies == BIG_COOKIE


def test_non_youtube_extractor_url_keeps_cookie_header():
    url = "https://example.com/video/page"
    assert not is_extractor_url(url)
    command = ytdlp_command(
        url,
        "/tmp/Title.%(ext)s",
        executable="yt-dlp",
        cookies="session=abc",
    )
    assert command[command.index("--add-header") + 1] == "Cookie: session=abc"


def test_command_omits_header_flags_when_absent():
    command = ytdlp_command(
        "https://youtu.be/id", "/tmp/Title.%(ext)s", executable="yt-dlp"
    )
    assert "--add-header" not in command
    assert "--referer" not in command
    assert "--user-agent" not in command


def test_command_requests_byte_progress_and_postprocessing():
    cmd = ytdlp_command("https://youtu.be/id", "movie.%(ext)s", executable="yt-dlp")
    assert ("--print", "before_dl:__COVE_SIZE__:%(filesize,filesize_approx)j") in list(zip(cmd, cmd[1:]))
    templates = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--progress-template"]
    assert (
        "download:__COVE_PROGRESS__:%(progress.status)s\t%(progress.downloaded_bytes)s\t"
        "%(progress.total_bytes)s\t%(progress.total_bytes_estimate)s\t%(progress.speed)s\t"
        "%(progress.filename)j"
    ) in templates
    assert "postprocess:__COVE_POSTPROCESS__:%(progress.postprocessor)s %(progress.status)s" in templates


def test_parses_download_progress():
    result = parse_ytdlp_progress(
        '__COVE_PROGRESS__:downloading\t4456448\t10485760\tNA\t2097152.0\t"C:\\\\movie.f395.mp4"'
    )
    assert result.get("downloaded_bytes") == 4456448
    assert result["total_bytes"] == 10485760
    assert result["speed_bps"] == 2097152
    assert result["filename"] == r"C:\movie.f395.mp4"
    assert result["status"] == "downloading"


@pytest.mark.parametrize("record, expected", [
    ("MetadataParser started", {}),
    ("MoveFiles started", {}),
    ("FFmpegMerger started", {}),
    ("Merger started", {"status": "merging"}),
    ("Merger finished", {}),
])
def test_only_merger_start_reports_merging(record, expected):
    assert parse_ytdlp_progress("__COVE_POSTPROCESS__:" + record) == expected


def test_progress_keeps_exact_and_estimated_sizes_separate():
    line = '__COVE_PROGRESS__:downloading\t712\t{}\t199360\tNA\t"movie.f616.mp4"'
    estimated = parse_ytdlp_progress(line.format("NA"))
    exact = parse_ytdlp_progress(line.format("200000"))
    assert (estimated.get("total_bytes"), estimated.get("total_bytes_estimate")) == (0, 199360)
    assert exact["total_bytes"] == 200000


def test_reused_stream_only_infers_bytes_from_finished_exact_total():
    line = '__COVE_PROGRESS__:{}\tNA\t{}\t1500\tNA\t"movie.f395.mp4"'
    for status, total in [("downloading", "1000"), ("finished", "NA"), ("finished", "1e3"),
                          ("finished", "-1"), ("finished", "1000.0")]:
        assert not parse_ytdlp_progress(line.format(status, total))
    reused = parse_ytdlp_progress(line.format("finished", "1000"))
    assert reused.get("downloaded_bytes") == 1000
    assert reused["total_bytes"] == 1000


@pytest.mark.parametrize("line", [
    "[download]  42.5% of 10MiB at 2.00MiB/s ETA 00:03",
    "noise __COVE_PROGRESS__:downloading\t2\t3\tNA\t4\t\"movie.mp4\"",
    "__COVE_PROGRESS__:finished\t2",
    '__COVE_PROGRESS__:downloading\t-1\t3\tNA\t4\t"movie.mp4"',
    '__COVE_PROGRESS__:downloading\t2\t3\tNA\tinf\t"movie.mp4"',
    '__COVE_PROGRESS__:downloading\t2\t3\tNA\t4\t"' + "x" * 65536 + '"',
], ids=["human", "unanchored", "truncated", "negative", "infinite", "oversized"])
def test_ignores_invalid_download_progress(line):
    assert not parse_ytdlp_progress(line)


_S08C_FULL = "https://media.example.test/account/video?id=123&token=SECRET_S08C#play"
_S08C_ORIGIN = "https://media.example.test/"
_S08C_MARKERS = ("/account", "id=123", "SECRET_S08C", "#play", "user:pw", "X-Evil")
_S08C_EDGES = [
    ('ET-01', _S08C_FULL, 'https://media.example.test/'), ('ET-02', 'https://media.example.test/', 'https://media.example.test/'), ('ET-03', 'HTTPS://MEDIA.Example.TEST:8443/p', 'https://media.example.test:8443/'), ('ET-04', 'http://example.com:80/', 'http://example.com:80/'), ('ET-05', 'https://a.test:0443/', 'https://a.test:443/'), ('ET-06', 'https://a.test:65535/', 'https://a.test:65535/'), ('ET-07', 'https://a.test:0/', 'https://a.test:0/'), ('ET-08', 'https://[2001:db8::1]:9443/p?q=1', 'https://[2001:db8::1]:9443/'), ('ET-09', 'http://[::1]/', 'http://[::1]/'), ('ET-10', 'https://user:pw@[::1]:8080/x', 'https://[::1]:8080/'), ('ET-11', 'https://user:pw@example.com/p', 'https://example.com/'), ('ET-12', 'https://user%40x@host.test/p', 'https://host.test/'), ('ET-13', 'https://example.com%2F@evil.example/', 'https://evil.example/'),
    ('ET-14', 'https://a.test?x=1', 'https://a.test/'), ('ET-15', 'https://a.test#frag', 'https://a.test/'), ('ET-16', 'https://example.com/%0d%0aX: y', 'https://example.com/'), ('ET-17', 'https://a.test/p\\q', 'https://a.test/'), ('ET-18', 'https://a.test/p q', 'https://a.test/'), ('ET-19', 'https://a.test/\xfc', 'https://a.test/'), ('ET-20', 'https://a.test/p\x85', 'https://a.test/'), ('ET-21', 'https://a.test/p\u2028', 'https://a.test/'), ('ET-22', 'https://example.com/p\xa0', 'https://example.com/'), ('ET-23', "https://example.com/" + "p" * 100000, 'https://example.com/'), ('ET-24', 'https://xn--bcher-kva.example/p', 'https://xn--bcher-kva.example/'), ('ET-25', 'http://0x7f.1/', 'http://0x7f.1/'), ('ET-26', 'http://127.1/', 'http://127.1/'),
    ('ET-27', 'https://under_score.test/', 'https://under_score.test/'), ('ET-28', "https://" + "a" * 63 + ".test/", 'https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.test/'), ('ET-29', 'https://K.example/p', 'https://k.example/'), ('ET-30', 'HTTP://A.TEST', 'http://a.test/'), ('ET-31', 'hTtPs://a.test/', 'https://a.test/'), ('ET-32', ' https://example.com/p', "https://example.com/"), ('ET-33', 'https://example.com/p ', "https://example.com/"), ('ET-40', 'https://example.com\\@evil.example/', ''), ('ET-41', 'https://a.test\\p', ''), ('ET-42', 'https:// example.com/', ''), ('ET-43', '\xa0https://example.com/p', ''), ('ET-44', '   ', ''), ('ET-45', 'https://exa%2Fmple.test/', ''),
    ('ET-46', 'https://exa%23mple.test/', ''), ('ET-47', 'https://exa%3Ample.test/', ''), ('ET-48', 'https://example.com%40evil.test/', ''), ('ET-49', 'https://a.test%2F.evil/', ''), ('ET-50', 'https://a.test:65536/', ''), ('ET-51', 'https://a.test:-1/', ''), ('ET-52', 'https://a.test:+80/', ''), ('ET-53', 'https://a.test: 80/', ''), ('ET-54', 'https://a.test:\uff18\uff10/', ''), ('ET-55', 'https://a.test:80:80/', ''), ('ET-56', 'https://a.test:/p', ''), ('ET-57', 'http://[fe80::1%25eth0]/', ''), ('ET-58', 'https://[::1/', ''),
    ('ET-59', 'https://[::1]x/', ''), ('ET-60', 'https:///p', ''), ('ET-61', 'https://:443/', ''), ('ET-62', 'https://', ''), ('ET-63', 'http:', ''), ('ET-64', '//media.example.test/p', ''), ('ET-65', 'media.example.test/p', ''), ('ET-66', 'javascript:alert(1)', ''), ('ET-67', 'data:text/html,x', ''), ('ET-68', 'file:///etc/passwd', ''), ('ET-69', 'ftp://example.com/', ''), ('ET-70', 'https://b\xfccher.example/p', ''), ('ET-71', 'https://ex\u0430mple.com/', ''),
    ('ET-72', 'https://\uff45xample.com/', ''), ('ET-73', 'https://\u212a.example/p', ''), ('ET-74', 'https://\u212a@a.test/p', ''), ('ET-75', 'https://Ke\u212avin.example/p', ''), ('ET-76', 'https://-bad.test/', ''), ('ET-77', 'https://a..test/', ''), ('ET-78', 'https://a.test./', ''), ('ET-79', "https://" + "a" * 64 + ".test/", ''), ('ET-80', 'https://a.test/p\x00', ''), ('ET-81', 'https://a.test/p\x7f', ''), ('ET-82', 'https://a.test/p\x1f', ''), ('ET-83', '\thttps://a.test/p', ''), ('ET-84', 'https://a.test/p\n', ''),
    ('ET-85', 'https://a.test/p\r\nX-Evil: 1', ''), ('ET-86', 'https://exa\r\nmple.test/p', ''), ('ET-87', 'https://good.test/p\rX', ''), ('ET-88', 'https://good.test\r/p', ''), ('ET-89', '', ''), ('ET-90', None, ''), ('ET-91', 5, ''), ('ET-92', b'https://a.test/', ''), ('ET-93', ['https://a.test/'], ''),
]


def test_s08c_E3_executed_count(request):
    assert len(_S08C_EDGES) == len({r[0] for r in _S08C_EDGES}) == 87
    if request.config.getoption("keyword") or request.config.getoption("markexpr"): pytest.skip("Matrix collection requires an unfiltered session")
    items = [i for i in request.session.items if getattr(i, "originalname", None) == "test_s08c_A1_B1_B5_E3"]
    assert len(items) == 174
    assert {(i.callspec.params["edge_id"], i.callspec.params["source_address"]) for i in items} == {(r[0], addr) for r in _S08C_EDGES for addr in (None, "192.0.2.17")}


@pytest.mark.parametrize("source_address", [None, "192.0.2.17"], ids=["unbound", "bound"])
@pytest.mark.parametrize("edge_id,raw,expected", _S08C_EDGES, ids=[r[0] for r in _S08C_EDGES])
def test_s08c_A1_B1_B5_E3(edge_id, raw, expected, source_address):
    command = ytdlp_command("https://youtu.be/id", "/tmp/movie.%(ext)s",
                            executable="yt-dlp", referrer=raw, source_address=source_address)
    actual = command[command.index("--referer") + 1] if "--referer" in command else ""
    if edge_id in ("ET-32", "ET-33"):
        assert actual in {"", expected}
    else:
        assert actual == expected
    assert command.count("--referer") == int(bool(actual))


@pytest.mark.parametrize("raw", [_S08C_FULL, _S08C_ORIGIN], ids=["full", "origin"])
def test_s08c_A2_argument_markers(raw):
    command = ytdlp_command("https://youtu.be/id", "/tmp/movie.%(ext)s", referrer=raw)
    assert not any(marker in arg for arg in command for marker in _S08C_MARKERS)


@pytest.mark.parametrize("control", [*range(32), 127, 160])
def test_s08c_K1_controls(control):
    raw = ("\xa0https://good.test/p" if control == 160
           else "https://good.test/p" + chr(control) + "X-Evil: 1")
    command = ytdlp_command("https://youtu.be/id", "/tmp/movie.%(ext)s", referrer=raw)
    assert "--referer" not in command
    assert not any(c in arg for arg in command for c in ("\r", "\n", "X-Evil"))


@pytest.mark.parametrize("edge_id,raw,expected", _S08C_EDGES, ids=[r[0] for r in _S08C_EDGES])
def test_s08c_B7_idempotence(edge_id, raw, expected):
    from cove.hls import referrer_origin
    assert referrer_origin(referrer_origin(raw)) == referrer_origin(raw)


def test_s08c_C2_shared_helper():
    from cove import extractor, hls, queue
    assert extractor.referrer_origin is hls.referrer_origin
    assert queue.referrer_origin is hls.referrer_origin
