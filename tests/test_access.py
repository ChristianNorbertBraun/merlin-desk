"""The access report of this service, the reader for the reports of all services, and the settings page."""
import contextlib
import copy
import io
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_tool_base import mailtools

from merlin_desk import __main__ as cli
from merlin_desk import access, accessmap, config
from merlin_desk.bridge import ACCESS, Bridge
from merlin_desk.config import AreaConfig
from merlin_desk.store import Store

from test_dashboard import LOGIN, TOKEN, DashboardTestCase

NOW = datetime(2026, 12, 14, 8, 0, 0, tzinfo=timezone.utc)
CLIENT_TOKEN = "CLIENTSECRET" * 4
SECRETS = (CLIENT_TOKEN, "REFRESH-SECRET", "CLIENT-JSON-SECRET", "PATHSECRET" * 4, "kalender-id@group.calendar.google.com",
           "owner@example.com")


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = Path(d.name)
        self.paths = config.Paths(root / "conf", root / "state")
        self.out = root / "out"
        for directory in (self.paths.conf, self.out):
            directory.mkdir()
        self.store = Store.open(self.paths.state, AreaConfig(), lambda: NOW)
        self.addCleanup(self.store.close)
        self.bridge = Bridge(self.store, {"merlin": CLIENT_TOKEN, "digest": CLIENT_TOKEN}, None, self.paths.state,
                             out=io.StringIO(), clock=lambda: NOW)

    def put(self, name: str, text: str) -> Path:
        path = self.paths.conf / name
        path.write_text(text + "\n")
        return path

    def set_up_everything(self):
        for client in ("merlin", "digest"):
            self.put(f"token-{client}", CLIENT_TOKEN)
        self.put("google-token", json.dumps({"refresh_token": "REFRESH-SECRET"}))
        self.put("google-client.json", "CLIENT-JSON-SECRET")
        self.put("dashboard-token", "PATHSECRET" * 4)
        self.put("config.toml", '[dashboard]\nlogin = "owner@example.com"\n'
                                '[calendar]\nread = { "kalender-id@group.calendar.google.com" = "privat" }\n')

    def report(self, extra=None) -> dict:
        return access.report("merlin-desk", "9.9.9", self.bridge, self.paths.token_files(),
                             access.credentials(self.paths), NOW, extra)


