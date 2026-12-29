"""merlin-desk command line (run as the service user).

  python3 -m merlin_desk update [--check] [--yes] [--to vX.Y.Z] [--force]
                                                   install the newest release published by you on GitHub
  python3 -m merlin_desk serve                     the MCP endpoint for the chat agent (127.0.0.1, [server] port)
                                                   with the digests (GET /digest/morning|evening|weekly|markdown)
                                                   and the dashboard for the owner (127.0.0.1, [dashboard] port)
  python3 -m merlin_desk access                    print the access report: which client may use which tool
  python3 -m merlin_desk config-check              can this code read the installed config?
  python3 -m merlin_desk version

Tasks (German output, for the owner; source "cli"):
  add "<title>" [--area A] [--list L] [--note N] [--person P] [--force]
                                                   capture a task (a likely duplicate of an open one is refused)
  list [--list L] [--area A] [--page N] [--oldest] the open lists, or one list
  move <id> <list> [--person P] [--force]          move a task (warten needs --person; a closed task that is
                                                   likely the same as an open one is refused)
  done <id>                                        tick a task off
  edit <id> [--title T] [--note N] [--area A] [--person P] [--force]
  show <id>                                        a task and its history
  find <text>                                      open tasks like the text, best first
  rules | rule-add <phrase> <area> | rule-remove <id>
                                                   the rules that choose a task's area
"""
from __future__ import annotations

import argparse
import secrets
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import access, accessmap, bridge, config, dashboard, google, updater
from .calendar import Calendar
from .store import LIST_NAMES, OPEN_LISTS, LISTS, DuplicateError, Event, Store, StoreError, Task
from .version import __version__
from .weather import Weather


def now() -> datetime:
    return datetime.now(timezone.utc)


def cmd_config_check(_: argparse.Namespace) -> int:
    paths = config.Paths.default()
    update = config.load_update(paths.config)
    areas = config.load_areas(paths.config)
    server = config.load_server(paths.config)
    desk = config.load_dashboard(paths.config, server)
    clients = ", ".join(paths.tokens(required=False)) or "none"
    print(f"config ok (updates {'on' if update else 'off'}, areas: {', '.join(areas.names)}, port {server.port}, "
          f"clients: {clients})")
    print(f"dashboard port {desk.port}, login {'on' if desk.login else 'off'}, "
          f"origin {desk.origin or 'from Host'}")
    cal = config.load_calendar(paths.config).with_areas(areas)
    signed = (paths.conf / google.TOKEN_FILE).is_file() and (paths.conf / google.CLIENT_FILE).is_file()
    reads = ", ".join(f"{c} ({a})" for c, a in cal.read) or "nothing"
    print(f"calendar {'on' if signed else 'off (run google-login)'}, reads: {reads}, time zone {cal.timezone}")
    weather = config.load_weather(paths.config)
    if weather is None:
        print("weather off (no [weather])")
    else:
        print(f"weather for {weather.place}")  # the coordinates stay in the config
    mail = config.load_mail(paths.config, paths.conf)
    if mail is None:
        print("mail off (no [mail])")
    else:  # hosts and addresses stay in the config
        missing = [name for name, account in mail[0].items() if not account.password_file.is_file()]
        token = (paths.conf / "mailcheck.token").is_file()
        print(f"mail on, mailboxes: {', '.join(sorted(mail[0]))}"
              + (f"; no password yet for: {', '.join(sorted(missing))}" if missing else "")
              + ("" if token else "; no token for the check yet (mailcheck.token)"))
    shown = config.load_access(paths.config)
    if shown is not None:  # the directory stays in the config
        print(f"access report on, settings page shows: {', '.join(name for name, _ in shown.services) or 'nothing'}")
    return 0


def access_report(paths: config.Paths, mcp: bridge.Bridge) -> dict:
    mail = mcp.mail.accounts if mcp.mail is not None else None
    return access.report(config.NAME, __version__, mcp, paths.token_files(), access.credentials(paths, mail), now())


def publish_access(paths: config.Paths, mcp: bridge.Bridge, cfg: config.AccessConfig | None) -> None:
    """Write the access report when [access] asks for it. A failure is said, it never stops the service."""
    if cfg is None:
        return
    try:
        access.write(access_report(paths, mcp), cfg.dir, cfg.name)
    except Exception as e:  # whatever goes wrong here, the tasks and the dashboard must still start
        print(f"access report not written: {type(e).__name__}", file=sys.stderr)


