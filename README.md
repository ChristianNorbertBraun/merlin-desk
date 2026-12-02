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
- **Dashboard**: one page per list with counts, an input field at the top, a tap to tick a task off or move it. No
  script, reachable only on the tailnet, installable on the iPhone home screen.
- **Digests**: the Next Actions in the morning, the open ones and "what's on your mind?" in the evening, and a weekly
  review on Sunday. Plain text from the store, no model involved.

## The MCP endpoint

`python3 -m merlin_desk serve` runs the endpoint for the chat agent on `127.0.0.1` (port from `[server] port`,
default 8773), path `/mcp`, JSON-RPC over HTTP (`initialize`, `tools/list`, `tools/call`; protocol versions
2025-06-18, 2025-03-26 and 2024-11-05). Each client has its own bearer token in `~/.config/merlin-desk/token-<client>`
(at least 32 characters of letters, digits, `-` and `_`, mode 600):

```sh
umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.config/merlin-desk/token-merlin
```

Requests need a loopback `Host`, no `Origin` header (browsers are refused), at most 100 kB and at most 10 per batch.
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

The service runs as a systemd user unit of the service user: copy `examples/merlin-desk.service` to
`~/.config/systemd/user/`, then `systemctl --user daemon-reload && systemctl --user enable --now merlin-desk`
(and `loginctl enable-linger <user>` once, so it runs without a login). `python3 -m merlin_desk config-check` shows
the port and the clients it found.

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

## Tests

```sh
python3 -m unittest discover -s tests
```

Standard library only, no network (not even loopback). The update adapter's tests need the library next to the
package (it is in `.gitignore`):

```sh
python3 -m agent_tool_selfupdate fetch --publisher ChristianNorbertBraun --into .
```

## Updates

Through [agent-tool-selfupdate](https://github.com/ChristianNorbertBraun/agent-tool-selfupdate): a release (tag
`vX.Y.Z` = `merlin_desk/version.py`) published by the configured login, then `python3 -m merlin_desk update` as the
service user. The release's tests run in a sandbox first; the switch is atomic and rolls back if the service does
not come up.

## License

MIT
