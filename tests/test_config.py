"""The [areas] section of the config."""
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


if __name__ == "__main__":
    unittest.main()
