"""Movie Player web: the web half of the Android Movie Player.

One doc per video keyed by its relpath under the library root, on the
shared media-playback_history CouchDB contract (see sync.py). The
shared web-tools host mounts this blueprint at a tool prefix; a
whole-vhost rewrite in front of the host keeps browser URLs clean, so
every frontend fetch is RELATIVE and routing is by hash.

The browser never talks to CouchDB and never holds DB keys: CouchDB
access is server-side only (couch.py, credentials from the host
environment, no defaults).

The catalog is scanned from disk (library.py): the configured video
library (MOVIES_LIBRARY_DIR, required; see env.example), the same
folder the Android Movie Player browses, so a file's path under that
root is the relpath that keys its media-playback_history doc on every
device. Videos stream with HTTP Range (send_file conditional=True ->
206). Clips are cut server-side with ffmpeg by stream copy into a
Clips subfolder next to the source (the Android default destination).
Rename and delete act on the same files the phone's file sync mirrors,
behind the path guard below.
"""

import hashlib
import logging
import os
import re
import subprocess
import threading
import time
from functools import wraps
from pathlib import Path, PurePosixPath

from flask import Blueprint, Response, jsonify, render_template, request, send_file

from . import library as library_mod
from . import sync as sync_mod
from . import couch as couch_mod
from .couch import CouchDB

bp = Blueprint("movie_player_web", __name__,
               template_folder="templates", static_folder="static")

# The package version, stamped on every response this blueprint
# serves. The host deploys this package by fast-forwarding a serving
# clone and restarting, so the header is the live version signal:
# `curl -I` the page and compare with the repo.
VERSION = "0.3.1"


@bp.after_request
def _version_header(response):
    response.headers["X-Movie-Player-Web"] = VERSION
    return response


@bp.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-cache"
    return response


DB_NAME = os.getenv("MOVIES_DB", sync_mod.DB_NAME)

CLIP_MAX_MS = 4 * 60 * 60 * 1000
# Android ClipExporter: "Clip is too short — pick at least 0.5s".
CLIP_MIN_MS = 300
CLIP_TIMEOUT = 1800

log = logging.getLogger(__name__)
if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO)


def register(host_app, url_prefix):
    """Mount this tool on the shared web-tools host.

    The mount contract: the host calls register() with its Flask app
    and the URL prefix for this tool. The one host-level setting this
    package depends on is unescaped UTF-8 JSON, which the standalone
    app set for itself before the split; register() sets it on the
    host so responses stay byte-identical.
    """
    host_app.json.ensure_ascii = False
    host_app.register_blueprint(bp, url_prefix=url_prefix)


def _db():
    return CouchDB(DB_NAME)


def _safe_media_path(rel_path, playable_only=False):
    """Resolve a catalog relpath inside the library root, or None.

    Rejects absolute paths, empty/./.. segments, backslashes, NUL, and
    anything that is not an Android video extension (only browser-
    playable ones with playable_only); the target must resolve to a
    regular file under the root, so a symlink out of the tree fails too.
    """
    if library_mod.LIBRARY_DIR is None:
        return None
    if not isinstance(rel_path, str) or not rel_path or rel_path.startswith(("/", "\\")):
        return None
    if "\\" in rel_path or "\x00" in rel_path:
        return None
    parts = PurePosixPath(rel_path).parts
    if any(p in ("", ".", "..") for p in parts):
        return None
    ext = library_mod.ext_of(rel_path)
    allowed = library_mod.PLAYABLE_EXTS if playable_only else library_mod.VIDEO_EXTS
    if ext not in allowed:
        return None
    root = library_mod.require_root().resolve()
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.is_file():
        return None
    return target


def _relpath_of(target):
    return target.resolve().relative_to(library_mod.require_root().resolve()).as_posix()


# --- page -------------------------------------------------------------------


@bp.route("/")
def index():
    return render_template("movies.html")


@bp.route("/api/health")
def health():
    return jsonify(ok=True, device=sync_mod.DEVICE, db=DB_NAME)


# --- state ------------------------------------------------------------------


