from movie_player_web import sync

from conftest import rp


def test_doc_id_is_the_phone_deterministic_id():
    # PlaybackApi.docId: "rp-" + md5 hex of the relpath.
    assert sync.doc_id("Sample Show/12 x.mp4") == "rp-" + "6a9638c713289b2ca0ac53e57713f98b"


def test_now_iso_is_the_instant_to_string_spelling():
    # Fractional seconds + Z: what every reader's parser accepts.
    text = sync.now_iso()
    assert text.endswith("Z") and "T" in text and "." in text
    assert sync.parse_ts(text) is not None


def test_parse_ts_accepts_both_client_spellings_and_rejects_junk():
    assert sync.parse_ts("2026-11-30T17:39:05.725693Z").year == 2026
    assert sync.parse_ts("2026-09-18T12:33:25+00:00").hour == 12
    assert sync.parse_ts("not a date") is None
    assert sync.parse_ts("") is None
    assert sync.parse_ts(None) is None
    # The misorder Timestamps.kt exists for: '+' sorts before '.' as text.
    assert sync.parse_ts("2026-11-30T17:39:05+00:00") < sync.parse_ts("2026-11-30T17:39:05.5Z")


def test_get_history_keeps_the_newest_doc_per_relpath(db):
    hist = sync.get_history(db)
    assert set(hist) == {"Show/EP1.mp4", "Show/EP2.mp4", "Show/EP3.mp4",
                         "Show/EP4.mp4", "Gone/Deleted.mp4"}
    # Parsed instants decide, not raw strings: the legacy random-id doc
    # (2026-11-28) beats the rp- doc (2026-11-20) for EP3.
    assert hist["Show/EP3.mp4"]["positionMs"] == 5000
    assert hist["Show/EP2.mp4"]["finished"] is True
    assert hist["Show/EP2.mp4"]["speed"] == 1.5
    assert hist["Show/EP1.mp4"]["snapshots"][0]["kind"] == "pause"
    # CouchDB bookkeeping never leaves the server.
    assert "_id" not in hist["Show/EP1.mp4"] and "_rev" not in hist["Show/EP1.mp4"]
    assert set(hist["Show/EP1.mp4"]) == set(sync.HISTORY_FIELDS) | {"snapshots"}
    assert set(hist["Show/EP1.mp4"]["snapshots"][0]) == {"positionMs", "kind", "at", "device"}


def test_get_history_filters_to_existing_files(db):
    hist = sync.get_history(db, ["Show/EP1.mp4", "Gone/Deleted.mp4", "Show/New.mp4"])
    assert set(hist) == {"Show/EP1.mp4", "Gone/Deleted.mp4"}


def test_get_one_reads_by_relpath_find(db):
    one = sync.get_one(db, "Show/EP3.mp4")
    assert one["positionMs"] == 5000
    assert sync.get_one(db, "Show/Nope.mp4") is None
    assert sync.get_one(db, "") is None


def test_write_progress_creates_an_rp_doc_with_the_web_device(db, store):
    doc = sync.write_progress(db, "Show/New.mp4", 4242, 1.25, 1400000, False)
    assert doc["_id"] == rp("Show/New.mp4")
    saved = store[doc["_id"]]
    assert saved["device"] == sync.DEVICE == "movies-web"
    assert saved["positionMs"] == 4242 and saved["speed"] == 1.25
    assert saved["durationMs"] == 1400000 and saved["finished"] is False
    assert saved["snapshots"] == []
    assert sync.parse_ts(saved["updatedAt"]) is not None


def test_write_progress_updates_the_doc_in_place_and_clears_finished(db, store):
    before = store[rp("Show/EP2.mp4")]
    doc = sync.write_progress(db, "/Show/EP2.mp4/", 30000, 1.0, 0, False)
    assert doc["_id"] == before["_id"]  # same doc, no parallel rp- copy
    assert doc["_rev"].startswith("4-")
    assert doc["finished"] is False      # rewatch lifts the sticky flag
    assert doc["positionMs"] == 30000
    assert doc["durationMs"] == 1400000  # a 0 duration keeps the known one
    assert doc["snapshots"] == before["snapshots"]
    assert len(store) == 6


def test_write_progress_updates_a_legacy_random_id_doc_in_place(db, store):
    doc = sync.write_progress(db, "Show/EP3.mp4", 7000, 1.0, 0, False)
    assert doc["_id"] == "5a5761c3d29b25ca4d6d40f9235e4ae8"
    assert store[rp("Show/EP3.mp4")]["positionMs"] == 2000  # the older twin untouched
    assert len(store) == 6


def test_write_progress_retries_once_after_a_409(db, store):
    db.session.fail_next = 1
    doc = sync.write_progress(db, "Show/EP1.mp4", 61000, 2.0, 0, False)
    assert doc is not None and doc["_rev"].startswith("4-")
    # The conflicting attempt never reached a write; the retry after the
    # fresh read is the one that landed.
    assert db.session.posts == [rp("Show/EP1.mp4")]


def test_write_progress_gives_up_after_the_retry(db):
    db.session.fail_next = 5
    assert sync.write_progress(db, "Show/EP1.mp4", 61000) is None
    assert db.session.posts == []


def test_append_snapshot_prepends_and_caps_at_50(db, store):
    old = [{"positionMs": i, "kind": "pause", "at": "2026-11-01T00:00:00Z", "device": "x"} for i in range(50)]
    store[rp("Show/EP4.mp4")]["snapshots"] = old
    doc = sync.append_snapshot(db, "Show/EP4.mp4", 95000, "seek")
    snaps = doc["snapshots"]
    assert len(snaps) == sync.SNAPSHOT_LIMIT == 50
    assert snaps[0] == {"positionMs": 95000, "kind": "seek", "at": snaps[0]["at"], "device": "movies-web"}
    assert snaps[1:] == old[:49]


def test_append_snapshot_validates_kind(db):
    for kind in ("sync", "play", "", None):
        try:
            sync.append_snapshot(db, "Show/EP1.mp4", 1, kind)
        except ValueError:
            pass
        else:
            raise AssertionError(kind)
    for kind in sync.VALID_KINDS:
        assert sync.append_snapshot(db, "Show/EP1.mp4", 1, kind) is not None
