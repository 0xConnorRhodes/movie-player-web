"""Movie Player web: a Flask blueprint package.

The web half of the Android Movie Player app, on the same
media-playback_history CouchDB contract (one doc per video keyed by
its relpath under the library root; see sync.py). The shared
web-tools host mounts it by calling
movie_player_web.register(host_app, url_prefix), or by registering
movie_player_web.bp itself with that url_prefix.
"""

from .blueprint import VERSION, bp, register

__all__ = ["VERSION", "bp", "register"]
