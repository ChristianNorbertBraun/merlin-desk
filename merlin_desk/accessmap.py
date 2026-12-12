"""Reads the access reports of the owner's services for the settings page of the dashboard.

Every service writes `<name>.json` into one shared directory (see access.py). That directory is writable
for every service user, so a report is input from another user and is treated like that:

- A file counts only when it is a regular file with one name (never a symbolic or a hard link) that belongs
  to the unix user the config expects for that name (`[access] services`).
- It is read up to a size limit and checked field by field. Anything unexpected makes the whole report
  unreadable; nothing of it is shown.
- What is shown still goes through `esc()` in the dashboard.

A missing or refused report is not an error of the page: the service appears with a sentence that says what
is wrong, in German, without paths.
"""
from __future__ import annotations

import errno
import json
import os
import pwd
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from .access import CLASSES, SCHEMA

MAX_BYTES = 200_000
MAX_CLIENTS, MAX_TOOLS, MAX_CREDENTIALS, MAX_SCOPES, MAX_EXTRA = 50, 300, 50, 20, 8
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,39}")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
WRITTEN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
EXTRA_KEY = re.compile(r"[a-z][a-z0-9_]{0,29}")

MISSING = "Kein Bericht vorhanden. Der Dienst schreibt ihn beim Start, wenn [access] eingerichtet ist."
UNKNOWN_USER = "Der erwartete Benutzer ist auf diesem Rechner unbekannt."
WRONG_OWNER = "Der Bericht gehört nicht dem erwarteten Benutzer und wird nicht angezeigt."
UNREADABLE = "Der Bericht ist nicht lesbar und wird nicht angezeigt."
UNKNOWN_SCHEMA = "Der Bericht hat ein Format, das diese Version nicht kennt."


@dataclass(frozen=True)
class Tool:
    name: str
    group: str
    cls: str


@dataclass(frozen=True)
class Client:
    name: str
    token_changed: str | None
    tools: tuple[Tool, ...]
    extra: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Credential:
    name: str
    kind: str
    present: bool
    changed: str | None
    scopes: tuple[str, ...]


@dataclass(frozen=True)
class Service:
    name: str
    version: str = ""
    written: str = ""
    clients: tuple[Client, ...] = ()
    credentials: tuple[Credential, ...] = ()
    problem: str | None = None


class _Invalid(Exception):
    pass


def _uid(user: str) -> int | None:
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return None


def _is(value, pattern: re.Pattern) -> str:
    if not (isinstance(value, str) and pattern.fullmatch(value)):
        raise _Invalid
    return value


def _list(value, limit: int) -> list:
    if not (isinstance(value, list) and len(value) <= limit):
        raise _Invalid
    return value


def _dict(value) -> dict:
    if not isinstance(value, dict):
        raise _Invalid
    return value


def _date(value, pattern: re.Pattern, form: str) -> str:
    """A text of exactly this form that is also a real date."""
    _is(value, pattern)
    try:
        datetime.strptime(value, form)
    except ValueError:
        raise _Invalid from None
    return value


def _day(value) -> str | None:
    return None if value is None else _date(value, DAY, "%Y-%m-%d")


def _tool(raw) -> Tool:
    raw = _dict(raw)
    cls = raw.get("class")
    if cls not in CLASSES:
        raise _Invalid
    return Tool(_is(raw.get("name"), NAME), _is(raw.get("group"), NAME), cls)


def _extra(raw) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    raw = _dict(raw)
    if len(raw) > MAX_EXTRA:
        raise _Invalid
    out = []
    for key, value in raw.items():
        _is(key, EXTRA_KEY)
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise _Invalid
        if isinstance(value, str):
            _is(value, NAME)
        elif not 0 <= value <= 10 ** 9:
            raise _Invalid
        out.append((key, str(value)))
    return tuple(sorted(out))


def _client(raw) -> Client:
    raw = _dict(raw)
    return Client(_is(raw.get("name"), NAME), _day(raw.get("token_changed")),
                  tuple(_tool(t) for t in _list(raw.get("tools"), MAX_TOOLS)), _extra(raw.get("extra")))


def _credential(raw) -> Credential:
    raw = _dict(raw)
    present = raw.get("present")
    if not isinstance(present, bool):
        raise _Invalid
    scopes = tuple(_is(s, NAME) for s in _list(raw.get("scopes", []), MAX_SCOPES))
    return Credential(_is(raw.get("name"), NAME), _is(raw.get("kind"), NAME), present, _day(raw.get("changed")), scopes)


def parse(name: str, text: str) -> Service:
    """The checked report, or the service with a `problem`."""
    try:
        data = _dict(json.loads(text))
        schema = data.get("schema")
        if type(schema) is not int:
            raise _Invalid
        if schema != SCHEMA:
            return Service(name, problem=UNKNOWN_SCHEMA)
        _is(data.get("service"), NAME)
        return Service(name, _is(data.get("version"), VERSION), _date(data.get("written"), WRITTEN, "%Y-%m-%dT%H:%M:%SZ"),
                       tuple(_client(c) for c in _list(data.get("clients"), MAX_CLIENTS)),
                       tuple(_credential(c) for c in _list(data.get("credentials"), MAX_CREDENTIALS)))
    except (ValueError, RecursionError, _Invalid):
        return Service(name, problem=UNREADABLE)


def read(directory: Path, name: str, user: str, uid_of: Callable[[str], int | None] = _uid) -> Service:
    """The report `<directory>/<name>.json`, accepted only as a regular file with one name, owned by `user`."""
    uid = uid_of(user)
    if uid is None:
        return Service(name, problem=UNKNOWN_USER)
    try:
        fd = os.open(directory / f"{name}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return Service(name, problem=MISSING)
    except OSError as e:  # ELOOP: a symbolic link, which is never followed
        return Service(name, problem=WRONG_OWNER if e.errno == errno.ELOOP else UNREADABLE)
    try:
        info = os.fstat(fd)
        # One name only: a hard link would let another user put a file here that the expected user owns.
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1:
            return Service(name, problem=WRONG_OWNER)
        if info.st_size > MAX_BYTES:
            return Service(name, problem=UNREADABLE)
        raw = b""
        while len(raw) <= MAX_BYTES and (chunk := os.read(fd, MAX_BYTES + 1 - len(raw))):
            raw += chunk
    except OSError:
        return Service(name, problem=UNREADABLE)
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        return Service(name, problem=UNREADABLE)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return Service(name, problem=UNREADABLE)
    return parse(name, text)


def load(directory: Path, services: tuple[tuple[str, str], ...],
         uid_of: Callable[[str], int | None] = _uid) -> list[Service]:
    """Every configured service, in the order of the config, each with its report or its problem."""
    return [read(directory, name, user, uid_of) for name, user in services]
