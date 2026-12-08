"""The digests: short German texts for the owner in the morning, in the evening and on Sunday, and a read-only
Markdown copy of the lists. Built from the store with no model involved, for a script that Hermes cron runs.

This module only reads, and only through `Store`: every store call is one short read, so a digest never holds the
store's lock across reads while the endpoint, the dashboard or the command line write. Each "+N weitere" comes from
the same page as the lines above it, so the text stays consistent even when counts change in between.

No digest contains a link: this module never sees the dashboard token or any URL.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from .calendar import when, where
from .google import GoogleError
from .store import LIST_NAMES, MAX_LIMIT, OPEN_LISTS, STAMP, Store, Task
from .weather import WeatherError

CALENDAR_BUDGET = 8  # seconds

KINDS = ("morning", "evening", "weekly", "markdown")

# Telegram allows 4096 UTF-16 code units per message. Hermes cron (default `cron.wrap_response`) puts a header with
# the job name and a footer line around the script's output, so a digest stays well below that to leave room for
# the wrapper.
MESSAGE_LIMIT = 3800

WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
EVENING_QUESTION = "Was beschäftigt dich, was steht morgen an? Antworte einfach hier."
WEEKLY_END = "Antworte hier oder öffne das Dashboard."
INBOX_SHOWN = 10
SOMEDAY_SHOWN = 3
DONE_DAYS_WEEKLY = 7
DONE_DAYS_MARKDOWN = 30
MARKDOWN_SPECIAL = set("\\`*_[]<>#|~!")


def units(text: str) -> int:
    """The length as Telegram counts it: UTF-16 code units, so an emoji counts two."""
    return len(text.encode("utf-16-le")) // 2


def more(n: int) -> str:
    return f"+{n} weitere"


@dataclass(frozen=True)
class Section:
    heading: tuple[str, ...]
    items: tuple[str, ...]
    total: int  # how many there are, shown or not


def fit(head: list[str], sections: list[Section], tail: list[str], limit: int = MESSAGE_LIMIT) -> str:
    """Head, sections and tail as one text of at most `limit` UTF-16 units. Head, tail and every section's heading
    are always there; item lines are added in order while they fit, and a section that cannot show all of its
    `total` ends with "+N weitere". Room for each later section's heading and its "+N weitere" is kept free."""
    def size(lines) -> int:
        return sum(units(line) + 1 for line in lines)  # each line with its newline; the last one is spare

    def minimum(s: Section) -> int:
        return size(s.heading) + (size([more(s.total)]) if s.total else 0)

    used = size(head) + size(tail) + sum(minimum(s) for s in sections)
    out = list(head)
    for s in sections:
        used += size(s.heading) - minimum(s)
        out += s.heading
        shown = 0
        for line in s.items:
            rest = s.total - shown - 1
            need = size([line]) + (size([more(rest)]) if rest > 0 else 0)
            if used + need > limit:
                break
            out.append(line)
            used += size([line])
            shown += 1
        if s.total > shown:
            out.append(more(s.total - shown))
            used += size([out[-1]])
    out += tail
    return "\n".join(out)


def md(text: str) -> str:
    """Text with Markdown's special characters escaped, so a title cannot add headings, links or markup."""
    return "".join("\\" + ch if ch in MARKDOWN_SPECIAL else ch for ch in text)


