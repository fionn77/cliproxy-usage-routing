#!/bin/sh
# Test and build the usage-routing plugin as a C shared library for the
# proxy image (Debian bookworm, glibc 2.36, linux/amd64), then install it.
#   plugin/usage-routing/build.sh            test + build into build/
#   plugin/usage-routing/build.sh --install  also copy to $CLIPROXY_DIR/plugins/
#     (CLIPROXY_DIR: the proxy's data directory, default /srv/docker/cliproxy)
# A running proxy picks up a replaced file only after a container restart.
set -eu
SRC=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$SRC/../.." && pwd)
OUT="$ROOT/build"
IMAGE=golang:1.24-bookworm
mkdir -p "$OUT"
docker run --rm --pull=never --user "$(id -u):$(id -g)" -e HOME=/tmp -e GOCACHE=/tmp/gocache -e GOFLAGS=-mod=mod \
    -v "$SRC:/src:ro" -v "$OUT:/out" -w /src "$IMAGE" \
    sh -c 'go vet . && go test . && go build -buildmode=c-shared -trimpath -o /out/usage-routing.so .'
rm -f "$OUT/usage-routing.h"
echo "built $OUT/usage-routing.so"
if [ "${1:-}" = "--install" ]; then
    DIR=${CLIPROXY_DIR:-/srv/docker/cliproxy}/plugins
    install -d -m 0755 "$DIR"
    install -m 0644 "$OUT/usage-routing.so" "$DIR/usage-routing.so"
    echo "installed $DIR/usage-routing.so"
fi
