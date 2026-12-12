"""The dashboard for the owner: one server-rendered page with all five lists as swipeable panels, on 127.0.0.1,
reached through `tailscale serve`.

Every change is a plain form (POST, then a 303 redirect back to the page), and the page works without script. One
script file of its own (`desk.js`, see SCRIPT) adds dragging a task into another list on wide screens: a drop
submits the same form as the buttons of the "⋯" menu. No inline script, ever: the policy allows only that file, so
text in a task can never run. Every page lives
under a secret path token (`dashboard-token` in the config directory), because other users of the machine can reach
loopback; when `[dashboard] login` is set the `Tailscale-User-Login` header (set by tailscale serve and stripped
from what clients send) must equal it. A POST must come from the dashboard's own origin.

Every task operation is a call of the store; the dashboard has no SQL of its own. Results of a POST that a redirect
cannot carry without putting task text into the URL (a duplicate, an error, "Rückgängig") are kept in memory for a
short time under a random key and shown once.

The log (stdout) gets one line per request with the page name and the status. Never the path (it holds the token),
the query, form values, the login or any header.
"""
from __future__ import annotations

import hmac
import html
import json
import re
import secrets
import struct
import sys
import threading
import urllib.parse
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, TextIO

from . import accessmap
from .config import normalise_origin
from .store import AREA_REASON_NAMES, LIST_NAMES, STAMP, DuplicateError, Store, StoreError, Task

ADDRESS = "127.0.0.1"
SOURCE = "dashboard"
TABS = ("eingang", "naechste", "warten", "irgendwann", "erledigt")
DONE_DAYS = 30
PAGE_SIZE = 20
MAX_BODY = 32_000  # a 2000-character description, percent-encoded, fits
MAX_FIELDS = 20
MAX_PAGE = 10_000
NOTE_TTL = timedelta(minutes=15)
MAX_NOTES = 100
ICONS = {"apple-touch-icon.png": 180, "icon-192.png": 192, "icon-512.png": 512}
THEME = "#2f5d50"
THEME_DARK = "#121614"

