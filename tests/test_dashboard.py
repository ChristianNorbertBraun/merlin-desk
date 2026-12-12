"""The dashboard: access, origin, headers, the pages and their forms, notes and undo, manifest, icons, the log and
threads. Every request goes through the real handler class over a fake connection; no socket is opened."""
import contextlib
import io
import json
import re
import struct
import tempfile
import threading
import unittest
import urllib.parse
import zlib
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from merlin_desk import dashboard, store as store_module
from merlin_desk.config import AreaConfig
from merlin_desk.dashboard import CSP, Dashboard
from merlin_desk.store import Store, StoreError

from fakehttp import FakeConnection, Response

NOW = datetime(2026, 12, 2, 8, 30, tzinfo=timezone.utc)
TOKEN = "T0k3n_" + "a" * 40
HOST = "127.0.0.1:8774"
SAME = "http://127.0.0.1:8774"
LOGIN = "owner@example.com"
PHONE = "https://merlin.example.ts.net:8444"


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


class Html(HTMLParser):
    """Every element with its attributes, the text, and the forms with their fields and buttons. `nodes` also keeps
    for every element its ancestors (indices into `nodes`) and its text, so tests can check what is inside what."""

    VOID = {"input", "meta", "link", "br", "img", "hr", "source", "wbr"}

    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.elements, self.forms, self.data, self.nodes = [], [], [], []
        self._form = self._button = None
        self._open = []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.elements.append((tag, attrs))
        node = len(self.nodes)
        self.nodes.append({"tag": tag, "attrs": a, "class": set((a.get("class") or "").split()),
                           "parents": tuple(self._open), "text": ""})
        if tag not in self.VOID:
            self._open.append(node)
        if tag == "form":
            self._form = {"action": a.get("action"), "method": a.get("method"), "fields": {}, "buttons": [],
                          "node": node}
            self.forms.append(self._form)
        elif tag == "input" and self._form is not None and a.get("type") != "radio":
            self._form["fields"][a["name"]] = a.get("value", "")
        elif tag == "button" and self._form is not None:
            self._button = {"name": a.get("name"), "value": a.get("value"), "formaction": a.get("formaction"),
                            "label": "", "aria-label": a.get("aria-label"), "class": a.get("class"),
                            "node": node}
            self._form["buttons"].append(self._button)

    def handle_endtag(self, tag):
        for i in range(len(self._open) - 1, -1, -1):
            if self.nodes[self._open[i]]["tag"] == tag:
                del self._open[i:]
                break
        if tag == "form":
            self._form = None
        elif tag == "button":
            self._button = None

    def handle_data(self, data):
        self.data.append(data)
        for node in self._open:
            self.nodes[node]["text"] += data
        if self._button is not None:
            self._button["label"] += data

    @property
    def text(self) -> str:
        return "".join(self.data)

    def tags(self) -> set[str]:
        return {tag for tag, _ in self.elements}

    def find(self, tag: str, cls: str | None = None, inside: int | None = None) -> list[int]:
        """The indices of the elements with this tag (and class), optionally only those inside element `inside`."""
        return [i for i, n in enumerate(self.nodes) if n["tag"] == tag and (cls is None or cls in n["class"])
                and (inside is None or inside in n["parents"])]

    def form_with(self, label: str, inside: int | None = None) -> tuple[dict, dict]:
        """The form with the button of this label (its text, or its aria-label without text), and that button;
        with `inside`, only forms inside that element (for example one list's panel)."""
        found = [(f, b) for f in self.forms for b in f["buttons"]
                 if (b["label"].strip() or b["aria-label"] or "") == label
                 and (inside is None or inside in self.nodes[f["node"]]["parents"])]
        if len(found) != 1:
            raise AssertionError(f"{len(found)} buttons {label!r}")
        return found[0]


class DashboardTestCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.clock = Clock()
        self.store = Store.open(Path(d.name) / "state", AreaConfig(), self.clock)
        self.addCleanup(self.store.close)
        self.make()

    def make(self, **kw):
        self.log = io.StringIO()
        self.dash = Dashboard(self.store, TOKEN, clock=self.clock, out=self.log, **kw)
        self.handler = dashboard.make_handler(self.dash)

    def http(self, method: str, path: str, body: bytes = b"", headers: dict | None = None) -> Response:
        path = path.split("#", 1)[0]  # a browser never sends the fragment (the redirects end in a panel anchor)
        h = {"Host": HOST}
        if method == "POST":
            h.update({"Origin": SAME, "Content-Type": "application/x-www-form-urlencoded",
                      "Content-Length": str(len(body))})
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        raw = (f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items())).encode("utf-8")
        conn = FakeConnection(raw + b"\r\n" + body)
        handler = self.handler(conn, ("127.0.0.1", 50000), object())
        return Response(bytes(conn.sent), handler)

    def get(self, path: str = "", **headers) -> Response:
        return self.http("GET", f"/{TOKEN}/{path}", headers=headers)

    def post(self, path: str, fields: dict | list, **headers) -> Response:
        body = urllib.parse.urlencode(fields).encode()
        return self.http("POST", f"/{TOKEN}/{path}", body, headers=headers)

    def page(self, path: str = "") -> Html:
        r = self.get(path)
        self.assertEqual(r.status, 200, r.body)
        return self.parse(r)

    def parse(self, r: Response) -> Html:
        text = r.body.decode()
        self.assertNoScript(text)
        return Html(text)

    @staticmethod
    def panel(page: Html, name: str) -> int:
        """The node of a list's panel (all five lists are on every page)."""
        found = [i for i in page.find("section", "panel") if page.nodes[i]["attrs"].get("id") == f"l-{name}"]
        if len(found) != 1:
            raise AssertionError(f"{len(found)} panels {name!r}")
        return found[0]

    def follow(self, r: Response) -> Html:
        self.assertEqual(r.status, 303, r.body)
        location = r.headers["location"]
        self.assertTrue(location.startswith(f"/{TOKEN}/"), location)
        return self.parse(self.http("GET", location))

    def submit(self, page: Html, label: str, inside: int | None = None) -> Response:
        """Press a button of a page: its form's fields plus the button's own name and value, to its action."""
        form, button = page.form_with(label, inside)
        fields = dict(form["fields"])
        if button["name"]:
            fields[button["name"]] = button["value"]
        action = button["formaction"] or form["action"]
        return self.http("POST", action, urllib.parse.urlencode(fields).encode())

    def assertNoScript(self, text: str):
        """No inline script and no event attribute; at most the one empty tag that loads the dashboard's own file."""
        own = f'<script src="/{TOKEN}/desk.js" defer></script>'
        self.assertLessEqual(text.count(own), 1)
        self.assertNotIn("<script", text.replace(own, "").lower())
        for tag, attrs in Html(text).elements:
            if tag == "script":
                self.assertEqual(attrs, [("src", f"/{TOKEN}/desk.js"), ("defer", None)])
            for name, _ in attrs:
                self.assertFalse(name.lower().startswith("on"), f"<{tag} {name}=…>")

    def add(self, title, **kw):
        kw.setdefault("source", "cli")
        r = self.store.add(title, **kw)
        self.assertTrue(r.created, title)
        return r.task

    def assertBare(self, r: Response, status: int):
        self.assertEqual((r.status, r.body), (status, b""))
        self.assertEqual(r.headers["content-length"], "0")


