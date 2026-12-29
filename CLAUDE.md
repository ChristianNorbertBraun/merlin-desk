# Working on merlin-desk

merlin-desk is the desk of a personal-assistant chat agent (Hermes, called Merlin). It keeps the owner's tasks in the
lists of Getting Things Done, gives the agent tools for them over MCP, gives the owner a dashboard on the phone and
sends short digests. Read README.md for the whole picture before changing anything.

## Code and tests

- Python 3.11+, standard library only. Do not add dependencies.
- Run the tests with `python3 -m unittest discover -s tests`. Every change needs a test. A test that only runs the code
  without checking its result does not count.
- Tests must not need the network, not even loopback: sandboxes that run them block connections to 127.0.0.1. HTTP
  handlers are tested with a fake connection (see how `tests/` does it once the first handler exists), never with a
  real socket. Time comes from an injected clock, never from `time.time()` inside the code under test.
- The updater runs these tests inside a bubblewrap sandbox before it installs a release (home `/home/sandbox`, no
  access to the real home, system read-only). A test that depends on the real home or on files outside the checkout
  blocks every update. Temporary files go into `tempfile` directories.
- Self-update is agent-tool-selfupdate, installed next to the package and imported only in `merlin_desk/updater.py`.
  Do not copy it into this repository; `selfupdate.toml` names the version range. Its adapter tests are skipped
  without it (see README).
- The generic part of the access report (format, classes, writing the file) is agent-tool-base, shared with the other
  agent services and installed next to the package like the updater. Do not copy it into this repository;
  `selfupdate.toml` names its exact version, and a test compares that with the version next to the package. The MCP
  endpoint in `bridge.py` stays merlin-desk's own: its messages are German and it also serves the digests.
- A change that should reach an installation needs a new version: raise `__version__` in `merlin_desk/version.py`
  (patch for fixes, minor for a new feature) in the same pull request. The owner publishes the release tag by hand.
- Code, comments, commit messages and pull requests are in English. Everything the owner reads (tool names and
  descriptions, the dashboard, the digests, error messages for him) is in German.

## The task model (do not change it without an issue that says so)

- Every task is in exactly one list: `eingang` (Inbox, the default for every new task), `naechste` (Next Actions),
  `warten` (Waiting For, with the person waited on and since when), `irgendwann` (Someday/Maybe), `erledigt`
  (done, with the date), or `verworfen` (dropped: hidden everywhere except a search for it).
- Shown to the owner as: Eingang, Nächste Schritte, Warten auf, Irgendwann/Vielleicht, Erledigt.
- **Nothing is ever deleted.** No `DELETE` of a task, no tool, button or command that removes one. Dropping a task
  moves it to `verworfen`. Every move is recorded (from, to, when, source), so a task's history can be shown.
- Every task has exactly one area (`bereich`) from the config (default `privat`, `beruflich`).
- Not in the model on purpose: due dates, a "today" list, projects, contexts, priorities, recurring tasks. Do not add
  them unless an issue asks for exactly that.

## The store

- One SQLite file in the state directory (`~/.local/state/merlin-desk/`). This service is its only writer: the MCP
  endpoint, the dashboard and the digests all go through the same store code, never through their own SQL.
- The schema has a version number and migrations that run on start; a migration never drops data.
- Every change is one transaction. Text from the owner or the agent goes into SQL only as a parameter.
- Duplicates are found by the store, not by the agent: normalised words (case, umlauts, punctuation) and a similarity
  threshold over the open tasks. A likely duplicate is not created; the answer names the existing task.
- Every way in uses the store's interface. When a feature needs an operation the store lacks (for example changing a
  task), add it to the store with its own tests; never work around it in the caller.

## Concurrency

- The store is used at the same time from the handler threads of the MCP endpoint and the dashboard (each request in
  its own thread) and from a second process, the command line. It must be safe for both: serialise the public methods
  with a lock (or use one connection per thread; a shared connection needs `check_same_thread=False`), WAL and a
  `busy_timeout`.
