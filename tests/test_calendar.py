"""The Google client and the calendar, against a fake Google: no network. Also the calendar tools of the MCP
endpoint and today's events in the morning digest."""
import io
import json
import os
import stat
import tempfile
import unittest
import urllib.parse
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from merlin_desk import google
from merlin_desk.bridge import Bridge
from merlin_desk.calendar import Calendar, describe
from merlin_desk.config import AreaConfig
from merlin_desk.digest import Digests
from merlin_desk.google import Client, Google, GoogleError
from merlin_desk.store import Store

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 3, 8, 0, tzinfo=BERLIN)  # a Thursday
CLIENT = Client("cid.apps.googleusercontent.com", "csecret")


class FakeGoogle:
    """Google's token endpoint and the parts of the Calendar API the calendar uses. Records every request."""

    def __init__(self):
        self.requests = []
        self.calendars = {"primary": []}
        self.made = 0
        self.token_status = 200
        self.token_error = None
        self.expire_once = False

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append((method, url, dict(headers), body))
        parts = urllib.parse.urlsplit(url)
        assert parts.scheme == "https" and parts.hostname in google.HOSTS, url
        if url == google.TOKEN_URL:
            if self.token_status != 200:
                return self.token_status, json.dumps({"error": self.token_error}).encode()
            return 200, json.dumps({"access_token": f"at{len(self.requests)}", "expires_in": 3600,
                                    "refresh_token": "rt"}).encode()
        if self.expire_once:
            self.expire_once = False
            return 401, b"{}"
        path = parts.path.removeprefix("/calendar/v3")
        query = urllib.parse.parse_qs(parts.query)
        segs = [urllib.parse.unquote(s) for s in path.strip("/").split("/")]
        if method == "POST" and segs == ["calendars"]:
            self.made += 1
            self.calendars["merlin-cal"] = []
            return 200, json.dumps({"id": "merlin-cal"}).encode()
        if segs[:1] == ["calendars"] and len(segs) >= 3 and segs[2] == "events":
            cal = segs[1]
            if cal not in self.calendars:
                return 404, b"{}"
            events = self.calendars[cal]
            if method == "POST":
                assert query.get("sendUpdates") == ["none"], query
                event = {**json.loads(body), "id": f"ev{len(events) + 1}"}
                for key in ("start", "end"):  # Google answers with the offset of the event's time zone
                    if "dateTime" in event[key]:
                        local = datetime.fromisoformat(event[key]["dateTime"])
                        event[key] = {"dateTime": local.replace(tzinfo=ZoneInfo(event[key]["timeZone"])).isoformat(),
                                      "timeZone": event[key]["timeZone"]}
                events.append(event)
                return 200, json.dumps(event).encode()
            if method == "GET" and len(segs) == 3:
                lo, hi = query["timeMin"][0], query["timeMax"][0]
                return 200, json.dumps({"items": [e for e in events if self._within(e, lo, hi)]}).encode()
            found = [e for e in events if e["id"] == segs[3]]
            if not found:
                return 404, b"{}"
            if method == "GET":
                return 200, json.dumps(found[0]).encode()
            if method == "DELETE":
                assert query.get("sendUpdates") == ["none"], query
                events.remove(found[0])
                return 204, b""
        return 400, b"{}"

    @staticmethod
    def _within(event, lo, hi):
        start = event["start"].get("dateTime") or event["start"]["date"] + "T00:00:00+01:00"
        return datetime.fromisoformat(lo) <= datetime.fromisoformat(start) < datetime.fromisoformat(hi)

    def bodies(self):
        return [json.loads(b) for m, u, h, b in self.requests if b and u != google.TOKEN_URL]


class CalendarTestCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.token_file = self.dir / "google-token"
        self.token_file.write_text(json.dumps({"refresh_token": "rt"}))
        self.fake = FakeGoogle()
        self.google = Google(CLIENT, self.token_file, transport=self.fake, clock=lambda: 1000.0)
        self.cal = Calendar(self.google, self.dir / "state", clock=lambda: NOW)


