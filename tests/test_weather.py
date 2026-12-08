"""Tomorrow's weather: the Open-Meteo client, the [weather] config section and the line in the evening digest."""
import http.client
import io
import json
import tempfile
import unittest
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from merlin_desk import __main__ as cli, bridge, config, weather
from merlin_desk.config import AreaConfig
from merlin_desk.digest import MESSAGE_LIMIT, Digests, units
from merlin_desk.store import Store
from merlin_desk.weather import Forecast, Weather, WeatherError

# Monday 7 December 2026, 19:30 in Berlin
EVENING = datetime(2026, 12, 7, 18, 30, tzinfo=timezone.utc)
BERLIN = timezone(timedelta(hours=1))


def answer(day="2026-12-08", code=3, low=1.6, high=7.4, rain=40):
    return json.dumps({"daily": {"time": [day], "weather_code": [code], "temperature_2m_min": [low],
                                 "temperature_2m_max": [high], "precipitation_probability_max": [rain]}}).encode()


class FakeTransport:
    def __init__(self, status=200, body=None, fail=None):
        self.status, self.body, self.fail = status, answer() if body is None else body, fail
        self.urls = []

    def __call__(self, url, timeout):
        self.urls.append((url, timeout))
        if self.fail:
            raise self.fail
        return self.status, self.body


def berlin(transport, now=EVENING):
    return Weather("Berlin", 52.52, 13.41, "Europe/Berlin", transport=transport,
                   clock=lambda: now.astimezone(BERLIN))


class ForecastTests(unittest.TestCase):
    def test_the_request_and_the_text(self):
        fake = FakeTransport()
        forecast = berlin(fake).forecast(date(2026, 12, 8))
        self.assertEqual(forecast, Forecast(date(2026, 12, 8), 3, 1.6, 7.4, 40))
        self.assertEqual(forecast.text(), "bedeckt, 2 bis 7 °C, ☔ 40 %")
        self.assertEqual(forecast.emoji(), "☁️")
        [(url, timeout)] = fake.urls
        self.assertEqual(timeout, weather.TIMEOUT)
        parts = urllib.parse.urlsplit(url)
        self.assertEqual((parts.scheme, parts.hostname, parts.path), ("https", "api.open-meteo.com", "/v1/forecast"))
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        self.assertEqual(query, {"latitude": "52.52", "longitude": "13.41", "timezone": "Europe/Berlin",
                                 "daily": "weather_code,temperature_2m_min,temperature_2m_max,"
                                          "precipitation_probability_max",
                                 "start_date": "2026-12-08", "end_date": "2026-12-08"})

    def test_texts_without_some_values(self):
        self.assertEqual(Forecast(date(2026, 12, 8), 71, -3.4, -0.6, None).text(), "leichter Schneefall, -3 bis -1 °C")
        self.assertEqual(Forecast(date(2026, 12, 8), None, 4.2, 4.4, 0).text(), "4 °C, ☔ 0 %")
        self.assertEqual(Forecast(date(2026, 12, 8), 42, 1, 2, 5).text(), "1 bis 2 °C, ☔ 5 %")
        fake = FakeTransport(body=answer(code=None, rain=None))
        self.assertEqual(berlin(fake).forecast(date(2026, 12, 8)).text(), "2 bis 7 °C")

    def test_every_known_code_has_an_emoji_and_an_unknown_one_a_neutral_one(self):
        day = date(2026, 12, 8)
        for code in weather.CODES:
            with self.subTest(code=code):
                self.assertNotEqual(Forecast(day, code, 1, 2, None).emoji(), weather.UNKNOWN)
        self.assertEqual([Forecast(day, c, 1, 2, None).emoji() for c in (0, 2, 48, 55, 65, 77, 81, 86, 99)],
                         ["☀️", "⛅", "🌫️", "🌦️", "🌧️", "🌨️", "🌦️", "🌨️", "⛈️"])
        for code in (42, None, 4, 100):
            self.assertEqual(Forecast(day, code, 1, 2, None).emoji(), weather.UNKNOWN)

    def test_the_request_rounds_the_coordinates_to_two_decimals(self):
        fake = FakeTransport()
        Weather("Zuhause", 52.516275, 13.377704, transport=fake).forecast(date(2026, 12, 8))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[0][0]).query)
        self.assertEqual((query["latitude"], query["longitude"]), (["52.52"], ["13.38"]))

    def test_failures_are_german_and_carry_no_details(self):
        for fake, message in ((FakeTransport(status=500), "gerade nicht abrufbar"),
                              (FakeTransport(body=b"<html>"), "unlesbare Antwort"),
                              (FakeTransport(body=answer(day="2026-12-09")), "unlesbare Antwort"),
                              (FakeTransport(body=answer(low=None)), "unlesbare Antwort"),
                              (FakeTransport(body=b'{"daily": []}'), "unlesbare Antwort"),
                              (FakeTransport(fail=WeatherError(weather.UNREACHABLE)), "gerade nicht abrufbar")):
            with self.subTest(message=message), self.assertRaises(WeatherError) as caught:
                berlin(fake).forecast(date(2026, 12, 8))
            self.assertEqual(str(caught.exception), message)

    def test_the_transport_talks_only_to_open_meteo(self):
        for url in ("https://evil.example/v1/forecast", "http://api.open-meteo.com/v1/forecast",
                    "https://www.googleapis.com/x"):
            with self.subTest(url=url), self.assertRaisesRegex(WeatherError, "Unerlaubtes Ziel"):
                weather.urllib_transport(url, 1)

    def test_network_failures_become_unreachable_without_a_proxy(self):
        for error in (http.client.IncompleteRead(b""), ConnectionResetError(), ValueError("bad url")):
            opener = mock.Mock()
            opener.open.side_effect = error
            with self.subTest(error=type(error).__name__), \
                    mock.patch("urllib.request.build_opener", return_value=opener) as build, \
                    self.assertRaisesRegex(WeatherError, "gerade nicht abrufbar"):
                weather.urllib_transport(weather.API + "?latitude=1", 1)
            [handler] = build.call_args.args
            self.assertEqual(handler.proxies, {})


