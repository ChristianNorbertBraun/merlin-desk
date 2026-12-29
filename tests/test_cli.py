"""The task commands of the command line, end to end through cli.main in a temporary home."""
import contextlib
import errno
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from merlin_desk import __main__ as cli, bridge, dashboard
from merlin_desk import accessmap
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
        self.assertEqual(self.ok("config-check"), "config ok (updates off, areas: familie, verein, port 8773, clients: none)\n"
                         "dashboard port 8774, login off, origin from Host\n"
                         "calendar off (run google-login), reads: primary (familie), time zone Europe/Berlin\n"
                         "weather off (no [weather])\nmail off (no [mail])\n")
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


class ServeTests(unittest.TestCase):
    """`serve` with both listen functions mocked: no socket is opened."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = d.name
        self.conf = Path(d.name) / "merlin-desk"
        self.conf.mkdir()
        (self.conf / "token-merlin").write_text("x" * 40)

    def serve(self, desk_error=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": self.home, "XDG_STATE_HOME": self.home}), \
                mock.patch.object(bridge, "listen") as mcp, \
                mock.patch.object(dashboard, "listen", side_effect=desk_error) as desk, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["serve"])
        return code, out.getvalue(), err.getvalue(), mcp, desk

    def test_both_servers(self):
        (self.conf / "config.toml").write_text('[dashboard]\nport = 9100\nlogin = "me@example.com"\n'
                                               'origin = "https://Pi.example.ts.net/"\n')
        code, out, err, mcp, desk = self.serve()
        self.assertEqual((code, err), (0, ""))
        token = (self.conf / "dashboard-token").read_text().strip()
        self.assertEqual(len(token), 43)
        d, port = desk.call_args.args
        self.assertEqual(port, 9100)
        self.assertIsInstance(d, dashboard.Dashboard)
        self.assertEqual((d.token, d.login, d.origin), (token, "me@example.com", "https://pi.example.ts.net"))
        self.assertIs(d.clock, cli.now)
        desk.return_value.serve_forever.assert_called_once_with()
        desk.return_value.shutdown.assert_called_once_with()
        desk.return_value.server_close.assert_called_once_with()
        mcp.return_value.serve_forever.assert_called_once_with()
        self.assertIn("listening on 127.0.0.1:8773 (clients: merlin), dashboard on 127.0.0.1:9100", out)
        self.assertNotIn(token, out + err)
        code, _, _, _, desk = self.serve()
        self.assertEqual(desk.call_args.args[0].token, token)  # the same token on the next start

    def test_serve_writes_the_access_report_and_hands_the_reader_to_the_dashboard(self):
        out_dir = Path(self.home) / "reports"
        out_dir.mkdir()
        (self.conf / "config.toml").write_text(f'[access]\ndir = "{out_dir}"\nservices = {{ merlin-desk = "nobody-here" }}\n')
        code, out, err, mcp, desk = self.serve()
        self.assertEqual((code, err), (0, ""))
        report = json.loads((out_dir / "merlin-desk.json").read_text())
        self.assertEqual((report["service"], [c["name"] for c in report["clients"]]), ("merlin-desk", ["merlin"]))
        services = desk.call_args.args[0].access()
        self.assertEqual([(s.name, s.problem) for s in services], [("merlin-desk", accessmap.UNKNOWN_USER)])

    def test_a_broken_access_section_does_not_stop_the_tasks(self):
        (self.conf / "config.toml").write_text('[access]\ndir = "relative"\n')
        code, out, err, mcp, desk = self.serve()
        self.assertEqual((code, err), (0, "access off: [access] dir must be an absolute path\n"))
        self.assertIsNone(desk.call_args.args[0].access)
        mcp.return_value.serve_forever.assert_called_once_with()

    def test_a_busy_dashboard_port(self):
        code, out, err, mcp, desk = self.serve(OSError(errno.EADDRINUSE, "in use"))
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, "config error: [dashboard] port 8774 cannot be used on 127.0.0.1 (OSError, is it "
                              "busy?)\n")
        mcp.return_value.server_close.assert_called_once_with()
        mcp.return_value.serve_forever.assert_not_called()
        self.assertFalse((self.conf / "running-version").exists())

    def test_config_errors_before_any_bind(self):
        for text, message in (("[dashboard]\nport = 8773\n", "[dashboard] port must differ from [server] port"),
                              ('[dashboard]\norigin = "https://x/a"\n', "[dashboard] origin must be")):
            (self.conf / "config.toml").write_text(text)
            with self.subTest(text=text):
                code, out, err, mcp, desk = self.serve()
                self.assertEqual(code, 1)
                self.assertIn(f"config error: {message}", err)
                mcp.assert_not_called()
                desk.assert_not_called()

    def test_config_check_shows_the_dashboard(self):
        (self.conf / "config.toml").write_text('[dashboard]\nlogin = "me@example.com"\n'
                                               'origin = "https://pi.example.ts.net:8444"\n')
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": self.home, "XDG_STATE_HOME": self.home}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["config-check"]), 0)
        self.assertEqual(out.getvalue().splitlines()[1],
                         "dashboard port 8774, login on, origin https://pi.example.ts.net:8444")
        self.assertFalse((self.conf / "dashboard-token").exists())


if __name__ == "__main__":
    unittest.main()
