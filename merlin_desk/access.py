"""The access report of merlin-desk: which chat client may use which tool, and which credentials stand behind them.

With an [access] section in config.toml the service writes the report as JSON into a directory at
every start, where the dashboard's settings page reads it together with the reports of the owner's
other services (see accessmap.py). `python3 -m merlin_desk access` prints it. The report itself (format,
classes, what it may never contain) is agent_tool_base.access, which the other services use too; this
module says what merlin-desk holds. It names no id from the private config (no calendar id, no login).
"""
from __future__ import annotations

from agent_tool_base.access import CLASSES, SCHEMA, Credential, report, write

__all__ = ["CLASSES", "SCHEMA", "Credential", "credentials", "report", "write"]


def credentials(paths, mail=None) -> list[Credential]:
    """What this service holds: the Google sign-in for the calendar, the secret path of the dashboard and, with
    mailboxes (`mail`: the accounts of config.load_mail), their passwords and the token for the check."""
    from agent_tool_base import mailcheck, mailtools

    from .google import CLIENT_FILE, SCOPES, TOKEN_FILE

    out = [Credential("google", "oauth", (paths.conf / TOKEN_FILE, paths.conf / CLIENT_FILE),
                      tuple(s.rsplit("/", 1)[-1] for s in SCOPES)),
           Credential("dashboard", "path-token", (paths.dashboard_token_file,))]
    if mail:
        out += mailtools.credentials(mail) + [mailcheck.credential(paths.conf)]
    return out
