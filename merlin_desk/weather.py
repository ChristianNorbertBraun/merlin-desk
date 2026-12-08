"""Tomorrow's weather for the evening digest, from Open-Meteo (no account, no key).

Every request goes to `https://api.open-meteo.com` only, without proxies and with a short timeout. It carries
nothing but the configured coordinates, rounded to two decimals (about a kilometre; the forecast grid is no finer),
and the time zone. Errors become `WeatherError` with a German message that
carries no address or body; nothing here logs.
"""
from __future__ import annotations

import http.client
import json
import math
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable
from zoneinfo import ZoneInfo

HOST = "api.open-meteo.com"
API = f"https://{HOST}/v1/forecast"
TIMEOUT = 4  # seconds: the digest script waits 20 in all, the calendar gets 8 of them
UNREACHABLE = "gerade nicht abrufbar"

# url, timeout -> status, body
Transport = Callable[[str, float], "tuple[int, bytes]"]

# WMO weather interpretation codes as Open-Meteo sends them
CODES = {
    0: "klar", 1: "überwiegend klar", 2: "teils bewölkt", 3: "bedeckt",
    45: "Nebel", 48: "Nebel mit Reif",
    51: "leichter Nieselregen", 53: "Nieselregen", 55: "starker Nieselregen",
    56: "gefrierender Nieselregen", 57: "gefrierender Nieselregen",
    61: "leichter Regen", 63: "Regen", 65: "starker Regen", 66: "gefrierender Regen", 67: "gefrierender Regen",
    71: "leichter Schneefall", 73: "Schneefall", 75: "starker Schneefall", 77: "Schneegriesel",
    80: "Regenschauer", 81: "Regenschauer", 82: "heftige Regenschauer",
    85: "Schneeschauer", 86: "starke Schneeschauer",
    95: "Gewitter", 96: "Gewitter mit Hagel", 99: "Gewitter mit Hagel",
}
# one emoji per group of codes (first code, last code, emoji); UNKNOWN for a code not in CODES
EMOJI = ((0, 0, "☀️"), (1, 1, "🌤️"), (2, 2, "⛅"), (3, 3, "☁️"), (45, 48, "🌫️"), (51, 57, "🌦️"),
         (61, 67, "🌧️"), (71, 77, "🌨️"), (80, 82, "🌦️"), (85, 86, "🌨️"), (95, 99, "⛈️"))
UNKNOWN = "🌡️"
RAIN = "☔"  # the chance of any precipitation, snow too


class WeatherError(Exception):
    """A failure with a German message that is safe to show to the owner."""


def urllib_transport(url: str, timeout: float) -> tuple[int, bytes]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != HOST:
        raise WeatherError("Unerlaubtes Ziel.")  # a programming error, never a user's input
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # no proxy from the environment
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        try:
            with opener.open(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        raise WeatherError(UNREACHABLE) from None


@dataclass(frozen=True)
class Forecast:
    day: date
    code: int | None
    low: float
    high: float
    rain: int | None  # the highest chance of precipitation in percent

    def emoji(self) -> str:
        """The sky as one emoji, for the start of the line."""
        if self.code in CODES:
            return next(e for first, last, e in EMOJI if first <= self.code <= last)
        return UNKNOWN

    def text(self) -> str:
        """For example "bedeckt, 2 bis 7 °C, ☔ 40 %"."""
        parts = []
        if self.code is not None and self.code in CODES:
            parts.append(CODES[self.code])
        low, high = round(self.low), round(self.high)
        parts.append(f"{low} °C" if low == high else f"{low} bis {high} °C")
        if self.rain is not None:
            parts.append(f"{RAIN} {self.rain} %")
        return ", ".join(parts)


class Weather:
    """The daily forecast for one place. One instance serves every thread (it keeps no state)."""

    def __init__(self, place: str, latitude: float, longitude: float, tz: str = "Europe/Berlin",
                 transport: Transport = urllib_transport, clock: Callable[[], datetime] | None = None):
        self.place, self.latitude, self.longitude, self.tz = place, latitude, longitude, tz
        self.transport = transport
        zone = ZoneInfo(tz)
        self.clock = clock or (lambda: datetime.now(zone))

    def forecast(self, day: date) -> Forecast:
        url = API + "?" + urllib.parse.urlencode({
            "latitude": f"{self.latitude:.2f}", "longitude": f"{self.longitude:.2f}", "timezone": self.tz,
            "daily": "weather_code,temperature_2m_min,temperature_2m_max,precipitation_probability_max",
            "start_date": day.isoformat(), "end_date": day.isoformat()})
        status, raw = self.transport(url, TIMEOUT)
        if status != 200:
            raise WeatherError(UNREACHABLE)
        try:
            daily = json.loads(raw)["daily"]
            i = daily["time"].index(day.isoformat())
            low, high = daily["temperature_2m_min"][i], daily["temperature_2m_max"][i]
            code = daily.get("weather_code", [None] * (i + 1))[i]
            rain = daily.get("precipitation_probability_max", [None] * (i + 1))[i]
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise WeatherError("unlesbare Antwort") from None
        if not all(_number(v) for v in (low, high)):
            raise WeatherError("unlesbare Antwort")
        code = int(code) if _number(code) else None
        rain = max(0, min(100, round(rain))) if _number(rain) else None
        return Forecast(day, code, float(low), float(high), rain)


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