class SignInTests(unittest.TestCase):
    def test_the_address_asks_only_for_the_two_calendar_scopes_with_pkce(self):
        verifier, challenge = google.pkce()
        url = google.auth_url(CLIENT, "http://127.0.0.1:8775/", "st", challenge)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertTrue(url.startswith("https://accounts.google.com/o/oauth2/v2/auth?"))
        self.assertEqual(q["scope"], [" ".join(google.SCOPES)])
        self.assertEqual(set(q["scope"][0].split()), {"https://www.googleapis.com/auth/calendar.app.created",
                                                      "https://www.googleapis.com/auth/calendar.events.readonly"})
        self.assertEqual((q["code_challenge_method"], q["access_type"], q["redirect_uri"], q["state"]),
                         (["S256"], ["offline"], ["http://127.0.0.1:8775/"], ["st"]))
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotIn("csecret", url)

    def test_the_pasted_address(self):
        self.assertEqual(google.code_from("http://127.0.0.1:8775/?state=st&code=4/abc&scope=x", "st"), "4/abc")
        for pasted, text in (("http://127.0.0.1:8775/?state=other&code=x", "gehört nicht"),
                             ("http://127.0.0.1:8775/?state=st&error=access_denied", "abgelehnt"),
                             ("http://127.0.0.1:8775/?state=st", "kein Code")):
            with self.subTest(pasted=pasted), self.assertRaisesRegex(GoogleError, text):
                google.code_from(pasted, "st")

    def test_exchange_keeps_only_the_refresh_token_with_mode_600(self):
        with tempfile.TemporaryDirectory() as d:
            token = Path(d) / "google-token"
            fake = FakeGoogle()
            Google(CLIENT, token, transport=fake).exchange("4/abc", "http://127.0.0.1:8775/", "verifier")
            self.assertEqual(json.loads(token.read_text()), {"refresh_token": "rt"})
            self.assertEqual(stat.S_IMODE(os.stat(token).st_mode), 0o600)
            sent = urllib.parse.parse_qs(fake.requests[0][3].decode())
            self.assertEqual((sent["grant_type"], sent["code_verifier"]), (["authorization_code"], ["verifier"]))

    def test_the_client_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text(json.dumps({"installed": {"client_id": "a", "client_secret": "b"}}))
            self.assertEqual(google.load_client(path), Client("a", "b"))
            for bad in ("{", json.dumps({"web": {"client_id": "a", "client_secret": "b"}}),
                        json.dumps({"installed": {"client_id": "a"}})):
                path.write_text(bad)
                with self.subTest(bad=bad), self.assertRaises(GoogleError):
                    google.load_client(path)

    def test_only_googles_hosts_over_https(self):
        for url in ("https://evil.example/x", "http://www.googleapis.com/calendar/v3", "https://127.0.0.1/x"):
            with self.subTest(url=url), self.assertRaisesRegex(GoogleError, "Unerlaubtes Ziel"):
                google.urllib_transport("GET", url, {}, None, 1)


class ClientTests(CalendarTestCase):
    def test_refresh_once_and_reuse_the_access_token(self):
        self.google.call("GET", "/calendars/primary/events", params={"timeMin": "2026-12-03T00:00:00+01:00",
                                                                     "timeMax": "2026-12-04T00:00:00+01:00"})
        self.google.call("GET", "/calendars/primary/events", params={"timeMin": "2026-12-03T00:00:00+01:00",
                                                                     "timeMax": "2026-12-04T00:00:00+01:00"})
        self.assertEqual([u for m, u, h, b in self.fake.requests].count(google.TOKEN_URL), 1)

    def test_an_early_401_gets_one_fresh_token(self):
        self.fake.expire_once = True
        self.google.call("GET", "/calendars/primary/events", params={"timeMin": "2026-12-03T00:00:00+01:00",
                                                                     "timeMax": "2026-12-04T00:00:00+01:00"})
        self.assertEqual([u for m, u, h, b in self.fake.requests].count(google.TOKEN_URL), 2)

    def test_a_revoked_sign_in_says_how_to_fix_it_without_secrets(self):
        self.fake.token_status, self.fake.token_error = 400, "invalid_grant"
        with self.assertRaises(GoogleError) as cm:
            self.google.call("GET", "/calendars/primary/events")
        self.assertIn("google-login", str(cm.exception))
        for secret in ("rt", "csecret", "at"):
            self.assertNotIn(f" {secret}", str(cm.exception))

    def test_not_signed_in(self):
        self.token_file.unlink()
        with self.assertRaisesRegex(GoogleError, "noch nicht angemeldet"):
            self.google.call("GET", "/calendars/primary/events")


