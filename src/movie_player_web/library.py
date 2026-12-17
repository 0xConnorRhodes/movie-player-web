"""Library scanning for the Movie Player web app.

The catalog is the video library on disk: MOVIES_LIBRARY_DIR, the
configured library root (required; the package ships no default and
refuses to scan without it), the same folder the Android Movie Player
browses, so a file's path under that root is the relpath that keys its
media-playback_history doc on every device. Listing rules are the
Android app's FolderListing: hidden names (leading dot) are skipped,
only Android MediaSupport's video extensions are media, folders sort
before files and each group sorts by name.lowercase() (the plain sort
Android uses, so browse and autoplay order here are the folder's
displayed order there). A "Clips" subfolder next to a video is just a
folder (the Android clip destination).

Only mp4 and webm play in a browser without transcoding or remuxing
(none in v1); every other listed format is marked not playable.

Durations and the video codec come from ffprobe, cached in
.web-durations.json inside the library root (the retired PWA's cache
format, reused like audiobooks/library.py so the first scan is warm).
A cold probe costs ~0.6 s per file on this disk, so the scan never
probes inline: files without a valid cache entry are listed with no
duration and a background worker fills them in, then generates one
thumbnail per file (ffmpeg, cached under the state dir like the music
web app's extracted art).
"""

import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

# MediaSupport.kt VIDEO set in the android-movie-player repo (split out of Forge 2026-12-11).
VIDEO_EXTS = {"mp4", "mkv", "webm", "avi", "mov", "flv", "ts", "m4v", "3gp",
             "mpeg", "mpg", "ogv"}
# Browser-native containers. No transcoding or remuxing in v1.
PLAYABLE_EXTS = {"mp4", "webm"}

CLIPS_DIRNAME = "Clips"
DURATIONS_NAME = ".web-durations.json"
THUMB_WIDTH = 320
PROBE_TIMEOUT = 120
THUMB_TIMEOUT = 120
# A thumbnail failure is remembered for this long, then tried again: a
# transient cause (a half-synced file, a busy disk) must not cost the
# file its thumbnail forever.
THUMB_MARKER_TTL = 24 * 3600

# The library root is required configuration, never a default: the
# app fails clearly (RuntimeError from require_root, a 503 from the
# state route) until the host sets MOVIES_LIBRARY_DIR. See env.example
# for the shape of the environment.
LIBRARY_DIR = (
    Path(os.environ["MOVIES_LIBRARY_DIR"])
    if os.environ.get("MOVIES_LIBRARY_DIR") else None
)
STATE_DIR = Path(os.environ.get("MOVIES_STATE_DIR", Path.home() / ".local/state/movies-web"))
# ffmpeg/ffprobe come from the host service's PATH; resolved here once
# at import.
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

_cache_lock = threading.Lock()      # probe cache dict + its file
_cache = None                        # relpath -> {size, mtime, dur, v}
_worker_lock = threading.Lock()     # one background worker at a time
_queue_lock = threading.Lock()
_queue = []                         # [(priority, seq, kind, relpath)] pending jobs
_queued = set()                     # (kind, relpath) in _queue or in flight
_inflight = 0
_worker_thread = None
_thumb_locks = {}                   # thumb key -> Lock
_thumb_locks_lock = threading.Lock()
_ffmpeg_slots = threading.BoundedSemaphore(2)  # ffmpeg procs at once, whole process


# --- names --------------------------------------------------------------------


def require_root():
    """The configured library root, or a clear failure. Nothing may
    silently run against a default location."""
    if LIBRARY_DIR is None:
        raise RuntimeError(
            "MOVIES_LIBRARY_DIR is not set: the library root is required "
            "configuration and this package ships no default (see env.example)")
    return LIBRARY_DIR


def ext_of(name):
    """Lowercased extension, "" when none (MediaSupport.isVideo rule)."""
    i = name.rfind(".")
    if i < 0 or i == len(name) - 1:
        return ""
    return name[i + 1:].lower()


def is_video(name):
    return ext_of(name) in VIDEO_EXTS


def is_playable(name):
    return ext_of(name) in PLAYABLE_EXTS


# --- probe cache --------------------------------------------------------------

def probe_cache_path(root=None):
    return Path(root or LIBRARY_DIR) / DURATIONS_NAME


