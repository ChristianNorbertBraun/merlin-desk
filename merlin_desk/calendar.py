"""The calendar: events in Merlin's own Google calendar ("Merlin"), and the owner's calendars read-only.

Merlin creates events only in the calendar this app made (scope calendar.app.created), and cancels only there. It
never adds guests: no request body contains attendees, and every write says `sendUpdates=none`. The owner's
calendars (`[calendar] read`, default his primary one) are only listed.

Event texts from the owner's calendars are his private data: the callers mark them as data and never log them.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .google import Google, GoogleError, any_to_str, quote

NAME = "Merlin"
ID_FILE = "calendar-id"
MAX_DAYS = 31
MAX_MINUTES = 24 * 60
PAGE = 100
MAX_PER_CALENDAR = 250
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


@dataclass(frozen=True)
class Event:
    id: str
    own: bool  # in Merlin's calendar (else one of the owner's)
    title: str
    start: datetime | date
    end: datetime | date
    all_day: bool


@dataclass(frozen=True)
class Listing:
    events: tuple[Event, ...]
    truncated: bool = False  # a calendar had more than MAX_PER_CALENDAR events in the range
    unreadable: tuple[str, ...] = ()  # the owner's calendars (ids from the config) that could not be read

    def notes(self) -> list[str]:
        out = []
        if self.truncated:
            out.append("… weitere Termine nicht gezeigt, bitte einen kürzeren Zeitraum wählen.")
        out += [f"Kalender „{c}“ ist gerade nicht lesbar." for c in self.unreadable]
        return out


def day_text(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d:%d.%m.%Y}"


def describe(e: Event) -> str:
    """Fr 05.12.2026, 09:00–10:00 „Planung“ (Merlin)"""
    return f"{when(e)} „{e.title}“ ({'Merlin' if e.own else 'dein Kalender'})"


def when(e: Event, day: date | None = None) -> str:
    """The time of an event; without `day` with its date ("Fr 04.12.2026, 18:00–14:00 So 06.12.2026"), with `day`
    as seen on that day ("ganztägig", "09:00–10:00", "bis 14:00", "ab 18:00")."""
    if e.all_day:
        last = e.end - timedelta(days=1)
        if day is not None:
            return "ganztägig"
        return f"{day_text(e.start)}, ganztägig" + (f" bis {day_text(last)}" if last > e.start else "")
    if day is not None:
        starts, ends = e.start.date() == day, e.end.date() == day
        if starts and ends:
            return f"{e.start:%H:%M}–{e.end:%H:%M}"
        return f"ab {e.start:%H:%M}" if starts else f"bis {e.end:%H:%M}" if ends else "ganztägig"
    if e.end.date() == e.start.date():
        return f"{day_text(e.start.date())}, {e.start:%H:%M}–{e.end:%H:%M}"
    return f"{day_text(e.start.date())}, {e.start:%H:%M} bis {day_text(e.end.date())}, {e.end:%H:%M}"


class Calendar:
    def __init__(self, google: Google, state_dir: Path, read: tuple[str, ...] = ("primary",),
                 tz: str = "Europe/Berlin", clock: Callable[[], datetime] | None = None):
        self.google, self.state_dir, self.read, self.tz = google, Path(state_dir), tuple(read), ZoneInfo(tz)
        self.clock = clock or (lambda: datetime.now(self.tz))
        self._lock = threading.Lock()

    # -- Merlin's own calendar ---------------------------------------------------------------------------------

    def own_id(self, deadline: float | None = None) -> str:
        """The id of the "Merlin" calendar; made once and kept in the state directory."""
        with self._lock:
            path = self.state_dir / ID_FILE
            try:
                found = path.read_text().strip()
            except OSError:
                found = ""
            if found:
                return found
            made = self.google.call("POST", "/calendars", body={"summary": NAME, "timeZone": self.tz.key},
                                    deadline=deadline)
            new = any_to_str(made.get("id"))
            if not new:
                raise GoogleError("Google hat den Kalender nicht angelegt.")
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_name(f".{ID_FILE}.tmp")
            tmp.write_text(new + "\n")
            os.replace(tmp, path)
            return new

    def _own(self, fn, deadline: float | None = None):
        """Run `fn(own_id)`; when Merlin's calendar is gone at Google (the owner deleted it), make a new one once."""
        cal = self.own_id(deadline)
        try:
            return fn(cal)
        except GoogleError as e:
            if e.status not in (404, 410) or self._exists(cal, deadline):
                raise
        with self._lock:
            path = self.state_dir / ID_FILE
            if path.is_file() and path.read_text().strip() == cal:
                path.unlink()
        return fn(self.own_id(deadline))

    def _exists(self, cal: str, deadline: float | None) -> bool:
        try:
            self.google.call("GET", f"/calendars/{quote(cal)}", deadline=deadline)
            return True
        except GoogleError as e:
            if e.status in (404, 410):
                return False
            raise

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
            if at.tzinfo is not None:
                raise GoogleError("Die Uhrzeit ohne Zeitzone, bitte.")
            start = datetime.combine(day, at, self.tz)
            # real minutes, also across a change to or from summer time
            end = (start.astimezone(timezone.utc) + timedelta(minutes=minutes or 60)).astimezone(self.tz)
            body["start"] = {"dateTime": start.isoformat(timespec="seconds"), "timeZone": self.tz.key}
            body["end"] = {"dateTime": end.isoformat(timespec="seconds"), "timeZone": self.tz.key}
        made = self._own(lambda cal: self.google.call("POST", f"/calendars/{quote(cal)}/events",
                                                      params={"sendUpdates": "none"}, body=body))
        return self._event(made, own=True)

    def cancel(self, event_id: str) -> Event:
        """Remove an event from Merlin's calendar; the owner's calendars cannot be touched."""
        if not isinstance(event_id, str) or not event_id.strip():
            raise GoogleError("Welcher Termin?")
        own = quote(self.own_id())
        try:
            found = self.google.call("GET", f"/calendars/{own}/events/{quote(event_id.strip())}")
        except GoogleError as e:
            if e.status not in (404, 410):
                raise
            raise GoogleError("Diesen Termin gibt es in Merlins Kalender nicht. "
                              "Termine in deinem eigenen Kalender kann ich nicht ändern.", e.status) from None
        if found.get("status") == "cancelled":
            raise GoogleError("Dieser Termin ist schon abgesagt.")
        event = self._event(found, own=True)
        self.google.call("DELETE", f"/calendars/{own}/events/{quote(event_id.strip())}",
                         params={"sendUpdates": "none"})
        return event

    # -- reading ---------------------------------------------------------------------------------------------

    def events(self, first: date, last: date, deadline: float | None = None) -> Listing:
        """The events from `first` to `last` (both included) in Merlin's and the read calendars, by start. Merlin's
        calendar must be readable; one of the owner's that is not is named in `unreadable`. With a `deadline` (a
        time of the Google client's clock) no request waits past it."""
        if last < first:
            raise GoogleError("Das Ende liegt vor dem Anfang.")
        if (last - first).days + 1 > MAX_DAYS:
            raise GoogleError(f"Höchstens {MAX_DAYS} Tage auf einmal.")
        lo = datetime.combine(first, time(0), self.tz)
        hi = datetime.combine(last + timedelta(days=1), time(0), self.tz)
        found: list[Event] = []
        truncated, unreadable = False, []
        own_items, cut = self._own(lambda cal: self._items(cal, lo, hi, deadline), deadline)
        found += [self._event(i, own=True) for i in own_items]
        truncated |= cut
        for cal in self.read:
            try:
                items, cut = self._items(cal, lo, hi, deadline)
            except GoogleError as e:
                if e.status is None or e.status == 401:
                    raise  # unreachable or signed out: nothing would work, say so
                unreadable.append(cal)
                continue
            found += [self._event(i, own=False) for i in items]
            truncated |= cut
        return Listing(tuple(sorted(found, key=lambda e: (self._sort_key(e), e.title))), truncated, tuple(unreadable))

    def _items(self, cal: str, lo: datetime, hi: datetime, deadline: float | None) -> tuple[list[dict], bool]:
        items: list[dict] = []
        params = {"timeMin": lo.isoformat(), "timeMax": hi.isoformat(), "singleEvents": "true",
                  "orderBy": "startTime", "maxResults": str(PAGE)}
        while True:
            data = self.google.call("GET", f"/calendars/{quote(cal)}/events", params=params, deadline=deadline)
            for item in data.get("items") or []:
                if isinstance(item, dict) and item.get("status") != "cancelled":
                    items.append(item)
            token = data.get("nextPageToken")
            if not isinstance(token, str) or not token:
                return items, False
            if len(items) >= MAX_PER_CALENDAR:
                return items[:MAX_PER_CALENDAR], True
            params = {**params, "pageToken": token}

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
