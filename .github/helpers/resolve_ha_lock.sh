#!/usr/bin/env bash
# Keep failed resolution red; report only a recognized pinned-Poetry solver conflict.
set -euo pipefail
log=$(mktemp)
trap 'rm -f "$log"' EXIT
if poetry add --group dev --lock --no-ansi "$@" > "$log" 2>&1; then
  cat "$log"
  printf 'resolved\n' > resolver-status.txt
else
  status=$?
  cat "$log"
  # Poetry's conflict explanation ends in "version solving failed.".
  # Never classify a network/index failure or unknown exception as a conflict.
  if grep -Eq '^(Because|So, because) .*version solving failed\.[[:space:]]*$' "$log" &&
      ! grep -Eiq 'timed? out|timeout|connection|network|HTTP[^[:alnum:]]*[45][0-9]{2}|could not reach|temporary failure|traceback' "$log"; then
    printf 'conflict\n' > resolver-status.txt
    echo "conflict=true" >> "$GITHUB_OUTPUT"
  else
    printf 'unclassified failure\n' > resolver-status.txt
  fi
  exit "$status"
fi