def cmd_access(_: argparse.Namespace) -> int:
    import json

    paths = config.Paths.default()
    with open_store() as store:
        mcp = bridge.Bridge(store, paths.tokens(required=False), None, paths.state,
                            clock=lambda: datetime.now().astimezone(), mail=make_mail(paths))
        print(json.dumps(access_report(paths, mcp), ensure_ascii=False, indent=1, sort_keys=True))
    return 0


REDIRECT = "http://127.0.0.1:8775/"  # loopback redirect of the installed-app flow; nothing needs to listen there


def make_calendar(paths: config.Paths) -> Calendar | None:
    """The calendar, or None until the owner signed in (google-client.json and google-token in the config dir)."""
    client_file, token_file = paths.conf / google.CLIENT_FILE, paths.conf / google.TOKEN_FILE
    if not (client_file.is_file() and token_file.is_file()):
        return None
    areas = config.load_areas(paths.config)
    cfg = config.load_calendar(paths.config).with_areas(areas)
    return Calendar(google.Google(google.load_client(client_file), token_file), paths.state, cfg.read,
                    (areas.default, *(a for a in areas.names if a != areas.default)), cfg.timezone)


def make_mail(paths: config.Paths, log=None):
    """The mail tools, or None without a [mail] section."""
    from agent_tool_base import mailtools

    found = config.load_mail(paths.config, paths.conf)
    if found is None:
        return None
    return mailtools.MailTools(found[0], found[1], paths.state, log=log)


def make_weather(paths: config.Paths) -> Weather | None:
    """Tomorrow's weather for the evening digest, or None without a [weather] section."""
    cfg = config.load_weather(paths.config)
    if cfg is None:
        return None
    return Weather(cfg.place, cfg.latitude, cfg.longitude, config.load_calendar(paths.config).timezone)


def cmd_google_login(a: argparse.Namespace) -> int:
    """Sign in to Google once: print the address to open, read back the address the browser landed on."""
    paths = config.Paths.default()
    paths.conf.mkdir(parents=True, exist_ok=True, mode=0o700)
    client_file = paths.conf / google.CLIENT_FILE
    if a.client:
        google.load_client(Path(a.client))  # refuse a wrong file before copying it
        google.write_secret(client_file, Path(a.client).read_bytes())
    client = google.load_client(client_file)
    g = google.Google(client, paths.conf / google.TOKEN_FILE)
    verifier, challenge = google.pkce()
    state = secrets.token_urlsafe(16)
    print("1. Öffne diese Adresse im Browser und stimme zu (bei „App nicht überprüft“: Erweitert, dann weiter):\n")
    print(google.auth_url(client, REDIRECT, state, challenge))
    print("\n2. Der Browser landet danach auf einer Seite, die nicht lädt (http://127.0.0.1:8775/...).")
    print("   Kopiere die ganze Adresse aus der Adresszeile und füge sie hier ein.\n")
    try:
        pasted = input("Adresse: ")
    except (EOFError, KeyboardInterrupt):
        print("\nAbgebrochen.", file=sys.stderr)
        return 1
    g.exchange(google.code_from(pasted, state), REDIRECT, verifier)
    cal = make_calendar(paths)
    names = []
    for area in cal.areas:
        cal.own_id(area)
        names.append(f"„Merlin {area}“")
    if len(names) == 1:
        print(f"Angemeldet. Der Kalender {names[0]} ist bereit. Blende ihn in Google Kalender ein.")
    else:
        listed = ", ".join(names[:-1]) + " und " + names[-1]
        print(f"Angemeldet. Die Kalender {listed} sind bereit. Blende sie in Google Kalender ein.")
    return 0


def cmd_calendar_check(_: argparse.Namespace) -> int:
    cal = make_calendar(config.Paths.default())
    if cal is None:
        print("Der Kalender ist noch nicht angemeldet: python3 -m merlin_desk google-login --client <datei>",
              file=sys.stderr)
        return 1
    today = cal.clock().date()
    listing = cal.events(today, today + timedelta(days=6))
    own = sum(1 for e in listing.events if e.own)
    print(f"Kalender ok: {len(listing.events)} Termine in den nächsten 7 Tagen ({own} davon in Merlins Kalender).")
    for note in listing.notes():
        print(note)
    return 1 if listing.unreadable else 0


