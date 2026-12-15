#!/usr/bin/env bash
#
# scripts/harvest_traces.sh
#
# Pull new traces from the deployed Samvad HF Space into
# data/traces/YYYY-MM-DD.jsonl so they survive Space restarts.
#
# Env vars:
#   TRACE_SECRET  (required) — must match the HF Space's TRACE_SECRET.
#   SAMVAD_URL    (optional) — override the backend URL. Defaults to the
#                              arunapotter-samvad HF Space.
#
# Usage:
#   export TRACE_SECRET='<long random string matching HF secret>'
#   ./scripts/harvest_traces.sh
#
# The script:
#   1. Figures out the newest ts already saved locally (if any).
#   2. Calls GET /traces/export?since=<that ts> so we don't re-pull records
#      that are already committed.
#   3. Appends new records to data/traces/<today>.jsonl.
#   4. Prints a summary + hints you to git-add + commit.
#
# The HF Space's in-memory buffer is bounded (default 500 traces). If this
# script errors with 0 new records consistently while you expect traffic,
# either you're calling it too rarely or the buffer rolled over. Hit
# /traces/stats to sanity-check.

set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

: "${TRACE_SECRET:?TRACE_SECRET env var is not set. export it first.}"
SAMVAD_URL="${SAMVAD_URL:-https://arunapotter-samvad.hf.space}"

mkdir -p data/traces

# ----- 1. Figure out the newest local trace timestamp (if any) ---------------
latest_file=$(find data/traces -maxdepth 1 -name '*.jsonl' -type f | sort -r | head -1 || true)
since=""
if [ -n "$latest_file" ] && [ -s "$latest_file" ]; then
    # Parse the ts of the last line of the newest file.
    since=$(tail -1 "$latest_file" | python3 -c "import sys, json; print(json.loads(sys.stdin.read())['ts'])" 2>/dev/null || true)
fi

today=$(date -u +'%Y-%m-%d')
out="data/traces/${today}.jsonl"

# ----- 2. Call the export endpoint -------------------------------------------
echo "→ Pulling traces since: ${since:-<beginning of buffer>}"
echo "   from:                 $SAMVAD_URL"
echo ""

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT

if [ -n "$since" ]; then
    curl -sfS -G "$SAMVAD_URL/traces/export" \
        --data-urlencode "key=$TRACE_SECRET" \
        --data-urlencode "since=$since" \
        -o "$tmp"
else
    curl -sfS -G "$SAMVAD_URL/traces/export" \
        --data-urlencode "key=$TRACE_SECRET" \
        -o "$tmp"
fi

new_count=$(wc -l < "$tmp" | tr -d ' ')

if [ "$new_count" = "0" ]; then
    echo "✓ No new traces since last harvest."
    echo ""
    curl -sfS -G "$SAMVAD_URL/traces/stats" \
        --data-urlencode "key=$TRACE_SECRET" \
        | python3 -m json.tool
    exit 0
fi

# ----- 3. Append to today's file ---------------------------------------------
cat "$tmp" >> "$out"
total=$(wc -l < "$out" | tr -d ' ')

echo "✓ Pulled $new_count new trace(s)."
echo "  Appended to: $out (now $total line(s))"
echo ""

# ----- 4. Hints --------------------------------------------------------------
echo "Next steps:"
echo "  Review:   tail -3 $out | python3 -m json.tool"
echo "  Commit:   git add $out && git commit -m 'Harvest traces ${today}'"
