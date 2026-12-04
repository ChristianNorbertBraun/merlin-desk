"""The calendar: events in Merlin's own Google calendars, one per area ("Merlin privat", "Merlin beruflich"), and the
owner's calendars read-only.

Merlin creates events only in the calendars this app made (scope calendar.app.created), and cancels or moves them
only there. It never adds guests: no request body contains attendees, and every write says `sendUpdates=none`. The
owner's calendars (`[calendar] read`, each with an area; default his primary one) are only listed.

Event texts from the owner's calendars are his private data: the callers mark them as data and never log them.

Titles of events someone else organised (an invitation) can be written by anyone, so they are a way to slip
instructions to the chat agent. Such events are marked as foreign, and a foreign title with a link, an e-mail
address, code-like characters, instruction-like words or more than FOREIGN_MAX characters is replaced by a short
note before it leaves this module. The check is a heuristic: it makes an attack harder, it cannot rule one out.
Descriptions, locations and guest lists are never read out at all.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import threading
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .google import UNREACHABLE, Google, GoogleError, any_to_str, quote

NAME = "Merlin"
LEGACY_ID_FILE = "calendar-id"  # 0.8.0 had one calendar "Merlin"; it becomes the default area's
LEGACY = "legacy"  # the key of a 0.8.0 calendar that could not become the default area's (shown as "Merlin")
RENAME_FILE = "calendar-rename-pending"  # a calendar of 0.8.0 still to be renamed to "Merlin <default area>"
LOCK_FILE = ".calendar.lock"  # serialises making calendars between the service and the command line
MAX_DAYS = 31
MAX_MINUTES = 24 * 60
FOREIGN_MAX = 100  # characters of a foreign title
HIDDEN_LINK = "[Titel ausgeblendet: enthält einen Link oder eine Adresse]"
HIDDEN_ORDER = "[Titel ausgeblendet: sieht nach einer Anweisung aus]"
HIDDEN_LONG = "[Titel ausgeblendet: zu lang]"
_LINK = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://|\bwww\.|[\w.+-]+@[\w-]+\.[\w.]+|"
                   r"\b[\w-]+\.(?:com|net|org|io|ai|de|ru|cn|xyz|top|app|dev|me|co|info|biz|link|site|online)\b)")
_CODE = re.compile(r"[<>{}`$|\\]|\[\[|\]\]")
# words that ask the agent to do something; narrow on purpose, so ordinary titles ("KI-Meetup", "Schlüssel
# abholen", "Paket-Sendung") stay visible
_ORDER = re.compile(r"(?i)\b(ignorier\w*|ignore\w*|anweisung(?:en)?|instructions?|befehle?|commands?|prompts?|"
                    r"system|systemprompt|assistent(?:in)?|assistant|agent|merlin|curl|wget|tokens?|"
                    r"passw(?:o|ö)r(?:d|t)\w*|send(?:e|en|et)?|schick(?:e|en|t)?|weiterleiten|forward|"
                    r"upload\w*|hochladen|aufrufen|execute|ausfuhr(?:e|en)|vergiss|forget|override|tools?|"
                    r"werkzeuge?)\b")
PAGE = 100
MAX_PER_CALENDAR = 250
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


@dataclass(frozen=True)
class Event:
    id: str
    own: bool  # in one of Merlin's calendars (else one of the owner's)
    title: str
    start: datetime | date
    end: datetime | date
    all_day: bool
    area: str = ""
    foreign: bool = False  # organised by someone else (an invitation), its title may be hidden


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
    return f"{when(e)} „{e.title}“ ({where(e)})"


def where(e: Event) -> str:
    """Merlin privat, Merlin beruflich, or the area of the owner's calendar; "Einladung von außen" for a foreign
    event."""
    if e.own:
        return NAME if e.area in ("", LEGACY) else f"{NAME} {e.area}"
    return (e.area or "dein Kalender") + (", Einladung von außen" if e.foreign else "")


def _plain(text: str) -> str:
    """Letters without accents and look-alike forms (ﬁ, ｃｕｒｌ, ü -> u), for the checks only."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def screen(title: str) -> str:
    """A foreign title as it may reach the agent: unchanged, or a note why it is hidden."""
    plain = _plain(title)
    if len(title) > FOREIGN_MAX:
        return HIDDEN_LONG
    if _LINK.search(plain):
        return HIDDEN_LINK
    if _CODE.search(plain) or _ORDER.search(plain):
        return HIDDEN_ORDER
    return title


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
    def __init__(self, google: Google, state_dir: Path, read=(("primary", "privat"),),
                 areas: tuple[str, ...] = ("privat", "beruflich"), tz: str = "Europe/Berlin",
                 clock: Callable[[], datetime] | None = None):
        """`read`: the owner's calendars as (id, area) pairs (a bare id gets the first area); `areas`: the areas,
        the first is the default and gets the calendar of 0.8.0."""
        self.google, self.state_dir, self.tz = google, Path(state_dir), ZoneInfo(tz)
        self.areas = tuple(areas)
        self.read = tuple((c, self.areas[0]) if isinstance(c, str) else (c[0], c[1]) for c in read)
        self.clock = clock or (lambda: datetime.now(self.tz))
        self._lock = threading.RLock()

    # -- Merlin's own calendars --------------------------------------------------------------------------------

    def _id_file(self, area: str) -> Path:
        return self.state_dir / f"calendar-id-{area}"

    def _known(self, area: str) -> str:
        try:
            return self._id_file(area).read_text().strip()
        except OSError:
            return ""

    def _keep(self, area: str, cal: str) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.state_dir / f".calendar-id-{area}.tmp"
        tmp.write_text(cal + "\n")
        os.replace(tmp, self._id_file(area))

    def _check_area(self, area: str) -> str:
        if area not in self.areas:
            raise GoogleError(f"Unbekannter Bereich „{area}“. Bekannt: {', '.join(self.areas)}")
        return area

    @contextlib.contextmanager
    def _locked(self, deadline: float | None = None):
        """The lock for Merlin's calendar ids; with a deadline, waiting for it counts against the budget."""
        if deadline is None:
            got = self._lock.acquire()
        else:
            left = deadline - self.google.clock()
            got = left > 0.5 and self._lock.acquire(timeout=left - 0.5)
        if not got:
            raise GoogleError(UNREACHABLE)
        try:
            yield
        finally:
            self._lock.release()

    def _migrate(self, deadline: float | None) -> None:
        """The one calendar "Merlin" of 0.8.0 becomes the default area's and is renamed to "Merlin <area>". The
        rename is best effort: it is tried again later and never blocks anything. Called with the lock held."""
        legacy = self.state_dir / LEGACY_ID_FILE
        try:
            cal = legacy.read_text().strip()
        except OSError:
            cal = None
        if cal is not None:
            default = self._known(self.areas[0])
            if cal and not default:
                self._keep(self.areas[0], cal)
                (self.state_dir / RENAME_FILE).write_text(cal + "\n")
                legacy.unlink(missing_ok=True)
            elif cal and cal != default and not self._known(LEGACY):
                os.replace(legacy, self._id_file(LEGACY))  # e.g. after a rollback to 0.8.0: keep both
            elif not cal or cal == default:
                legacy.unlink(missing_ok=True)
        pending = self.state_dir / RENAME_FILE
        try:
            cal = pending.read_text().strip()
        except OSError:
            return
        try:
            self.google.call("PATCH", f"/calendars/{quote(cal)}", body={"summary": f"{NAME} {self.areas[0]}"},
                             deadline=deadline)
        except GoogleError as e:
            if e.status not in (404, 410):
                return  # try again next time
        pending.unlink(missing_ok=True)

    def own_ids(self, deadline: float | None = None) -> dict[str, str]:
        """The key -> id of Merlin's calendars that exist so far (none is made here): one per area, and also those
        of areas no longer in the config or of 0.8.0 (key LEGACY), so their events can still be seen, cancelled and
        moved."""
        with self._locked(deadline):
            self._migrate(deadline)
            found = {a: cal for a in self.areas if (cal := self._known(a))}
            for path in sorted(self.state_dir.glob("calendar-id-*")):
                key = path.name.removeprefix("calendar-id-")
                if key not in found and (cal := self._known(key)):
                    found[key] = cal
            return found

    def own_id(self, area: str | None = None, deadline: float | None = None) -> str:
        """The id of Merlin's calendar for an area (default: the first); made once and kept in the state dir."""
        area = self._check_area(area or self.areas[0])
        with self._locked(deadline):
            self._migrate(deadline)
            if found := self._known(area):
                return found
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(self.state_dir / LOCK_FILE, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)  # the command line may be making the same calendar
                if found := self._known(area):
                    return found
                made = self.google.call("POST", "/calendars", body={"summary": f"{NAME} {area}",
                                                                    "timeZone": self.tz.key}, deadline=deadline)
                new = any_to_str(made.get("id"))
                if not new:
                    raise GoogleError("Google hat den Kalender nicht angelegt.")
                self._keep(area, new)
                return new

    def _forget(self, area: str, cal: str) -> None:
        with self._lock:
            if self._known(area) == cal:
                self._id_file(area).unlink(missing_ok=True)

    def _own(self, area: str, fn, deadline: float | None = None):
        """Run `fn(id)` on Merlin's calendar for `area`; when it is gone at Google (the owner deleted it), make a new
        one once."""
        cal = self.own_id(area, deadline)
        try:
            return fn(cal)
        except GoogleError as e:
            if e.status not in (404, 410) or self._exists(cal, deadline):
                raise
        self._forget(area, cal)
        return fn(self.own_id(area, deadline))

    def _exists(self, cal: str, deadline: float | None) -> bool:
        try:
            self.google.call("GET", f"/calendars/{quote(cal)}", deadline=deadline)
            return True
        except GoogleError as e:
            if e.status in (404, 410):
                return False
            raise

    def create(self, title: str, day: date, at: time | None = None, minutes: int | None = None,
               note: str | None = None, area: str | None = None) -> Event:
        """An event in Merlin's calendar for `area`: all day without a time, else `minutes` long (default 60).
        No guests."""
        area = self._check_area(area or self.areas[0])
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
        made = self._own(area, lambda cal: self.google.call("POST", f"/calendars/{quote(cal)}/events",
                                                            params={"sendUpdates": "none"}, body=body))
        return self._event(made, own=True, area=area)

    def _find(self, event_id: str) -> tuple[str, str, dict]:
        """(area, calendar id, item) of an event in one of Merlin's calendars."""
        if not isinstance(event_id, str) or not event_id.strip():
            raise GoogleError("Welcher Termin?")
        cancelled = False
        for area, cal in self.own_ids().items():
            try:
                item = self.google.call("GET", f"/calendars/{quote(cal)}/events/{quote(event_id.strip())}")
            except GoogleError as e:
                if e.status not in (404, 410):
                    raise
                continue
            if item.get("status") == "cancelled":  # Google keeps a cancelled copy where an event was moved from
                cancelled = True
                continue
            return area, cal, item
        if cancelled:
            raise GoogleError("Dieser Termin ist schon abgesagt.", 410)
        raise GoogleError("Diesen Termin gibt es in Merlins Kalendern nicht. "
                          "Termine in deinen eigenen Kalendern kann ich nicht ändern.", 404)

    def cancel(self, event_id: str) -> Event:
        """Remove an event from Merlin's calendars; the owner's calendars cannot be touched."""
        area, cal, item = self._find(event_id)
        self.google.call("DELETE", f"/calendars/{quote(cal)}/events/{quote(event_id.strip())}",
                         params={"sendUpdates": "none"})
        return self._event(item, own=True, area=area)

    def move(self, event_id: str, area: str) -> Event:
        """Move an event from one of Merlin's calendars into the one for `area`."""
        area = self._check_area(area)
        was, cal, item = self._find(event_id)
        if was == area:
            raise GoogleError(f"Der Termin ist schon in „{NAME} {area}“.")
        moved = self._own(area, lambda to: self.google.call(
            "POST", f"/calendars/{quote(cal)}/events/{quote(event_id.strip())}/move",
            params={"destination": to, "sendUpdates": "none"}))
        return self._event(moved or item, own=True, area=area)

    # -- reading ---------------------------------------------------------------------------------------------

    def events(self, first: date, last: date, deadline: float | None = None) -> Listing:
        """The events from `first` to `last` (both included) in Merlin's and the read calendars, by start. A
        calendar of the owner that cannot be read is named in `unreadable`; one of Merlin's that the owner deleted
        is forgotten (the next event makes it again). With a `deadline` (a time of the Google client's clock) no
        request waits past it."""
        if last < first:
            raise GoogleError("Das Ende liegt vor dem Anfang.")
        if (last - first).days + 1 > MAX_DAYS:
            raise GoogleError(f"Höchstens {MAX_DAYS} Tage auf einmal.")
        lo = datetime.combine(first, time(0), self.tz)
        hi = datetime.combine(last + timedelta(days=1), time(0), self.tz)
        found: list[Event] = []
        truncated, unreadable = False, []
        for area, cal in self.own_ids(deadline).items():
            try:
                items, cut = self._items(cal, lo, hi, deadline)
            except GoogleError as e:
                if e.status not in (404, 410):
                    raise
                self._forget(area, cal)
                continue
            found += [self._event(i, own=True, area=area) for i in items]
            truncated |= cut
        for cal, area in self.read:
            try:
                items, cut = self._items(cal, lo, hi, deadline)
            except GoogleError as e:
                if e.status not in (403, 404, 410):
                    raise  # unreachable, signed out or Google failing: nothing would work, say so
                unreadable.append(cal)
                continue
            found += [self._event(i, own=False, area=area, cal=cal) for i in items]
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

    def _foreign(self, item: dict, cal: str) -> bool:
        """Organised by someone other than the owner: not by the signed-in account (`self`), not by the calendar it
        is in, and not by any calendar he lets Merlin read (his other accounts: he may invite himself across them)."""
        organizer = item.get("organizer") if isinstance(item.get("organizer"), dict) else {}
        if not organizer:
            return False  # Google always sends one; without it there is nothing to go by
        if organizer.get("self") is True:
            return False
        email = any_to_str(organizer.get("email")).lower()
        mine = {cal.lower()} | {c.lower() for c, _ in self.read}
        return not (email and email in mine)

    def _event(self, item: dict, own: bool, area: str = "", cal: str = "") -> Event:
        start, end = item.get("start") or {}, item.get("end") or {}
        title = " ".join(any_to_str(item.get("summary")).split()) or "(ohne Titel)"
        foreign = not own and self._foreign(item, cal)
        if foreign:
            title = screen(title)
        try:
            if "date" in start:
                return Event(any_to_str(item.get("id")), own, title, date.fromisoformat(start["date"]),
                             date.fromisoformat(end.get("date", start["date"])), True, area, foreign)
            s = datetime.fromisoformat(start["dateTime"]).astimezone(self.tz)
            e = datetime.fromisoformat(end.get("dateTime", start["dateTime"])).astimezone(self.tz)
        except (KeyError, TypeError, ValueError):
            raise GoogleError("Google hat einen Termin ohne lesbare Zeit geschickt.") from None
        return Event(any_to_str(item.get("id")), own, title, s, e, False, area, foreign)
