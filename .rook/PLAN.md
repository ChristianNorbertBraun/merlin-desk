# Plan: morning, evening and weekly digests (issue #5)

## Goal

Add four plain-text digests to the MCP port: `GET /digest/morning`, `/digest/evening`, `/digest/weekly` and
`/digest/markdown`. They are built from the store with an injected clock and no language model. Add a
standard-library cron script, `examples/desk-digest.py`, that fetches a digest and prints it, or writes the
Markdown copy. Raise the version to 0.4.0.

## What exists (read before changing)

- `merlin_desk/store.py`: `Store.list(list, area, page, limit<=50, order="newest"|"oldest", closed_days)` returns
  a `Page` that carries `total`. `Store.counts(area, closed_days)` returns the count of every list. Each public
  read holds the lock for exactly one read. `closed_days` already covers "done in the last 7 days" (counts) and
  "Erledigt of the last 30 days" (list). `LIST_NAMES` holds the German list names.
- Missing from the store:
  - Ordering Warten auf by `waiting_since`. `order="oldest"` sorts by `created`, and a task moved into
    `warten` later has a different `waiting_since`.
  - The areas that actually occur in a list. A digest must also show tasks whose area is no longer in the
    config.
- `merlin_desk/bridge.py`:
  - `Bridge.client_for` does the constant-time token check.
  - `make_handler` serves only `POST /mcp`. `do_GET` is `_not_allowed` (405, `Allow: POST`).
  - `_send` always sets `application/json`.
  - `Bridge` has no clock yet.
- `merlin_desk/__main__.py`: `cmd_serve` builds the `Bridge`. `now()` gives aware UTC.
- `tests/fakehttp.py` and `tests/test_bridge.py` drive the real handler over a `FakeConnection`.
  `tests/test_updater.py:148` pins `__version__`.

## Changes

### 1. Store additions (`merlin_desk/store.py`, tests in `tests/test_store.py`)

- **Longest waiting first**:
  - New order value `"waiting"` in `ORDERS`. `_ORDER_BY` gets a fixed clause
    `waiting_since ASC, id ASC`.
  - `Store.list` accepts `order="waiting"` only with `list="warten"`. Any other list gets
    `StoreError("Diese Reihenfolge geht nur bei „Warten auf“.")`.
  - The order lookup becomes keyed so that the clause is never built from an argument.
  - Existing orders, the CLI and the dashboard stay unchanged.
- **Areas in a list**:
  - New method `area_counts(list: str) -> dict[str, int]`, one read under the lock:
    `SELECT area, COUNT(*) … WHERE list = ? GROUP BY area`.
  - It returns every area that occurs, including areas no longer in the config.
  - An unknown list raises a `StoreError`.
- Tests:
  - `order="waiting"` sorts by `waiting_since` and not by `created`. Set up one task created early but moved
    to `warten` late, and one task with an earlier `since`.
  - `order="waiting"` is refused for other lists.
  - `area_counts` counts per area, ignores other lists, and includes an area that is missing from a reopened
    store's `AreaConfig`.

### 2. New module `merlin_desk/digest.py` (text only, reads only through `Store`)

- `Digests(store, clock)` with `morning()`, `evening()`, `weekly()` and `markdown()`, each returning `str`.
  Also `KINDS = ("morning", "evening", "weekly", "markdown")` and `build(kind)`.
- No SQL and no writes. Every store call is one short read, so the module never holds a lock across reads.
  Counts and pages may come from slightly different moments while someone writes (WAL). The text stays
  consistent because each "+N weitere" is computed from the same `Page.total` as its items.
- **Time**:
  - The weekday comes from `clock()` as given (an aware datetime, not converted).
  - Day differences ("seit N Tagen") use UTC dates, like `Dashboard._waited`.
  - `serve` passes a local-time clock (`datetime.now().astimezone()`), so the greeting uses the owner's
    weekday. The store's own comparisons convert to UTC already.
  - Tests inject a fixed aware datetime, so they do not depend on the sandbox time zone.
- **Line format**:
  - `• #<id> <title>`, with `(<area>)` in the evening and weekly lists, and in Markdown.
  - Titles are at most 200 characters and names at most 100, so one line is always much smaller than the
    budget.
- **Area grouping (morning)**:
  - Areas come from `store.area_counts("naechste")`, in config order, then unconfigured areas alphabetically.
  - Each area is read with `store.list("naechste", area=a, order="oldest", limit=50)`.
  - The heading is the area name capitalised (`Privat:`). An unconfigured area is shown under its own name.
    Nothing fails on it.
- **Message budget**: a module constant `MESSAGE_LIMIT = 3800`. Its comment says why: Telegram allows 4096
  UTF-16 units per message, and Hermes cron (default `cron.wrap_response`) adds a header with the job name and
  a footer line around the script's output, so the digest itself must leave room for that wrapper. The number
  4096 appears only in this comment, nowhere else in the code.
