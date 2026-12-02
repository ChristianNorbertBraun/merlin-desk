# Plan: the task store and its command line (issue #2, second revision after review)

## Summary

Add `merlin_desk/store.py` (SQLite store with the GTD lists, areas, area rules, a task history of moves and edits,
duplicate detection and search, safe to call from several threads), a small `merlin_desk/similar.py`
(normalisation, similarity and the duplicate rule, shared by every later way in), an `[areas]` loader in
`merlin_desk/config.py`, and German task subcommands in `merlin_desk/__main__.py`, including `edit`. Raise the
version to `0.1.0`. Standard library only; all tests use temp directories and an injected clock, no sockets.

Changes from the first review (kept):

1. The store is thread-safe: one connection opened with `check_same_thread=False`, every public method serialised
   by one lock. Tested from a second thread.
2. Writes use `isolation_level=None` and an explicit `BEGIN IMMEDIATE` before the duplicate `SELECT`, so the check
   and the insert are one transaction. Tested with concurrent adds of the same title.
3. New `change(id, *, title=None, note=None, area=None, person=None, source, force=False)` and CLI `edit`; every
   changed field is recorded in the history.
4. Duplicate rule: when the smaller word set has one word, only an exact normalised match is a duplicate.
5. `add` accepts only the open lists `eingang`, `naechste`, `warten`, `irgendwann`.
6. Smaller points: history ordered by `id`; rule phrases at least 3 characters after normalisation; areas are
   validated on write only; extra "done" stop words for `find`.

Changes from the second review (new in this revision):

7. **SQLite errors never leave the store raw.** Every public method (and `Store.open`, including migrations)
   translates `sqlite3.Error` into `StoreError`: a locked/busy database becomes `StoreError("Der Speicher ist gerade
   belegt. Bitte gleich noch einmal.")`, anything else `StoreError("Der Speicher hat einen Fehler gemeldet. Bitte
   den Betreiber fragen.")`. The original exception class and message go to stderr for the operator, never task
   text or parameters. See "Error translation" below.
8. **The person waited on is kept in the history.** `history.field` also allows `'person'`; a person row is written
   on every move into `warten` (and on `add` into `warten`) and on every change of the person. `change` gets
   `person=`, allowed only while the task is in `warten`. `show` prints these rows. See "Operations".
