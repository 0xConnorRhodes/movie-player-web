import json

import pytest

from movie_player_web import library
from conftest import build_library, ffmpeg_stub


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = tmp_path / "lib"
    build_library(root)
    real_root = library.LIBRARY_DIR
    library.set_root(root)
    monkeypatch.setattr(library, "STATE_DIR", tmp_path / "state")
    yield root
    library.set_root(real_root)


def test_android_media_support_rules():
    assert library.VIDEO_EXTS == {"mp4", "mkv", "webm", "avi", "mov", "flv", "ts",
                                  "m4v", "3gp", "mpeg", "mpg", "ogv"}
    assert library.is_video("a.MP4") and library.is_video("b.mkv")
    assert not library.is_video("c.mp3") and not library.is_video("d.") and not library.is_video("noext")
    assert library.is_playable("a.mp4") and library.is_playable("b.WEBM")
    assert not library.is_playable("c.mkv")


def test_scan_mirrors_android_folder_order(lib):
    cat = library.scan()
    # Folders by name.lowercase(); the root's own files hang off a nameless
    # folder listed last. Every folder entry carries the same shape, so
    # the frontend can iterate subfolders without a special case (the
    # missing key broke the home page on the first loose root file).
    assert [f["name"] for f in cat["folders"]] == ["Other", "Show", ""]
    # ...and its count is its own files, not the whole tree's.
    assert cat["folders"][2]["subfolders"] == [] and cat["folders"][2]["count"] == 1
    show = cat["folders"][1]
    assert [s["name"] for s in show["subfolders"]] == ["Clips"]
    # Files by name.lowercase(): a plain string sort, so EP10 sits between
    # EP1 and EP2 exactly as the Android Folders tab shows it.
    assert show["files"] == [
        "Show/clip.webm", "Show/EP1.mp4", "Show/EP10.mp4", "Show/EP2.mp4",
        "Show/EP3.mp4", "Show/EP4.mp4", "Show/Movie.mkv",
    ]
    assert show["count"] == 8
    # Hidden names and non-media are invisible; root entries come in
    # listed order, so the loose root file precedes the folders.
    rels = [m["relpath"] for m in cat["movies"]]
    assert ".hidden/.secret.mp4" not in rels and "Show/.part.mp4" not in rels
    assert "Show/notes.txt" not in rels and "Show/cover.jpg" not in rels
    assert rels[0] == "Loose.mp4" and rels[1] == "Other/show.MP4"
    assert cat["folders"][2]["files"] == ["Loose.mp4"]
    assert cat["probing"] == len(rels) == 10


def test_scan_marks_playable_and_shape(lib):
    by = {m["relpath"]: m for m in library.scan()["movies"]}
    assert by["Show/EP1.mp4"]["playable"] is True
    assert by["Other/show.MP4"]["ext"] == "mp4" and by["Other/show.MP4"]["playable"] is True
    assert by["Show/Movie.mkv"]["playable"] is False
    assert by["Show/Movie.mkv"]["file"] == "Movie.mkv" and by["Show/Movie.mkv"]["folder"] == "Show"
    assert by["Loose.mp4"]["folder"] == ""
    assert by["Show/EP1.mp4"]["durationMs"] is None and by["Show/EP1.mp4"]["probed"] is False
    assert by["Show/EP1.mp4"]["size"] == 3


def test_scan_uses_the_duration_cache_only_when_size_and_mtime_match(lib):
    target = lib / "Show" / "EP1.mp4"
    st = target.stat()
    (lib / ".web-durations.json").write_text(json.dumps({
        "Show/EP1.mp4": {"size": st.st_size, "mtime": st.st_mtime, "dur": 1429.061, "v": "av1"},
        "Show/EP2.mp4": {"size": 1, "mtime": 1, "dur": 99.0, "v": "h264"},
    }))
    library.set_root(lib)  # drop the in-memory cache
    cat = library.scan()
    by = {m["relpath"]: m for m in cat["movies"]}
    assert by["Show/EP1.mp4"]["durationMs"] == 1429061 and by["Show/EP1.mp4"]["video"] == "av1"
    assert by["Show/EP2.mp4"]["durationMs"] is None   # stale entry ignored
    assert cat["probing"] == 9


def test_parse_probe(lib):
    info = {"format": {"duration": "12.5"},
            "streams": [{"codec_type": "audio", "codec_name": "aac"},
                        {"codec_type": "video", "codec_name": "h264"}]}
    assert library.parse_probe(info) == (12.5, "h264", "aac")
    raw = {"format": {}, "streams": [{"codec_type": "video", "codec_name": "vp9", "duration": "7.0"}]}
    assert library.parse_probe(raw) == (7.0, "vp9", None)
    assert library.parse_probe({"format": {"duration": "x"}, "streams": []}) == (None, None, None)
    assert library.parse_probe({"format": {"duration": "0"}, "streams": []}) == (None, None, None)