- **Length budget**: a helper `fit(head, sections, tail, limit=MESSAGE_LIMIT)`.
  - Each section is a heading plus item lines plus the total.
  - The helper reserves the head, the tail, and every later section's minimum (its heading and a
    "+N weitere" line).
  - It then adds item lines greedily. When a section cannot show everything, it ends with
    `+N weitere` (N = total − shown).
  - Length is measured in UTF-16 code units (`len(s.encode("utf-16-le")) // 2`). Telegram counts that way,
    so emoji in titles cannot push a message over the limit.
- **Morning**:
  - `Guten Morgen! Heute ist <Wochentag>.`
  - Nächste Schritte grouped by area, or when empty: `Keine nächsten Schritte – ein guter Moment, den
    Eingang zu sortieren.`
  - Last line: `Eingang: N zu sortieren · Warten auf: N` (from `counts()`).
- **Evening**:
  - `Offen in Nächste Schritte: N`, followed by the list (oldest first). When empty: `Keine offenen
    nächsten Schritte.`
  - Last line: `Was beschäftigt dich, was steht morgen an? Antworte einfach hier.`
  - No weekday logic.
- **Weekly**, opening with `Wochenrückblick`:
  - Eingang: the oldest first, at most 10 (`order="oldest", limit=10`), then `+N weitere`.
  - Warten auf: `• #id title – <Person>, seit N Tagen`, longest first (`order="waiting"`).
  - Irgendwann/Vielleicht: the count and the 3 oldest.
  - `Erledigt in den letzten 7 Tagen: N` (`counts(closed_days=7)["erledigt"]`).
  - Each empty section gets a friendly one-liner.
  - Ends with `Antworte hier oder öffne das Dashboard.`
- **Markdown**:
  - First line: `> Erzeugt von merlin-desk am <YYYY-MM-DD HH:MM>. Änderungen an dieser Datei gehen beim
    nächsten Abruf verloren.`
  - Then `# Aufgaben`, one `## <Liste> (N)` per open list, and `## Erledigt (letzte 30 Tage) (N)`.
  - Every list is read completely, page by page with `limit=50`. Each page is its own read.
  - Items are `- #id title (area[, wartet auf X seit YYYY-MM-DD][, erledigt am YYYY-MM-DD])`. They are not
    checkboxes, because the file is read-only.
  - Markdown-special characters in titles and names are backslash-escaped, so a title cannot add headings or
    links.
  - Verworfen and notes are not included.
  - Interpretation: the message limit is for messages. The Markdown file is a complete copy and is not cut. The
    PR description will say so.
- The module never receives the dashboard token or any URL. No text contains a link.

### 3. Routes in `merlin_desk/bridge.py`

- `Bridge.__init__` gets a required keyword `clock` and builds `self.digests = digest.Digests(store, clock)`.
- `_send` gets a `content_type` parameter. The default stays JSON.
- New `do_GET`, using the same checks and order as `do_POST`:
  - loopback `Host` (403)
  - no `Origin` (403)
  - path: `/digest/<kind>` with a known kind; `/mcp` → 405 `Allow: POST` (unchanged); anything else → 404
  - bearer token (401 with `WWW-Authenticate: Bearer`)
- On success: 200, `text/plain; charset=utf-8`, `Cache-Control: no-store`, body UTF-8.
- On failure:
  - A `StoreError` → 503 with its German message as plain text (BUSY/BROKEN never contain internals).
  - Any other exception → 500 `INTERNAL`, and only the exception type is logged.
- `do_PUT`, `do_DELETE` and `do_PATCH` stay 405.
- Log line: `mcp client=<c> digest=<kind> status=<s> out=<bytes>`. It never contains text.

### 4. `merlin_desk/__main__.py`

- `cmd_serve` passes `clock=lambda: datetime.now().astimezone()` to `Bridge`.
- Update the module docstring and the `serve` help with the digest routes.

### 5. `examples/desk-digest.py` (+ `examples/desk-digest.toml`)

- Standard library only, made for Hermes cron (`--script`, `--no-agent`).
- Constants at the top:
  - `CONFIG = Path.home() / ".config/merlin-desk/digest.toml"`
  - `KINDS`
  - the German error line: `Der Überblick vom Schreibtisch konnte nicht abgerufen werden.`
- `main(argv0=sys.argv[0], config=CONFIG, fetch=fetch, out=sys.stdout) -> int`:
  - The kind comes from the file name: `desk-<kind>.py` with kind in morning/evening/weekly/markdown.
    Anything else is an error.
  - The config file is read with `tomllib` and holds `url`, `token` and, for markdown, `markdown_path`.
  - The URL must be `http://127.0.0.1|localhost|[::1]:<port>`, so the token never leaves the machine.
  - `fetch(url, token, timeout)` uses `urllib.request` with `ProxyHandler({})`, so no proxy from the
    environment sees the token. Non-200 is an error.
  - morning/evening/weekly: print the text.
  - markdown:
    1. Write to a `tempfile.NamedTemporaryFile` in the target directory.
    2. Flush and fsync it.
    3. `os.replace` it onto the target.
    4. Print nothing. On error, remove the temp file.
  - Any exception, including a bad config, a bad file name or HTTP errors: print exactly the one German line
    to stdout and return 1. No details, no token.
