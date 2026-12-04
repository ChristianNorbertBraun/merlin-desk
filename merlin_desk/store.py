"""The task store: the lists of Getting Things Done, areas and area rules in one SQLite file (desk.db in the state
directory). This module is the only code that reads or writes it; the command line, the MCP endpoint, the dashboard
and the digests all go through `Store`.

Nothing is ever deleted: a task leaves the open lists by moving to `erledigt` or `verworfen`, and every move and
every change is kept in its history. Only area rules can be removed.

One `Store` may be shared by several threads: every public method holds one lock, and every write is one
`BEGIN IMMEDIATE` transaction, so the checks that decide a write (duplicates, the current list) and the write itself
cannot interleave with another writer, not even one in another process.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator

from . import similar
from .config import AreaConfig

LISTS = ("eingang", "naechste", "warten", "irgendwann", "erledigt", "verworfen")
OPEN_LISTS = ("eingang", "naechste", "warten", "irgendwann")
LIST_NAMES = {
    "eingang": "Eingang",
    "naechste": "Nächste Schritte",
    "warten": "Warten auf",
    "irgendwann": "Irgendwann/Vielleicht",
    "erledigt": "Erledigt",
    "verworfen": "Verworfen",
}
SOURCES = ("chat", "dashboard", "cli")
AREA_REASONS = ("gesagt", "regel", "geschaetzt", "standard")
AREA_REASON_NAMES = {"gesagt": "gesagt", "geschaetzt": "geschätzt", "standard": "Standard", "regel": "Regel"}
ORDERS = ("newest", "oldest", "waiting")
MAX_TITLE, MAX_NOTE, MAX_PERSON, MAX_PHRASE, MIN_PHRASE = 200, 2000, 100, 100, 3
MAX_LIMIT, FIND_LIMIT = 50, 10
STAMP = "%Y-%m-%dT%H:%M:%SZ"  # every timestamp in the store, UTC; strings in this format sort by time

BUSY = "Der Speicher ist gerade belegt. Bitte gleich noch einmal."
BROKEN = "Der Speicher hat einen Fehler gemeldet. Bitte den Betreiber fragen."
NEWER = "Der Speicher stammt von einer neueren Version. Bitte erst aktualisieren."

Clock = Callable[[], datetime]


class StoreError(Exception):
    """A refusal or failure with a German message that is safe to show to the owner or the agent."""


class DuplicateError(StoreError):
    """A refused move of a closed task back into an open list, because an open task is likely the same."""

    def __init__(self, task_id: int, duplicate_of: "Task"):
        super().__init__(f"#{task_id} nicht verschoben, schon offen: #{duplicate_of.id} {duplicate_of.title} "
                         f"({LIST_NAMES[duplicate_of.list]})")
        self.duplicate_of = duplicate_of


@dataclass(frozen=True)
class Task:
    id: int
    title: str
    note: str | None
    list: str
    area: str
    waiting_for: str | None
    waiting_since: str | None
    created: str
    moved: str
    closed: str | None
    source: str


@dataclass(frozen=True)
class Event:
    """One entry of a task's history: a move (`field` "list"), the person waited on, or a changed field."""
    field: str
    old: str | None
    new: str | None
    at: str
    source: str


@dataclass(frozen=True)
class Rule:
    id: int
    phrase: str
    area: str
    created: str
    configured: bool  # False when the area is no longer in the config; such a rule is skipped


@dataclass(frozen=True)
class AddResult:
    task: Task | None  # the new task, or None when a duplicate was found
    created: bool
    duplicate_of: Task | None
    area_reason: str | None
    rule: Rule | None


@dataclass(frozen=True)
class ChangeResult:
    task: Task
    changed: tuple[str, ...]
    duplicate_of: Task | None


@dataclass(frozen=True)
class Page:
    items: tuple[Task, ...]
    total: int
    page: int
    limit: int

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // self.limit))


