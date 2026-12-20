"""Folder browsing: the home page lists the library's top-level folders
and nothing from inside them; a folder page lists that folder's
subfolders and its own videos, never the videos deeper down, with a
breadcrumb and a back arrow up.

The behavior lives in static/movies.js, so these tests render the real
script in Node over the real /api/state (the Flask test client serving
a disposable nested library through the fake CouchDB), through
browse_harness.mjs, and read the markup it wrote.
"""

import importlib.util
import json
import subprocess
from pathlib import Path

import flask
import pytest

import movie_player_web.blueprint as app_module
from conftest import FakeDB, build_nested_library, history_doc

APP_DIR = Path(importlib.util.find_spec("movie_player_web").origin).parent
JS = APP_DIR / "static/movies.js"
HARNESS = Path(__file__).parent / "browse_harness.mjs"

SEASON, SPECIALS = "Show/Season 1", "Show/Season 1/Specials"
# Folder links carry the whole relpath as one encoded component.
F = lambda rel: "#/folder/" + rel.replace("/", "%2F").replace(" ", "%20")


@pytest.fixture
def browse_store():
    """Two docs whose files exist in the nested library: one in progress
    (Continue Watching and Recents), one finished on another client."""
    docs = [
        history_doc("Show/EP1.mp4", 600000, 1400000, speed=2,
                    updated="2026-11-30T17:00:00.000Z"),
        history_doc("Other/clip.webm", 20000, 20000, finished=True,
                    updated="2026-12-01T10:00:00+00:00", device="mpv"),
    ]
    return {d["_id"]: d for d in docs}


