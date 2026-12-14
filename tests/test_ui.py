import importlib.util
import subprocess
from pathlib import Path

APP_DIR = Path(importlib.util.find_spec("movie_player_web").origin).parent


def read(name):
    return (APP_DIR / name).read_text()


def test_js_syntax():
    r = subprocess.run(["node", "--check", str(APP_DIR / "static/movies.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_css_follows_system_theme():
    css = read("static/movies.css")
    assert "@media (prefers-color-scheme: light)" in css
    light = css.split("@media (prefers-color-scheme: light)", 1)[1]
    # Light palette is a real light palette, not the dark one restated.
    assert "--bg:#f4f4f8" in light and "--text:#1b1b26" in light and "--surface:#fff" in light
    dark = css.split("@media (prefers-color-scheme: light)", 1)[0]
    assert "--bg:#0f1117" in dark and "--text:#e4e6ed" in dark
    html = read("templates/movies.html")
    assert '<meta name="color-scheme" content="light dark">' in html


def test_relative_urls_and_hash_routing_only():
    # The vhost rewrites onto the dispatcher mount: an absolute path or a
    # url_for here 404s (or 403s at Authelia).
    for name in ("static/movies.js", "templates/movies.html"):
        text = read(name)
        assert 'fetch("/' not in text and "fetch('/" not in text
        assert "url_for" not in text
        assert "http://" not in text and "https://" not in text
    html = read("templates/movies.html")
    assert 'href="static/movies.css"' in html and 'src="static/movies.js"' in html
    assert 'href="static/favicon.svg"' in html
    js = read("static/movies.js")
    assert "location.hash" in js and '"api/state"' in js


def test_sync_contract_in_the_client():
    js = read("static/movies.js")
    # Every 5 seconds while playing, and immediately on pause/seek/finish.
    assert "const WRITE_INTERVAL_MS = 5000;" in js
    for kind in ("pause", "seek", "stop"):
        assert f'writeProgress("{kind}")' in js
    # Snapshots only on seek and pause like the other clients... and the
    # stop at the end, which is the phone's pushNow pairing.
    assert "RESUME_MIN_MS = 1000;" in js and "ENDED_TOLERANCE_MS = 5000;" in js
    # One progress endpoint that takes the kind; no second history call.
    assert js.count("api/progress") == 1 and "api/history\"" not in js.replace("api/history?path=", "")
    assert "const finished = !!video.ended;" in js  # finished is the computed value


def test_resume_and_start_over():
    js = read("static/movies.js")
    assert "h.positionMs > RESUME_MIN_MS && h.positionMs < durMs - ENDED_TOLERANCE_MS" in js
    # The resume seek is the code's own (target time recorded, so its
    # seeked event writes nothing).
    assert "P.seekTarget = h.positionMs / 1000;\n      video.currentTime = P.seekTarget;" in js
    # A finished movie starts over and the local flag clears.
    assert "{ finished: false, positionMs: 0 }" in js


def test_browse_rows_are_a_list_with_progress_finished_and_not_playable():
    js = read("static/movies.js")
    assert "Not playable on web" in js
    assert '>Finished</span>' in js
    assert 'class="bar"' in js
    assert "Continue Watching" in js and "Recents" in js
    css = read("static/movies.css")
    assert ".card" not in css and ".grid{" not in css  # rows, never a poster grid
    # A non-playable row never opens the player.
    assert 'if (!m.playable) { toast("Not playable on web"); return; }' in js


def test_bulk_selection_bar_disables_rename_for_more_than_one():
    js = read("static/movies.js")
    assert '$("#bulk-rename").disabled = n !== 1;' in js
    assert 'data-act="sel"' in js and 'id="bulk"' in read("templates/movies.html")


def test_delete_confirmation_names_the_files_and_warns_about_sync():
    js = read("static/movies.js")
    assert "Delete this file?" in js and "files?" in js
    assert "from the server and, through sync, from your phone." in js
    assert 'class="file-list"' in js and "btn danger" in js


def test_player_has_speed_previous_positions_up_next_and_clip():
    js = read("static/movies.js")
    assert "Previous Positions" in js
    assert "Up Next" in js and "Autoplay" in js
    assert "video.playbackRate" in js and "SPEEDS = [1, 1.25, 1.5, 1.75, 2]" in js
    assert "Save clip" in js and "Set start here" in js and "Set end here" in js and "Preview" in js
    assert 'id="tl-a"' in js and 'id="tl-b"' in js and "Length" in js
    assert "api/clip" in js


def test_player_has_the_standard_browser_controls():
    # The settled design: standard browser video controls (seek bar, time
    # readout, play/pause) plus the app's own speed, Previous Positions and
    # Up Next. They are a closed UA shadow root, so a headless screenshot
    # shows them only on hover or pause: pin the attribute here.
    html = read("templates/movies.html")
    assert '<video id="video" controls preload="metadata" playsinline></video>' in html
    js = read("static/movies.js")
    # A native scrubber drag completes several seeks: one write once it settles.
    assert 'P.seekTimer = setTimeout(() => writeProgress("seek"), 400);' in js
    assert "clearTimeout(P.seekTimer);" in js


def test_spacebar_toggles_playback():
    js = read("static/movies.js")
    assert 'addEventListener("keydown"' in js
    assert 'e.code !== "Space"' in js
    assert "isContentEditable" in js
    assert 'tag === "textarea"' in js and 'tag === "select"' in js and 'tag === "input"' in js
    assert "e.preventDefault()" in js


def test_no_credentials_or_transcoding_in_the_browser():
    js = read("static/movies.js")
    assert "COUCH" not in js and "password" not in js.lower()
    assert "hls" not in js.lower() and "m3u8" not in js