def _load_cache():
    global _cache
    with _cache_lock:
        if _cache is None:
            _cache = read_cache_file(LIBRARY_DIR)
        return _cache


def read_cache_file(root):
    try:
        with open(probe_cache_path(root)) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cache):
    try:
        path = probe_cache_path(LIBRARY_DIR)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(DURATIONS_NAME + ".tmp")
        with open(tmp, "w") as f:
            json.dump(cache, f)
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("could not save %s: %s", DURATIONS_NAME, exc)


def _cache_entry_valid(entry, size, mtime):
    return (
        isinstance(entry, dict)
        and entry.get("size") == size
        and entry.get("mtime") == mtime
    )


def ffprobe_info(path):
    """(duration seconds, video codec, audio codec) from ffprobe; Nones
    when unavailable."""
    if not FFPROBE:
        return None, None, None
    try:
        proc = subprocess.run(
            [FFPROBE, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT, check=True,
        )
        info = json.loads(proc.stdout)
    except (subprocess.SubprocessError, ValueError) as exc:
        log.info("ffprobe failed for %s: %s", path, exc)
        return None, None, None
    return parse_probe(info)


def parse_probe(info):
    """ffprobe -show_format -show_streams JSON -> (durationSec, video
    codec, audio codec). The container duration wins; a video stream's
    own duration is the fallback (raw streams carry none at the format
    level). Codec is the first stream of each type, or None."""
    dur = None
    video = audio = None
    try:
        dur = float(info["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        pass
    for stream in info.get("streams", []):
        kind = stream.get("codec_type")
        if kind == "video" and video is None:
            video = stream.get("codec_name")
        if kind == "audio" and audio is None:
            audio = stream.get("codec_name")
        if kind == "video" and dur is None:
            try:
                dur = float(stream.get("duration"))
            except (TypeError, ValueError):
                pass
    if dur is not None and not dur > 0:
        dur = None
    return dur, video, audio


def _record_probe(cache, relpath, size, mtime, dur, video):
    entry = {"size": size, "mtime": mtime, "dur": dur, "v": video}
    with _cache_lock:
        cache[relpath] = entry
        _save_cache(cache)
    return entry


def forget(relpath):
    """Drop the cache entry for a renamed or deleted file."""
    cache = _load_cache()
    with _cache_lock:
        if cache.pop(relpath, None) is not None:
            _save_cache(cache)


def set_root(root):
    """Point the scanner at another library root (tests) and reset the
    in-memory cache. None restores the unset state (tests run without
    the environment's root so they can never touch it)."""
    global LIBRARY_DIR, _cache
    with _cache_lock:
        LIBRARY_DIR = Path(root) if root is not None else None
        _cache = None


# --- thumbnails ---------------------------------------------------------------


def thumb_key(relpath, size, mtime):
    raw = f"{relpath}\t{size}\t{mtime}"
    return hashlib.sha1(raw.encode()).hexdigest()[:24]


def thumb_dir():
    return STATE_DIR / "thumbs"


def thumb_file(movie):
    """Path of an already-generated thumbnail, else None (never generates)."""
    out = thumb_dir() / (thumb_key(movie["relpath"], movie["size"], movie["mtime"]) + ".jpg")
    return out if out.is_file() else None


def _marker_fresh(marker):
    try:
        return (time.time() - marker.stat().st_mtime) < THUMB_MARKER_TTL
    except OSError:
        return False


def thumb_state(movie):
    """'cached', 'failed' (a fresh failure marker), or 'missing'."""
    key = thumb_key(movie["relpath"], movie["size"], movie["mtime"])
    if (thumb_dir() / (key + ".jpg")).is_file():
        return "cached"
    if _marker_fresh(thumb_dir() / (key + ".none")):
        return "failed"
    return "missing"


def _thumb_seeks(movie):
    """Where to grab the frame, in order of preference. ~10% in when the
    duration is known (past any intro black, representative); otherwise
    guesses that also work for a clip a few seconds long. A seek past
    the end yields no frame at all, so short files need the fallbacks."""
    dur_s = (movie.get("durationMs") or 0) / 1000
    if dur_s:
        first = min(max(1.0, dur_s * 0.10), 600.0)
        candidates = [first, dur_s / 2, 1.0, 0.0]
    else:
        candidates = [10.0, 1.0, 0.0]
    out = []
    for c in candidates:
        if c not in out:
            out.append(c)
    return out


def ensure_thumb(movie, wait=True):
    """Cached thumbnail path, generating it with ffmpeg on a miss.

    None when the file has no decodable frame at any seek (a .none
    marker, valid for THUMB_MARKER_TTL, stops retry storms; the key
    includes size and mtime, so a replaced file gets a fresh key) or
    when both ffmpeg slots are busy and wait is False (the request path
    must not queue behind the background worker: a thread parked there
    is a stalled video stream).
    """
    key = thumb_key(movie["relpath"], movie["size"], movie["mtime"])
    out = thumb_dir() / (key + ".jpg")
    if out.is_file():
        return out
    marker = thumb_dir() / (key + ".none")
    if not FFMPEG or (marker.is_file() and _marker_fresh(marker)):
        return None
    with _thumb_locks_lock:
        lock = _thumb_locks.setdefault(key, threading.Lock())
    with lock:
        if out.is_file():
            return out
        if marker.is_file() and _marker_fresh(marker):
            return None
        if not _ffmpeg_slots.acquire(blocking=wait):
            return None
        try:
            return _make_thumb(movie, out, marker)
        finally:
            _ffmpeg_slots.release()


def _make_thumb(movie, out, marker):
    tmp = out.with_name(out.name + f".tmp{os.getpid()}")
    last_err = ""
    for seek in _thumb_seeks(movie):
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            # An input seek so a big file costs one keyframe read.
            cmd = [
                FFMPEG, "-y", "-v", "error", "-ss", f"{seek:.2f}",
                "-i", str(LIBRARY_DIR / movie["relpath"]),
                "-frames:v", "1", "-vf", f"scale={THUMB_WIDTH}:-2",
                "-q:v", "4", "-f", "mjpeg", str(tmp),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=THUMB_TIMEOUT)
            if proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                tmp.replace(out)
                marker.unlink(missing_ok=True)
                return out
            last_err = proc.stderr[-300:]
        except (subprocess.SubprocessError, OSError) as exc:
            last_err = str(exc)
    log.info("thumbnail failed for %s: %s", movie["relpath"], last_err)
    tmp.unlink(missing_ok=True)
    try:
        # Re-stamp the marker so the TTL counts from this failure.
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.unlink(missing_ok=True)
        marker.write_bytes(b"")
    except OSError:
        pass
    return None


# --- scanning -----------------------------------------------------------------


def _listdir(path):
    """Sorted (name.lowercase()) DirEntry list; hidden names skipped."""
    try:
        with os.scandir(path) as it:
            entries = [e for e in it if not e.name.startswith(".")]
    except OSError as exc:
        log.info("cannot list %s: %s", path, exc)
        return []
    return sorted(entries, key=lambda e: e.name.lower())


def _stat_is_file(entry):
    """(stat, is_regular_file) without following symlinks."""
    try:
        if not entry.is_file(follow_symlinks=False):
            return None, False
        return entry.stat(follow_symlinks=False), True
    except OSError:
        return None, False


def _movie(relpath, st, cache):
    entry = cache.get(relpath)
    valid = _cache_entry_valid(entry, st.st_size, st.st_mtime)
    dur = entry.get("dur") if valid else None
    video = entry.get("v") if valid else None
    return {
        "relpath": relpath,
        "file": relpath.rsplit("/", 1)[-1],
        "folder": relpath.rsplit("/", 1)[0] if "/" in relpath else "",
        "ext": ext_of(relpath),
        "playable": is_playable(relpath),
        "size": st.st_size,
        "mtime": int(st.st_mtime),
        "durationMs": int(round(dur * 1000)) if isinstance(dur, (int, float)) else None,
        "video": video,
        "probed": valid,
    }


def _scan_folder(path, rel, cache, movies):
    """Folder dict for `path` (relpath `rel`, "" at the root): subfolders
    first, then files, each by name.lowercase() (Android FolderListing)."""
    subfolders = []
    files = []
    for entry in _listdir(path):
        name = entry.name
        child_rel = f"{rel}/{name}" if rel else name
        if entry.is_dir(follow_symlinks=False):
            subfolders.append(_scan_folder(path / name, child_rel, cache, movies))
        elif is_video(name):
            st, is_file = _stat_is_file(entry)
            if not is_file:
                continue
            movies.append(_movie(child_rel, st, cache))
            files.append(child_rel)
    count = len(files) + sum(s["count"] for s in subfolders)
    return {
        "relpath": rel,
        "name": rel.rsplit("/", 1)[-1] if rel else "",
        "subfolders": subfolders,
        "files": files,
        "count": count,
    }


def movie_for_path(path):
    """Catalog record for one file inside the library (thumbnail
    keying on the request path)."""
    st = path.stat()
    rel = path.resolve().relative_to(require_root().resolve()).as_posix()
    return _movie(rel, st, _load_cache())


def _empty_root():
    return {"relpath": "", "name": "", "subfolders": [], "files": [], "count": 0}


def scan():
    """{folders, movies, probing}: the whole tree (the root must be
    configured).

    `folders` are the root's subfolders in displayed order; videos at
    the root itself hang off a nameless folder listed last. `movies` is
    flat, parents before children in walk order. `probing` counts the
    files whose duration is not cached yet (the background worker's
    first pass fills them in).
    """
    lib = require_root()
    cache = _load_cache()
    movies = []
    root = _scan_folder(lib, "", cache, movies) if lib.is_dir() else _empty_root()
    folders = list(root["subfolders"])
    if root["files"]:
        # Same shape as every other folder entry: the frontend iterates
        # f.subfolders unconditionally, and a root entry without the key
        # broke the home page the first time a loose root file appeared.
        # Its count is its own files, not the whole tree's.
        folders.append({**root, "subfolders": [], "count": len(root["files"])})
    return {
        "folders": folders,
        "movies": movies,
        "probing": sum(1 for m in movies if not m["probed"]),
    }


# --- background worker --------------------------------------------------------


def enqueue(catalog):
    """Queue uncached durations (all first: a probe is fast and the page
    shows durations), then missing thumbnails (playable before the
    rest: each is an ffmpeg seek on a big file). A file that already
    has its thumbnail is never queued again, so the queue empties and
    stays empty; a failed one comes back once its marker expires.
    Idempotent per (kind, relpath)."""
    jobs = [(0, "probe", m["relpath"]) for m in catalog["movies"] if not m["probed"]]
    jobs += [(1 if m["playable"] else 2, "thumb", m["relpath"])
             for m in catalog["movies"] if thumb_state(m) == "missing"]
    with _queue_lock:
        base = len(_queue)
        for i, (prio, kind, rel) in enumerate(jobs):
            if (kind, rel) not in _queued:
                _queued.add((kind, rel))
                _queue.append((prio, base + i, kind, rel))
        _queue.sort()
    return len(_queue) + _inflight


def pending():
    """Background jobs not finished yet (probe and thumbnails)."""
    with _queue_lock:
        return len(_queue) + _inflight


def ensure_worker(catalog):
    """Queue this catalog's jobs and make sure one daemon worker drains
    the queue. Safe to call on every state request."""
    enqueue(catalog)
    global _worker_thread
    with _worker_lock:
        alive = _worker_thread is not None and _worker_thread.is_alive()
        if not alive:
            _worker_thread = threading.Thread(
                target=_worker, name="movies-web-library", daemon=True)
            _worker_thread.start()


def _next_job():
    global _inflight
    with _queue_lock:
        if not _queue:
            return None
        _inflight += 1
        _prio, _seq, kind, rel = _queue.pop(0)
        return kind, rel


def _job_done(kind, rel):
    global _inflight
    with _queue_lock:
        _queued.discard((kind, rel))
        _inflight -= 1


def _worker():
    # Gentle on the disk: one job at a time, a pause between jobs.
    while True:
        job = _next_job()
        if job is None:
            return
        kind, rel = job
        try:
            _run_job(kind, rel)
        except Exception:  # one bad file must not stop the warm-up
            log.exception("library job failed: %s %s", kind, rel)
        finally:
            _job_done(kind, rel)
        time.sleep(0.5)


def _run_job(kind, rel):
    path = require_root() / rel
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode) or not is_video(rel):
        return
    cache = _load_cache()
    if kind == "probe":
        if not _cache_entry_valid(cache.get(rel), st.st_size, st.st_mtime):
            dur, video, _audio = ffprobe_info(path)
            _record_probe(cache, rel, st.st_size, st.st_mtime, dur, video)
        return
    ensure_thumb(_movie(rel, st, cache))