@bp.route("/api/state")
def api_state():
    try:
        catalog = library_mod.scan()
    except RuntimeError as exc:
        # Required configuration missing: fail clearly instead of
        # serving an empty catalog.
        log.error("library unavailable: %s", exc)
        return jsonify(error=str(exc), device=sync_mod.DEVICE, db=DB_NAME), 503
    history, history_error = {}, None
    try:
        history = sync_mod.get_history(
            _db(), [m["relpath"] for m in catalog["movies"]])
    except Exception as exc:
        log.exception("history read failed")
        history_error = str(exc)
    try:
        library_mod.ensure_worker(catalog)
    except Exception:
        log.exception("library worker start failed")
    return jsonify(
        now=int(time.time() * 1000),
        device=sync_mod.DEVICE,
        folders=catalog["folders"],
        movies=catalog["movies"],
        history=history,
        historyError=history_error,
        probing=catalog["probing"],
        pending=library_mod.pending(),
    )


@bp.route("/api/history")
def api_history():
    """Fresh pull for one video before the player opens it (the page's
    pre-play reconcile, like pods' /api/epone)."""
    rel = request.args.get("path", "")
    if _safe_media_path(rel) is None:
        return jsonify(error="video not found"), 404
    return jsonify(history=sync_mod.get_one(_db(), rel))


@bp.route("/api/progress", methods=["POST"])
def api_progress():
    """Body: {relpath, positionMs, speed?, durationMs?, finished?, kind?}.
    Writes position/speed/finished like the phone's PlaybackApi.put;
    with `kind` (seek|pause|stop) it then appends that snapshot like
    postHistory, so one request covers the phone's pushNow pair."""
    body = request.get_json(force=True, silent=True) or {}
    rel = body.get("relpath") or ""
    pos = body.get("positionMs")
    if not isinstance(pos, (int, float)) or pos < 0:
        return jsonify(error="relpath and positionMs required"), 400
    kind = body.get("kind")
    if kind is not None and kind not in sync_mod.VALID_KINDS:
        return jsonify(error="kind must be seek, pause or stop"), 400
    # The web only ever plays browser-native containers, so it only
    # ever writes progress for those.
    if _safe_media_path(rel, playable_only=True) is None:
        return jsonify(error="video not found"), 404
    try:
        speed = float(body.get("speed", 1.0) or 1.0)
        duration = int(body.get("durationMs") or 0)
    except (TypeError, ValueError):
        return jsonify(error="bad speed or durationMs"), 400
    db = _db()
    doc = sync_mod.write_progress(db, rel, int(pos), speed, duration,
                                  bool(body.get("finished", False)))
    if doc is None:
        return jsonify(error="write failed after retry"), 503
    out = {"ok": True, "updatedAt": doc.get("updatedAt")}
    if kind:
        snap = sync_mod.append_snapshot(db, rel, int(pos), kind)
        out["snapshot"] = snap is not None
    return jsonify(out)


# --- video / thumbnails -----------------------------------------------------


@bp.route("/api/video")
def api_video():
    """Stream one video from the library with Range support (206). Only
    browser-playable containers: a non-playable file never opens the
    player, so it is never streamed either."""
    target = _safe_media_path(request.args.get("path", ""), playable_only=True)
    if target is None:
        return jsonify(error="video not found"), 404
    return send_file(target, conditional=True, max_age=0)


@bp.route("/api/thumb")
def api_thumb():
    target = _safe_media_path(request.args.get("path", ""))
    if target is None:
        return jsonify(error="video not found"), 404
    movie = library_mod.movie_for_path(target)
    cached = library_mod.thumb_file(movie)
    if cached is None:
        # Never wait behind the background worker here (a parked request
        # thread is a stalled video stream): 404 and the page retries.
        cached = library_mod.ensure_thumb(movie, wait=False)
    if cached is None:
        resp = Response(status=404)
        resp.headers["Retry-After"] = "5"
        return resp
    return send_file(cached, conditional=True, max_age=0, mimetype="image/jpeg")


# --- clips ---------------------------------------------------------------------


def _stamp(ms):
    # Android ClipNaming.stamp: h-m-s zero-padded, dashes for filenames.
    s = int(ms) // 1000
    return f"{s // 3600:02d}-{(s % 3600) // 60:02d}-{s % 60:02d}"


def default_clip_name(title, start_ms, end_ms):
    """Android ClipNaming.defaultName: <title without extension>_<A>_<B>."""
    base = title.rsplit(".", 1)[0] if "." in title else title
    return f"{base}_{_stamp(start_ms)}_{_stamp(end_ms)}"


def _sanitize_clip_name(name):
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", name or "")
    name = re.sub(r"\.{2,}", "_", name)  # dot runs (path traversal remnants)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return name[:120]