class ReportTests(Base):
    def test_every_tool_has_a_group_and_a_class(self):
        self.assertEqual(set(ACCESS), set(self.bridge.tools))
        self.assertFalse(set(ACCESS) & set(mailtools.CLASSES))  # the mail tools bring their own classes
        for name, (group, cls) in ACCESS.items():
            with self.subTest(name=name):
                self.assertIn(group, ("aufgaben", "termine", "bereiche", "desk"))
                self.assertIn(cls, access.CLASSES)

    def test_every_client_gets_every_tool_with_its_class(self):
        self.set_up_everything()
        report = self.report()
        self.assertEqual((report["schema"], report["service"], report["version"], report["written"]),
                         (1, "merlin-desk", "9.9.9", "2026-12-14T08:00:00Z"))
        self.assertEqual([c["name"] for c in report["clients"]], ["digest", "merlin"])
        for client in report["clients"]:
            tools = {t["name"]: (t["group"], t["class"]) for t in client["tools"]}
            self.assertEqual(len(tools), 14)
            self.assertEqual(tools["termine"], ("termine", "foreign-read"))
            self.assertEqual(tools["aufgabe_verschieben"], ("aufgaben", "internal-write"))
            self.assertEqual(tools["bereich_regeln"], ("bereiche", "own-read"))
            self.assertNotIn("outward-write", {cls for _, cls in tools.values()})  # nothing here writes outward
            self.assertNotIn("extra", client)

    def test_credentials_are_named_but_never_shown(self):
        self.set_up_everything()
        day = datetime(2026, 12, 5, 12, tzinfo=timezone.utc).timestamp()
        for name in ("google-token", "google-client.json"):
            os.utime(self.paths.conf / name, (0, day))
        report = self.report()
        by_name = {c["name"]: c for c in report["credentials"]}
        self.assertEqual(by_name["google"], {"name": "google", "kind": "oauth", "present": True, "changed": "2026-12-05",
                                             "scopes": ["calendar.app.created", "calendar.events.readonly"]})
        self.assertEqual((by_name["dashboard"]["kind"], by_name["dashboard"]["present"]), ("path-token", True))
        text = json.dumps(report)
        for marker in SECRETS + (str(self.paths.conf), "token-merlin"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, text)

    def test_a_missing_sign_in_is_reported_as_missing(self):
        self.put("token-merlin", CLIENT_TOKEN)
        self.put("google-token", "x")  # the client file is missing: no sign-in
        by_name = {c["name"]: c for c in self.report()["credentials"]}
        self.assertEqual((by_name["google"]["present"], by_name["google"]["changed"]), (False, None))
        self.assertEqual(by_name["dashboard"]["present"], False)

    def test_extra_facts_are_added_per_client_when_there_are_any(self):
        self.set_up_everything()
        report = self.report(extra=lambda name: {"limit": 3} if name == "merlin" else {})
        by_name = {c["name"]: c for c in report["clients"]}
        self.assertEqual(by_name["merlin"]["extra"], {"limit": 3})
        self.assertNotIn("extra", by_name["digest"])

    def test_a_token_file_with_an_odd_name_is_not_a_client(self):
        self.put("token-merlin", CLIENT_TOKEN)
        self.put("token-Not_A_Client", CLIENT_TOKEN)
        self.assertEqual(list(self.paths.token_files()), ["merlin"])


class WriteTests(Base):
    def test_the_file_is_replaced_in_one_step_and_readable_by_everyone(self):
        (self.out / "merlin-desk.json").write_text("old")
        target = access.write({"schema": 1, "note": "Grüße"}, self.out, "merlin-desk")
        self.assertEqual(json.loads(target.read_text()), {"schema": 1, "note": "Grüße"})
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
        self.assertEqual([p.name for p in self.out.iterdir()], ["merlin-desk.json"])

    def test_a_failure_leaves_no_temporary_file(self):
        with self.assertRaises(TypeError):
            access.write({"bad": object()}, self.out, "merlin-desk")
        self.assertEqual(list(self.out.iterdir()), [])


class ConfigTests(Base):
    def load(self, text: str):
        self.paths.config.write_text(text)
        return config.load_access(self.paths.config)

    def test_the_section_is_optional_and_checked(self):
        self.assertIsNone(self.load(""))
        self.assertEqual(self.load('[access]\ndir = "/srv/agent-access"'),
                         config.AccessConfig(Path("/srv/agent-access"), (), "merlin-desk"))
        cfg = self.load('[access]\ndir = "/x"\nservices = { bachman = "bachman", "merlin-desk" = "merlin-desk", jared = "jared" }')
        self.assertEqual(cfg.services, (("bachman", "bachman"), ("merlin-desk", "merlin-desk"), ("jared", "jared")))
        for bad in ('access = 1', '[access]', '[access]\ndir = "relative"', '[access]\ndir = 3',
                    '[access]\ndir = "/x"\nservices = ["bachman"]', '[access]\ndir = "/x"\nservices = { "../etc" = "root" }',
                    '[access]\ndir = "/x"\nservices = { bachman = 7 }', '[access]\ndir = "/x"\nservices = { bachman = "Bad User" }'):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(bad)