class AccessTests(DashboardTestCase):
    def test_wrong_or_missing_token_is_a_bare_404_for_every_method(self):
        for path in ("/", "/favicon.ico", f"/{TOKEN[:-1]}/", f"/{TOKEN}x/", f"/{TOKEN.lower()}/", "/x/" + TOKEN,
                     f"/{TOKEN}", f"/{TOKEN}/unbekannt", f"/{TOKEN}/eingang/x", f"/{TOKEN}/verworfen",
                     f"/{TOKEN}/aufgabe/x/liste"):
            for method in ("GET", "POST", "PUT"):
                with self.subTest(path=path, method=method):
                    self.assertBare(self.http(method, path, b"titel=x"), 404)
        self.assertEqual(self.store.counts()["eingang"], 0)

    def test_login(self):
        self.assertEqual(self.get().status, 200)  # without a login the header is not needed
        self.make(login=LOGIN)
        self.assertBare(self.get(), 403)
        self.assertBare(self.get(**{"Tailscale-User-Login": "other@example.com"}), 403)
        self.assertBare(self.get(**{"Tailscale-User-Login": LOGIN + "x"}), 403)
        self.assertBare(self.post("neu", {"titel": "x"}, **{"Tailscale-User-Login": "x"}), 403)
        self.assertEqual(self.get(**{"Tailscale-User-Login": LOGIN}).status, 200)
        self.assertEqual(self.post("neu", {"titel": "x"}, **{"Tailscale-User-Login": LOGIN}).status, 303)
        self.assertBare(self.http("GET", "/nope/", headers={"Tailscale-User-Login": LOGIN}), 404)
        self.assertEqual(self.store.counts()["eingang"], 1)

    def test_origin_must_match_host_without_a_configured_origin(self):
        for origin in (None, "null", "https://evil.example", "http://127.0.0.1:9999", "http://localhost:8774", ""):
            with self.subTest(origin=origin):
                self.assertBare(self.post("neu", {"titel": "Brille"}, Origin=origin), 403)
        self.assertEqual(self.store.counts()["eingang"], 0)
        r = self.post("neu", {"titel": "Brille"}, Origin="HTTP://127.0.0.1:8774")
        self.assertEqual(r.status, 303)
        self.assertTrue(r.headers["location"].startswith(f"/{TOKEN}/?hinweis="))
        self.assertEqual(self.store.counts()["eingang"], 1)

    def test_the_referrer_policy_lets_browsers_send_the_origin(self):
        # Under "no-referrer" a browser sends "Origin: null" with a same-origin form POST (Fetch spec, "append a
        # request Origin header"); the origin check then refused every change on the owner's Mac. "same-origin"
        # keeps the real origin for our own forms and still sends no Referer (with the path token) elsewhere.
        policy = self.get().headers["referrer-policy"]
        self.assertEqual(policy, "same-origin")

    def test_a_configured_origin(self):
        self.make(origin=PHONE)
        self.assertEqual(self.post("neu", {"titel": "Eins"}, Origin=PHONE).status, 303)
        self.assertEqual(self.post("neu", {"titel": "Zwei"}, Origin="HTTPS://Merlin.Example.TS.net:8444").status,
                         303)
        for origin in ("https://evil.example", "https://merlin.example.ts.net:8443", "http://merlin.example.ts.net:8444",
                       "null", None, SAME, PHONE + "/x"):
            with self.subTest(origin=origin):
                self.assertBare(self.post("neu", {"titel": "Drei"}, Origin=origin), 403)
        self.assertEqual(self.store.counts()["eingang"], 2)
        self.make(origin="https://merlin.example.ts.net")
        self.assertEqual(self.post("neu", {"titel": "Vier"}, Origin="https://merlin.example.ts.net",
                                   Host="127.0.0.1:8774").status, 303)
        self.assertEqual(self.post("neu", {"titel": "Fünf"}, Origin="https://merlin.example.ts.net:443").status, 303)
        self.assertEqual(self.store.counts()["eingang"], 4)

    def test_methods_and_bodies(self):
        self.assertBare(self.get("neu"), 405)
        self.assertBare(self.get("aufgabe/1/liste"), 405)
        self.assertBare(self.post("", {"titel": "x"}), 405)
        self.assertBare(self.post("manifest.webmanifest", {"titel": "x"}), 405)
        r = self.http("DELETE", f"/{TOKEN}/aufgabe/1/liste")
        self.assertBare(r, 405)
        self.assertEqual(r.headers["allow"], "GET, POST")
        self.assertBare(self.http("HEAD", f"/{TOKEN}/"), 405)
        self.assertBare(self.post("neu", {"titel": "x"}, **{"Content-Length": None}), 411)
        self.assertBare(self.post("neu", {"titel": "x"}, **{"Content-Length": "-1"}), 400)
        self.assertBare(self.http("POST", f"/{TOKEN}/neu", b"titel=" + b"x" * 33_000), 413)
        self.assertBare(self.http("POST", f"/{TOKEN}/neu", b"titel=x", {"Content-Length": "20"}), 400)
        self.assertBare(self.post("neu", {"titel": "x"}, **{"Content-Type": "text/plain"}), 415)
        self.assertBare(self.http("POST", f"/{TOKEN}/neu", b"titel=%ff"), 400)
        self.assertBare(self.http("POST", f"/{TOKEN}/neu", b"titel=a&titel=b"), 400)
        self.assertBare(self.http("POST", f"/{TOKEN}/neu", "&".join(f"f{i}=1" for i in range(30)).encode()), 400)
        self.assertEqual(self.store.counts()["eingang"], 0)
        self.assertBare(self.get("?bereich=verein"), 404)
        self.assertBare(self.get("?seite=0"), 404)
        self.assertBare(self.get("?seite=x"), 404)
        self.assertBare(self.http("GET", "/a b"), 400)

    def test_headers_on_every_kind_of_response(self):
        responses = {
            "page": self.get(), "manifest": self.get("manifest.webmanifest"), "icon": self.get("icon-192.png"),
            "script": self.get("desk.js"),
            "redirect": self.post("neu", {"titel": "x"}), "404": self.http("GET", "/"),
            "403": self.post("neu", {"titel": "y"}, Origin=None), "405": self.get("neu"),
            "400": self.http("GET", "/a b"),
        }
        for kind, r in responses.items():
            with self.subTest(kind=kind):
                self.assertEqual(r.headers["content-security-policy"], CSP)
                self.assertEqual(r.headers["content-security-policy"],
                                 "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self'; "
                                 "manifest-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
                self.assertEqual(r.headers["cache-control"], "no-store")
                self.assertEqual(r.headers["x-content-type-options"], "nosniff")
                self.assertEqual(r.headers["referrer-policy"], "same-origin")
                self.assertEqual(r.headers["server"], "merlin-desk")
                self.assertNotIn("python", json.dumps(r.headers).lower())
                if r.status >= 400:
                    self.assertEqual(r.body, b"")
        self.assertEqual(responses["page"].headers["content-type"], "text/html; charset=utf-8")


class PageTests(DashboardTestCase):
    def test_tabs_counts_filter_and_the_last_30_days(self):
        self.add("Brille abholen")
        self.add("Angebot schreiben", list="naechste", area="beruflich", area_reason="gesagt")
        self.add("Unterlagen", list="warten", person="Steuerberater")
        old = self.add("Alt erledigt")
        self.clock.t = NOW - timedelta(days=31)
        self.store.done(old.id, source="cli")
        self.clock.t = NOW - timedelta(days=1)
        self.store.done(self.add("Neu erledigt").id, source="cli")
        self.clock.t = NOW
        p = self.page()
        for label in ("Eingang 1", "Nächste Schritte 1", "Warten auf 1", "Irgendwann 0", "Erledigt 1"):
            self.assertIn(label, p.text)
        current = [dict(a)["href"] for t, a in p.elements if dict(a).get("aria-current") == "page"]
        self.assertEqual(current, [f"/{TOKEN}/#l-eingang", f"/{TOKEN}/naechste#l-naechste", f"/{TOKEN}/warten#l-warten",
                                   f"/{TOKEN}/irgendwann#l-irgendwann", f"/{TOKEN}/erledigt#l-erledigt"])
        # the filter Alle of each panel; the chips have no current item (the visible panel is not known)
        done = self.page("erledigt")
        self.assertIn("Neu erledigt", done.text)
        self.assertIn("erledigt am 01.12.2026", done.text)
        self.assertNotIn("Alt erledigt", done.text)
        self.assertNotIn("Verworfen", self.page().text.replace("Verwerfen", ""))
        work = self.page("naechste?bereich=beruflich")
        self.assertIn("Angebot schreiben", work.text)
        self.assertIn("Eingang 0", work.text)
        self.assertIn("Nächste Schritte 1", work.text)
        self.assertNotIn("Angebot", self.page("naechste?bereich=privat").text)
        for label in ("Alle", "Privat", "Beruflich"):
            self.assertIn(label, work.text)
        self.assertIn(f"/{TOKEN}/warten?bereich=beruflich#l-warten", [dict(a).get("href") for _, a in work.elements])

    def test_waiting_shows_the_person_and_the_days(self):
        self.clock.t = NOW - timedelta(days=3)
        self.add("Unterlagen", list="warten", person="Frau Kern")
        self.clock.t = NOW - timedelta(days=1, hours=1)
        self.add("Rechnung", list="warten", person="Herr Ost")
        self.clock.t = NOW
        self.add("Antwort", list="warten", person="Anna")
        p = self.page("warten")
        self.assertIn("wartet auf Frau Kern seit 3 Tagen", p.text)
        self.assertIn("wartet auf Herr Ost seit 1 Tag", p.text)
        self.assertIn("wartet auf Anna seit heute", p.text)
        self.assertEqual([f for f in p.forms if f["fields"].get("ziel") == "warten"], [])  # no own button

    def test_actions_per_task(self):
        t = self.add("Brille abholen")
        p = self.page()
        form, tick = p.form_with("Erledigt")
        self.assertEqual((form["action"], form["method"], tick["name"], tick["value"], tick["class"]),
                         (f"/{TOKEN}/aufgabe/{t.id}/liste", "post", "ziel", "erledigt", "tick"))
        self.assertEqual(len(form["buttons"]), 1)
        move, _ = p.form_with("Verwerfen")
        self.assertEqual(move["action"], f"/{TOKEN}/aufgabe/{t.id}/liste")
        self.assertEqual([(b["label"], b["value"]) for b in move["buttons"]],
                         [("Nächste Schritte", "naechste"), ("Irgendwann", "irgendwann"), ("Verwerfen", "verworfen")])
        self.assertIn("drop", move["buttons"][-1]["class"].split())
        area, button = p.form_with("Beruflich")
        self.assertEqual((area["action"], button["name"], button["value"]),
                         (f"/{TOKEN}/aufgabe/{t.id}/bereich", "bereich", "beruflich"))
        self.assertIsNone(button["formaction"])
        wait, _ = p.form_with("Warten")
        self.assertEqual((wait["action"], wait["fields"]["ziel"]), (f"/{TOKEN}/aufgabe/{t.id}/liste", "warten"))
        self.assertIn("person", wait["fields"])
        for f in (form, move, area, wait):
            self.assertEqual({k: f["fields"][k] for k in ("zurueck_liste", "zurueck_bereich", "zurueck_seite")},
                             {"zurueck_liste": "eingang", "zurueck_bereich": "", "zurueck_seite": "1"})
        self.assertIn("Erfassen", [b["label"] for f in p.forms for b in f["buttons"]])

    def test_paging(self):
        for i in range(25):
            self.add(f"Aufgabe {i} " + "xyz"[i % 3] * (i + 1))
        p = self.page()
        self.assertIn("Seite 1 von 2", p.text)
        self.assertIn(f"/{TOKEN}/?seite=2#l-eingang", [dict(a).get("href") for _, a in p.elements])
        second = self.page("?seite=2")
        self.assertIn("Seite 2 von 2", second.text)
        self.assertEqual(len([f for f in second.forms if f["fields"].get("ziel") == "warten"]), 5)
        self.assertEqual(self.page("?seite=3").text.count("Keine Aufgaben auf dieser Seite"), 1)
        self.assertNotIn("Eingang ist leer", self.page("?seite=3").text)

    def test_task_text_is_escaped(self):
        self.add("<b onclick=x>", note='"><img src=x>')
        self.add("Warten <i>", list="warten", person="<i>")
        for path in ("", "warten"):
            self.assertFalse({"b", "img", "i"} & self.page(path).tags())
        text = self.get().body.decode()
        self.assertIn("&lt;b onclick=x&gt;", text)
        self.assertIn("&quot;&gt;&lt;img src=x&gt;", text)
        self.assertIn('<b onclick=x>', self.page().text)
        self.assertIn("wartet auf <i> seit heute", self.page("warten").text)
        self.assertIn("&lt;i&gt;", self.get("warten").body.decode())

    def test_no_script_on_any_page(self):
        self.add("<script>alert(1)</script>", note="<SCRIPT src=x></SCRIPT> onload=x")
        self.add("x onmouseover=y", list="warten", person='"><script>')
        self.store.done(self.add("Fertig <script>").id, source="cli")
        for liste in ("", "naechste", "warten", "irgendwann", "erledigt"):
            for query in ("", "?bereich=privat", "?bereich=beruflich", "?seite=2"):
                with self.subTest(liste=liste, query=query):
                    self.page(liste + query)  # checked in parse

    def test_a_store_error_on_a_page(self):
        with mock.patch.object(self.store, "counts", side_effect=StoreError(store_module.BUSY)):
            r = self.get()
        self.assertEqual(r.status, 503)
        self.assertIn("Der Speicher ist gerade belegt.", self.parse(r).text)
        self.assertNotIn("desk.db", r.body.decode())


class ScriptTests(DashboardTestCase):
    """The one script file (dragging a task into another list on wide screens) and the policy around it."""

    def test_the_policy_allows_only_the_dashboards_own_script_file(self):
        directives = dict(d.strip().split(" ", 1) for d in CSP.split(";"))
        self.assertEqual(directives["script-src"], "'self'")
        self.assertEqual(directives["default-src"], "'none'")
        self.assertNotIn("unsafe-inline", directives["script-src"])
        self.assertNotIn("unsafe-eval", CSP)
        self.assertNotIn("connect-src", directives)  # the script submits forms; it never fetches

    def test_every_page_loads_the_script_once_and_has_none_inline(self):
        self.add("<script>alert(1)</script>", note="</script><script>alert(2)</script>")
        for path in ("", "warten?bereich=privat"):
            text = self.get(path).body.decode()
            self.assertEqual(text.count("<script"), 1)
            self.assertEqual(text.count(f'<script src="/{TOKEN}/desk.js" defer></script>'), 1)
            self.assertNoScript(text)

    def test_the_script_is_served_under_the_token_only(self):
        r = self.get("desk.js")
        self.assertEqual((r.status, r.headers["content-type"]), (200, "text/javascript; charset=utf-8"))
        self.assertEqual(r.body.decode(), dashboard.SCRIPT)
        self.assertEqual(r.headers["content-security-policy"], CSP)
        self.assertBare(self.http("GET", "/desk.js"), 404)
        self.assertBare(self.http("GET", "/" + "x" * len(TOKEN) + "/desk.js"), 404)
        self.assertEqual(self.post("desk.js", {}).status, 405)
        self.make(login=LOGIN)
        self.assertBare(self.get("desk.js"), 403)
        self.assertEqual(self.get("desk.js", **{"Tailscale-User-Login": LOGIN}).status, 200)
        self.assertIn("dashboard page=skript status=200\n", self.log.getvalue())

    def test_the_script_posts_the_rows_own_move_form_and_touches_nothing_else(self):
        js = dashboard.SCRIPT
        for needed in ('"(min-width:900px) and (pointer:fine)"', 'e.closest("a")', "window.setTimeout(", 'querySelector("form.row")', '"ziel"', '"person"', "form.submit()",
                       "window.prompt(", 'closest("section.panel")', "li.task:not(.leaving)"):
            self.assertIn(needed, js)
        for banned in ("fetch(", "XMLHttpRequest", "innerHTML", "eval(", ".style", "localStorage", "cookie",
                       "http://", "https://", "console."):
            self.assertNotIn(banned, js)
        self.assertNotIn(TOKEN, js)
        # What the script copies exists in every row of every list, with the move address and the way back.
        self.add("Eins")
        self.add("Zwei", list="naechste")
        waiting = self.add("Drei", list="warten", person="Frau Kern")
        self.store.done(self.add("Vier").id, source="cli")
        p = self.page()
        rows = p.find("li", "task")
        self.assertEqual(len(rows), 4)
        for row in rows:
            form, = [f for f in p.forms if row in p.nodes[f["node"]]["parents"]
                     and "row" in p.nodes[f["node"]]["class"] and "/liste" in f["action"]]
            self.assertRegex(form["action"], rf"^/{TOKEN}/aufgabe/\d+/liste$")
            self.assertEqual({"zurueck_liste", "zurueck_bereich", "zurueck_seite"}, set(form["fields"]))
            self.assertNotIn("draggable", p.nodes[row]["attrs"])  # the script arms rows, and only on wide screens
        # A drop on "Warten auf" sends what the script builds: the way back, the target and the person asked for.
        r = self.post(f"aufgabe/{self.store.list('naechste').items[0].id}/liste",
                      {"zurueck_liste": "naechste", "zurueck_bereich": "", "zurueck_seite": "1", "ziel": "warten",
                       "person": "Herr Lang"})
        self.assertTrue(r.headers["location"].endswith("#l-naechste"))
        moved, = [t for t in self.store.list("warten").items if t.title == "Zwei"]
        self.assertEqual(moved.waiting_for, "Herr Lang")
        r = self.post(f"aufgabe/{waiting.id}/liste", {"zurueck_liste": "warten", "ziel": "erledigt"})
        self.assertIn("Rückgängig", self.follow(r).text)
        self.assertEqual(self.store.get(waiting.id).list, "erledigt")

    def test_the_css_for_dragging(self):
        rules = css_rules(self.get().body.decode())
        self.assertIn("outline:2px solid var(--accent)", rules[".over"])
        self.assertIn("opacity:.4", rules[".dragging"])
        self.assertIn("cursor:grab", rules[".task[draggable=true]"])
        # every column of the board is as tall as the tallest, so a short or empty list is a full drop target
        style = re.search(r"<style>(.*)</style>", self.get().body.decode(), re.S).group(1)
        board = re.search(r"@media \(min-width:900px\)\{(.*?\})\}", style, re.S).group(1)
        self.assertIn("align-items:stretch", board)
        self.assertNotIn("align-items:flex-start", board)


class NewInListTests(DashboardTestCase):
    """The "+" at the top of a list: a form that adds a task straight into that list."""

    def plus(self, p: Html, name: str) -> tuple[int, dict]:
        panel = self.panel(p, name)
        details, = p.find("details", "new", inside=panel)
        form, = [f for f in p.forms if details in p.nodes[f["node"]]["parents"]]
        return details, form

    def test_every_open_list_has_a_plus_above_its_tasks_and_erledigt_has_none(self):
        for name in ("eingang", "naechste", "irgendwann"):
            self.add(f"Schon da {name}", list=name)
        self.add("Wartet", list="warten", person="Frau Kern")
        p = self.page("naechste?bereich=privat&seite=1")
        labels = {"eingang": "Eingang", "naechste": "Nächste Schritte", "warten": "Warten auf",
                  "irgendwann": "Irgendwann"}
        for name, label in labels.items():
            with self.subTest(liste=name):
                panel = self.panel(p, name)
                details, form = self.plus(p, name)
                summary, = p.find("summary", inside=details)
                self.assertEqual((p.nodes[summary]["text"], p.nodes[summary]["attrs"]["aria-label"]),
                                 ("+", f"Neue Aufgabe in {label}"))
                self.assertNotIn("open", p.nodes[details]["attrs"])
                self.assertLess(p.find("header", "head", inside=panel)[0], details)
                self.assertLess(details, p.find("ul", "tasks", inside=panel)[0])
                self.assertEqual((form["action"], form["method"]), (f"/{TOKEN}/neu", "post"))
                fields = dict(form["fields"])
                self.assertEqual(fields.pop("person", None), "" if name == "warten" else None)
                self.assertEqual(fields, {"zurueck_liste": name, "zurueck_bereich": "privat", "zurueck_seite": "1",
                                          "liste": name, "titel": ""})
                radios = [p.nodes[i]["attrs"]["value"] for i in p.find("input", inside=details)
                          if p.nodes[i]["attrs"].get("type") == "radio"]
                self.assertEqual(radios, ["auto", "privat", "beruflich"])
                self.assertEqual([b["label"] for b in form["buttons"]], ["Anlegen"])
        self.assertEqual(p.find("details", "new", inside=self.panel(p, "erledigt")), [])
        self.assertEqual(len(p.find("details", "new")), 4)

    def test_an_empty_list_still_has_its_plus(self):
        p = self.page()
        for name in ("eingang", "naechste", "warten", "irgendwann"):
            self.plus(p, name)

    def test_the_plus_adds_into_its_list_at_the_top_and_lands_on_its_panel(self):
        self.add("Älter", list="naechste")
        self.clock.t += timedelta(minutes=1)
        p = self.page()
        _, form = self.plus(p, "naechste")
        r = self.post("neu", {**form["fields"], "titel": "Angebot schreiben", "bereich": "beruflich"})
        self.assertRegex(r.headers["location"], rf"^/{TOKEN}/naechste\?hinweis=[^#]+#l-naechste$")
        p = self.follow(r)
        self.assertIn("Angelegt in Nächste Schritte: Angebot schreiben (beruflich, gesagt)", p.text)
        task = self.store.list("naechste").items[0]
        self.assertEqual((task.title, task.list, task.area, task.source),
                         ("Angebot schreiben", "naechste", "beruflich", "dashboard"))
        self.assertEqual(self.store.counts()["eingang"], 0)
        first = p.find("li", "task", inside=self.panel(p, "naechste"))[0]
        self.assertIn("fresh", p.nodes[first]["class"])
        self.assertIn("Angebot schreiben", p.nodes[first]["text"])

    def test_the_plus_of_waiting_asks_for_the_person(self):
        p = self.page()
        details, form = self.plus(p, "warten")
        person, = [i for i in p.find("input", inside=details) if p.nodes[i]["attrs"].get("name") == "person"]
        self.assertIn("required", p.nodes[person]["attrs"])
        p = self.follow(self.post("neu", {**form["fields"], "titel": "Rückruf", "person": "Frau Kern"}))
        task, = self.store.list("warten").items
        self.assertEqual((task.title, task.waiting_for), ("Rückruf", "Frau Kern"))
        self.assertIn("wartet auf Frau Kern seit heute", p.text)
        p = self.follow(self.post("neu", {**form["fields"], "titel": "Ohne Namen", "person": " "}))
        self.assertIn("Bei „Warten auf“ fehlt, auf wen gewartet wird.", p.text)
        p = self.follow(self.post("neu", {"titel": "Ganz ohne", "liste": "warten"}))
        self.assertIn("Bei „Warten auf“ fehlt, auf wen gewartet wird.", p.text)
        self.assertEqual(self.store.counts()["warten"], 1)
        # a person sent for another list is ignored, not an error
        self.follow(self.post("neu", {"titel": "Mit Person", "liste": "irgendwann", "person": "Herr Lang"}))
        self.assertIsNone(self.store.list("irgendwann").items[0].waiting_for)

    def test_only_open_lists_take_new_tasks(self):
        for liste in ("erledigt", "verworfen", "", "<script>", "papierkorb"):
            with self.subTest(liste=liste):
                p = self.follow(self.post("neu", {"titel": f"Nein {len(liste)}", "liste": liste}))
                self.assertIn("Neue Aufgaben kommen nur in", p.text)
                flash, = p.find("div", "flash")
                self.assertIn("error", p.nodes[flash]["class"])
        self.assertEqual(sum(self.store.counts(closed_days=30).values()), 0)
        self.assertEqual(self.store.find("Nein"), [])

    def test_a_duplicate_keeps_the_list_and_the_person_for_anyway(self):
        self.add("Brille abholen")
        r = self.post("neu", {"titel": "brille abholen!", "liste": "warten", "person": "Optiker",
                              "bereich": "privat", "zurueck_liste": "warten"})
        p = self.follow(r)
        self.assertIn("schon da: #1 Brille abholen (Eingang)", p.text)
        form, _ = p.form_with("Trotzdem anlegen")
        self.assertEqual((form["fields"]["liste"], form["fields"]["person"], form["fields"]["trotzdem"],
                          form["fields"]["zurueck_liste"]), ("warten", "Optiker", "1", "warten"))
        self.assertEqual(self.store.counts()["warten"], 0)
        r = self.submit(p, "Trotzdem anlegen")
        self.assertTrue(r.headers["location"].endswith("#l-warten"))
        task, = self.store.list("warten").items
        self.assertEqual((task.title, task.waiting_for, task.area), ("brille abholen!", "Optiker", "privat"))
        # without a person nothing is sent for it
        p = self.follow(self.post("neu", {"titel": "Brille abholen", "liste": "naechste"}))
        form, _ = p.form_with("Trotzdem anlegen")
        self.assertEqual(form["fields"]["liste"], "naechste")
        self.assertNotIn("person", form["fields"])

    def test_the_plus_sits_in_the_corner_of_its_panel_with_a_full_tap_target(self):
        rules = css_rules(self.get().body.decode())
        self.assertIn("position:relative", rules[".panel"])
        self.assertIn("position:static", rules[".new"])
        self.assertIn("position:absolute", rules[".new>summary"])
        self.assertIn("width:44px;height:44px", rules["summary"])
        self.assertIn("max-width:calc(100% - 48px)", rules[".head h2"])  # the title never runs under the "+"


class FormTests(DashboardTestCase):
    def test_add_with_rules_switch_duplicate_and_anyway(self):
        self.store.add_rule("Kunde Meier", "beruflich")
        p = self.follow(self.post("neu", {"titel": "Angebot für Kunde Meier", "bereich": "auto"}))
        self.assertIn("Angelegt in Eingang: Angebot für Kunde Meier (beruflich, Regel „Kunde Meier“)", p.text)
        p = self.follow(self.post("neu", {"titel": "Brille abholen", "bereich": "beruflich"}))
        self.assertIn("(beruflich, gesagt)", p.text)
        p = self.follow(self.post("neu", {"titel": "Paket holen"}))
        self.assertIn("(privat, Standard)", p.text)
        tasks = {t.title: t for t in self.store.list().items}
        self.assertEqual(tasks["Brille abholen"].area, "beruflich")
        self.assertEqual(tasks["Brille abholen"].source, "dashboard")

        r = self.post("neu", {"titel": "brille abholen!", "bereich": "privat", "zurueck_liste": "naechste",
                              "zurueck_bereich": "privat", "zurueck_seite": "1"})
        self.assertTrue(r.headers["location"].startswith(f"/{TOKEN}/naechste?bereich=privat&hinweis="))
        p = self.follow(r)
        self.assertIn("schon da: #2 Brille abholen (Eingang)", p.text)
        form, _ = p.form_with("Trotzdem anlegen")
        self.assertEqual((form["action"], form["fields"]["titel"], form["fields"]["bereich"],
                          form["fields"]["trotzdem"]), (f"/{TOKEN}/neu", "brille abholen!", "privat", "1"))
        self.assertEqual(form["fields"]["zurueck_liste"], "naechste")
        self.assertEqual(self.store.counts()["eingang"], 3)
        r = self.submit(p, "Trotzdem anlegen")
        self.assertTrue(r.headers["location"].startswith(f"/{TOKEN}/naechste?bereich=privat&hinweis="))
        self.assertIn("Angelegt in Eingang: brille abholen! (privat, gesagt)", self.follow(r).text)
        self.assertEqual(self.store.counts()["eingang"], 4)

        p = self.follow(self.post("neu", {"titel": "  "}))
        self.assertIn("Der Titel ist leer.", p.text)
        p = self.follow(self.post("neu", {"titel": "x", "bereich": "verein"}))
        self.assertIn("Unbekannter Bereich „verein“", p.text)
        self.assertEqual(self.store.counts()["eingang"], 4)

    def test_the_redirect_uses_only_valid_values(self):
        r = self.post("neu", {"titel": "x", "zurueck_liste": "verworfen", "zurueck_bereich": "<b>",
                              "zurueck_seite": "99999999"})
        self.assertRegex(r.headers["location"], rf"^/{TOKEN}/\?hinweis=[A-Za-z0-9_-]+#l-eingang$")
        r = self.post("neu", {"titel": "y", "zurueck_liste": "warten", "zurueck_bereich": "beruflich",
                              "zurueck_seite": "2"})
        self.assertRegex(r.headers["location"], rf"^/{TOKEN}/warten\?bereich=beruflich&seite=2&hinweis=[^#]+#l-warten$")

    def test_tick_move_wait_and_area(self):
        t = self.add("Brille abholen")
        p = self.follow(self.submit(self.page(), "Nächste Schritte"))
        self.assertIn("„Brille abholen“ steht jetzt in Nächste Schritte", p.text)
        self.assertNotIn("Nächste Schritte.", p.text)
        self.assertEqual(self.store.get(t.id).list, "naechste")
        self.assertRaises(AssertionError, p.form_with, "Rückgängig")

        p = self.follow(self.post(f"aufgabe/{t.id}/liste", {"ziel": "warten", "person": " "}))
        self.assertIn("fehlt, auf wen gewartet wird", p.text)
        p = self.follow(self.post(f"aufgabe/{t.id}/liste", {"ziel": "warten", "person": "Optiker"}))
        self.assertEqual(self.store.get(t.id).waiting_for, "Optiker")

        p = self.follow(self.submit(self.page("warten"), "Beruflich"))
        self.assertIn("„Brille abholen“ ist jetzt beruflich", p.text)
        self.assertNotIn("beruflich.", p.text)
        self.assertRaises(AssertionError, p.form_with, "Rückgängig")
        self.assertEqual(self.store.history(t.id)[-1].source, "dashboard")
        self.assertEqual((self.store.history(t.id)[-1].field, self.store.history(t.id)[-1].new), ("area", "beruflich"))

        p = self.follow(self.submit(self.page("warten"), "Erledigt"))
        flash = p.nodes[p.find("div", "flash")[0]]
        self.assertEqual(flash["text"].replace("Rückgängig", ""), "„Brille abholen“ erledigt")
        self.assertEqual(self.store.get(t.id).list, "erledigt")
        p = self.follow(self.post(f"aufgabe/{t.id}/liste", {"ziel": "erledigt"}))
        self.assertIn("steht schon in Erledigt", p.text)
        p = self.follow(self.post("aufgabe/99/liste", {"ziel": "erledigt"}))
        self.assertIn("Keine Aufgabe #99.", p.text)
        self.assertTrue(all(e.source == "dashboard" for e in self.store.history(t.id)[1:]))

    def test_a_closed_task_back_next_to_a_duplicate(self):
        a = self.add("Brille abholen")
        self.store.done(a.id, source="cli")
        self.add("brille abholen!")
        page = self.page("erledigt")
        p = self.follow(self.submit(page, "Nächste Schritte", inside=self.panel(page, "erledigt")))
        self.assertIn(f"#{a.id} nicht verschoben, schon offen: #2 brille abholen! (Eingang)", p.text)
        self.assertEqual(self.store.get(a.id).list, "erledigt")
        self.follow(self.submit(p, "Trotzdem verschieben"))
        self.assertEqual(self.store.get(a.id).list, "naechste")

    def test_nothing_is_deleted(self):
        t = self.add("Brille abholen")
        self.follow(self.submit(self.page(), "Verwerfen"))
        self.assertEqual(self.store.get(t.id).list, "verworfen")
        self.assertNotIn("Brille", self.page().text)
        for method in ("DELETE", "PUT", "PATCH"):
            self.assertBare(self.http(method, f"/{TOKEN}/aufgabe/{t.id}/liste"), 405)
        self.assertEqual(self.store.get(t.id).title, "Brille abholen")


class UndoTests(DashboardTestCase):
    def test_undo_a_drop(self):
        t = self.add("Brille abholen", list="naechste")
        p = self.follow(self.submit(self.page("naechste"), "Verwerfen"))
        self.assertIn("„Brille abholen“ verworfen", p.text)
        self.assertNotIn("verworfen.", p.text)
        form, _ = p.form_with("Rückgängig")
        self.assertEqual(form["action"], f"/{TOKEN}/aufgabe/{t.id}/liste")
        self.assertEqual(form["fields"]["ziel"], "naechste")
        self.assertNotIn("trotzdem", form["fields"])
        self.assertNotIn("person", form["fields"])
        self.assertEqual(self.submit(p, "Rückgängig").status, 303)
        self.assertEqual(self.store.get(t.id).list, "naechste")
        moves = [(e.old, e.new, e.source) for e in self.store.history(t.id) if e.field == "list"][1:]
        self.assertEqual(moves, [("naechste", "verworfen", "dashboard"), ("verworfen", "naechste", "dashboard")])

    def test_undo_a_tick_in_waiting_keeps_person_and_days(self):
        self.clock.t = NOW - timedelta(days=3)
        t = self.add("Unterlagen", list="warten", person="Frau Kern")
        since = t.waiting_since
        self.clock.t = NOW
        p = self.follow(self.submit(self.page("warten"), "Erledigt"))
        form, _ = p.form_with("Rückgängig")
        self.assertEqual((form["fields"]["ziel"], form["fields"]["person"], form["fields"]["seit"]),
                         ("warten", "Frau Kern", since))
        p = self.follow(self.submit(p, "Rückgängig"))
        back = self.store.get(t.id)
        self.assertEqual((back.list, back.waiting_for, back.waiting_since), ("warten", "Frau Kern", since))
        self.assertIn("wartet auf Frau Kern seit 3 Tagen", self.page("warten").text)
        moves = [(e.old, e.new, e.source) for e in self.store.history(t.id) if e.field == "list"][1:]
        self.assertEqual(moves, [("warten", "erledigt", "dashboard"), ("erledigt", "warten", "dashboard")])

    def test_undo_next_to_a_duplicate(self):
        self.clock.t = NOW - timedelta(days=2)
        a = self.add("Unterlagen holen", list="warten", person="Frau Kern")
        self.clock.t = NOW
        p = self.follow(self.submit(self.page("warten"), "Verwerfen"))
        self.follow(self.post("neu", {"titel": "unterlagen holen!"}))
        self.assertEqual(self.store.counts()["eingang"], 1)
        p = self.follow(self.submit(p, "Rückgängig"))
        self.assertIn(f"#{a.id} nicht verschoben, schon offen: #2 unterlagen holen! (Eingang)", p.text)
        self.assertEqual(self.store.get(a.id).list, "verworfen")
        form, _ = p.form_with("Trotzdem verschieben")
        self.assertEqual((form["fields"]["person"], form["fields"]["seit"], form["fields"]["trotzdem"]),
                         ("Frau Kern", a.waiting_since, "1"))
        self.follow(self.submit(p, "Trotzdem verschieben"))
        back = self.store.get(a.id)
        self.assertEqual((back.list, back.waiting_for, back.waiting_since), ("warten", "Frau Kern", a.waiting_since))

    def test_the_undo_note_is_escaped(self):
        t = self.add("<b onclick=x>", list="warten", person="<i>")
        r = self.submit(self.page("warten"), "Verwerfen")
        page = self.http("GET", r.headers["location"])
        text = page.body.decode()
        p = self.parse(page)
        self.assertFalse({"b", "i", "img"} & p.tags())
        self.assertIn("&lt;b onclick=x&gt;", text)
        form, _ = p.form_with("Rückgängig")
        self.assertEqual(form["fields"]["person"], "<i>")
        self.follow(self.submit(p, "Rückgängig"))
        self.assertEqual(self.store.get(t.id).waiting_for, "<i>")


class NoteTests(DashboardTestCase):
    def test_a_note_is_shown_once_and_expires(self):
        r = self.post("neu", {"titel": "Brille"})
        location = r.headers["location"]
        self.assertIn("Angelegt", self.parse(self.http("GET", location)).text)
        self.assertNotIn("Angelegt", self.parse(self.http("GET", location)).text)
        r = self.post("neu", {"titel": "Paket"})
        self.clock.t = NOW + timedelta(minutes=16)
        self.assertNotIn("Angelegt", self.parse(self.http("GET", r.headers["location"])).text)
        self.assertEqual(self.get("?hinweis=unbekannt").status, 200)

    def test_at_most_100_notes(self):
        keys = [self.dash.put_note(dashboard.Note(str(i))) for i in range(101)]
        self.assertIsNone(self.dash.take_note(keys[0]))
        self.assertEqual(self.dash.take_note(keys[100]).text, "100")


class AppTests(DashboardTestCase):
    def test_manifest_and_head(self):
        r = self.get("manifest.webmanifest")
        self.assertEqual(r.headers["content-type"], "application/manifest+json; charset=utf-8")
        m = json.loads(r.body)
        self.assertEqual((m["name"], m["short_name"], m["lang"], m["display"]),
                         ("Merlins Schreibtisch", "Merlin", "de", "standalone"))
        self.assertEqual((m["start_url"], m["scope"]), (f"/{TOKEN}/", f"/{TOKEN}/"))
        self.assertRegex(m["theme_color"], r"^#[0-9a-f]{6}$")
        self.assertEqual({i["src"]: i["sizes"] for i in m["icons"]},
                         {f"/{TOKEN}/icon-192.png": "192x192", f"/{TOKEN}/icon-512.png": "512x512"})
        head = {(t, a.get("name") or a.get("rel"), a.get("content") or a.get("href"))
                for t, attrs in self.page().elements for a in [dict(attrs)]}
        for item in [("meta", "apple-mobile-web-app-capable", "yes"), ("meta", "mobile-web-app-capable", "yes"),
                     ("meta", "apple-mobile-web-app-title", "Merlin"),
                     ("meta", "viewport", "width=device-width, initial-scale=1, viewport-fit=cover"),
                     ("link", "manifest", f"/{TOKEN}/manifest.webmanifest"),
                     ("link", "apple-touch-icon", f"/{TOKEN}/apple-touch-icon.png")]:
            self.assertIn(item, head)
        self.assertIn("apple-mobile-web-app-status-bar-style", {n for _, n, _ in head})

    def test_icons(self):
        for name, size in (("apple-touch-icon.png", 180), ("icon-192.png", 192), ("icon-512.png", 512)):
            with self.subTest(name=name):
                r = self.get(name)
                self.assertEqual((r.status, r.headers["content-type"]), (200, "image/png"))
                data = r.body
                self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
                pos, chunks = 8, {}
                while pos < len(data):
                    length, kind = struct.unpack(">I4s", data[pos:pos + 8])
                    body = data[pos + 8:pos + 8 + length]
                    self.assertEqual(struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0],
                                     zlib.crc32(kind + body))
                    chunks[kind] = body
                    pos += 12 + length
                self.assertEqual(list(chunks), [b"IHDR", b"IDAT", b"IEND"])
                self.assertEqual(struct.unpack(">IIBBBBB", chunks[b"IHDR"]), (size, size, 8, 2, 0, 0, 0))
                raw = zlib.decompress(chunks[b"IDAT"])
                self.assertEqual(len(raw), size * (1 + 3 * size))
                self.assertIn(b"\xff\xff\xff", raw)  # the check mark

    def test_mobile_first_css(self):
        text = self.get().body.decode()
        self.assertIn("prefers-color-scheme: dark", text)
        self.assertIn("color-scheme:light dark", text)
        self.assertIn("min-height:44px", text)
        self.assertIn("overflow-wrap:anywhere", text)
        style = re.search(r"<style>(.*)</style>", text, re.S).group(1)
        for value in re.findall(r"width:\s*(\d+)px", re.sub(r"@media \([^)]*\)", "", style)):
            self.assertLessEqual(int(value), 375)
        self.assertNotIn(" style=", text)

    def test_list_chips_keep_their_width_and_scroll(self):
        # Seen on an iPhone: flex items may shrink to their min-width while their text does not wrap, so the five
        # list labels were drawn over each other. The chips must not shrink; their one row scrolls sideways.
        rules = css_rules(self.get().body.decode())
        self.assertIn("overflow-x:auto", rules[".lists"])
        self.assertNotIn("flex-wrap:wrap", rules[".lists"])
        self.assertIn("scrollbar-width:none", rules[".lists"])
        self.assertIn("display:none", rules[".lists::-webkit-scrollbar"])
        self.assertIn("flex:0 0 auto", rules[".lists a"])

    def test_css_weights_widths_and_tap_targets(self):
        text = self.get().body.decode()
        style = re.search(r"<style>(.*)</style>", text, re.S).group(1)
        self.assertEqual(set(re.findall(r"font-weight:\s*([^;}]+)", style)), {"400", "500"})
        self.assertNotIn("bold", style)
        widths = re.findall(r"(?<![-\w])(?:min-|max-)?width:\s*(\d+)px", re.sub(r"@media \([^)]*\)", "", style))
        self.assertTrue(widths)
        for value in widths:
            self.assertLessEqual(int(value), 375)
        rules = css_rules(text)
        for selector in (".tick", "summary"):
            self.assertIn("width:44px", rules[selector].split(";"))
            self.assertIn("height:44px", rules[selector].split(";"))
        self.assertIn("min-height:44px", rules[".primary"])
        for selector in (".lists a", ".seg a", ".chip", ".areas label", ".flash button"):
            height = re.search(r"min-height:(\d+)px", rules[selector])
            self.assertGreaterEqual(int(height.group(1)), 32, selector)
        self.assertEqual(style.count("--accent:"), 2)  # one accent per scheme
        self.assertIn("prefers-color-scheme: dark", style)
        self.assertIn("position:fixed", rules[".dock"])
        self.assertIn("safe-area-inset-bottom", rules[".dock"])
        self.assertRegex(rules[".panel"], r"padding:[^;]* 200px")  # the last task is never under the bar
        self.assertIn("grid-template-columns:44px 1fr 44px", rules[".task"])
        # the open menu uses the whole row, and the person field gets room (it was ~90px wide in a board column)
        self.assertIn("grid-column:1/-1", rules["details[open]"])
        self.assertIn("flex-wrap:wrap", rules[".wait"])
        self.assertIn("flex:1 1 180px", rules[".wait input"])


