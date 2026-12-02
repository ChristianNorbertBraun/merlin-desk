# Plan: the task store and its command line (issue #2)

## Summary

Add `merlin_desk/store.py` (SQLite store with the GTD lists, areas, area rules, move history, duplicate detection
and search), a small `merlin_desk/similar.py` (normalisation and similarity, shared by every later way in), an
`[areas]` loader in `merlin_desk/config.py`, and German task subcommands in `merlin_desk/__main__.py`. Raise the
version to `0.1.0`. Standard library only; all tests use temp directories and an injected clock.

## Files to change / add

| File | Change |
|---|---|
| `merlin_desk/similar.py` (new) | `normalise`, `words`, `similarity`, `DUPLICATE` threshold |
| `merlin_desk/store.py` (new) | `Store`, schema + migrations, all task/rule operations, `StoreError` |
| `merlin_desk/config.py` | `AreaConfig` + `load_areas(path)`; docstring documents `[areas]` |
| `merlin_desk/__main__.py` | subcommands `add list move done show find rules rule-add rule-remove`; `config-check` also loads `[areas]`; docstring |
| `merlin_desk/version.py` | `__version__ = "0.1.0"` |
| `examples/config.toml` | commented `[areas]` section with the defaults |
| `README.md` | short "Command line" section listing the new subcommands (no other changes) |
| `tests/test_similar.py` (new) | normalisation and the duplicate / not-duplicate pairs |
| `tests/test_store.py` (new) | store behaviour, schema, permissions, no-delete source scan |
| `tests/test_cli.py` (new) | task subcommands end to end through `cli.main` in a temp dir |
| `tests/test_updater.py` | `test_config_check` expectations follow the new `config-check` output; add `[areas]` config tests (or put them in a new `tests/test_config.py`) |

## Approach

### `similar.py` (one small, separately tested unit)

- `normalise(text)`: lower case; `ä→ae, ö→oe, ü→ue, ß→ss`; other accents stripped via `unicodedata` NFKD; every
  character that is not `[a-z0-9]` becomes a space; whitespace collapsed and trimmed.
- `words(text)`: set of normalised words without a small German stop-word set (`der die das den dem des ein eine
  einen einem einer und oder ist im in am an auf bei beim mit zu zum zur von vom fuer bitte noch mal`). If only stop
  words remain, use all words.
- Two words match when equal, or when the shorter has at least 4 characters and is a prefix of the longer
  (`brille`/`brillen`).
- `similarity(a, b) -> float` in `[0, 1]`: `matched` = words of the smaller set with a match in the larger;
  `overlap = matched / min(|A|,|B|)`, `coverage = matched / max(|A|,|B|)`; score `(2*overlap + coverage) / 3`
  (0 when either set is empty).
- `DUPLICATE = 0.8`. Check of the issue pairs: identical after normalisation → 1.0; "Brille abholen" / "Brille beim
  Optiker abholen" (`beim` is a stop word) → 0.89; "Brille abholen"/"Brille putzen", "Mama anrufen"/"Papa anrufen",
  "Paket abholen"/"Brille abholen" → 0.5. `find("Brille ist abgeholt")` vs "Brille abholen" → 0.5 > 0, so it is
  found. The tests pin these pairs; the constants may be tuned only as long as all of them hold.
- Also a helper `contains_phrase(phrase, text)` for area rules: `" " + normalise(phrase) + " "` occurs in
  `" " + normalise(text) + " "` (word-boundary substring).

### Config: `[areas]`

- `AreaConfig(names: tuple[str, ...], default: str)`; `load_areas(path)` uses `_load` and `_table`.
- Without the section (or without the file): `("privat", "beruflich")`, default `"privat"`. Either key may be
  omitted: missing `names` → defaults; missing `default` → first name.
- Validation (raises `ConfigError`): `names` is a non-empty list of distinct strings matching
  `[a-z][a-z0-9-]{0,29}`; `default` is a string contained in `names`.
- `config-check` prints `config ok (updates off, areas: privat, beruflich)`; the existing test is updated.

### Store: file, schema, migrations

