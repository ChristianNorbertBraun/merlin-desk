"""The [areas] and [dashboard] sections of the config, and the dashboard token file."""
import os
import stat
import tempfile
import unittest
from pathlib import Path

from merlin_desk import config
from merlin_desk.config import AreaConfig


class AreasTests(unittest.TestCase):
    def load(self, text: str | None) -> AreaConfig:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            if text is not None:
                path.write_text(text)
            return config.load_areas(path)

    def test_defaults_without_file_or_section(self):
        self.assertEqual(self.load(None), AreaConfig(("privat", "beruflich"), "privat"))
        self.assertEqual(self.load('[update]\nrepo = "o/r"\n'), AreaConfig(("privat", "beruflich"), "privat"))

    def test_custom_names_and_default(self):
        self.assertEqual(self.load('[areas]\nnames = ["familie", "verein-1"]\ndefault = "verein-1"\n'),
                         AreaConfig(("familie", "verein-1"), "verein-1"))

    def test_missing_default_is_the_first_name(self):
        self.assertEqual(self.load('[areas]\nnames = ["beruflich", "privat"]\n').default, "beruflich")

    def test_missing_names_are_the_defaults(self):
        self.assertEqual(self.load('[areas]\ndefault = "beruflich"\n'),
                         AreaConfig(("privat", "beruflich"), "beruflich"))

    def test_bad_sections(self):
        for bad in ['areas = 1\n', '[areas]\nnames = []\n', '[areas]\nnames = "privat"\n',
                    '[areas]\nnames = ["Privat"]\n', '[areas]\nnames = ["privat", "privat"]\n',
                    '[areas]\nnames = [1]\n', '[areas]\nnames = ["a b"]\n', '[areas]\ndefault = "verein"\n',
                    '[areas]\nnames = ["privat"]\ndefault = 3\n']:
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(bad)


class DashboardTests(unittest.TestCase):
    def load(self, text: str, server: config.ServerConfig = config.ServerConfig()) -> config.DashboardConfig:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            path.write_text(text)
            return config.load_dashboard(path, server)

    def test_defaults_and_values(self):
        self.assertEqual(self.load(""), config.DashboardConfig(8774, None, None))
        self.assertEqual(self.load('[dashboard]\nport = 9100\nlogin = "owner@example.com"\n'),
                         config.DashboardConfig(9100, "owner@example.com", None))
        self.assertEqual(self.load("[dashboard]\nport = 8773\n", config.ServerConfig(9000)).port, 8773)

    def test_bad_values(self):
        for bad in ('port = "8774"', "port = true", "port = 80", "port = 70000", 'login = ""', "login = 1",
                    'login = "a b"', 'login = "a\\tb"', f'login = "{"x" * 201}"'):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(f"[dashboard]\n{bad}\n")
        with self.assertRaisesRegex(config.ConfigError, r"\[dashboard\] port must differ from \[server\] port"):
            self.load("[dashboard]\nport = 8773\n")
        with self.assertRaisesRegex(config.ConfigError, r"\[dashboard\] port must differ"):
            self.load("[dashboard]\nport = 9000\n", config.ServerConfig(9000))
        with self.assertRaises(config.ConfigError):
            self.load("dashboard = 1\n")

    def test_origin(self):
        for value, normalised in (("HTTPS://Merlin.Example.ts.net:8444/", "https://merlin.example.ts.net:8444"),
                                  ("https://x.ts.net:443", "https://x.ts.net"),
                                  ("http://x.ts.net:80", "http://x.ts.net"),
                                  ("http://x.ts.net:443", "http://x.ts.net:443"),
                                  ("https://x.ts.net", "https://x.ts.net")):
            with self.subTest(value=value):
                self.assertEqual(self.load(f'[dashboard]\norigin = "{value}"\n').origin, normalised)
        for bad in ("https://x.ts.net/a", "https://x.ts.net?a=1", "https://x.ts.net#a", "https://u@x.ts.net",
                    "ftp://x.ts.net", "https://", "https://x.ts.net:0", "https://x.ts.net:70000", "https://bär.net",
                    "", "x.ts.net", "null"):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    config.ConfigError, r"\[dashboard\] origin must be scheme://host\[:port\] without a path"):
                self.load(f'[dashboard]\norigin = "{bad}"\n')
        with self.assertRaises(config.ConfigError):
            self.load("[dashboard]\norigin = 1\n")

    def test_token_file(self):
        with tempfile.TemporaryDirectory() as d:
            paths = config.Paths(Path(d) / "conf", Path(d) / "state")
            token = paths.dashboard_token()
            self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")
            path = Path(d) / "conf" / "dashboard-token"
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(paths.dashboard_token(), token)
            self.assertEqual(paths.tokens(required=False), {})  # never taken for an MCP client
            path.write_text("short\n")
            with self.assertRaises(config.ConfigError):
                paths.dashboard_token()


if __name__ == "__main__":
    unittest.main()