def css_rules(page: str) -> dict[str, str]:
    """The declarations of each top-level rule of the page's stylesheet, by selector (the last one wins). At-rules
    (@media, @supports, @keyframes, @view-transition) and everything nested in them are skipped."""
    style = re.search(r"<style>(.*)</style>", page, re.S).group(1)
    rules, depth, start, selector = {}, 0, 0, ""
    for i, c in enumerate(style):
        if c == "{":
            if depth == 0:
                selector, start = style[start:i].strip(), i + 1
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                if not selector.startswith("@"):
                    for s in selector.split(","):
                        rules[s.strip()] = style[start:i]
                start = i + 1
    return rules


class LayoutTests(DashboardTestCase):
    def test_the_dock_comes_after_the_tasks_and_holds_the_add_form_and_the_flash(self):
        for i in range(25):
            self.add(f"Aufgabe {i} " + "xyz"[i % 3] * (i + 1))
        p = self.page()
        dock = p.find("div", "dock")
        self.assertEqual(len(dock), 1)
        dock = dock[0]
        self.assertEqual(p.find("div", "flash"), [])
        self.assertLess(p.find("ul", "tasks")[0], dock)
        self.assertLess(p.find("nav", "pages")[0], dock)
        main = p.find("main")[0]
        self.assertNotIn(main, p.nodes[dock]["parents"])
        add, = [f for f in p.forms if f["action"] == f"/{TOKEN}/neu" and dock in p.nodes[f["node"]]["parents"]]
        self.assertNotIn("liste", add["fields"])  # the capture bar goes to the Eingang
        title = [i for i in p.find("input", inside=dock) if p.nodes[i]["attrs"].get("name") == "titel"]
        self.assertEqual(p.nodes[title[0]]["attrs"]["placeholder"], "Neue Aufgabe")
        radios = [p.nodes[i]["parents"][-1] for i in p.find("input", inside=dock)
                  if p.nodes[i]["attrs"].get("type") == "radio"]
        self.assertEqual([p.nodes[i]["tag"] for i in radios], ["label"] * 3)
        fieldset, = p.find("fieldset", "areas", inside=dock)
        self.assertTrue(all(fieldset in p.nodes[i]["parents"] for i in radios))
        self.assertEqual([p.nodes[i]["text"] for i in radios], ["Automatisch", "Privat", "Beruflich"])
        form, button = p.form_with("Erfassen")
        self.assertIs(form, add)
        self.assertEqual(button["class"], "primary")

        t = self.store.list().items[0]
        p = self.follow(self.post(f"aufgabe/{t.id}/liste", {"ziel": "erledigt"}))
        flash, = p.find("div", "flash")
        self.assertIn(p.find("div", "dock")[0], p.nodes[flash]["parents"])
        undo, _ = p.form_with("Rückgängig")
        self.assertIn(flash, p.nodes[undo["node"]]["parents"])
        add, _ = p.form_with("Erfassen")
        self.assertLess(flash, add["node"])
        self.assertNotIn(flash, p.nodes[add["node"]]["parents"])

    def test_a_duplicate_note_offers_its_button_in_the_dock(self):
        self.add("Brille abholen")
        p = self.follow(self.post("neu", {"titel": "brille abholen!"}))
        form, _ = p.form_with("Trotzdem anlegen")
        self.assertIn(p.find("div", "dock")[0], p.nodes[form["node"]]["parents"])

    def test_one_tick_per_row_and_the_rest_in_its_details(self):
        self.add("Brille abholen")
        self.add("Angebot", list="naechste")
        self.add("Unterlagen", list="warten", person="Frau Kern")
        self.add("Segeln lernen", list="irgendwann", note="vielleicht")
        for liste in ("", "naechste", "warten", "irgendwann"):
            with self.subTest(liste=liste):
                p = self.page(liste)
                rows = p.find("li", "task", inside=self.panel(p, liste or "eingang"))
                self.assertEqual(len(rows), 1)
                row = rows[0]
                details, = p.find("details", inside=row)
                forms = [f for f in p.forms if row in p.nodes[f["node"]]["parents"]]
                outside = [f for f in forms if details not in p.nodes[f["node"]]["parents"]]
                self.assertEqual(len(outside), 1)
                tick, = outside[0]["buttons"]
                self.assertEqual((tick["class"], tick["name"], tick["value"], tick["aria-label"]),
                                 ("tick", "ziel", "erledigt", "Erledigt"))
                self.assertEqual(outside[0]["method"], "post")
                self.assertTrue(len(forms) >= 3)
                summary, = p.find("summary", inside=details)
                self.assertEqual((p.nodes[summary]["attrs"].get("aria-label"), p.nodes[summary]["text"]),
                                 ("Mehr", "⋯"))
                menu, = p.find("div", "menu", inside=details)
                for f in forms:
                    if f is not outside[0]:
                        self.assertIn(menu, p.nodes[f["node"]]["parents"])
                captions = [p.nodes[i]["text"] for i in p.find("p", inside=menu)]
                expected = ["Verschieben nach", "Bereich", "Bearbeiten"] if liste == "warten" else \
                    ["Verschieben nach", "Warten auf", "Bereich", "Bearbeiten"]
                self.assertEqual(captions, expected)
                body, = p.find("div", "body", inside=row)
                self.assertEqual([c for n in p.find("p", inside=body) for c in p.nodes[n]["class"]][:2],
                                 ["title", "meta"])

    def test_the_done_list_has_no_tick_button(self):
        self.store.done(self.add("Brille abholen").id, source="cli")
        self.store.done(self.add("Paket holen").id, source="cli")
        p = self.page("erledigt")
        rows = p.find("li", "task")
        self.assertEqual(len(rows), 2)
        buttons = [b for f in p.forms for b in f["buttons"]]
        self.assertFalse([b for b in buttons if "tick" in (b["class"] or "").split()])
        self.assertFalse([b for b in buttons if b["value"] == "erledigt"])
        for row in rows:
            done, = p.find("span", "tick", inside=row)
            self.assertIn("done", p.nodes[done]["class"])
            self.assertEqual(p.find("button", inside=done), [])

    def test_header_filter_and_list_switcher(self):
        self.add("Brille abholen")
        self.add("Angebot", list="naechste", area="beruflich", area_reason="gesagt")
        self.add("Rechnung", list="naechste")
        p = self.page("naechste")
        self.assertEqual(p.nodes[p.find("h1")[0]]["class"], {"sr"})  # one h1 for the page, for screen readers
        panel = self.panel(p, "naechste")
        h2, = p.find("h2", inside=panel)
        count, = p.find("span", "n", inside=h2)
        self.assertEqual((p.nodes[h2]["text"], p.nodes[count]["text"]), ("Nächste Schritte2", "2"))
        self.assertEqual(p.nodes[p.find("h2", inside=self.panel(p, "irgendwann"))[0]]["text"],
                         "Irgendwann/Vielleicht0")
        seg, = p.find("nav", "seg", inside=panel)
        head, = p.find("header", "head", inside=panel)
        self.assertIn(head, p.nodes[seg]["parents"])
        links = p.find("a", inside=seg)
        self.assertEqual([p.nodes[i]["text"] for i in links], ["Alle", "Privat", "Beruflich"])
        self.assertEqual([p.nodes[i]["attrs"]["href"] for i in links],
                         [f"/{TOKEN}/naechste#l-naechste", f"/{TOKEN}/naechste?bereich=privat#l-naechste",
                          f"/{TOKEN}/naechste?bereich=beruflich#l-naechste"])
        self.assertEqual([p.nodes[i]["text"] for i in links if p.nodes[i]["attrs"].get("aria-current") == "page"],
                         ["Alle"])
        lists, = p.find("nav", "lists")
        chips = p.find("a", inside=lists)
        self.assertEqual([p.nodes[i]["text"] for i in chips],
                         ["Eingang 1", "Nächste Schritte 2", "Warten auf 0", "Irgendwann 0", "Erledigt 0"])
        self.assertEqual([p.nodes[i]["attrs"]["href"] for i in chips],
                         ["#l-eingang", "#l-naechste", "#l-warten", "#l-irgendwann", "#l-erledigt"])
        pager, = p.find("div", "pager")
        self.assertLess(lists, pager)
        self.assertEqual([p.nodes[i]["attrs"]["id"] for i in p.find("section", "panel", inside=pager)],
                         ["l-eingang", "l-naechste", "l-warten", "l-irgendwann", "l-erledigt"])
        work = self.page("naechste?bereich=beruflich")
        panel = self.panel(work, "naechste")
        h2, = work.find("h2", inside=panel)
        self.assertEqual(work.nodes[work.find("span", "n", inside=h2)[0]]["text"], "1")
        seg, = work.find("nav", "seg", inside=panel)
        self.assertEqual([work.nodes[i]["text"] for i in work.find("a", inside=seg)
                          if work.nodes[i]["attrs"].get("aria-current") == "page"], ["Beruflich"])

    def test_empty_states(self):
        texts = {"": "Eingang ist leer", "naechste": "Keine nächsten Schritte", "warten": "Du wartest auf niemanden",
                 "irgendwann": "Nichts für irgendwann", "erledigt": "In den letzten 30 Tagen nichts erledigt"}
        for liste, text in texts.items():
            with self.subTest(liste=liste):
                p = self.page(liste)
                panel = self.panel(p, liste or "eingang")
                empty, = p.find("p", "empty", inside=panel)
                self.assertEqual(p.nodes[empty]["text"], text)
                self.assertFalse(text.endswith("."))
                self.assertEqual(p.find("ul", "tasks"), [])

    def test_no_style_attribute_with_and_without_a_flash(self):
        t = self.add("Brille abholen", note="Notiz")
        self.add("Unterlagen", list="warten", person="Frau Kern")
        pages = [self.get(liste) for liste in ("", "naechste", "warten", "irgendwann", "erledigt")]
        pages.append(self.http("GET", self.post(f"aufgabe/{t.id}/liste", {"ziel": "erledigt"}).headers["location"]))
        pages.append(self.http("GET", self.post("neu", {"titel": " "}).headers["location"]))
        for r in pages:
            p = self.parse(r)
            for tag, attrs in p.elements:
                self.assertNotIn("style", dict(attrs), tag)
        self.assertEqual(len(self.parse(pages[-2]).find("div", "flash")), 1)