CSP = ("default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self'; manifest-src 'self'; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
SCRIPT_NAME = "desk.js"
SECURITY_HEADERS = (
    ("Content-Security-Policy", CSP),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    # same-origin, not no-referrer: under no-referrer a browser sends "Origin: null" with a form POST (Fetch spec,
    # "append a request Origin header"), and the origin check would refuse every change. The page links nowhere
    # else, so the path token still never leaves in a Referer.
    ("Referrer-Policy", "same-origin"),
)
HTML_TYPE = "text/html; charset=utf-8"

# The short names on the list chips and the move buttons, and what an empty list says.
SHORT_NAMES = {"eingang": "Eingang", "naechste": "Nächste Schritte", "warten": "Warten auf",
               "irgendwann": "Irgendwann", "erledigt": "Erledigt"}
EMPTY = {"eingang": "Eingang ist leer", "naechste": "Keine nächsten Schritte", "warten": "Du wartest auf niemanden",
         "irgendwann": "Nichts für irgendwann", "erledigt": f"In den letzten {DONE_DAYS} Tagen nichts erledigt"}
CLOSED_WORDS = {"erledigt": "erledigt", "verworfen": "verworfen"}
NEW_LISTS = ("eingang", "naechste", "warten", "irgendwann")  # the lists with a "+" in their header

# The settings page: what the access classes and the kinds of credentials are called, most serious class first.
SETTINGS = "einstellungen"
CLASS_NAMES = {"outward-write": "schreibt nach außen", "foreign-read": "liest Fremdtext",
               "internal-write": "ändert intern", "own-read": "liest Eigenes"}
CLASS_HELP = {"outward-write": "Andere können es sehen, oder es lässt sich nicht zurückholen.",
              "foreign-read": "Liefert Text, den Fremde beeinflussen können.",
              "internal-write": "Ändert etwas, das nur du siehst.",
              "own-read": "Liefert nur, was du und deine Mitstreiter geschrieben haben."}
KIND_NAMES = {"oauth": "OAuth-Anmeldung", "cookie": "Sitzungs-Cookies", "api-key": "API-Schlüssel",
              "api-token": "API-Token", "bot-token": "Bot-Token", "bearer": "Zugangs-Token", "app-key": "App-Schlüssel",
              "deploy-key": "Deploy-Schlüssel", "path-token": "Geheimer Pfad"}


def _german_day(day: str) -> str:
    """2026-12-14 -> 14.12.2026"""
    return f"{day[8:10]}.{day[5:7]}.{day[0:4]}"


def esc(value: object) -> str:
    """Every dynamic value goes into the page through this, as text or as a double-quoted attribute value."""
    return html.escape(str(value), quote=True)


_URL = re.compile(r"https?://[^\s<>\"'()\[\]]+")


def linkify(text: str) -> str:
    """A description as HTML: escaped text, with http(s) addresses as links that open in a new tab and send no
    referrer (the page address holds the secret token). Every part goes through `esc()`."""
    out, last = [], 0
    for m in _URL.finditer(text):
        url = m.group(0).rstrip(".,;:!?")
        out.append(esc(text[last:m.start()]))
        out.append(f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(url)}</a>')
        last = m.start() + len(url)
    out.append(esc(text[last:]))
    return "".join(out)


@dataclass(frozen=True)
class Action:
    """A form under a note: a button that posts the hidden fields to a path under the token."""
    label: str
    path: str
    fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Note:
    """The result of a POST, shown once on the page the redirect leads to. `leaving` is the task as it was before a
    tick or a drop (shown once more in its old list, struck through, then folding away; `leaving_to` says which);
    `fresh` is the id of a task just added (briefly highlighted)."""
    text: str
    error: bool = False
    action: Action | None = None
    leaving: Task | None = None
    leaving_to: str | None = None
    leaving_page: int = 1
    fresh: int | None = None


@dataclass(frozen=True)
class Back:
    """The page a POST came from and goes back to; only validated values."""
    liste: str = "eingang"
    area: str | None = None
    page: int = 1


@dataclass
class _Notes:
    entries: dict[str, tuple[datetime, Note]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


class Dashboard:
    """The pages, the forms and the notes. One instance serves every thread."""

    def __init__(self, store: Store, token: str, *, login: str | None = None, origin: str | None = None,
                 clock: Callable[[], datetime], out: TextIO | None = None,
                 access: Callable[[], list[accessmap.Service]] | None = None):
        """`access` reads the access reports for the settings page (None: the page says it is not set up)."""
        self.store = store
        self.access = access
        self.token = token
        self.login = login
        self.origin = origin
        self.clock = clock
        self._out = out
        self._log_lock = threading.Lock()
        self._notes = _Notes()

    @property
    def areas(self) -> tuple[str, ...]:
        return self.store.areas.names

    def log(self, page: str, status: int, extra: str = "") -> None:
        out = self._out or sys.stdout
        with self._log_lock:
            out.write(f"dashboard page={page} status={status}{extra}\n")
            out.flush()

    # -- access ------------------------------------------------------------------------------------------------

    def token_matches(self, segment: str) -> bool:
        return hmac.compare_digest(segment.encode("utf-8", "replace"), self.token.encode())

    def login_allowed(self, header: str | None) -> bool:
        if self.login is None:
            return True
        # Headers arrive decoded as ISO-8859-1, so this gives back the bytes that were sent.
        presented = header.encode("latin-1", "replace") if header is not None else b""
        return hmac.compare_digest(presented, self.login.encode())

    def origin_allowed(self, origin: str | None, host: str | None) -> bool:
        """With `[dashboard] origin` the Origin header must be that address (Host is not read: the proxy may
        rewrite it); without it the host of the Origin header must equal the Host header."""
        if origin is None or origin.strip().lower() == "null":
            return False
        if self.origin is not None:
            return normalise_origin(origin.strip()) == self.origin
        try:
            netloc = urllib.parse.urlsplit(origin.strip()).netloc.lower()
        except ValueError:
            return False
        return bool(netloc) and host is not None and netloc == host.strip().lower()

    # -- notes -------------------------------------------------------------------------------------------------

    def put_note(self, note: Note) -> str:
        key = secrets.token_urlsafe(16)
        now = self.clock()
        with self._notes.lock:
            entries = self._notes.entries
            for k in [k for k, (expires, _) in entries.items() if expires <= now]:
                del entries[k]
            while len(entries) >= MAX_NOTES:
                del entries[next(iter(entries))]  # the oldest
            entries[key] = (now + NOTE_TTL, note)
        return key

    def take_note(self, key: str | None) -> Note | None:
        if not key:
            return None
        with self._notes.lock:
            found = self._notes.entries.pop(key, None)
        if found is None or found[0] <= self.clock():
            return None
        return found[1]

    # -- urls --------------------------------------------------------------------------------------------------

    def url(self, path: str = "", **query: Any) -> str:
        params = [(k, str(v)) for k, v in query.items() if v is not None]
        return f"/{self.token}/{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")

    def page_url(self, back: Back, hinweis: str | None = None, liste: str | None = None,
                 area: str | None | bool = False, page: int | None = None) -> str:
        """The page of a list, ending in that list's panel anchor, so the browser lands on its panel."""
        liste = back.liste if liste is None else liste
        area = back.area if area is False else area
        page = back.page if page is None else page
        return self.url("" if liste == "eingang" else liste, bereich=area, seite=page if page > 1 else None,
                        hinweis=hinweis) + f"#l-{liste}"

    # -- posts -------------------------------------------------------------------------------------------------

    def back_from(self, fields: dict[str, str]) -> Back:
        liste = fields.get("zurueck_liste", "")
        area = fields.get("zurueck_bereich", "")
        page = fields.get("zurueck_seite", "")
        return Back(liste if liste in TABS else "eingang", area if area in self.areas else None,
                    int(page) if page.isdigit() and 1 <= int(page) <= MAX_PAGE else 1)

    def post_add(self, fields: dict[str, str]) -> Note:
        title = fields.get("titel", "")
        chosen = fields.get("bereich", "auto") or "auto"
        area, reason = (None, None) if chosen == "auto" else (chosen, "gesagt")
        liste = fields.get("liste", "eingang")  # the "+" of a list names it; the store refuses any other value
        person = fields.get("person", "") if liste == "warten" else None
        r = self.store.add(title, list=liste, person=person, area=area, area_reason=reason, source=SOURCE,
                           force=fields.get("trotzdem") == "1")
        if not r.created:
            d = r.duplicate_of
            again = (("titel", title), ("bereich", chosen), ("liste", liste), ("trotzdem", "1"))
            again += (("person", person),) if person is not None else ()
            again = Action("Trotzdem anlegen", "neu", again)
            return Note(f"schon da: #{d.id} {d.title} ({LIST_NAMES[d.list]})", action=again)
        why = f"Regel „{r.rule.phrase}“" if r.area_reason == "regel" else AREA_REASON_NAMES[r.area_reason]
        return Note(f"Angelegt in {LIST_NAMES[r.task.list]}: {r.task.title} ({r.task.area}, {why})", fresh=r.task.id)

    def post_move(self, task_id: int, fields: dict[str, str]) -> Note:
        to = fields.get("ziel", "")
        person = fields.get("person") if to == "warten" else None
        since = (fields.get("seit") or None) if to == "warten" else None
        before = self.store.get(task_id)
        try:
            task = self.store.move(task_id, to, person=person, since=since, source=SOURCE,
                                   force=fields.get("trotzdem") == "1")
        except DuplicateError as e:
            again = [("ziel", to)] + ([("person", person or "")] if to == "warten" else [])
            again += [("seit", since)] if since else []
            return Note(str(e), error=True,
                        action=Action("Trotzdem verschieben", f"aufgabe/{task_id}/liste",
                                      tuple(again) + (("trotzdem", "1"),)))
        if task.list in CLOSED_WORDS:
            undo = [("ziel", before.list)]
            if before.list == "warten":
                undo += [("person", before.waiting_for or ""), ("seit", before.waiting_since or "")]
            return Note(f"„{task.title}“ {CLOSED_WORDS[task.list]}",
                        action=Action("Rückgängig", f"aufgabe/{task_id}/liste", tuple(undo)),
                        leaving=before, leaving_to=task.list, leaving_page=self.back_from(fields).page)
        return Note(f"„{task.title}“ steht jetzt in {LIST_NAMES[task.list]}")

    def post_text(self, task_id: int, fields: dict[str, str]) -> Note:
        """Change the title and the description; an empty description removes it."""
        title, note = fields.get("titel", ""), fields.get("notiz", "").replace("\r\n", "\n")
        r = self.store.change(task_id, title=title, note=note, source=SOURCE, force=fields.get("trotzdem") == "1")
        if r.duplicate_of is not None:
            d = r.duplicate_of
            again = Action("Trotzdem speichern", f"aufgabe/{task_id}/text",
                           (("titel", title), ("notiz", note), ("trotzdem", "1")))
            return Note(f"schon da: #{d.id} {d.title} ({LIST_NAMES[d.list]})", error=True, action=again)
        return Note(f"„{r.task.title}“ gespeichert")

    def post_area(self, task_id: int, fields: dict[str, str]) -> Note:
        r = self.store.change(task_id, area=fields.get("bereich", ""), source=SOURCE)
        return Note(f"„{r.task.title}“ ist jetzt {r.task.area}")

    # -- the page ----------------------------------------------------------------------------------------------

    def render(self, liste: str, area: str | None, page: int, note: Note | None) -> bytes:
        """All five lists as panels of one horizontal pager (swipe between them); `page` is the page of the list in
        the address, the others show their first page. The capture bar goes back to the Eingang."""
        counts = self.store.counts(area, closed_days=DONE_DAYS)
        panels = []
        for name in TABS:
            p = page if name == liste else 1
            tasks = self.store.list(name, area, p, limit=PAGE_SIZE,
                                    closed_days=DONE_DAYS if name == "erledigt" else None)
            panels.append(self._panel(Back(name, area, p), tasks, counts, note))
        body = ('<h1 class="sr">Merlins Schreibtisch</h1>' + self._tabs(counts, liste)
                + '<div class="pager">' + "".join(panels) + "</div>")
        back = Back(liste, area, page)
        # Not next to a note: the dock must not grow taller than the room the panels leave under the last task.
        more = (f'<p class="more"><a href="{esc(self.url(SETTINGS))}">Einstellungen</a></p>'
                if self.access is not None and note is None else "")
        dock = (f'<div class="dock"><div class="in">{self._note(note, back) if note else ""}'
                f"{self._add_form(Back('eingang', area, 1))}{more}</div></div>")
        return self._document(LIST_NAMES[liste], body, dock)

    def _panel(self, back: Back, tasks, counts: dict[str, int], note: Note | None) -> str:
        name, page = back.liste, back.page
        rows = [(t, "") for t in tasks.items]
        if note is not None and note.fresh is not None:
            rows = [(t, "fresh" if t.id == note.fresh else "") for t, _ in rows]
        if note is not None and note.leaving is not None and note.leaving.list == name and page == note.leaving_page:
            gone = note.leaving
            by = "closed" if name == "erledigt" else "created"
            rows.append((gone, "leaving"))
            rows.sort(key=lambda r: (getattr(r[0], by) or "", r[0].id), reverse=True)
        head = (f'<header class="head"><h2 id="t-{name}">{esc(LIST_NAMES[name])}<span class="n">{counts[name]}</span>'
                f"</h2>{self._filter(back)}</header>")
        body = self._new_form(Back(name, back.area, 1)) if name in NEW_LISTS else ""
        if rows:
            items = "".join(self._leaving(t, note.leaving_to) if kind == "leaving" else self._task(t, back, kind)
                            for t, kind in rows)
            body += f'<ul class="tasks">{items}</ul>'
        if not tasks.items:  # also after the last task left: the message shows once its row has folded away
            empty = "Keine Aufgaben auf dieser Seite" if page > 1 and tasks.total > 0 else EMPTY[name]
            late = " late" if rows else ""
            body += f'<p class="empty{late}">{esc(empty)}</p>'
        if tasks.pages > 1:
            links = []
            if page > 1:
                links.append(f'<a href="{esc(self.page_url(back, page=page - 1))}">Zurück</a>')
            links.append(f"<span>Seite {tasks.page} von {tasks.pages}</span>")
            if page < tasks.pages:
                links.append(f'<a href="{esc(self.page_url(back, page=page + 1))}">Weiter</a>')
            body += '<nav class="pages">' + "".join(links) + "</nav>"
        return f'<section class="panel" id="l-{name}" aria-labelledby="t-{name}">{head}{body}</section>'

    # -- the settings page: who may do what -------------------------------------------------------------------

    def render_settings(self) -> bytes:
        """The access reports of the owner's services: per chat client the tools it may use, per service the
        credentials it holds. A view only: rights are changed in the services' config files."""
        head = (f'<p class="back"><a href="{esc(self.url())}">Zurück zum Schreibtisch</a></p>'
                "<h1>Einstellungen</h1>")
        if self.access is None:
            body = ('<p class="hint">Die Zugriffskarte ist nicht eingerichtet. Sie braucht den Abschnitt [access] in '
                    "config.toml.</p>")
            return self._document("Einstellungen", f'<div class="set">{head}{body}</div>')
        services = self.access()
        legend = "".join(f'<li><span class="k k-{esc(c)}">{esc(CLASS_NAMES[c])}</span> {esc(CLASS_HELP[c])}</li>'
                         for c in CLASS_NAMES)
        clients: dict[str, list[tuple[accessmap.Service, accessmap.Client]]] = {}
        for service in services:
            for client in service.clients:
                clients.setdefault(client.name, []).append((service, client))
        who = "".join(f'<section class="who"><h3>{esc(name)}</h3>'
                      + "".join(self._client_at(s, c) for s, c in entries) + "</section>"
                      for name, entries in sorted(clients.items()))
        if not who:
            who = '<p class="hint">Noch kein Bericht zeigt einen Client.</p>'
        body = (f'{head}<h2>Wer darf was</h2><ul class="legend">{legend}</ul>{who}'
                "<h2>Zugänge</h2>" + "".join(self._service(s) for s in services)
                + '<p class="hint">Nur Ansicht. Rechte ändert man in der Konfiguration des jeweiligen Dienstes; '
                "der Bericht entsteht bei dessen Start.</p>")
        return self._document("Einstellungen", f'<div class="set">{body}</div>')

    @staticmethod
    def _client_at(service: accessmap.Service, client: accessmap.Client) -> str:
        """One client's tools at one service, folded; the most serious class first."""
        order = list(CLASS_NAMES)
        tools = sorted(client.tools, key=lambda tool: order.index(tool.cls))
        outward = sum(1 for tool in tools if tool.cls == "outward-write")
        count = f"{len(tools)} Tool{'' if len(tools) == 1 else 's'}"
        if outward:
            count += f", {outward} nach außen"
        rows = "".join(f'<li><code>{esc(tool.name)}</code> <span class="k k-{esc(tool.cls)}">'
                       f"{esc(CLASS_NAMES[tool.cls])}</span></li>" for tool in tools)
        facts = [f"{key}: {value}" for key, value in client.extra]
        if client.token_changed:
            facts.append(f"Token geändert am {_german_day(client.token_changed)}")
        hint = f'<p class="hint">{esc(" · ".join(facts))}</p>' if facts else ""
        return (f"<details><summary><b>{esc(service.name)}</b> <span>{esc(count)}</span></summary>"
                f'<ul class="tools">{rows}</ul>{hint}</details>')

    @staticmethod
    def _service(service: accessmap.Service) -> str:
        if service.problem is not None:
            return (f'<section class="svc"><h3>{esc(service.name)}</h3>'
                    f'<p class="flash error">{esc(service.problem)}</p></section>')
        stand = f"Version {service.version} · Stand {_german_day(service.written[:10])}, {service.written[11:16]} UTC"
        rows = []
        for c in service.credentials:
            state = "fehlt"
            if c.present:
                state = f"vorhanden, geändert am {_german_day(c.changed)}" if c.changed else "vorhanden"
            scopes = f' <span class="hint">{esc(", ".join(c.scopes))}</span>' if c.scopes else ""
            rows.append(f'<li{"" if c.present else " class=missing"}><b>{esc(c.name)}</b> '
                        f"<span>{esc(KIND_NAMES.get(c.kind, c.kind))} · {esc(state)}</span>{scopes}</li>")
        creds = f'<ul class="creds">{"".join(rows)}</ul>' if rows else '<p class="hint">Hält keine Zugänge.</p>'
        return (f'<section class="svc"><h3>{esc(service.name)} <span>{esc(stand)}</span></h3>{creds}</section>')

    def error_page(self, message: str) -> bytes:
        body = (f'<p class="flash error">{esc(message)}</p>'
                f'<p><a href="{esc(self.url())}">Neu laden</a></p>')
        return self._document("Fehler", body)

    def _document(self, title: str, body: str, dock: str = "") -> bytes:
        """The page; `dock` is the capture bar after `main`, fixed to the bottom edge."""
        head = "".join([
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">',
            '<meta name="apple-mobile-web-app-capable" content="yes">',
            '<meta name="mobile-web-app-capable" content="yes">',
            '<meta name="apple-mobile-web-app-status-bar-style" content="default">',
            '<meta name="apple-mobile-web-app-title" content="Merlin">',
            f'<meta name="theme-color" content="{THEME}" media="(prefers-color-scheme: light)">',
            f'<meta name="theme-color" content="{THEME_DARK}" media="(prefers-color-scheme: dark)">',
            f"<title>{esc(title)} – Merlin</title>",
            f'<link rel="manifest" href="{esc(self.url("manifest.webmanifest"))}">',
            f'<link rel="apple-touch-icon" href="{esc(self.url("apple-touch-icon.png"))}">',
            f'<link rel="icon" type="image/png" sizes="192x192" href="{esc(self.url("icon-192.png"))}">',
            f"<style>{STYLE}</style>",
            f'<script src="{esc(self.url(SCRIPT_NAME))}" defer></script>',
        ])
        return (f'<!doctype html><html lang="de"><head>{head}</head><body><main>{body}</main>{dock}</body></html>'
                ).encode()

    def _back_fields(self, back: Back) -> str:
        return (self._hidden("zurueck_liste", back.liste) + self._hidden("zurueck_bereich", back.area or "")
                + self._hidden("zurueck_seite", back.page))

    @staticmethod
    def _hidden(name: str, value: object) -> str:
        return f'<input type="hidden" name="{esc(name)}" value="{esc(value)}">'

    def _area_radios(self) -> str:
        choices = [("auto", "Automatisch")] + [(a, a.capitalize()) for a in self.areas]
        radios = "".join(
            f'<label><input type="radio" name="bereich" value="{esc(value)}"{" checked" if value == "auto" else ""}>'
            f"<span>{esc(label)}</span></label>" for value, label in choices)
        return f'<fieldset class="areas"><legend class="sr">Bereich</legend>{radios}</fieldset>'

    def _new_form(self, back: Back) -> str:
        """The "+" at the top of a list: it unfolds a form that adds a task straight into that list."""
        name = SHORT_NAMES[back.liste]
        person = ('<input type="text" name="person" required maxlength="100" autocomplete="off" '
                  'placeholder="Auf wen?" aria-label="Auf wen wird gewartet?">' if back.liste == "warten" else "")
        return (f'<details class="new"><summary aria-label="Neue Aufgabe in {esc(name)}">+</summary>'
                f'<div class="menu"><form class="add" method="post" action="{esc(self.url("neu"))}">'
                f'{self._back_fields(back)}{self._hidden("liste", back.liste)}'
                '<input type="text" name="titel" required maxlength="200" enterkeyhint="done" '
                f'autocomplete="off" placeholder="Neue Aufgabe" aria-label="Titel">{person}'
                f'{self._area_radios()}<button class="primary" type="submit">Anlegen</button>'
                "</form></div></details>")

    def _add_form(self, back: Back) -> str:
        radios = self._area_radios()
        return (f'<form class="add" method="post" action="{esc(self.url("neu"))}">{self._back_fields(back)}'
                '<div class="compose"><input type="text" name="titel" required maxlength="200" enterkeyhint="done" '
                'autocomplete="off" placeholder="Neue Aufgabe" aria-label="Neue Aufgabe">'
                '<button class="primary" type="submit">Erfassen</button></div>'
                f"{radios}</form>")

    def _note(self, note: Note, back: Back) -> str:
        out = f'<div class="flash{" error" if note.error else ""}" role="status"><p>{esc(note.text)}</p>'
        if note.action:
            a = note.action
            out += (f'<form method="post" action="{esc(self.url(a.path))}">{self._back_fields(back)}'
                    + "".join(self._hidden(k, v) for k, v in a.fields)
                    + f'<button type="submit">{esc(a.label)}</button></form>')
        return out + "</div>"

    def _tabs(self, counts: dict[str, int], here: str) -> str:
        """The lists as chips that jump to their panel (a fragment link: no reload). The chip of the list in the
        address is marked `here`: where scroll-driven animations exist, the chip follows the swipe instead. Not
        `aria-current`: after a swipe it may not be the panel on screen."""
        links = []
        for name in TABS:
            mark = ' class="here"' if name == here else ""  # no backslash in f-string expressions: Python 3.11
            links.append(f'<a href="#l-{name}"{mark}>{esc(SHORT_NAMES[name])} <span>{counts[name]}</span></a>')
        return '<nav class="lists" aria-label="Listen"><div class="track">' + "".join(links) + "</div></nav>"

    def _filter(self, back: Back) -> str:
        links = []
        for area, label in [(None, "Alle")] + [(a, a.capitalize()) for a in self.areas]:
            current = ' aria-current="page"' if area == back.area else ""
            links.append(f'<a href="{esc(self.page_url(back, area=area, page=1))}"{current}>{esc(label)}</a>')
        return '<nav class="seg" aria-label="Bereich">' + "".join(links) + "</nav>"

    def _waited(self, since: str) -> str:
        start = datetime.strptime(since, STAMP).replace(tzinfo=timezone.utc).date()
        days = (self.clock().astimezone(timezone.utc).date() - start).days
        return "seit heute" if days <= 0 else "seit 1 Tag" if days == 1 else f"seit {days} Tagen"

    def _leaving(self, t: Task, to: str | None) -> str:
        """A task just ticked or dropped, once more in its old place: no forms, the ring fills, the title is struck
        through (ticked) or fades (dropped), then the row folds away."""
        kind = "verworfen" if to == "verworfen" else "erledigt"
        return (f'<li class="task leaving {kind}" aria-hidden="true"><span class="tick done"><span></span></span>'
                f'<div class="body"><p class="title">{esc(t.title)}</p><p class="meta">{esc(t.area)}</p></div></li>')

    def _task(self, t: Task, back: Back, kind: str = "") -> str:
        """One row: the tick (a static ring in Erledigt), the text, and the other actions folded into "⋯"."""
        meta = [esc(t.area)]
        if t.list == "warten" and t.waiting_for:
            meta.append(f"wartet auf {esc(t.waiting_for)} {self._waited(t.waiting_since)}"
                        if t.waiting_since else f"wartet auf {esc(t.waiting_for)}")
        if t.list == "erledigt" and t.closed:
            meta.append(f"erledigt am {t.closed[8:10]}.{t.closed[5:7]}.{t.closed[:4]}")
        move = esc(self.url(f"aufgabe/{t.id}/liste"))
        fields = self._back_fields(back)
        cls = "task fresh" if kind == "fresh" else "task"
        if t.list == "erledigt":
            out = f'<li class="{cls}"><span class="tick done" aria-hidden="true"><span></span></span>'
        else:
            out = (f'<li class="{cls}"><form method="post" action="{move}">{fields}'
                   '<button class="tick" type="submit" name="ziel" value="erledigt" aria-label="Erledigt">'
                   "<span></span></button></form>")
        out += (f'<div class="body"><p class="title">{esc(t.title)}</p>'
                f'<p class="meta">{" · ".join(meta)}</p>')
        if t.note:
            out += f'<p class="note">{linkify(t.note)}</p>'
        out += '</div><details><summary aria-label="Mehr">⋯</summary><div class="menu"><p>Verschieben nach</p>'
        chips = [f'<button class="chip" type="submit" name="ziel" value="{name}">{esc(SHORT_NAMES[name])}</button>'
                 for name in ("eingang", "naechste", "irgendwann") if name != t.list]
        chips.append('<button class="chip drop" type="submit" name="ziel" value="verworfen">Verwerfen</button>')
        out += f'<form class="row" method="post" action="{move}">{fields}' + "".join(chips) + "</form>"
        if t.list != "warten":
            out += (f'<p>Warten auf</p><form class="wait" method="post" action="{move}">{fields}'
                    + self._hidden("ziel", "warten")
                    + '<input type="text" name="person" maxlength="100" autocomplete="off" '
                      'placeholder="Auf wen?" aria-label="Auf wen wird gewartet?">'
                    + '<button class="chip" type="submit">Warten</button></form>')
        areas = [f'<button class="chip" type="submit" name="bereich" value="{esc(a)}">{esc(a.capitalize())}</button>'
                 for a in self.areas if a != t.area]
        if areas:
            out += (f'<p>Bereich</p><form class="row" method="post" '
                    f'action="{esc(self.url(f"aufgabe/{t.id}/bereich"))}">{fields}' + "".join(areas) + "</form>")
        out += (f'<p>Bearbeiten</p><form class="edit" method="post" action="{esc(self.url(f"aufgabe/{t.id}/text"))}">'
                f'{fields}<input type="text" name="titel" value="{esc(t.title)}" required maxlength="200" '
                'autocomplete="off" aria-label="Titel">'
                '<textarea name="notiz" maxlength="2000" rows="3" placeholder="Beschreibung, Links …" '
                f'aria-label="Beschreibung">{esc(t.note or "")}</textarea>'
                '<button class="chip" type="submit">Speichern</button></form>')
        return out + "</div></details></li>"

    # -- manifest and icons ------------------------------------------------------------------------------------

    def manifest(self) -> bytes:
        return json.dumps({
            "name": "Merlins Schreibtisch",
            "short_name": "Merlin",
            "lang": "de",
            "start_url": self.url(),
            "scope": self.url(),
            "display": "standalone",
            "theme_color": THEME,
            "background_color": THEME,
            "icons": [{"src": self.url(name), "sizes": f"{size}x{size}", "type": "image/png", "purpose": "any"}
                      for name, size in ICONS.items() if name != "apple-touch-icon.png"],
        }, ensure_ascii=False).encode()


STYLE = """
:root{color-scheme:light dark;
--page:#f7f4ee;--card:#fffdf9;--line:rgba(31,27,22,.09);--text:#1f1b16;--text-2:#5f584f;--muted:#8a847a;
--accent:#2f5d50;--accent-text:#f7f4ee;--accent-soft:rgba(47,93,80,.10);--neg:#dc2626;
--shadow:0 1px 2px rgba(0,0,0,.05),0 8px 24px rgba(0,0,0,.06);--ease:cubic-bezier(.22,1,.36,1)}
@media (prefers-color-scheme: dark){:root{
--page:#161513;--card:#1c1a18;--line:rgba(239,233,222,.08);--text:#efe9de;--text-2:#aaa398;--muted:#8a847a;
--accent:#8fc2ab;--accent-text:#161513;--accent-soft:rgba(143,194,171,.12);--neg:#e5484d;--shadow:none}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--page);color:var(--text);
font:15px/22px -apple-system,"SF Pro Text",system-ui,sans-serif;font-weight:400}
main{max-width:40rem;margin:0 auto;padding:max(16px,env(safe-area-inset-top)) 16px 0}
p{margin:0}
button{font:inherit;color:inherit;transition:transform 120ms var(--ease),background-color 150ms var(--ease),color 150ms var(--ease)}
button:active{transform:scale(.97)}
form{margin:0}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.head{display:flex;flex-direction:column;align-items:flex-start;gap:12px}
h2{margin:0;font-size:28px;line-height:32px;font-weight:500;letter-spacing:0;max-width:100%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
h2 .n{color:var(--muted);font-variant-numeric:tabular-nums;margin-left:8px}
.seg{display:inline-flex;gap:4px;padding:4px;border-radius:10px;background:var(--accent-soft)}
.seg a{min-height:32px;padding:0 12px;display:inline-flex;align-items:center;border-radius:8px;
color:var(--text-2);text-decoration:none;font-size:13px;line-height:20px;transition:background-color 150ms var(--ease),color 150ms var(--ease)}
.seg a[aria-current]{background:var(--card);color:var(--text);box-shadow:var(--shadow)}
.lists{position:sticky;top:0;z-index:2;overflow-x:auto;margin:0 -16px;padding:8px 16px;background:var(--page);scrollbar-width:none;view-transition-name:lists}
.lists::-webkit-scrollbar{display:none}
.lists a{flex:0 0 auto;min-height:36px;padding:0 12px;display:inline-flex;align-items:center;gap:8px;
border-radius:10px;border:1px solid var(--line);color:var(--text-2);text-decoration:none;font-size:14px;white-space:nowrap}
.lists a span{color:var(--muted);font-variant-numeric:tabular-nums}
.lists a span{transition:color 150ms var(--ease)}
.track{display:flex;gap:8px;width:max-content}
.lists a.here{background:var(--text);color:var(--page);border-color:transparent}
.pager{display:flex;align-items:stretch;min-height:calc(100dvh - 52px - max(16px,env(safe-area-inset-top)));overflow-x:auto;scroll-snap-type:x mandatory;overscroll-behavior-x:contain;margin:0 -16px;scrollbar-width:none}
.pager::-webkit-scrollbar{display:none}
.panel{position:relative;flex:0 0 100%;min-width:0;padding:16px 16px 200px;scroll-snap-align:start;scroll-snap-stop:always;scroll-margin-top:56px}
.tasks{list-style:none;margin:24px 0 0;padding:0;border-top:1px solid var(--line)}
.task{display:grid;grid-template-columns:44px 1fr 44px;gap:4px;align-items:start;padding:8px 0;
border-bottom:1px solid var(--line)}
.task>form,.tick.done{grid-column:1}
.tick{width:44px;height:44px;border:0;background:none;display:grid;place-items:center;padding:0;cursor:pointer}
.tick span{width:22px;height:22px;border-radius:50%;border:1.5px solid var(--muted);display:block;transition:background-color 150ms var(--ease),border-color 150ms var(--ease)}
.tick:active span{background:var(--accent-soft);border-color:var(--accent)}
.tick.done{cursor:default}
.tick.done span{background:var(--muted);border-color:var(--muted)}
.body{grid-column:2;min-width:0;padding:10px 0}
.title{overflow-wrap:anywhere}
.meta{color:var(--muted);font-size:13px;line-height:20px;margin-top:2px;overflow-wrap:anywhere}
.note{color:var(--text-2);font-size:14px;line-height:20px;margin-top:4px;white-space:pre-wrap;overflow-wrap:anywhere}
details{position:relative;grid-column:3}
details[open]{grid-column:1/-1}
summary{list-style:none;width:44px;height:44px;display:grid;place-items:center;color:var(--muted);cursor:pointer;
border-radius:10px}
summary::-webkit-details-marker{display:none}
details[open] summary{margin-left:auto;background:var(--accent-soft);color:var(--text)}
.more{margin-top:8px;text-align:center;font-size:13px;line-height:20px}
.more a{color:var(--muted)}
.set{max-width:40rem;margin:0 auto;padding-bottom:48px}
.set h1{margin:8px 0 0;font-size:28px;line-height:32px;font-weight:500}
.set h2{margin:32px 0 8px;font-size:20px;line-height:28px;white-space:normal}
.set h3{margin:20px 0 8px;font-size:16px;line-height:24px;font-weight:500}
.set b{font-weight:500}
.set h3 span{font-weight:400;font-size:13px;color:var(--muted);margin-left:8px}
.set .back a,.set .hint{color:var(--text-2);font-size:13px;line-height:20px}
.set .hint{margin-top:8px}
.set ul{list-style:none;margin:0;padding:0}
.set details{background:var(--card);border:1px solid var(--line);border-radius:12px;margin-top:8px;padding:0 12px}
.set summary{width:auto;height:auto;min-height:44px;display:flex;align-items:center;justify-content:space-between;gap:12px;margin:0;border-radius:0;background:none;color:var(--text)}
.set summary span{color:var(--muted);font-size:13px}
.set details[open]{padding-bottom:12px}
.set details[open] summary{margin-left:0;background:none}
.tools li,.creds li{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 12px;
padding:8px 0;border-top:1px solid var(--line);font-size:14px;line-height:20px}
.tools code{font:13px/20px ui-monospace,Menlo,monospace;overflow-wrap:anywhere;min-width:0}
.set .creds{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:0 12px}
.creds li:first-child{border-top:0}
.creds li span{color:var(--text-2)}
.creds li .hint{flex-basis:100%;margin-top:0}
.creds li.missing b{color:var(--neg)}
.legend li{font-size:13px;line-height:20px;color:var(--text-2);margin-top:4px}
.k{display:inline-block;padding:0 8px;border-radius:8px;font-size:12px;line-height:20px;white-space:nowrap;
background:var(--accent-soft);color:var(--text-2)}
.k-outward-write{background:none;border:1px solid var(--neg);color:var(--neg)}
.k-foreign-read{background:none;border:1px solid var(--text-2)}
.menu{margin:4px 0 8px;padding:12px;border-radius:12px;background:var(--card);
border:1px solid var(--line);box-shadow:var(--shadow)}
.menu p{font-size:12px;line-height:16px;color:var(--muted);margin:0 0 8px}
.menu .row{display:flex;flex-wrap:wrap;gap:8px}
.menu form+p{margin-top:12px}
.chip{min-height:36px;padding:0 12px;border-radius:8px;border:1px solid var(--line);background:none;font-size:14px}
.chip.drop{color:var(--neg)}
.wait{display:flex;flex-wrap:wrap;gap:8px}
.wait input{flex:1 1 180px;min-width:0}
.edit{display:flex;flex-direction:column;gap:8px}
.edit textarea{min-height:88px;padding:8px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--text);font:inherit;font-size:16px;resize:vertical}
.edit button{align-self:flex-start}
.note a{color:var(--accent);overflow-wrap:anywhere}
.head h2{max-width:calc(100% - 48px)}
.new{position:static}
.new>summary{position:absolute;top:10px;right:8px;font-size:24px;line-height:1}
.new .menu{margin:12px 0 0}
.new .add{display:flex;flex-direction:column;gap:8px}
.new .areas{margin:0;flex-wrap:wrap}
.new .primary{align-self:flex-start}
.over{outline:2px solid var(--accent);outline-offset:-2px}
.dragging{opacity:.4}
.task[draggable=true]{cursor:grab}
.empty{margin:48px 0;text-align:center;color:var(--muted)}
.pages{display:flex;justify-content:space-between;align-items:center;margin-top:16px;color:var(--muted)}
.pages a{min-height:44px;display:inline-flex;align-items:center;padding:0 12px;color:var(--text-2)}
.dock{position:fixed;left:0;right:0;bottom:0;background:var(--page);border-top:1px solid var(--line);view-transition-name:dock;
padding:12px 16px max(12px,env(safe-area-inset-bottom))}
.dock .in{max-width:40rem;margin:0 auto}
.flash{margin:0 0 12px;padding:8px 12px;border-radius:10px;background:var(--accent-soft);font-size:14px;line-height:20px;
display:flex;align-items:center;justify-content:space-between;gap:12px}
.flash p{overflow-wrap:anywhere;min-width:0}
.flash.error{background:none;border:1px solid var(--neg);color:var(--neg)}
.flash button{min-height:32px;padding:0 12px;border-radius:8px;border:0;background:var(--card);font-size:14px;
white-space:nowrap}
.compose{display:flex;gap:8px}
input[type=text]{min-height:44px;padding:0 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);
color:var(--text);font:inherit;font-size:17px}
.compose input{flex:1;min-width:0}
.primary{min-height:44px;padding:0 16px;border-radius:10px;border:0;background:var(--accent);color:var(--accent-text);
font-weight:500}
fieldset.areas{border:0;margin:8px 0 0;padding:0;min-width:0}
.areas{display:flex;gap:4px;margin-top:8px}
.areas label{position:relative;min-height:32px;padding:0 12px;display:inline-flex;align-items:center;border-radius:8px;
font-size:13px;color:var(--text-2);cursor:pointer}
.areas input{position:absolute;opacity:0;pointer-events:none}
.areas input:checked+span{color:var(--text)}
.areas label:has(input:checked){background:var(--accent-soft)}
.areas label:has(input:focus-visible){outline:2px solid var(--text)}
details[open] .menu{animation:rise 220ms var(--ease) both}
.flash{animation:rise 300ms var(--ease) both}
.fresh{animation:fresh 1600ms var(--ease) both}
.fresh .body{animation:rise 320ms var(--ease) both}
.leaving{overflow:hidden;animation:leave 360ms var(--ease) 1400ms forwards}
.leaving .tick.done span{animation:fill 180ms var(--ease) both}
.leaving .title,.leaving .meta{color:var(--muted)}
.leaving.erledigt .title{text-decoration:line-through;text-decoration-thickness:1.5px;
animation:strike 300ms var(--ease) 120ms both}
.leaving.verworfen{animation-delay:700ms}
.empty.late{animation:rise 300ms var(--ease) 1600ms both}
.leaving.verworfen .tick.done span{animation:none;background:none}
@keyframes rise{from{opacity:0;transform:translateY(8px)}}
@keyframes fresh{from{background-color:var(--accent-soft)}to{background-color:transparent}}
@keyframes fill{from{background-color:transparent;border-color:var(--muted)}to{background-color:var(--accent);
border-color:var(--accent)}}
@keyframes strike{from{text-decoration-color:transparent}to{text-decoration-color:currentColor}}
@keyframes leave{from{max-height:320px}to{max-height:0;opacity:0;padding-top:0;padding-bottom:0;border-bottom-width:0}}
@view-transition{navigation:auto}
::view-transition-old(root),::view-transition-new(root){animation-duration:200ms;animation-timing-function:var(--ease)}
@supports (animation-timeline:scroll()){
main{timeline-scope:--pager}
.pager{scroll-timeline:--pager x}
.lists{overflow:hidden;container-type:inline-size}
.track{animation:track linear both;animation-timeline:--pager}
.lists a{animation-duration:1ms;animation-timing-function:linear;animation-fill-mode:both;animation-timeline:--pager}
.lists a:nth-child(1){animation-name:chip1}
.lists a:nth-child(2){animation-name:chip2}
.lists a:nth-child(3){animation-name:chip3}
.lists a:nth-child(4){animation-name:chip4}
.lists a:nth-child(5){animation-name:chip5}
}
@keyframes track{to{transform:translateX(min(0px,calc(100cqw - 100%)))}}
@keyframes chip1{0%,12%{background-color:var(--text);color:var(--page);border-color:transparent}13%,100%{background-color:transparent;color:var(--text-2);border-color:var(--line)}}
@keyframes chip2{0%,12%{background-color:transparent;color:var(--text-2);border-color:var(--line)}13%,37%{background-color:var(--text);color:var(--page);border-color:transparent}38%,100%{background-color:transparent;color:var(--text-2);border-color:var(--line)}}
@keyframes chip3{0%,37%{background-color:transparent;color:var(--text-2);border-color:var(--line)}38%,62%{background-color:var(--text);color:var(--page);border-color:transparent}63%,100%{background-color:transparent;color:var(--text-2);border-color:var(--line)}}
@keyframes chip4{0%,62%{background-color:transparent;color:var(--text-2);border-color:var(--line)}63%,87%{background-color:var(--text);color:var(--page);border-color:transparent}88%,100%{background-color:transparent;color:var(--text-2);border-color:var(--line)}}
@keyframes chip5{0%,87%{background-color:transparent;color:var(--text-2);border-color:var(--line)}88%,100%{background-color:var(--text);color:var(--page);border-color:transparent}}
@media (min-width:900px){
main{max-width:none;padding:24px 24px 0}
.lists{display:none}
.pager{scroll-snap-type:none;gap:16px;margin:0;min-height:0;padding-bottom:160px;align-items:stretch;scrollbar-width:thin}
.pager::-webkit-scrollbar{display:block;height:8px}
.panel{flex:1 0 260px;max-width:360px;padding:16px;border:1px solid var(--line);border-radius:14px;
background:var(--card);scroll-snap-align:none;scroll-margin-top:0}
.panel h2{font-size:20px;line-height:28px}
.panel .tasks{margin-top:16px}
.panel .empty{margin:24px 0}
}
@media (prefers-reduced-motion:reduce){*:not(.lists a){animation:none!important;transition:none!important}
.lists a{transition:none!important}.leaving{display:none}}
@media (prefers-reduced-motion:reduce){::view-transition-group(*),::view-transition-old(*),::view-transition-new(*)
{animation:none!important}}
""".replace("\n", "")


# -- script ------------------------------------------------------------------------------------------------------

# The only script of the page, served as its own file. On wide screens (the board) a task can be dragged into another
# list; the drop submits a copy of the row's own move form, so it is the same POST as the buttons of the "⋯" menu,
# with the same checks. Rows are draggable only on wide screens with a mouse (a long press on a phone must not lift
# a row, also not in landscape) and not while their menu is open (text fields in a draggable row cannot be clicked into in every browser). It also
# puts the cursor into the title field when a "+" unfolds. It sets classes, never styles. The columns of the board
# are all as tall as the tallest (`align-items:stretch`), so a short or empty list is still a full drop target.
SCRIPT = """(function () {
  "use strict";
  var wide = window.matchMedia("(min-width:900px) and (pointer:fine)"), dragged = null;
  function element(target) { return target && target.nodeType === 1 ? target : target && target.parentElement; }
  function panelOf(target) { var e = element(target); return e ? e.closest("section.panel") : null; }
  function arm() {
    document.querySelectorAll("li.task:not(.leaving)").forEach(function (row) {
      var menu = row.querySelector("details");
      row.draggable = wide.matches && !(menu && menu.open);
    });
  }
  function mark(panel) {
    document.querySelectorAll("section.panel.over").forEach(function (p) {
      if (p !== panel) { p.classList.remove("over"); }
    });
    if (panel) { panel.classList.add("over"); }
  }
  function target(event) {
    var panel = panelOf(event.target);
    return dragged && panel && panel !== panelOf(dragged) ? panel : null;
  }
  function hidden(form, name, value) {
    var input = document.createElement("input");
    input.type = "hidden"; input.name = name; input.value = value;
    form.appendChild(input);
  }
  arm();
  if (wide.addEventListener) { wide.addEventListener("change", arm); }
  document.addEventListener("toggle", function (event) {
    var d = event.target;
    if (d.matches && d.matches("details.new") && d.open) { d.querySelector("input[name=titel]").focus(); }
    arm();
  }, true);
  document.addEventListener("dragstart", function (event) {
    var e = element(event.target), row = e ? e.closest("li.task") : null;
    if (!row || !row.draggable || e.closest("a")) { return; }  // a link in a description drags as a link
    dragged = row;
    row.classList.add("dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", "");
  });
  document.addEventListener("dragend", function () {
    if (dragged) { dragged.classList.remove("dragging"); }
    dragged = null;
    mark(null);
  });
  document.addEventListener("dragover", function (event) {
    var panel = target(event);
    mark(panel);
    if (panel) { event.preventDefault(); event.dataTransfer.dropEffect = "move"; }
  });
  document.addEventListener("drop", function (event) {
    var panel = target(event), source = dragged && dragged.querySelector("form.row"), to;
    if (!panel || !source) { return; }
    event.preventDefault();
    mark(null);
    to = panel.id.slice(2);
    window.setTimeout(function () {  // after the drag has ended: a dialog inside it leaves some browsers stuck
      var person, form;
      if (to === "warten") {
        person = window.prompt("Auf wen wartest du?");
        if (!person || !person.trim()) { return; }
      }
      form = source.cloneNode(false);
      source.querySelectorAll("input[type=hidden]").forEach(function (i) { form.appendChild(i.cloneNode(false)); });
      hidden(form, "ziel", to);
      if (person) { hidden(form, "person", person.trim()); }
      form.hidden = true;
      document.body.appendChild(form);
      form.submit();
    }, 0);
  });
}());
"""


# -- icons -------------------------------------------------------------------------------------------------------

def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(width: int, height: int, rows: list[bytes]) -> bytes:
    """An 8-bit RGB PNG from rows of width * 3 bytes."""
    raw = b"".join(b"\x00" + row for row in rows)  # filter type 0 (none) for every row
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b""))


