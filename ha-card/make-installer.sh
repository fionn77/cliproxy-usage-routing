#!/bin/sh
# Print a one-line installer for Home Assistant's Studio Code Server terminal:
# it writes /config/www/cliproxy-usage-card.js and prints its SHA-256, which
# should match the second line printed here.
set -eu
F="$(dirname "$0")/cliproxy-usage-card.js"
printf "mkdir -p /config/www && echo '%s' | base64 -d | gunzip > /config/www/cliproxy-usage-card.js && sha256sum /config/www/cliproxy-usage-card.js\n" "$(gzip -9c "$F" | base64 -w0)"
sha256sum "$F" >&2