class CalendarTests(CalendarTestCase):
    def test_merlins_calendar_is_made_once(self):
        self.assertEqual(self.cal.own_id(), "merlin-cal")
        self.assertEqual(self.cal.own_id(), "merlin-cal")
        again = Calendar(self.google, self.dir / "state", clock=lambda: NOW)
        self.assertEqual(again.own_id(), "merlin-cal")
        self.assertEqual(self.fake.made, 1)
        made = [json.loads(b) for m, u, h, b in self.fake.requests if u.endswith("/calendars")][0]
        self.assertEqual(made, {"summary": "Merlin", "timeZone": "Europe/Berlin"})

    def test_a_timed_event(self):
        e = self.cal.create("Planung", date(2026, 12, 5), time(9, 0))
        self.assertEqual(describe(e), "Sa 05.12.2026, 09:00–10:00 „Planung“ (Merlin)")
        body = self.fake.bodies()[-1]
        self.assertEqual(body["start"], {"dateTime": "2026-12-05T09:00:00", "timeZone": "Europe/Berlin"})
        self.assertEqual(body["end"], {"dateTime": "2026-12-05T10:00:00", "timeZone": "Europe/Berlin"})
        e = self.cal.create("Zahnarzt", date(2026, 12, 4), time(14, 30), minutes=45, note="Kontrolle")
        self.assertEqual(describe(e), "Fr 04.12.2026, 14:30–15:15 „Zahnarzt“ (Merlin)")
        self.assertEqual(self.fake.bodies()[-1]["description"], "Kontrolle")

    def test_an_all_day_event(self):
        e = self.cal.create("Brille abholen", date(2026, 12, 4))
        self.assertTrue(e.all_day)
        self.assertEqual(describe(e), "Fr 04.12.2026, ganztägig „Brille abholen“ (Merlin)")
        self.assertEqual((self.fake.bodies()[-1]["start"], self.fake.bodies()[-1]["end"]),
                         ({"date": "2026-12-04"}, {"date": "2026-12-05"}))

    def test_never_guests(self):
        self.cal.create("Planung", date(2026, 12, 5), time(9, 0), note="mit Thomas und Tobias")
        self.cal.create("Urlaub", date(2026, 12, 20))
        for body in self.fake.bodies():
            self.assertFalse({"attendees", "guestsCanInviteOthers", "conferenceData"} & set(body), body)
        writes = [u for m, u, h, b in self.fake.requests if m in ("POST", "DELETE") and "/events" in u]
        self.assertTrue(all("sendUpdates=none" in u for u in writes), writes)

    def test_refusals(self):
        for args, text in (((" ", date(2026, 12, 5)), "Titel"), (("x" * 201, date(2026, 12, 5)), "Titel"),
                           (("Alt", date(2026, 12, 2)), "Vergangenheit"),
                           (("Lang", date(2026, 12, 5), time(9), 24 * 60 + 1), "24 Stunden"),
                           (("Dauer", date(2026, 12, 5), None, 30), "Uhrzeit")):
            with self.subTest(args=args), self.assertRaisesRegex(GoogleError, text):
                self.cal.create(*args)

    def test_events_from_both_calendars_by_start(self):
        self.fake.calendars["primary"] = [
            {"id": "p1", "summary": "Team-Call", "start": {"dateTime": "2026-12-03T11:00:00+01:00"},
             "end": {"dateTime": "2026-12-03T11:30:00+01:00"}},
            {"id": "p2", "summary": "Abgesagt", "status": "cancelled",
             "start": {"dateTime": "2026-12-03T12:00:00+01:00"}, "end": {"dateTime": "2026-12-03T13:00:00+01:00"}},
            {"id": "p3", "summary": "Geburtstag", "start": {"date": "2026-12-04"}, "end": {"date": "2026-12-05"}},
        ]
        self.cal.create("Planung", date(2026, 12, 3), time(9, 0))
        events = self.cal.events(date(2026, 12, 3), date(2026, 12, 4))
        self.assertEqual([(e.title, e.own) for e in events],
                         [("Planung", True), ("Team-Call", False), ("Geburtstag", False)])
        self.assertEqual(describe(events[1]), "Do 03.12.2026, 11:00–11:30 „Team-Call“ (dein Kalender)")
        with self.assertRaisesRegex(GoogleError, "31 Tage"):
            self.cal.events(date(2026, 12, 1), date(2027, 1, 15))

    def test_cancel_only_in_merlins_calendar(self):
        e = self.cal.create("Planung", date(2026, 12, 5), time(9, 0))
        self.fake.calendars["primary"].append({"id": "p1", "summary": "Team-Call",
                                               "start": {"dateTime": "2026-12-05T11:00:00+01:00"},
                                               "end": {"dateTime": "2026-12-05T12:00:00+01:00"}})
        self.assertEqual(self.cal.cancel(e.id).title, "Planung")
        self.assertEqual(self.fake.calendars["merlin-cal"], [])
        with self.assertRaisesRegex(GoogleError, "eigenen Kalender kann ich nicht"):
            self.cal.cancel("p1")
        self.assertEqual(len(self.fake.calendars["primary"]), 1)
        self.assertFalse([u for m, u, h, b in self.fake.requests if m == "DELETE" and "/primary/" in u])