class HeaderCssTests(DashboardTestCase):
    def test_the_area_filter_keeps_its_place_on_every_list(self):
        # Seen on an iPhone: with a short list name the filter sat next to the title, with a long one it wrapped
        # below, so it jumped when switching lists. The title is one line and the filter always its own row.
        style = re.search(r"<style>(.*)</style>", self.get().body.decode(), re.S).group(1)
        head = re.search(r"\.head\{([^}]*)\}", style).group(1)
        h1 = re.search(r"(?<![\w.-])h2\{([^}]*)\}", style).group(1)
        self.assertIn("flex-direction:column", head)
        self.assertNotIn("flex-wrap", head)
        self.assertIn("white-space:nowrap", h1)
        self.assertIn("text-overflow:ellipsis", h1)


class MotionTests(DashboardTestCase):
    """Swiping between the lists, the struck-through tick, the fresh row and the transitions: all without script."""

    def test_a_tick_shows_the_task_once_more_struck_through_in_its_old_place(self):
        older = self.add("Fahrrad putzen")
        task = self.add("Brille <b>abholen</b>")
        newer = self.add("Paket holen")
        p = self.follow(self.post(f"aufgabe/{task.id}/liste", {"ziel": "erledigt", "zurueck_liste": "eingang"}))
        inbox = self.panel(p, "eingang")
        rows = p.find("li", "task", inside=inbox)
        leaving = [i for i in rows if "leaving" in p.nodes[i]["class"]]
        self.assertEqual(len(leaving), 1)
        row = leaving[0]
        self.assertEqual(p.nodes[row]["class"], {"task", "leaving", "erledigt"})
        self.assertEqual(p.nodes[row]["attrs"].get("aria-hidden"), "true")
        self.assertIn("Brille <b>abholen</b>", p.nodes[row]["text"])  # escaped: text, not an element
        self.assertEqual(p.find("b"), [])
        self.assertEqual([f for f in p.forms if row in p.nodes[f["node"]]["parents"]], [])  # nothing to press
        order = [p.nodes[i]["text"] for i in rows]
        self.assertEqual([o.split("privat")[0] for o in order],
                         ["Paket holen", "Brille <b>abholen</b>", "Fahrrad putzen"])  # in its old place
        self.assertIn("Brille <b>abholen</b>", p.nodes[self.panel(p, "erledigt")]["text"])
        self.assertEqual(self.store.get(task.id).list, "erledigt")
        again = self.page()  # the note is used up: no leaving row any more
        self.assertEqual([i for i in again.find("li", "task") if "leaving" in again.nodes[i]["class"]], [])
        self.assertTrue(older and newer)

    def test_a_drop_fades_without_strike(self):
        task = self.add("Steuer machen", list="naechste")
        p = self.follow(self.post(f"aufgabe/{task.id}/liste", {"ziel": "verworfen", "zurueck_liste": "naechste"}))
        row, = [i for i in p.find("li", "task", inside=self.panel(p, "naechste")) if "leaving" in p.nodes[i]["class"]]
        self.assertEqual(p.nodes[row]["class"], {"task", "leaving", "verworfen"})

    def test_a_move_between_open_lists_leaves_no_ghost(self):
        task = self.add("Brille abholen")
        p = self.follow(self.post(f"aufgabe/{task.id}/liste", {"ziel": "naechste", "zurueck_liste": "eingang"}))
        self.assertEqual([i for i in p.find("li", "task") if "leaving" in p.nodes[i]["class"]], [])
        self.assertIn("Brille abholen", p.nodes[self.panel(p, "naechste")]["text"])

    def test_a_new_task_is_fresh_once(self):
        self.add("Alt")
        p = self.follow(self.post("neu", {"titel": "Neu", "zurueck_liste": "eingang"}))
        fresh = [i for i in p.find("li", "task") if "fresh" in p.nodes[i]["class"]]
        self.assertEqual(len(fresh), 1)
        self.assertIn("Neu", p.nodes[fresh[0]]["text"])
        self.assertIn(fresh[0], p.find("li", "task", inside=self.panel(p, "eingang")))
        again = self.page()
        self.assertEqual([i for i in again.find("li", "task") if "fresh" in again.nodes[i]["class"]], [])

    def test_the_page_number_belongs_to_the_list_in_the_address(self):
        for i in range(25):
            self.add(f"Aufgabe {i} " + "xyz"[i % 3] * (i + 1))
            self.add(f"Schritt {i} " + "uvw"[i % 3] * (i + 1), list="naechste")
        p = self.page("naechste?seite=2")
        self.assertIn("Seite 2 von 2", p.nodes[self.panel(p, "naechste")]["text"])
        self.assertEqual(len(p.find("li", "task", inside=self.panel(p, "naechste"))), 5)
        self.assertIn("Seite 1 von 2", p.nodes[self.panel(p, "eingang")]["text"])
        self.assertEqual(len(p.find("li", "task", inside=self.panel(p, "eingang"))), 20)

    def test_a_tick_on_page_two_animates_there(self):
        tasks = [self.add(f"Aufgabe {i} " + "xyz"[i % 3] * (i + 1)) for i in range(25)]
        oldest = tasks[0]  # newest first: the oldest is on page 2
        p = self.follow(self.post(f"aufgabe/{oldest.id}/liste",
                                  {"ziel": "erledigt", "zurueck_liste": "eingang", "zurueck_seite": "2"}))
        self.assertIn("Seite 2 von 2", p.nodes[self.panel(p, "eingang")]["text"])
        leaving = p.find("li", "leaving", inside=self.panel(p, "eingang"))
        self.assertEqual(len(leaving), 1)
        self.assertIn("Aufgabe 0", p.nodes[leaving[0]]["text"])

    def test_ticking_the_last_task_shows_the_empty_list_after_it_folds(self):
        task = self.add("Einzige Aufgabe")
        p = self.follow(self.post(f"aufgabe/{task.id}/liste", {"ziel": "erledigt", "zurueck_liste": "eingang"}))
        inbox = self.panel(p, "eingang")
        empty, = p.find("p", "empty", inside=inbox)
        self.assertEqual(p.nodes[empty]["class"], {"empty", "late"})
        self.assertEqual(p.nodes[empty]["text"], "Eingang ist leer")
        self.assertEqual(len(p.find("li", "leaving", inside=inbox)), 1)
        again = self.page()
        empty, = again.find("p", "empty", inside=self.panel(again, "eingang"))
        self.assertEqual(again.nodes[empty]["class"], {"empty"})  # on the next load without delay

    def test_the_chip_of_the_list_in_the_address_is_marked(self):
        p = self.page("warten")
        lists, = p.find("nav", "lists")
        marked = [p.nodes[i]["text"] for i in p.find("a", inside=lists) if "here" in p.nodes[i]["class"]]
        self.assertEqual(marked, ["Warten auf 0"])
        self.assertEqual([i for i in p.find("a", inside=lists) if p.nodes[i]["attrs"].get("aria-current")], [])

    def test_redirects_land_on_the_panel_the_form_came_from(self):
        task = self.add("Angebot", list="warten", person="Frau Kern")
        r = self.post(f"aufgabe/{task.id}/liste", {"ziel": "naechste", "zurueck_liste": "warten"})
        self.assertTrue(r.headers["location"].endswith("#l-warten"), r.headers["location"])
        r = self.post("neu", {"titel": "Neu"})
        self.assertTrue(r.headers["location"].endswith("#l-eingang"), r.headers["location"])
        p = self.page("warten")
        form, _ = p.form_with("Erfassen")
        self.assertEqual(form["fields"]["zurueck_liste"], "eingang")  # new tasks go to the Eingang: so does the page

    def test_a_board_on_wide_screens(self):
        # On a desktop the lists stand side by side as columns (like a board); the page scrolls sideways when they
        # do not fit, and the chips are not needed. Phones keep the swipeable pager.
        style = re.search(r"<style>(.*)</style>", self.get().body.decode(), re.S).group(1)
        board = re.search(r"@media \(min-width:900px\)\{(.*?\})\}", style, re.S).group(1)
        self.assertIn(".lists{display:none}", board)
        self.assertIn("scroll-snap-type:none", board)
        self.assertIn("flex:1 0 260px", board)
        self.assertIn("scrollbar-width:thin", board)  # with a mouse the board must show it can scroll
        self.assertIn("max-width:none", board)  # main may use the whole width
        self.assertNotIn("overflow-x:hidden", board)
        self.assertIn("overflow-x:auto", css_rules(self.get().body.decode())[".pager"])

    def test_the_motion_css(self):
        text = self.get().body.decode()
        style = re.search(r"<style>(.*)</style>", text, re.S).group(1)
        rules = css_rules(text)
        self.assertIn("scroll-snap-type:x mandatory", rules[".pager"])
        self.assertIn("overflow-x:auto", rules[".pager"])
        # no smooth scrolling: a redirect that ends in #l-naechste must land there, not slide over from Eingang
        self.assertNotIn("scroll-behavior:smooth", style)
        self.assertIn("scroll-snap-align:start", rules[".panel"])
        self.assertIn("flex:0 0 100%", rules[".panel"])
        # a swipe works anywhere below the entries: the pager reaches the bottom edge, every panel fills it, and
        # the room for the capture bar is inside the panels (not under the pager, where nothing could be swiped)
        self.assertIn("align-items:stretch", rules[".pager"])
        self.assertIn("min-height:calc(100dvh", rules[".pager"])
        self.assertRegex(rules[".panel"], r"padding:16px 16px 200px")
        self.assertIn("position:sticky", rules[".lists"])
        self.assertIn("@view-transition{navigation:auto}", style)
        self.assertIn("view-transition-name:dock", rules[".dock"])
        self.assertIn("@supports (animation-timeline:scroll())", style)
        blocks = re.findall(r"@media \(prefers-reduced-motion:reduce\)\{(.*?\})\}", style)
        self.assertEqual(len(blocks), 2)
        reduced, transitions = blocks
        self.assertIn("*:not(.lists a){animation:none!important;transition:none!important}", reduced)
        self.assertIn(".leaving{display:none}", reduced)  # without the fold it must not stay on screen
        self.assertNotIn("view-transition", reduced)  # older Safari drops a selector list with unknown pseudos
        self.assertIn("::view-transition-group(*)", transitions)
        self.assertIn("background:var(--text)", rules[".lists a.here"])
        # the chip row follows the swipe, so the chip of the rightmost list is on screen when its panel is
        supports = style[style.index("@supports (animation-timeline:scroll())"):]
        self.assertIn(".track{animation:track linear both;animation-timeline:--pager}", supports)
        self.assertIn(".lists{overflow:hidden;container-type:inline-size}", supports)
        self.assertIn("@keyframes track{to{transform:translateX(min(0px,calc(100cqw - 100%)))}}", style)
        self.assertIn("width:max-content", rules[".track"])
        easings = set(re.findall(r"cubic-bezier\([^)]*\)", style))
        self.assertEqual(easings, {"cubic-bezier(.22,1,.36,1)"})  # one easing for all motion
        for name in ("ease-in", "ease-out", "ease-in-out", "transition:all", "animate-pulse"):
            self.assertNotIn(name, style)
        transitions = [int(d) for d in re.findall(r"transition:[^;}]*?(\d+)ms", style)]
        self.assertTrue(transitions)
        self.assertLessEqual(max(transitions), 220)  # presses and hovers: quick
        animations = dict(re.findall(r"animation:(\w+) (\d+)ms", style))
        self.assertEqual(set(animations), {"rise", "fresh", "leave", "fill", "strike"})
        for name, ms in animations.items():
            if name != "fresh":  # the highlight of a new row fades slowly on purpose (colour only)
                self.assertLessEqual(int(ms), 400, name)