class PublishTests(Base):
    def publish(self, text: str) -> str:
        self.set_up_everything()
        self.paths.config.write_text(text)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cli.publish_access(self.paths, self.bridge, config.load_access(self.paths.config))
        return err.getvalue()

    def test_the_report_is_written_when_the_section_is_there(self):
        self.assertEqual(self.publish(f'[access]\ndir = "{self.out}"'), "")
        report = json.loads((self.out / "merlin-desk.json").read_text())
        self.assertEqual((report["service"], [c["name"] for c in report["clients"]]), ("merlin-desk", ["digest", "merlin"]))

    def test_nothing_is_written_without_the_section(self):
        self.assertEqual(self.publish(""), "")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_directory_that_cannot_be_written_is_said_and_does_not_stop_the_service(self):
        message = self.publish(f'[access]\ndir = "{self.out}/missing"')
        self.assertEqual(message, "access report not written: FileNotFoundError\n")

    def test_no_failure_while_building_the_report_stops_the_service(self):
        self.bridge.access = lambda client: {}["a tool without a class"]
        self.assertEqual(self.publish(f'[access]\ndir = "{self.out}"'), "access report not written: KeyError\n")
        self.assertEqual(list(self.out.iterdir()), [])


class CommandLineTests(Base):
    def run_cli(self, *argv: str) -> str:
        out = io.StringIO()
        env = {"XDG_CONFIG_HOME": str(self.paths.conf.parent / "xdg"), "XDG_STATE_HOME": str(self.paths.conf.parent / "xdg")}
        with mock.patch.dict("os.environ", env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(list(argv)), 0)
        return out.getvalue()

    def conf(self) -> Path:
        directory = self.paths.conf.parent / "xdg" / "merlin-desk"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def test_access_prints_the_report(self):
        (self.conf() / "token-merlin").write_text(CLIENT_TOKEN + "\n")
        report = json.loads(self.run_cli("access"))
        self.assertEqual((report["service"], [c["name"] for c in report["clients"]]), ("merlin-desk", ["merlin"]))
        self.assertEqual(len(report["clients"][0]["tools"]), 14)
        self.assertNotIn(CLIENT_TOKEN, json.dumps(report))

    def test_config_check_names_the_services_but_not_the_directory(self):
        (self.conf() / "config.toml").write_text('[access]\ndir = "/srv/agent-access"\nservices = { bachman = "bachman", jared = "jared" }\n')
        lines = self.run_cli("config-check").splitlines()
        self.assertEqual(lines[-1], "access report on, settings page shows: bachman, jared")
        (self.conf() / "config.toml").write_text("")
        self.assertNotIn("access", self.run_cli("config-check"))


ME, OTHER = "me", "other"


def uid_of(user: str):
    return {ME: os.getuid(), OTHER: os.getuid() + 1}.get(user)


