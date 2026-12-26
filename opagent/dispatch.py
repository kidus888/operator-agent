"""The dispatcher: events start work, and each agent record says which events start it (`triggers`).

Nothing here names an agent's job: `reply.received` reaches the conversation agent because its record lists that
trigger. A new specialist is a new record with its triggers. In `solo` mode (the ablation, plan A10) every event goes
to the solo agent instead.

`step(ports)` reads what came in (mail, the owner's decisions and commands), runs the agents for each pending event in
order, and carries out the outbox. An event whose subject is busy (another agent holds its lease) stays pending for the
next step. `until_quiet` repeats steps until nothing is left to do.

A service that is down while it is read (mail, decisions, the owner's channel) is noted in the step's report and read
again next step; the rest of the step goes on.

With a scheduler (opagent/scheduler.py), each step beats once after the inbox is read and before any event runs: a
reply read in this step cancels its follow-up timer before the timer could fire. Without one, nothing falls due by
time (the event path alone, as the T8 tests drive it); the CLI and the sales week runner always pass one.

In parallel (`parallel` > 1, plan T17): the pending events are put in lanes, one lane per company (the company of the
person the event is about; events about no person share one lane). Lanes run at the same time, at most `parallel` at
once, and each runs its events in order (and then what they raised for the same company, without waiting for the other
lanes), so two people at one company never run together (R4 counts a company's people
in outreach) and one person's events keep their order. Runs share one database connection: this is safe because no
transaction is held across an `await` (tests/test_dispatch.py reads the code to hold that), so each transaction runs
whole before another run's code does. The spend caps count every run's held money (opagent/spend.py), so runs at once
cannot pass a cap together. A run that fails cancels the others; each cancelled run resumes from its checkpoint.

The kill switch: while it is on, no event runs (each stays pending, for when the owner resumes), the outbox sends
nothing, and the heartbeat raises what falls due but tells the owner nothing; the executor checks again before each
turn. A run that a crash or the kill switch stopped part-way resumes from its checkpoint when its event runs again.
"""
from __future__ import annotations

import asyncio
import json

from . import registry
from .services.ports import ServiceDown


