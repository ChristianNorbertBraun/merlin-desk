"""Mail in merlin-desk: the four tools of agent-tool-base behind this service's endpoint, its config and its report.
What the tools do with a mail is tested in agent-tool-base; here: that they are wired in, and only when asked for."""
import contextlib
import hashlib
import io
import tempfile
import unittest
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from agent_tool_base import mailtools
from agent_tool_base.testing import FakeImap

from merlin_desk import __main__ as cli
from merlin_desk import access, bridge, config
from merlin_desk.bridge import ACCESS, Bridge

from test_bridge import BridgeTestCase, rpc

NOW = datetime(2026, 12, 29, 8, 0, 0, tzinfo=timezone.utc)
SECRETS = ("MAILBOX-PASSWORD", "CHECK-TOKEN-0123456789", "imap.example.org", "me@example.org")
CONFIG = ('[mail.privat]\nhost = "imap.example.org"\nuser = "me@example.org"\nclients = ["merlin"]\nfolders = ["INBOX", "Archiv"]\n'
          '[mailcheck]\nurl = "http://127.0.0.1:8768/mcp"\n')


def mid(uid, folder="INBOX"):
    return f"7-{uid}-{hashlib.sha256(folder.encode()).hexdigest()[:4]}"


def raw(subject, body):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = "Anna <anna@example.net>", "me@example.org", subject
    msg["Date"] = "Tue, 29 Dec 2026 09:00:00 +0100"
    msg["Message-ID"] = "<m1@example.net>"
    msg.set_content(body)
    return msg.as_bytes()


class MailBridgeTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        conf = self.dir / "conf"
        conf.mkdir()
        (conf / "mail-privat.password").write_text("MAILBOX-PASSWORD")
        accounts = mailtools.accounts({"privat": {"host": "imap.example.org", "user": "me@example.org", "clients": ["merlin"],
                                                  "folders": ["INBOX", "Archiv"]}}, conf)
        self.fake = FakeImap({"INBOX": {1: raw("Termin", "Passt Dienstag um 14 Uhr?"),
                                        2: raw("Passwort zurücksetzen", "Hier klicken: https://bank.example/r?t=RESET")},
                              "Archiv": {}, "Entwürfe": {}}, password="MAILBOX-PASSWORD", flags={"Entwürfe": "\\Drafts"})
        self.verdict, self.mail_log = "ok", []
        self.mail = mailtools.MailTools(accounts, lambda text: self.verdict, self.dir / "state",
                                        connect=self.fake.connect, log=self.mail_log.append)
        self.bridge = Bridge(self.store, {"merlin": "t" * 40, "digest": "o" * 40}, None, self.dir / "state", out=self.log,
                             clock=lambda: NOW, mail=self.mail)
        self.handler = bridge.make_handler(self.bridge)

    def test_the_tools_are_listed_next_to_the_tasks(self):
        names = [t["name"] for t in self.send(rpc("tools/list"))["result"]["tools"]]
        self.assertEqual(names[-4:], ["mail_liste", "mail_lesen", "mail_verschieben", "mail_entwurf"])
        self.assertIn("aufgaben_liste", names)
        self.assertEqual(set(names), set(ACCESS) | set(mailtools.CLASSES))
        self.assertFalse([n for n in names if "send" in n or "loesch" in n])

    def test_list_and_read(self):
        text = self.ok("mail_liste", konto="privat")
        self.assertIn(f"- id {mid(1)} | ungelesen | 2026-12-29 08:00 UTC | Anna <anna@example.net> | Termin", text)
        text = self.ok("mail_lesen", konto="privat", id=mid(1))
        self.assertIn("Passt Dienstag um 14 Uhr?", text)
        self.assertIn("=== Text der Mail ", text)

    def test_a_reset_mail_and_a_suspicious_mail_stay_out(self):
        text = self.ok("mail_lesen", konto="privat", id=mid(2))
        self.assertIn("Inhalt zurückgehalten", text)
        self.assertNotIn("RESET", text)
        self.verdict = "suspicious"
        text = self.ok("mail_lesen", konto="privat", id=mid(1))
        self.assertIn(mailtools.HELD["suspicious"], text)
        self.assertNotIn("Dienstag", text)

    def test_a_client_no_mailbox_names_has_no_mail_tools(self):
        listed = self.send_as("o" * 40, rpc("tools/list"))["result"]["tools"]
        self.assertFalse([t["name"] for t in listed if t["name"].startswith("mail")])
        self.assertIn("aufgaben_liste", [t["name"] for t in listed])
        for name in mailtools.CLASSES:
            answer = self.send_as("o" * 40, rpc("tools/call", {"name": name, "arguments": {"konto": "privat"}}))
            self.assertEqual(answer["error"], {"code": -32602, "message": "Unbekanntes Werkzeug."})
        self.assertEqual(self.fake.commands, [])
        self.assertFalse([t for t in self.bridge.access("digest") if t["group"] == "mail"])
        self.assertEqual(len([t for t in self.bridge.access("merlin") if t["group"] == "mail"]), 4)

    def send_as(self, token, message):
        r = self.http(message, token=token)
        self.assertEqual(r.status, 200, r.body)
        return r.json()

    def test_move_and_draft(self):
        self.assertIn("nach Archiv", self.ok("mail_verschieben", konto="privat", id=mid(1), ziel="Archiv"))
        self.assertIn("NICHT gesendet", self.ok("mail_entwurf", konto="privat", an=["anna@example.net"], betreff="Re: Termin",
                                                text="Dienstag passt."))
        self.assertEqual(len(self.fake.appended), 1)

    def test_bad_arguments_are_refused_in_german(self):
        for args in ({}, {"konto": "fremd"}, {"konto": "privat", "ordner": "Papierkorb"}, {"konto": "privat", "extra": 1}):
            text, error = self.call("mail_liste", **args)
            self.assertTrue(error, args)
        text, error = self.call("mail_verschieben", konto="privat", id=mid(1), ziel="Papierkorb")
        self.assertTrue(error)
        self.assertEqual(sorted(self.fake.folders["INBOX"]), [1, 2])

    def test_the_log_has_no_mail_text_and_no_address(self):
        self.ok("mail_liste", konto="privat")
        self.ok("mail_lesen", konto="privat", id=mid(1))
        logged = self.log.getvalue() + "\n".join(self.mail_log)
        self.assertIn("tools/call:mail_lesen", logged)
        for gone in ("Termin", "Dienstag", "anna", "example", "MAILBOX-PASSWORD"):
            self.assertNotIn(gone, logged)

    def test_the_access_report_shows_the_mail_tools_and_names_no_secret(self):
        tools = {t["name"]: (t["group"], t["class"]) for t in self.bridge.access("merlin")}
        self.assertEqual(tools["mail_lesen"], ("mail", "foreign-read"))
        self.assertEqual(tools["mail_entwurf"], ("mail", "internal-write"))
        paths = config.Paths(self.dir / "conf", self.dir / "state")
        found = {c.name: c.kind for c in access.credentials(paths, self.mail.accounts)}
        self.assertEqual(found, {"google": "oauth", "dashboard": "path-token", "mail-privat": "password", "mailcheck": "bearer"})
        report = access.report("merlin-desk", "9.9.9", self.bridge, {}, access.credentials(paths, self.mail.accounts), NOW)
        for secret in SECRETS:
            self.assertNotIn(secret, str(report))


