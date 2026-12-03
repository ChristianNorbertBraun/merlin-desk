"""The calendar: events in Merlin's own Google calendar ("Merlin"), and the owner's calendars read-only.

Merlin creates events only in the calendar this app made (scope calendar.app.created), and cancels only there. It
never adds guests: no request body contains attendees, and every write says `sendUpdates=none`. The owner's
calendars (`[calendar] read`, default his primary one) are only listed.

Event texts from the owner's calendars are his private data: the callers mark them as data and never log them.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .google import Google, GoogleError, any_to_str, quote

NAME = "Merlin"
ID_FILE = "calendar-id"
MAX_DAYS = 31
MAX_MINUTES = 24 * 60
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


@dataclass(frozen=True)
class Event:
    id: str
    own: bool  # in Merlin's calendar (else one of the owner's)
    title: str
    start: datetime | date
    end: datetime | date
    all_day: bool


def day_text(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d:%d.%m.%Y}"


def describe(e: Event) -> str:
    """Fr 05.12.2026, 09:00–10:00 „Planung“ (Merlin)"""
    where = "Merlin" if e.own else "dein Kalender"
    if e.all_day:
        return f"{day_text(e.start)}, ganztägig „{e.title}“ ({where})"
    return f"{day_text(e.start.date())}, {e.start:%H:%M}–{e.end:%H:%M} „{e.title}“ ({where})"


class Calendar:
    def __init__(self, google: Google, state_dir: Path, read: tuple[str, ...] = ("primary",),
                 tz: str = "Europe/Berlin", clock: Callable[[], datetime] | None = None):
        self.google, self.state_dir, self.read, self.tz = google, Path(state_dir), tuple(read), ZoneInfo(tz)
        self.clock = clock or (lambda: datetime.now(self.tz))
        self._lock = threading.Lock()

    # -- Merlin's own calendar ---------------------------------------------------------------------------------

    def own_id(self) -> str:
        """The id of the "Merlin" calendar; made once and kept in the state directory."""
        with self._lock:
            path = self.state_dir / ID_FILE
            try:
                found = path.read_text().strip()
            except OSError:
                found = ""
            if found:
                return found
            made = self.google.call("POST", "/calendars", body={"summary": NAME, "timeZone": self.tz.key})
            new = any_to_str(made.get("id"))
            if not new:
                raise GoogleError("Google hat den Kalender nicht angelegt.")
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_text(new + "\n")
            return new

    def create(self, title: str, day: date, at: time | None = None, minutes: int | None = None,
               note: str | None = None) -> Event:
        """An event in Merlin's calendar: all day without a time, else `minutes` long (default 60). No guests."""
        title = " ".join(str(title).split())
        if not title or len(title) > 200:
            raise GoogleError("Der Titel eines Termins braucht 1 bis 200 Zeichen.")
        if day < self.clock().date():
            raise GoogleError(f"Der {day_text(day)} liegt in der Vergangenheit.")
        if minutes is not None and not 1 <= minutes <= MAX_MINUTES:
            raise GoogleError("Ein Termin dauert 1 Minute bis 24 Stunden.")
        body: dict = {"summary": title}
        if note:
            body["description"] = str(note)[:2000]
        if at is None:
            if minutes is not None:
                raise GoogleError("Eine Dauer geht nur mit einer Uhrzeit.")
            body["start"] = {"date": day.isoformat()}
            body["end"] = {"date": (day + timedelta(days=1)).isoformat()}
        else:
            start = datetime.combine(day, at)
            end = start + timedelta(minutes=minutes or 60)
            body["start"] = {"dateTime": start.isoformat(timespec="seconds"), "timeZone": self.tz.key}
            body["end"] = {"dateTime": end.isoformat(timespec="seconds"), "timeZone": self.tz.key}
        made = self.google.call("POST", f"/calendars/{quote(self.own_id())}/events",
                                params={"sendUpdates": "none"}, body=body)
        return self._event(made, own=True)

    def cancel(self, event_id: str) -> Event:
        """Remove an event from Merlin's calendar; the owner's calendars cannot be touched."""
        if not isinstance(event_id, str) or not event_id.strip():
            raise GoogleError("Welcher Termin?")
        own = quote(self.own_id())
        try:
            found = self.google.call("GET", f"/calendars/{own}/events/{quote(event_id.strip())}")
        except GoogleError:
            raise GoogleError("Diesen Termin gibt es in Merlins Kalender nicht. "
                              "Termine in deinem eigenen Kalender kann ich nicht ändern.") from None
        if found.get("status") == "cancelled":
            raise GoogleError("Dieser Termin ist schon abgesagt.")
        event = self._event(found, own=True)
        self.google.call("DELETE", f"/calendars/{own}/events/{quote(event_id.strip())}",
                         params={"sendUpdates": "none"})
        return event

    # -- reading ---------------------------------------------------------------------------------------------

    def events(self, first: date, last: date) -> list[Event]:
        """The events from `first` to `last` (both included) in Merlin's and the read calendars, by start."""
        if last < first:
            raise GoogleError("Das Ende liegt vor dem Anfang.")
        if (last - first).days + 1 > MAX_DAYS:
            raise GoogleError(f"Höchstens {MAX_DAYS} Tage auf einmal.")
        lo = datetime.combine(first, time(0), self.tz)
        hi = datetime.combine(last + timedelta(days=1), time(0), self.tz)
        found: list[Event] = []
        for cal, own in [(self.own_id(), True)] + [(c, False) for c in self.read]:
            data = self.google.call("GET", f"/calendars/{quote(cal)}/events", params={
                "timeMin": lo.isoformat(), "timeMax": hi.isoformat(), "singleEvents": "true",
                "orderBy": "startTime", "maxResults": "100"})
            for item in data.get("items") or []:
                if isinstance(item, dict) and item.get("status") != "cancelled":
                    found.append(self._event(item, own=own))
        return sorted(found, key=lambda e: (self._sort_key(e), e.title))

    # -- helpers ---------------------------------------------------------------------------------------------

    def _sort_key(self, e: Event) -> datetime:
        return datetime.combine(e.start, time(0), self.tz) if e.all_day else e.start

    def _event(self, item: dict, own: bool) -> Event:
        start, end = item.get("start") or {}, item.get("end") or {}
        title = " ".join(any_to_str(item.get("summary")).split()) or "(ohne Titel)"
        try:
            if "date" in start:
                return Event(any_to_str(item.get("id")), own, title, date.fromisoformat(start["date"]),
                             date.fromisoformat(end.get("date", start["date"])), True)
            s = datetime.fromisoformat(start["dateTime"]).astimezone(self.tz)
            e = datetime.fromisoformat(end.get("dateTime", start["dateTime"])).astimezone(self.tz)
        except (KeyError, TypeError, ValueError):
            raise GoogleError("Google hat einen Termin ohne lesbare Zeit geschickt.") from None
        return Event(any_to_str(item.get("id")), own, title, s, e, False)
