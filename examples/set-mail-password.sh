#!/bin/bash
# Run as an admin user:   sudo -u merlin-desk bash ~merlin-desk/current/examples/set-mail-password.sh <mailbox>
# Stores the password of one mailbox of [mail.<mailbox>] in config.toml (file 600). Nothing is printed.
#   For Gmail: an app password (Google account > Security > 2-Step Verification > App passwords), not your own.
set -euo pipefail
[ "$(id -u)" != 0 ] || { echo "ABORT: run as the service user, not as root"; exit 1; }
cd ~
umask 077
B=${1:-}
case "$B" in *[!a-z0-9-]*|"") echo "ABORT: name the mailbox as in [mail.<name>]: lowercase letters, digits and dashes"; exit 1;; esac
D=${XDG_CONFIG_HOME:-$HOME/.config}/merlin-desk
mkdir -p "$D"
read -rsp "Password of the mailbox $B: " PW; echo
[ -n "$PW" ] || { echo "ABORT: the password is empty, nothing was stored"; exit 1; }
printf '%s' "$PW" > "$D/mail-$B.password"
chmod 600 "$D/mail-$B.password"
echo "Stored (length: ${#PW} characters). Restart the service."
