"""CouchDB client for the Movie Player web package.

A thin wrapper over CouchDB's REST API, carrying exactly the surface
sync.py uses (a session with credentials, the database URL builder,
and _all_docs). One deliberate rule, inherited from the web-tools
estate after the December 2026 CouchDB lockout incident: there are no
credential defaults here. The shared helper this was derived from
defaulted the user to the CouchDB admin, which let a test authenticate
to production CouchDB as the admin. This client reads its credentials
from the environment the host provides and refuses to construct
without them:

- MOVIES_COUCH_URL (default: the local CouchDB address)
- MOVIES_COUCH_USER (required)
- MOVIES_COUCH_PASSWORD (required)

The production user is scoped: a database member of the playback
history database only, never a server admin. The host passes the
values through its environment; see env.example for the shape.
"""

import os

import requests


def _get_url():
    return os.environ.get("MOVIES_COUCH_URL", "http://127.0.0.1:5984").rstrip("/")


def _get_auth():
    user = os.environ.get("MOVIES_COUCH_USER")
    password = os.environ.get("MOVIES_COUCH_PASSWORD")
    if not user or password is None:
        raise RuntimeError(
            "MOVIES_COUCH_USER and MOVIES_COUCH_PASSWORD "
            "must be set in the environment; this package has no "
            "credential defaults")
    return (user, password)


class CouchDB:
    """Minimal CouchDB client for the playback-history sync layer."""

    def __init__(self, db_name, url=None, auth=None):
        self.db_name = db_name
        self.url = (url or _get_url()).rstrip("/")
        self.auth = auth or _get_auth()
        self.session = requests.Session()
        self.session.auth = self.auth

    def _db_url(self, path=""):
        return f"{self.url}/{self.db_name}/{path}".rstrip("/")

    def all_docs(self, limit=10000):
        resp = self.session.get(
            self._db_url("_all_docs"),
            params={"include_docs": "true", "limit": limit},
        )
        resp.raise_for_status()
        return [
            row["doc"]
            for row in resp.json()["rows"]
            if "doc" in row and not row["doc"].get("_id", "").startswith("_design")
        ]


def validate_user(name, password, url=None):
    """True when CouchDB accepts these credentials for this user.

    The Android app already stores scoped CouchDB sync credentials on
    device; the app-facing download API reuses them as HTTP Basic auth
    and validates them here against CouchDB itself, so no second
    secret exists to enter or store. Raises requests.RequestException
    when CouchDB cannot be reached, so callers can tell "bad
    credentials" (False) from "cannot check right now".
    """
    resp = requests.post(
        f"{(url or _get_url())}/_session",
        json={"name": name, "password": password},
        timeout=10,
    )
    if resp.status_code == 200:
        return resp.json().get("name") == name
    if resp.status_code in (400, 401):
        return False
    resp.raise_for_status()
    return False
