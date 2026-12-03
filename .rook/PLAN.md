# Plan: the dashboard as a script-free web app (issue #4)

Revised after review: (1) an optional `[dashboard] origin` so the POST check does not depend on the `Host` header
that `tailscale serve` passes on; (2) "Rückgängig" after a move to Verworfen or Erledigt, so a mis-tap can be undone
from the dashboard.

## Context (what exists)

- `merlin_desk/store.py` has every task operation the dashboard needs: `add` (duplicate check inside one
  `BEGIN IMMEDIATE`, returns `AddResult` with `duplicate_of`), `move(task_id, to, *, person, source, force)` (raises
  `DuplicateError` when a closed task goes back next to a likely duplicate; sets `waiting_since` to now on a move to
  `warten`), `done`, `change` (area), `history`, `list` (paged, `Page`), `counts`, plus `LIST_NAMES`,
  `AREA_REASON_NAMES` and German `StoreError` messages. It is thread-safe (one RLock, WAL, busy_timeout); its
  clock is injected and timestamps are `%Y-%m-%dT%H:%M:%SZ` in UTC.
- Missing in the store: "Erledigt, last 30 days" (`list(list="erledigt")` and `counts()` cover all closed tasks),
  and a way to put a task back into Warten auf with its old `waiting_since` (needed for "Rückgängig").
- `merlin_desk/bridge.py` is the MCP endpoint; its pattern (`Bridge` object with an injectable `out` for the log,
  `make_handler(obj)` returning a `BaseHTTPRequestHandler` subclass, `listen(obj, port)` the only socket code) is
  the template for the dashboard.
- `tests/test_bridge.py` defines `FakeConnection` and `Response`, which drive the real handler class without a
  socket.
- `merlin_desk/__main__.py` `cmd_serve` starts only the MCP endpoint. `config.py` has `[server]`, `[areas]`,
  `[update]` and `load_token`. `__version__` is `0.2.0`.

## Files to change

| File | Change |
|---|---|
| `merlin_desk/store.py` | `closed_days` for `list` and `counts`; `since` for `move` to `warten` (see below) |
| `merlin_desk/config.py` | `DashboardConfig` (`port`, `login`, `origin`), `load_dashboard`, `Paths.dashboard_token()`; docstring |
| `merlin_desk/dashboard.py` | new: the dashboard (pages, forms, flash notes, undo, icons, manifest, HTTP handler, `listen`) |
| `merlin_desk/__main__.py` | `serve` starts both servers; `config-check` shows the dashboard port, login and origin; docstring |
| `merlin_desk/version.py` | `__version__ = "0.3.0"` |
| `tests/fakehttp.py` | new: `FakeConnection` and `Response` moved here from `test_bridge.py` |
| `tests/test_bridge.py` | import `FakeConnection`, `Response` from `fakehttp` (no other change) |
| `tests/test_dashboard.py` | new: the dashboard tests |
| `tests/test_store.py` | tests for `closed_days` and `move(..., since=...)` |
| `tests/test_config.py` | tests for `[dashboard]` (including `origin`) and the token file |
| `tests/test_cli.py` | tests for `serve` with both `listen` functions mocked (no socket) |
| `README.md`, `examples/config.toml` | the dashboard section, `[dashboard]` example with `origin`, how to get the URL |

## Approach

### 1. Store

**Erledigt of the last N days.**
- `Store.list(..., closed_days: int | None = None)`: when set, adds `AND closed >= ?`, where the bound is computed
  inside the store from its own clock (`now - closed_days days` in the same `%Y-%m-%dT%H:%M:%SZ` format, so
  string comparison is correct). Only allowed with `list="erledigt"`, else `StoreError`. Must be an int ≥ 1.
- `Store.counts(area=None, closed_days=None)`: when set, the `erledigt` count only counts tasks closed in that
  window (one extra `SELECT COUNT(*)` with parameters); other lists unchanged.

**Back to Warten auf with the old date** (for "Rückgängig", so a task ticked by mistake in Warten auf lands there
unchanged: same person, same days waited).
- `Store.move(..., since: str | None = None)`: only allowed with `to == "warten"` (else `StoreError`); must parse as
  `%Y-%m-%dT%H:%M:%SZ` and not lie after the store's clock (else the German `StoreError` "Ungültiges Datum.").
  When given it is stored as `waiting_since` instead of now; the history events (`list`, `person`) keep `at` = now
  as for every move. Everything else in `move` is unchanged and still runs in the one write transaction.

