"""The app-facing selective-download API: catalog, thumbnail,
download with Range, delete, and its CouchDB-credential Basic auth.
CouchDB validation is stubbed; no test holds a real credential."""

import base64

import flask
import pytest

import movie_player_web.blueprint as app_module
from conftest import FakeDB, build_library, ffmpeg_stub

GOOD = ("movie-player", "app-password")


def basic(user, password):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "lib"
    build_library(root)
    return root


@pytest.fixture
def client(store, tmp_path, monkeypatch, lib):
    real_root = app_module.library_mod.LIBRARY_DIR
    app_module.library_mod.set_root(lib)
    monkeypatch.setattr(app_module.library_mod, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(app_module.library_mod, "ensure_worker", lambda catalog: None)
    fake = FakeDB(store)
    monkeypatch.setattr(app_module, "_db", lambda: fake)
    monkeypatch.setattr(
        app_module.couch_mod, "validate_user",
        lambda name, password: (name, password) == GOOD)
    app_module._app_auth_cache.clear()
    app = flask.Flask(__name__)
    app.config["TESTING"] = True
    app_module.register(app, "")
    with app.test_client() as c:
        yield c
    app_module.library_mod.set_root(real_root)
    app_module._app_auth_cache.clear()


# --- auth ---------------------------------------------------------------------


@pytest.mark.parametrize("method,url", [
    ("get", "/api/app/catalog"),
    ("get", "/api/app/thumb?path=Show/EP1.mp4"),
    ("get", "/api/app/download?path=Show/EP1.mp4"),
    ("post", "/api/app/delete"),
])
def test_app_api_requires_auth(client, method, url):
    r = getattr(client, method)(url, json={"relpath": "Show/EP1.mp4"})
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"].startswith("Basic")


def test_app_api_rejects_wrong_password(client):
    r = client.get("/api/app/catalog", headers=basic("movie-player", "nope"))
    assert r.status_code == 401


def test_app_api_rejects_other_scoped_users(client, monkeypatch):
    # A valid CouchDB credential for a different app is not enough.
    monkeypatch.setattr(app_module.couch_mod, "validate_user",
                        lambda name, password: True)
    r = client.get("/api/app/catalog", headers=basic("notes-app", "whatever"))
    assert r.status_code == 401


def test_app_api_credential_check_down_is_503(client, monkeypatch):
    def down(name, password):
        raise ConnectionError("couch unreachable")
    monkeypatch.setattr(app_module.couch_mod, "validate_user", down)
    r = client.get("/api/app/catalog", headers=basic(*GOOD))
    assert r.status_code == 503


def test_app_api_auth_is_cached(client, monkeypatch):
    calls = []
    monkeypatch.setattr(
        app_module.couch_mod, "validate_user",
        lambda name, password: calls.append(name) or True)
    for _ in range(3):
        assert client.get("/api/app/catalog",
                          headers=basic(*GOOD)).status_code == 200
    assert calls == ["movie-player"]


# --- catalog ------------------------------------------------------------------


def test_catalog_lists_every_video(client):
    data = client.get("/api/app/catalog", headers=basic(*GOOD)).get_json()
    by_rel = {m["relpath"]: m for m in data["movies"]}
    assert "Show/EP1.mp4" in by_rel and "Show/Movie.mkv" in by_rel
    assert "Loose.mp4" in by_rel
    assert not any(".hidden" in rel or "notes.txt" in rel for rel in by_rel)
    ep1 = by_rel["Show/EP1.mp4"]
    assert ep1["size"] == 3 and ep1["folder"] == "Show" and ep1["ext"] == "mp4"
    assert ep1["durationMs"] is None  # unprobed in tests, never invented
    assert ep1["thumb"] is False and ep1["thumbState"] == "missing"
    assert data["generatedAt"] > 0


# --- download -----------------------------------------------------------------


def test_download_serves_bytes_and_range(client):
    r = client.get("/api/app/download?path=Show/EP1.mp4", headers=basic(*GOOD))
    assert r.status_code == 200 and r.data == b"EP1"
    r = client.get("/api/app/download?path=Show/EP1.mp4",
                   headers={**basic(*GOOD), "Range": "bytes=1-2"})
    assert r.status_code == 206 and r.data == b"P1"
    assert r.headers["Content-Range"] == "bytes 1-2/3"


def test_download_allows_non_browser_containers(client):
    r = client.get("/api/app/download?path=Show/Movie.mkv", headers=basic(*GOOD))
    assert r.status_code == 200 and r.data == b"MKV"


def test_download_missing_and_traversal_404(client):
    for path in ("Show/Nope.mp4", "../outside.mp4", "/etc/passwd.mp4",
                 "Show/notes.txt"):
        r = client.get(f"/api/app/download?path={path}", headers=basic(*GOOD))
        assert r.status_code == 404, path


# --- thumbnail ----------------------------------------------------------------


def test_thumb_generates_and_serves(client, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.library_mod, "FFMPEG",
                        ffmpeg_stub(tmp_path))
    r = client.get("/api/app/thumb?path=Show/EP1.mp4", headers=basic(*GOOD))
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    assert r.data.startswith(b"\xff\xd8")
    data = client.get("/api/app/catalog", headers=basic(*GOOD)).get_json()
    ep1 = {m["relpath"]: m for m in data["movies"]}["Show/EP1.mp4"]
    assert ep1["thumb"] is True and ep1["thumbState"] == "cached"


def test_thumb_missing_video_404(client):
    r = client.get("/api/app/thumb?path=Show/Nope.mp4", headers=basic(*GOOD))
    assert r.status_code == 404


# --- delete -------------------------------------------------------------------


def test_delete_removes_file(client, lib):
    r = client.post("/api/app/delete", json={"relpath": "Show/EP1.mp4"},
                    headers=basic(*GOOD))
    assert r.status_code == 200 and r.get_json()["deleted"] == ["Show/EP1.mp4"]
    assert not (lib / "Show/EP1.mp4").exists()


def test_delete_missing_is_clean_404(client):
    r = client.post("/api/app/delete", json={"relpath": "Show/Nope.mp4"},
                    headers=basic(*GOOD))
    assert r.status_code == 404


@pytest.mark.parametrize("rel", [
    "../outside.mp4", "Show/../../outside.mp4", "/abs/path.mp4",
    "Show\\EP1.mp4", "", "Show/notes.txt",
])
def test_delete_refuses_traversal(client, lib, tmp_path, rel):
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"keep me")
    r = client.post("/api/app/delete", json={"relpath": rel},
                    headers=basic(*GOOD))
    assert r.status_code == 400, rel
    assert outside.read_bytes() == b"keep me"
    assert (lib / "Show/EP1.mp4").exists()