def _clip_container(video, audio, ext):
    """Android ClipExporter's container rule: VP8/VP9/AV1 video or
    Opus/Vorbis audio -> webm, else mp4. Audio a container cannot hold
    is dropped rather than failing the export."""
    webm_video = video in ("vp8", "vp9", "av1")
    webm_audio = audio in ("opus", "vorbis")
    if webm_video or webm_audio or (video is None and ext == "webm"):
        return ".webm", audio if webm_audio else None
    return ".mp4", audio


def _clip_out_path(dest_dir, base, ext):
    # Android uniqueName: " (2)", " (3)"... until the name is free.
    candidate = dest_dir / (base + ext)
    n = 2
    while candidate.exists():
        candidate = dest_dir / f"{base} ({n}){ext}"
        n += 1
    return candidate


def _ffmpeg_cut(source, out, start_ms, dur_ms, audio):
    cmd = [library_mod.FFMPEG, "-y", "-v", "error",
           "-ss", f"{start_ms / 1000:.3f}", "-i", str(source),
           "-t", f"{dur_ms / 1000:.3f}", "-map", "0:v:0"]
    if audio:
        cmd += ["-map", "0:a:0?"]
    cmd += ["-c", "copy"]
    if out.suffix == ".mp4":
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(out))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=CLIP_TIMEOUT)
    ok = proc.returncode == 0 and out.is_file() and out.stat().st_size > 0
    return ok, proc.stderr[-400:]


@bp.route("/api/clip", methods=["POST"])
def api_clip():
    """Body: {relpath, startMs, endMs, name?}. Stream copy of
    [startMs, endMs] into <folder of the source>/Clips/<name><ext>;
    the name defaults to the Android pattern. The cut starts at the
    keyframe at or before startMs (a stream copy cannot start mid-GOP)
    and the mp4 edit list hides the pre-roll, so the container duration
    matches the selected range."""
    body = request.get_json(force=True, silent=True) or {}
    rel = body.get("relpath") or ""
    start_ms, end_ms = body.get("startMs"), body.get("endMs")
    if (not isinstance(start_ms, int) or not isinstance(end_ms, int)
            or start_ms < 0 or end_ms <= start_ms):
        return jsonify(error="need 0 <= startMs < endMs"), 400
    if end_ms - start_ms < CLIP_MIN_MS:
        return jsonify(error="clip is too short, pick at least 0.5s"), 400
    if end_ms - start_ms > CLIP_MAX_MS:
        return jsonify(error="clip too long"), 400
    target = _safe_media_path(rel)
    if target is None:
        return jsonify(error="video not found"), 404
    if not library_mod.FFMPEG:
        return jsonify(error="ffmpeg unavailable on the server"), 500

    dest_dir = target.parent / library_mod.CLIPS_DIRNAME
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        if not os.access(dest_dir, os.W_OK):
            raise PermissionError("clips folder not writable")
    except OSError as exc:
        return jsonify(error=f"clips folder unavailable: {exc}"), 500

    _dur, video, audio = library_mod.ffprobe_info(target)
    ext, audio = _clip_container(video, audio, target.suffix.lstrip(".").lower())
    typed = _sanitize_clip_name(str(body.get("name") or ""))
    base = typed or _sanitize_clip_name(default_clip_name(target.name, start_ms, end_ms))
    base = base or "clip"
    out = _clip_out_path(dest_dir, base, ext)

    ok, err = _ffmpeg_cut(target, out, start_ms, end_ms - start_ms, audio)
    if not ok:
        out.unlink(missing_ok=True)
        log.info("clip %s failed: %s", out.name, err)
        return jsonify(error="ffmpeg could not copy this file's streams into "
                             f"{ext} (no re-encode in v1)"), 500

    dur_s, _, _ = library_mod.ffprobe_info(out)
    return jsonify(
        ok=True,
        name=out.name,
        relpath=_relpath_of(out),
        path=str(out),
        container=ext.lstrip("."),
        video=video,
        durationMs=int(round(dur_s * 1000)) if dur_s else None,
        bytes=out.stat().st_size,
    )


# --- file management -----------------------------------------------------------


def _rename_error(name, target):
    """Android RenameSupport.validationError plus the rules a server
    must enforce: a bare name that keeps the file visible and keeps its
    extension (the dialog shows the extension as a fixed suffix)."""
    if not name:
        return "Name cannot be empty"
    if "/" in name or "\\" in name or "\x00" in name:
        return "A name cannot contain '/'"
    if name in (".", "..") or name.startswith("."):
        return "Name cannot start with '.' (it would be hidden)"
    if Path(name).suffix.lower() != target.suffix.lower():
        return f"The extension stays {target.suffix}"
    return None


