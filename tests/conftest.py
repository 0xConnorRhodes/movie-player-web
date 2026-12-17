"""Shared fixtures for the Movie Player web app tests.

FakeCouch has the call surface the sync layer uses from
couch.CouchDB: POST _find (selector on relpath), GET _all_docs, and
body-style POST writes to the database root with real _rev conflict
behavior. A GET or POST that puts a doc id in a URL path fails the
test outright: ids never travel in a path in this app.

Every fixture is fake or disposable: no test touches a real CouchDB,
holds a production credential, or names one (run-checks enforces
that).
"""

import hashlib

import pytest
import requests

DB = "media-playback_history"


def rp(relpath):
    return "rp-" + hashlib.md5(relpath.encode("utf-8")).hexdigest()


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.exceptions.HTTPError(f"{self.status_code}")
            err.response = self
            raise err

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, store):
        self.store = store  # id -> doc (includes _rev)
        self.auth = None
        self.posts = []     # doc ids written, in order
        self.fail_next = 0  # raise that many 409s before the next write lands

    @staticmethod
    def _path(url):
        # "" for the database root itself (POST /db carries the id in the
        # body), "_find"/"_all_docs" for those; anything else would be a
        # doc id in a path, which the callers below refuse.
        prefix = f"/{DB}"
        i = url.find(prefix)
        if i < 0:
            return None
        return url[i + len(prefix):].lstrip("/")

    @staticmethod
    def _conflict():
        err = requests.exceptions.HTTPError("409 Client Error")
        err.response = FakeResponse({}, status=409)
        return err

    def get(self, url, params=None, **kw):
        path = self._path(url)
        if path == "_all_docs":
            rows = [
                {"id": k, "key": k, "value": {"rev": d["_rev"]}, "doc": dict(d)}
                for k, d in sorted(self.store.items())
            ]
            return FakeResponse({"total_rows": len(rows), "offset": 0, "rows": rows})
        if path == "":
            return FakeResponse({"db_name": DB, "doc_count": len(self.store)})
        raise AssertionError(f"doc id in a URL path (GET): {url}")

    def post(self, url, json=None, **kw):
        path = self._path(url)
        if path == "_find":
            selector = json["selector"]
            docs = [
                dict(d) for d in self.store.values()
                if all(d.get(k) == v for k, v in selector.items())
            ]
            return FakeResponse({"docs": docs[: json.get("limit", 25)]})
        if path != "":
            raise AssertionError(f"doc id in a URL path (POST): {url}")
        doc = dict(json)
        doc_id = doc["_id"]
        cur = self.store.get(doc_id)
        if self.fail_next > 0 and cur is not None:
            self.fail_next -= 1
            raise self._conflict()
        self.posts.append(doc_id)
        if cur is None:
            if doc.get("_rev"):
                raise self._conflict()
            doc["_rev"] = "1-fake"
        else:
            if doc.get("_rev") != cur["_rev"]:
                raise self._conflict()
            doc["_rev"] = f"{int(cur['_rev'].split('-')[0]) + 1}-fake"
        self.store[doc_id] = doc
        return FakeResponse({"ok": True, "id": doc_id, "rev": doc["_rev"]})


class FakeDB:
    """Stand-in for couch.CouchDB over a FakeSession store."""

    def __init__(self, store):
        self.store = store
        self.session = FakeSession(store)
        self.db_name = DB

    def _db_url(self, path=""):
        return f"http://fake/{DB}/{path}".rstrip("/")

    def all_docs(self, limit=10000):
        return [
            dict(d) for k, d in sorted(self.store.items())
            if not k.startswith("_design")
        ]

    def get(self, doc_id):
        doc = self.store.get(doc_id)
        return dict(doc) if doc else None


def history_doc(relpath, position, duration, speed=1.0, finished=False,
                 updated="2026-11-30T17:00:00.000Z", device="phone-a",
                 snapshots=None, doc_id=None, **extra):
    doc = {
        "_id": doc_id or rp(relpath),
        "_rev": "3-fake",
        "relpath": relpath,
        "positionMs": position,
        "durationMs": duration,
        "speed": speed,
        "device": device,
        "updatedAt": updated,
        "snapshots": snapshots or [],
    }
    if finished:
        doc["finished"] = True
    doc.update(extra)
    return doc