9. **Optional point taken:** `list` gets `order="newest" | "oldest"` (default `newest`), so the Sunday review (#5)
   can show the Eingang oldest first without changing the store again. CLI: `list --oldest`.

## Files to change / add

| File | Change |
|---|---|
| `merlin_desk/similar.py` (new) | `normalise`, `words`, `similarity`, `is_duplicate`, `contains_phrase`, constants |
| `merlin_desk/store.py` (new) | `Store`, schema + migrations, locking/transactions, error translation, task/rule operations, `StoreError`, `LIST_NAMES` |
| `merlin_desk/config.py` | `AreaConfig` + `load_areas(path)`; module docstring documents `[areas]` |
| `merlin_desk/__main__.py` | subcommands `add list move done edit show find rules rule-add rule-remove`; `config-check` also loads `[areas]`; docstring |
| `merlin_desk/version.py` | `__version__ = "0.1.0"` |
| `examples/config.toml` | commented `[areas]` section with the defaults (only if the file exists; otherwise skipped) |
| `README.md` | short "Command line" section listing the new subcommands (no other changes) |
| `tests/test_similar.py` (new) | normalisation, the issue pairs, the review pairs, `contains_phrase` |
| `tests/test_store.py` (new) | store behaviour, schema, permissions, threads, error translation, person history, no-delete source scan |
| `tests/test_cli.py` (new) | task subcommands end to end through `cli.main` in a temp dir |
| `tests/test_config.py` (new) | `[areas]` loader |
| `tests/test_updater.py` | only the `config-check` expectation follows the new output |

## Approach

### `similar.py` (one small, separately tested unit)

- `normalise(text)`: lower case; `ä→ae, ö→oe, ü→ue, ß→ss`; other accents stripped via `unicodedata` NFKD; every
  character that is not `[a-z0-9]` becomes a space; whitespace collapsed and trimmed.
- `STOP_WORDS`: `der die das den dem des ein eine einen einem einer und oder ist im in am an auf bei beim mit zu zum
  zur von vom fuer bitte noch mal` plus the "done" words `hab habe schon gemacht erledigt`. One set for titles and
  queries (these words carry no task meaning in a title either), so `find` and the duplicate check agree.
- `words(text) -> frozenset`: normalised words without stop words; if only stop words remain, all words.
- Two words match when equal, or when the shorter has at least 4 characters and is a prefix of the longer
  (`brille`/`brillen`).
- `similarity(a, b) -> float` in `[0, 1]`: `matched` = words of the smaller set with a match in the larger;
  `overlap = matched / min(|A|,|B|)`, `coverage = matched / max(|A|,|B|)`; score `(2*overlap + coverage) / 3`
  (0 when either set is empty). Used for ranking in `find`.
- `is_duplicate(a, b) -> bool`, the only duplicate rule the store uses:
  - equal word sets → duplicate ("Steuer" / "steuer!", "Müller anrufen" / "Mueller anrufen");
  - otherwise, if the smaller set has one word → not a duplicate ("Steuer" / "Steuer machen", "Auto" / "Auto
    waschen");
  - otherwise `similarity >= DUPLICATE (0.8)` and `coverage > 0.5`. The coverage floor also stops a two-word task
    from swallowing a longer one that merely contains it: "Brille abholen" / "Brille abholen Auto waschen" (score
    0.83, coverage 0.5) is not a duplicate, while "Brille abholen" / "Brille beim Optiker abholen" (`beim` is a
    stop word; score 0.89, coverage 0.67) is.
  - Not duplicates by score 0.5: "Brille abholen"/"Brille putzen", "Mama anrufen"/"Papa anrufen", "Paket
    abholen"/"Brille abholen".
  The tests pin all these pairs; the constants may be tuned only as long as every pinned pair holds.
- `contains_phrase(phrase, text)` for area rules: `" " + normalise(phrase) + " "` occurs in
  `" " + normalise(text) + " "` (word-boundary substring).

### Config: `[areas]`

- `AreaConfig(names: tuple[str, ...], default: str)`; `load_areas(path)` uses `_load` and `_table`.
- Without the section (or without the file): `("privat", "beruflich")`, default `"privat"`. Missing `names` →
  defaults; missing `default` → first name.
- Validation (raises `ConfigError`): `names` is a non-empty list of distinct strings matching
  `[a-z][a-z0-9-]{0,29}`; `default` is a string contained in `names`.
- `config-check` prints `config ok (updates off, areas: privat, beruflich)`; the existing test is updated.

### Store: file, connection, transactions

- `Store.open(state_dir, areas: AreaConfig, clock, *, busy_timeout_ms=5000)`; `clock()` returns an aware UTC
  `datetime`; stored as ISO text `YYYY-MM-DDTHH:MM:SSZ`. `close()` and context-manager support. The timeout
  parameter exists so the lock test can use a short one; production code uses the default.
- State directory created with `mkdir(parents=True, mode=0o700)` and then `chmod(0o700)`. `desk.db` pre-created with
  `os.open(..., O_CREAT, 0o600)` and `chmod(0o600)` before connecting (SQLite gives `-wal`/`-shm` the db file's
  mode).
- `sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=busy_timeout_ms / 1000)`;
  `PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=<busy_timeout_ms>`.
- Thread safety: one `threading.RLock` per `Store`; every public method (reads included) runs under it, so the
  single connection is never used by two threads at once. The MCP endpoint and the dashboard (later issues) run on
  `ThreadingHTTPServer` and share one `Store`.
- Transactions: a private context manager `_write(op)` takes the lock, executes `BEGIN IMMEDIATE`, yields, then
  `COMMIT`, or `ROLLBACK` on any exception (only if `conn.in_transaction`, so a failed `BEGIN IMMEDIATE` does not
  raise a second error). Every write method (`add`, `move`, `change`, rule methods, migrations) does all its reads
  that decide the write (duplicate check, current list of the task, rule lookup, unique rule phrase) inside
  `_write()`, after `BEGIN IMMEDIATE`. That holds the SQLite write lock from the duplicate `SELECT` to the `INSERT`,
  so two writers, also two processes (the service and the CLI), cannot both pass the check. Reads use a matching
  `_read(op)` context manager (lock + error translation, no explicit transaction).
- All text goes into SQL as `?` parameters.

### Store: error translation

- `_write(op)` and `_read(op)` wrap their body in `except sqlite3.Error as e: raise _translate(op, e) from None`
  (`from None` so the SQLite message does not ride along in `__context__` to a later traceback shown to a client).
  `Store.open` wraps connect, PRAGMAs and migrations the same way (op `"open"`), closing the connection on failure.
- `_translate(op, e)`: `isinstance(e, sqlite3.OperationalError)` and the message contains `locked` or `busy` →
  `StoreError("Der Speicher ist gerade belegt. Bitte gleich noch einmal.")`; anything else →
  `StoreError("Der Speicher hat einen Fehler gemeldet. Bitte den Betreiber fragen.")`.
- Operator log: one line on `sys.stderr`, `merlin-desk store: <op>: <ExceptionClass>: <sqlite message>`. `op` is the
  method name (`add`, `move`, `list`, …). SQLite messages name tables/constraints, never bound parameter values, so no
  task text, notes, persons or queries appear; the line never includes arguments or the database path.
- `StoreError` raised deliberately by validation is not touched by this (it is not a `sqlite3.Error`). Callers
  (CLI now, MCP and dashboard later) only ever need to handle `StoreError`.

### Store: schema and migrations

- Version in `PRAGMA user_version`; `MIGRATIONS` is an ordered list of functions; on open each migration above the
  stored version runs inside `_write()` and bumps `user_version`. A database newer than the code is refused with a
  clear error (no writes). Migrations only create/alter, never drop.
- Migration 1 creates:
  - `tasks(id INTEGER PRIMARY KEY, title TEXT NOT NULL, note TEXT, list TEXT NOT NULL CHECK(list IN (six names)),
    area TEXT NOT NULL, waiting_for TEXT, waiting_since TEXT, created TEXT NOT NULL, moved TEXT NOT NULL,
    closed TEXT, source TEXT NOT NULL CHECK(source IN ('chat','dashboard','cli')))`, index on
    `(list, area, created)`. `area` has no CHECK against the config, so a later config change never breaks reads.
  - `history(id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), field TEXT NOT NULL
    CHECK(field IN ('list','title','note','area','person')), old TEXT, new TEXT, at TEXT NOT NULL, source TEXT NOT
    NULL)`, index on `task_id`. A move is a row with `field='list'` (`old` = from, `new` = to; creation has `old`
    NULL); `change` writes one row per changed field; a `person` row records who is waited on (see below). One
    table, so the order of all events is the `id` order. (No database exists yet, so `'person'` goes straight into
    migration 1; no extra migration is needed.)
  - `rules(id INTEGER PRIMARY KEY, phrase TEXT NOT NULL, normalised TEXT NOT NULL UNIQUE, area TEXT NOT NULL,
    created TEXT NOT NULL)`.
- Dataclasses `Task`, `Event(field, old, new, at, source)`, `Rule`, `AddResult(task, created: bool, duplicate_of:
  Task | None, area_reason: str, rule: Rule | None)`, `ChangeResult(task, changed: tuple[str, ...], duplicate_of:
  Task | None)`, `Page(items, total, page, limit)`. `StoreError` carries a German message safe to show (no paths,
  no SQL).

### Store: operations

- Validation on write: title whitespace-collapsed (newlines become spaces) and trimmed, 1–200 characters; note
  trimmed, empty → `None`, at most 2000; person whitespace-collapsed, one line, 1–100; `source` in the three values;
  area in `areas.names` else `StoreError("Unbekannter Bereich „x“. Bekannt: privat, beruflich")`.
- Reads never validate the stored area: a task whose area was later removed from the config is still listed,
  shown and found with its stored value. `list(area=…)` filters by any string (an unknown one just matches
  nothing), so such tasks stay reachable.
- `OPEN_LISTS = ("eingang", "naechste", "warten", "irgendwann")`.
- `add(title, *, note=None, list="eingang", area=None, area_reason=None, person=None, source, force=False)`:
  1. `list` must be in `OPEN_LISTS`; `erledigt`/`verworfen` refused with `StoreError("Neue Aufgaben kommen nur in
     Eingang, Nächste Schritte, Warten auf oder Irgendwann/Vielleicht.")`. `warten` requires `person` (sets
     `waiting_since`); a person given for another list is refused.
  2. Inside `_write()`: area — `area_reason == "gesagt"` with an area → that area (`gesagt`); else the matching
     rule with the longest normalised phrase found in title or note (`regel`, rule returned), skipping rules whose
     area is no longer in the config; else the given area (`geschaetzt`); else the default (`standard`). Unknown
     given area refused.
  3. Unless `force`: `is_duplicate(title, t.title)` against all open tasks; the best by `similarity` among the
     duplicates is returned as `AddResult(created=False, duplicate_of=…)` and nothing is written (rollback).
  4. Insert task + creation history row (`list`, NULL → list); for `warten` also a `person` row (NULL → person);
     commit.
- `move(id, to, *, person=None, source)`: unknown id → error; same list → error ("steht schon in …"); to `warten`
  requires person, sets `waiting_for`/`waiting_since` and writes a `person` history row (`old` NULL, `new` person)
  after the `list` row; a person given for any other target is refused; leaving `warten` clears both columns (the
  person stays readable in the history); to `erledigt` sets `closed`; leaving `erledigt` clears it; sets `moved`;
  inserts the `list` history row. `done(id, source)` = `move(id, "erledigt")`. Dropping = `move(id, "verworfen")`.
  Moving into any of the six lists is allowed (that is how tasks reach `erledigt`/`verworfen`, with history).
- `change(id, *, title=None, note=None, area=None, person=None, source, force=False)`: `None` = leave as is;
  `note=""` clears the note. Same validation as `add`; area must be in the config (no rules applied — an explicit
  change is what the owner said). `person` is accepted only while the task is in `warten`, otherwise
  `StoreError("Eine Person geht nur bei Aufgaben in „Warten auf“.")`; it cannot be cleared (empty is refused, a task
  in `warten` always has a person). A changed person sets `waiting_for` and resets `waiting_since` to now (the wait
  on the new person starts now) and writes a `person` row old → new. Fields whose new value equals the old one are
  ignored; nothing left → `StoreError("Nichts geändert.")`. A changed title of an open task goes through
  `is_duplicate` against the other open tasks (the task itself excluded) unless `force`; a hit returns
  `ChangeResult(duplicate_of=…)` and writes nothing. One history row per changed field (`old`/`new`, `at`,
  `source`), all in one transaction. `moved` is not touched.
- `get(id)`, `history(id) -> list[Event]` ordered by `history.id`.
- `list(list=None, area=None, page=1, limit=20, order="newest") -> Page`: `list=None` = all open lists; an explicit
  list may be any of the six (so `verworfen` is visible only when asked for). `limit` 1–50, `page` ≥ 1, `order` in
  `("newest", "oldest")`, else error. Order `created DESC, id DESC` (`oldest`: `created ASC, id ASC`); for
  `erledigt` by `closed` instead of `created` in the same direction. The `ORDER BY` clause is chosen from a fixed
  mapping, never built from the argument. `total` from a `COUNT(*)` with the same filter.
- `find(text, limit=10)`: open tasks, score by `similarity(text, title)`, keep score > 0, sort score desc then
  newest, at most 10.
- Rules: `rules()`, `add_rule(phrase, area)` (phrase trimmed, 1–100 characters, normalised form at least 3
  characters, unique by normalised form, area known), `remove_rule(id)` — the only `DELETE` in the package
  (`DELETE FROM rules`). `rules()` reports a rule whose area is no longer configured (flag on `Rule`), and the CLI
  marks it. A duplicate phrase is checked by a `SELECT` inside `_write()` and refused with a German `StoreError`,
  not left to the UNIQUE constraint.
- No delete method for tasks or history exists.

### Command line (German output)

- Shared helper opens the store from `config.Paths.default()` with `load_areas`, real clock
  `datetime.now(timezone.utc)` defined in `__main__` (module-level `now` so tests can patch it), source `cli`.
- `add "<title>" [--area A] [--list L] [--note N] [--person P] [--force]`: `--list` choices are the four open lists;
  `--area` means reason `gesagt`. Output e.g. `Angelegt #12 in Eingang (privat, Regel „Kunde Meier“)`; a duplicate
  prints `Schon offen: #7 Brille abholen (Nächste Schritte) – mit --force trotzdem anlegen` and exits 1.
- `list [--list L] [--area A] [--page N] [--oldest]`: grouped by German list name, one line per task
  `#id  title  [area]` (plus `wartet auf P seit D` / `erledigt am D`), and `Seite x von y`.
- `move <id> <list> [--person P]`, `done <id>`.
- `edit <id> [--title T] [--note N] [--area A] [--person P] [--force]`: prints `Geändert #12: Bereich privat →
  beruflich` (one part per field; title shown old → new, note as `Notiz geändert`/`Notiz entfernt`, person as
  `Warten auf A → B`); duplicate as for `add`.
- `show <id>`: fields + history lines in `id` order, e.g. `D: Eingang → Warten auf (cli)`,
  `D: wartet auf Steuerberater (cli)`, `D: Warten auf Steuerberater → Finanzamt (chat)`,
  `D: Warten auf → Erledigt (cli)`, `D: Bereich privat → beruflich (dashboard)`, `D: Titel „a“ → „b“ (chat)`,
  `D: Notiz geändert (cli)`.
- `find <text>`, `rules`, `rule-add <phrase> <area>`, `rule-remove <id>`.
- List arguments accept the internal names (argparse `choices`); output uses the German names from one mapping in
  `store.py` (`LIST_NAMES`, with `verworfen → Verworfen`).
- `StoreError` → message on stderr, exit 1 (this now also covers a locked or damaged database); `ConfigError`
  handling stays as it is.

## Out of scope

The MCP endpoint, the dashboard, the digests, anything listening on a port; due dates, projects, priorities,
contexts, recurring tasks; logging beyond the single operator line for translated SQLite errors; retrying a locked
write inside the store (the caller gets the "belegt" message and may retry); a connection pool or per-thread
connections (one locked connection is enough for this load). No new dependencies.

## Verification

- `tests/test_similar.py`: normalisation (`"Müller-Straße!"` → `"mueller strasse"`); all issue pairs on both sides of
  `is_duplicate`; review pairs: not duplicates "Steuer" / "Steuer machen", "Auto" / "Auto waschen", "Brille
  abholen" / "Brille abholen Auto waschen"; duplicate "Steuer" / "steuer!"; symmetry; empty input → 0 / not a
  duplicate; `similarity("Hab die Brille schon abgeholt", "Brille abholen") == similarity("Brille ist abgeholt",
  "Brille abholen") > 0`; `contains_phrase` word boundaries.
- `tests/test_store.py` (temp dir, fake clock that returns a fixed or step-wise time):
  - open → add → close → reopen keeps tasks, history and rules; `user_version` equals the number of migrations;
    a database with a higher `user_version` is refused; dir mode `0o700`, file mode `0o600`, `journal_mode` is
    `wal`.
  - field validation (title length/one line, note length, unknown list, unknown area message, source).
  - `add` default list `eingang`; `add` into `erledigt` and `verworfen` refused with the German message, nothing
    written; `warten` needs a person and records it and since-when; `erledigt` via `move` sets/clears `closed`.
  - history: creation and every move recorded with from/to/when/source; with a clock that never advances, three
    moves and a change in the same second come back in the order they were made.
  - person history: `move` to `warten` with "Steuerberater", then `done` → the task's `waiting_for` and
    `waiting_since` are `None`, and `history` still contains the `person` event (NULL → "Steuerberater") between
    the two `list` events; `add(list="warten", person=…)` writes a creation `person` row; reopening the store keeps
    the rows.
  - `change(person=…)`: in `warten`, "Steuerberater" → "Finanzamt" updates `waiting_for`, resets `waiting_since` to
    the clock's time, keeps the list and writes one `person` row with old and new; on a task in `eingang` it is
    refused with the German message and nothing is written; an empty person is refused; the same person is
    "Nichts geändert.".
  - `change`: title, note (set and clear), area; unknown area refused; nothing changed refused; changed title that
    duplicates another open task refused and nothing written, `force=True` passes; changing a task's title to its
    own normalised variant is not blocked by itself; history rows carry field, old, new, source.
  - area resolution: `gesagt` beats a rule; longest matching rule wins and is reported; `geschaetzt`; `standard`;
    a rule whose area was removed from the config is skipped; rule add/list/remove; duplicate rule and a phrase
    shorter than 3 normalised characters refused.
  - area removed from the config: reopen the store with `AreaConfig(("privat",), "privat")` over a database that
    has a `beruflich` task; `get`, `list`, `list(area="beruflich")`, `find` and `history` return it unchanged;
    `change(area="beruflich")` is refused.
  - duplicates: issue pairs via `add`; `force=True` creates; a task in `erledigt` (and `verworfen`) never blocks.
  - `find("Brille ist abgeholt")` and `find("Hab die Brille schon abgeholt")` return "Brille abholen" first; at most
    10 results; closed tasks excluded.
  - listing: open lists only by default, area filter, paging with `total`, limit > 50 refused, newest first,
    `order="oldest"` reverses it (also for `erledigt` by closed date), an unknown `order` refused.
  - threads: a `Store` opened in the main thread is used from a `threading.Thread` for `add` and `list`, the results
    are checked (no `ProgrammingError`); two threads started behind a `threading.Barrier` add the same title on one
    `Store` → exactly one task, the other result is `created=False` with `duplicate_of` the first; the same with two
    `Store` objects on the same file (two connections, so the SQLite `BEGIN IMMEDIATE` is what serialises them),
    repeated over several titles → each title exists once. No sockets involved.
  - error translation, locked: store A opened with `busy_timeout_ms=100`; store B on the same file runs
    `BEGIN IMMEDIATE` on its connection and holds it; `A.add("Brille abholen", source="cli")` raises `StoreError`
    whose message is exactly "Der Speicher ist gerade belegt. Bitte gleich noch einmal." and whose `__cause__` and
    `__suppress_context__` show no chained `sqlite3` error; B rolls back; `A.list()` shows no task; stderr
    (captured with `contextlib.redirect_stderr`) has one line naming `add` and `OperationalError` and not the title.
  - error translation, other: a `desk.db` filled with non-SQLite bytes → `Store.open` raises the generic German
    `StoreError` (not `sqlite3.DatabaseError`), message without the path; a read (`list`) on a store whose
    connection fails is translated the same way (fake: replace the store's connection with an object whose
    `execute` raises `sqlite3.DatabaseError`).
  - no-delete guard: scan every `*.py` under `merlin_desk/` for `DELETE\s+FROM\s+["`]?(tasks|history)\b` and
    `DROP\s+TABLE` (case-insensitive) and fail on any match; assert `Store` has no attribute matching `delete|remove`
    other than `remove_rule`.
- `tests/test_cli.py`: through `cli.main` with `XDG_*` pointed at a temp dir and `cli.now` patched: add, duplicate
  refusal (exit 1) and `--force`, `add --list erledigt` rejected, list output (also `--oldest`), move with/without
  `--person`, done, edit (area, title, note clear, `--person` in `warten` and refused outside it) and its duplicate
  refusal, show with history including the edit and the `wartet auf` line after the task left `warten`, find, rules
  commands, unknown area message, `config-check` with a bad `[areas]` section, a locked database → German message on
  stderr and exit 1.
- `tests/test_config.py`: defaults without section, custom names, missing `default` → first name, bad
  `names`/`default` raise `ConfigError`.
- Run `python3 -m unittest discover -s tests` and `HOME=/home/sandbox python3 -m unittest discover -s tests`; both
  pass. `python3 -m merlin_desk version` prints `0.1.0`.
