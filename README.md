# Movie Player web

The web half of the Android Movie Player: a Flask app that browses a
video library on disk, streams videos with HTTP Range, cuts clips
server-side with ffmpeg (stream copy), renames and deletes library
files, and reads/writes playback positions to a CouchDB database so
the phone, the web player, and mpv all resume where you left off.

It ships as a Flask blueprint package for a shared web-tools host: the
host calls `movie_player_web.register(app, url_prefix)` and serves the
tool at that prefix behind its own SSO. The browser never sees CouchDB;
all database access is server-side.

## Configuration

Everything site-specific comes from the environment the host
provides; the package has no built-in addresses, users, or
credentials, and the library root is required (the app fails clearly
without it). `env.example` shows the shape:

- `MOVIES_LIBRARY_DIR` (required): the video library root. A file's
  path under this root is the `relpath` that keys its playback doc.
- `MOVIES_COUCH_USER`, `MOVIES_COUCH_PASSWORD` (required): CouchDB
  credentials. Use a scoped user that is a member of the playback
  history database only, never a server admin.
- `MOVIES_COUCH_URL` (optional, default the local CouchDB address).
- `MOVIES_DB` (optional, default `media-playback_history`).
- `MOVIES_STATE_DIR` (optional, default `~/.local/state/movies-web`):
  where the probe cache and generated thumbnails live.

## The sync contract

One document per video, id `rp-<md5(relpath)>`, carrying position,
duration, speed, finished flag, device, updatedAt, and a capped list
of seek/pause/stop snapshots. Docs are found by `relpath` (newest
`updatedAt` wins), updated in place, and writes retry once on a 409;
document ids never travel in a URL path. `finished` is always written
as the computed value, so rewatches clear it. The Android app and an
mpv script write the same documents.

## Development

```
uv run pytest
```

The tests are hermetic: a fake CouchDB with real conflict behavior
(it refuses any document id in a URL path), ffmpeg/ffprobe stubs, and
a disposable library root. No test touches a real CouchDB or holds a
production credential; `scripts/bin/run-checks` fails any test code
that references one.

## Deployment on the estate

The shared web-tools host runs the package from a dedicated serving
clone (never edited by hand) that a per-minute timer fast-forwards,
so a push to `main` deploys on the next timer tick with no version
bump. The host provides the configuration values; see `env.example`.

## License

MIT.