class WithoutMailTests(BridgeTestCase):
    def test_there_are_no_mail_tools_and_no_mail_credentials(self):
        names = [t["name"] for t in self.send(rpc("tools/list"))["result"]["tools"]]
        self.assertFalse([n for n in names if n.startswith("mail")])
        self.assertEqual(self.send(rpc("tools/call", {"name": "mail_liste", "arguments": {}}))["error"]["code"], -32602)
        paths = config.Paths(self.dir / "conf", self.dir / "state")
        self.assertEqual([c.name for c in access.credentials(paths)], ["google", "dashboard"])


class ConfigTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = Path(d.name)
        self.conf = self.home / "merlin-desk"
        self.conf.mkdir()

    def load(self, text):
        (self.conf / "config.toml").write_text(text)
        return config.load_mail(self.conf / "config.toml", self.conf)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(self.home), "XDG_STATE_HOME": str(self.home)}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_without_the_section_mail_is_off(self):
        self.assertIsNone(self.load(""))
        self.assertIsNone(self.load('[mailcheck]\nurl = "http://127.0.0.1:8768/mcp"\n'))
        self.assertIsNone(cli.make_mail(config.Paths(self.conf, self.home)))

    def test_mailboxes_and_the_check(self):
        accounts, check = self.load(CONFIG)
        self.assertEqual(accounts["privat"].folders, ("INBOX", "Archiv"))
        self.assertEqual(accounts["privat"].password_file, self.conf / "mail-privat.password")
        self.assertEqual(check.token_file, self.conf / "mailcheck.token")
        self.assertIsInstance(cli.make_mail(config.Paths(self.conf, self.home)), mailtools.MailTools)

    def test_no_mail_without_a_check_and_other_errors(self):
        for text, expected in ((CONFIG.split("[mailcheck]")[0], "needs \\[mailcheck\\]"),
                               (CONFIG.replace("imap.example.org", "imap.example.org/x"), "host must be"),
                               (CONFIG.replace('"INBOX", "Archiv"', '"INBOX", "Papierkorb"'), "trash folder"),
                               (CONFIG.replace("127.0.0.1", "gregory.example.org"), "on this machine"),
                               (CONFIG + 'token = "x"\n', "unknown key")):
            with self.subTest(expected=expected), self.assertRaisesRegex(config.ConfigError, expected):
                self.load(text)

    def test_config_check_says_what_is_missing_and_shows_no_address(self):
        (self.conf / "config.toml").write_text(CONFIG)
        code, out, err = self.run_cli("config-check")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("mail on, mailboxes: privat; no password yet for: privat; no token for the check yet (mailcheck.token)\n", out)
        (self.conf / "mail-privat.password").write_text("MAILBOX-PASSWORD")
        (self.conf / "mailcheck.token").write_text("CHECK-TOKEN-0123456789")
        code, out, err = self.run_cli("config-check")
        self.assertIn("mail on, mailboxes: privat\n", out)
        for secret in SECRETS:
            self.assertNotIn(secret, out + err)
        (self.conf / "config.toml").write_text(CONFIG.split("[mailcheck]")[0])
        code, out, err = self.run_cli("config-check")
        self.assertEqual(code, 1)
        self.assertIn("config error: [mail] needs [mailcheck]", err)


if __name__ == "__main__":
    unittest.main()