class ConfigTests(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            path.write_text(text)
            return config.load_weather(path)

    def test_off_without_the_section(self):
        self.assertIsNone(self.load(""))
        self.assertIsNone(self.load('[areas]\nnames = ["privat"]\n'))

    def test_place_and_coordinates(self):
        self.assertEqual(self.load('[weather]\nplace = " München "\nlatitude = 48.14\nlongitude = 11\n'),
                         config.WeatherConfig("München", 48.14, 11.0))
        self.assertEqual(self.load('[weather]\nplace = "Südpol"\nlatitude = -90\nlongitude = -180.0\n'),
                         config.WeatherConfig("Südpol", -90.0, -180.0))

    def test_bad_values(self):
        good = {"place": '"Berlin"', "latitude": "52.5", "longitude": "13.4"}
        for key, value in (("place", '""'), ("place", '"   "'), ("place", "1"), ("place", '"a\\nb"'),
                           ("place", f'"{"x" * 61}"'), ("latitude", "91"), ("latitude", '"52"'),
                           ("latitude", "true"), ("longitude", "-181"), ("longitude", "nan"), ("longitude", None)):
            fields = dict(good, **{key: value})
            text = "[weather]\n" + "".join(f"{k} = {v}\n" for k, v in fields.items() if v is not None)
            with self.subTest(key=key, value=value), self.assertRaisesRegex(config.ConfigError, f"\\[weather\\] {key}"):
                self.load(text)
        with self.assertRaises(config.ConfigError):
            self.load("weather = 1\n")

    def test_the_service_builds_it_with_the_calendar_time_zone(self):
        with tempfile.TemporaryDirectory() as d:
            paths = config.Paths(Path(d), Path(d) / "state")
            self.assertIsNone(cli.make_weather(paths))
            paths.config.write_text('[calendar]\ntimezone = "Europe/Vienna"\n'
                                    '[weather]\nplace = "Wien"\nlatitude = 48.21\nlongitude = 16.37\n')
            w = cli.make_weather(paths)
            self.assertEqual((w.place, w.latitude, w.longitude, w.tz), ("Wien", 48.21, 16.37, "Europe/Vienna"))
            self.assertIs(w.transport, weather.urllib_transport)
            out = io.StringIO()
            with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": d, "XDG_STATE_HOME": d}), \
                    mock.patch("sys.stdout", out):
                Path(d, "merlin-desk").mkdir()
                Path(d, "merlin-desk", "config.toml").write_text(paths.config.read_text())
                self.assertEqual(cli.main(["config-check"]), 0)
            self.assertEqual(out.getvalue().splitlines()[-1], "weather for Wien")
            self.assertNotIn("48.21", out.getvalue())


class EveningTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.store = Store.open(self.dir / "state", AreaConfig(), lambda: EVENING)
        self.addCleanup(self.store.close)

    def evening(self, w):
        return Digests(self.store, lambda: EVENING, weather=w).evening()

    def test_tomorrows_weather_comes_first(self):
        t = self.store.add("Steuer machen", list="naechste", source="cli").task
        fake = FakeTransport()
        self.assertEqual(self.evening(berlin(fake)), "\n".join([
            "Guten Abend!",
            "",
            "☁️ Morgen in Berlin: bedeckt, 2 bis 7 °C, ☔ 40 %",
            "",
            "Offen in Nächste Schritte: 1",
            f"• #{t.id} Steuer machen (privat)",
            "",
            "Was beschäftigt dich, was steht morgen an? Antworte einfach hier.",
        ]))
        self.assertIn("start_date=2026-12-08", fake.urls[0][0])

    def test_tomorrow_is_the_day_after_the_places_today(self):
        late = datetime(2026, 12, 7, 23, 30, tzinfo=timezone.utc)  # already Tuesday 00:30 in Berlin
        fake = FakeTransport(body=answer(day="2026-12-09"))
        text = Digests(self.store, lambda: late, weather=berlin(fake, late)).evening()
        self.assertIn("start_date=2026-12-09", fake.urls[0][0])
        self.assertIn("☁️ Morgen in Berlin: bedeckt", text)

    def test_a_failure_still_gives_the_tasks(self):
        self.store.add("Steuer machen", list="naechste", source="cli")
        text = self.evening(berlin(FakeTransport(fail=WeatherError(weather.UNREACHABLE))))
        self.assertIn("\n\nWetter morgen in Berlin: gerade nicht abrufbar\n\nOffen in Nächste Schritte: 1\n", text)
        broken = berlin(FakeTransport())
        broken.forecast = mock.Mock(side_effect=RuntimeError("secret detail"))
        with mock.patch("sys.stderr", io.StringIO()) as err:
            text = self.evening(broken)
        self.assertIn("Wetter morgen in Berlin: gerade nicht abrufbar", text)
        self.assertNotIn("secret", text + err.getvalue())
        self.assertEqual(err.getvalue(), "weather error type=RuntimeError\n")

    def test_the_sunday_review_starts_with_it_too(self):
        fake = FakeTransport(body=answer(code=73, low=-3.4, high=-0.6, rain=80))
        lines = Digests(self.store, lambda: EVENING, weather=berlin(fake)).weekly().split("\n")
        self.assertEqual(lines[:4],
                         ["Wochenrückblick", "", "🌨️ Morgen in Berlin: Schneefall, -3 bis -1 °C, ☔ 80 %", ""])
        self.assertIn("start_date=2026-12-08", fake.urls[0][0])
        failed = Digests(self.store, lambda: EVENING,
                         weather=berlin(FakeTransport(status=503))).weekly().split("\n")
        self.assertEqual(failed[2], "Wetter morgen in Berlin: gerade nicht abrufbar")
        self.assertEqual(failed[3:], Digests(self.store, lambda: EVENING).weekly().split("\n")[1:])

    def test_without_weather_the_evening_is_unchanged(self):
        self.assertEqual(self.evening(None), "Guten Abend!\n\nKeine offenen nächsten Schritte.\n\n"
                                             "Was beschäftigt dich, was steht morgen an? Antworte einfach hier.")
        self.assertNotIn("Wetter", Digests(self.store, lambda: EVENING).morning())

    def test_the_weather_line_fits_with_many_tasks(self):
        for i in range(200):
            self.store.add(f"{i:03d} " + "Eine sehr lange Aufgabe mit vielen Wörtern " * 4, list="naechste",
                           source="cli", force=True)
        text = self.evening(berlin(FakeTransport()))
        self.assertLessEqual(units(text), MESSAGE_LIMIT)
        self.assertIn("☁️ Morgen in Berlin: bedeckt", text)
        self.assertTrue(text.endswith("Antworte einfach hier."))

    def test_the_bridge_hands_it_to_the_digests(self):
        w = berlin(FakeTransport())
        b = bridge.Bridge(self.store, {"merlin": "x" * 40}, None, self.dir, clock=lambda: EVENING, weather=w)
        self.assertIs(b.digests.weather, w)


if __name__ == "__main__":
    unittest.main()