def test_record_probe_writes_the_cache_file_and_forget_drops_it(lib):
    cache = library._load_cache()
    library._record_probe(cache, "Show/EP1.mp4", 3, 1.0, 60.0, "h264")
    on_disk = json.loads((lib / ".web-durations.json").read_text())
    assert on_disk["Show/EP1.mp4"] == {"size": 3, "mtime": 1.0, "dur": 60.0, "v": "h264"}
    library.forget("Show/EP1.mp4")
    assert "Show/EP1.mp4" not in json.loads((lib / ".web-durations.json").read_text())


def test_ffprobe_stub_round_trip(lib, tmp_path, monkeypatch):
    stub = tmp_path / "ffprobe-stub"
    stub.write_text('#!/bin/sh\nprintf \'{"format": {"duration": "10.02"}, "streams": [{"codec_type": "video", "codec_name": "h264"}]}\'\n')
    stub.chmod(0o755)
    monkeypatch.setattr(library, "FFPROBE", str(stub))
    assert library.ffprobe_info(lib / "Show" / "EP1.mp4") == (10.02, "h264", None)
    monkeypatch.setattr(library, "FFPROBE", None)
    assert library.ffprobe_info(lib / "Show" / "EP1.mp4") == (None, None, None)


def test_movie_for_path(lib):
    movie = library.movie_for_path(lib / "Show" / "EP1.mp4")
    assert movie["relpath"] == "Show/EP1.mp4" and movie["size"] == 3


def test_thumb_is_cached_under_the_state_dir_and_keyed_by_stat(lib, tmp_path, monkeypatch):
    monkeypatch.setattr(library, "FFMPEG", ffmpeg_stub(tmp_path))
    movie = library.movie_for_path(lib / "Show" / "EP1.mp4")
    assert library.thumb_file(movie) is None
    out = library.ensure_thumb(movie)
    assert out == library.thumb_dir() / (library.thumb_key("Show/EP1.mp4", 3, movie["mtime"]) + ".jpg")
    assert out.read_bytes() == b"\xff\xd8thumb"
    assert library.thumb_file(movie) == out
    # A replaced file (new size/mtime) is a new key: generated afresh.
    (lib / "Show" / "EP1.mp4").write_bytes(b"EP1-longer")
    assert library.thumb_file(movie) == out  # old thumbnail still cached
    assert library.thumb_file(library.movie_for_path(lib / "Show" / "EP1.mp4")) is None


def test_thumb_failure_leaves_a_marker_so_nobody_retries_forever(lib, tmp_path, monkeypatch):
    monkeypatch.setattr(library, "FFMPEG", ffmpeg_stub(tmp_path, ok=False))
    movie = library.movie_for_path(lib / "Show" / "Movie.mkv")
    assert library.ensure_thumb(movie) is None
    key = library.thumb_key("Show/Movie.mkv", 3, movie["mtime"])
    marker = library.thumb_dir() / (key + ".none")
    assert marker.is_file()
    assert library.ensure_thumb(movie) is None  # fresh marker short-circuits, no ffmpeg run
    assert library.thumb_state(movie) == "failed"
    # A marker only lasts a day: after that the file is tried again.
    import os, time
    os.utime(marker, (time.time() - library.THUMB_MARKER_TTL - 60,) * 2)
    assert library.thumb_state(movie) == "missing"
    assert library.ensure_thumb(movie, wait=False) is None  # ran ffmpeg again (still failing): still no thumb
    assert (time.time() - marker.stat().st_mtime) < 60  # and the marker was re-stamped


def test_a_fresh_failure_marker_is_not_requeued(lib, tmp_path, monkeypatch):
    # While the marker is fresh the file is not even queued: no ffmpeg
    # runs on every page load for a file that cannot be thumbnailed.
    monkeypatch.setattr(library, "FFMPEG", ffmpeg_stub(tmp_path, ok=False))
    cat = library.scan()
    movie = next(m for m in cat["movies"] if m["relpath"] == "Show/Movie.mkv")
    assert library.ensure_thumb(library.movie_for_path(lib / "Show" / "Movie.mkv")) is None
    assert library.thumb_state(movie) == "failed"
    library._queue.clear(); library._queued.clear()
    library.enqueue(cat)
    queued = {(k, r) for _p, _s, k, r in library._queue}
    assert ("thumb", "Show/Movie.mkv") not in queued
    assert ("thumb", "Show/EP1.mp4") in queued  # the missing ones still are
    library._queue.clear(); library._queued.clear()


def seek_stub(tmp_path, fails_above, log):
    """ffmpeg stand-in that logs every -ss value and fails for seeks at
    or above `fails_above` (a seek past the end of the file)."""
    stub = tmp_path / "ffmpeg-seek-stub"
    limit = str(fails_above)
    script = [
        "#!/bin/sh",
        'prev=""; for a in "$@"; do if [ "$prev" = "-ss" ]; then echo "$a" >> "' + str(log) + '"; fi; prev="$a"; done',
        'ss=$(tail -n 1 "' + str(log) + '")',
        'if echo "$ss" | awk -v limit=' + limit + " '{ exit !($1 >= limit) }'; then exit 1; fi",
        'for last; do :; done',
        'printf "\\377\\330thumb" > "$last"',
    ]
    stub.write_text("\n".join(script) + "\n")
    stub.chmod(0o755)
    return str(stub)


