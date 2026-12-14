import json

import flask
import pytest

import movie_player_web.blueprint as app_module
from conftest import FakeDB, build_library, ffmpeg_stub, rp


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "lib"
    build_library(root)
    return root


@pytest.fixture
def client(store, tmp_path, monkeypatch, lib):
    """The blueprint mounted the way the host mounts it (register(),
    the real mount contract), against a fake DB and a disposable
    library root."""
    real_root = app_module.library_mod.LIBRARY_DIR
    app_module.library_mod.set_root(lib)
    monkeypatch.setattr(app_module.library_mod, "STATE_DIR", tmp_path / "state")
    # Unit tests never start the warm-up thread.
    monkeypatch.setattr(app_module.library_mod, "ensure_worker", lambda catalog: None)
    fake = FakeDB(store)
    monkeypatch.setattr(app_module, "_db", lambda: fake)
    app = flask.Flask(__name__)
    app.config["TESTING"] = True
    app_module.register(app, "")
    with app.test_client() as c:
        yield c
    app_module.library_mod.set_root(real_root)


# --- page and state ----------------------------------------------------------


def test_index(client):
    r = client.get("/")
    assert r.status_code == 200 and b"Movies" in r.data and b"static/movies.js" in r.data


def test_page_template_is_not_shadowable_by_siblings(tmp_path):
    """The shared-host lesson (2026-12-14): Flask resolves a template
    name against every mounted blueprint's folder in registration
    order, so a first-registered sibling shipping its own index.html
    shadowed this package's page on the real host. The page template
    is named movies.html so no sibling can carry it; this test keeps
    the rule pinned with a decoy blueprint mounted first, exactly the
    shape the web-tools host has."""
    import flask

    decoy_dir = tmp_path / "decoy"
    (decoy_dir / "templates").mkdir(parents=True)
    (decoy_dir / "templates" / "index.html").write_text("<html>decoy</html>")
    decoy = flask.Blueprint(
        "decoy", __name__, template_folder=str(decoy_dir / "templates")
    )
    app = flask.Flask(__name__)
    app.register_blueprint(decoy)  # first, like agent_inbox_web on the host
    app_module.register(app, "/movies")
    with app.test_client() as c:
        html = c.get("/movies/").get_data(as_text=True)
    assert "static/movies.js" in html
    assert "decoy" not in html


def test_responses_are_no_cache(client):
    r = client.get("/api/state")
    assert r.headers["Cache-Control"] == "no-cache"


def test_state(client, store):
    data = client.get("/api/state").get_json()
    assert data["device"] == "movies-web"
    assert [f["name"] for f in data["folders"]] == ["Other", "Show", ""]
    assert len(data["movies"]) == 10 and data["probing"] == 10 and data["pending"] == 0
    # Only docs whose file still exists, newest doc per relpath.
    assert set(data["history"]) == {"Show/EP1.mp4", "Show/EP2.mp4", "Show/EP3.mp4", "Show/EP4.mp4"}
    assert data["history"]["Show/EP3.mp4"]["positionMs"] == 5000
    assert data["history"]["Show/EP2.mp4"]["finished"] is True
    assert data["historyError"] is None
    assert "_id" not in json.dumps(data["history"])