def _migration_1(c: sqlite3.Connection) -> None:
    lists = ", ".join(f"'{name}'" for name in LISTS)
    sources = ", ".join(f"'{name}'" for name in SOURCES)
    c.execute(f"""CREATE TABLE tasks (
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL,
        note TEXT,
        list TEXT NOT NULL CHECK (list IN ({lists})),
        area TEXT NOT NULL,
        waiting_for TEXT,
        waiting_since TEXT,
        created TEXT NOT NULL,
        moved TEXT NOT NULL,
        closed TEXT,
        source TEXT NOT NULL CHECK (source IN ({sources})))""")
    c.execute("CREATE INDEX tasks_list_area_created ON tasks (list, area, created)")
    c.execute(f"""CREATE TABLE history (
        id INTEGER PRIMARY KEY,
        task_id INTEGER NOT NULL REFERENCES tasks (id),
        field TEXT NOT NULL CHECK (field IN ('list', 'title', 'note', 'area', 'person')),
        old TEXT,
        new TEXT,
        at TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ({sources})))""")
    c.execute("CREATE INDEX history_task ON history (task_id)")
    c.execute("""CREATE TABLE rules (
        id INTEGER PRIMARY KEY,
        phrase TEXT NOT NULL,
        normalised TEXT NOT NULL UNIQUE,
        area TEXT NOT NULL,
        created TEXT NOT NULL)""")


# Run in order on open; the database keeps the number of the last one in PRAGMA user_version. Only add to this list,
# and only with migrations that keep every row.
MIGRATIONS = [_migration_1]

# Fixed ORDER BY clauses for `list`: (order, by closed date) -> clause. Never built from an argument.
_ORDER_BY = {
    ("newest", False): "created DESC, id DESC",
    ("oldest", False): "created ASC, id ASC",
    ("newest", True): "closed DESC, id DESC",
    ("oldest", True): "closed ASC, id ASC",
    ("waiting", False): "waiting_since ASC, id ASC",
}


def _translate(op: str, e: sqlite3.Error) -> StoreError:
    """A SQLite error as a German message for the caller, and one line for the operator on stderr. SQLite messages
    name tables and constraints, never bound values, so the line carries no task text."""
    print(f"merlin-desk store: {op}: {type(e).__name__}: {e}", file=sys.stderr)
    text = str(e).lower()
    if isinstance(e, sqlite3.OperationalError) and ("locked" in text or "busy" in text):
        return StoreError(BUSY)
    return StoreError(BROKEN)