def test_thumb_falls_back_to_shorter_seeks_when_the_duration_is_unknown(lib, tmp_path, monkeypatch):
    # Unprobed short file: the old 60 s guess sought past the end and
    # the file was marked unthumbnailable for good.
    log = tmp_path / "seeks.log"
    monkeypatch.setattr(library, "FFMPEG", seek_stub(tmp_path, 5, log))
    movie = library.movie_for_path(lib / "Show" / "EP1.mp4")
    assert movie["durationMs"] is None
    assert library.ensure_thumb(movie) is not None
    assert library.thumb_state(movie) == "cached"
    assert log.read_text().split() == ["10.00", "1.00"]  # 10 s failed, 1 s worked, no marker
    assert not list(library.thumb_dir().glob("*.none"))


def test_thumb_prefers_ten_percent_when_the_duration_is_known(lib, tmp_path, monkeypatch):
    log = tmp_path / "seeks.log"
    monkeypatch.setattr(library, "FFMPEG", seek_stub(tmp_path, 999, log))
    movie = dict(library.movie_for_path(lib / "Show" / "EP1.mp4"), durationMs=20_000)
    assert library._thumb_seeks(movie) == [2.0, 10.0, 1.0, 0.0]
    assert library.ensure_thumb(movie) is not None
    assert log.read_text().split() == ["2.00"]


def test_thumb_request_path_never_waits_for_a_slot(lib, tmp_path, monkeypatch):
    monkeypatch.setattr(library, "FFMPEG", ffmpeg_stub(tmp_path))
    movie = library.movie_for_path(lib / "Show" / "EP1.mp4")
    assert library._ffmpeg_slots.acquire(blocking=False)
    assert library._ffmpeg_slots.acquire(blocking=False)
    assert library.ensure_thumb(movie, wait=False) is None
    library._ffmpeg_slots.release()
    library._ffmpeg_slots.release()
    assert library.ensure_thumb(movie, wait=False) is not None


def test_worker_queue_order_and_pending(lib, monkeypatch):
    cat = library.scan()
    # Every file gets a probe job and a thumbnail job; idempotent.
    assert library.enqueue(cat) == 20
    assert library.enqueue(cat) == 20
    rels = {m["relpath"] for m in cat["movies"]}
    first = [library._next_job() for _ in range(10)]
    # All durations first (fast, and the page shows them), then thumbnails.
    assert {kind for kind, _ in first} == {"probe"}
    assert {rel for _, rel in first} == rels
    assert library.pending() == 20  # queued + in flight
    for kind, rel in first:
        library._job_done(kind, rel)
    assert library.pending() == 10
    # Playable files' thumbnails sort ahead of the rest.
    kind, rel = library._next_job()
    assert kind == "thumb" and rel in {m["relpath"] for m in cat["movies"] if m["playable"]}
    library._job_done(kind, rel)
    library._queue.clear()
    library._queued.clear()


def test_run_job_probes_then_thumbs(lib, tmp_path, monkeypatch):
    probe = tmp_path / "ffprobe-stub"
    probe.write_text('#!/bin/sh\nprintf \'{"format": {"duration": "60"}, "streams": [{"codec_type": "video", "codec_name": "h264"}]}\'\n')
    probe.chmod(0o755)
    monkeypatch.setattr(library, "FFPROBE", str(probe))
    monkeypatch.setattr(library, "FFMPEG", ffmpeg_stub(tmp_path))
    library._run_job("probe", "Show/EP1.mp4")
    cat = library.scan()
    by = {m["relpath"]: m for m in cat["movies"]}
    assert by["Show/EP1.mp4"]["durationMs"] == 60000 and by["Show/EP1.mp4"]["probed"]
    assert library.thumb_file(by["Show/EP1.mp4"]) is None  # thumbnails are their own pass
    library._run_job("thumb", "Show/EP1.mp4")
    assert library.thumb_file(by["Show/EP1.mp4"]) is not None
    library._run_job("thumb", "Show/notes.txt")  # not media: ignored, no crash
    library._queue.clear()
    library._queued.clear()
    # A file that has its thumbnail is never queued again: the queue
    # empties and stays empty instead of churning on every state call.
    cat = library.scan()
    assert ("thumb", "Show/EP1.mp4") not in {(k, r) for k, r in library._queue}
    library.enqueue(cat)
    queued = {(k, r) for _p, _s, k, r in library._queue}
    assert ("thumb", "Show/EP1.mp4") not in queued
    assert sum(1 for k, _r in queued if k == "thumb") == 9  # the other nine are still missing
    library._queue.clear()
    library._queued.clear()


def test_ensure_worker_starts_one_daemon(lib, monkeypatch):
    import threading
    import time

    started = []
    release = threading.Event()

    def fake_worker():
        started.append(threading.current_thread().name)
        release.wait(5)

    monkeypatch.setattr(library, "_worker", fake_worker)
    cat = library.scan()
    library.ensure_worker(cat)
    for _ in range(100):
        if started:
            break
        time.sleep(0.02)
    library.ensure_worker(cat)  # the first is still alive: no second one
    assert started == ["movies-web-library"]
    release.set()
    library._worker_thread.join(5)