No schema change, no migration.

### 2. Config

- `[dashboard]` section:
  - `port` (int 1024–65535, default 8774); equal to the `[server]` port → `ConfigError("[dashboard] port must
    differ from [server] port")` in `load_dashboard(path, server: ServerConfig)`.
  - `login` (optional string; non-empty, at most 200 characters, no whitespace or control characters).
  - `origin` (optional string, new): the address the phone uses, for example `"https://merlin.example.ts.net:8444"`.
    Validated with `urllib.parse.urlsplit`: ASCII only, at most 200 characters, scheme `https` or `http`, a
    hostname, no user info, path empty or `/`, no query, no fragment, port (if any) 1–65535. Stored in normalised
    form by one shared function `normalise_origin(value) -> str | None`: scheme and host lowercased, the default
    port (443 for https, 80 for http) dropped, no trailing slash. Invalid → `ConfigError("[dashboard] origin must be
    scheme://host[:port] without a path")`.
- `Paths.dashboard_token()`: path `conf / "dashboard-token"`. If it exists, read it with `load_token` (≥ 32
  characters of `[A-Za-z0-9_-]`). Otherwise create the config directory (0700) and the file with
  `os.open(O_CREAT | O_EXCL | O_WRONLY, 0o600)`, write `secrets.token_urlsafe(32)` (43 characters); on
  `FileExistsError` (a second start won the race) read it instead. The name does not match the `token-*` glob, so
  it is never taken for an MCP client.

### 3. `merlin_desk/dashboard.py`

**Object.** `Dashboard(store, token, login, origin, clock, out=None)`: holds the store, the path token, the optional
login, the optional normalised origin, an injected clock (for "days waited" and flash expiry), a log lock, the
flash notes and the icon PNGs (built once). No SQL; only `Store` methods and store constants. Source for every
write is `"dashboard"`.

**Routes** (everything under `/<token>/`; the first path segment is compared to the token with
`hmac.compare_digest`):

| Method | Path | Page name in the log | What |
|---|---|---|---|
| GET | `/<token>/` and `/<token>/<liste>` (`eingang`, `naechste`, `warten`, `irgendwann`, `erledigt`) | the list key | the list page; query `bereich` (a configured area or absent = Alle), `seite` (int ≥ 1), `hinweis` (flash key) |
| GET | `/<token>/manifest.webmanifest` | `manifest` | the web app manifest |
| GET | `/<token>/icon-192.png`, `icon-512.png`, `apple-touch-icon.png` (180 px) | `icon` | PNG icons |
| POST | `/<token>/neu` | `neu` | add to Eingang (`titel`, `bereich` = `auto` or an area, optional `trotzdem=1`) |
| POST | `/<token>/aufgabe/<id>/liste` | `verschieben` | move (`ziel` in the six lists, `person` for `warten`, optional `seit` for `warten`, optional `trotzdem=1`); tick = `ziel=erledigt`; "Rückgängig" uses this route too |
| POST | `/<token>/aufgabe/<id>/bereich` | `bereich` | `store.change(id, area=...)` |

Every POST form also carries `zurueck_liste`, `zurueck_bereich`, `zurueck_seite`; they are validated against the
fixed sets and only used to build the redirect, never echoed raw. Unknown query values or unknown sub-paths under
the token give a bare 404.

**Gate, in this order, for every method** (`do_GET`, `do_POST`, and `do_HEAD`/`do_PUT`/`do_DELETE`/`do_PATCH`/
`do_OPTIONS` through the same gate, so a wrong path is a 404 for every method):
1. First path segment ≠ token → bare 404.
2. `login` set and `Tailscale-User-Login` header missing or not equal (constant-time compare) → bare 403.
3. Method other than GET/POST → bare 405 with `Allow: GET, POST`; POST to a GET route or GET to a POST route → 405.
4. POST, Origin check (`origin_allowed(headers)`), two modes:
   - **`[dashboard] origin` set:** the request's `Origin` header, normalised with the same `normalise_origin`
     (invalid, missing or `null` → refused), must equal the configured value (both already lowercased, so the
     compare is case-insensitive; `hmac.compare_digest` not needed, the value is not secret). `Host` is not read
     at all, so a proxy that rewrites `Host` to `127.0.0.1:8774` does not matter.
   - **not set:** the review's fallback, unchanged from the first plan: `Origin` missing, `null`, or its
     `urlsplit(...).netloc` (lowercased) not equal to the `Host` header (lowercased) → refused.
   Refused → bare 403, nothing read or written.
   Then `Content-Length` required (411), digits only (400), at most 16 kB (413), body read fully (400 if short),
   `Content-Type` `application/x-www-form-urlencoded` (415), parsed with `urllib.parse.parse_qs(...,
   max_num_fields=20, encoding="utf-8", errors="strict")` (decode error → 400). Responses before the body is read
   set `Connection: close`.
