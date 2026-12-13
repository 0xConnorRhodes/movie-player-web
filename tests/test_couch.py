"""The couch client's no-defaults rule: it refuses to construct
without credentials, and takes everything it does use from the
environment (the host's), never from code.
"""

import pytest

from movie_player_web import couch


def test_client_refuses_to_construct_without_credentials(monkeypatch):
    for name in ("MOVIES_COUCH_USER", "MOVIES_COUCH_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError):
        couch.CouchDB("media-playback_history")


def test_client_refuses_an_empty_user(monkeypatch):
    monkeypatch.setenv("MOVIES_COUCH_USER", "")
    monkeypatch.setenv("MOVIES_COUCH_PASSWORD", "example-password")
    with pytest.raises(RuntimeError):
        couch.CouchDB("media-playback_history")


def test_client_takes_coordinates_from_the_environment(monkeypatch):
    monkeypatch.setenv("MOVIES_COUCH_URL", "http://couch.example:5984")
    monkeypatch.setenv("MOVIES_COUCH_USER", "example-user")
    monkeypatch.setenv("MOVIES_COUCH_PASSWORD", "example-password")
    db = couch.CouchDB("media-playback_history")
    assert db.url == "http://couch.example:5984"
    assert db.auth == ("example-user", "example-password")
    assert db._db_url("_find") == "http://couch.example:5984/media-playback_history/_find"


def test_explicit_arguments_win(monkeypatch):
    db = couch.CouchDB("media-playback_history",
                       url="http://couch.example:5984",
                       auth=("example-user", "example-password"))
    assert db.auth == ("example-user", "example-password")


def test_all_docs_drops_design_docs():
    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"rows": [
                {"id": "d1", "doc": {"_id": "d1", "relpath": "a.mp4"}},
                {"id": "_design/idx", "doc": {"_id": "_design/idx"}},
                {"id": "x", "value": {}},  # no doc: included_docs missed it
            ]}

    class FakeSession:
        auth = None

        def get(self, url, params=None):
            assert url.endswith("/media-playback_history/_all_docs")
            return FakeResponse()

    db = couch.CouchDB.__new__(couch.CouchDB)
    db.db_name = "media-playback_history"
    db.url = "http://couch.example:5984"
    db.session = FakeSession()
    assert db.all_docs() == [{"_id": "d1", "relpath": "a.mp4"}]