def _distance2(px: float, py: float, a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / (dx * dx + dy * dy)))
    qx, qy = a[0] + t * dx - px, a[1] + t * dy - py
    return qx * qx + qy * qy


@lru_cache(maxsize=None)
def icon(size: int) -> bytes:
    """A white check mark on the theme colour, size x size pixels."""
    background = bytes.fromhex(THEME[1:])
    mark = b"\xff\xff\xff"
    a, b, c = (0.27 * size, 0.52 * size), (0.43 * size, 0.68 * size), (0.74 * size, 0.34 * size)
    width = 0.07 * size
    top, bottom = int(c[1] - width) - 1, int(b[1] + width) + 1
    left, right = int(a[0] - width) - 1, int(c[0] + width) + 1
    rows = []
    for y in range(size):
        if not top <= y <= bottom:
            rows.append(background * size)
            continue
        row = bytearray(background * size)
        for x in range(max(0, left), min(size, right + 1)):
            p = (x + 0.5, y + 0.5)
            if min(_distance2(*p, a, b), _distance2(*p, b, c)) <= width * width:
                row[3 * x:3 * x + 3] = mark
        rows.append(bytes(row))
    return png(size, size, rows)


# -- HTTP --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Route:
    method: str
    page: str  # the name in the log
    kind: str
    arg: Any = None


