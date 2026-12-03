"""The one client for the only outside hosts this service talks to: Google's OAuth and Calendar API.

The owner signs in once (`python3 -m merlin_desk google-login`): an installed-app flow with PKCE and a loopback
redirect; he opens the printed address in his browser and pastes the address he lands on. Only the refresh token is
kept (file `google-token` in the config directory, mode 600); access tokens live in memory.

Every request goes through `Google.call` to `https://www.googleapis.com` or `https://oauth2.googleapis.com` only,
without proxies and with a timeout. Errors become `GoogleError` with a German message that carries no token, body
or path; nothing here logs.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

HOSTS = ("oauth2.googleapis.com", "www.googleapis.com")
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"  # opened by the owner in his browser, never fetched here
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/calendar/v3"
# calendar.app.created: create the "Merlin" calendar and manage events only in calendars this app made.
# calendar.events.readonly: read the events of the owner's calendars. Nothing else.
SCOPES = ("https://www.googleapis.com/auth/calendar.app.created",
          "https://www.googleapis.com/auth/calendar.events.readonly")
TIMEOUT = 20
CLIENT_FILE = "google-client.json"
TOKEN_FILE = "google-token"

# method, url, headers, body, timeout -> status, body
Transport = Callable[[str, str, dict, "bytes | None", float], "tuple[int, bytes]"]


class GoogleError(Exception):
    """A failure with a German message that is safe to show to the owner or the agent."""


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, bytes]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in HOSTS:
        raise GoogleError("Unerlaubtes Ziel.")  # a programming error, never a user's input
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # no proxy from the environment
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError):
        raise GoogleError("Google ist gerade nicht erreichbar.") from None


@dataclass(frozen=True)
class Client:
    client_id: str
    client_secret: str


def load_client(path: Path) -> Client:
    """The OAuth client of a "Desktop app" as Google's JSON download has it ({"installed": {...}})."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise GoogleError("Die Google-Client-Datei fehlt oder ist kaputt.") from None
    section = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(section, dict):
        raise GoogleError("Die Google-Client-Datei ist keine Desktop-App.")
    client_id, client_secret = section.get("client_id"), section.get("client_secret")
    if not (isinstance(client_id, str) and client_id and isinstance(client_secret, str) and client_secret):
        raise GoogleError("Der Google-Client-Datei fehlen Angaben.")
    return Client(client_id, client_secret)


def pkce() -> tuple[str, str]:
    """A code verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_url(client: Client, redirect_uri: str, state: str, challenge: str) -> str:
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client.client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})


def code_from(pasted: str, state: str) -> str:
    """The code from the address the browser landed on (http://127.0.0.1:<port>/?state=...&code=...)."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(pasted.strip()).query)
    if query.get("error"):
        raise GoogleError("Die Anmeldung wurde abgelehnt.")
    if query.get("state", [""])[0] != state:
        raise GoogleError("Die Adresse gehört nicht zu dieser Anmeldung.")
    code = query.get("code", [""])[0]
    if not code:
        raise GoogleError("In der Adresse steht kein Code.")
    return code


class Google:
    """Signed-in access to the Calendar API. One instance serves every thread."""

    def __init__(self, client: Client, token_file: Path, transport: Transport = urllib_transport,
                 clock: Callable[[], float] = time.time):
        self.client, self.token_file, self.transport, self.clock = client, token_file, transport, clock
        self._lock = threading.Lock()
        self._access: tuple[str, float] | None = None

    # -- sign-in ---------------------------------------------------------------------------------------------

    def exchange(self, code: str, redirect_uri: str, verifier: str) -> None:
        """Trade the sign-in code for a refresh token and keep it (file mode 600)."""
        data = self._token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                                    "code_verifier": verifier})
        refresh = data.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            raise GoogleError("Google hat kein dauerhaftes Token geschickt. Bitte die Anmeldung wiederholen.")
        fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"refresh_token": refresh}, f)
        os.chmod(self.token_file, 0o600)
        with self._lock:
            self._remember(data)

    def signed_in(self) -> bool:
        return self.token_file.is_file()

    # -- calls -----------------------------------------------------------------------------------------------

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        """One Calendar API request (`path` below /calendar/v3, already quoted); JSON in and out."""
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        payload = json.dumps(body).encode() if body is not None else None
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {self._token(fresh=attempt == 2)}", "Accept": "application/json"}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            status, raw = self.transport(method, url, headers, payload, TIMEOUT)
            if status == 401 and attempt == 1:
                continue  # the access token expired early: one fresh try
            break
        if status in (200, 201):
            try:
                return json.loads(raw or b"{}")
            except ValueError:
                raise GoogleError("Google hat eine unlesbare Antwort geschickt.") from None
        if status == 204:
            return {}
        if status in (404, 410):
            raise GoogleError("Bei Google nicht gefunden.")
        if status == 403:
            raise GoogleError("Google erlaubt das nicht (keine Berechtigung).")
        if status == 401:
            raise GoogleError("Die Google-Anmeldung gilt nicht mehr. Bitte neu anmelden: merlin_desk google-login")
        raise GoogleError(f"Google hat einen Fehler gemeldet (Status {status}).")

    def _token(self, fresh: bool = False) -> str:
        with self._lock:
            if not fresh and self._access and self._access[1] > self.clock() + 60:
                return self._access[0]
            try:
                refresh = json.loads(self.token_file.read_text())["refresh_token"]
            except (OSError, ValueError, KeyError, TypeError):
                raise GoogleError("Der Kalender ist noch nicht angemeldet: merlin_desk google-login") from None
            self._remember(self._token_request({"grant_type": "refresh_token", "refresh_token": refresh}))
            return self._access[0]

    def _remember(self, data: dict) -> None:
        token, lifetime = data.get("access_token"), data.get("expires_in", 3600)
        if not isinstance(token, str) or not token:
            raise GoogleError("Google hat kein Zugangstoken geschickt.")
        self._access = (token, self.clock() + (lifetime if isinstance(lifetime, (int, float)) else 3600))

    def _token_request(self, fields: dict) -> dict:
        body = urllib.parse.urlencode({"client_id": self.client.client_id,
                                       "client_secret": self.client.client_secret, **fields}).encode()
        status, raw = self.transport("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"},
                                     body, TIMEOUT)
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        if status == 200 and isinstance(data, dict):
            return data
        if isinstance(data, dict) and data.get("error") == "invalid_grant":
            raise GoogleError("Die Google-Anmeldung ist abgelaufen. Bitte neu anmelden: merlin_desk google-login")
        raise GoogleError(f"Die Anmeldung bei Google ist fehlgeschlagen (Status {status}).")


def quote(value: str) -> str:
    """A calendar or event id inside a path."""
    return urllib.parse.quote(value, safe="")


def any_to_str(value: Any) -> str:
    return value if isinstance(value, str) else ""
