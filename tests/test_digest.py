"""The digests: their texts, the message limit, unconfigured areas and building them while another thread writes."""
import ast
import re
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from merlin_desk import digest
from merlin_desk.config import AreaConfig
from merlin_desk.digest import MESSAGE_LIMIT, Digests, Section, fit, units
from merlin_desk.store import Store

THURSDAY = datetime(2026, 12, 3, 7, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, start=THURSDAY):
        self.t = start

    def __call__(self):
        return self.t

    def tick(self, **delta):
        self.t += timedelta(**delta)


class DigestTestCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = Path(d.name) / "state"
        self.clock = Clock()
        self.s = self.open(AreaConfig(("privat", "beruflich"), "privat"))
        self.d = Digests(self.s, self.clock)

    def open(self, areas):
        s = Store.open(self.state, areas, self.clock)
        self.addCleanup(s.close)
        return s

    def add(self, title, **kw):
        kw.setdefault("source", "cli")
        if "area" in kw:
            kw.setdefault("area_reason", "gesagt")
        r = self.s.add(title, **kw)
        self.assertTrue(r.created, title)
        self.clock.tick(minutes=1)
        return r.task


class MorningTests(DigestTestCase):
    def test_grouped_by_area_with_the_counts_line(self):
        a = self.add("Angebot schreiben", list="naechste", area="beruflich")
        b = self.add("Brille abholen", list="naechste")
        c = self.add("Mama anrufen", list="naechste")
        self.add("Paket zurückschicken")
        self.add("Unterlagen", list="warten", person="Frau Kern")
        self.add("Rechnung", list="warten", person="Herr Ost", area="beruflich")
        self.add("Segeln lernen", list="irgendwann")
        self.assertEqual(self.d.morning(), "\n".join([
            "Guten Morgen! Heute ist Donnerstag.",
            "",
            "Deine nächsten Schritte:",
            "",
            "Privat:",
            f"• #{b.id} Brille abholen",
            f"• #{c.id} Mama anrufen",
            "",
            "Beruflich:",
            f"• #{a.id} Angebot schreiben",
            "",
            "Eingang: 1 zu sortieren · Warten auf: 2",
        ]))

    def test_the_weekday_is_the_clocks_own(self):
        self.assertTrue(self.d.morning().startswith("Guten Morgen! Heute ist Donnerstag.\n"))
        self.clock.t = datetime(2026, 12, 4, 0, 10, tzinfo=timezone(timedelta(hours=1)))  # Thursday 23:10 UTC
        self.assertTrue(self.d.morning().startswith("Guten Morgen! Heute ist Freitag.\n"))
        self.clock.t = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
        self.assertIn("Heute ist Sonntag.", self.d.morning())

    def test_empty_next_actions_give_one_friendly_line(self):
        self.add("Paket zurückschicken")
        self.add("Brille", list="naechste")
        self.s.done(1 + 1, source="cli")
        self.assertEqual(self.d.morning(), "\n".join([
            "Guten Morgen! Heute ist Donnerstag.",
            "",
            "Keine nächsten Schritte – ein guter Moment, den Eingang zu sortieren.",
            "",
            "Eingang: 1 zu sortieren · Warten auf: 0",
        ]))

    def test_an_area_no_longer_in_the_config_is_shown(self):
        a = self.add("Angebot schreiben", list="naechste", area="beruflich")
        b = self.add("Brille abholen", list="naechste")
        self.s.close()
        self.s = self.open(AreaConfig(("privat",), "privat"))
        self.d = Digests(self.s, self.clock)
        text = self.d.morning()
        self.assertIn(f"Privat:\n• #{b.id} Brille abholen\n\nBeruflich:\n• #{a.id} Angebot schreiben\n", text)
        for kind in ("morning", "evening", "markdown"):
            self.assertIn("Angebot schreiben", self.d.build(kind))
        self.s.move(a.id, "warten", person="Firma", source="cli")
        self.assertIn(f"• #{a.id} Angebot schreiben (beruflich) – Firma, seit heute", self.d.weekly())


class EveningTests(DigestTestCase):
    def test_count_list_and_question(self):
        a = self.add("Brille abholen", list="naechste")
        b = self.add("Angebot schreiben", list="naechste", area="beruflich")
        self.add("Paket zurückschicken")
        self.assertEqual(self.d.evening(), "\n".join([
            "Guten Abend!",
            "",
            "Offen in Nächste Schritte: 2",
            f"• #{a.id} Brille abholen (privat)",
            f"• #{b.id} Angebot schreiben (beruflich)",
            "",
            "Was beschäftigt dich, was steht morgen an? Antworte einfach hier.",
        ]))

    def test_empty(self):
        self.assertEqual(self.d.evening(), "Guten Abend!\n\nKeine offenen nächsten Schritte.\n\n"
                                           "Was beschäftigt dich, was steht morgen an? Antworte einfach hier.")


