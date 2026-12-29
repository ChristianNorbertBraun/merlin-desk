"""Paths and the config file of the service user.

Everything lives in the XDG directories of that user: config and credentials in
$XDG_CONFIG_HOME/merlin-desk (default ~/.config/merlin-desk), state (the task store) in
$XDG_STATE_HOME/merlin-desk (default ~/.local/state/merlin-desk). Set the two variables in the service unit to
move them.

config.toml:

    [update]
    repo = "your-name/merlin-desk"   # where the releases are
    publisher = "your-github-login"  # only releases published by this login are installed

    [server]
    port = 8773                      # the MCP endpoint listens on 127.0.0.1 at this port (default 8773)

    [dashboard]
    port = 8774                      # the dashboard listens on 127.0.0.1 at this port (default 8774, not the MCP port)
    login = "owner@example.com"      # if set, the Tailscale-User-Login header (set by tailscale serve) must be this
    origin = "https://pi.tailnet.ts.net"  # the address the phone uses (scheme://host[:port]); POSTs must come from
                                     # it. Without it the Origin of a POST must match the Host header.

    [areas]
    names = ["privat", "beruflich"]  # every task has exactly one of these (these are the defaults)
    default = "privat"               # the area of a task when nothing else decides (default: the first name)

    [calendar]
    read = { primary = "privat", "team@group.calendar.google.com" = "beruflich" }
                                     # the owner's calendars Merlin may read, each with its area
                                     # (a list of ids gives them all the default area; default: his main calendar)
    timezone = "Europe/Berlin"       # for events without a time zone and for "today"

    [weather]                        # tomorrow's weather in the evening digest (off without this section)
    place = "Berlin"                 # the name the digest shows
    latitude = 52.52                 # where the forecast is for (decimal degrees)
    longitude = 13.41

    [access]                         # the access report and the settings page (off without this section)
    dir = "/srv/agent-access"        # where this service writes its report (merlin-desk.json) and reads the others
    services = { bachman = "bachman", jared = "jared", "merlin-desk" = "merlin-desk" }
                                     # the reports the settings page shows: file name (without .json) = the unix
                                     # user that must own the file. A report of another owner is not shown.

    [mail.privat]                    # a mailbox Merlin may list, read, move in and put drafts into (never send,
    host = "imap.example.org"        # never delete); any number of them, see agent_tool_base.mailtools.accounts
    user = "me@example.org"
    clients = ["merlin"]             # the chat clients that get this mailbox; nobody else has the mail tools
    folders = ["INBOX", "Archiv"]    # optional: what Merlin sees and may move between (default INBOX)

    [mailcheck]                      # needed with [mail]: who checks a mail's text before Merlin reads it
    url = "http://127.0.0.1:8768/mcp"    # Gregory's endpoint on this machine (its tool gregory_check)

Credentials, one file each (mode 600): mail-<name>.password (the password of a mailbox), mailcheck.token (this
service's bearer token at Gregory), token-<client> (the bearer token of a chat client), dashboard-token (the
secret path of the dashboard, made on its first start), google-client.json (the OAuth client, a "Desktop app") and
google-token (the refresh token, written by `google-login`).
"""
from __future__ import annotations

import os
import re
import secrets
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

NAME = "merlin-desk"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class UpdateConfig:
    repo: str
    publisher: str


@dataclass(frozen=True)
class Paths:
    conf: Path
    state: Path

    @classmethod
    def default(cls, env=os.environ, home: Path | None = None) -> "Paths":
        home = home or Path.home()

        def base(var: str, fallback: str) -> Path:
            value = env.get(var, "")
            return Path(value) if value.startswith("/") else home / fallback  # XDG: relative values are ignored

        return cls(base("XDG_CONFIG_HOME", ".config") / NAME, base("XDG_STATE_HOME", ".local/state") / NAME)

    @property
    def config(self) -> Path:
        return self.conf / "config.toml"

    def tokens(self, required: bool = True) -> dict[str, str]:
        """Every chat client with a token file: {client name: token}. Without any file that is an error, unless
        `required` is False (then the answer is empty)."""
        found = {p.name[len("token-"):]: load_token(p) for p in sorted(self.conf.glob("token-*")) if p.is_file()}
        if not found and required:
            raise ConfigError(f"no token file (token-<client>) in {self.conf.name}")
        for name in found:
            if not NAME_RE.fullmatch(name):
                raise ConfigError(f"token-{name}: a client name is lowercase letters, digits and dashes")
        return found

    def token_files(self) -> dict[str, Path]:
        """{client name: its token file}, for the access report."""
        return {p.name[len("token-"):]: p for p in sorted(self.conf.glob("token-*"))
                if p.is_file() and NAME_RE.fullmatch(p.name[len("token-"):])}

    @property
    def dashboard_token_file(self) -> Path:
        return self.conf / "dashboard-token"

    def dashboard_token(self) -> str:
        """The secret path token of the dashboard; made (mode 600) when there is none yet."""
        path = self.dashboard_token_file
        if not path.exists():
            try:
                self.conf.mkdir(parents=True, mode=0o700, exist_ok=True)
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass  # another start made it at the same time
            except OSError as e:
                raise ConfigError(f"cannot create {path.name}: {type(e).__name__}") from None
            else:
                with os.fdopen(fd, "w") as f:
                    f.write(secrets.token_urlsafe(32) + "\n")
        return load_token(path)