@pytest.fixture
def client(browse_store, tmp_path, monkeypatch):
    real_root = app_module.library_mod.LIBRARY_DIR
    root = tmp_path / "lib"
    build_nested_library(root)
    app_module.library_mod.set_root(root)
    monkeypatch.setattr(app_module.library_mod, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(app_module.library_mod, "ensure_worker", lambda catalog: None)
    fake = FakeDB(browse_store)
    monkeypatch.setattr(app_module, "_db", lambda: fake)
    app = flask.Flask(__name__)
    app.config["TESTING"] = True
    app_module.register(app, "")
    with app.test_client() as c:
        yield c
    app_module.library_mod.set_root(real_root)


def render(client, *steps):
    """Run the steps through the frontend, in order, and return the
    markup of #app after each one, keyed by step label."""
    state = client.get("/api/state").get_json()
    steps = [{"hash": s} if isinstance(s, str) else dict(s) for s in steps]
    r = subprocess.run(["node", str(HARNESS), str(JS), json.dumps(steps)],
                       input=json.dumps(state), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["errors"] == [], out["errors"]
    assert out["fetches"] == ["api/state"], out["fetches"]
    return out["renders"]


def rows(html):
    import re
    return re.findall(r'class="row[^"]*" data-rel="([^"]+)"', html)


def hrefs(html):
    import re
    return re.findall(r'href="(#[^"]*)"', html)


# --- the API the browse pages render from -------------------------------------


def test_state_carries_the_nested_tree_with_counts(client):
    data = client.get("/api/state").get_json()
    assert [f["name"] for f in data["folders"]] == ["Empty", "OnlySubs", "Other", "Show", ""]
    by = {f["relpath"]: f for f in data["folders"]}
    assert by["Empty"] == {"relpath": "Empty", "name": "Empty", "subfolders": [], "files": [], "count": 0}
    assert by["OnlySubs"]["count"] == 1 and by["OnlySubs"]["files"] == []
    show = by["Show"]
    assert [s["relpath"] for s in show["subfolders"]] == ["Show/Extras", SEASON]
    assert show["files"] == ["Show/EP1.mp4", "Show/Movie.mkv"] and show["count"] == 5
    season = show["subfolders"][1]
    assert season["files"] == [SEASON + "/EP2.mp4", SEASON + "/EP3.mp4"] and season["count"] == 3
    assert [s["relpath"] for s in season["subfolders"]] == [SPECIALS]
    assert season["subfolders"][0]["files"] == [SPECIALS + "/SP1.mp4"]
    # Loose root videos: a nameless entry listed last with the same shape
    # as every folder (the missing subfolders key once broke the page).
    assert by[""]["files"] == ["Loose.mp4", "Loose2.mp4"] and by[""]["subfolders"] == []
    assert by[""]["count"] == 2 and len(data["movies"]) == 9


# --- home ------------------------------------------------------------------------


def test_home_lists_top_level_folders_and_no_videos_from_inside_them(client):
    home = render(client, "#/")["#/"]
    assert home.index("Continue Watching") < home.index("Recents") < home.index("Folders")
    # Only the in-progress video is a row on the home page (Continue
    # Watching and Recents); the finished one is not in Recents, and
    # nothing from inside a folder shows.
    assert rows(home) == ["Show/EP1.mp4", "Show/EP1.mp4"]
    assert "Folders <span class=\"cnt\">5</span>" in home
    assert hrefs(home) == ["#/folder/Empty", "#/folder/OnlySubs", "#/folder/Other", "#/folder/Show", "#/folder/"]
    assert 'data-rel="Show/Season 1/EP2.mp4"' not in home and "SP1" not in home
    assert "EP2" not in home and "Loose2" not in home
    # Each row names the folder and says what it holds.
    for fragment in ('<span class="fn">Show</span><span class="fc">5 videos, 2 subfolders</span>',
                     '<span class="fn">OnlySubs</span><span class="fc">1 video, 1 subfolder</span>',
                     '<span class="fn">Other</span><span class="fc">1 video</span>',
                     '<span class="fn">Empty</span><span class="fc">empty</span>',
                     '<span class="fn">Loose files</span><span class="fc">2 videos</span>'):
        assert fragment in home, fragment
    # An empty folder's row is muted but keeps the row layout: the
    # centered .empty style is the empty-state paragraph's, not a row's.
    assert 'class="frow is-empty" href="#/folder/Empty"' in home and "frow empty" not in home
    css = (APP_DIR / "static/movies.css").read_text()
    assert ".frow.is-empty .fn{color:var(--muted)}" in css and ".frow.empty" not in css
    assert 'id="back"' not in home and "crumbs" not in home


def test_search_still_spans_the_whole_library(client):
    results = render(client, "#/", {"type": "ep", "label": "results"})["results"]
    assert results.index("Results <span class=\"cnt\">3</span>") >= 0
    assert rows(results) == ["Show/EP1.mp4", SEASON + "/EP2.mp4", SEASON + "/EP3.mp4"]
    assert "Continue Watching" not in results and "Folders" not in results


# --- folder pages ----------------------------------------------------------------


def test_folder_page_lists_its_subfolders_and_own_videos_only(client):
    show = render(client, "#/folder/Show")["#/folder/Show"]
    assert hrefs(show) == ["#/", F("Show/Extras"), F(SEASON)]
    assert rows(show) == ["Show/EP1.mp4", "Show/Movie.mkv"]
    assert "SP1" not in show and "EP2" not in show and "Loose" not in show
    assert '<nav class="crumbs" aria-label="Breadcrumb"><a href="#/">Movies</a>' in show
    assert '<span class="sep">&#8250;</span><span class="cur">Show</span><span class="cnt">5 videos, 2 subfolders</span></nav>' in show
    assert 'id="back" aria-label="Back" data-up="#/"' in show
    assert "Continue Watching" not in show and "Recents" not in show


def test_subfolder_page_drills_down_and_links_back_up(client):
    pages = render(client, "#/folder/Show", {"hash": "#/folder/Show/Season%201", "label": "season"},
                   {"hash": "#/folder/Show/Season%201/Specials", "label": "specials"})
    season = pages["season"]
    assert hrefs(season) == ["#/", F("Show"), F(SPECIALS)]
    assert rows(season) == [SEASON + "/EP2.mp4", SEASON + "/EP3.mp4"]
    assert "SP1" not in season and 'data-rel="Show/EP1.mp4"' not in season
    assert f'<a href="{F("Show")}">Show</a><span class="sep">&#8250;</span><span class="cur">Season 1</span><span class="cnt">3 videos, 1 subfolder</span>' in season
    assert f'id="back" aria-label="Back" data-up="{F("Show")}"' in season
    specials = pages["specials"]
    assert rows(specials) == [SPECIALS + "/SP1.mp4"] and hrefs(specials) == ["#/", F("Show"), F(SEASON)]
    assert f'<a href="{F(SEASON)}">Season 1</a><span class="sep">&#8250;</span><span class="cur">Specials</span><span class="cnt">1 video</span>' in specials
    assert f'id="back" aria-label="Back" data-up="{F(SEASON)}"' in specials
    # Every crumb and the back arrow land on a page that renders.
    up = render(client, F(SEASON), {"hash": F("Show"), "label": "show"},
                {"hash": "#/", "label": "home"}, {"hash": "#/folder/Nope", "label": "nope"})
    assert '<span class="cur">Show</span>' in up["show"] and 'class="frow' in up["home"]
    assert "Folder not found." in up["nope"] and 'data-up="#/"' in up["nope"]


def test_loose_root_videos_stay_reachable(client):
    pages = render(client, "#/", {"hash": "#/folder/", "label": "loose"})
    assert '<a class="frow" href="#/folder/"><span class="fi">&#128193;</span><span class="fn">Loose files</span><span class="fc">2 videos</span>' in pages["#/"]
    loose = pages["loose"]
    assert rows(loose) == ["Loose.mp4", "Loose2.mp4"] and hrefs(loose) == ["#/"]
    assert '<a href="#/">Movies</a><span class="sep">&#8250;</span><span class="cur">Loose files</span><span class="cnt">2 videos</span>' in loose
    assert 'data-up="#/"' in loose and "Folder not found" not in loose


def test_empty_and_subfolder_only_folders_render(client):
    pages = render(client, "#/folder/Empty", {"hash": F("Show/Extras"), "label": "extras"},
                   {"hash": "#/folder/OnlySubs", "label": "onlysubs"})
    empty, extras = pages["#/folder/Empty"], pages["extras"]
    assert rows(empty) == [] and hrefs(empty) == ["#/"] and "Empty folder" in empty
    assert '<span class="cur">Empty</span><span class="cnt">empty</span>' in empty and 'data-up="#/"' in empty
    assert rows(extras) == [] and hrefs(extras) == ["#/", F("Show")] and "Empty folder" in extras
    assert f'<a href="{F("Show")}">Show</a><span class="sep">&#8250;</span><span class="cur">Extras</span><span class="cnt">empty</span>' in extras
    assert f'id="back" aria-label="Back" data-up="{F("Show")}"' in extras
    only = pages["onlysubs"]
    assert hrefs(only) == ["#/", F("OnlySubs/Sub")] and rows(only) == []
    assert '<span class="fn">Sub</span><span class="fc">1 video</span>' in only and "Empty folder" not in only


def test_search_typed_on_a_folder_page_goes_to_the_home_results(client):
    pages = render(client, "#/folder/Show", {"type": "loose", "label": "typed"})
    assert rows(pages["typed"]) == ["Loose.mp4", "Loose2.mp4"]
    assert "Results <span class=\"cnt\">2</span>" in pages["typed"] and "crumbs" not in pages["typed"]


def test_finished_stays_findable_in_search_and_folder(client):
    results = render(client, "#/", {"type": "clip", "label": "results"})["results"]
    assert rows(results) == ["Other/clip.webm"]
    assert "Finished" in results
    folder = render(client, "#/folder/Other")["#/folder/Other"]
    assert rows(folder) == ["Other/clip.webm"]
