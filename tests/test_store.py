"""The task store: lists, history, areas and rules, duplicates, search, paging, threads and errors."""
import contextlib
import io
import os
import re
import sqlite3
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from merlin_desk import store as store_module
from merlin_desk.config import AreaConfig
from merlin_desk.store import MIGRATIONS, DuplicateError, Event, Store, StoreError

AREAS = AreaConfig(("privat", "beruflich"), "privat")
START = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)


class Clock:
    """A clock that stands still unless told to move."""

    def __init__(self, start=START):
        self.t = start

    def __call__(self):
        return self.t

    def tick(self, **delta):
        self.t += timedelta(**delta)


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name) / "state"
        self.clock = Clock()
        self.s = self.open()

    def open(self, areas=AREAS, **kw) -> Store:
        s = Store.open(self.dir, areas, self.clock, **kw)
        self.addCleanup(s.close)
        return s

    def add(self, title, **kw):
        kw.setdefault("source", "cli")
        r = self.s.add(title, **kw)
        self.assertTrue(r.created, title)
        return r.task


class FileTests(StoreTestCase):
    def test_reopen_keeps_tasks_history_and_rules(self):
        t = self.add("Brille abholen", note="beim Optiker")
        self.s.move(t.id, "naechste", source="chat")
        rule = self.s.add_rule("Kunde Meier", "beruflich")
        self.s.close()
        s = self.open()
        self.assertEqual(s.get(t.id).title, "Brille abholen")
        self.assertEqual(s.get(t.id).note, "beim Optiker")
        self.assertEqual([(e.field, e.old, e.new, e.source) for e in s.history(t.id)],
                         [("list", None, "eingang", "cli"), ("list", "eingang", "naechste", "chat")])
        self.assertEqual([r.id for r in s.rules()], [rule.id])

    def test_schema_version_permissions_and_wal(self):
        conn = sqlite3.connect(self.dir / "desk.db")
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir / "desk.db").st_mode), 0o600)

    def test_a_newer_database_is_refused(self):
        self.s.close()
        conn = sqlite3.connect(self.dir / "desk.db")
        conn.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
        conn.close()
        with self.assertRaisesRegex(StoreError, "neueren Version"):
            Store.open(self.dir, AREAS, self.clock)

    def test_opening_an_up_to_date_database_does_not_need_the_write_lock(self):
        t = self.add("Brille abholen")
        holder = sqlite3.connect(self.dir / "desk.db", isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        self.addCleanup(holder.execute, "ROLLBACK")
        s = self.open(busy_timeout_ms=50)
        self.assertEqual([x.id for x in s.list().items], [t.id])

    def test_two_stores_open_a_fresh_file_at_the_same_time(self):
        for round in range(5):
            with self.subTest(round=round):
                state = Path(self._dir.name) / f"fresh{round}"
                barrier = threading.Barrier(2)
                results = [None, None]

                def work(i):
                    barrier.wait()
                    try:
                        results[i] = Store.open(state, AREAS, self.clock)
                    except StoreError as e:
                        results[i] = e

                threads = [threading.Thread(target=work, args=(i,)) for i in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                for r in results:
                    self.assertIsInstance(r, Store)
                    self.addCleanup(r.close)
                conn = sqlite3.connect(state / "desk.db")
                self.addCleanup(conn.close)
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
                self.assertEqual(sorted(r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'")), ["history", "rules", "tasks"])
                self.assertEqual(results[0].add("Brille abholen", source="cli").task.id, 1)
                self.assertFalse(results[1].add("Brille abholen", source="cli").created)

    def test_a_newer_database_is_refused_while_another_connection_writes(self):
        self.s.close()
        holder = sqlite3.connect(self.dir / "desk.db", isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
        holder.execute("BEGIN IMMEDIATE")
        self.addCleanup(holder.execute, "ROLLBACK")
        with self.assertRaises(StoreError) as cm:
            Store.open(self.dir, AREAS, self.clock, busy_timeout_ms=50)
        self.assertEqual(str(cm.exception), store_module.NEWER)

    def test_a_file_that_is_not_a_database_gives_the_generic_message(self):
        self.s.close()
        (self.dir / "desk.db").write_bytes(b"this is not sqlite" * 100)
        for name in ("desk.db-wal", "desk.db-shm"):
            (self.dir / name).unlink(missing_ok=True)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(StoreError) as cm:
            Store.open(self.dir, AREAS, self.clock)
        self.assertEqual(str(cm.exception), store_module.BROKEN)
        self.assertNotIn(str(self.dir), str(cm.exception))
        self.assertIn("merlin-desk store: open: DatabaseError", err.getvalue())


class TaskTests(StoreTestCase):
    def test_add_defaults(self):
        r = self.s.add("  Brille\n abholen ", source="chat")
        self.assertEqual((r.task.title, r.task.list, r.task.area, r.task.source), ("Brille abholen", "eingang",
                                                                                    "privat", "chat"))
        self.assertEqual((r.task.created, r.task.moved, r.task.closed), ("2026-12-02T08:00:00Z",) * 2 + (None,))
        self.assertEqual(r.area_reason, "standard")

    def test_validation(self):
        cases = [
            (dict(title=""), "Titel ist leer"),
            (dict(title=" \n "), "Titel ist leer"),
            (dict(title="x" * 201), "Titel ist zu lang"),
            (dict(title="ok", note="n" * 2001), "Notiz ist zu lang"),
            (dict(title="ok", area="verein"), "Unbekannter Bereich „verein“. Bekannt: privat, beruflich"),
            (dict(title="ok", source="mail"), "Unbekannte Quelle"),
            (dict(title="ok", list="morgen"), "Neue Aufgaben kommen nur"),
            (dict(title="ok", list="erledigt"), "Neue Aufgaben kommen nur in Eingang"),
            (dict(title="ok", list="verworfen"), "Neue Aufgaben kommen nur in Eingang"),
            (dict(title="ok", list="warten"), "fehlt, auf wen gewartet wird"),
            (dict(title="ok", person="Anna"), "Person geht nur"),
            (dict(title="ok", list="warten", person="x" * 101), "Name ist zu lang"),
        ]
        for kw, message in cases:
            kw.setdefault("source", "cli")
            with self.subTest(kw=kw), self.assertRaisesRegex(StoreError, message):
                self.s.add(kw.pop("title"), **kw)
        self.assertEqual(self.s.list(list="erledigt").total + self.s.list(list="verworfen").total
                         + self.s.list().total, 0)
        self.assertEqual(len(self.add("x" * 200).title), 200)
        self.assertEqual(self.add("mit Notiz", note="  n" * 1 + " ").note, "n")
        self.assertIsNone(self.add("leere Notiz", note="   ").note)

    def test_waiting_needs_a_person_and_records_it(self):
        t = self.add("Angebot", list="warten", person=" Steuer\nberater ")
        self.assertEqual((t.list, t.waiting_for, t.waiting_since), ("warten", "Steuer berater", "2026-12-02T08:00:00Z"))
        self.assertEqual([(e.field, e.old, e.new) for e in self.s.history(t.id)],
                         [("list", None, "warten"), ("person", None, "Steuer berater")])

    def test_moves_set_and_clear_closed_and_are_recorded(self):
        t = self.add("Brille abholen")
        self.clock.tick(hours=1)
        done = self.s.done(t.id, source="dashboard")
        self.assertEqual((done.list, done.closed, done.moved), ("erledigt", "2026-12-02T09:00:00Z",
                                                                "2026-12-02T09:00:00Z"))
        self.clock.tick(hours=1)
        back = self.s.move(t.id, "naechste", source="chat")
        self.assertIsNone(back.closed)
        self.assertEqual(self.s.history(t.id), [
            Event("list", None, "eingang", "2026-12-02T08:00:00Z", "cli"),
            Event("list", "eingang", "erledigt", "2026-12-02T09:00:00Z", "dashboard"),
            Event("list", "erledigt", "naechste", "2026-12-02T10:00:00Z", "chat"),
        ])

    def test_move_refusals(self):
        t = self.add("Brille abholen")
        for args, kw, message in [((t.id, "eingang"), {}, "steht schon in Eingang"),
                                  ((t.id, "morgen"), {}, "Unbekannte Liste"),
                                  ((t.id, "warten"), {}, "fehlt, auf wen"),
                                  ((t.id, "naechste"), {"person": "Anna"}, "Person geht nur"),
                                  ((999, "naechste"), {}, "Keine Aufgabe #999")]:
            with self.subTest(args=args), self.assertRaisesRegex(StoreError, message):
                self.s.move(*args, source="cli", **kw)
        self.assertEqual(len(self.s.history(t.id)), 1)

    def test_reopening_a_closed_task_checks_duplicates(self):
        for closed in ("erledigt", "verworfen"):
            for to in ("eingang", "naechste", "warten", "irgendwann"):
                with self.subTest(closed=closed, to=to):
                    old = self.add(f"Brille abholen {closed} {to}")
                    self.s.move(old.id, closed, source="cli")
                    new = self.add(f"brille abholen {closed} {to}!")
                    before = self.s.history(old.id)
                    kw = {"person": "Optiker"} if to == "warten" else {}
                    with self.assertRaises(DuplicateError) as cm:
                        self.s.move(old.id, to, source="chat", **kw)
                    self.assertEqual(str(cm.exception), f"#{old.id} nicht verschoben, schon offen: #{new.id} "
                                                        f"{new.title} (Eingang)")
                    self.assertEqual(cm.exception.duplicate_of, new)
                    self.assertIsInstance(cm.exception, StoreError)
                    self.assertEqual(self.s.get(old.id).list, closed)
                    self.assertEqual(self.s.history(old.id), before)
                    moved = self.s.move(old.id, to, source="chat", force=True, **kw)
                    self.assertEqual(moved.list, to)
                    self.assertEqual(self.s.history(old.id)[-1].new if to != "warten"
                                     else self.s.history(old.id)[-2].new, to)
                    for t in (old, new):  # out of the way of the next round
                        self.s.move(t.id, "verworfen", source="cli")

    def test_reopening_without_an_open_duplicate_and_other_moves_are_not_checked(self):
        a = self.add("Brille abholen")
        b = self.add("Brille abholen", force=True)
        self.assertEqual(self.s.move(a.id, "naechste", source="cli").list, "naechste")
        self.assertEqual(self.s.move(a.id, "warten", person="Optiker", source="cli").list, "warten")
        self.assertEqual(self.s.move(a.id, "irgendwann", source="cli").list, "irgendwann")
        self.assertEqual(self.s.move(a.id, "erledigt", source="cli").list, "erledigt")
        self.assertEqual(self.s.move(a.id, "verworfen", source="cli").list, "verworfen")
        self.assertEqual(self.s.move(b.id, "verworfen", source="cli").list, "verworfen")
        self.assertEqual(self.s.move(b.id, "erledigt", source="cli").list, "erledigt")
        self.assertEqual(self.s.move(a.id, "eingang", source="cli").list, "eingang")  # b is closed
        with self.assertRaises(DuplicateError):
            self.s.move(b.id, "eingang", source="cli")

    def test_dropping_hides_but_keeps_the_task(self):
        t = self.add("Brille abholen")
        self.s.move(t.id, "verworfen", source="chat")
        self.assertEqual(self.s.list().total, 0)
        self.assertEqual([x.id for x in self.s.list(list="verworfen").items], [t.id])
        self.assertEqual(self.s.get(t.id).list, "verworfen")

    def test_history_keeps_its_order_in_the_same_second(self):
        t = self.add("Brille abholen")
        self.s.move(t.id, "naechste", source="cli")
        self.s.move(t.id, "irgendwann", source="cli")
        self.s.change(t.id, area="beruflich", source="cli")
        self.s.move(t.id, "naechste", source="cli")
        self.assertEqual([(e.field, e.new) for e in self.s.history(t.id)],
                         [("list", "eingang"), ("list", "naechste"), ("list", "irgendwann"),
                          ("area", "beruflich"), ("list", "naechste")])

    def test_the_person_stays_in_the_history_after_leaving_warten(self):
        t = self.add("Unterlagen")
        self.s.move(t.id, "warten", person="Steuerberater", source="cli")
        done = self.s.done(t.id, source="cli")
        self.assertEqual((done.waiting_for, done.waiting_since), (None, None))
        self.s.close()
        s = self.open()
        self.assertEqual([(e.field, e.old, e.new) for e in s.history(t.id)],
                         [("list", None, "eingang"), ("list", "eingang", "warten"),
                          ("person", None, "Steuerberater"), ("list", "warten", "erledigt")])

    def test_change_the_person(self):
        t = self.add("Unterlagen", list="warten", person="Steuerberater")
        self.clock.tick(days=2)
        r = self.s.change(t.id, person="Finanzamt", source="chat")
        self.assertEqual(r.changed, ("person",))
        self.assertEqual((r.task.list, r.task.waiting_for, r.task.waiting_since),
                         ("warten", "Finanzamt", "2026-12-04T08:00:00Z"))
        self.assertEqual(self.s.history(t.id)[-1], Event("person", "Steuerberater", "Finanzamt",
                                                         "2026-12-04T08:00:00Z", "chat"))
        with self.assertRaisesRegex(StoreError, "Nichts geändert"):
            self.s.change(t.id, person="Finanzamt", source="chat")
        with self.assertRaisesRegex(StoreError, "fehlt, auf wen"):
            self.s.change(t.id, person=" ", source="chat")
        other = self.add("Brille abholen")
        with self.assertRaisesRegex(StoreError, "Eine Person geht nur bei Aufgaben in „Warten auf“."):
            self.s.change(other.id, person="Anna", source="cli")
        self.assertEqual(len(self.s.history(other.id)), 1)
        self.assertIsNone(self.s.get(other.id).waiting_for)

    def test_change_fields(self):
        t = self.add("Brille abholen", note="Optiker")
        self.clock.tick(minutes=5)
        r = self.s.change(t.id, title="Brille beim Optiker holen", note="", area="beruflich", source="dashboard")
        self.assertEqual(r.changed, ("title", "note", "area"))
        self.assertEqual((r.task.title, r.task.note, r.task.area, r.task.moved),
                         ("Brille beim Optiker holen", None, "beruflich", "2026-12-02T08:00:00Z"))
        self.assertEqual(self.s.history(t.id)[1:], [
            Event("title", "Brille abholen", "Brille beim Optiker holen", "2026-12-02T08:05:00Z", "dashboard"),
            Event("note", "Optiker", None, "2026-12-02T08:05:00Z", "dashboard"),
            Event("area", "privat", "beruflich", "2026-12-02T08:05:00Z", "dashboard"),
        ])
        self.assertEqual(self.s.change(t.id, note="neu", source="cli").task.note, "neu")
        with self.assertRaisesRegex(StoreError, "Unbekannter Bereich"):
            self.s.change(t.id, area="verein", source="cli")
        with self.assertRaisesRegex(StoreError, "Nichts geändert"):
            self.s.change(t.id, title="Brille beim Optiker holen", area="beruflich", source="cli")
        with self.assertRaisesRegex(StoreError, "Keine Aufgabe"):
            self.s.change(999, title="x", source="cli")

    def test_change_title_checks_duplicates(self):
        a = self.add("Brille abholen")
        b = self.add("Paket abholen")
        self.assertEqual(self.s.change(a.id, title="brille ABHOLEN", source="cli").changed, ("title",))  # not itself
        r = self.s.change(b.id, title="Brille abholen!", source="cli")
        self.assertEqual((r.changed, r.duplicate_of.id), ((), a.id))
        self.assertEqual(self.s.get(b.id).title, "Paket abholen")
        self.assertEqual(len(self.s.history(b.id)), 1)
        self.assertEqual(self.s.change(b.id, title="Brille abholen!", source="cli", force=True).task.title,
                         "Brille abholen!")


class AreaTests(StoreTestCase):
    def test_resolution_order(self):
        self.s.add_rule("Meier", "beruflich")
        long = self.s.add_rule("Kunde Meier Privat", "privat")
        r = self.s.add("Anruf Kunde Meier privat", area="beruflich", area_reason="gesagt", source="chat")
        self.assertEqual((r.task.area, r.area_reason, r.rule), ("beruflich", "gesagt", None))
        r = self.s.add("Angebot", note="für Kunde Meier privat", area="beruflich", source="chat")
        self.assertEqual((r.task.area, r.area_reason, r.rule), ("privat", "regel", long))
        r = self.s.add("Rechnung an meier", area="privat", area_reason="geschaetzt", source="chat")
        self.assertEqual((r.task.area, r.area_reason, r.rule.phrase), ("beruflich", "regel", "Meier"))
        r = self.s.add("Präsentation", area="beruflich", area_reason="geschaetzt", source="chat")
        self.assertEqual((r.task.area, r.area_reason), ("beruflich", "geschaetzt"))
        r = self.s.add("Fahrrad", source="chat")
        self.assertEqual((r.task.area, r.area_reason), ("privat", "standard"))
        with self.assertRaisesRegex(StoreError, "Grund"):
            self.s.add("x", area="privat", area_reason="geraten", source="chat")

    def test_rules(self):
        r = self.s.add_rule("  Kunde   Meier ", "beruflich")
        self.assertEqual((r.phrase, r.area, r.configured), ("Kunde Meier", "beruflich", True))
        for phrase, area, message in [("kunde meier!", "beruflich", "schon eine Regel"),
                                      ("ab", "privat", "mindestens 3"),
                                      ("!!!", "privat", "mindestens 3"),
                                      ("", "privat", "Ausdruck"),
                                      ("x" * 101, "privat", "Ausdruck"),
                                      ("Verein", "verein", "Unbekannter Bereich")]:
            with self.subTest(phrase=phrase), self.assertRaisesRegex(StoreError, message):
                self.s.add_rule(phrase, area)
        self.assertEqual(self.s.rules(), [r])
        self.assertEqual(self.s.remove_rule(r.id), r)
        self.assertEqual(self.s.rules(), [])
        with self.assertRaisesRegex(StoreError, "Keine Regel"):
            self.s.remove_rule(r.id)

    def test_an_area_removed_from_the_config(self):
        t = self.add("Präsentation", area="beruflich", area_reason="gesagt")
        self.s.add_rule("Meier", "beruflich")
        self.s.close()
        s = self.open(AreaConfig(("privat",), "privat"))
        self.assertEqual(s.get(t.id).area, "beruflich")
        self.assertEqual([x.id for x in s.list().items], [t.id])
        self.assertEqual([x.id for x in s.list(area="beruflich").items], [t.id])
        self.assertEqual([x.id for x in s.find("Präsentation")], [t.id])
        self.assertEqual(len(s.history(t.id)), 1)
        self.assertFalse(s.rules()[0].configured)
        r = s.add("Meier anrufen", source="cli")
        self.assertEqual((r.task.area, r.area_reason), ("privat", "standard"))
        with self.assertRaisesRegex(StoreError, "Unbekannter Bereich „beruflich“. Bekannt: privat"):
            s.change(t.id, area="beruflich", source="cli")


class DuplicateTests(StoreTestCase):
    def test_pairs_from_the_issue(self):
        for first, second, duplicate in [("Brille abholen", "brille abholen!", True),
                                         ("Brille abholen", "Brille beim Optiker abholen", True),
                                         ("Müller anrufen", "Mueller anrufen", True),
                                         ("Brille abholen", "Brille putzen", False),
                                         ("Mama anrufen", "Papa anrufen", False),
                                         ("Paket abholen", "Brille abholen", False)]:
            with self.subTest(first=first, second=second):
                t = self.add(first)
                r = self.s.add(second, source="chat")
                self.assertEqual(r.created, not duplicate)
                if duplicate:
                    self.assertEqual((r.task, r.duplicate_of.id), (None, t.id))
                    forced = self.s.add(second, source="chat", force=True)
                    self.assertTrue(forced.created)
                    self.s.move(forced.task.id, "verworfen", source="cli")
                else:
                    self.s.move(r.task.id, "verworfen", source="cli")
                self.s.move(t.id, "verworfen", source="cli")
        self.assertEqual(self.s.list().total, 0)

    def test_a_duplicate_writes_nothing(self):
        self.add("Brille abholen")
        self.s.add("Brille abholen!", source="chat")
        self.assertEqual(self.s.list().total, 1)

    def test_closed_tasks_never_block(self):
        for to in ("erledigt", "verworfen"):
            with self.subTest(to=to):
                t = self.add("Brille abholen")
                self.s.move(t.id, to, source="cli")
        self.assertTrue(self.s.add("Brille abholen", source="cli").created)

    def test_every_open_list_blocks(self):
        t = self.add("Brille abholen", list="warten", person="Optiker")
        self.assertEqual(self.s.add("brille abholen", source="cli").duplicate_of.id, t.id)


class FindAndListTests(StoreTestCase):
    def test_find(self):
        brille = self.add("Brille abholen")
        self.add("Paket abholen")
        self.add("Mama anrufen")
        self.assertEqual(self.s.find("Brille ist abgeholt")[0].id, brille.id)
        self.assertEqual(self.s.find("Hab die Brille schon abgeholt")[0].id, brille.id)
        self.assertEqual(self.s.find("Fahrrad"), [])
        self.s.done(brille.id, source="cli")
        self.assertNotIn(brille.id, [t.id for t in self.s.find("Brille abholen")])
        with self.assertRaises(StoreError):
            self.s.find("  ")

    def test_find_returns_at_most_ten_best_first(self):
        for i in range(15):
            self.s.add(f"Brille {i} reparieren lassen jetzt", source="cli", force=True)
        exact = self.add("Brille putzen")
        found = self.s.find("Brille putzen")
        self.assertEqual(len(found), 10)
        self.assertEqual(found[0].id, exact.id)

    def test_list_filters_pages_and_orders(self):
        ids = []
        for i in range(7):
            self.clock.tick(minutes=1)
            ids.append(self.add(f"Aufgabe {i}", area="beruflich" if i % 2 else "privat", area_reason="gesagt").id)
        self.s.move(ids[0], "naechste", source="cli")
        self.s.done(ids[1], source="cli")
        self.s.move(ids[2], "verworfen", source="cli")
        page = self.s.list()
        self.assertEqual(page.total, 5)
        self.assertEqual([t.id for t in page.items], [ids[6], ids[5], ids[4], ids[3], ids[0]])
        self.assertEqual([t.id for t in self.s.list(area="beruflich").items], [ids[5], ids[3]])
        self.assertEqual([t.id for t in self.s.list(list="naechste").items], [ids[0]])
        second = self.s.list(page=2, limit=2)
        self.assertEqual(([t.id for t in second.items], second.total, second.pages), ([ids[4], ids[3]], 5, 3))
        self.assertEqual([t.id for t in self.s.list(order="oldest", limit=2).items], [ids[0], ids[3]])
        self.assertEqual(self.s.list(limit=50).total, 5)
        for kw in ({"limit": 51}, {"limit": 0}, {"page": 0}, {"order": "random"}, {"list": "morgen"}):
            with self.subTest(kw=kw), self.assertRaises(StoreError):
                self.s.list(**kw)

    def test_counts_per_list(self):
        empty = dict.fromkeys(store_module.LISTS, 0)
        self.assertEqual(self.s.counts(), empty)
        a = self.add("Brille abholen")
        b = self.add("Paket abholen", area="beruflich", area_reason="gesagt")
        self.add("Mama anrufen", list="naechste")
        self.add("Unterlagen", list="warten", person="Steuerberater", area="beruflich", area_reason="gesagt")
        self.s.done(a.id, source="cli")
        self.s.move(b.id, "verworfen", source="cli")
        self.assertEqual(self.s.counts(), {**empty, "naechste": 1, "warten": 1, "erledigt": 1, "verworfen": 1})
        self.assertEqual(self.s.counts("beruflich"), {**empty, "warten": 1, "verworfen": 1})
        self.assertEqual(self.s.counts("verein"), empty)
        self.assertEqual(list(self.s.counts()), list(store_module.LISTS))

    def test_area_reason_names(self):
        self.assertEqual(set(store_module.AREA_REASON_NAMES), set(store_module.AREA_REASONS))
        self.assertEqual(store_module.AREA_REASON_NAMES["geschaetzt"], "geschätzt")

    def test_done_list_is_ordered_by_closed(self):
        a, b = self.add("Alpha"), self.add("Beta")
        self.clock.tick(minutes=1)
        self.s.done(b.id, source="cli")
        self.clock.tick(minutes=1)
        self.s.done(a.id, source="cli")
        self.assertEqual([t.id for t in self.s.list(list="erledigt").items], [a.id, b.id])
        self.assertEqual([t.id for t in self.s.list(list="erledigt", order="oldest").items], [b.id, a.id])


    def test_done_of_the_last_days(self):
        old, recent, other = self.add("Alpha"), self.add("Beta"), self.add("Gamma", area="beruflich",
                                                                          area_reason="gesagt")
        self.s.done(old.id, source="cli")
        self.clock.tick(days=30)
        self.s.done(recent.id, source="cli")
        self.s.done(other.id, source="cli")
        self.clock.tick(days=1)  # old was closed 31 days ago, the others 1 day ago
        self.assertEqual([t.id for t in self.s.list(list="erledigt", closed_days=30).items], [other.id, recent.id])
        self.assertEqual(self.s.list(list="erledigt", closed_days=30).total, 2)
        self.assertEqual(self.s.list(list="erledigt", closed_days=31).total, 3)
        self.assertEqual(self.s.list(list="erledigt").total, 3)
        self.assertEqual([t.id for t in self.s.list(list="erledigt", area="privat", closed_days=30).items],
                         [recent.id])
        self.assertEqual(self.s.counts(closed_days=30)["erledigt"], 2)
        self.assertEqual(self.s.counts("beruflich", closed_days=30)["erledigt"], 1)
        self.assertEqual(self.s.counts()["erledigt"], 3)
        for kw in ({"list": "naechste", "closed_days": 30}, {"closed_days": 30},
                   {"list": "erledigt", "closed_days": 0}, {"list": "erledigt", "closed_days": True}):
            with self.subTest(kw=kw), self.assertRaises(StoreError):
                self.s.list(**kw)
        with self.assertRaises(StoreError):
            self.s.counts(closed_days=-1)

    def test_move_to_waiting_with_an_earlier_start(self):
        t = self.add("Unterlagen", list="warten", person="Frau Kern")
        self.clock.tick(days=3)
        self.s.done(t.id, source="dashboard")
        back = self.s.move(t.id, "warten", person="Frau Kern", since="2026-12-02T08:00:00Z", source="dashboard")
        self.assertEqual((back.list, back.waiting_for, back.waiting_since),
                         ("warten", "Frau Kern", "2026-12-02T08:00:00Z"))
        self.assertEqual(self.s.history(t.id)[-2:], [
            Event("list", "erledigt", "warten", "2026-12-05T08:00:00Z", "dashboard"),
            Event("person", None, "Frau Kern", "2026-12-05T08:00:00Z", "dashboard"),
        ])
        self.s.done(t.id, source="cli")
        before = self.s.history(t.id)
        for to, since in (("naechste", "2026-12-02T08:00:00Z"), ("warten", "2026-12-02 08:00"),
                          ("warten", "gestern"), ("warten", "2026-12-05T08:00:01Z"), ("warten", 5)):
            with self.subTest(to=to, since=since), self.assertRaises(StoreError):
                self.s.move(t.id, to, person="Frau Kern" if to == "warten" else None, since=since, source="cli")
        self.assertEqual(self.s.history(t.id), before)
        self.assertEqual(self.s.get(t.id).list, "erledigt")
        self.assertEqual(self.s.move(t.id, "warten", person="Frau Kern", source="cli").waiting_since,
                         "2026-12-05T08:00:00Z")


    def test_waiting_order_is_by_the_start_of_the_wait(self):
        early = self.add("Angebot", list="naechste")  # created first, waits from day 5 on
        self.clock.tick(days=1)
        middle = self.add("Unterlagen", list="warten", person="Frau Kern")  # created and waiting since day 1
        self.clock.tick(days=1)
        late = self.add("Rechnung", list="warten", person="Herr Ost")  # created last, waiting since day 0
        self.clock.tick(days=3)
        self.s.move(early.id, "warten", person="Firma", source="cli")
        self.s.move(late.id, "naechste", source="cli")
        self.s.move(late.id, "warten", person="Herr Ost", since="2026-12-02T08:00:00Z", source="cli")
        by_wait = self.s.list(list="warten", order="waiting")
        self.assertEqual([t.id for t in by_wait.items], [late.id, middle.id, early.id])
        self.assertEqual(by_wait.total, 3)
        self.assertEqual([t.id for t in self.s.list(list="warten", order="oldest").items],
                         [early.id, middle.id, late.id])
        self.assertEqual([t.id for t in self.s.list(list="warten", order="waiting", limit=1, page=2).items],
                         [middle.id])
        for name in (None, "eingang", "naechste", "erledigt"):
            with self.subTest(list=name), self.assertRaisesRegex(StoreError, "nur bei „Warten auf“"):
                self.s.list(list=name, order="waiting")

    def test_area_counts(self):
        self.assertEqual(self.s.area_counts("naechste"), {})
        self.add("Brille abholen", list="naechste")
        self.add("Mama anrufen", list="naechste")
        self.add("Angebot schreiben", list="naechste", area="beruflich", area_reason="gesagt")
        self.add("Paket", area="beruflich", area_reason="gesagt")
        self.add("Vereinsbeitrag", list="naechste", area="beruflich", area_reason="gesagt")
        self.assertEqual(self.s.area_counts("naechste"), {"privat": 2, "beruflich": 2})
        self.assertEqual(self.s.area_counts("eingang"), {"beruflich": 1})
        self.s.close()
        reopened = self.open(areas=AreaConfig(("privat",), "privat"))
        self.assertEqual(reopened.area_counts("naechste"), {"privat": 2, "beruflich": 2})
        for name in ("morgen", None):
            with self.subTest(list=name), self.assertRaises(StoreError):
                reopened.area_counts(name)


class ThreadTests(StoreTestCase):
    def test_a_store_can_be_used_from_another_thread(self):
        results = []

        def work():
            results.append(self.s.add("Brille abholen", source="chat").task.id)
            results.append(self.s.list().total)

        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
        self.assertEqual(results, [self.s.list().items[0].id, 1])

    def race(self, stores, title):
        barrier = threading.Barrier(len(stores))
        results = [None] * len(stores)

        def work(i):
            barrier.wait()
            results[i] = stores[i].add(title, source="chat")

        threads = [threading.Thread(target=work, args=(i,)) for i in range(len(stores))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    def check(self, results):
        created = [r for r in results if r.created]
        self.assertEqual(len(created), 1)
        for r in results:
            if not r.created:
                self.assertEqual(r.duplicate_of.id, created[0].task.id)

    def test_concurrent_adds_on_one_store(self):
        self.check(self.race([self.s, self.s], "Brille abholen"))
        self.assertEqual(self.s.list().total, 1)

    def test_concurrent_adds_on_two_connections(self):
        other = self.open()
        titles = ["Brille abholen", "Paket abholen", "Mama anrufen", "Steuer machen", "Auto waschen"]
        for title in titles:
            self.check(self.race([self.s, other], title))
        self.assertEqual(sorted(t.title for t in self.s.list().items), sorted(titles))


class BrokenConnection:
    def execute(self, *args):
        raise sqlite3.DatabaseError("disk image is malformed")

    def close(self):
        pass


class ErrorTests(StoreTestCase):
    def test_a_locked_database(self):
        a = self.open(busy_timeout_ms=100)
        b = self.open()
        b._conn.execute("BEGIN IMMEDIATE")
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(StoreError) as cm:
                a.add("Brille abholen", source="cli")
        finally:
            b._conn.execute("ROLLBACK")
        self.assertEqual(str(cm.exception), "Der Speicher ist gerade belegt. Bitte gleich noch einmal.")
        self.assertIsNone(cm.exception.__cause__)
        self.assertTrue(cm.exception.__suppress_context__)
        self.assertEqual(a.list().total, 0)
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("add", lines[0])
        self.assertIn("OperationalError", lines[0])
        self.assertNotIn("Brille", lines[0])

    def test_other_errors_on_reads(self):
        self.s._conn = BrokenConnection()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(StoreError) as cm:
            self.s.list()
        self.assertEqual(str(cm.exception), store_module.BROKEN)
        self.assertIn("merlin-desk store: list: DatabaseError", err.getvalue())


class NothingIsDeletedTests(unittest.TestCase):
    def test_no_sql_deletes_tasks_or_history(self):
        package = Path(store_module.__file__).parent
        sources = sorted(package.rglob("*.py"))
        self.assertTrue(sources)
        bad = re.compile(r"DELETE\s+FROM\s+[\"`\[]?(tasks|history)\b|DROP\s+TABLE", re.IGNORECASE)
        for path in sources:
            with self.subTest(path=path.name):
                self.assertIsNone(bad.search(path.read_text()))

    def test_the_store_has_no_delete_method(self):
        names = [n for n in dir(Store) if re.search("delete|remove|drop|purge", n, re.IGNORECASE)]
        self.assertEqual(names, ["remove_rule"])


if __name__ == "__main__":
    unittest.main()