def _load(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read {path.name}: {type(e).__name__}") from None


def _table(data: dict, key: str) -> dict | None:
    section = data.get(key)
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ConfigError(f"[{key}] must be a table")
    return section


def load_update(path: Path) -> UpdateConfig | None:
    """The [update] section, or None when updates are not configured."""
    section = _table(_load(path), "update")
    if section is None:
        return None
    repo, publisher = section.get("repo"), section.get("publisher")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", repo):
        raise ConfigError("[update] repo must look like owner/name")
    if not isinstance(publisher, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", publisher):
        raise ConfigError("[update] publisher must be a GitHub login")
    return UpdateConfig(repo, publisher)


@dataclass(frozen=True)
class ServerConfig:
    port: int = 8773


def load_server(path: Path) -> ServerConfig:
    """The [server] section; the defaults without it. The address is always 127.0.0.1."""
    section = _table(_load(path), "server")
    if section is None:
        return ServerConfig()
    port = section.get("port", ServerConfig.port)
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ConfigError("[server] port must be a number from 1024 to 65535")
    return ServerConfig(port)


@dataclass(frozen=True)
class DashboardConfig:
    port: int = 8774
    login: str | None = None
    origin: str | None = None  # normalised, see normalise_origin


def normalise_origin(value: object) -> str | None:
    """scheme://host[:port] in one form (lowercase, no default port, no slash), or None when the value is not
    such an origin. Used for the config and for the Origin header of a request alike."""
    if not isinstance(value, str) or not value or len(value) > 200 or not value.isascii():
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return None
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), parts.hostname
    if scheme not in ("https", "http") or not host or "@" in parts.netloc:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment or "?" in value or "#" in value:
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == {"https": 443, "http": 80}[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def load_dashboard(path: Path, server: ServerConfig) -> DashboardConfig:
    """The [dashboard] section; the defaults without it. The address is always 127.0.0.1."""
    section = _table(_load(path), "dashboard") or {}
    port = section.get("port", DashboardConfig.port)
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ConfigError("[dashboard] port must be a number from 1024 to 65535")
    if port == server.port:
        raise ConfigError("[dashboard] port must differ from [server] port")
    login = section.get("login")
    if login is not None and (not isinstance(login, str) or not 1 <= len(login) <= 200
                              or any(ch.isspace() or not ch.isprintable() for ch in login)):
        raise ConfigError("[dashboard] login must be a Tailscale login without spaces")
    origin = section.get("origin")
    if origin is not None:
        origin = normalise_origin(origin)
        if origin is None:
            raise ConfigError("[dashboard] origin must be scheme://host[:port] without a path")
    return DashboardConfig(port, login, origin)


@dataclass(frozen=True)
class AreaConfig:
    names: tuple[str, ...] = ("privat", "beruflich")
    default: str = "privat"


AREA_RE = re.compile(r"[a-z][a-z0-9-]{0,29}")


def load_areas(path: Path) -> AreaConfig:
    """The [areas] section; the defaults without it."""
    section = _table(_load(path), "areas")
    if section is None:
        return AreaConfig()
    names = section.get("names", list(AreaConfig.names))
    if (not isinstance(names, list) or not names
            or not all(isinstance(n, str) and AREA_RE.fullmatch(n) for n in names)):
        raise ConfigError("[areas] names must be a non-empty list of lowercase names (letters, digits, dashes)")
    if len(set(names)) != len(names):
        raise ConfigError("[areas] names must not repeat a name")
    default = section.get("default", names[0])
    if not isinstance(default, str) or default not in names:
        raise ConfigError("[areas] default must be one of the names")
    return AreaConfig(tuple(names), default)



@dataclass(frozen=True)
class CalendarConfig:
    # the owner's calendars Merlin may read, as (id, area); "primary" is his main calendar, "" the default area
    read: tuple[tuple[str, str], ...] = (("primary", ""),)
    timezone: str = "Europe/Berlin"

    def with_areas(self, areas: "AreaConfig") -> "CalendarConfig":
        """The default area filled in, and every area checked against the configured ones."""
        out = []
        for cal, area in self.read:
            area = area or areas.default
            if area not in areas.names:
                raise ConfigError(f"[calendar] read: unknown area {area!r} (known: {', '.join(areas.names)})")
            out.append((cal, area))
        return CalendarConfig(tuple(out), self.timezone)


CALENDAR_ID_RE = re.compile(r"[A-Za-z0-9._@#+-]{1,200}")


def load_calendar(path: Path) -> CalendarConfig:
    """The [calendar] section; the defaults without it. Whether the calendar is on depends on the sign-in files
    (google-client.json, google-token), not on this section."""
    section = _table(_load(path), "calendar")
    if section is None:
        return CalendarConfig()
    read = section.get("read", ["primary"])
    if isinstance(read, list):
        read = {c: "" for c in read} if all(isinstance(c, str) for c in read) and len(set(read)) == len(read) else None
    if (not isinstance(read, dict)
            or not all(CALENDAR_ID_RE.fullmatch(c) and isinstance(a, str) for c, a in read.items())):
        raise ConfigError("[calendar] read must be a table of calendar id = area, for example "
                          "{ primary = \"privat\" }, or a list of ids")
    tz = section.get("timezone", CalendarConfig.timezone)
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
    except Exception:
        raise ConfigError("[calendar] timezone must be a time zone name like Europe/Berlin") from None
    return CalendarConfig(tuple(read.items()), tz)


@dataclass(frozen=True)
class WeatherConfig:
    place: str
    latitude: float
    longitude: float


def load_weather(path: Path) -> WeatherConfig | None:
    """The [weather] section, or None when the evening digest shows no weather."""
    section = _table(_load(path), "weather")
    if section is None:
        return None
    place = section.get("place")
    if (not isinstance(place, str) or not 1 <= len(place.strip()) <= 60
            or any(not ch.isprintable() for ch in place)):
        raise ConfigError("[weather] place must be a name of at most 60 characters on one line")
    coords = []
    for key, bound in (("latitude", 90), ("longitude", 180)):
        value = section.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not -bound <= value <= bound:
            raise ConfigError(f"[weather] {key} must be a number from -{bound} to {bound}")
        coords.append(float(value))
    return WeatherConfig(place.strip(), *coords)


@dataclass(frozen=True)
class AccessConfig:
    dir: Path
    services: tuple[tuple[str, str], ...] = ()  # (report name, the unix user that must own it), in config order
    name: str = NAME


def load_access(path: Path) -> AccessConfig | None:
    """The [access] section, or None when there is no access report and no settings page."""
    section = _table(_load(path), "access")
    if section is None:
        return None
    directory = section.get("dir")
    if not isinstance(directory, str) or not directory.startswith("/") or len(directory) > 200:
        raise ConfigError("[access] dir must be an absolute path")
    services = section.get("services", {})
    if not isinstance(services, dict) or len(services) > 30:
        raise ConfigError("[access] services must be a table: report name = unix user")
    for name, user in services.items():
        if not NAME_RE.fullmatch(name) or not isinstance(user, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
            raise ConfigError("[access] services must be a table: report name = unix user")
    return AccessConfig(Path(directory), tuple(services.items()))


def load_mail(path: Path, conf: Path):
    """The mailboxes of [mail.<name>] and the check of [mailcheck] as (accounts, check), or None without [mail].
    Both are read by agent-tool-base, which the other services with a mailbox use too."""
    from agent_tool_base import mailcheck, mailtools

    data = _load(path)
    try:
        accounts = mailtools.accounts(data.get("mail"), conf)
        check = mailcheck.load(data.get("mailcheck"), conf)
    except ValueError as e:
        raise ConfigError(str(e)) from None
    if not accounts:
        return None
    if check is None:
        raise ConfigError("[mail] needs [mailcheck]: no mail is read without a check")
    return accounts, check


def load_token(path: Path) -> str:
    try:
        token = path.read_text().strip()
    except OSError:
        raise ConfigError(f"cannot read {path.name}") from None
    if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise ConfigError(f"{path.name} is not a token (too short or odd characters)")
    return token