class Dispatcher:
    def __init__(self, store, clock, *, executor, inbox, outbox, people, memory, mode: str = "team", scheduler=None,
                 parallel: int = 1):
        if mode not in ("team", "solo"):
            raise ValueError(mode)
        self.store, self.clock, self.executor, self.inbox, self.outbox = store, clock, executor, inbox, outbox
        self.people, self.memory, self.mode, self.scheduler = people, memory, mode, scheduler
        self.parallel = max(1, int(parallel))

    def killed(self) -> str | None:
        return self.executor.spend.killed()

    def agents_for(self, kind: str) -> list[str]:
        if self.mode == "solo":
            return ["solo"]
        agents = registry.current_all(self.store, "agent")
        out = []
        for key in sorted(agents):
            r = registry.resolve(agents, key)
            if not r["abstract"] and key != "solo" and kind in r.get("triggers", []):
                out.append(key)
        return out

    async def add_prospect(self, ports, person_id: str) -> dict:
        """A person from the directory joins the pipeline, with what the directory says about them and their company
        kept as facts with their source; `prospect.new` follows."""
        p = await ports.directory.person(person_id)
        if p is None:
            raise ValueError(f"{person_id} is not in the directory")
        if self.memory.suppressed(p["address"]):
            raise ValueError(f"{person_id}'s address is on the suppression list")
        company = next((c for c in await ports.directory.search() if c["id"] == p["company"]), {})
        with self.store.tx():
            row = self.people.add(person_id, company=p["company"], name=p["name"], address=p["address"],
                                  role=p.get("role", ""), source={"kind": "directory", "event": f"directory:{person_id}"})
            src = ("research", f"directory:{p['company']}")
            self.memory.remember("prospect", person_id, "name", p["name"], source=src, by="directory")
            self.memory.remember("prospect", person_id, "company", p["company"], source=src, by="directory")
            if p.get("role"):
                self.memory.remember("prospect", person_id, "role", p["role"], source=src, by="directory")
            for k in ("name", "sector", "stack", "size", "notes"):
                if company.get(k):
                    self.memory.remember("prospect", p["company"], k, company[k], source=src, by="directory")
            self.inbox.emit(f"new:{person_id}", "prospect.new", person_id)
        return row

    async def step(self, ports) -> dict:
        report = {"down": {}, "beat": None, "runs": [], "sent": []}
        for name in ("mail", "decisions", "owner"):          # a service that is down is read again next step
            try:
                report[name] = await getattr(self.inbox, name)(ports)
            except ServiceDown as e:
                report[name], report["down"][name] = [], str(e)[:300]
        if self.scheduler is not None:
            report["beat"] = self.scheduler.beat(tell=not self.killed())
        pending = self.store.all("SELECT * FROM events WHERE state='pending' ORDER BY id")
        await self.refresh_directory(ports, pending)
        lanes: dict[str, list[dict]] = {}
        for ev in pending:
            lanes.setdefault(self._lane(ev) if self.parallel > 1 else "all", []).append(ev)
        gate = asyncio.Semaphore(self.parallel)

        async def lane(key: str, events: list[dict]) -> None:
            async with gate:
                seen: set[int] = set()
                while events:
                    for ev in events:
                        if self.killed():             # the rest stay pending until the owner resumes
                            return
                        seen.add(ev["id"])
                        await self._event(ev, report)
                    if self.parallel <= 1:
                        return
                    # what this company's runs just raised (research -> prospect.qualified) runs now, not after the
                    # slowest other company finishes: a real run waited on one 200 s call (2026-12-23)
                    events = [e for e in self.store.all("SELECT * FROM events WHERE state='pending' ORDER BY id")
                              if e["id"] not in seen and self._lane(e) == key]
        if len(lanes) <= 1:
            for key, events in lanes.items():
                await lane(key, events)
        else:
            try:
                async with asyncio.TaskGroup() as group:
                    for key, events in lanes.items():
                        group.create_task(lane(key, events))
            except BaseExceptionGroup as e:           # one run's failure, as it would be raised one at a time
                raise e.exceptions[0] from None
        report["sent"] = await self.outbox.drain(ports)
        return report

    async def refresh_directory(self, ports, pending: list[dict]) -> list[str]:
        """What the directory says about each company with work this step, read again before any agent runs: a fact
        it no longer shows is replaced in memory (with its lineage), so no agent reads it as current or states it
        afterwards (the interim scenario stale-directory; until 2026-12-26 the directory was read only when a person
        joined). One directory read per step; a directory that is down leaves memory as it was. Returns what changed."""
        companies = {row["company"] for row in (self.people.get(ev["subject"]) for ev in pending if ev["subject"])
                     if row and row.get("company")}
        if not companies:
            return []
        try:
            listed = {c["id"]: c for c in await ports.directory.search()}
        except ServiceDown:
            return []
        changed = []
        for cid in sorted(companies):
            c = listed.get(cid)
            if not c:
                continue
            for k in ("name", "sector", "stack", "size", "notes"):
                held = self.memory.entry("prospect", cid, k)
                if c.get(k) and held is not None and held["value"] != c[k]:
                    self.memory.remember("prospect", cid, k, c[k], source=("research", f"directory:{cid}"),
                                         by="directory")
                    changed.append(f"{cid}.{k}")
        return changed

    def _lane(self, ev: dict) -> str:
        """Events about people at one company share a lane; events about no person share the system's lane."""
        if not ev["subject"]:
            return "system"
        row = self.people.get(ev["subject"])
        return f"company:{row['company']}" if row and row.get("company") else f"subject:{ev['subject']}"

    async def _event(self, ev: dict, report: dict) -> None:
        agents = self.agents_for(ev["kind"])
        if not agents:
            self._close(ev, "skipped", f"no agent's record lists {ev['kind']}")
            return
        payload = json.loads(ev["payload"])
        trigger = {"kind": ev["kind"], "key": ev["key"], **payload}
        busy = False
        for agent in agents:
            result = await self.executor.run(agent, ev["subject"], trigger, run_id=self._unfinished(agent, ev["key"]))
            report["runs"].append({"event": ev["key"], "agent": agent, **{k: result[k] for k in ("run_id", "state")}})
            busy = busy or result["state"] == "busy" or (result["state"] == "stopped" and bool(self.killed()))
        if not busy:
            self._close(ev, "done", ", ".join(agents))

    def _unfinished(self, agent: str, event_key: str) -> str | None:
        """The run of `agent` for this event that a crash (still `running`) or the kill switch (`stopped` by it) left
        part-way: it resumes from its checkpoint, under its own id, so it holds its own lease."""
        r = self.store.one("SELECT run_id FROM runs WHERE agent=? AND json_extract(trigger, '$.key')=? AND "
                           "(state='running' OR (state='stopped' AND stop_reason NOT LIKE 'BudgetExceeded%')) "
                           "ORDER BY started_at DESC LIMIT 1", agent, event_key)
        return r["run_id"] if r else None

    def _close(self, ev: dict, state: str, note: str) -> None:
        self.store.execute("UPDATE events SET state=?, handled_at=?, note=? WHERE id=?", state, self.clock.iso(), note,
                           ev["id"])

    def quiet(self) -> bool:
        """Nothing left to do now: no pending event, no row due in the outbox, nothing a crash left in `sending`, and no
        timer due. While the kill switch is on, nothing can be done, so it is quiet."""
        if self.killed():
            return True
        now = self.clock.iso()
        return (not self.store.one("SELECT 1 FROM events WHERE state='pending'") and not self.outbox.pending()
                and not self.store.one("SELECT 1 FROM outbox WHERE state='sending' AND (next_at IS NULL OR next_at <= ?)",
                                       now)
                and not (self.scheduler and self.store.one("SELECT 1 FROM timers WHERE state='pending' AND due_at <= ?",
                                                           now)))

    def next_due(self) -> str | None:
        """When something next falls due in virtual time (the scheduler's answer), for a runner that jumps the clock."""
        return self.scheduler.next_due() if self.scheduler else self.outbox.next_due()

    async def until_quiet(self, ports, *, max_steps: int = 10) -> list[dict]:
        steps = []
        for _ in range(max_steps):
            steps.append(await self.step(ports))
            if self.quiet():
                break
        return steps