def _wal(conn: sqlite3.Connection, busy_timeout_ms: int) -> None:
    """Switch to WAL. A new file needs an exclusive lock for that, and SQLite does not wait for it (the busy handler
    is not called), so a store that creates the file at the same time as another one tries again for up to the busy
    timeout. A file already in WAL needs no lock here."""
    for _ in range(max(0, int(busy_timeout_ms) // 10)):
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() and "busy" not in str(e).lower():
                raise
        time.sleep(0.01)
    conn.execute("PRAGMA journal_mode = WAL")  # the last try; its error is the answer


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _title(text: str) -> str:
    if not isinstance(text, str) or not (title := _one_line(text)):
        raise StoreError("Der Titel ist leer.")
    if len(title) > MAX_TITLE:
        raise StoreError(f"Der Titel ist zu lang (höchstens {MAX_TITLE} Zeichen).")
    return title


def _note(text: str | None) -> str | None:
    if text is None:
        return None
    if not isinstance(text, str):
        raise StoreError("Die Notiz ist kein Text.")
    note = text.strip()
    if len(note) > MAX_NOTE:
        raise StoreError(f"Die Notiz ist zu lang (höchstens {MAX_NOTE} Zeichen).")
    return note or None


def _person(text: str | None) -> str:
    if not isinstance(text, str) or not (person := _one_line(text)):
        raise StoreError("Bei „Warten auf“ fehlt, auf wen gewartet wird.")
    if len(person) > MAX_PERSON:
        raise StoreError(f"Der Name ist zu lang (höchstens {MAX_PERSON} Zeichen).")
    return person


def _source(source: str) -> str:
    if source not in SOURCES:
        raise StoreError("Unbekannte Quelle.")
    return source


def _task(row: sqlite3.Row) -> Task:
    return Task(row["id"], row["title"], row["note"], row["list"], row["area"], row["waiting_for"],
                row["waiting_since"], row["created"], row["moved"], row["closed"], row["source"])


class Store:
    def __init__(self, conn: sqlite3.Connection, areas: AreaConfig, clock: Clock):
        self._conn = conn
        self.areas = areas
        self._clock = clock
        self._lock = threading.RLock()

    @classmethod
    def open(cls, state_dir: Path, areas: AreaConfig, clock: Clock, *, busy_timeout_ms: int = 5000) -> "Store":
        """Open (or create) desk.db in the state directory and bring its schema up to date."""
        state_dir = Path(state_dir)
        path = state_dir / "desk.db"
        try:
            state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(state_dir, 0o700)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
            os.chmod(path, 0o600)  # SQLite gives the -wal and -shm files the mode of the database
        except OSError as e:
            print(f"merlin-desk store: open: {type(e).__name__}", file=sys.stderr)
            raise StoreError(BROKEN) from None
        conn = None
        try:
            conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False,
                                   timeout=busy_timeout_ms / 1000)
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            _wal(conn, busy_timeout_ms)
            conn.execute("PRAGMA foreign_keys = ON")
        except sqlite3.Error as e:
            if conn is not None:
                conn.close()
            raise _translate("open", e) from None
        store = cls(conn, areas, clock)
        try:
            store._migrate()
        except StoreError:
            conn.close()
            raise
        return store

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- transactions ------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def _write(self, op: str) -> Iterator[sqlite3.Connection]:
        """One write transaction that holds the SQLite write lock from its first read to the commit."""
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    yield self._conn
                except BaseException:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                    raise
                self._conn.execute("COMMIT")
            except sqlite3.Error as e:
                raise _translate(op, e) from None

    @contextlib.contextmanager
    def _read(self, op: str) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
            except sqlite3.Error as e:
                raise _translate(op, e) from None

    def _migrate(self) -> None:
        """Bring the schema up to date. An up-to-date database is only read, so opening it never waits for the
        write lock; a due migration reads the version again inside its write transaction, because another store
        may have migrated in the meantime."""
        with self._read("open") as c:
            version = c.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise StoreError(NEWER)
        if version == len(MIGRATIONS):
            return
        with self._write("open") as c:
            version = c.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise StoreError(NEWER)
            for number in range(version + 1, len(MIGRATIONS) + 1):
                MIGRATIONS[number - 1](c)
                c.execute(f"PRAGMA user_version = {number}")

    # -- helpers (called inside a transaction) -----------------------------------------------------------------

    def _now(self) -> str:
        return self._clock().astimezone(timezone.utc).strftime(STAMP)

    def _closed_after(self, closed_days: int) -> str:
        """The earliest `closed` stamp of the last `closed_days` days by the store's clock."""
        if isinstance(closed_days, bool) or not isinstance(closed_days, int) or closed_days < 1:
            raise StoreError("Die Zahl der Tage muss mindestens 1 sein.")
        return (self._clock().astimezone(timezone.utc) - timedelta(days=closed_days)).strftime(STAMP)

    def _since(self, since: str) -> str:
        """A given `waiting_since`: a stamp in the store's format that does not lie after its clock."""
        try:
            parsed = datetime.strptime(since, STAMP).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            raise StoreError("Ungültiges Datum.") from None
        if parsed > self._clock().astimezone(timezone.utc):
            raise StoreError("Ungültiges Datum.")
        return parsed.strftime(STAMP)

    def _area(self, area: str) -> str:
        if area not in self.areas.names:
            raise StoreError(f"Unbekannter Bereich „{area}“. Bekannt: {', '.join(self.areas.names)}")
        return area

    @staticmethod
    def _get(c: sqlite3.Connection, task_id: int) -> Task:
        row = c.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise StoreError(f"Keine Aufgabe #{task_id}.")
        return _task(row)

    @staticmethod
    def _open_tasks(c: sqlite3.Connection) -> list[Task]:
        marks = ", ".join("?" * len(OPEN_LISTS))
        rows = c.execute(f"SELECT * FROM tasks WHERE list IN ({marks}) ORDER BY created DESC, id DESC", OPEN_LISTS)
        return [_task(r) for r in rows]

    @staticmethod
    def _duplicate(c: sqlite3.Connection, title: str, skip: int | None = None) -> Task | None:
        hits = [t for t in Store._open_tasks(c) if t.id != skip and similar.is_duplicate(title, t.title)]
        return max(hits, key=lambda t: similar.similarity(title, t.title), default=None)

    @staticmethod
    def _log(c: sqlite3.Connection, task_id: int, field: str, old: str | None, new: str | None, at: str,
             source: str) -> None:
        c.execute("INSERT INTO history (task_id, field, old, new, at, source) VALUES (?, ?, ?, ?, ?, ?)",
                  (task_id, field, old, new, at, source))

    def _rules(self, c: sqlite3.Connection) -> list[Rule]:
        rows = c.execute("SELECT * FROM rules ORDER BY id")
        return [Rule(r["id"], r["phrase"], r["area"], r["created"], r["area"] in self.areas.names) for r in rows]

    # -- tasks -------------------------------------------------------------------------------------------------

    def add(self, title: str, *, note: str | None = None, list: str = "eingang", area: str | None = None,
            area_reason: str | None = None, person: str | None = None, source: str, force: bool = False
            ) -> AddResult:
        """Add a task, unless an open task is likely the same (then nothing is written and that task is returned;
        `force` adds it anyway). The area: the one the owner said (`area_reason="gesagt"`), else the longest
        matching rule, else the given one (an estimate), else the default."""
        title, note, source = _title(title), _note(note), _source(source)
        if list not in OPEN_LISTS:
            raise StoreError("Neue Aufgaben kommen nur in Eingang, Nächste Schritte, Warten auf oder "
                             "Irgendwann/Vielleicht.")
        if list == "warten":
            person = _person(person)
        elif person is not None:
            raise StoreError("Eine Person geht nur bei Aufgaben in „Warten auf“.")
        if area_reason not in (None, "gesagt", "geschaetzt"):
            raise StoreError("Unbekannter Grund für den Bereich.")
        if area is not None:
            self._area(area)
        elif area_reason == "gesagt":
            raise StoreError("Kein Bereich angegeben.")
        with self._write("add") as c:
            area, reason, rule = self._choose_area(c, title, note, area, area_reason)
            if not force and (dup := self._duplicate(c, title)) is not None:
                return AddResult(None, False, dup, None, None)
            now = self._now()
            cur = c.execute(
                "INSERT INTO tasks (title, note, list, area, waiting_for, waiting_since, created, moved, closed, "
                "source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (title, note, list, area, person, now if person else None, now, now, source))
            task_id = cur.lastrowid
            self._log(c, task_id, "list", None, list, now, source)
            if person:
                self._log(c, task_id, "person", None, person, now, source)
            return AddResult(self._get(c, task_id), True, None, reason, rule)

    def area_for(self, title: str, note: str | None = None, area: str | None = None,
                 area_reason: str | None = None) -> tuple[str, str, Rule | None]:
        """The area something with this title and note gets, by the same rules as a new task: said, else the
        longest matching rule, else the estimate, else the default. Writes nothing (used for calendar events)."""
        title, note = _title(title), _note(note)
        if area_reason not in (None, "gesagt", "geschaetzt"):
            raise StoreError("Unbekannter Grund für den Bereich.")
        if area is not None:
            self._area(area)
        elif area_reason == "gesagt":
            raise StoreError("Kein Bereich angegeben.")
        with self._read("area_for") as c:
            return self._choose_area(c, title, note, area, area_reason)

    def _choose_area(self, c: sqlite3.Connection, title: str, note: str | None, area: str | None,
                     reason: str | None) -> tuple[str, str, Rule | None]:
        if reason == "gesagt" and area is not None:
            return area, "gesagt", None
        text = f"{title}\n{note or ''}"
        matching = [r for r in self._rules(c) if r.configured and similar.contains_phrase(r.phrase, text)]
        if matching:
            rule = max(matching, key=lambda r: (len(similar.normalise(r.phrase)), -r.id))
            return rule.area, "regel", rule
        if area is not None:
            return area, "geschaetzt", None
        return self.areas.default, "standard", None

    def move(self, task_id: int, to: str, *, person: str | None = None, since: str | None = None, source: str,
             force: bool = False) -> Task:
        """Move a task to another list; `warten` needs the person waited on, and `since` (a stamp not after now)
        keeps an earlier start of the wait, for an undo. A closed task (`erledigt`, `verworfen`) that goes back
        into an open list while an open task is likely the same is refused with a `DuplicateError` (nothing is
        written) unless `force`."""
        source = _source(source)
        if to not in LISTS:
            raise StoreError(f"Unbekannte Liste „{to}“.")
        if since is not None:
            if to != "warten":
                raise StoreError("Ein Datum geht nur bei „Warten auf“.")
            since = self._since(since)
        if to == "warten":
            person = _person(person)
        elif person is not None:
            raise StoreError("Eine Person geht nur bei Aufgaben in „Warten auf“.")
        with self._write("move") as c:
            task = self._get(c, task_id)
            if task.list == to:
                raise StoreError(f"#{task_id} steht schon in {LIST_NAMES[to]}.")
            if (task.list not in OPEN_LISTS and to in OPEN_LISTS and not force
                    and (dup := self._duplicate(c, task.title, skip=task_id)) is not None):
                raise DuplicateError(task_id, dup)
            now = self._now()
            waiting_for, waiting_since = (person, since or now) if to == "warten" else (None, None)
            closed = now if to == "erledigt" else None
            c.execute("UPDATE tasks SET list = ?, waiting_for = ?, waiting_since = ?, closed = ?, moved = ? "
                      "WHERE id = ?", (to, waiting_for, waiting_since, closed, now, task_id))
            self._log(c, task_id, "list", task.list, to, now, source)
            if to == "warten":
                self._log(c, task_id, "person", None, person, now, source)
            return self._get(c, task_id)

    def done(self, task_id: int, *, source: str) -> Task:
        return self.move(task_id, "erledigt", source=source)

    def change(self, task_id: int, *, title: str | None = None, note: str | None = None, area: str | None = None,
               person: str | None = None, source: str, force: bool = False) -> ChangeResult:
        """Change title, note (`""` removes it), area or the person waited on. A new title that is likely the same
        as another open task is refused (nothing is written) unless `force`."""
        source = _source(source)
        new_title = _title(title) if title is not None else None
        new_note = _note(note) if note is not None else None
        if area is not None:
            self._area(area)
        new_person = _person(person) if person is not None else None
        with self._write("change") as c:
            task = self._get(c, task_id)
            if new_person is not None and task.list != "warten":
                raise StoreError("Eine Person geht nur bei Aufgaben in „Warten auf“.")
            changes = []
            if new_title is not None and new_title != task.title:
                changes.append(("title", task.title, new_title))
            if note is not None and new_note != task.note:
                changes.append(("note", task.note, new_note))
            if area is not None and area != task.area:
                changes.append(("area", task.area, area))
            if new_person is not None and new_person != task.waiting_for:
                changes.append(("person", task.waiting_for, new_person))
            if not changes:
                raise StoreError("Nichts geändert.")
            if (new_title is not None and new_title != task.title and task.list in OPEN_LISTS and not force
                    and (dup := self._duplicate(c, new_title, skip=task_id)) is not None):
                return ChangeResult(task, (), dup)
            now = self._now()
            for field, old, new in changes:
                if field == "title":
                    c.execute("UPDATE tasks SET title = ? WHERE id = ?", (new, task_id))
                elif field == "note":
                    c.execute("UPDATE tasks SET note = ? WHERE id = ?", (new, task_id))
                elif field == "area":
                    c.execute("UPDATE tasks SET area = ? WHERE id = ?", (new, task_id))
                else:
                    c.execute("UPDATE tasks SET waiting_for = ?, waiting_since = ? WHERE id = ?",
                              (new, now, task_id))
                self._log(c, task_id, field, old, new, now, source)
            return ChangeResult(self._get(c, task_id), tuple(f for f, _, _ in changes), None)

    def get(self, task_id: int) -> Task:
        with self._read("get") as c:
            return self._get(c, task_id)

    def history(self, task_id: int) -> list[Event]:
        """Every move and change of a task, oldest first."""
        with self._read("history") as c:
            self._get(c, task_id)
            rows = c.execute("SELECT field, old, new, at, source FROM history WHERE task_id = ? ORDER BY id",
                             (task_id,))
            return [Event(r["field"], r["old"], r["new"], r["at"], r["source"]) for r in rows]

    def list(self, list: str | None = None, area: str | None = None, page: int = 1, limit: int = 20,
             order: str = "newest", closed_days: int | None = None) -> Page:
        """One list (any of the six) or all open lists, optionally one area, newest first (`erledigt` by the date
        it was closed); `order="oldest"` reverses it, and `order="waiting"` (only for `warten`) puts the longest
        wait first. `closed_days` keeps only the tasks of `erledigt` closed in that many last days."""
        if list is not None and list not in LISTS:
            raise StoreError(f"Unbekannte Liste „{list}“.")
        if closed_days is not None and list != "erledigt":
            raise StoreError("Die Tage gehen nur bei „Erledigt“.")
        if not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise StoreError(f"Es gehen 1 bis {MAX_LIMIT} Aufgaben pro Seite.")
        if not isinstance(page, int) or page < 1:
            raise StoreError("Die Seite beginnt bei 1.")
        if order not in ORDERS:
            raise StoreError("Unbekannte Reihenfolge.")
        if order == "waiting" and list != "warten":
            raise StoreError("Diese Reihenfolge geht nur bei „Warten auf“.")
        lists = (list,) if list is not None else OPEN_LISTS
        where = f"list IN ({', '.join('?' * len(lists))})"
        params: tuple = lists
        if area is not None:
            where += " AND area = ?"
            params += (area,)
        if closed_days is not None:
            where += " AND closed >= ?"
            params += (self._closed_after(closed_days),)
        order_by = _ORDER_BY[(order, list == "erledigt")]
        with self._read("list") as c:
            total = c.execute(f"SELECT COUNT(*) FROM tasks WHERE {where}", params).fetchone()[0]
            rows = c.execute(f"SELECT * FROM tasks WHERE {where} ORDER BY {order_by} LIMIT ? OFFSET ?",
                             params + (limit, (page - 1) * limit))
            return Page(tuple(_task(r) for r in rows), total, page, limit)

    def counts(self, area: str | None = None, closed_days: int | None = None) -> dict[str, int]:
        """The number of tasks in each of the six lists (0 for an empty one), optionally of one area.
        `closed_days` counts in `erledigt` only the tasks closed in that many last days."""
        where, params = ("WHERE area = ?", (area,)) if area is not None else ("", ())
        after = self._closed_after(closed_days) if closed_days is not None else None
        with self._read("counts") as c:
            rows = c.execute(f"SELECT list, COUNT(*) FROM tasks {where} GROUP BY list", params).fetchall()
            found = {r[0]: r[1] for r in rows}
            if after is not None:
                cond = "list = 'erledigt' AND closed >= ?" + (" AND area = ?" if area is not None else "")
                found["erledigt"] = c.execute(f"SELECT COUNT(*) FROM tasks WHERE {cond}",
                                              (after,) + params).fetchone()[0]
        return {name: found.get(name, 0) for name in LISTS}

    def area_counts(self, list: str) -> dict[str, int]:
        """The number of tasks per area in one list, for every area that occurs there, also areas that are no
        longer in the config."""
        if list not in LISTS:
            raise StoreError(f"Unbekannte Liste „{list}“.")
        with self._read("area_counts") as c:
            rows = c.execute("SELECT area, COUNT(*) FROM tasks WHERE list = ? GROUP BY area", (list,)).fetchall()
        return {r[0]: r[1] for r in rows}

    def find(self, text: str, limit: int = FIND_LIMIT) -> list[Task]:
        """Open tasks like the text, best first."""
        if not isinstance(text, str) or not text.strip():
            raise StoreError("Wonach soll gesucht werden?")
        limit = max(1, min(limit, FIND_LIMIT))
        with self._read("find") as c:
            tasks = self._open_tasks(c)  # newest first; the stable sort keeps that order among equal scores
        scored = [(similar.similarity(text, t.title), t) for t in tasks]
        scored = sorted((s for s in scored if s[0] > 0), key=lambda s: -s[0])
        return [t for _, t in scored[:limit]]

    # -- area rules --------------------------------------------------------------------------------------------

    def rules(self) -> list[Rule]:
        with self._read("rules") as c:
            return self._rules(c)

    def add_rule(self, phrase: str, area: str) -> Rule:
        """A phrase that puts a task into an area when it occurs in the title or note."""
        phrase = _one_line(phrase) if isinstance(phrase, str) else ""
        if not phrase or len(phrase) > MAX_PHRASE:
            raise StoreError(f"Eine Regel braucht einen Ausdruck mit 1 bis {MAX_PHRASE} Zeichen.")
        normalised = similar.normalise(phrase)
        if len(normalised) < MIN_PHRASE:
            raise StoreError(f"Der Ausdruck einer Regel braucht mindestens {MIN_PHRASE} Buchstaben oder Ziffern.")
        self._area(area)
        with self._write("add_rule") as c:
            if c.execute("SELECT 1 FROM rules WHERE normalised = ?", (normalised,)).fetchone():
                raise StoreError(f"Für „{phrase}“ gibt es schon eine Regel.")
            cur = c.execute("INSERT INTO rules (phrase, normalised, area, created) VALUES (?, ?, ?, ?)",
                            (phrase, normalised, area, self._now()))
            return next(r for r in self._rules(c) if r.id == cur.lastrowid)

    def remove_rule(self, rule_id: int) -> Rule:
        """Remove an area rule (rules can be removed; tasks cannot)."""
        with self._write("remove_rule") as c:
            rule = next((r for r in self._rules(c) if r.id == rule_id), None)
            if rule is None:
                raise StoreError(f"Keine Regel #{rule_id}.")
            c.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
            return rule