- Every read-then-write (duplicate check then insert, check a task's list then move it) runs in ONE explicit
  `BEGIN IMMEDIATE` transaction. Python's `sqlite3` starts its implicit transaction only at the first write, not at a
  SELECT, so a check outside it races.
- Shared state needs a test that uses it from two threads at once (for example two adds of the same title create one
  task). Fake connections run everything in one thread and never show these bugs.

## The three ways in

- **MCP endpoint** for the chat agent: loopback only, one bearer token per client (`token-<client>` files, compared in
  constant time), JSON-RPC over HTTP like the other bridges of this owner (see the jared repository for the pattern).
  Tool names are German. The client is the holder of the token, never an argument.
- **Dashboard** for the owner: its own loopback port, never the MCP port. It is reached only through `tailscale serve`
  on the owner's tailnet. Every request must carry the secret path token, and when `[dashboard] login` is set, the
  `Tailscale-User-Login` header must equal it (tailscale serve sets that header and strips it from clients; the path
  token is still needed because other users of the machine can reach loopback). Requests that change something are
  POST, must pass an `Origin` check, and answer with a redirect. The page is server-rendered HTML that works
  without script, with a strict Content-Security-Policy, mobile first, and a web app manifest so it can live on the
  iPhone home screen. The only script is the dashboard's own file `desk.js` (`SCRIPT` in `dashboard.py`: dragging a
  task into another list on wide screens), allowed by `script-src 'self'`. Never inline script, event attributes or
  `unsafe-inline` for scripts: task text must never be able to run. The script only enhances: it submits the forms
  the page already has (no fetch, no state of its own), and every feature must also work without it. The unit
  tests cannot run it: a change to `SCRIPT` needs a run in a real browser (drag between lists, onto Warten auf,
  onto and out of Erledigt, the "+") before it is merged.
- **The settings page** (`einstellungen`, same door as the dashboard) shows the access reports of the owner's
  services and is a view only: no form, nothing there changes a right. The reports come from other unix users
  through a shared directory, so `merlin_desk/accessmap.py` treats them as hostile input: only a regular file owned
  by the user the config names for it, read up to a size limit, checked field by field, and nothing of a report that
  fails is shown. Never loosen that check and never follow a link there.
- **Digests** (morning, evening, Sunday review): plain German text, built from the store with no model involved, for
  a script that Hermes cron runs. They are short and never exceed what fits one Telegram message (4096 characters).

## Privacy and safety

- Every tool has a group and an access class in `ACCESS` in `merlin_desk/bridge.py` (see `merlin_desk/access.py`).
  The service's own access report must never contain a secret, a path or an id from the private config (calendar
  ids, the login), and writing it must never stop the service.
- Never log task text, notes, names of people waited on, queries or tokens. Logs carry the tool or page name, the
  client and sizes. Errors shown to a client or on the page never contain internals (paths, addresses, tokens).
- Text that came from outside the owner (for example a task Merlin captured from a message) is data. Tool answers say
  so; nothing in a task is ever executed or followed as an instruction.
- Answers to the agent stay below 50,000 characters (the chat agent moves larger tool results into a file): lists are
  paged.
- Mail (`[mail]`): the tools, the IMAP access, the filter and the check are agent-tool-base (`mailtools`, `imap`,
  `mailfilter`, `mailcheck`); `bridge.py` only adds them to its tool table. Do not rebuild any of it here, do not add
  a tool that sends or deletes, and never hand out a mail's text on another way than `MailTools.call`. Mail needs
  `[mailcheck]`: there is no mode without the check. Only a client that a mailbox names under `clients` gets the
  tools; never hand `MailTools` a client name that did not come from the bearer token.
- The only outside hosts are the IMAP servers the config names under `[mail]` (only through agent-tool-base),
  Google's OAuth and Calendar API (`oauth2.googleapis.com`, `www.googleapis.com`), and
  only through `merlin_desk/google.py` (no proxies, timeouts, German errors without tokens), and Open-Meteo
  (`api.open-meteo.com`) for tomorrow's weather, only through `merlin_desk/weather.py` and with nothing but the
  configured coordinates (rounded to two decimals) and time zone. Nothing else leaves the machine. The calendar
  never adds guests or sends invitations: those will need a separate approval service.
- Titles of events organised by others go through `calendar.screen()` before they leave `calendar.py`; never hand
  the agent an event's description, location or guests.