@bp.route("/api/rename", methods=["POST"])
def api_rename():
    """Body: {relpath, name}: rename ONE file inside its folder. Like
    the Android Folders tab the history doc is not re-keyed: progress
    is tied to the path, so a renamed video starts fresh everywhere."""
    body = request.get_json(force=True, silent=True) or {}
    rel = body.get("relpath") or ""
    target = _safe_media_path(rel)
    if target is None:
        return jsonify(error="video not found"), 404
    name = str(body.get("name") or "").strip()
    error = _rename_error(name, target)
    if error:
        return jsonify(error=error), 400
    dest = target.with_name(name)
    if dest.exists() or dest.is_symlink():
        return jsonify(error="A file with that name already exists"), 409
    try:
        os.rename(target, dest)
    except OSError as exc:
        return jsonify(error=f"Could not rename: {exc}"), 500
    library_mod.forget(_relpath_of(target))
    return jsonify(ok=True, relpath=_relpath_of(dest), name=dest.name)


@bp.route("/api/delete", methods=["POST"])
def api_delete():
    """Body: {relpaths: [...]}: permanently delete media files from the
    library (the phone's file sync then removes them from the phone).
    Every path is validated before anything is removed."""
    body = request.get_json(force=True, silent=True) or {}
    rels = body.get("relpaths")
    if isinstance(rels, str):
        rels = [rels]
    if not isinstance(rels, list) or not rels:
        return jsonify(error="relpaths must be a non-empty list"), 400
    targets, seen = [], set()
    for rel in rels:
        if not isinstance(rel, str) or rel in seen:
            continue
        target = _safe_media_path(rel)
        if target is None:
            return jsonify(error=f"video not found: {rel}"), 404
        seen.add(rel)
        targets.append((rel, target))
    deleted, errors = [], []
    for rel, target in targets:
        try:
            target.unlink()
            library_mod.forget(rel)
            deleted.append(rel)
        except OSError as exc:
            errors.append({"relpath": rel, "error": str(exc)})
    if errors:
        return jsonify(ok=False, deleted=deleted, errors=errors), 500
    return jsonify(ok=True, deleted=deleted)


# --- app API (selective downloads) -------------------------------------------
#
# The Android app cannot do the browser SSO login the web UI sits
# behind, so these endpoints carry their own auth: HTTP Basic with the
# scoped CouchDB sync credentials the app already stores on device,
# validated server-side against CouchDB (couch.validate_user). Only
# the usernames in MOVIES_APP_USERS (default: the Android app user)
# are accepted, so another app scoped user cannot delete videos. The
# host exempts /api/app/* from SSO at the proxy; everything else on
# this blueprint still relies on that SSO.
#
# Contract (also in README):
#   GET  /api/app/catalog            every video: relpath, size,
#                                    durationMs, thumb availability
#   GET  /api/app/thumb?path=<rel>   thumbnail JPEG, or 404 with
#                                    Retry-After while it generates
#   GET  /api/app/download?path=<rel> file bytes, Range honored (206)
#   POST /api/app/delete {relpath}   delete from the library;
#                                    404 when already gone

APP_AUTH_CACHE_TTL = 60  # seconds a validated credential stays trusted
_app_auth_cache = {}     # sha256(user + password) -> expiry epoch
_app_auth_lock = threading.Lock()


def _app_users():
    raw = os.getenv("MOVIES_APP_USERS", "movie-player")
    return {u.strip() for u in raw.split(",") if u.strip()}


def _app_auth_error(message, status):
    resp = jsonify(error=message)
    resp.status_code = status
    if status == 401:
        resp.headers["WWW-Authenticate"] = "Basic realm=\"movie-player\""
    return resp