class ReaderTests(Base):
    def good(self) -> dict:
        self.set_up_everything()
        report = self.report(extra=lambda name: {"skills": 3, "mode": "full"} if name == "merlin" else {})
        report["credentials"].append({"name": "trello", "kind": "api-key", "present": False, "changed": None, "scopes": []})
        return report

    def read(self, data=None, user=ME, text=None) -> accessmap.Service:
        if data is not None or text is not None:
            (self.out / "desk.json").write_text(text if text is not None else json.dumps(data))
        return accessmap.read(self.out, "desk", user, uid_of)

    def test_what_the_service_writes_is_what_the_reader_shows(self):
        target = access.write(self.good(), self.out, "desk")
        self.assertEqual(target.name, "desk.json")
        service = self.read()
        self.assertIsNone(service.problem)
        self.assertEqual((service.name, service.version, service.written), ("desk", "9.9.9", "2026-12-14T08:00:00Z"))
        self.assertEqual([c.name for c in service.clients], ["digest", "merlin"])
        merlin = service.clients[1]
        self.assertEqual(len(merlin.tools), 14)
        self.assertIn(accessmap.Tool("termine", "termine", "foreign-read"), merlin.tools)
        self.assertEqual(merlin.extra, (("mode", "full"), ("skills", "3")))
        self.assertRegex(merlin.token_changed, r"^\d{4}-\d\d-\d\d$")
        google, dashboard, trello = service.credentials
        self.assertEqual((google.kind, google.present, google.scopes),
                         ("oauth", True, ("calendar.app.created", "calendar.events.readonly")))
        self.assertEqual((trello.present, trello.changed), (False, None))

    def test_a_missing_report_or_an_unknown_user_is_said(self):
        self.assertEqual(self.read().problem, accessmap.MISSING)
        self.assertEqual(accessmap.read(self.out / "nowhere", "desk", ME, uid_of).problem, accessmap.MISSING)
        self.assertEqual(self.read(self.good(), user="nobody-here").problem, accessmap.UNKNOWN_USER)

    def test_a_report_of_another_owner_is_not_shown(self):
        service = self.read(self.good(), user=OTHER)
        self.assertEqual((service.problem, service.clients, service.credentials), (accessmap.WRONG_OWNER, (), ()))

    def test_a_link_is_not_followed(self):
        real = self.out / "real.json"
        real.write_text(json.dumps(self.good()))
        (self.out / "desk.json").symlink_to(real)
        self.assertEqual(self.read().problem, accessmap.WRONG_OWNER)
        (self.out / "desk.json").unlink()
        os.link(real, self.out / "desk.json")  # a second name for a file the expected user owns
        self.assertEqual(self.read().problem, accessmap.WRONG_OWNER)
        real.unlink()
        self.assertIsNone(self.read().problem)  # one name again: the same file is now accepted

    def test_only_a_regular_file_is_read_and_nothing_blocks(self):
        (self.out / "desk.json").mkdir()
        self.assertEqual(self.read().problem, accessmap.WRONG_OWNER)
        (self.out / "desk.json").rmdir()
        os.mkfifo(self.out / "desk.json")  # opening a pipe without a writer would block without O_NONBLOCK
        self.assertEqual(self.read().problem, accessmap.WRONG_OWNER)

    def test_a_file_that_cannot_be_opened_is_unreadable(self):
        (self.out / "desk.json").write_text(json.dumps(self.good()))
        with mock.patch("os.open", side_effect=PermissionError):
            self.assertEqual(self.read().problem, accessmap.UNREADABLE)

    def test_the_size_limit_counts_what_is_read_not_what_the_file_said(self):
        report = self.good()
        exact = json.dumps(report)
        exact += " " * (accessmap.MAX_BYTES - len(exact.encode()))
        self.assertIsNone(self.read(text=exact).problem)
        self.assertEqual(self.read(text=exact + " ").problem, accessmap.UNREADABLE)
        real = os.fstat

        def small(fd):  # the file grew after its size was looked at
            return os.stat_result(tuple(0 if i == stat.ST_SIZE else v for i, v in enumerate(real(fd))))

        with mock.patch("os.fstat", small):
            self.assertEqual(self.read(text=exact + " ").problem, accessmap.UNREADABLE)

    def test_the_real_owner_lookup(self):
        import pwd

        me = pwd.getpwuid(os.getuid()).pw_name
        access.write(self.good(), self.out, "desk")
        self.assertIsNone(accessmap.read(self.out, "desk", me).problem)
        self.assertEqual(accessmap.read(self.out, "desk", "no-such-user-here").problem, accessmap.UNKNOWN_USER)

    def test_an_unknown_format_is_said(self):
        report = self.good()
        report["schema"] = 2
        self.assertEqual(self.read(report).problem, accessmap.UNKNOWN_SCHEMA)

    def test_anything_unexpected_makes_the_whole_report_unreadable(self):
        good = self.good()

        def changed(path, value):
            data = copy.deepcopy(good)
            node = data
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            return data

        tool = ("clients", 1, "tools", 0)
        cases = {
            "not json": "{",
            "not an object": "[]",
            "too big": json.dumps(dict(good, pad="x" * accessmap.MAX_BYTES)),
            "not utf-8 text": None,
            "schema is no number": changed(("schema",), True),
            "schema is a float": changed(("schema",), 1.0),
            "service": changed(("service",), "<b>"),
            "version": changed(("version",), "<b>1</b>"),
            "written": changed(("written",), "yesterday"),
            "written is no real time": changed(("written",), "9999-99-99T99:99:99Z"),
            "written in other digits": changed(("written",), "٢٠٢٦-12-14T08:00:00Z"),
            "token day is no real day": changed(("clients", 0, "token_changed"), "2026-02-31"),
            "clients is no list": changed(("clients",), {}),
            "client name": changed(("clients", 0, "name"), "<script>alert(1)</script>"),
            "client name with a space": changed(("clients", 0, "name"), "mer lin"),
            "token day": changed(("clients", 0, "token_changed"), "12.10.2026"),
            "tool name": changed(tool + ("name",), 'x" onmouseover="y'),
            "tool group": changed(tool + ("group",), 7),
            "tool class": changed(tool + ("class",), "root"),
            "tool is no object": changed(tool, "aufgaben_liste"),
            "too many tools": changed(("clients", 1, "tools"), [good["clients"][1]["tools"][0]] * (accessmap.MAX_TOOLS + 1)),
            "too many clients": changed(("clients",), [good["clients"][0]] * (accessmap.MAX_CLIENTS + 1)),
            "extra key": changed(("clients", 1, "extra"), {"Bad Key": 1}),
            "extra value": changed(("clients", 1, "extra"), {"n": [1]}),
            "extra bool": changed(("clients", 1, "extra"), {"n": True}),
            "extra text": changed(("clients", 1, "extra"), {"n": "<i>"}),
            "too many extras": changed(("clients", 1, "extra"), {f"k{i}": i for i in range(accessmap.MAX_EXTRA + 1)}),
            "credential present": changed(("credentials", 0, "present"), "yes"),
            "credential kind": changed(("credentials", 0, "kind"), "<oauth>"),
            "credential day": changed(("credentials", 0, "changed"), 20261205),
            "credential scopes": changed(("credentials", 0, "scopes"), ["ok", "not ok"]),
            "credentials missing": {k: v for k, v in good.items() if k != "credentials"},
        }
        for label, data in cases.items():
            with self.subTest(case=label):
                if data is None:
                    (self.out / "desk.json").write_bytes(b"\xff\xfe{}")
                    service = self.read()
                else:
                    service = self.read(text=data) if isinstance(data, str) else self.read(data)
                self.assertEqual((service.problem, service.clients, service.credentials), (accessmap.UNREADABLE, (), ()))

    def test_load_keeps_the_order_of_the_config(self):
        access.write(self.good(), self.out, "desk")
        services = accessmap.load(self.out, (("gone", ME), ("desk", ME), ("desk", OTHER)), uid_of)
        self.assertEqual([(s.name, s.problem) for s in services],
                         [("gone", accessmap.MISSING), ("desk", None), ("desk", accessmap.WRONG_OWNER)])