def route(rest: list[str]) -> Route | None:
    """The route for the path segments after the token, or None."""
    if rest == [""]:
        return Route("GET", "eingang", "page", "eingang")
    if len(rest) == 1 and rest[0] in TABS:
        return Route("GET", rest[0], "page", rest[0])
    if rest == ["manifest.webmanifest"]:
        return Route("GET", "manifest", "manifest")
    if len(rest) == 1 and rest[0] in ICONS:
        return Route("GET", "icon", "icon", ICONS[rest[0]])
    if rest == [SCRIPT_NAME]:
        return Route("GET", "skript", "script")
    if rest == [SETTINGS]:
        return Route("GET", SETTINGS, "settings")
    if rest == ["neu"]:
        return Route("POST", "neu", "add")
    if (len(rest) == 3 and rest[0] == "aufgabe" and rest[1].isascii() and rest[1].isdigit()
            and len(rest[1]) <= 18 and rest[2] in ("liste", "bereich", "text")):
        return Route("POST", {"liste": "verschieben", "bereich": "bereich", "text": "text"}[rest[2]], rest[2],
                     int(rest[1]))
    return None


class BadRequest(Exception):
    pass


def _fields(text: str) -> dict[str, str]:
    """Form or query fields, each at most once."""
    try:
        parsed = urllib.parse.parse_qs(text, keep_blank_values=True, strict_parsing=False, encoding="utf-8",
                                       errors="strict", max_num_fields=MAX_FIELDS)
    except ValueError:
        raise BadRequest() from None
    if any(len(values) != 1 for values in parsed.values()):
        raise BadRequest()
    return {k: v[0] for k, v in parsed.items()}


