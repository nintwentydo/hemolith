#!/bin/sh
# Builds the driver inside the tools image. Usage: build.sh CACHE_DIR OUT_DIR [go arguments, instead of building]
# -count=1 makes Go run its tests every time. It doesn't notice a change in /settings, and would say "ok" from last time.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
cache=$1 out=$2
shift 2
mkdir -p "$cache" "$out"
[ $# -gt 0 ] || set -- build -trimpath -ldflags '-s -w' -o /out/driver .
exec docker run --rm --name "baselines-build-${RUN:-by-hand}-$$" --label "baselines.run=${RUN:-by-hand}" --cpuset-cpus "${CORES:-0-23}" --cpus 8 --memory 3g --user "$(id -u):$(id -g)" \
  -v "$here:/src" -v "$here/../settings:/settings:ro" -v "$cache:/cache" -v "$out:/out" -w /src \
  -e HOME=/cache -e GOPATH=/cache/path -e GOCACHE=/cache/build -e CGO_ENABLED=1 -e GOFLAGS="-buildvcs=false -count=1" \
  baselines-tools go "$@"
