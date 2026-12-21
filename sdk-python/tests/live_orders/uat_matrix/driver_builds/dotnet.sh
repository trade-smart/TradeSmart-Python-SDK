#!/bin/sh
# Build steps of the .NET driver (see driver_store.py), run in sdk-dotnet's `dev` service (no network; the
# packages are downloaded by `deps`). $1: the staging folder.
# The source is copied into the container and built there: no output folder is shared with another build,
# no object file of an older source is there to be reused, and the checkout is not written to.
set -eu
out="$1"
mkdir /tmp/driver-build
cd /tmp/driver-build
tar -C /repo/sdk-dotnet --exclude=bin --exclude=obj --exclude=TestResults --exclude=./artifacts \
    --exclude=./.live-results -cf /tmp/driver-source.tar .
tar -xf /tmp/driver-source.tar
# The audit needs nuget.org, which this service cannot reach; the gates and CI run it. The lock files still pin
# every package's version and content.
dotnet restore tests/TradeSmart.LiveDriver.Offline --locked-mode -p:NuGetAudit=false
dotnet build tests/TradeSmart.LiveDriver.Offline -c Release --no-restore
cp -r tests/TradeSmart.LiveDriver/bin/Release/net10.0 "$out/driver"
cp -r tests/TradeSmart.LiveDriver.Offline/bin/Release/net10.0 "$out/offline"
echo ".NET SDK $(dotnet --version)" > "$out/../toolchain.txt"
