"""The task commands of the command line, end to end through cli.main in a temporary home."""
import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from merlin_desk import __main__ as cli
from merlin_desk.config import AreaConfig
from merlin_desk.store import Store

NOW = datetime(2026, 12, 2, 8, 30, tzinfo=timezone.utc)


class TaskCommandTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = d.name
        patch = mock.patch.object(cli, "now", return_value=NOW)
        patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": self.home, "XDG_STATE_HOME": self.home}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv) -> str:
        code, out, err = self.run_cli(*argv)
        self.assertEqual((code, err), (0, ""), argv)
        return out

    def fails(self, *argv) -> str:
        code, out, err = self.run_cli(*argv)
        self.assertEqual((code, out), (1, ""), argv)
        return err

    def test_add_duplicates_and_force(self):
        self.assertEqual(self.ok("add", "Brille abholen"), "Angelegt #1 in Eingang (privat, Standard)\n")
        self.assertEqual(self.fails("add", "brille abholen!"),
                         "Schon offen: #1 Brille abholen (Eingang) – mit --force trotzdem anlegen\n")
        self.assertEqual(self.ok("add", "brille abholen!", "--force", "--area", "beruflich", "--list", "naechste"),
                         "Angelegt #2 in Nächste Schritte (beruflich)\n")
        self.assertIn("Unbekannter Bereich „verein“. Bekannt: privat, beruflich",
                      self.fails("add", "Verein", "--area", "verein"))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_cli("add", "Fertig", "--list", "erledigt")

    def test_move_back_checks_duplicates_and_force(self):
        self.ok("add", "Brille abholen")
        self.ok("done", "1")
        self.ok("add", "brille abholen!")
        self.assertEqual(self.fails("move", "1", "naechste"),
                         "#1 nicht verschoben, schon offen: #2 brille abholen! (Eingang) "
                         "– mit --force trotzdem verschieben\n")
        self.assertIn("Liste: Erledigt", self.ok("show", "1"))
        self.assertEqual(self.ok("move", "1", "naechste", "--force"), "#1 steht jetzt in Nächste Schritte\n")

    def test_list_move_done_and_find(self):
        self.ok("add", "Brille abholen")
        self.ok("add", "Unterlagen", "--list", "warten", "--person", "Steuerberater")
        self.ok("add", "Paket abholen", "--list", "naechste", "--note", "Post")
        self.assertEqual(self.ok("list"), "Eingang:\n  #1  Brille abholen  [privat]\n"
                         "Nächste Schritte:\n  #3  Paket abholen  [privat]\n"
                         "Warten auf:\n  #2  Unterlagen  [privat]  wartet auf Steuerberater seit 2026-12-02\n"
                         "Seite 1 von 1 (3 Aufgaben)\n")
        self.assertIn("Seite 1 von 1 (1 Aufgaben)", self.ok("list", "--list", "naechste", "--oldest"))
        self.assertEqual(self.ok("list", "--area", "beruflich"), "Keine Aufgaben.\n")
        self.assertIn("fehlt, auf wen gewartet wird", self.fails("move", "1", "warten"))
        self.assertEqual(self.ok("move", "1", "warten", "--person", "Optiker"), "#1 steht jetzt in Warten auf\n")
        self.assertIn("Person geht nur", self.fails("move", "1", "naechste", "--person", "Optiker"))
        self.assertEqual(self.ok("done", "1"), "Erledigt: #1 Brille abholen\n")
        self.assertIn("erledigt am 2026-12-02", self.ok("list", "--list", "erledigt"))
        self.assertEqual(self.ok("find", "Paket ist abgeholt"), "#3  Paket abholen  [privat]  (Nächste Schritte)\n")
        self.assertEqual(self.ok("find", "Fahrrad"), "Nichts gefunden.\n")
        self.assertIn("Keine Aufgabe #9", self.fails("done", "9"))

    def test_edit_and_show(self):
        self.ok("add", "Brille abholen", "--note", "Optiker")
        self.ok("add", "Paket abholen")
        self.assertEqual(self.ok("edit", "1", "--title", "Brille holen", "--note", "", "--area", "beruflich"),
                         "Geändert #1: Titel „Brille abholen“ → „Brille holen“, Notiz entfernt, "
                         "Bereich privat → beruflich\n")
        self.assertIn("Schon offen: #1", self.fails("edit", "2", "--title", "Brille holen"))
        self.assertIn("Person geht nur", self.fails("edit", "2", "--person", "Anna"))
        self.ok("move", "1", "warten", "--person", "Steuerberater")
        self.assertEqual(self.ok("edit", "1", "--person", "Finanzamt"),
                         "Geändert #1: Warten auf Steuerberater → Finanzamt\n")
        self.ok("done", "1")
        self.assertIn("Nichts geändert", self.fails("edit", "1", "--area", "beruflich"))
        self.assertEqual(self.ok("show", "1"), "\n".join([
            "#1 Brille holen",
            "Liste: Erledigt",
            "Bereich: beruflich",
            "Erledigt am: 2026-12-02 08:30 UTC",
            "Angelegt: 2026-12-02 08:30 UTC (cli)",
            "Verlauf:",
            "  2026-12-02 08:30 UTC: angelegt in Eingang (cli)",
            "  2026-12-02 08:30 UTC: Titel „Brille abholen“ → „Brille holen“ (cli)",
            "  2026-12-02 08:30 UTC: Notiz entfernt (cli)",
            "  2026-12-02 08:30 UTC: Bereich privat → beruflich (cli)",
            "  2026-12-02 08:30 UTC: Eingang → Warten auf (cli)",
            "  2026-12-02 08:30 UTC: wartet auf Steuerberater (cli)",
            "  2026-12-02 08:30 UTC: Warten auf Steuerberater → Finanzamt (cli)",
            "  2026-12-02 08:30 UTC: Warten auf → Erledigt (cli)",
        ]) + "\n")

    def test_rules(self):
        self.assertEqual(self.ok("rules"), "Keine Regeln.\n")
        self.assertEqual(self.ok("rule-add", "Kunde Meier", "beruflich"), "Regel #1: „Kunde Meier“ → beruflich\n")
        self.assertEqual(self.ok("add", "Angebot für Kunde Meier"),
                         "Angelegt #1 in Eingang (beruflich, Regel „Kunde Meier“)\n")
        self.assertEqual(self.ok("rules"), "#1  „Kunde Meier“ → beruflich\n")
        self.assertIn("schon eine Regel", self.fails("rule-add", "kunde meier", "privat"))
        self.assertEqual(self.ok("rule-remove", "1"), "Regel #1 entfernt: „Kunde Meier“ → beruflich\n")
        self.assertIn("Keine Regel #1", self.fails("rule-remove", "1"))
        self.assertEqual(self.ok("show", "1").splitlines()[2], "Bereich: beruflich")  # the task stays as it was

    def test_areas_from_the_config(self):
        conf = Path(self.home) / "merlin-desk"
        conf.mkdir()
        (conf / "config.toml").write_text('[areas]\nnames = ["familie", "verein"]\n')
        self.assertEqual(self.ok("config-check"), "config ok (updates off, areas: familie, verein, port 8773, clients: none)\n")
        self.assertEqual(self.ok("add", "Training"), "Angelegt #1 in Eingang (familie, Standard)\n")
        (conf / "config.toml").write_text('[areas]\nnames = ["familie"]\ndefault = "verein"\n')
        code, _, err = self.run_cli("config-check")
        self.assertEqual(code, 1)
        self.assertIn("config error: [areas] default must be one of the names", err)

    def test_a_locked_database(self):
        self.ok("add", "Brille abholen")
        state = Path(self.home) / "merlin-desk"
        holder = Store.open(state, AreaConfig(), lambda: NOW)
        self.addCleanup(holder.close)
        holder._conn.execute("BEGIN IMMEDIATE")
        self.addCleanup(holder._conn.execute, "ROLLBACK")
        real_open = Store.open
        with mock.patch.object(Store, "open", lambda *a, **kw: real_open(*a, busy_timeout_ms=50)):
            code, out, err = self.run_cli("add", "Paket abholen")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Der Speicher ist gerade belegt. Bitte gleich noch einmal.\n", err)
        self.assertNotIn("Paket", err)


if __name__ == "__main__":
    unittest.main()
