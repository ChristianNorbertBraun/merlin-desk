#!/bin/bash
# Run as an admin user:   sudo -u merlin-desk bash ~merlin-desk/current/examples/set-mailcheck-token.sh
# Stores this service's bearer token at the checking service (Gregory) as mailcheck.token (file 600). Nothing is
# printed. The token is the content of Gregory's token file for this client (setup/new-client-token.sh there).
set -euo pipefail
[ "$(id -u)" != 0 ] || { echo "ABORT: run as the service user, not as root"; exit 1; }
cd ~
umask 077
D=${XDG_CONFIG_HOME:-$HOME/.config}/merlin-desk
mkdir -p "$D"
read -rsp "Token of this service at Gregory: " TOKEN; echo
case "$TOKEN" in *[!A-Za-z0-9_-]*|"") echo "ABORT: a token is letters, digits, - and _; nothing was stored"; exit 1;; esac
[ "${#TOKEN}" -ge 32 ] || { echo "ABORT: the token is shorter than 32 characters, nothing was stored"; exit 1; }
printf '%s' "$TOKEN" > "$D/mailcheck.token"
chmod 600 "$D/mailcheck.token"
echo "Stored (length: ${#TOKEN} characters). Restart the service."