T = accessmap.Tool
BACHMAN = accessmap.Service(
    "bachman", "0.13.0", "2026-12-14T08:00:00Z",
    (accessmap.Client("merlin", "2026-10-11", (T("podcast_list_episodes", "podcast", "own-read"),
                                               T("trello_move_card", "trello", "internal-write"),
                                               T("discord_get_channel", "discord", "foreign-read"),
                                               T("discord_create_thread", "discord", "outward-write"))),),
    (accessmap.Credential("google", "oauth", True, "2026-10-12", ("documents", "youtube.force-ssl")),
     accessmap.Credential("spotify", "cookie", False, None, ())))
GREGORY = accessmap.Service(
    "gregory", "0.3.0", "2026-12-13T19:05:00Z",
    (accessmap.Client("bachman", None, (T("gregory_ask", "gregory", "foreign-read"),), (("asks_per_day", "30"), ("skills", "2"))),
     accessmap.Client("merlin", "2026-10-12", (T("gregory_ask", "gregory", "foreign-read"),))),
    (accessmap.Credential("claude", "new-kind", True, "2026-10-12", ()),))
JARED = accessmap.Service("jared", problem=accessmap.WRONG_OWNER)


class SettingsPageTests(DashboardTestCase):
    def reports(self, *services):
        self.calls = 0

        def read():
            self.calls += 1
            return list(services)

        self.make(access=read)

    def text_of(self, page, index: int) -> str:
        return " ".join(page.nodes[index]["text"].split())

    def test_the_desk_links_to_the_settings_only_when_they_are_set_up(self):
        link = f"/{TOKEN}/einstellungen"
        hrefs = [dict(attrs).get("href") for tag, attrs in self.page().elements if tag == "a"]
        self.assertNotIn(link, hrefs)
        self.reports()
        page = self.page()
        dock, = page.find("div", "dock")
        more, = page.find("p", "more", inside=dock)
        anchors = [i for i in page.find("a", inside=more)]
        self.assertEqual([(page.nodes[i]["attrs"]["href"], self.text_of(page, i)) for i in anchors], [(link, "Einstellungen")])

    def test_without_the_section_the_page_says_so(self):
        page = self.page("einstellungen")
        self.assertIn("Die Zugriffskarte ist nicht eingerichtet.", " ".join(page.data))
        self.assertEqual(page.find("section", "who"), [])

    def test_the_page_shows_who_may_do_what_and_which_credentials_stand_behind_it(self):
        self.reports(BACHMAN, GREGORY, JARED)
        page = self.page("einstellungen")
        who = page.find("section", "who")
        self.assertEqual([self.text_of(page, page.find("h3", inside=i)[0]) for i in who], ["bachman", "merlin"])
        merlin = who[1]
        summaries = [self.text_of(page, i) for i in page.find("summary", inside=merlin)]
        self.assertEqual(summaries, ["bachman 4 Tools, 1 nach außen", "gregory 1 Tool"])
        first, = [i for i in page.find("details", inside=merlin)][:1]
        rows = [self.text_of(page, i) for i in page.find("li", inside=first)]
        self.assertEqual(rows, ["discord_create_thread schreibt nach außen", "discord_get_channel liest Fremdtext",
                                "trello_move_card ändert intern", "podcast_list_episodes liest Eigenes"])
        hints = [self.text_of(page, i) for i in page.find("p", "hint", inside=first)]
        self.assertEqual(hints, ["Token geändert am 11.10.2026"])
        bachman_at_gregory, = page.find("details", inside=who[0])
        self.assertEqual([self.text_of(page, i) for i in page.find("p", "hint", inside=bachman_at_gregory)],
                         ["asks_per_day: 30 · skills: 2"])
        services = page.find("section", "svc")
        self.assertEqual([self.text_of(page, page.find("h3", inside=i)[0]) for i in services],
                         ["bachman Version 0.13.0 · Stand 14.12.2026, 08:00 UTC",
                          "gregory Version 0.3.0 · Stand 13.12.2026, 19:05 UTC", "jared"])
        creds = [self.text_of(page, i) for i in page.find("li", inside=services[0])]
        self.assertEqual(creds, ["google OAuth-Anmeldung · vorhanden, geändert am 12.10.2026 documents, youtube.force-ssl",
                                 "spotify Sitzungs-Cookies · fehlt"])
        self.assertEqual([self.text_of(page, i) for i in page.find("li", inside=services[1])],
                         ["claude new-kind · vorhanden, geändert am 12.10.2026"])   # an unknown kind is shown as it is
        self.reports(accessmap.Service("x", "1", "2026-12-14T08:00:00Z", (), (
            accessmap.Credential("held", "oauth", True, None, ()), accessmap.Credential("gone", "oauth", False, "2026-01-01", ()))))
        other = self.page("einstellungen")
        self.assertEqual([self.text_of(other, i) for i in other.find("li", inside=other.find("section", "svc")[0])],
                         ["held OAuth-Anmeldung · vorhanden", "gone OAuth-Anmeldung · fehlt"])
        problem, = page.find("p", "error", inside=services[2])
        self.assertEqual(self.text_of(page, problem), accessmap.WRONG_OWNER)
        back = [dict(attrs).get("href") for tag, attrs in page.elements if tag == "a"]
        self.assertEqual(back, [f"/{TOKEN}/"])
        self.assertEqual(page.forms, [])  # a view only: nothing here changes anything

    def test_the_page_is_built_from_the_files_the_services_wrote(self):
        import pwd

        me = pwd.getpwuid(os.getuid()).pw_name
        with tempfile.TemporaryDirectory() as d:
            access.write({"schema": 1, "service": "bachman", "version": "0.13.0", "written": "2026-12-14T08:00:00Z",
                          "clients": [{"name": "merlin", "token_changed": None,
                                       "tools": [{"name": "discord_create_thread", "group": "discord", "class": "outward-write"}]}],
                          "credentials": []}, Path(d), "bachman")
            self.make(access=lambda: accessmap.load(Path(d), (("bachman", me), ("jared", me))))
            page = self.page("einstellungen")
        self.assertEqual([self.text_of(page, i) for i in page.find("summary")], ["bachman 1 Tool, 1 nach außen"])
        self.assertEqual([self.text_of(page, i) for i in page.find("p", "error")], [accessmap.MISSING])

    def test_a_reader_that_fails_gives_an_error_without_details(self):
        def broken():
            raise RuntimeError("/secret/path")

        self.make(access=broken)
        with contextlib.redirect_stderr(io.StringIO()):
            r = self.get("einstellungen")
        self.assertEqual(r.status, 500)
        self.assertNotIn(b"secret", r.body)
        self.assertNotIn("secret", self.log.getvalue())

    def test_the_link_makes_room_for_a_note(self):
        self.reports()
        r = self.post("neu", {"titel": "Brot kaufen", "bereich": "auto"})
        page = self.follow(r)
        dock, = page.find("div", "dock")
        self.assertEqual(len(page.find("div", "flash", inside=dock)), 1)
        self.assertEqual(page.find("p", "more", inside=dock), [])  # the dock never holds both: it must not grow

    def test_the_reports_are_read_again_for_every_request(self):
        self.reports(BACHMAN)
        self.page("einstellungen")
        self.page("einstellungen")
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.log.getvalue(), "dashboard page=einstellungen status=200\n" * 2)

    def test_text_from_a_report_can_never_become_markup(self):
        evil = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'
        service = accessmap.Service(evil, evil, "2026-12-14T08:00:00Z",
                                    (accessmap.Client(evil, None, (T(evil, evil, "outward-write"),), ((evil, evil),)),),
                                    (accessmap.Credential(evil, evil, True, "2026-12-14", (evil,)),))
        self.reports(service, accessmap.Service(evil, problem=evil))
        r = self.get("einstellungen")
        self.assertEqual(r.status, 200)
        text = r.body.decode()
        self.assertNoScript(text)
        self.assertNotIn("<img", text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)

    def test_the_page_is_behind_the_same_door_as_the_desk(self):
        self.reports(BACHMAN)
        self.assertEqual(self.http("GET", "/wrong-token/einstellungen").status, 404)
        self.assertNotEqual(self.post("einstellungen", {}).status, 200)
        self.assertEqual(self.get("einstellungen/mehr").status, 404)
        calls = self.calls
        self.make(login=LOGIN, access=lambda: [BACHMAN])
        self.assertEqual(self.get("einstellungen").status, 403)
        self.assertEqual(self.get("einstellungen", **{"Tailscale-User-Login": LOGIN}).status, 200)
        self.assertEqual(self.calls, calls)  # a refused request reads nothing


if __name__ == "__main__":
    unittest.main()