5. POST result: always `303 See Other` with `Location: /<token>/<liste>?bereich=…&seite=…&hinweis=<key>` built from
   validated values only, `Content-Length: 0`.

**Flash notes** (results a redirect cannot carry in the URL without putting task text into it): an in-memory dict
`key -> (expires, note)` under a lock, keys from `secrets.token_urlsafe(16)`, at most 100 entries (oldest
dropped), expiry 15 minutes by the injected clock, read once. A note is one of:
- a `StoreError` message (validation, "Nichts geändert.", busy, "steht schon in …") shown as a German error line;
- a duplicate on add: "schon da: #id Titel (Liste)" plus a form "Trotzdem anlegen" (POST `/neu` with hidden
  `titel`, `bereich`, `trotzdem=1`);
- a `DuplicateError` on move: its message plus "Trotzdem verschieben" (hidden `ziel`, `person`, `seit`,
  `trotzdem=1`);
- a short success line ("Angelegt in Eingang (privat, Regel: …)" using `AREA_REASON_NAMES`);
- **new: an undoable move.** After a successful move to `verworfen` or `erledigt` (including the tick), the handler
  has read the task's previous list, person and `waiting_since` from the store (`store.get(id)` before the move;
  the move itself is still one store transaction, and a race in between only means the undo offers the list seen
  before the move). The note says "#id „Titel“ verworfen." / "#id „Titel“ erledigt." and carries a POST form
  "Rückgängig" to `/<token>/aufgabe/<id>/liste` with hidden `ziel` = the previous list, and, when the previous list
  was `warten`, hidden `person` = the old person and `seit` = the old `waiting_since`; plus the usual `zurueck_*`
  fields pointing at the page the owner is on. No `trotzdem`, so a back-move of a closed task next to a likely
  duplicate gives the normal `DuplicateError` note with "Trotzdem verschieben" (which keeps `person` and `seit`).
  All values in the form are escaped attribute values; the title is shown as escaped text. A move into
  `erledigt`/`verworfen` from another closed list (Erledigt → Verwerfen) is undoable the same way.
  The undo is a plain move: if the task was moved again in the meantime, the store's answer (for example
  "steht schon in …") is shown as for any move.
An unknown or expired `hinweis` is ignored (page renders without a note, not a 404).

**Page** (server-rendered, one function per part, every dynamic value through one `esc()` =
`html.escape(value, quote=True)`; attribute values always double-quoted):
- `<head>`: `meta charset`, `viewport` (`width=device-width, initial-scale=1, viewport-fit=cover`),
  `apple-mobile-web-app-capable=yes`, `mobile-web-app-capable=yes`, `apple-mobile-web-app-status-bar-style`,
  `apple-mobile-web-app-title=Merlin`, `theme-color` (light and dark variants via `media`), `link rel=manifest`,
  `link rel=apple-touch-icon`, `link rel=icon`, one inline `<style>`.
