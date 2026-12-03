#!/usr/bin/env python3
"""Fetch one merlin-desk digest for a Hermes cron job (`--script`, `--no-agent`). Standard library only.

Copy this file into ~/.hermes/scripts/ under the name of the digest it fetches: desk-morning.py, desk-evening.py,
desk-weekly.py or desk-markdown.py (copies with mode 700, not symlinks). It reads the endpoint and the token from
CONFIG and prints the digest; the markdown digest is written to `markdown_path` instead and nothing is printed.
On any error it prints one German line and exits 1, never details or the token.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

CONFIG = Path.home() / ".config/merlin-desk/digest.toml"
KINDS = ("morning", "evening", "weekly", "markdown")
FAILED = "Der Überblick vom Schreibtisch konnte nicht abgerufen werden."
TIMEOUT = 20
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def fetch(url: str, token: str, timeout: float) -> str:
    """GET the URL with the bearer token; without any proxy, so the token goes nowhere but the loopback port."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with opener.open(request, timeout=timeout) as response:
        if response.status != 200:
            raise OSError("unexpected status")
        return response.read().decode("utf-8")


def kind_of(argv0: str) -> str:
    match = re.fullmatch(r"desk-([a-z]+)\.py", Path(argv0).name)
    if match is None or match.group(1) not in KINDS:
        raise ValueError("unknown digest")
    return match.group(1)


def endpoint(url: object) -> str:
    """The configured URL, only http on a loopback address with a port."""
    if not isinstance(url, str):
        raise ValueError("url")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in LOOPBACK or parts.port is None \
            or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError("url")
    return url.rstrip("/")


def write_atomically(path: Path, text: str) -> None:
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
                                      delete=False)
    try:
        with tmp:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def main(argv0: str = sys.argv[0], config: Path = CONFIG, fetch=fetch, out=sys.stdout) -> int:
    try:
        kind = kind_of(argv0)
        with open(config, "rb") as f:
            settings = tomllib.load(f)
        url, token = endpoint(settings.get("url")), settings.get("token")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("token")
        target = None
        if kind == "markdown":
            target = settings.get("markdown_path")
            if not isinstance(target, str) or not target:
                raise ValueError("markdown_path")
            target = Path(target).expanduser()
        text = fetch(f"{url}/digest/{kind}", token.strip(), TIMEOUT)
        if not isinstance(text, str):
            raise ValueError("answer")
        if target is not None:
            write_atomically(target, text)
        else:
            out.write(text.rstrip("\n") + "\n")
            out.flush()
        return 0
    except Exception:  # anything: one German line, no details, no token
        out.write(FAILED + "\n")
        out.flush()
        return 1


if __name__ == "__main__":
    sys.exit(main())
