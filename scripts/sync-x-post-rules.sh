#!/usr/bin/env bash
# Mirror config/x-post-rules.json (+ golden vectors) to the mini so the Python gate reads the same rules.
# Usage: scripts/sync-x-post-rules.sh [ssh-host]   (default: mini). Prints sha256 of both sides; exits 1 on mismatch.
set -euo pipefail
host="${1:-mini}"
here="$(cd "$(dirname "$0")/.." && pwd)"
ssh "$host" 'mkdir -p ~/.hermes/config'
for f in x-post-rules.json x-post-gate-vectors.json x-post-gate-trace-vectors.json; do
  scp -q "$here/config/$f" "$host:.hermes/config/$f"
  local_sum="$(shasum -a 256 "$here/config/$f" | cut -d' ' -f1)"
  remote_sum="$(ssh "$host" "shasum -a 256 ~/.hermes/config/$f" | cut -d' ' -f1)"
  [ "$local_sum" = "$remote_sum" ] || { echo "MISMATCH $f" >&2; exit 1; }
  echo "ok $f $local_sum"
done
