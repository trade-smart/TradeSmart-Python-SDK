#!/bin/sh
# Build steps of the Go driver (see driver_store.py), run in sdk-go's `dev` service (no network; the modules
# are downloaded by `deps`). $1: the staging folder. Static binaries; Go's shared build cache is keyed by
# content, so it never returns an older source's object.
# The source is copied into the container and built there: no output folder is shared with another build,
# no object file of an older source is there to be reused, and the checkout is not written to.
set -eu
out="$1"
mkdir /tmp/driver-build
cd /tmp/driver-build
tar -C /repo/sdk-go --exclude=./bin --exclude=./coverage.out --exclude=./.live-results -cf /tmp/driver-source.tar .
tar -xf /tmp/driver-source.tar
export CGO_ENABLED=0
go build -tags livedriver -trimpath -o "$out/livedriver" ./tests/livedriver
go build -tags livedriver -trimpath -o "$out/livedriver-offline" ./tests/livedriver/offline
go version > "$out/../toolchain.txt"
