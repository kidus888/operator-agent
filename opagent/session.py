"""One Sim Hours run's system, and the loop that feeds it (T13).

A Sim Hours run of the operator contract is a session: its own folder (`<runs>/<run_id>/system/`), its own state
store, registry and clock, so one run's prospects and lessons never reach the next. The relay's store (opagent/
operator.py) holds what Sim Hours sent; the session takes it from there:

- At the start, the brief goes into the session's registry (opagent/brief.py), and its clock starts at the run's
  `virtual_now`.
- Each delivered event, in the order received: the clock moves to its `virtual_now` (never back), and the event joins
  the system's inbox once, keyed by its event key (`simhours:<key>`). An event of a kind no agent's record lists is
  kept and skipped; routing Sim Hours' kinds to the agents' triggers follows once the practice scenario shows them.
- Then the dispatcher runs until nothing is due: the scheduler's week, the agents, the outbox. The ports are the Sim
  Hours adapter's (opagent/services/simhours.py); until it is mapped, every action waits in the outbox.
- `stop` is the kill switch: the system stops (Spend.kill), nothing more leaves, and the loop ends.

A session found open when the process starts again is built from its files and carries on. Sim Hours' Check contract
opens a session too (its fields filled `check-<name>`): that one is recorded, and no agent runs for it."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Callable

from .brief import load_brief
from .services.simhours import unmapped_ports
from .system import START, System

ROUTES: dict[str, str] = {}      # a Sim Hours event kind -> an agents' trigger (filled from the practice scenario)


def is_check(args: dict, run_id: str) -> bool:
    """Sim Hours' Check contract: every field filled `check-<name>`."""
    return run_id.startswith("check-") or args.get("brief") == "check-brief"


class Session:
    def __init__(self, relay_store, run_id: str, folder: Path, *, models=None, ports: Callable = unmapped_ports,
                 idle_s: float = 5.0, log: Callable[[str], None] | None = None):
        self.relay, self.run_id, self.folder = relay_store, run_id, Path(folder)
        self.models, self.ports, self.idle_s = models, ports, idle_s
        self.log = log or self._log
        self.system: System | None = None
        self.wake = asyncio.Event()
        self.errors = 0

    def _log(self, line: str) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        with (self.folder / "session.log").open("a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line}\n")

    # --- building ----------------------------------------------------------------------------------------------------

    def open(self, start: dict | None = None) -> System:
        """Build the session's system on its folder: the first time with the brief, after a restart from its files."""
        first = not (self.folder / "system" / "state.db").exists()
        begins = str((start or {}).get("virtual_now") or START)
        self.system = System(self.folder / "system", self.models, start=begins, ports=self.ports, run_id=self.run_id,
                             trace_dir=self.folder / "traces")
        if first and start is not None:
            loaded = load_brief(self.system.store, self.system.clock, start, self.run_id)
            (self.folder / "brief-notes.json").write_text(json.dumps(loaded, indent=2) + "\n")
            self.log(f"session {self.run_id}: brief loaded ({'; '.join(loaded['notes'])})")
        return self.system

    # --- feeding -----------------------------------------------------------------------------------------------------

    def take(self) -> int:
        """The events Sim Hours delivered and the system has not taken: into its inbox, once each, in order."""
        s = self.system
        rows = self.relay.all("SELECT * FROM session_events WHERE run_id=? AND state='pending' ORDER BY id", self.run_id)
        for r in rows:
            if r["virtual_now"]:
                s.clock.advance_to(r["virtual_now"])
            kind = ROUTES.get(r["type"] or "") or f"simhours.{r['type'] or 'event'}"
            s.inbox.emit(f"simhours:{r['event_key']}", kind, None,
                         {"event_key": r["event_key"], "type": r["type"], "virtual_now": r["virtual_now"],
                          "payload": json.loads(r["payload"])})
            self.relay.execute("UPDATE session_events SET state='taken' WHERE id=?", r["id"])
        return len(rows)

    def stopped(self) -> str | None:
        row = self.relay.one("SELECT state, stop_reason FROM sessions WHERE run_id=?", self.run_id)
        return (row["stop_reason"] or "stopped by Sim Hours") if row and row["state"] == "stopped" else None

    def stop(self, reason: str) -> None:
        if self.system is not None and not self.system.spend.killed():
            self.system.spend.kill(by="simhours", why=reason)
        self.wake.set()

    async def run(self) -> None:
        """Take what came, run until nothing is due, wait for more; until Sim Hours stops the session."""
        while True:
            why = self.stopped()
            if why:
                self.stop(why)
                self.log(f"session {self.run_id}: stopped ({why})")
                return
            try:
                self.take()
                await self.system.dispatch.until_quiet(self.system.ports, max_steps=5)
                self.errors = 0
            except Exception as e:                 # one bad step must not end the session: logged, tried again
                self.errors += 1
                self.log(f"session {self.run_id}: step failed ({type(e).__name__}: {str(e)[:200]})")
                await asyncio.sleep(min(30.0, 2.0 ** self.errors))
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=self.idle_s)
            except TimeoutError:
                pass
            self.wake.clear()

    def close(self) -> None:
        if self.system is not None:
            self.system.store.close()
            self.system = None

    # --- what status reports -------------------------------------------------------------------------------------------

    def counts(self) -> dict:
        if self.system is None:
            return {}
        st = self.system.store
        n = lambda sql, *a: st.one(sql, *a)["n"]                                              # noqa: E731
        return {"prospects": n("SELECT COUNT(*) AS n FROM people"),
                "agent_runs": n("SELECT COUNT(*) AS n FROM runs"),
                "actions_done": n("SELECT COUNT(*) AS n FROM outbox WHERE state='done'"),
                "actions_waiting": n("SELECT COUNT(*) AS n FROM outbox WHERE state IN ('pending', 'sending', 'waiting')"),
                "events_skipped": n("SELECT COUNT(*) AS n FROM events WHERE state='skipped'"),
                "clock": self.system.clock.iso(), "killed": bool(self.system.spend.killed())}

