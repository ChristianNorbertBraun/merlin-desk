# merlin-desk

The desk of a personal-assistant chat agent. It keeps the owner's tasks in the lists of
[Getting Things Done](https://gettingthingsdone.com/) and offers three ways in: tools for the chat agent (MCP), a
dashboard for the phone, and short digests in the morning, in the evening and on Sundays.

Built for a [Hermes](https://github.com/NousResearch/hermes-agent) agent called Merlin on a Raspberry Pi, run by its
own unix user. Being built: this README describes the goal; the version number says what exists.

```
chat agent ── aufgaben_* tools (MCP, bearer token) ──▶ merlin-desk 127.0.0.1:8773 ─┐
phone ── tailscale serve (tailnet only) ──▶ dashboard 127.0.0.1:8774 ──────────────┼─▶ one SQLite store
Hermes cron script ── digest (token) ──▶ morning / evening / Sunday text ──────────┘
```

## The lists

| List | GTD | What goes there |
|---|---|---|
| Eingang | Inbox | everything captured and not sorted yet; every new task starts here |
| Nächste Schritte | Next Actions | sorted and doable |
| Warten auf | Waiting For | someone else has to act; with who and since when |
| Irgendwann/Vielleicht | Someday/Maybe | not now, maybe later |
| Erledigt | (logbook) | done, with the date |

Nothing is ever deleted: a dropped task is hidden, and every move is kept. Each task has one area (`privat` or
`beruflich` by default); rules such as "a client's name means beruflich" set it when the owner does not say.
A task that is already open is not created twice: the desk finds likely duplicates itself, so the agent does not
need to read the lists into its context.

Due dates, a "today" list and projects are left out on purpose. In GTD a date belongs in the calendar.

## Ways in

- **Tools** (German names, for the chat agent): list, add (one or several), move between lists, change, find by
  description, and the area rules.
- **Dashboard**: one page per list with counts, a capture bar at the bottom, a "+" on every list, a tap to tick a
  task off or move it, drag and drop between the lists on a desktop. Works without script, reachable only on the
  tailnet, installable on the iPhone home screen.
- **Digests**: the Next Actions in the morning, tomorrow's weather, the open ones and "what's on your mind?" in the
  evening, and a weekly review (with the weather too) on Sunday. Plain text from the store, no model involved.

## The MCP endpoint

`python3 -m merlin_desk serve` runs the endpoint for the chat agent on `127.0.0.1` (port from `[server] port`,
default 8773), path `/mcp`, JSON-RPC over HTTP (`initialize`, `tools/list`, `tools/call`; protocol versions
2025-06-18, 2025-03-26 and 2024-11-05). Each client has its own bearer token in `~/.config/merlin-desk/token-<client>`
(at least 32 characters of letters, digits, `-` and `_`, mode 600):

```sh
umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.config/merlin-desk/token-merlin
```

Requests need a loopback `Host`, no `Origin` header (browsers are refused), at most 100 kB and at most 10 per batch.
The same port and tokens also serve the digests (`GET /digest/<kind>`, see below).
The log (stdout, the journal) has one line per request with the client, the tool and the sizes, never task text.

Tools (German, the agent reports back the lines they return):

| Tool | What it does |
|---|---|
| `aufgaben_liste` | the tasks of one list or all open lists, with counts per list, 20 per page (`seite`) |
| `aufgaben_anlegen` | 1 to 20 tasks, one answer line each; a likely duplicate is not created (`schon da: …`) |
| `aufgabe_verschieben` | move a task; `erledigt` ticks it off, `verworfen` drops it, `warten` needs `warten_auf` |
| `aufgabe_aendern` | change title, note, area or the person waited on |
| `aufgaben_finden` | the best open matches for a description ("die Brille ist abgeholt") |
| `bereich_regel_anlegen`, `bereich_regeln`, `bereich_regel_entfernen` | the area rules |
| `desk_update_check`, `desk_update_apply` | installed and newest version, start an update (needs `[update]`) |
| `mail_liste`, `mail_lesen`, `mail_verschieben`, `mail_entwurf` | the owner's mailboxes (needs `[mail]`, see Mail) |

The service runs as a systemd user unit of the service user: copy `examples/merlin-desk.service` to
`~/.config/systemd/user/`, then `systemctl --user daemon-reload && systemctl --user enable --now merlin-desk`
(and `loginctl enable-linger <user>` once, so it runs without a login). `python3 -m merlin_desk config-check` shows
the port and the clients it found.

## The dashboard

`serve` also starts the dashboard for the owner on `127.0.0.1` (port from `[dashboard] port`, default 8774; it must
differ from the MCP port, and a busy port stops the service with a config error). One page per list (Eingang,
Nächste Schritte, Warten auf, Irgendwann/Vielleicht, and Erledigt of the last 30 days) with counts, a filter by area,
a capture bar at the bottom edge that captures into Eingang (the area rules decide unless the owner picks an area),
a "+" at the top of every open list that unfolds a form adding a task straight into that list (Warten auf asks for
the person),
and per task a round tick that marks it done plus a "⋯" menu to move it, wait on someone, switch its area or edit its title and description (addresses in a description become links that open in a new tab without a referrer). A likely duplicate is shown as "schon da: …"
with a button to add it anyway. After a task is ticked off or dropped (Verwerfen) the page offers "Rückgängig" for
15 minutes, which puts it back where it was (in Warten auf with the same person and date). Nothing is deleted.

On screens from 900 px width the lists stand side by side as a board, and a task can be dragged into another list:
the drop sends the same request as the buttons of the "⋯" menu (onto Erledigt it ticks the task off, onto Warten auf
it asks for the person, out of Erledigt it reopens the task). There is no order inside a list, so nothing is sorted
by dragging. This is the page's only script: one file of its own (`desk.js` under the path token), allowed by
`script-src 'self'`; there is no inline script, and everything else works without it. The page works at 375 px width, follows light and dark mode and can be added to the iPhone
home screen (web app manifest and icons). Every page lives under a secret path token, made on the first start in
`~/.config/merlin-desk/dashboard-token` (mode 600); any other path gets an empty 404. The log has one line per
request with the page name and the status, never the token or task text.

Reach it only through `tailscale serve` on the owner's tailnet (setting that up is done on the machine), for example
with the dashboard port as its target. The URL is then

```
https://<machine>.<tailnet>.ts.net[:<serve port>]/<the token from dashboard-token>/
```

In `config.toml`:

```toml
[dashboard]
port = 8774
login = "owner@example.com"                  # Tailscale-User-Login must be this (set by tailscale serve)
origin = "https://merlin.example.ts.net:8444" # the address in the phone's address bar: scheme, host, port, no path
```

Set `origin`: a change (a POST) is accepted only from that origin, and the proxy may pass another `Host` to the
service. Without it a POST is accepted only when its `Origin` matches the `Host` header.

## Settings: who may do what

The dashboard has a second page, "Einstellungen" (a link under the capture bar), that shows the rights of all your
services in one place: for every chat client the tools it may use at every service, each with its class, and for every
service the credentials it holds (name, kind, there or missing, the day it last changed). It is a view only. Rights are
changed in the config of the service they belong to.

Every service writes its own report at every start, into one shared directory; merlin-desk writes one too and reads
them all for the page:

```toml
[access]
dir = "/srv/agent-access"   # merlin-desk writes merlin-desk.json here and reads the others
services = { bachman = "bachman", jared = "jared", gregory = "gregory", anton = "anton", "merlin-desk" = "merlin-desk" }
                            # the reports the page shows: file name (without .json) = the unix user that must own it
```

Create the directory once as root, writable for every service user but with the sticky bit, so that no user can replace
another user's file: `sudo install -d -m 1777 /srv/agent-access`.

A report is input from another user of the machine, so the page trusts none of it: a file is shown only when it is a
regular file that belongs to the unix user named for it, it is read up to a size limit and checked field by field, and
every value goes into the page as text. A report that is missing, belongs to someone else or does not pass the check
shows up as one sentence that says so; nothing of its content is shown. The same sentence appears when another
user of the machine created a file with a service's name first: the service then cannot write its report (it says
so in its log) until that file is removed. `python3 -m merlin_desk access` prints
merlin-desk's own report.

A report never contains a secret, a path or an id from the private config (no calendar id, no login). The classes:

| Class | Shown as | Meaning | merlin-desk's tools |
|---|---|---|---|
| `own-read` | liest Eigenes | Returns only what you and the people working with you wrote | `aufgaben_liste`, `aufgaben_finden`, `bereich_regeln`, `desk_update_check` |
| `foreign-read` | liest Fremdtext | Returns text that strangers can influence | `termine` (invitations from outside, screened) |
| `internal-write` | ändert intern | Changes something only you see | the other nine tools |
| `outward-write` | schreibt nach außen | Others can see the result, or it cannot be taken back | none |

## Digests

Short German texts, built from the store with no model involved, as plain text (`text/plain; charset=utf-8`) on the
MCP port for any client token (without one: 401):

| Route | What it says |
|---|---|
| `GET /digest/morning` | greeting with the weekday, Nächste Schritte grouped by area, then "Eingang: N zu sortieren · Warten auf: N" |
| `GET /digest/evening` | tomorrow's weather (with `[weather]`) and events (with the calendar), the open Nächste Schritte (count and list) and "Was beschäftigt dich, was steht morgen an?" |
| `GET /digest/weekly` | Wochenrückblick: tomorrow's weather (with `[weather]`), Eingang oldest first (10), Warten auf longest first with the days, Irgendwann/Vielleicht (count and the 3 oldest), done in the last 7 days |
| `GET /digest/markdown` | a read-only Markdown copy of all open lists and Erledigt of the last 30 days |

The three messages stay below 3800 UTF-16 units (`MESSAGE_LIMIT` in `merlin_desk/digest.py`): a Telegram message
holds 4096, and Hermes cron puts a header with the job name and a footer around a script's output. Long lists end
with "+N weitere". The Markdown copy is a file, not a message, and is complete. No digest contains a link.

`examples/desk-digest.py` fetches one digest for a Hermes cron job (`--script`, `--no-agent`); standard library
only. It takes the kind from its own file name, so install it four times. Hermes runs `--script` files only from
`~/.hermes/scripts/` and refuses links that point out of it, so copy the file, do not symlink it:

```sh
for kind in morning evening weekly markdown; do
  install -m 700 examples/desk-digest.py ~/.hermes/scripts/desk-$kind.py
done
```

Its config is `~/.config/merlin-desk/digest.toml` (mode 600, see `examples/desk-digest.toml`): `url` (the MCP
endpoint, http on a loopback address with the port), `token` (a client token, for example the content of
`token-digest`) and, for `desk-markdown.py`, `markdown_path`. The script prints the digest; `desk-markdown.py`
writes the file atomically and prints nothing. On any error it prints one German line and exits 1. On Sunday
evening the weekly digest runs instead of the evening one; that is a schedule on the Hermes side.

## Weather

With a `[weather]` section the evening digest and the Sunday review start with tomorrow's weather at one place, for
example "☁️ Morgen in Berlin: bedeckt, 2 bis 7 °C, ☔ 40 %" (☔ is the chance of rain or snow). The forecast comes
from [Open-Meteo](https://open-meteo.com/) (no account, no key); the request carries only the coordinates, rounded
to two decimals (about a kilometre), and the `[calendar] timezone`, which also decides what "tomorrow" is. When Open-Meteo cannot be reached the line says
"gerade nicht abrufbar" and the rest of the digest comes as usual. Without the section nothing is fetched.

```toml
[weather]
place = "Berlin"      # the name the digest shows
latitude = 52.52      # decimal degrees, for example from the address bar of openstreetmap.org
longitude = 13.41
```

`python3 -m merlin_desk config-check` shows the place's name. Restart the service after a change.

## Command line

As the service user (German output, for the owner):

```sh
python3 -m merlin_desk add "Brille abholen" [--area A] [--list L] [--note N] [--person P] [--force]
python3 -m merlin_desk list [--list L] [--area A] [--page N] [--oldest]
python3 -m merlin_desk move <id> <list> [--person P]     # warten needs --person
python3 -m merlin_desk done <id>
python3 -m merlin_desk edit <id> [--title T] [--note N] [--area A] [--person P] [--force]
python3 -m merlin_desk show <id>                         # with the task's history
python3 -m merlin_desk find "Brille ist abgeholt"
python3 -m merlin_desk rules | rule-add <phrase> <area> | rule-remove <id>
```

Lists: `eingang`, `naechste`, `warten`, `irgendwann`, `erledigt`, `verworfen`. Areas come from `[areas]` in
`config.toml` (see `examples/config.toml`).

## Calendar

Merlin reads the owner's Google calendars and puts appointments with a fixed day or time into calendars of its own,
one per area ("Merlin privat", "Merlin beruflich"), which the owner shows next to his own. It never adds guests or
sends invitations, and it can only change, move or cancel events in its own calendars.

- Scopes: `calendar.app.created` (Merlin's calendars and their events only) and `calendar.events.readonly`.
- Tools: `termin_anlegen` (title, date, optional time, duration, note; the area by the same rules as tasks),
  `termine` (a range of days, all calendars, optionally one area), `termin_absagen` and `termin_bereich` (move an
  event to another area's calendar; both only in Merlin's calendars). The morning digest lists today's events, the evening digest tomorrow's, and the Sunday review names Monday's first event.
- Set up once: in a Google Cloud project of the owner's account enable the Google Calendar API, set the OAuth
  consent screen to "In production" (else the sign-in expires after 7 days), create an OAuth client of type
  "Desktop app" and download its JSON. Then, as the service user:
  `python3 -m merlin_desk google-login --client client_secret.json` and open the printed address; paste the address
  the browser lands on (`http://127.0.0.1:8775/?...`, it does not load). `python3 -m merlin_desk calendar-check`
  confirms access. Restart the service.
- `[calendar] read = { primary = "privat", "<calendar id>" = "beruflich" }` names the calendars Merlin may read and
  their areas (a list of ids gives them the default area). Calendars of other Google accounts: share them with the
  signed-in account ("See all event details") and add their ids. `timezone` defaults to Europe/Berlin.
- The single calendar "Merlin" of 0.8.0 is renamed to "Merlin <default area>" on first use.
- Invitations: an event someone else organised (not the signed-in account, not a calendar in `read`) is marked
  "Einladung von außen". Its title can be written by anyone, so a title with a link, an e-mail address, code-like
  characters, instruction-like words ("ignoriere", "Anweisung", "sende", "curl", …) or more than 100 characters is
  replaced by a note before it reaches the agent or the digest. A heuristic that makes prompt injection harder, not
  impossible. Descriptions, locations and guests are never read out.

## Mail

With `[mail.<name>]` sections Merlin can look into the owner's mailboxes: list a folder, read a mail, move one into
another folder and put a draft into the drafts folder. It cannot send and cannot delete: a draft waits until the
owner sends it from his own mail program, and a move never goes into a trash folder. Nothing is marked as read.

The tools, the access over IMAP and everything that stands between a mail and Merlin are
[agent-tool-base](https://github.com/ChristianNorbertBraun/agent-tool-base) (its README, section "Mail"), shared with
the owner's other services that hold a mailbox. In short:

- A mail's text reaches Merlin without HTML, without anything hidden from a human reader and with links replaced by
  their host (`[Link 1: example.org]`).
- A mail about a password, a sign-in code or a confirmation is never handed out, only its sender, subject and date.
- Every other text is checked first by a model without tools, through Gregory (`gregory_check`, see its README): only
  after the verdict `ok` does Merlin get it. `suspicious`, and any failure of the check, hold it back. Which model
  reads the mail is Gregory's `[check]` backend, which must be marked `private = true` there.
- A mailbox names the chat clients that may use it (`clients`). Every other client, the one of the digest script
  for example, does not even see the mail tools.
- This lowers the chance that a mail talks Merlin into something. It does not remove it.

```toml
[mail.privat]
host = "imap.example.org"          # IMAP over TLS, port 993
user = "me@example.org"
clients = ["merlin"]               # the chat clients that get this mailbox (their token files are token-<client>)
folders = ["INBOX", "Archiv"]      # what Merlin sees and may move between (default: INBOX)
#drafts = "Entwürfe"               # default: the folder the server marks as drafts
#link = "message"                  # add a message:// link that opens the mail in Apple Mail

[mailcheck]
url = "http://127.0.0.1:8768/mcp"  # Gregory on this machine
```

Two secrets, one file each in `~/.config/merlin-desk/` (mode 600), never in the config: `mail-<name>.password` (the
password of the mailbox, for Gmail an app password) and `mailcheck.token` (this service's bearer token at Gregory:
the same text as Gregory's `token-<client>` file for it). `examples/set-mail-password.sh <name>` and
`examples/set-mailcheck-token.sh` store them with hidden input. `python3 -m merlin_desk config-check` says which
mailboxes it found and what is still missing; a broken `[mail]` turns mail off and leaves the tasks running.

In the access report the four tools are the group `mail` (`mail_liste` and `mail_lesen` are `foreign-read`,
`mail_verschieben` and `mail_entwurf` are `internal-write`), listed only for the clients that have them, and each
mailbox password and the token for the check
appear as credentials, by name and age.

## Tests

```sh
python3 -m unittest discover -s tests
```

Standard library only, no network (not even loopback). Two shared packages must sit next to `merlin_desk/` (both
in `.gitignore`, an installation puts them there): [agent-tool-base](https://github.com/ChristianNorbertBraun/agent-tool-base),
whose access report the code uses since 0.15.0 and whose mail tools since 0.16.0, and agent-tool-selfupdate, which the update adapter's tests need.
This fetches the versions `selfupdate.toml` names (it needs agent-tool-selfupdate 1.1.0 or newer on the `PYTHONPATH`):

```sh
python3 -m agent_tool_selfupdate fetch --publisher ChristianNorbertBraun --into .
```

## Updates

Through [agent-tool-selfupdate](https://github.com/ChristianNorbertBraun/agent-tool-selfupdate): a release (tag
`vX.Y.Z` = `merlin_desk/version.py`) published by the configured login, then `python3 -m merlin_desk update` as the
service user. The release's tests run in a sandbox first; the switch is atomic and rolls back if the service does
not come up.

Since 0.15.0 the access report comes from agent-tool-base, which `selfupdate.toml` names at an exact version. The
installed updater must be agent-tool-selfupdate 1.1.0 or newer before 0.15.0 is installed; if it is not, the update is
refused and `python3 -m merlin_desk update --to v0.14.0` as the service user brings the new updater first.

## License

MIT
