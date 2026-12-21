#!/bin/sh
# Build steps of the JavaScript driver (see driver_store.py), run in sdk-javascript's `dev` service.
# $1: the staging folder. The driver runs from the store alone, so the production packages go with it,
# installed from the lock file.
# The source is copied into the container and built there: no output folder is shared with another build,
# no object file of an older source is there to be reused, and the checkout is not written to.
set -eu
out="$1"
mkdir /tmp/driver-build
cd /tmp/driver-build
tar -C /repo/sdk-javascript --exclude=./node_modules --exclude=./dist --exclude='./dist.tmp-*' \
    --exclude=./coverage --exclude=./.live-results -cf /tmp/driver-source.tar .
tar -xf /tmp/driver-source.tar
npm ci --no-audit --no-fund
npm run build
mkdir -p "$out/tests/live_orders" "$out/tests/helpers"
cp -r dist "$out/dist"
cp package.json package-lock.json "$out/"
cp tests/live_orders/driver.ts "$out/tests/live_orders/"
cp tests/helpers/offline-driver.ts "$out/tests/helpers/"
(cd "$out" && npm ci --omit=dev --ignore-scripts --no-bin-links --no-audit --no-fund)
{ echo "node $(node --version)"; echo "tsc $(node_modules/.bin/tsc --version)"; } > "$out/../toolchain.txt"