@pytest.fixture
def store():
    docs = [
        history_doc(
            "Show/EP1.mp4", 600000, 1400000, speed=2,
            snapshots=[
                {"positionMs": 600000, "kind": "pause", "at": "2026-11-30T16:59:00.000Z", "device": "phone-a"},
                {"positionMs": 599500, "kind": "pause", "at": "2026-11-30T16:58:00.000Z", "device": "phone-a"},
                {"positionMs": 300000, "kind": "seek", "at": "2026-11-30T16:40:00.000Z", "device": "phone-a"},
            ],
        ),
        history_doc(
            "Show/EP2.mp4", 1400000, 1400000, finished=True, speed=1.5,
            updated="2026-11-29T10:00:00+00:00",
            snapshots=[{"positionMs": 1400000, "kind": "stop", "at": "2026-11-29T10:00:00+00:00", "device": "phone-b"}],
        ),
        # Two docs for one relpath: a legacy random id (newer, mpv's
        # +00:00 spelling) and an rp- doc (older). Newest wins, and a
        # write must update that doc in place under its own id.
        history_doc("Gone/Deleted.mp4", 30000, 1400000),
        history_doc("Show/EP3.mp4", 5000, 1400000, updated="2026-11-28T09:00:00.000Z",
                    doc_id="5a5761c3d29b25ca4d6d40f9235e4ae8"),
        history_doc("Show/EP3.mp4", 2000, 1400000, updated="2026-11-20T09:00:00+00:00",
                    device="phone-b"),
        history_doc("Show/EP4.mp4", 90000, 0, updated="not a date"),
    ]
    return {d["_id"]: d for d in docs}


def build_library(root):
    """A small catalog with the ordering cases that matter: a Clips
    subfolder, mixed case, hidden names, non-media, a loose root file."""
    files = {
        "Show/EP10.mp4": b"EP10", "Show/EP1.mp4": b"EP1", "Show/EP2.mp4": b"EP2",
        "Show/EP3.mp4": b"EP3", "Show/EP4.mp4": b"EP4",
        "Show/Movie.mkv": b"MKV", "Show/clip.webm": b"WEBM",
        "Show/Clips/EP2_00-01-00_00-01-15.mp4": b"an older clip",
        "Other/show.MP4": b"UPPER",
        ".hidden/.secret.mp4": b"secret", "Show/.part.mp4": b"part",
        "Loose.mp4": b"loose",
        "Show/notes.txt": b"notes", "Show/cover.jpg": b"cover",
    }
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return files


def build_nested_library(root):
    """The folder-browse cases: three levels under Show (Season 1 holds
    Specials), an empty subfolder, a top-level empty folder, a folder
    that holds only a subfolder, and two videos loose in the root. The
    file bytes never matter to the browse tests."""
    files = {
        "Show/EP1.mp4": b"EP1", "Show/Movie.mkv": b"MKV",
        "Show/Season 1/EP2.mp4": b"EP2", "Show/Season 1/EP3.mp4": b"EP3",
        "Show/Season 1/Specials/SP1.mp4": b"SP1",
        "Other/clip.webm": b"WEBM",
        "OnlySubs/Sub/A.mp4": b"A",
        "Loose.mp4": b"loose", "Loose2.mp4": b"loose2",
    }
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    for empty in ("Show/Extras", "Empty"):
        (root / empty).mkdir(parents=True, exist_ok=True)
    return files


def ffmpeg_stub(tmp_path, ok=True):
    """An ffmpeg stand-in: writes JPEG-magic bytes to its last argument
    (the output path), or fails."""
    stub = tmp_path / "ffmpeg-stub"
    if ok:
        stub.write_text('#!/bin/sh\nfor last; do :; done\nprintf "\\377\\330thumb" > "$last"\n')
    else:
        stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    return str(stub)


@pytest.fixture
def db(store):
    return FakeDB(store)