def cmd_serve(_: argparse.Namespace) -> int:
    """Run the MCP endpoint and the dashboard until the service is stopped."""
    paths = config.Paths.default()
    tokens = paths.tokens()
    server = config.load_server(paths.config)
    desk = config.load_dashboard(paths.config, server)
    update = config.load_update(paths.config)
    desk_token = paths.dashboard_token()
    try:
        shown = config.load_access(paths.config)
    except config.ConfigError as e:  # the tasks must not stop over the settings page; config-check names the error
        print(f"access off: {e}", file=sys.stderr)
        shown = None
    weather = make_weather(paths)
    with open_store() as store:
        try:
            try:
                cal = make_calendar(paths)
            except google.GoogleError as e:  # a broken client file must not stop the tasks
                print(f"calendar off: {e}", file=sys.stderr)
                cal = None
            try:
                mail = make_mail(paths, log=lambda line: print(f"mail {line}", flush=True))
            except config.ConfigError as e:  # a broken [mail] must not stop the tasks; config-check names the error
                print(f"mail off: {e}", file=sys.stderr)
                mail = None
            mcp = bridge.Bridge(store, tokens, update, paths.state, clock=lambda: datetime.now().astimezone(),
                                calendar=cal, weather=weather, mail=mail)
            httpd = bridge.listen(mcp, server.port)
        except OSError as e:
            print(f"cannot listen on {bridge.ADDRESS}:{server.port}: {type(e).__name__}", file=sys.stderr)
            return 1
        try:
            reports = (lambda: accessmap.load(shown.dir, shown.services)) if shown else None
            deskd = dashboard.listen(dashboard.Dashboard(store, desk_token, login=desk.login, origin=desk.origin,
                                                         clock=now, access=reports), desk.port)
        except OSError as e:
            httpd.server_close()
            print(f"config error: [dashboard] port {desk.port} cannot be used on {dashboard.ADDRESS} "
                  f"({type(e).__name__}, is it busy?)", file=sys.stderr)
            return 1
        updater.mark_running(paths.state)
        publish_access(paths, mcp, shown)
        print(f"merlin-desk {__version__} listening on {bridge.ADDRESS}:{server.port} "
              f"(clients: {', '.join(tokens)}), dashboard on {dashboard.ADDRESS}:{desk.port}", flush=True)
        desk_thread = threading.Thread(target=deskd.serve_forever, name="dashboard", daemon=True)
        desk_thread.start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            deskd.shutdown()
            desk_thread.join()
            deskd.server_close()
            httpd.server_close()
    return 0


def open_store() -> Store:
    paths = config.Paths.default()
    return Store.open(paths.state, config.load_areas(paths.config), lambda: now())


def when(stamp: str, date_only: bool = False) -> str:
    """2026-12-02T10:15:00Z as 2026-12-02 10:15 UTC (or only the date)."""
    return stamp[:10] if date_only else f"{stamp[:10]} {stamp[11:16]} UTC"


def line(t: Task) -> str:
    text = f"#{t.id}  {t.title}  [{t.area}]"
    if t.list == "warten" and t.waiting_for:
        text += f"  wartet auf {t.waiting_for} seit {when(t.waiting_since, True)}"
    if t.list == "erledigt" and t.closed:
        text += f"  erledigt am {when(t.closed, True)}"
    return text


def duplicate(t: Task) -> int:
    print(f"Schon offen: #{t.id} {t.title} ({LIST_NAMES[t.list]}) – mit --force trotzdem anlegen", file=sys.stderr)
    return 1


def cmd_add(a: argparse.Namespace) -> int:
    with open_store() as s:
        r = s.add(a.title, note=a.note, list=a.list, area=a.area, area_reason="gesagt" if a.area else None,
                  person=a.person, source="cli", force=a.force)
    if not r.created:
        return duplicate(r.duplicate_of)
    why = {"gesagt": "", "geschaetzt": ", geschätzt", "standard": ", Standard"}.get(r.area_reason, "")
    if r.area_reason == "regel":
        why = f", Regel „{r.rule.phrase}“"
    print(f"Angelegt #{r.task.id} in {LIST_NAMES[r.task.list]} ({r.task.area}{why})")
    return 0


