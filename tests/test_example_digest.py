"""examples/desk-digest.py, the script Hermes cron runs: the kind from its name, the config, printing, the atomic
Markdown file and the one German line on any error. A fake fetch stands in for HTTP; no socket is opened."""
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "examples" / "desk-digest.py"
spec = importlib.util.spec_from_file_location("desk_digest", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)

TOKEN = "t" * 40
FAILED = "Der Überblick vom Schreibtisch konnte nicht abgerufen werden.\n"


class FakeFetch:
    def __init__(self, text="Guten Morgen! Heute ist Donnerstag.\n", error=None):
        self.text, self.error, self.calls = text, error, []

    def __call__(self, url, token, timeout):
        self.calls.append((url, token, timeout))
        if self.error is not None:
            raise self.error
        return self.text


class ScriptTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.notes = self.dir / "notes"
        self.notes.mkdir()
        self.target = self.notes / "Aufgaben.md"
        self.config = self.dir / "digest.toml"
        self.write_config()

    def write_config(self, url="http://127.0.0.1:8773", token=TOKEN, markdown_path=None):
        lines = [f'url = "{url}"', f'token = "{token}"',
                 f'markdown_path = "{markdown_path or self.target}"']
        self.config.write_text("\n".join(lines) + "\n")

    def run_script(self, name, fetch=None, config=None):
        out = io.StringIO()
        fetch = fetch or FakeFetch()
        code = script.main(f"/home/x/.hermes/scripts/{name}", config or self.config, fetch, out)
        return code, out.getvalue(), fetch

    def test_the_kind_comes_from_the_name(self):
        for kind in ("morning", "evening", "weekly"):
            with self.subTest(kind=kind):
                fetch = FakeFetch(f"Text {kind}\nZeile 2")
                code, out, _ = self.run_script(f"desk-{kind}.py", fetch)
                self.assertEqual((code, out), (0, f"Text {kind}\nZeile 2\n"))
                self.assertEqual(fetch.calls, [(f"http://127.0.0.1:8773/digest/{kind}", TOKEN, script.TIMEOUT)])

    def test_markdown_is_written_atomically_and_nothing_printed(self):
        self.target.write_text("alt")
        code, out, fetch = self.run_script("desk-markdown.py", FakeFetch("> Erzeugt von merlin-desk\n# Aufgaben\n"))
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(fetch.calls[0][0], "http://127.0.0.1:8773/digest/markdown")
        self.assertEqual(self.target.read_text(), "> Erzeugt von merlin-desk\n# Aufgaben\n")
        self.assertEqual(os.listdir(self.notes), ["Aufgaben.md"])

    def test_a_slash_at_the_end_of_the_url_and_other_loopback_names(self):
        for url in ("http://localhost:8773/", "http://[::1]:8773"):
            with self.subTest(url=url):
                self.write_config(url=url)
                code, _, fetch = self.run_script("desk-evening.py")
                self.assertEqual(code, 0)
                self.assertEqual(fetch.calls[0][0], f"{url.rstrip('/')}/digest/evening")

    def assert_failed(self, code, out):
        self.assertEqual((code, out), (1, FAILED))
        self.assertNotIn(TOKEN, out)

    def test_every_error_is_one_german_line(self):
        self.assert_failed(*self.run_script("desk-morning.py", FakeFetch(error=OSError(f"boom {TOKEN}")))[:2])
        for name in ("desk-digest.py", "desk-foo.py", "morning.py", "desk-morning.sh"):
            with self.subTest(name=name):
                code, out, fetch = self.run_script(name)
                self.assert_failed(code, out)
                self.assertEqual(fetch.calls, [])
        self.assert_failed(*self.run_script("desk-morning.py", config=self.dir / "missing.toml")[:2])
        self.config.write_text("url = [\n")
        self.assert_failed(*self.run_script("desk-morning.py")[:2])
        self.config.write_text('url = "http://127.0.0.1:8773"\n')
        self.assert_failed(*self.run_script("desk-morning.py")[:2])
        for url in ("https://127.0.0.1:8773", "http://example.com:8773", "http://127.0.0.1", "http://10.0.0.1:8773",
                    "http://127.0.0.1:8773/mcp", "http://u:p@127.0.0.1:8773", "http://127.0.0.1.evil:8773"):
            with self.subTest(url=url):
                self.write_config(url=url)
                code, out, fetch = self.run_script("desk-weekly.py")
                self.assert_failed(code, out)
                self.assertEqual(fetch.calls, [])

    def test_an_unwritable_target_leaves_no_temp_file(self):
        self.target.write_text("alt")
        with mock.patch.object(script.os, "replace", side_effect=PermissionError("denied")):
            self.assert_failed(*self.run_script("desk-markdown.py")[:2])
        self.assertEqual(os.listdir(self.notes), ["Aufgaben.md"])
        self.assertEqual(self.target.read_text(), "alt")
        self.write_config(markdown_path=str(self.dir / "missing" / "Aufgaben.md"))
        self.assert_failed(*self.run_script("desk-markdown.py")[:2])

    def test_the_default_fetch_uses_no_proxy(self):
        response = mock.MagicMock(status=200)
        response.read.return_value = "Hallo".encode()
        response.__enter__.return_value = response
        with mock.patch.object(script.urllib.request, "build_opener") as build:
            build.return_value.open.return_value = response
            text = script.fetch("http://127.0.0.1:8773/digest/morning", TOKEN, 5)
        self.assertEqual(text, "Hallo")
        (handler,), _ = build.call_args
        self.assertIsInstance(handler, script.urllib.request.ProxyHandler)
        self.assertEqual(handler.proxies, {})
        (request,), kw = build.return_value.open.call_args
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(kw, {"timeout": 5})


if __name__ == "__main__":
    unittest.main()