- `examples/desk-digest.toml`: commented example config.
- The README says to copy `examples/desk-digest.py` four times into `~/.hermes/scripts/` as
  `desk-morning.py`, `desk-evening.py`, `desk-weekly.py` and `desk-markdown.py`, each with mode 700
  (for example `install -m 700 examples/desk-digest.py ~/.hermes/scripts/desk-morning.py`). It says not to
  symlink them: Hermes runs `--script` files only from `~/.hermes/scripts/` and refuses links that point out
  of it.

### 6. Version and docs

- `merlin_desk/version.py`: `__version__ = "0.4.0"`.
- `tests/test_updater.py:148`: expect `0.4.0`.
- README:
  - A "Digests" section with the routes, the script, its config, the copy-not-symlink install (step 5),
    the Sunday note (Hermes runs weekly instead of evening), and why digests stay below `MESSAGE_LIMIT`
    (room for Hermes' header and footer).
  - Update the `serve` paragraph.

## Tests

All tests use a fake connection, a `tempfile` state directory and a fixed aware clock. There is no socket and no
real home.

- `tests/test_digest.py` (module level, `Digests` with a real `Store` in a temp dir):
  - **Morning**:
    - The weekday name comes from the clock. A Thursday clock gives `Donnerstag`. A clock just after midnight
      with a +01:00 offset gives the local weekday.
    - Tasks are grouped by area in config order.
    - The counts line matches exactly.
    - An empty Nächste Schritte gives the one-liner and no empty heading.
  - **Evening**: count and list, the closing question, the empty case.
  - **Weekly**:
    - The Eingang oldest first and capped at 10 with `+N weitere`.
    - Warten auf longest first with the person and the exact `seit N Tagen`.
    - The Irgendwann count and the 3 oldest.
    - The 7-day done count excludes older and dropped tasks.
    - The exact closing line.
  - **Markdown**:
    - The first line, all open lists, and Erledigt within 30 days only.
    - Verworfen is absent.
    - The escaping of a title like `# [x](http://a)`.
  - **Limit**: 500 tasks with 200-character titles spread across `naechste`, `eingang`, `warten` and
    `irgendwann`. Each of morning, evening and weekly is ≤ `digest.MESSAGE_LIMIT` UTF-16 units and ends its
    truncated sections with the correct `+N weitere`. Repeat with emoji titles. The tests import the constant
    instead of repeating a number, and `fit` has no other default.
  - **Unconfigured area**: tasks are added under `beruflich`, then the store is reopened with
    `AreaConfig(("privat",), "privat")`. The morning digest shows a `Beruflich` group and nothing raises.
  - **Two threads**: one thread adds and moves tasks in a loop while another builds all four digests in a loop
    on the same `Store`. Neither raises, every message digest stays ≤ `MESSAGE_LIMIT`, and the final counts match.
- `tests/test_bridge.py`:
  - `setUp` passes `clock`.
  - Each `GET /digest/<kind>` with either client token returns 200, `text/plain; charset=utf-8` and the same
    text as `Digests.build(kind)`.
  - No token, a wrong token or a non-Bearer header → 401. A foreign Host or any `Origin` → 403.
  - `/digest/other` and `/digest/` → 404. `GET /mcp` is still 405 `Allow: POST`. `POST /digest/morning` → 404.
  - A `StoreError` from the store (mocked) → 503 with the German message. Any other exception → 500 without
    details.
  - The log line has `digest=<kind>` and contains no task title.
  - **No token in a digest**:
    - Create a `dashboard-token` value and add tasks.
    - Check that none of the four digests contains that token, `http` or `/` followed by it.
    - Check that `digest.py` does not import `dashboard` or `config`.
- `tests/test_store.py`: the tests from step 1.
- `tests/test_example_digest.py` (loads `examples/desk-digest.py` via `importlib.util.spec_from_file_location`,
  with a config in a temp dir and a fake fetch):
  - The kind comes from each of the four names, and the URL used is `<url>/digest/<kind>`.
  - The token is passed to fetch.
  - Printed text equals the fetched text.
  - markdown writes the file, prints nothing, replaces an existing file, and leaves no temp file behind.
  - Each of these gives the one German line and exit code 1:
    - a fetch that raises
    - a missing or invalid config
    - a non-loopback URL
    - `desk-digest.py` or `desk-foo.py` as the name
    - an unwritable markdown target

    The token and the exception text are never printed.
  - The default `fetch` builds an opener without proxies. Check this with `mock` on
    `urllib.request.build_opener`, not with a request.
- `tests/test_updater.py`: the version is `0.4.0`.

Verification: `python3 -m unittest discover -s tests` passes with no network.

## Out of scope

- The Hermes side (cron jobs, schedules, prompts), installing the script, and sending messages.
- Calendars, due dates, and any weekday logic in the evening digest.
- Notes in any digest. Verworfen anywhere.
- Changes to the task model or the schema. No migration is needed, because the new store methods only read.
- Any change to the dashboard.