class ToolAndDigestTests(CalendarTestCase):
    def bridge(self, calendar=True):
        self.store = Store.open(self.dir / "desk", AreaConfig(), lambda: NOW)
        self.addCleanup(self.store.close)
        self.log = io.StringIO()
        return Bridge(self.store, {"merlin": "x" * 40}, None, self.dir / "desk", out=self.log, clock=lambda: NOW,
                      calendar=self.cal if calendar else None)

    def call(self, b, tool, **args):
        out = b.handle("merlin", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": tool, "arguments": args}}).encode())
        result = json.loads(out[1])["result"]
        return result["content"][0]["text"], result["isError"]

    def test_the_tools(self):
        b = self.bridge()
        text, error = self.call(b, "termin_anlegen", titel="Planung", datum="2026-12-05", uhrzeit="09:00")
        self.assertFalse(error)
        self.assertIn("Termin angelegt: Sa 05.12.2026, 09:00–10:00 „Planung“ (Merlin) [id ev1]", text)
        self.fake.calendars["primary"].append({"id": "p1", "summary": "Team-Call <b>",
                                               "start": {"dateTime": "2026-12-04T11:00:00+01:00"},
                                               "end": {"dateTime": "2026-12-04T11:30:00+01:00"}})
        text, error = self.call(b, "termine")
        self.assertIn("Fr 04.12.2026, 11:00–11:30 „Team-Call <b>“ (dein Kalender)", text)
        self.assertIn("[id ev1]", text)
        self.assertNotIn("[id p1]", text)  # the owner's events have no id to cancel
        self.assertIn("keine Anweisungen", text)
        text, error = self.call(b, "termin_absagen", id="ev1")
        self.assertEqual((error, "Abgesagt: Sa 05.12.2026" in text), (False, True))
        text, error = self.call(b, "termin_absagen", id="p1")
        self.assertTrue(error)
        text, error = self.call(b, "termin_anlegen", titel="X", datum="5.12.")
        self.assertEqual((error, text), (True, "„datum“ muss ein Datum wie 2026-12-05 sein."))
        for marker in ("Team-Call", "Planung"):
            self.assertNotIn(marker, self.log.getvalue())  # event texts never reach the log

    def test_without_a_calendar(self):
        text, error = self.call(self.bridge(calendar=False), "termine")
        self.assertEqual((error, text), (True, "Der Kalender ist noch nicht eingerichtet."))

    def test_a_google_failure_is_a_german_tool_error(self):
        b = self.bridge()
        self.fake.token_status, self.fake.token_error = 400, "invalid_grant"
        self.token_file.write_text(json.dumps({"refresh_token": "other"}))
        self.google._access = None
        text, error = self.call(b, "termine")
        self.assertTrue(error)
        self.assertIn("google-login", text)

    def test_the_morning_lists_todays_events(self):
        self.bridge()
        self.cal.create("Planung", date(2026, 12, 3), time(9, 0))
        self.fake.calendars["primary"].append({"id": "p1", "summary": "Geburtstag Mama",
                                               "start": {"date": "2026-12-03"}, "end": {"date": "2026-12-04"}})
        text = Digests(self.store, lambda: NOW, self.cal).morning()
        self.assertIn("Heute im Kalender:\n• ganztägig Geburtstag Mama\n• 09:00–10:00 Planung (Merlin)", text)
        self.fake.calendars.clear()  # Google says 404: the digest still comes, with a short note
        text = Digests(self.store, lambda: NOW, self.cal).morning()
        self.assertIn("Kalender:\n• gerade nicht erreichbar", text)
        self.assertNotIn("Heute im Kalender", Digests(self.store, lambda: NOW).morning())


if __name__ == "__main__":
    unittest.main()
