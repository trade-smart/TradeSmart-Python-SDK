#!/bin/sh
# Build steps of the Rust driver (see driver_store.py), run in sdk-rust's `dev` service (no network; the
# crates are downloaded by `deps`). $1: the staging folder. Cargo judges the workspace's own crates by file
# times, so it gets a target folder of this container too; every crate is compiled each time.
# The source is copied into the container and built there: no output folder is shared with another build,
# no object file of an older source is there to be reused, and the checkout is not written to.
set -eu
out="$1"
mkdir /tmp/driver-build
cd /tmp/driver-build
tar -C /repo/sdk-rust --exclude=./target --exclude=./bin --exclude=./coverage --exclude=./.live-results \
    -cf /tmp/driver-source.tar .
tar -xf /tmp/driver-source.tar
export CARGO_TARGET_DIR=/tmp/driver-target
sh scripts/build-livedriver.sh
cp bin/livedriver bin/livedriver-offline "$out/"
rustc --version > "$out/../toolchain.txt"
