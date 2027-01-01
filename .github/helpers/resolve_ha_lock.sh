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
  # Poetry 2.5.1 can indent numbered derivations and split the conclusion
  # over lines. Require a conflict explanation within one paragraph.
  # Never classify a network/index failure or unknown exception as a conflict.
  if awk '
    /^[[:blank:]]*$/ { explanation = 0 }
    /^[[:blank:]]*(\([0-9]+\)[[:blank:]]*)?(Because[[:blank:]]|So,[[:blank:]]+because[[:blank:]]|Thus,[[:blank:]]+)/ {
      explanation = 1
    }
    explanation && /version solving failed\.?[[:blank:]]*$/ { found = 1 }
    END { exit !found }
  ' "$log" &&
      ! grep -Eiq 'timed? out|read timeout|connect timeout|connection (error|refused|reset|aborted|broken)|network (error|failure|is unreachable)|HTTP[^[:alnum:]]*[45][0-9]{2}|could not reach|could not connect|failed to establish|all attempts to connect|temporary failure|traceback' "$log"; then
    printf 'conflict\n' > resolver-status.txt
    echo "conflict=true" >> "$GITHUB_OUTPUT"
  else
    printf 'unclassified failure\n' > resolver-status.txt
  fi
  exit "$status"
fi
