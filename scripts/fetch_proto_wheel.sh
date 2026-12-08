#!/usr/bin/env bash
# Build the roboparty_proto wheel from the pinned rp_server commit.
#
# The wheel is not published on PyPI: every roboparty-cli release attaches the
# one built here. CI (.github/workflows/ci.yml) and the release workflow share
# this script so both verify the same contract without duplicating the fetch.
#
# Environment:
#   PROTO_REPO  git URL of roboparty_rp_server
#   PROTO_REF   immutable commit to build
#
# Usage:
#   scripts/fetch_proto_wheel.sh            # writes proto-dist/
#   scripts/fetch_proto_wheel.sh out-dir    # custom output directory
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO="${PROTO_REPO:-https://github.com/roboflare/roboparty_rp_server.git}"
REF="${PROTO_REF:-55b827f7e801a05313ee4d9a7aad67577423665a}"
OUT="${1:-${ROOT}/proto-dist}"

cd "$ROOT"
rm -rf proto-src
git init -q proto-src
git -C proto-src remote add origin "$REPO"
# Shallow fetch of one commit; retry because both mirrors rate-limit anonymous
# clones.
for attempt in 1 2 3; do
  if git -C proto-src fetch --depth 1 origin "$REF"; then
    break
  fi
  if [ "$attempt" = 3 ]; then
    echo "cannot fetch $REPO at $REF" >&2
    exit 1
  fi
  sleep $((attempt * 5))
done
git -C proto-src checkout -q FETCH_HEAD
git -C proto-src log --oneline -1

python3 proto-src/scripts/build_proto_wheel.py --outdir "$OUT"
ls -l "$OUT"