def app_auth(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        auth = request.authorization
        if auth is None or not auth.username or auth.password is None:
            return _app_auth_error("authentication required", 401)
        if auth.username not in _app_users():
            return _app_auth_error("invalid credentials", 401)
        key = hashlib.sha256(
            f"{auth.username}\x00{auth.password}".encode()).hexdigest()
        now = time.time()
        with _app_auth_lock:
            if _app_auth_cache.get(key, 0) > now:
                return view(*args, **kwargs)
        try:
            ok = couch_mod.validate_user(auth.username, auth.password)
        except Exception as exc:
            log.warning("app credential check unavailable: %s", exc)
            return _app_auth_error(
                "credential check unavailable, try again shortly", 503)
        if not ok:
            return _app_auth_error("invalid credentials", 401)
        with _app_auth_lock:
            _app_auth_cache[key] = now + APP_AUTH_CACHE_TTL
        return view(*args, **kwargs)
    return wrapped


@bp.route("/api/app/catalog")
@app_auth
def api_app_catalog():
    """The whole library for the app to browse and mirror deletions
    from. Durations come from the probe cache (the background worker
    fills gaps, counted in `probing`); `thumb` says a thumbnail is
    already generated, `thumbState` distinguishes generating from
    failed. Renames are a delete plus a new file; nothing here tracks
    identity across them."""
    try:
        catalog = library_mod.scan()
    except RuntimeError as exc:
        log.error("library unavailable: %s", exc)
        return jsonify(error=str(exc)), 503
    try:
        library_mod.ensure_worker(catalog)
    except Exception:
        log.exception("library worker start failed")
    movies = []
    for m in catalog["movies"]:
        state = library_mod.thumb_state(m)
        movies.append({
            "relpath": m["relpath"],
            "file": m["file"],
            "folder": m["folder"],
            "ext": m["ext"],
            "size": m["size"],
            "mtime": m["mtime"],
            "durationMs": m["durationMs"],
            "thumb": state == "cached",
            "thumbState": state,
        })
    return jsonify(
        generatedAt=int(time.time() * 1000),
        probing=catalog["probing"],
        movies=movies,
    )


@bp.route("/api/app/thumb")
@app_auth
def api_app_thumb():
    target = _safe_media_path(request.args.get("path", ""))
    if target is None:
        return jsonify(error="video not found"), 404
    movie = library_mod.movie_for_path(target)
    cached = library_mod.thumb_file(movie)
    if cached is None:
        cached = library_mod.ensure_thumb(movie, wait=False)
    if cached is None:
        resp = Response(status=404)
        resp.headers["Retry-After"] = "5"
        return resp
    return send_file(cached, conditional=True, max_age=0,
                     mimetype="image/jpeg")


@bp.route("/api/app/download")
@app_auth
def api_app_download():
    """File bytes for one video, every container the app plays (not
    just browser-playable ones). Range requests get 206 with the
    requested slice, so an interrupted download resumes from its
    byte offset."""
    target = _safe_media_path(request.args.get("path", ""))
    if target is None:
        return jsonify(error="video not found"), 404
    return send_file(target, conditional=True, max_age=0,
                     as_attachment=True, download_name=target.name)


def _app_delete_target(rel):
    """(target, error_response) for an app delete. A malformed or
    escaping relpath is a 400; a well-formed one with no file is a
    clean 404, so the app can treat an already-deleted file as done."""
    if (not isinstance(rel, str) or not rel
            or rel.startswith(("/", "\\")) or "\\" in rel or "\x00" in rel
            or any(p in ("", ".", "..") for p in PurePosixPath(rel).parts)
            or library_mod.ext_of(rel) not in library_mod.VIDEO_EXTS):
        return None, (jsonify(error=f"invalid relpath: {rel!r}"), 400)
    if library_mod.LIBRARY_DIR is None:
        return None, (jsonify(error="library not configured"), 503)
    root = library_mod.require_root().resolve()
    target = (root / rel).resolve()
    if root not in target.parents:
        return None, (jsonify(error=f"invalid relpath: {rel!r}"), 400)
    if not target.is_file():
        return None, (jsonify(error="video not found", relpath=rel), 404)
    return target, None


@bp.route("/api/app/delete", methods=["POST"])
@app_auth
def api_app_delete():
    """Body: {relpath}. The app Delete action means everywhere: the
    file leaves the server library, and other devices mirror the
    deletion from the next catalog. Path traversal is impossible
    (see _app_delete_target); a missing file is 404, not a crash."""
    body = request.get_json(force=True, silent=True) or {}
    rel = body.get("relpath") or ""
    target, error = _app_delete_target(rel)
    if error is not None:
        return error
    try:
        target.unlink()
    except OSError as exc:
        return jsonify(error=f"Could not delete: {exc}"), 500
    library_mod.forget(rel)
    return jsonify(ok=True, deleted=[rel])