class LogTests(DashboardTestCase):
    def test_the_log_has_no_token_task_text_login_or_origin(self):
        self.make(login=LOGIN, origin=PHONE)
        who = {"Tailscale-User-Login": LOGIN, "Origin": PHONE}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.post("neu", {"titel": "GEHEIM-TITEL"}, **who)
            self.post("neu", {"titel": "geheim titel"}, **who)
            t = self.store.list().items[0]
            self.post(f"aufgabe/{t.id}/liste", {"ziel": "warten", "person": "GEHEIM-PERSON"}, **who)
            self.get("warten", **who)
            self.get("?bereich=beruflich", **who)
            self.get("manifest.webmanifest", **who)
            self.get("icon-192.png", **who)
            self.get(**{"Tailscale-User-Login": "fremd@example.com"})
            self.post("neu", {"titel": "GEHEIM"}, **{"Tailscale-User-Login": LOGIN, "Origin": "https://evil"})
            self.http("GET", f"/{TOKEN[:-1]}/")
            self.http("GET", f"/{TOKEN}/nope?q=GEHEIM", headers=who)
            self.http("PUT", f"/{TOKEN}/", headers=who)
        log = self.log.getvalue()
        self.assertEqual(len(log.splitlines()), 12)
        for line in log.splitlines():
            self.assertRegex(line, r"^dashboard page=[a-z-]+ status=\d{3}$")
        everything = log + out.getvalue() + err.getvalue()
        for secret in (TOKEN, TOKEN[:-1], "GEHEIM", "geheim", LOGIN, "merlin.example", "fremd", "evil"):
            self.assertNotIn(secret, everything)
        self.assertIn("dashboard page=neu status=303", log)
        self.assertIn("dashboard page=- status=404", log)
        self.assertIn("dashboard page=neu status=403", log)


