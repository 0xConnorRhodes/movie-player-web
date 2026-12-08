"""Regression (pods/music/audiobooks learning, 2026-11-28): the
dispatcher mounts every flask app in one process, and those three also
ship a sync.py (audiobooks a library.py too). Movies must bind its own
siblings even when foreign modules already own the bare names.
"""

import importlib.util
import sys
import types
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


def _load_movies_app():
    spec = importlib.util.spec_from_file_location(
        "movies_app_isolation_test", APP_DIR / "app.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_movies_binds_its_own_siblings_despite_foreign_modules(monkeypatch):
    for name in ("sync", "library"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    mod = _load_movies_app()
    assert Path(mod.sync_mod.__file__).resolve() == (APP_DIR / "sync.py").resolve()
    assert Path(mod.library_mod.__file__).resolve() == (APP_DIR / "library.py").resolve()
    for attr in ("write_progress", "append_snapshot", "get_history", "get_one"):
        assert hasattr(mod.sync_mod, attr), attr
    assert mod.library_mod.is_video("a.mp4")
    assert mod.DB_NAME == "media-playback_history"


def test_api_progress_lands_in_couch_despite_foreign_sync(monkeypatch, store, tmp_path):
    from conftest import FakeDB, build_library, rp

    monkeypatch.setitem(sys.modules, "sync", types.ModuleType("sync"))
    monkeypatch.setitem(sys.modules, "library", types.ModuleType("library"))
    mod = _load_movies_app()
    lib = tmp_path / "lib"
    build_library(lib)
    real_root = mod.library_mod.LIBRARY_DIR
    mod.library_mod.set_root(lib)
    monkeypatch.setattr(mod.library_mod, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(mod.library_mod, "ensure_worker", lambda catalog: None)
    fake = FakeDB(store)
    monkeypatch.setattr(mod, "_db", lambda: fake)
    mod.app.config["TESTING"] = True
    client = mod.app.test_client()
    resp = client.post(
        "/api/progress",
        json={"relpath": "Show/EP1.mp4", "positionMs": 424242, "speed": 2,
              "durationMs": 1400000, "finished": False, "kind": "pause"},
    )
    mod.library_mod.set_root(real_root)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    doc = store[rp("Show/EP1.mp4")]
    assert doc["positionMs"] == 424242 and doc["device"] == "movies-web"
    assert doc["snapshots"][0]["kind"] == "pause"
    # The Android read path: same doc, same relpath key.
    assert mod.sync_mod.get_one(fake, "Show/EP1.mp4")["positionMs"] == 424242
