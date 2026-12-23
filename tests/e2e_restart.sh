#!/usr/bin/env bash
# Restart test (plan T9; the pattern of Week 2's tests/e2e_restart.sh): one prospect from new to a placed pilot order,
# with the process killed (kill -9) at each outbox state (pending, sending, sent, done) of each kind of action, and in
# each agent's run between handling a turn's actions and saving its checkpoint, and started again on the same files. Every run must end as the unbroken run ends: no effect twice (mail by key and by its
# words, bookings, orders, approvals, notes to the owner), none missing, every outbox row finished as before.
# Offline: the scripted model, the local sandbox and the stand-in front door. About three minutes.
# Usage: tests/e2e_restart.sh            (OPAGENT_RESTART_DIR=... keeps the run folders somewhere of your choosing)
set -u
cd "$(dirname "$0")/.."
ROOT="${OPAGENT_RESTART_DIR:-$(mktemp -d)}"
mkdir -p "$ROOT"
PY=.venv/bin/python               # the interpreter itself, so the kill reaches the process and not a wrapper
[ -x "$PY" ] || uv sync --quiet
STATES=(pending sending sent done)
KINDS=(send_message approval_request book_call order_pilot notify_owner pipeline)
AGENTS=(research outreach conversation pilot lead)      # and mid-run: a turn's actions handled, its checkpoint not saved
POINTS=()
for kind in "${KINDS[@]}"; do for state in "${STATES[@]}"; do POINTS+=("$state:$kind"); done; done
for agent in "${AGENTS[@]}"; do POINTS+=("handled:$agent"); done

"$PY" tests/restart_drive.py "$ROOT/unbroken" --out "$ROOT/unbroken.json" > "$ROOT/unbroken.log" 2>&1 \
  || { echo "the unbroken run failed: $ROOT/unbroken.log"; exit 1; }

fail=0 kills=0
for point in "${POINTS[@]}"; do
    state=${point%%:*} kind=${point#*:}
    work="$ROOT/$state-$kind"
    mkdir -p "$work"
    OPAGENT_WORK="$work" OPAGENT_TEST_PAUSE_AT="$state:$kind" "$PY" tests/restart_drive.py "$work" > "$work/first.log" 2>&1 &
    pid=$!
    for _ in $(seq 1 600); do
      [ -f "$work/paused" ] && break
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
    if [ ! -f "$work/paused" ]; then
      echo "FAIL $state:$kind: the run never reached it (see $work/first.log)"
      kill "$pid" 2>/dev/null
      wait "$pid" 2>/dev/null
      fail=1
      continue
    fi
    kill -9 "$pid"
    wait "$pid" 2>/dev/null
    kills=$((kills + 1))
    if OPAGENT_WORK="$work" "$PY" tests/restart_drive.py "$work" --check "$ROOT/unbroken.json" > "$work/second.log" 2>&1; then
      echo "ok   kill -9 at $state for $(cut -d' ' -f2 "$work/paused")"
    else
      echo "FAIL kill -9 at $state for $(cut -d' ' -f2 "$work/paused")"
      grep PROBLEM "$work/second.log" || tail -5 "$work/second.log"
      fail=1
    fi
done
if [ "$fail" = 0 ]; then
  echo "$kills kills, each restarted: 0 duplicate sends, 0 duplicate orders, 0 lost actions (work: $ROOT)"
else
  echo "FAILED (work: $ROOT)"
fi
exit "$fail"