def test_state_survives_a_couch_outage(store, tmp_path, monkeypatch, lib):
    app_module.library_mod.set_root(lib)
    monkeypatch.setattr(app_module.library_mod, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(app_module.library_mod, "ensure_worker", lambda catalog: None)

    def boom():
        raise RuntimeError("couch down")

    monkeypatch.setattr(app_module, "_db", boom)
    app = flask.Flask(__name__)
    app.config["TESTING"] = True
    app_module.register(app, "")
    data = app.test_client().get("/api/state").get_json()
    assert len(data["movies"]) == 10 and data["history"] == {}
    assert "couch down" in data["historyError"]


def test_history_fresh_pull_for_one_video(client):
    data = client.get("/api/history", query_string={"path": "Show/EP3.mp4"}).get_json()
    assert data["history"]["positionMs"] == 5000
    assert client.get("/api/history", query_string={"path": "Show/EP9.mp4"}).status_code == 404
    assert client.get("/api/history", query_string={"path": "Show/notes.txt"}).status_code == 404


# --- progress -----------------------------------------------------------------


def test_progress_validation(client, store):
    assert client.post("/api/progress", json={}).status_code == 400
    assert client.post("/api/progress", json={"relpath": "Show/EP1.mp4", "positionMs": "x"}).status_code == 400
    assert client.post("/api/progress", json={"relpath": "Show/EP1.mp4", "positionMs": -1}).status_code == 400
    assert client.post("/api/progress", json={"relpath": "Show/EP1.mp4", "positionMs": 5, "kind": "sync"}).status_code == 400
    assert client.post("/api/progress", json={"relpath": "../etc/passwd", "positionMs": 5}).status_code == 404
    assert client.post("/api/progress", json={"relpath": "Show/Nope.mp4", "positionMs": 5}).status_code == 404
    # The web never plays a mkv, so it never writes progress for one.
    assert client.post("/api/progress", json={"relpath": "Show/Movie.mkv", "positionMs": 5}).status_code == 404
    assert not store[rp("Show/EP1.mp4")]["_rev"].startswith("4-")


def test_progress_write_like_the_phone(client, store):
    before = store[rp("Show/EP1.mp4")]
    r = client.post("/api/progress", json={"relpath": "Show/EP1.mp4", "positionMs": 61000,
                                           "speed": 2, "durationMs": 1400000, "finished": False})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    doc = store[rp("Show/EP1.mp4")]
    assert doc["_id"] == before["_id"] and doc["device"] == "movies-web"
    assert doc["positionMs"] == 61000 and doc["speed"] == 2 and doc["finished"] is False
    assert doc["snapshots"] == before["snapshots"]


def test_progress_with_kind_appends_a_snapshot(client, store):
    r = client.post("/api/progress", json={"relpath": "Show/EP1.mp4", "positionMs": 123000,
                                           "speed": 1, "durationMs": 1400000, "kind": "pause"})
    assert r.status_code == 200 and r.get_json()["snapshot"] is True
    snaps = store[rp("Show/EP1.mp4")]["snapshots"]
    assert snaps[0]["kind"] == "pause" and snaps[0]["positionMs"] == 123000
    assert snaps[0]["device"] == "movies-web"
    assert len(snaps) == 4


def test_progress_gives_up_after_the_409_retry(client, store, monkeypatch):
    client.application.view_functions  # touch
    fake = FakeDB(store)
    fake.session.fail_next = 5
    monkeypatch.setattr(app_module, "_db", lambda: fake)
    r = client.post("/api/progress", json={"relpath": "Show/EP1.mp4", "positionMs": 1})
    assert r.status_code == 503


def test_progress_finished_is_written_true_and_false(client, store):
    client.post("/api/progress", json={"relpath": "Show/EP1.mp4", "positionMs": 1400000,
                                       "durationMs": 1400000, "finished": True, "kind": "stop"})
    assert store[rp("Show/EP1.mp4")]["finished"] is True
    client.post("/api/progress", json={"relpath": "Show/EP1.mp4", "positionMs": 5000, "finished": False})
    assert store[rp("Show/EP1.mp4")]["finished"] is False


# --- video and thumbnails -----------------------------------------------------


def test_video_full_and_range(client):
    r = client.get("/api/video", query_string={"path": "Show/EP1.mp4"})
    assert r.status_code == 200 and r.data == b"EP1" and r.headers["Content-Type"].startswith("video/mp4")
    r = client.get("/api/video", query_string={"path": "Other/show.MP4"}, headers={"Range": "bytes=1-3"})
    assert r.status_code == 206 and r.data == b"PPE"
    assert r.headers["Content-Range"] == "bytes 1-3/5"


def test_video_guard(client):
    assert client.get("/api/video", query_string={"path": "../secrets.mp4"}).status_code == 404
    assert client.get("/api/video", query_string={"path": "/etc/passwd"}).status_code == 404
    assert client.get("/api/video", query_string={"path": "Show/../Loose.mp4"}).status_code == 404
    assert client.get("/api/video", query_string={"path": "Show\\EP1.mp4"}).status_code == 404
    assert client.get("/api/video", query_string={"path": "Show/notes.txt"}).status_code == 404
    assert client.get("/api/video", query_string={"path": "Show"}).status_code == 404
    # Listed, marked not playable, never streamed.
    assert client.get("/api/video", query_string={"path": "Show/Movie.mkv"}).status_code == 404


def test_thumb_generated_on_demand_and_cached(client, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.library_mod, "FFMPEG", ffmpeg_stub(tmp_path))
    assert client.get("/api/thumb", query_string={"path": "Show/notes.txt"}).status_code == 404
    assert client.get("/api/thumb", query_string={"path": "Show/Nope.mp4"}).status_code == 404
    r = client.get("/api/thumb", query_string={"path": "Show/EP1.mp4"})
    assert r.status_code == 200 and r.data == b"\xff\xd8thumb"
    assert r.headers["Content-Type"].startswith("image/jpeg")
    thumbs = list((tmp_path / "state" / "thumbs").glob("*.jpg"))
    assert len(thumbs) == 1
    # Second hit serves the same cached file.
    assert client.get("/api/thumb", query_string={"path": "Show/EP1.mp4"}).data == b"\xff\xd8thumb"
    assert len(list((tmp_path / "state" / "thumbs").glob("*.jpg"))) == 1


def test_thumb_busy_or_broken_answers_404_with_retry_after(client, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.library_mod, "FFMPEG", ffmpeg_stub(tmp_path, ok=False))
    r = client.get("/api/thumb", query_string={"path": "Show/Movie.mkv"})
    assert r.status_code == 404 and r.headers["Retry-After"] == "5"


# --- rename -------------------------------------------------------------------


def test_rename_keeps_the_folder_and_extension(client, lib):
    r = client.post("/api/rename", json={"relpath": "Show/EP1.mp4", "name": "Pilot.mp4"})
    assert r.status_code == 200
    assert r.get_json() == {"ok": True, "relpath": "Show/Pilot.mp4", "name": "Pilot.mp4"}
    assert (lib / "Show" / "Pilot.mp4").read_bytes() == b"EP1"
    assert not (lib / "Show" / "EP1.mp4").exists()
    data = client.get("/api/state").get_json()
    assert "Show/Pilot.mp4" in {m["relpath"] for m in data["movies"]}
    assert "Show/EP1.mp4" not in {m["relpath"] for m in data["movies"]}


def test_rename_refusals(client, lib):
    def refused(name, code):
        r = client.post("/api/rename", json={"relpath": "Show/EP1.mp4", "name": name})
        assert r.status_code == code, (name, r.get_json())

    refused("", 400)
    refused("   ", 400)
    refused("a/b.mp4", 400)
    refused("a\\b.mp4", 400)
    refused(".hidden.mp4", 400)
    refused("..mp4", 400)             # any leading dot would hide the file
    refused("other.mkv", 400)        # the extension is a fixed suffix
    refused("EP2.mp4", 409)           # taken
    refused("notes.txt", 400)
    assert client.post("/api/rename", json={"relpath": "Show/Nope.mp4", "name": "x.mp4"}).status_code == 404
    assert client.post("/api/rename", json={"relpath": "Show", "name": "x.mp4"}).status_code == 404
    assert (lib / "Show" / "EP1.mp4").read_bytes() == b"EP1"


# --- delete -------------------------------------------------------------------


def test_delete_single_and_bulk(client, lib):
    r = client.post("/api/delete", json={"relpaths": ["Show/EP3.mp4"]})
    assert r.status_code == 200 and r.get_json() == {"ok": True, "deleted": ["Show/EP3.mp4"]}
    assert not (lib / "Show" / "EP3.mp4").exists()
    r = client.post("/api/delete", json={"relpaths": ["Show/EP4.mp4", "Other/show.MP4", "Show/EP4.mp4"]})
    assert r.get_json()["deleted"] == ["Show/EP4.mp4", "Other/show.MP4"]
    assert not (lib / "Show" / "EP4.mp4").exists() and not (lib / "Other" / "show.MP4").exists()
    # The Clips subfolder and its file are untouched by a parent delete.
    assert (lib / "Show" / "Clips" / "EP2_00-01-00_00-01-15.mp4").exists()


def test_delete_validates_every_path_before_removing_anything(client, lib):
    r = client.post("/api/delete", json={"relpaths": ["Show/EP1.mp4", "../x.mp4"]})
    assert r.status_code == 404
    assert (lib / "Show" / "EP1.mp4").exists()
    r = client.post("/api/delete", json={"relpaths": ["Show/EP1.mp4", "Show/notes.txt"]})
    assert r.status_code == 404 and (lib / "Show" / "EP1.mp4").exists()
    r = client.post("/api/delete", json={"relpaths": ["Show/Clips"]})
    assert r.status_code == 404 and (lib / "Show" / "Clips").is_dir()
    assert client.post("/api/delete", json={"relpaths": []}).status_code == 400
    assert client.post("/api/delete", json={"relpaths": "Show/EP1.mp4"}).status_code == 200
    assert not (lib / "Show" / "EP1.mp4").exists()


# --- clips ----------------------------------------------------------------------


def clip_stubs(tmp_path, monkeypatch, dur=10.02, video="h264", audio="aac", ok=True):
    """An ffmpeg stand-in that logs each invocation's args (unit
    separator between them) and writes CLIP to its output path."""
    log = tmp_path / "ffmpeg-args.log"
    stub = tmp_path / "ffmpeg-stub"
    tail = 'printf "CLIP" > "$last"\n' if ok else "exit 1\n"
    stub.write_text(
        '#!/bin/sh\n'
        f'printf \'%s\\037\' "$@" >> {log}\n'
        f'printf \'\\n\' >> {log}\n'
        'for last; do :; done\n'
        f'{tail}')
    stub.chmod(0o755)
    monkeypatch.setattr(app_module.library_mod, "FFMPEG", str(stub))
    calls = []

    def fake_probe(path, _dur=dur, _video=video, _audio=audio):
        calls.append(str(path))
        return _dur, _video, _audio

    monkeypatch.setattr(app_module.library_mod, "ffprobe_info", fake_probe)
    return log, calls


def last_args(log):
    return log.read_text().splitlines()[-1].rstrip("\x1f").split("\x1f")


def test_default_clip_name_matches_android_clipnaming():
    f = app_module.default_clip_name
    assert f("e2e-testsrc.mp4", 0, 15000) == "e2e-testsrc_00-00-00_00-00-15"
    assert f("Season.1.E02.mkv", 3605000, 3630000) == "Season.1.E02_01-00-05_01-00-30"
    assert f("movie.mp4", 0, 3723000) == "movie_00-00-00_01-02-03"


def test_clip_validation(client, tmp_path, monkeypatch):
    log, calls = clip_stubs(tmp_path, monkeypatch)
    body = {"relpath": "Show/EP1.mp4"}
    assert client.post("/api/clip", json=dict(body, startMs=20000, endMs=10000)).status_code == 400
    assert client.post("/api/clip", json=dict(body, startMs=0, endMs=200)).status_code == 400
    assert client.post("/api/clip", json=dict(body, startMs=0, endMs="x")).status_code == 400
    assert client.post("/api/clip", json=dict(body, startMs=0, endMs=5 * 3600 * 1000)).status_code == 400
    assert client.post("/api/clip", json={"relpath": "Show/Nope.mp4", "startMs": 0, "endMs": 1000}).status_code == 404
    assert client.post("/api/clip", json={"relpath": "Show/notes.txt", "startMs": 0, "endMs": 1000}).status_code == 404
    assert calls == []  # nothing ran
    clips = tmp_path / "lib" / "Show" / "Clips"
    assert [p.name for p in clips.iterdir()] == ["EP2_00-01-00_00-01-15.mp4"]  # no clip written


def test_clip_stream_copies_into_the_sources_clips_folder(client, lib, tmp_path, monkeypatch):
    log, calls = clip_stubs(tmp_path, monkeypatch)
    r = client.post("/api/clip", json={"relpath": "Show/EP1.mp4", "startMs": 10000, "endMs": 20000})
    assert r.status_code == 200, r.get_json()
    data = r.get_json()
    # Android default name and destination: <title>_<A>_<B> in <folder>/Clips.
    assert data["name"] == "EP1_00-00-10_00-00-20.mp4"
    assert data["relpath"] == "Show/Clips/EP1_00-00-10_00-00-20.mp4"
    assert data["path"] == str(lib / "Show" / "Clips" / "EP1_00-00-10_00-00-20.mp4")
    assert data["container"] == "mp4" and data["video"] == "h264"
    assert data["durationMs"] == 10020 and data["bytes"] == 4
    out = lib / "Show" / "Clips" / "EP1_00-00-10_00-00-20.mp4"
    assert out.read_bytes() == b"CLIP"
    args = last_args(log)
    # Input seek to the start, exact length, stream copy, faststart.
    assert args[args.index("-ss") + 1] == "10.000"
    assert args[args.index("-t") + 1] == "10.000"
    assert "-c" in args and args[args.index("-c") + 1] == "copy"
    assert "-movflags" in args and args[args.index("-movflags") + 1] == "+faststart"
    assert args[-1] == str(out)
    assert calls[-1] == str(out)  # the result is probed for its duration
    # The new clip shows up in the catalog under the Clips subfolder.
    rels = {m["relpath"] for m in client.get("/api/state").get_json()["movies"]}
    assert "Show/Clips/EP1_00-00-10_00-00-20.mp4" in rels


def test_clip_names_are_unique_and_typed_names_win(client, lib, tmp_path, monkeypatch):
    clip_stubs(tmp_path, monkeypatch)
    body = {"relpath": "Show/EP1.mp4", "startMs": 10000, "endMs": 20000}
    assert client.post("/api/clip", json=body).get_json()["name"] == "EP1_00-00-10_00-00-20.mp4"
    assert client.post("/api/clip", json=body).get_json()["name"] == "EP1_00-00-10_00-00-20 (2).mp4"
    assert client.post("/api/clip", json=body).get_json()["name"] == "EP1_00-00-10_00-00-20 (3).mp4"
    r = client.post("/api/clip", json=dict(body, name="My clip"))
    assert r.get_json()["name"] == "My clip.mp4"
    r = client.post("/api/clip", json=dict(body, name="a/b:c?*"))
    assert r.get_json()["name"] == "a_b_c__.mp4"
    r = client.post("/api/clip", json=dict(body, name="   "))
    assert r.get_json()["name"] == "EP1_00-00-10_00-00-20 (4).mp4"


def test_clip_container_follows_the_codecs(client, lib, tmp_path, monkeypatch):
    log, _ = clip_stubs(tmp_path, monkeypatch, video="vp9", audio="opus")
    r = client.post("/api/clip", json={"relpath": "Show/clip.webm", "startMs": 0, "endMs": 5000})
    assert r.get_json()["container"] == "webm" and r.get_json()["name"] == "clip_00-00-00_00-00-05.webm"
    assert (lib / "Show" / "Clips" / "clip_00-00-00_00-00-05.webm").exists()
    # AAC cannot live in webm: the audio track is dropped, like Android.
    log.write_text("")
    clip_stubs(tmp_path, monkeypatch, video="vp9", audio="aac")
    r = client.post("/api/clip", json={"relpath": "Show/clip.webm", "startMs": 6000, "endMs": 9000})
    assert r.get_json()["container"] == "webm"
    args = last_args(log)
    assert "0:v:0" in args and not any("0:a:0" in a for a in args)
    assert "-movflags" not in args
    # HEVC + AAC lands in mp4.
    clip_stubs(tmp_path, monkeypatch, video="hevc", audio="aac")
    r = client.post("/api/clip", json={"relpath": "Show/Movie.mkv", "startMs": 0, "endMs": 5000})
    assert r.get_json()["container"] == "mp4" and r.get_json()["name"] == "Movie_00-00-00_00-00-05.mp4"


def test_clip_failure_leaves_no_file_behind(client, lib, tmp_path, monkeypatch):
    clip_stubs(tmp_path, monkeypatch, ok=False)
    r = client.post("/api/clip", json={"relpath": "Show/EP1.mp4", "startMs": 10000, "endMs": 20000})
    assert r.status_code == 500 and "re-encode" in r.get_json()["error"]
    assert [p.name for p in (lib / "Show" / "Clips").iterdir()] == ["EP2_00-01-00_00-01-15.mp4"]
    monkeypatch.setattr(app_module.library_mod, "FFMPEG", None)
    assert client.post("/api/clip", json={"relpath": "Show/EP1.mp4", "startMs": 10000, "endMs": 20000}).status_code == 500


# --- required configuration ---------------------------------------------------


def test_state_fails_clearly_without_a_library_root(store, tmp_path, monkeypatch):
    """No built-in library location: the state route surfaces the
    configuration failure instead of serving an empty catalog."""
    app_module.library_mod.set_root(None)
    monkeypatch.setattr(app_module.library_mod, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(app_module.library_mod, "ensure_worker", lambda catalog: None)
    monkeypatch.setattr(app_module, "_db", lambda: FakeDB(store))
    app = flask.Flask(__name__)
    app.config["TESTING"] = True
    app_module.register(app, "")
    r = app.test_client().get("/api/state")
    assert r.status_code == 503
    assert "MOVIES_LIBRARY_DIR" in r.get_json()["error"]