- Top: the add form (text input `titel`, `required`, `maxlength=200`, `enterkeyhint=done`; area switch as radio
  buttons "Automatisch" (default → `area=None`, `area_reason=None`, so the store's rules decide) and one per
  configured area (→ `area`, `area_reason="gesagt"`); submit "Erfassen").
- The flash note (if any) directly below the add form, so "Rückgängig" is in reach right after the tap.
- Tabs: Eingang, Nächste Schritte, Warten auf, Irgendwann/Vielleicht, Erledigt (from `LIST_NAMES`) with counts from
  `store.counts(area, closed_days=30)`; the active tab marked with `aria-current="page"`.
- Area filter: Alle plus one link per configured area (label: area name capitalised), keeping the current list.
- Task list: `store.list(list, area, page, limit=20, closed_days=30 if erledigt)`; per task the title, the area,
  the note (if any, in a `<details>` or a small paragraph), for Warten auf "wartet auf <person> seit N Tagen"
  (N = UTC date of the clock minus the date of `waiting_since`, "seit heute" for 0, "seit 1 Tag" for 1), for
  Erledigt the date. Actions per task, each a small POST form: "Erledigt" (tick), buttons for the other lists
  (Eingang, Nächste Schritte, Irgendwann/Vielleicht, Verwerfen), a text input `person` with button "Warten auf",
  and a button per other area ("→ beruflich"). The current list's own button is not shown.
- Paging links "Zurück"/"Weiter" when `page.pages > 1`.
- No `<script>`, no `on*` attribute, no `style=` attributes needed (CSS only in the `<style>` element).

**CSS** (mobile first): `color-scheme: light dark`, a light palette and `@media (prefers-color-scheme: dark)`
overrides; `max-width: 40rem` centred, `box-sizing: border-box`, inputs `width: 100%`, flex rows with `flex-wrap`,
`overflow-wrap: anywhere` for titles and notes (long words do not cause horizontal scrolling at 375 px); buttons,
links in tabs and radio labels `min-height: 44px; min-width: 44px`; tabs scroll inside their own row if needed
(`overflow-x: auto` on the tab bar only), never the page.

**Manifest** (`application/manifest+json; charset=utf-8`): `name` "Merlins Schreibtisch", `short_name` "Merlin",
`lang` "de", `start_url` and `scope` `/<token>/`, `display` "standalone", `theme_color`, `background_color`, icons
192 and 512 (`purpose` "any"). Built with `json.dumps`.

**Icons**: a minimal PNG writer with `zlib` and `struct` (signature, IHDR 8-bit RGB, one IDAT with filter byte 0 per
row, IEND, CRC via `zlib.crc32`). The picture: a filled square in the theme colour with a white check mark drawn by
a distance test against two line segments. Generated once in `Dashboard.__init__` for 180, 192, 512. Served as
`image/png` with the same security headers.

**Headers on every response** (pages, manifest, icons, redirects and bare errors):
`Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; manifest-src 'self';
form-action 'self'; base-uri 'none'; frame-ancestors 'none'`, `Cache-Control: no-store`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`. HTML is `text/html; charset=utf-8`.

**Handler** (the owner's inert-page pattern): `BaseHTTPRequestHandler` subclass with
`protocol_version = "HTTP/1.1"`, `timeout = 10`, `server_version, sys_version = "merlin-desk", ""`,
`log_message` writing nothing, `send_error(code, message=None, explain=None)` overridden to send only the status
line, the security headers, `Content-Length: 0` and `Connection: close` (also used by the stdlib for malformed
request lines). An unexpected exception in a route: log `dashboard page=<name> status=500 type=<ExceptionType>`
and send a bare 500. `StoreError` on GET (for example busy) renders a short German error page with status 503,
the message from the store only.

**Server**: `class Server(ThreadingHTTPServer)` with `daemon_threads = True` and `handle_error` doing nothing.
`listen(dashboard, port)` binds `127.0.0.1:<port>`; the only socket code, not run by tests.

**Log**: one line per request, `dashboard page=<name> status=<code>`, to `out` or stdout under a lock. Page names
come from a fixed set (`-` for anything refused before routing). Never the path, the query, the token, the login,
the `Origin`/`Host` or any form value.

### 4. `serve`

`cmd_serve` loads `load_dashboard` (port collision or a bad `origin` is a `ConfigError` → `config error: …`, exit
1) and `paths.dashboard_token()`, opens the store, binds the MCP server, then the dashboard server. An `OSError`
when binding the dashboard closes the MCP server and prints
`config error: [dashboard] port <port> cannot be used on 127.0.0.1 (<ErrorName>, is it busy?)`, exit 1 (the MCP
bind keeps its existing message). The dashboard's `serve_forever` runs in a daemon thread, the MCP server in the
main thread; on exit both get `shutdown`/`server_close`. The start line adds `dashboard on 127.0.0.1:<port>`
(never the token). `config-check` adds `dashboard port <port>`, `login on/off` and `origin <value>` or
`origin from Host`.

### 5. README and example config

The dashboard section: how to get the URL (`https://<machine>.<tailnet>.ts.net[:port]/<token>/`, the token in
`dashboard-token`), the `tailscale serve` hint (setup itself is out of scope), and: **set `[dashboard] origin` to
the address the phone uses** (scheme, host and port as in the browser's address bar, no path), because the proxy
may pass a different `Host` to the service; without it POSTs are accepted only when `Origin` matches `Host`. The
"Rückgängig" note after Verwerfen/Erledigt is mentioned. `examples/config.toml` gets a commented `[dashboard]`
block with `port`, `login` and `origin`.

## Tests (all without a socket; time from a fixed clock)

`tests/fakehttp.py` holds the moved `FakeConnection`/`Response`; `test_bridge.py` still passes unchanged otherwise.

`tests/test_dashboard.py` (store in a `tempfile` directory, `Dashboard(..., clock=lambda: NOW, out=StringIO())`,
requests through `make_handler(dashboard)` on a `FakeConnection`):
- Access: wrong token, no token, token prefix, `/`, `/favicon.ico` → 404 with empty body (for GET, POST, PUT);
  with `login` set: missing or other `Tailscale-User-Login` → 403 empty, correct → 200; without `login` the header
  is not needed.
- Origin, mode without `origin` (Host rule): no `Origin`, `Origin: null`, other host, other port → 403 and nothing
  written (store count unchanged); `Origin` netloc equal to `Host` → 303 with a `Location` under the token.
- Origin, mode with `origin = "https://merlin.example.ts.net:8444"`:
  - `Host: 127.0.0.1:8774`, `Origin: https://merlin.example.ts.net:8444` → 303, task created;
  - the same with `Origin: HTTPS://Merlin.Example.TS.net:8444` → 303 (case-insensitive);
  - `Host: 127.0.0.1:8774` with `Origin: https://evil.example` → 403, nothing written;
  - another port (`:8443`), another scheme (`http://…:8444`), `null`, a missing `Origin`, and an `Origin` equal to
    the `Host` (`http://127.0.0.1:8774`) → 403, nothing written (the Host rule is off in this mode);
  - with `origin = "https://merlin.example.ts.net"` (default port dropped) a request with
    `Origin: https://merlin.example.ts.net` → 303.
- Methods and body: GET on a POST route and POST on a page → 405; oversize body → 413; missing length → 411.
- Headers: every response kind (page, manifest, icon, redirect, 404, 403) has the exact CSP, `no-store`, `nosniff`,
  `no-referrer`; `Server` is `merlin-desk` and contains no "Python"; error bodies are empty.
- No script: every page (all five lists, each area filter, with flash notes of every kind including the
  "Rückgängig" note, with hostile task data) is parsed with `html.parser.HTMLParser`; the test fails on any
  `script` tag or any attribute whose name starts with `on`; plus a raw check for `<script` (case-insensitive).
- Escaping: a task titled `<b onclick=x>` with note `"><img src=x>` (and a person `<i>` in Warten auf) renders no
  `b`, `img` or `i` element (parser), and the escaped text (`&lt;b onclick=x&gt;`, `&quot;&gt;&lt;img src=x&gt;`)
  is in the body; the same for the "Rückgängig" note of that task dropped from Warten auf (hidden `person` value
  parsed back by the parser equals `<i>`).
- Pages: tab labels and counts (including Erledigt counting only the last 30 days: one task closed 31 days ago is
  neither counted nor listed); area filter narrows list and counts; Warten auf shows the person and "seit 3 Tagen"
  for a task waiting since 3 days before the clock; paging links.
- Add: no switch → rule applies (rule `Kunde Meier` → beruflich), area from the store's answer; switch →
  `area_reason` gesagt; duplicate → redirect, the followed page shows "schon da: #1 …" and a "Trotzdem anlegen"
  form; submitting it creates the second task; empty title → the store's German message is shown.
- Move/tick/area: tick moves to Erledigt; move to Warten auf without person shows the store's message, with person
  moves; area switch calls `change` (history shows source `dashboard`); moving a closed task back next to a
  duplicate shows the message and "Trotzdem verschieben" works; nothing is ever deleted (no route for it, verworfen
  only by move).
- Undo (helper: parse the "Rückgängig" form from the followed page with `HTMLParser`, submit its fields as they
  are):
  - drop a task from Nächste Schritte ("Verwerfen"), follow the 303, the page shows the note with a "Rückgängig"
    form whose hidden `ziel` is `naechste` and which has no `trotzdem`; submit it → 303; the task is in
    `naechste`; `store.history(id)` has the list events `naechste → verworfen` and `verworfen → naechste`, both with
    source `dashboard`;
  - tick a task in Warten auf (person "Frau Kern", waiting since 3 days before the clock), follow, submit
    "Rückgängig" → the task is in `warten` with person "Frau Kern" and the old `waiting_since`, the page shows
    "seit 3 Tagen"; history has `warten → erledigt` and `erledigt → warten` with source `dashboard`;
  - undo next to a duplicate: drop task A, add a likely duplicate B with "Trotzdem"-free add (B is created because
    A is closed), submit A's "Rückgängig" → the `DuplicateError` note with "Trotzdem verschieben" is shown and A is
    still in `verworfen`; submitting "Trotzdem verschieben" puts A back into its old list;
  - no "Rückgängig" after a move to an open list (for example Eingang → Nächste Schritte) or an area switch.
- Flash: a note is shown once, an expired or unknown `hinweis` is ignored.
- Manifest: valid JSON, German name, `display` standalone, `start_url` under the token, `theme_color`, icons listed;
  the page has the Apple meta tags and links.
- Icons: each PNG starts with the signature, IHDR width/height are 180/192/512, the IDAT decompresses to
  `height * (1 + 3 * width)` bytes, CRCs are correct.
- Mobile/CSS: the page has the viewport meta, `prefers-color-scheme: dark`, `min-height: 44px`; no fixed width
  above 375 px in the CSS (a regex over `width:` values in px).
- Log: requests with a hostile title, a note, a person, a login, a configured origin and several refusals; the log,
  stdout and stderr contain none of the token, the title marker, the login, the origin's host; each line matches
  `^dashboard page=[a-z-]+ status=\d{3}$`.
- Threads: two threads post the same title to `/neu` at once (barrier) → both get 303, the store has one task, one
  of the two flash notes is "schon da".

`tests/test_store.py`:
- `list(..., closed_days=30)` and `counts(closed_days=30)` with tasks closed 1 and 31 days before an injected
  clock; `closed_days` with another list or a non-positive value is refused.
- `move(id, "warten", person=..., since=T)` stores `waiting_since == T` and history events with `at` = now;
  `since` with another target list, a malformed value, or a value after the clock → `StoreError`, nothing written;
  without `since` the behaviour is unchanged (`waiting_since` = now).

`tests/test_config.py`: `[dashboard]` defaults (no login, no origin), custom port and login, bad port, bad login,
port equal to the MCP port; `origin`: valid values normalised (`HTTPS://Merlin.Example.ts.net:8444/` →
`https://merlin.example.ts.net:8444`, `https://x.ts.net:443` → `https://x.ts.net`), refused values (a path `/a`, a
query, a fragment, user info, scheme `ftp`, no host, port 0 or 70000, non-ASCII, an empty string);
`dashboard_token()` creates a 43-character URL-safe token with mode 600 in a temp directory, returns the same token
on the second call, refuses a short token file.

`tests/test_cli.py`: `serve` with `bridge.listen` and `dashboard.listen` mocked: the dashboard `listen` raising
`OSError(errno.EADDRINUSE)` gives exit 1 and a `config error: [dashboard] port 8774 …` line and closes the MCP
server; equal ports and a bad `origin` give a config error before any bind; the configured origin reaches the
`Dashboard` object; the start line contains no token; the token file is created in the temporary config directory;
`config-check` prints the origin line.

Verification: `python3 -m unittest discover -s tests` passes with no network. Manually (not part of the tests): run
`serve` on the Pi, open the URL in Safari's responsive mode at 375 px in light and dark mode, add to the iPhone home
screen through `tailscale serve`, set `[dashboard] origin` to the phone's address and check that adding, ticking
and "Rückgängig" work from the phone.

## Out of scope

- A password login, a service worker, offline mode, any JavaScript, the digests.
- Setting up `tailscale serve`; finding out whether it rewrites `Host` (the `origin` setting makes that irrelevant).
- A Verworfen tab or a search page; undo is offered only in the note right after the move (15 minutes, once), not
  later and not for moves into open lists or area switches.
- Editing title, note or the person waited on from the dashboard (the area switch is the only `change` the issue
  asks for), a task's history page, area rules on the dashboard.
- Changes to the task model or the schema; changes to the MCP endpoint beyond the test helper move (the MCP tools do
  not get `since`).
- Deleting anything: dropping a task is a move to `verworfen` (the "Verwerfen" button), which is then hidden and can
  be undone through "Rückgängig".