def make_handler(dashboard: Dashboard) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "merlin-desk", ""
        timeout = 10  # a slow client does not hold a thread forever

        def version_string(self) -> str:
            return self.server_version

        def log_message(self, format: str, *args: Any) -> None:  # the default logs the path, which has the token
            pass

        def _send(self, status: int, body: bytes = b"", content_type: str | None = None,
                  headers: tuple[tuple[str, str], ...] = ()) -> None:
            self.send_response(status)
            for name, value in SECURITY_HEADERS + headers:
                self.send_header(name, value)
            if content_type:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _bare(self, status: int, headers: tuple[tuple[str, str], ...] = ()) -> None:
            """Only the status: no body, and the connection is closed (an unread body is never taken for the next
            request)."""
            self.close_connection = True
            self._send(status, headers=(("Connection", "close"),) + headers)

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            # Also used by the stdlib for malformed requests; its error page would echo parts of the request.
            self._bare(code)
            dashboard.log("-", code)

        def _refuse(self, status: int, page: str = "-", headers: tuple[tuple[str, str], ...] = ()) -> None:
            self._bare(status, headers)
            dashboard.log(page, status)

        def _handle(self) -> None:
            path, _, query = self.path.partition("?")
            segments = path.split("/")
            if len(segments) < 2 or segments[0] != "" or not dashboard.token_matches(segments[1]):
                return self._refuse(404)
            if not dashboard.login_allowed(self.headers.get("Tailscale-User-Login")):
                return self._refuse(403)
            r = route(segments[2:])
            if r is None:
                return self._refuse(404)
            if self.command not in ("GET", "POST"):
                return self._refuse(405, r.page, (("Allow", "GET, POST"),))
            if r.method != self.command:
                return self._refuse(405, r.page, (("Allow", r.method),))
            try:
                if r.method == "GET":
                    self._get(r, query)
                else:
                    self._post(r)
            except BadRequest:
                self._refuse(400, r.page)
            except Exception as e:  # never a traceback or a message to the client
                self._bare(500)
                dashboard.log(r.page, 500, f" type={type(e).__name__}")

        def _get(self, r: Route, query: str) -> None:
            if r.kind == "manifest":
                self._send(200, dashboard.manifest(), "application/manifest+json; charset=utf-8")
                return dashboard.log(r.page, 200)
            if r.kind == "script":
                self._send(200, SCRIPT.encode(), "text/javascript; charset=utf-8")
                return dashboard.log(r.page, 200)
            if r.kind == "icon":
                self._send(200, icon(r.arg), "image/png")
                return dashboard.log(r.page, 200)
            if r.kind == "settings":
                self._send(200, dashboard.render_settings(), HTML_TYPE)
                return dashboard.log(r.page, 200)
            q = _fields(query)
            area = q.get("bereich") or None
            page = q.get("seite", "1")
            if (area is not None and area not in dashboard.areas) or not (
                    page.isascii() and page.isdigit() and 1 <= int(page) <= MAX_PAGE):
                return self._refuse(404, r.page)
            note = dashboard.take_note(q.get("hinweis"))
            try:
                body, status = dashboard.render(r.arg, area, int(page), note), 200
            except StoreError as e:
                body, status = dashboard.error_page(str(e)), 503
            self._send(status, body, HTML_TYPE)
            dashboard.log(r.page, status)

        def _post(self, r: Route) -> None:
            if not dashboard.origin_allowed(self.headers.get("Origin"), self.headers.get("Host")):
                return self._refuse(403, r.page)
            length = self.headers.get("Content-Length")
            if length is None:
                return self._refuse(411, r.page)
            if not (length.isascii() and length.strip().isdigit()):
                return self._refuse(400, r.page)
            if int(length) > MAX_BODY:
                return self._refuse(413, r.page)
            body = self.rfile.read(int(length))
            if len(body) < int(length):
                return self._refuse(400, r.page)
            media = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if media != "application/x-www-form-urlencoded":
                return self._refuse(415, r.page)
            try:
                text = body.decode("ascii")
            except UnicodeDecodeError:
                raise BadRequest() from None
            fields = _fields(text)
            back = dashboard.back_from(fields)
            try:
                if r.kind == "add":
                    note = dashboard.post_add(fields)
                elif r.kind == "liste":
                    note = dashboard.post_move(r.arg, fields)
                elif r.kind == "text":
                    note = dashboard.post_text(r.arg, fields)
                else:
                    note = dashboard.post_area(r.arg, fields)
            except StoreError as e:
                note = Note(str(e), error=True)
            location = dashboard.page_url(back, hinweis=dashboard.put_note(note))
            self._send(303, headers=(("Location", location),))
            dashboard.log(r.page, 303)

        do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _handle

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:  # a client hanging up is no news
        pass


def listen(dashboard: Dashboard, port: int) -> ThreadingHTTPServer:
    """Bind 127.0.0.1:<port>; the caller runs serve_forever(). The only socket code; tests do not run it."""
    return Server((ADDRESS, port), make_handler(dashboard))