def cmd_list(a: argparse.Namespace) -> int:
    with open_store() as s:
        page = s.list(list=a.list, area=a.area, page=a.page, limit=20, order="oldest" if a.oldest else "newest")
    if not page.total:
        print("Keine Aufgaben.")
        return 0
    for name in (a.list,) if a.list else OPEN_LISTS:
        tasks = [t for t in page.items if t.list == name]
        if tasks:
            print(f"{LIST_NAMES[name]}:")
            for t in tasks:
                print("  " + line(t))
    print(f"Seite {page.page} von {page.pages} ({page.total} Aufgaben)")
    return 0


def cmd_move(a: argparse.Namespace) -> int:
    try:
        with open_store() as s:
            t = s.move(a.id, a.to, person=a.person, source="cli", force=a.force)
    except DuplicateError as e:
        print(f"{e} – mit --force trotzdem verschieben", file=sys.stderr)
        return 1
    print(f"#{t.id} steht jetzt in {LIST_NAMES[t.list]}")
    return 0


def cmd_done(a: argparse.Namespace) -> int:
    with open_store() as s:
        t = s.done(a.id, source="cli")
    print(f"Erledigt: #{t.id} {t.title}")
    return 0


def describe(e: Event) -> str:
    if e.field == "list":
        return f"angelegt in {LIST_NAMES[e.new]}" if e.old is None else f"{LIST_NAMES[e.old]} → {LIST_NAMES[e.new]}"
    if e.field == "person":
        return f"wartet auf {e.new}" if e.old is None else f"Warten auf {e.old} → {e.new}"
    if e.field == "area":
        return f"Bereich {e.old} → {e.new}"
    if e.field == "title":
        return f"Titel „{e.old}“ → „{e.new}“"
    return "Notiz entfernt" if e.new is None else "Notiz geändert"


def cmd_edit(a: argparse.Namespace) -> int:
    with open_store() as s:
        r = s.change(a.id, title=a.title, note=a.note, area=a.area, person=a.person, source="cli", force=a.force)
        if r.duplicate_of is not None:
            return duplicate(r.duplicate_of)
        events = s.history(a.id)[-len(r.changed):]
    print(f"Geändert #{a.id}: " + ", ".join(describe(e) for e in events))
    return 0


def cmd_show(a: argparse.Namespace) -> int:
    with open_store() as s:
        t, events = s.get(a.id), s.history(a.id)
    print(f"#{t.id} {t.title}")
    print(f"Liste: {LIST_NAMES[t.list]}")
    print(f"Bereich: {t.area}")
    if t.waiting_for:
        print(f"Wartet auf: {t.waiting_for} seit {when(t.waiting_since)}")
    if t.closed:
        print(f"Erledigt am: {when(t.closed)}")
    if t.note:
        print(f"Notiz: {t.note}")
    print(f"Angelegt: {when(t.created)} ({t.source})")
    print("Verlauf:")
    for e in events:
        print(f"  {when(e.at)}: {describe(e)} ({e.source})")
    return 0


def cmd_find(a: argparse.Namespace) -> int:
    with open_store() as s:
        found = s.find(a.text)
    if not found:
        print("Nichts gefunden.")
    for t in found:
        print(f"{line(t)}  ({LIST_NAMES[t.list]})")
    return 0


def cmd_rules(_: argparse.Namespace) -> int:
    with open_store() as s:
        rules = s.rules()
    if not rules:
        print("Keine Regeln.")
    for r in rules:
        mark = "" if r.configured else "  (Bereich nicht mehr konfiguriert)"
        print(f"#{r.id}  „{r.phrase}“ → {r.area}{mark}")
    return 0


def cmd_rule_add(a: argparse.Namespace) -> int:
    with open_store() as s:
        r = s.add_rule(a.phrase, a.area)
    print(f"Regel #{r.id}: „{r.phrase}“ → {r.area}")
    return 0


def cmd_rule_remove(a: argparse.Namespace) -> int:
    with open_store() as s:
        r = s.remove_rule(a.id)
    print(f"Regel #{r.id} entfernt: „{r.phrase}“ → {r.area}")
    return 0


