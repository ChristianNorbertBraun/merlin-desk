"""merlin-desk command line (run as the service user).

  python3 -m merlin_desk update [--check] [--yes] [--to vX.Y.Z] [--force]
                                                   install the newest release published by you on GitHub
  python3 -m merlin_desk config-check              can this code read the installed config?
  python3 -m merlin_desk version
"""
from __future__ import annotations

import argparse
import sys

from . import config, updater
from .version import __version__


def cmd_config_check(_: argparse.Namespace) -> int:
    paths = config.Paths.default()
    update = config.load_update(paths.config)
    print(f"config ok (updates {'on' if update else 'off'})")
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
    sub.add_parser("version").set_defaults(fn=lambda _: print(__version__) or 0)
    up = sub.add_parser("update")
    up.add_argument("--check", action="store_true", help="only say what would be installed")
    up.add_argument("--yes", action="store_true", help="do not ask before installing")
    up.add_argument("--to", help="install this tag instead of the newest release (only releases with a selfupdate.toml)")
    up.add_argument("--force", action="store_true", help="also install an older version (never the installed one)")
    up.set_defaults(fn=cmd_update)
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except config.ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
