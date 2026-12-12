"""The access report: which chat client may use which tool, and which credentials stand behind the tools.

With an [access] section in config.toml the service writes the report as JSON into a directory at
every start, where the dashboard's settings page reads it together with the reports of the owner's
other services (see accessmap.py). The report is built from the running bridge, so it shows what is
enforced and not what a file says. `python3 -m merlin_desk access` prints it.

It never contains a secret, a path or an id from the private config (no calendar id, no login). It
holds tool names, client names and classes, and for each credential only its name, its kind, whether
it is there and the day it last changed.

Every tool has one class:

    own-read        returns only what the owner and the people working with him wrote
    foreign-read    returns text that strangers can influence (invitations, mail, community posts)
    internal-write  changes something only the owner's circle sees
    outward-write   others can see the result, or it cannot be taken back
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SCHEMA = 1
CLASSES = ("own-read", "foreign-read", "internal-write", "outward-write")


@dataclass(frozen=True)
class Credential:
    name: str
    kind: str                       # oauth, cookie, api-key, bot-token, bearer
    files: tuple[Path, ...]         # all of them must exist for the credential to count as present
    scopes: tuple[str, ...] = ()


def _day(seconds: float) -> str:
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).strftime("%Y-%m-%d")


def _changed(files: tuple[Path, ...]) -> str | None:
    """The day the newest of these files changed, or None when one of them is missing."""
    try:
        return _day(max(f.stat().st_mtime for f in files)) if files else None
    except OSError:
        return None


def credentials(paths) -> list[Credential]:
    """What this service holds: the Google sign-in for the calendar and the secret path of the dashboard."""
    from .google import CLIENT_FILE, SCOPES, TOKEN_FILE

    return [Credential("google", "oauth", (paths.conf / TOKEN_FILE, paths.conf / CLIENT_FILE),
                       tuple(s.rsplit("/", 1)[-1] for s in SCOPES)),
            Credential("dashboard", "path-token", (paths.dashboard_token_file,))]


def report(service: str, version: str, bridge, token_files: dict[str, Path], creds: list[Credential], now: dt.datetime,
           extra: Callable[[str], dict] | None = None) -> dict:
    """`token_files` is {client name: its token file}; `bridge.access(client)` lists the client's tools. `extra`
    may add a few short facts about a client (limits, counts) under the key `extra`."""
    def client(name: str, path: Path) -> dict:
        entry = {"name": name, "token_changed": _changed((path,)), "tools": bridge.access(name)}
        more = extra(name) if extra else None
        if more:
            entry["extra"] = dict(more)
        return entry

    return {
        "schema": SCHEMA,
        "service": service,
        "version": version,
        "written": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "clients": [client(name, path) for name, path in sorted(token_files.items())],
        "credentials": [{"name": c.name, "kind": c.kind, "present": (changed := _changed(c.files)) is not None,
                         "changed": changed, "scopes": list(c.scopes)} for c in creds],
    }


def write(data: dict, directory: Path, name: str) -> Path:
    """Write the report as <directory>/<name>.json, readable by everyone, replacing the old one in one step."""
    target = directory / f"{name}.json"
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as out:
            out.write(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return target