def cmd_update(a: argparse.Namespace) -> int:
    """Install the newest release published by you on GitHub (see [update] in config.toml), together with the
    newest agent-tool-selfupdate that selfupdate.toml allows."""
    paths = config.Paths.default()
    cfg = config.load_update(paths.config)
    if cfg is None:
        print("update is off: add an [update] section (repo, publisher) to config.toml", file=sys.stderr)
        return 2
    try:
        p = updater.plan(cfg, to=a.to)
    except updater.UpdateRefused as e:
        print(f"no update: {e}", file=sys.stderr)
        return 1
    print(p.summary())
    if a.check:
        print(p.notes(500) if p.newer else "up to date")
        return 0
    if not (p.newer or a.force):
        print("nothing to do")
        return 0
    if not a.yes and input(f"install {p.target}? [y/N] ").strip().lower() != "y":
        return 1
    status = updater.update(cfg, paths.state, to=a.to, force=a.force)
    return 0 if status in ("updated", "current") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="merlin_desk", description="The desk of a personal-assistant chat agent.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("config-check").set_defaults(fn=cmd_config_check)
    sub.add_parser("access").set_defaults(fn=cmd_access)
    sub.add_parser("serve").set_defaults(fn=cmd_serve)
    gl = sub.add_parser("google-login", help="einmal bei Google anmelden (Kalender)")
    gl.add_argument("--client", help="die heruntergeladene OAuth-Client-Datei (Desktop-App), wird übernommen")
    gl.set_defaults(fn=cmd_google_login)
    sub.add_parser("calendar-check", help="prüft den Zugriff auf die Kalender").set_defaults(fn=cmd_calendar_check)
    sub.add_parser("version").set_defaults(fn=lambda _: print(__version__) or 0)
    up = sub.add_parser("update")
    up.add_argument("--check", action="store_true", help="only say what would be installed")
    up.add_argument("--yes", action="store_true", help="do not ask before installing")
    up.add_argument("--to", help="install this tag instead of the newest release (only releases with a selfupdate.toml)")
    up.add_argument("--force", action="store_true", help="also install an older version (never the installed one)")
    up.set_defaults(fn=cmd_update)

    add = sub.add_parser("add", help="Aufgabe anlegen")
    add.add_argument("title")
    add.add_argument("--area", help="Bereich (so gesagt)")
    add.add_argument("--list", choices=OPEN_LISTS, default="eingang")
    add.add_argument("--note")
    add.add_argument("--person", help="auf wen gewartet wird (bei --list warten)")
    add.add_argument("--force", action="store_true", help="auch anlegen, wenn eine ähnliche Aufgabe offen ist")
    add.set_defaults(fn=cmd_add)
    ls = sub.add_parser("list", help="Aufgaben zeigen")
    ls.add_argument("--list", choices=LISTS)
    ls.add_argument("--area")
    ls.add_argument("--page", type=int, default=1)
    ls.add_argument("--oldest", action="store_true", help="älteste zuerst")
    ls.set_defaults(fn=cmd_list)
    mv = sub.add_parser("move", help="Aufgabe verschieben")
    mv.add_argument("id", type=int)
    mv.add_argument("to", choices=LISTS)
    mv.add_argument("--person")
    mv.add_argument("--force", action="store_true", help="auch verschieben, wenn eine ähnliche Aufgabe offen ist")
    mv.set_defaults(fn=cmd_move)
    done = sub.add_parser("done", help="Aufgabe erledigen")
    done.add_argument("id", type=int)
    done.set_defaults(fn=cmd_done)
    ed = sub.add_parser("edit", help="Aufgabe ändern")
    ed.add_argument("id", type=int)
    ed.add_argument("--title")
    ed.add_argument("--note", help='"" entfernt die Notiz')
    ed.add_argument("--area")
    ed.add_argument("--person")
    ed.add_argument("--force", action="store_true")
    ed.set_defaults(fn=cmd_edit)
    show = sub.add_parser("show", help="Aufgabe mit Verlauf")
    show.add_argument("id", type=int)
    show.set_defaults(fn=cmd_show)
    find = sub.add_parser("find", help="offene Aufgaben suchen")
    find.add_argument("text")
    find.set_defaults(fn=cmd_find)
    sub.add_parser("rules", help="Bereichsregeln zeigen").set_defaults(fn=cmd_rules)
    ra = sub.add_parser("rule-add", help="Bereichsregel anlegen")
    ra.add_argument("phrase")
    ra.add_argument("area")
    ra.set_defaults(fn=cmd_rule_add)
    rr = sub.add_parser("rule-remove", help="Bereichsregel entfernen")
    rr.add_argument("id", type=int)
    rr.set_defaults(fn=cmd_rule_remove)

    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except config.ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 1
    except (StoreError, google.GoogleError) as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
