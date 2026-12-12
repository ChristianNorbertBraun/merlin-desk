"""The access report: which chat client may use which tool, and which credentials stand behind the tools.

With an [access] section in config.toml the service writes the report as JSON into a directory at
every start, where the dashboard's settings page reads it together with the reports of the owner's
other services (see accessmap.py). The tools come from the running bridge, so the report shows what is
enforced and not what a file says; the clients are the token files found at that moment. `python3 -m merlin_desk access` prints it.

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
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SCHEMA = 1
CLASSES = ("own-read", "foreign-read", "internal-write", "outward-write")
EXTRA_MAX = 8                                               # entries a client's `extra` may have
EXTRA_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,29}")
EXTRA_TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")  # a text value: one short word, no spaces


@dataclass(frozen=True)
class Credential:
    name: str
    kind: str                       # oauth, cookie, api-key, bot-token, bearer, deploy-key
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


def _extra(found) -> dict:
    """A client's `extra`, checked: a few short lowercase keys with a whole number or one short word each."""
    if not found:
        return {}
    if not isinstance(found, dict) or len(found) > EXTRA_MAX:
        raise ValueError(f"extra must be a dict of at most {EXTRA_MAX} entries")
    for key, value in found.items():
        if not (isinstance(key, str) and EXTRA_KEY_RE.fullmatch(key)):
            raise ValueError("a key of extra must be a short lowercase name")
        number = isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10 ** 9
        if not (number or (isinstance(value, str) and EXTRA_TEXT_RE.fullmatch(value))):
            raise ValueError(f"extra {key} must be a whole number or one short word")
    return dict(found)


def credentials(paths) -> list[Credential]:
    """What this service holds: the Google sign-in for the calendar and the secret path of the dashboard."""
    from .google import CLIENT_FILE, SCOPES, TOKEN_FILE

    return [Credential("google", "oauth", (paths.conf / TOKEN_FILE, paths.conf / CLIENT_FILE),
                       tuple(s.rsplit("/", 1)[-1] for s in SCOPES)),
            Credential("dashboard", "path-token", (paths.dashboard_token_file,))]


def report(service: str, version: str, bridge, token_files: dict[str, Path], creds: list[Credential], now: dt.datetime,
           extra: Callable[[str], dict] | None = None) -> dict:
    """`token_files` is {client name: its token file}; `bridge.access(client)` lists the client's tools.
    `extra(client)` may add a few numbers or short texts about a client; an empty answer leaves the key out."""
    clients = []
    for name, path in sorted(token_files.items()):
        entry = {"name": name, "token_changed": _changed((path,)), "tools": bridge.access(name)}
        more = _extra(extra(name)) if extra else {}
        if more:
            entry["extra"] = more
        clients.append(entry)
    return {
        "schema": SCHEMA,
        "service": service,
        "version": version,
        "written": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "clients": clients,
        "credentials": [{"name": c.name, "kind": c.kind, "present": (changed := _changed(c.files)) is not None,
                         "changed": changed, "scopes": list(c.scopes)} for c in creds],
    }


def write(data: dict, directory: Path, name: str) -> Path:
    """Write the report as <directory>/<name>.json, readable by everyone, replacing the old one in one step."""
    target = directory / f"{name}.json"
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return target
