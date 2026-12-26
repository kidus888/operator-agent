#!/usr/bin/env bash
# Run the relay, and start it again when it ends asking for it (exit code 75: polls kept failing). On start it resumes
# the open sessions and sends any answer left unsent, so a restart loses about a minute, not the run.
#   scripts/relay.sh operator
# A stop (Ctrl-C, TERM) is passed on to the relay, which finishes its items and ends: no second relay is left polling.
set -u
cd "$(dirname "$0")/.."
contract="${1:-operator}"
child=0
trap 'if [ "$child" -ne 0 ]; then kill -TERM "$child" 2>/dev/null; wait "$child"; fi; exit 143' TERM INT
while true; do
  .venv/bin/python -m opagent.relay --contract "$contract" &
  child=$!
  wait "$child"
  code=$?
  child=0
  [ "$code" -eq 75 ] || exit "$code"
  echo "$(date +%Y-%m-%dT%H:%M:%S) relay: started again after repeated poll failures"
  sleep 3
done