class Digests:
    def __init__(self, store: Store, clock: Callable[[], datetime], calendar=None, weather=None):
        self.store = store
        self.clock = clock
        self.calendar = calendar  # merlin_desk.calendar.Calendar or None: today's events in the morning
        self.weather = weather  # merlin_desk.weather.Weather or None: tomorrow's weather (evening, review)

    def build(self, kind: str) -> str:
        if kind not in KINDS:
            raise ValueError(kind)
        return getattr(self, kind)()

    # -- helpers -----------------------------------------------------------------------------------------------

    def _days(self, stamp: str) -> int:
        start = datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc).date()
        return (self.clock().astimezone(timezone.utc).date() - start).days

    def _waited(self, stamp: str | None) -> str:
        if not stamp:
            return ""
        days = self._days(stamp)
        return ", seit heute" if days <= 0 else ", seit 1 Tag" if days == 1 else f", seit {days} Tagen"

    @staticmethod
    def _line(t: Task, area: bool = True) -> str:
        return f"• #{t.id} {t.title}" + (f" ({t.area})" if area else "")

    def _areas(self, list_name: str) -> list[str]:
        """The areas that occur in a list: the configured ones in config order, then the others by name."""
        found = self.store.area_counts(list_name)
        known = [a for a in self.store.areas.names if a in found]
        return known + sorted(a for a in found if a not in self.store.areas.names)

    # -- the digests -------------------------------------------------------------------------------------------

    def morning(self) -> str:
        head = [f"Guten Morgen! Heute ist {WEEKDAYS[self.clock().weekday()]}."]
        sections = []
        today = self._today()
        if today is not None:
            sections.append(today)
        for area in self._areas("naechste"):
            page = self.store.list("naechste", area=area, order="oldest", limit=MAX_LIMIT)
            if page.total:
                sections.append(Section(("", f"{area[:1].upper()}{area[1:]}:"),
                                        tuple(self._line(t, area=False) for t in page.items), page.total))
        at = 1 if today is not None else 0  # the calendar first, then the next actions
        if len(sections) > at:
            sections.insert(at, Section(("", "Deine nächsten Schritte:"), (), 0))
        else:
            sections.append(Section(("", "Keine nächsten Schritte – ein guter Moment, den Eingang zu sortieren."),
                                    (), 0))
        counts = self.store.counts()
        tail = ["", f"Eingang: {counts['eingang']} zu sortieren · Warten auf: {counts['warten']}"]
        return fit(head, sections, tail)

    def _today(self) -> Section | None:
        return self._day(0, "Heute")

    def _listing(self, day: date):
        """(listing, None) or (None, a short section saying why the calendar is missing). The calendar gets
        CALENDAR_BUDGET seconds, so the digest script (which waits 20) still gets the tasks when Google hangs."""
        try:
            return self.calendar.events(day, day, deadline=self.calendar.google.clock() + CALENDAR_BUDGET), None
        except GoogleError as e:
            return None, Section(("", "Kalender:"), (f"• {e}",), 1)
        except Exception as e:  # the tasks must still come; only the error's type goes to the log
            print(f"calendar error type={type(e).__name__}", file=sys.stderr, flush=True)
            return None, Section(("", "Kalender:"), ("• gerade nicht lesbar",), 1)

    def _day(self, offset: int, word: str) -> Section | None:
        """The events of today (offset 0, "Heute") or tomorrow (1, "Morgen"), or None without a calendar."""
        if self.calendar is None:
            return None
        day = self.calendar.clock().date() + timedelta(days=offset)
        listing, failed = self._listing(day)
        if failed is not None:
            return failed
        notes = tuple(f"• {n}" for n in listing.notes())
        if not listing.events:
            return Section(("", f"{word} keine Termine."), notes, len(notes))
        lines = tuple(f"• {when(e, day)} {e.title} ({where(e)})" for e in listing.events)
        return Section(("", f"{word} im Kalender:"), lines + notes, len(lines) + len(notes))

    def _first_on_monday(self) -> Section | None:
        """The first event of the coming Monday (the first with a time, else the first all-day one)."""
        if self.calendar is None:
            return None
        today = self.calendar.clock().date()
        monday = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        listing, failed = self._listing(monday)
        if failed is not None:
            return failed
        timed = [e for e in listing.events if not e.all_day] or list(listing.events)
        if not timed:
            return Section(("", "Montag: keine Termine."), (), 0)
        e = timed[0]
        return Section(("", f"Montag, erster Termin: {when(e, monday)} {e.title} ({where(e)})"), (), 0)

    def _weather_tomorrow(self) -> Section | None:
        """One line with tomorrow's weather at the configured place, or None without one."""
        if self.weather is None:
            return None
        day = self.weather.clock().date() + timedelta(days=1)
        try:
            forecast = self.weather.forecast(day)
            line = f"{forecast.emoji()} Morgen in {self.weather.place}: {forecast.text()}"
        except WeatherError as e:
            line = f"Wetter morgen in {self.weather.place}: {e}"
        except Exception as e:  # the tasks must still come; only the error's type goes to the log
            print(f"weather error type={type(e).__name__}", file=sys.stderr, flush=True)
            line = f"Wetter morgen in {self.weather.place}: gerade nicht abrufbar"
        return Section(("", line), (), 0)

    def evening(self) -> str:
        page = self.store.list("naechste", order="oldest", limit=MAX_LIMIT)
        sections = [s for s in (self._weather_tomorrow(), self._day(1, "Morgen")) if s is not None]
        if page.total:  # after the weather and the calendar, like the morning
            sections.append(Section(("", f"Offen in Nächste Schritte: {page.total}"),
                                    tuple(self._line(t) for t in page.items), page.total))
        else:
            sections.append(Section(("", "Keine offenen nächsten Schritte."), (), 0))
        return fit(["Guten Abend!"], sections, ["", EVENING_QUESTION])

    def weekly(self) -> str:
        inbox = self.store.list("eingang", order="oldest", limit=INBOX_SHOWN)
        waiting = self.store.list("warten", order="waiting", limit=MAX_LIMIT)
        someday = self.store.list("irgendwann", order="oldest", limit=SOMEDAY_SHOWN)
        done = self.store.counts(closed_days=DONE_DAYS_WEEKLY)["erledigt"]
        # the review replaces Sunday's evening digest, so it carries tomorrow's weather too
        sections = [s for s in (self._weather_tomorrow(), self._first_on_monday()) if s is not None]
        if inbox.total:
            sections.append(Section(("", f"Eingang ({inbox.total}), die ältesten zuerst:"),
                                    tuple(self._line(t) for t in inbox.items), inbox.total))
        else:
            sections.append(Section(("", "Eingang: leer – alles sortiert."), (), 0))
        if waiting.total:
            sections.append(Section(
                ("", f"Warten auf ({waiting.total}), am längsten zuerst:"),
                tuple(f"{self._line(t)} – {t.waiting_for or '?'}{self._waited(t.waiting_since)}"
                      for t in waiting.items), waiting.total))
        else:
            sections.append(Section(("", "Warten auf: auf niemanden – gut so."), (), 0))
        if someday.total:
            sections.append(Section(("", f"Irgendwann/Vielleicht: {someday.total}, die ältesten:"),
                                    tuple(self._line(t) for t in someday.items), someday.total))
        else:
            sections.append(Section(("", "Irgendwann/Vielleicht: leer."), (), 0))
        tail = ["", f"Erledigt in den letzten {DONE_DAYS_WEEKLY} Tagen: {done}", "", WEEKLY_END]
        return fit(["Wochenrückblick"], sections, tail)

    def markdown(self) -> str:
        """All open lists and Erledigt of the last 30 days, complete (a file, not a message, so it is not cut)."""
        when = self.clock().strftime("%Y-%m-%d %H:%M")
        out = [f"> Erzeugt von merlin-desk am {when}. Änderungen an dieser Datei gehen beim nächsten Abruf "
               "verloren.", "", "# Aufgaben"]
        for name in OPEN_LISTS + ("erledigt",):
            closed_days = DONE_DAYS_MARKDOWN if name == "erledigt" else None
            tasks, total, page_no = [], 0, 1
            while True:
                page = self.store.list(name, page=page_no, limit=MAX_LIMIT, order="oldest",
                                       closed_days=closed_days)
                total = page.total
                tasks += page.items
                if not page.items or page_no >= page.pages:
                    break
                page_no += 1
            title = f"{LIST_NAMES[name]} (letzte {DONE_DAYS_MARKDOWN} Tage)" if closed_days else LIST_NAMES[name]
            out += ["", f"## {title} ({total})", ""]
            out += [self._md_line(t) for t in tasks] or ["(leer)"]
        return "\n".join(out) + "\n"

    @staticmethod
    def _md_line(t: Task) -> str:
        parts = [md(t.area)]
        if t.list == "warten" and t.waiting_for:
            parts.append(f"wartet auf {md(t.waiting_for)} seit {(t.waiting_since or '')[:10]}")
        if t.list == "erledigt" and t.closed:
            parts.append(f"erledigt am {t.closed[:10]}")
        return f"- #{t.id} {md(t.title)} ({', '.join(parts)})"
