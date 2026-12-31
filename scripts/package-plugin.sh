#!/bin/sh
# Build the plugin and pack it for the CLIProxyAPI plugin store:
#   scripts/package-plugin.sh X.Y.Z   -> dist/usage-routing_X.Y.Z_linux_amd64.zip, dist/checksums.txt
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
VERSION=${1:?usage: scripts/package-plugin.sh X.Y.Z}
grep -Eq "^[[:space:]]*version[[:space:]]*= \"$VERSION\"\$" "$ROOT/plugin/usage-routing/main.go" || {
    echo "version $VERSION is not the one in plugin/usage-routing/main.go" >&2; exit 1; }
"$ROOT/plugin/usage-routing/build.sh"
ZIP="usage-routing_${VERSION}_linux_amd64.zip"
rm -rf "$ROOT/dist"; mkdir "$ROOT/dist"
cd "$ROOT/dist"
python3 -m zipfile -c "$ZIP" "$ROOT/build/usage-routing.so"
sha256sum "$ZIP" > checksums.txt
cat checksums.txt