- `Store.open(paths_or_state_dir, areas: AreaConfig, clock)`; `clock()` returns an aware UTC `datetime`; stored as
  ISO text `YYYY-MM-DDTHH:MM:SSZ`. `close()` and context-manager support.
- State directory created with `mkdir(parents=True, mode=0o700)` and then `chmod(0o700)`. `desk.db` pre-created with
  `os.open(..., O_CREAT, 0o600)` and `chmod(0o600)` before `sqlite3.connect` (SQLite gives `-wal`/`-shm` the
  db file's mode). `PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`.
- Version in `PRAGMA user_version`; `MIGRATIONS` is an ordered list of functions; on open each migration above the
  stored version runs in one transaction and bumps `user_version`. A database newer than the code is refused with a
  clear error (no writes). Migrations only create/alter, never drop.
- Migration 1 creates:
  - `tasks(id INTEGER PRIMARY KEY, title TEXT NOT NULL, note TEXT, list TEXT NOT NULL CHECK(list IN (...)),
    area TEXT NOT NULL, waiting_for TEXT, waiting_since TEXT, created TEXT NOT NULL, moved TEXT NOT NULL,
    closed TEXT, source TEXT NOT NULL CHECK(source IN ('chat','dashboard','cli')))`,
    index on `(list, area, created)`.
  - `moves(id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), from_list TEXT, to_list TEXT NOT
    NULL, at TEXT NOT NULL, source TEXT NOT NULL)`; creation is recorded as a move from `NULL` to the first list.
  - `rules(id INTEGER PRIMARY KEY, phrase TEXT NOT NULL, normalised TEXT NOT NULL UNIQUE, area TEXT NOT NULL,
    created TEXT NOT NULL)`.
- Every write is one transaction (`with conn:` with `isolation_level` set so `BEGIN IMMEDIATE` is used), all text as
  `?` parameters.
- Dataclasses `Task`, `Move`, `Rule`, `AddResult(task, created: bool, duplicate_of: Task | None, area_reason: str,
  rule: Rule | None)`, `Page(items, total, page, limit)`. `StoreError` carries a German message safe to show.

### Store: operations

- Validation: title whitespace-collapsed (newlines become spaces) and trimmed, 1–200 characters; note trimmed,
  empty → `None`, at most 2000; person one line, 1–100; `source` in the three values; list in the six names; area
  in `areas.names` else `StoreError("Unbekannter Bereich „x“. Bekannt: privat, beruflich")`.
- `add(title, *, note=None, list="eingang", area=None, area_reason=None, person=None, source, force=False)`:
  1. Area: `area_reason == "gesagt"` with an area → that area (`gesagt`); else the matching rule with the longest
     normalised phrase found in title or note (`regel`, rule returned); else the given area (`geschaetzt`); else the
     default (`standard`). Unknown area refused in every branch.
  2. Unless `force`: compute `similarity` against the titles of all open tasks (`eingang naechste warten
     irgendwann`); the best one at or above `DUPLICATE` is returned as `AddResult(created=False, duplicate_of=…)`.
  3. Adding straight to `warten` requires `person` (sets `waiting_since`); `erledigt` sets `closed`.
  4. Insert task + creation move in one transaction.
- `move(id, to, *, person=None, source)`: unknown id → error; same list → error ("steht schon in …"); to `warten`
  requires person and sets `waiting_for`/`waiting_since`; leaving `warten` clears both; to `erledigt` sets
  `closed`; leaving `erledigt` clears it; sets `moved`; inserts a `moves` row. `done(id, source)` = `move(id,
  "erledigt")`. Dropping = `move(id, "verworfen")`.
- `get(id)`, `history(id) -> list[Move]` (oldest first).
- `list(list=None, area=None, page=1, limit=20) -> Page`: `list=None` = all open lists; an explicit list may be any
  of the six (so `verworfen` is visible only when asked for). `limit` 1–50, `page` ≥ 1, else error. Order
  `created DESC, id DESC`; for `erledigt` `closed DESC, id DESC`. `total` from a `COUNT(*)` with the same filter.
- `find(text, limit=10)`: open tasks, score by `similarity(text, title)`, keep score > 0, sort score desc then newest,
  at most 10.
- Rules: `rules()`, `add_rule(phrase, area)` (phrase trimmed, 1–100, normalised non-empty, unique by normalised form,
  area known), `remove_rule(id)` — the only `DELETE` in the package (`DELETE FROM rules`).
- No delete method for tasks or moves exists.

### Command line (German output)

- Shared helper opens the store from `config.Paths.default()` with `load_areas`, real clock
  `datetime.now(timezone.utc)` defined in `__main__` (module-level `now` so tests can patch it), source `cli`.
- `add "<title>" [--area A] [--list L] [--note N] [--person P] [--force]`: `--area` means reason `gesagt`. Output e.g.
  `Angelegt #12 in Eingang (privat, Regel „Kunde Meier“)`; a duplicate prints `Schon offen: #7 Brille abholen
  (Nächste Schritte) – mit --force trotzdem anlegen` and exits 1.
- `list [--list L] [--area A] [--page N]`: grouped by German list name, one line per task `#id  title  [area]`
  (plus `wartet auf P seit D` / `erledigt am D`), and `Seite x von y`.
- `move <id> <list> [--person P]`, `done <id>`, `show <id>` (fields + history lines `D: Eingang → Nächste
  Schritte (cli)`), `find <text>`, `rules`, `rule-add <phrase> <area>`, `rule-remove <id>`.
- List arguments accept the internal names (argparse `choices`); output uses the German names from one mapping in
  `store.py` (`LIST_NAMES`, with `verworfen → Verworfen`).
- `StoreError` → message on stderr, exit 1; `ConfigError` handling stays as it is.

## Out of scope

The MCP endpoint, the dashboard, the digests, anything listening on a port; due dates, projects, priorities,
contexts, recurring tasks; editing title/note of a task (not asked for); logging. No new dependencies.

## Verification

- `tests/test_similar.py`: normalisation (`"Müller-Straße!"` → `"mueller strasse"`), all six issue pairs on both
  sides of `DUPLICATE`, symmetry, empty input → 0, `contains_phrase` word boundaries.
- `tests/test_store.py` (temp dir, fake clock that advances per call):
  - open → add → close → reopen keeps tasks, moves and rules; `user_version` equals the number of migrations;
    a database with a higher `user_version` is refused; dir mode `0o700`, file mode `0o600`, `journal_mode` is
    `wal`.
  - field validation (title length/one line, note length, unknown list, unknown area message, source).
  - default list `eingang`; `warten` needs a person and records it and since-when; `erledigt` sets/clears `closed`;
    history contains from/to/when/source for every move including creation.
  - area resolution: `gesagt` beats a rule; longest matching rule wins and is reported; `geschaetzt`; `standard`;
    rule add/list/remove; duplicate rule refused.
  - duplicates: issue pairs via `add`; `force=True` creates; a task in `erledigt` (and `verworfen`) never blocks.
  - `find("Brille ist abgeholt")` returns "Brille abholen" first; at most 10 results; closed tasks excluded.
  - listing: open lists only by default, area filter, paging with `total`, limit > 50 refused, newest first,
    `erledigt` by closed date.
  - no-delete guard: scan every `*.py` under `merlin_desk/` for `DELETE\s+FROM\s+["`]?(tasks|moves)\b` and
    `DROP\s+TABLE` (case-insensitive) and fail on any match; assert `Store` has no attribute matching `delete|remove`
    other than `remove_rule`.
- `tests/test_cli.py`: through `cli.main` with `XDG_*` pointed at a temp dir and `cli.now` patched: add, duplicate
  refusal (exit 1) and `--force`, list output, move with/without `--person`, done, show with history, find, rules
  commands, unknown area message, `config-check` with a bad `[areas]` section.
- Config tests: defaults without section, custom names, bad `names`/`default` raise `ConfigError`.
- Run `python3 -m unittest discover -s tests` and `HOME=/home/sandbox python3 -m unittest discover -s tests`; both
  pass. `python3 -m merlin_desk version` prints `0.1.0`.
