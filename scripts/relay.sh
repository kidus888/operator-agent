#!/usr/bin/env bash
# Run the relay, and start it again when it ends asking for it (exit code 75: polls kept failing). On start it resumes
# the open sessions and sends any answer left unsent, so a restart loses about a minute, not the run.
#   scripts/relay.sh operator
set -u
cd "$(dirname "$0")/.."
contract="${1:-operator}"
while true; do
  uv run python -m opagent.relay --contract "$contract"
  code=$?
  [ "$code" -eq 75 ] || exit "$code"
  echo "$(date +%Y-%m-%dT%H:%M:%S) relay: started again after repeated poll failures"
  sleep 3
done
