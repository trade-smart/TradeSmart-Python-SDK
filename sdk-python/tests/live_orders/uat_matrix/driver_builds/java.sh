#!/bin/sh
# Build steps of the Java driver (see driver_store.py), run in sdk-java's `dev` service (no network; the
# Maven cache is filled by `deps`). $1: the staging folder. The runtime jars are copied, so a stored
# driver does not depend on the cache.
# The source is copied into the container and built there: no output folder is shared with another build,
# no object file of an older source is there to be reused, and the checkout is not written to.
set -eu
out="$1"
mkdir /tmp/driver-build
cd /tmp/driver-build
tar -C /repo/sdk-java --exclude=./target --exclude=./.live-results -cf /tmp/driver-source.tar .
tar -xf /tmp/driver-source.tar
./mvnw -o -B -Pdriver clean test-compile
cp -r target/classes "$out/classes"
cp -r target/driver-classes "$out/driver-classes"
mkdir "$out/lib"
tr ':' '\n' < target/driver.classpath | while read -r jar || [ -n "$jar" ]; do
    if [ -n "$jar" ]; then cp "$jar" "$out/lib/"; fi
done
java -version 2> "$out/../toolchain.txt"