class ThreadTests(DashboardTestCase):
    def test_two_adds_of_the_same_title_at_once_create_one_task(self):
        barrier = threading.Barrier(2)
        results = []

        def run():
            barrier.wait()
            results.append(self.post("neu", {"titel": "Brille abholen"}))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([r.status for r in results], [303, 303])
        self.assertEqual(self.store.counts()["eingang"], 1)
        notes = sorted(self.follow(r).text for r in results)
        self.assertEqual(sum("schon da: #1 Brille abholen (Eingang)" in n for n in notes), 1)
        self.assertEqual(sum("Angelegt in Eingang: Brille abholen" in n for n in notes), 1)



class EditTests(DashboardTestCase):
    """Changing the title and the description from the "⋯" menu; addresses in a description become links."""

    def edit_form(self, p: Html, task_id: int) -> dict:
        form, = [f for f in p.forms if f["action"] == f"/{TOKEN}/aufgabe/{task_id}/text"]
        return form

    def test_the_menu_holds_the_title_and_the_description(self):
        task = self.add("Brille <abholen>", note="Optiker \"Müller\"")
        p = self.page()
        form = self.edit_form(p, task.id)
        self.assertEqual(form["fields"]["titel"], "Brille <abholen>")
        area, = [i for i in p.find("textarea") if p.nodes[form["node"]] and form["node"] in p.nodes[i]["parents"]]
        self.assertEqual(p.nodes[area]["text"], 'Optiker "Müller"')
        self.assertEqual(p.nodes[area]["attrs"]["maxlength"], "2000")
        self.assertIn("Speichern", [b["label"] for b in form["buttons"]])

    def test_saving_changes_title_and_description_and_records_it(self):
        task = self.add("Brille abholen")
        p = self.follow(self.post(f"aufgabe/{task.id}/text", {
            "titel": "Brille beim Optiker abholen", "notiz": "Zeile 1\r\nhttps://example.com/b", "zurueck_liste": "eingang"}))
        saved = self.store.get(task.id)
        self.assertEqual((saved.title, saved.note), ("Brille beim Optiker abholen", "Zeile 1\nhttps://example.com/b"))
        self.assertIn("„Brille beim Optiker abholen“ gespeichert", p.text)
        self.assertEqual({e.field for e in self.store.history(task.id) if e.source == "dashboard"}, {"title", "note"})
        self.follow(self.post(f"aufgabe/{task.id}/text", {"titel": "Brille beim Optiker abholen", "notiz": ""}))
        self.assertIsNone(self.store.get(task.id).note)  # an empty description removes it

    def test_a_title_like_another_open_task_asks_first(self):
        self.add("Steuer machen")
        task = self.add("Brille abholen")
        p = self.follow(self.post(f"aufgabe/{task.id}/text", {"titel": "Steuer machen!", "notiz": "bis Mai"}))
        self.assertIn("schon da: #1 Steuer machen", p.text)
        self.assertEqual(self.store.get(task.id).title, "Brille abholen")
        p = self.follow(self.submit(p, "Trotzdem speichern"))
        self.assertEqual((self.store.get(task.id).title, self.store.get(task.id).note), ("Steuer machen!", "bis Mai"))

    def test_refusals_come_back_as_a_note(self):
        task = self.add("Brille abholen")
        for fields, text in (({"titel": "", "notiz": ""}, "Titel"), ({"titel": "Brille abholen", "notiz": "x" * 2001},
                             "zu lang"), ({"titel": "Brille abholen", "notiz": ""}, "Nichts geändert")):
            with self.subTest(fields=list(fields)):
                self.assertIn(text, self.follow(self.post(f"aufgabe/{task.id}/text", fields)).text)
        self.assertEqual(self.post("aufgabe/x/text", {"titel": "a"}).status, 404)

    def test_addresses_in_a_description_become_safe_links(self):
        self.add("Lesen", note='Siehe https://example.com/a?b=1&c=2. Und "javascript:alert(1)" '
                               'oder https://x.example/<b>bold</b> (http://y.example/p)')
        p = self.page()
        links = [p.nodes[i]["attrs"] for i in p.find("a") if "note" in {c for j in p.nodes[i]["parents"]
                                                                        for c in p.nodes[j]["class"]}]
        self.assertEqual([a["href"] for a in links],
                         ["https://example.com/a?b=1&c=2", "https://x.example/", "http://y.example/p"])
        for a in links:
            self.assertEqual((a["target"], a["rel"]), ("_blank", "noopener noreferrer"))
        self.assertEqual(p.find("b"), [])  # the rest stays text
        self.assertIn("javascript:alert(1)", p.text)


if __name__ == "__main__":
    unittest.main()