class WeeklyTests(DigestTestCase):
    def test_review(self):
        inbox = [self.add(f"Eingang Nummer {i} {'abcdefghijklmn'[i]}") for i in range(12)]
        w1 = self.add("Unterlagen", list="warten", person="Frau Kern")
        w2 = self.add("Rechnung", list="naechste", area="beruflich")
        some = [self.add(f"Irgendwann {w}", list="irgendwann") for w in ("Segeln", "Spanisch", "Garten", "Japan")]
        old_done, new_done, dropped = self.add("Alt"), self.add("Neu"), self.add("Weg")
        self.s.done(old_done.id, source="cli")
        self.clock.tick(days=3)
        self.s.move(w2.id, "warten", person="Herr Ost", since="2026-12-01T08:00:00Z", source="cli")
        self.s.done(new_done.id, source="cli")
        self.s.move(dropped.id, "verworfen", source="cli")
        self.clock.tick(days=5)  # old_done was closed 8 days ago, new_done 5 days ago
        text = self.d.weekly()
        self.assertEqual(text, "\n".join([
            "Wochenrückblick",
            "",
            "Eingang (12), die ältesten zuerst:",
            *[f"• #{t.id} {t.title} (privat)" for t in inbox[:10]],
            "+2 weitere",
            "",
            "Warten auf (2), am längsten zuerst:",
            f"• #{w2.id} Rechnung (beruflich) – Herr Ost, seit 10 Tagen",
            f"• #{w1.id} Unterlagen (privat) – Frau Kern, seit 8 Tagen",
            "",
            "Irgendwann/Vielleicht: 4, die ältesten:",
            *[f"• #{t.id} {t.title} (privat)" for t in some[:3]],
            "+1 weitere",
            "",
            "Erledigt in den letzten 7 Tagen: 1",
            "",
            "Antworte hier oder öffne das Dashboard.",
        ]))

    def test_waiting_days_count_calendar_days(self):
        self.add("Unterlagen", list="warten", person="Frau Kern")
        self.assertIn("– Frau Kern, seit heute", self.d.weekly())
        self.clock.tick(hours=17)  # 07:01 to 00:01 the next day (UTC)
        self.assertIn("– Frau Kern, seit 1 Tag", self.d.weekly())

    def test_empty(self):
        self.assertEqual(self.d.weekly(), "\n".join([
            "Wochenrückblick", "", "Eingang: leer – alles sortiert.", "", "Warten auf: auf niemanden – gut so.",
            "", "Irgendwann/Vielleicht: leer.", "", "Erledigt in den letzten 7 Tagen: 0", "",
            "Antworte hier oder öffne das Dashboard.",
        ]))


class MarkdownTests(DigestTestCase):
    def test_all_open_lists_and_recent_done(self):
        a = self.add("Paket zurückschicken")
        b = self.add("Brille abholen", list="naechste")
        c = self.add("Unterlagen", list="warten", person="Frau_Kern")
        old, new, dropped = self.add("Alte Sache"), self.add("Neue Sache"), self.add("Verworfene Sache")
        self.s.done(old.id, source="cli")
        self.clock.tick(days=25)
        self.s.done(new.id, source="cli")
        self.s.move(dropped.id, "verworfen", source="cli")
        self.clock.tick(days=10)
        text = self.d.markdown()
        lines = text.splitlines()
        self.assertEqual(lines[0], "> Erzeugt von merlin-desk am 2027-01-07 07:06. Änderungen an dieser Datei "
                                   "gehen beim nächsten Abruf verloren.")
        self.assertEqual(lines[1:], [
            "", "# Aufgaben",
            "", "## Eingang (1)", "", f"- #{a.id} Paket zurückschicken (privat)",
            "", "## Nächste Schritte (1)", "", f"- #{b.id} Brille abholen (privat)",
            "", "## Warten auf (1)", "", f"- #{c.id} Unterlagen (privat, wartet auf Frau\\_Kern seit 2026-12-03)",
            "", "## Irgendwann/Vielleicht (0)", "", "(leer)",
            "", "## Erledigt (letzte 30 Tage) (1)", "", f"- #{new.id} Neue Sache (privat, erledigt am 2026-12-28)",
        ])
        self.assertNotIn("Verworfen", text)
        self.assertNotIn("Alte Sache", text)

    def test_titles_cannot_add_markup(self):
        self.add("# [x](http://a) <b>*fett*</b> ![bild](y) `code`")
        line = next(line for line in self.d.markdown().splitlines() if line.startswith("- #"))
        self.assertEqual(line, "- #1 \\# \\[x\\](http://a) \\<b\\>\\*fett\\*\\</b\\> \\!\\[bild\\](y) \\`code\\` "
                               "(privat)")

    def test_long_lists_are_complete(self):
        for i in range(120):
            self.add(f"Aufgabe {i:03d} {'x' * (i % 7)} {chr(0x41 + i % 26)}{i}", force=True)
        lines = self.d.markdown().splitlines()
        self.assertIn("## Eingang (120)", lines)
        self.assertEqual(len([line for line in lines if line.startswith("- #")]), 120)


