"""CouchDB sync for the movies web app: media-playback_history.

Contract (shared with the Android Movie Player's PlaybackApi.kt /
PlaybackSync.kt and configs/mpv/scripts/couch-sync.lua; treat as fixed,
no new docs, no new fields):

  rp-<md5(relpath)>   one doc per video, keyed by its path under the
                      sync root: {relpath, positionMs, durationMs,
                      speed, device, finished, updatedAt, snapshots:
                      [{positionMs, kind: seek|pause|stop, at, device}]
                      capped at 50, newest first}.

Older docs carry random ids from the retired gateway, so like the
phone's findByRelpath a write looks the doc up by relpath (newest
updatedAt wins when a relpath has two docs), updates that doc in
place, and only a relpath with no doc gets a new deterministic rp- id.

Reads go through mango _find on relpath (the db's relpath_idx) and
_all_docs. Writes are body-style (POST to the database root with _id
and _rev in the JSON, so ids never travel in a URL path), read-then-
write with one 409 retry. Timestamps use the phone's Instant.toString()
spelling (fractional seconds + Z), which every reader parses.

`finished` is written as the computed value, true or false: the web
starts a finished movie over, and its first progress write lifts the
flag so the other clients see it in progress again.
"""

import hashlib
import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)

DEVICE = "movies-web"
DB_NAME = "media-playback_history"
SNAPSHOT_LIMIT = 50
VALID_KINDS = ("seek", "pause", "stop")
HISTORY_FIELDS = ("positionMs", "durationMs", "speed", "finished",
                  "updatedAt", "device")


def now_iso():
    # java.time.Instant.toString() shape: 2026-11-30T17:39:05.725693Z
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def doc_id(relpath):
    """The phone's deterministic id (PlaybackApi.docId): rp- + md5 hex."""
    return "rp-" + hashlib.md5(relpath.encode("utf-8")).hexdigest()


def normalize(relpath):
    return (relpath or "").strip().strip("/")


def parse_ts(raw):
    """Either client's updatedAt spelling -> aware datetime, or None
    (Timestamps.kt: raw string compare misorders '+' against '.')."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _newest(docs):
    best, best_at = None, None
    for doc in docs:
        at = parse_ts(doc.get("updatedAt")) or datetime.min.replace(tzinfo=timezone.utc)
        if best is None or at > best_at:
            best, best_at = doc, at
    return best


def trim(doc):
    """The doc as the page needs it (CouchDB bookkeeping dropped)."""
    if doc is None:
        return None
    out = {k: doc.get(k) for k in HISTORY_FIELDS}
    out["finished"] = bool(doc.get("finished", False))
    out["snapshots"] = [
        {k: s.get(k) for k in ("positionMs", "kind", "at", "device")}
        for s in (doc.get("snapshots") or []) if isinstance(s, dict)
    ]
    return out


def find_doc(db, relpath):
    """The live doc for relpath (mango _find by relpath, newest wins), or
    None. Same lookup as PlaybackApi.findByRelpath and couch-sync.lua."""
    rp = normalize(relpath)
    if not rp:
        return None
    resp = db.session.post(
        db._db_url("_find"), json={"selector": {"relpath": rp}, "limit": 5})
    resp.raise_for_status()
    return _newest(resp.json().get("docs") or [])


def get_one(db, relpath):
    return trim(find_doc(db, relpath))


def get_history(db, relpaths=None):
    """{relpath: trimmed doc}, the newest doc per relpath. With
    `relpaths`, only those are kept (files that still exist: the
    phone's RecentsRepository drops server rows whose file is gone)."""
    docs = db.all_docs(limit=10000)
    if relpaths is not None:
        wanted = set(relpaths)
        docs = [d for d in docs if d.get("relpath") in wanted]
    by_rel = {}
    for doc in docs:
        rp = doc.get("relpath")
        if rp:
            by_rel.setdefault(rp, []).append(doc)
    return {rp: trim(_newest(group)) for rp, group in by_rel.items()}


def _write_doc(db, doc):
    """Body-style write: POST /db with _id (+ _rev for an update) in the
    JSON. Raises HTTPError on a 409 so the caller can re-read once."""
    resp = db.session.post(db._db_url(), json=doc)
    resp.raise_for_status()
    result = resp.json()
    if not result.get("ok"):
        raise RuntimeError(f"doc write failed: {result}")
    doc["_rev"] = result["rev"]
    return doc


def _retry_write(db, build):
    """build(existing) -> doc; written with one 409 retry after a fresh
    read. Returns the written doc, or None when both attempts fail."""
    for attempt in (1, 2):
        try:
            return _write_doc(db, build(find_doc(db, build.relpath)))
        except Exception:
            if attempt == 2:
                log.info("%s write failed after retry", build.relpath)
                return None
            log.info("%s 409 on write, retrying once", build.relpath)


def write_progress(db, relpath, position_ms, speed=1.0, duration_ms=0,
                   finished=False):
    """Record a position exactly as PlaybackApi.put does (existing doc
    updated in place under its own id, new docs under rp-<md5>), with
    one difference the settled design asks for: `finished` is the
    computed value, so a rewatch clears it."""
    rp = normalize(relpath)
    if not rp:
        return None
    pos = max(0, int(position_ms))
    spd = float(speed or 1.0)
    dur = max(0, int(duration_ms or 0))
    fin = bool(finished)

    def build(existing):
        now = now_iso()
        doc = dict(existing) if existing else {"_id": doc_id(rp), "relpath": rp}
        doc["positionMs"] = pos
        doc["updatedAt"] = now
        doc["speed"] = spd
        doc["device"] = DEVICE
        doc["finished"] = fin
        if dur > 0:
            doc["durationMs"] = dur
        if not isinstance(doc.get("snapshots"), list):
            doc["snapshots"] = []
        return doc

    build.relpath = rp
    return _retry_write(db, build)


def append_snapshot(db, relpath, position_ms, kind, at=None):
    """PlaybackApi.postHistory: prepend {positionMs, kind, at, device},
    keep the 50 newest. kind must be seek, pause or stop."""
    rp = normalize(relpath)
    if kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {VALID_KINDS}")
    if not rp:
        return None
    snap = {"positionMs": max(0, int(position_ms)), "kind": kind,
            "at": at or now_iso(), "device": DEVICE}

    def build(existing):
        doc = dict(existing) if existing else {"_id": doc_id(rp), "relpath": rp}
        old = doc.get("snapshots") if isinstance(doc.get("snapshots"), list) else []
        doc["snapshots"] = [snap] + old[: SNAPSHOT_LIMIT - 1]
        return doc

    build.relpath = rp
    return _retry_write(db, build)