class LimitTests(DigestTestCase):
    def fill(self, title):
        lists = ("naechste", "eingang", "warten", "irgendwann")
        for i in range(500):
            name = lists[i % 4]
            area = ("privat", "beruflich")[i // 4 % 2]
            text = f"{i:03d} {title(i)}"[:200]
            kw = {"person": f"Person {i}"} if name == "warten" else {}
            self.add(text, list=name, area=area, force=True, **kw)

    def check(self):
        for kind in ("morning", "evening", "weekly"):
            with self.subTest(kind=kind):
                text = self.d.build(kind)
                self.assertLessEqual(units(text), MESSAGE_LIMIT)
                self.assertGreater(units(text), MESSAGE_LIMIT - 300)  # the room is used
                more = [int(m) for m in re.findall(r"^\+(\d+) weitere$", text, re.M)]
                self.assertTrue(more)
                shown = len(re.findall(r"^• #", text, re.M))
                if kind == "evening":
                    self.assertEqual(shown + sum(more), 125)
                elif kind == "morning":
                    self.assertEqual(shown + sum(more), 125)
                    self.assertIn("Eingang: 125 zu sortieren · Warten auf: 125", text)
                else:
                    self.assertEqual(shown + sum(more), 125 * 3)
                    self.assertTrue(text.endswith("\n\nAntworte hier oder öffne das Dashboard."))
                    self.assertIn("Erledigt in den letzten 7 Tagen: 0", text)

    def test_500_long_tasks(self):
        self.fill(lambda i: "Eine sehr lange Aufgabe mit vielen Wörtern " * 5)
        self.check()

    def test_500_long_emoji_tasks(self):
        self.fill(lambda i: "🦉📚✅ " * 60)
        self.check()

    def test_fit_reserves_room_for_later_sections(self):
        sections = [Section(("A:",), tuple(f"a{i}" for i in range(100)), 300),
                    Section(("B:",), ("b1", "b2"), 2)]
        text = fit(["Kopf"], sections, ["Ende"], limit=60)
        self.assertLessEqual(units(text), 60)
        lines = text.splitlines()
        self.assertEqual(lines[:2], ["Kopf", "A:"])
        shown = len([line for line in lines if line.startswith("a")])
        self.assertGreater(shown, 0)
        self.assertEqual(lines[-4:], [f"+{300 - shown} weitere", "B:", "+2 weitere", "Ende"])
        later = fit(["Kopf"], [Section(("A:",), ("a1", "a2"), 2),
                               Section(("B:",), tuple(f"b{i}" for i in range(50)), 50)], ["Ende"], limit=60)
        self.assertLessEqual(units(later), 60)
        lines = later.splitlines()
        self.assertEqual(lines[:5], ["Kopf", "A:", "a1", "a2", "B:"])
        shown = len([line for line in lines if line.startswith("b")])
        self.assertEqual(lines[-2:], [f"+{50 - shown} weitere", "Ende"])
        self.assertEqual(fit(["K"], [Section(("A:",), ("a",), 1)], ["E"]), "K\nA:\na\nE")

    def test_the_limit_is_one_constant(self):
        source = Path(digest.__file__).read_text()
        self.assertEqual(MESSAGE_LIMIT, 3800)
        code = ast.parse(source)
        self.assertNotIn(4096, [n.value for n in ast.walk(code) if isinstance(n, ast.Constant)])
        fit_def = next(n for n in ast.walk(code) if isinstance(n, ast.FunctionDef) and n.name == "fit")
        self.assertEqual([ast.unparse(d) for d in fit_def.args.defaults], ["MESSAGE_LIMIT"])


class IsolationTests(unittest.TestCase):
    def test_digest_reads_only_through_the_store(self):
        source = Path(digest.__file__).read_text()
        imported = {(n.module or "") for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom)}
        imported |= {a.name for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Import) for a in n.names}
        for forbidden in ("sqlite3", "dashboard", "config", "bridge"):
            self.assertFalse([m for m in imported if forbidden in m], forbidden)
        self.assertNotIn("http", source.replace("http://a", ""))


class ThreadTests(DigestTestCase):
    def test_digests_while_another_thread_writes(self):
        errors, stop = [], threading.Event()

        def write():
            try:
                for i in range(150):
                    r = self.s.add(f"Aufgabe {i} {'abcdefghij'[i % 10]}{i * 7}", source="chat", force=True)
                    if i % 3 == 0:
                        self.s.move(r.task.id, "naechste", source="chat")
                    elif i % 3 == 1:
                        self.s.move(r.task.id, "warten", person="Jemand", source="chat")
                    if i % 5 == 0:
                        self.s.done(r.task.id, source="chat")
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)
            finally:
                stop.set()

        def read():
            try:
                while not stop.is_set():
                    for kind in digest.KINDS:
                        text = Digests(self.s, self.clock).build(kind)
                        if kind != "markdown":
                            self.assertLessEqual(units(text), MESSAGE_LIMIT)
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        threads = [threading.Thread(target=write), threading.Thread(target=read)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        counts = self.s.counts()
        self.assertEqual(sum(counts.values()), 150)
        self.assertEqual(counts["erledigt"], 30)
        self.assertIn(f"Offen in Nächste Schritte: {counts['naechste']}", self.d.evening())


if __name__ == "__main__":
    unittest.main()
