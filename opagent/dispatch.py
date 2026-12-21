"""The dispatcher: events start work, and each agent record says which events start it (`triggers`).

Nothing here names an agent's job: `reply.received` reaches the conversation agent because its record lists that
trigger. A new specialist is a new record with its triggers. In `solo` mode (the ablation, plan A10) every event goes
to the solo agent instead.

`step(ports)` reads what came in (mail, the owner's decisions and commands), runs the agents for each pending event in
order, and carries out the outbox. An event whose subject is busy (another agent holds its lease) stays pending for the
next step. `until_quiet` repeats steps until nothing is left to do. T9 adds the scheduler (timers in virtual time) and
the heartbeat.
"""
from __future__ import annotations

import json

from . import registry


class Dispatcher:
    def __init__(self, store, clock, *, executor, inbox, outbox, people, memory, mode: str = "team"):
        if mode not in ("team", "solo"):
            raise ValueError(mode)
        self.store, self.clock, self.executor, self.inbox, self.outbox = store, clock, executor, inbox, outbox
        self.people, self.memory, self.mode = people, memory, mode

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
        report = {"mail": await self.inbox.mail(ports), "decisions": await self.inbox.decisions(ports),
                  "owner": await self.inbox.owner(ports), "runs": [], "sent": []}
        for ev in self.store.all("SELECT * FROM events WHERE state='pending' ORDER BY id"):
            agents = self.agents_for(ev["kind"])
            if not agents:
                self._close(ev, "skipped", f"no agent's record lists {ev['kind']}")
                continue
            payload = json.loads(ev["payload"])
            trigger = {"kind": ev["kind"], "key": ev["key"], **payload}
            busy = False
            for agent in agents:
                result = await self.executor.run(agent, ev["subject"], trigger)
                report["runs"].append({"event": ev["key"], "agent": agent, **{k: result[k] for k in ("run_id", "state")}})
                busy = busy or result["state"] == "busy"
            if not busy:
                self._close(ev, "done", ", ".join(agents))
        report["sent"] = await self.outbox.drain(ports)
        return report

    def _close(self, ev: dict, state: str, note: str) -> None:
        self.store.execute("UPDATE events SET state=?, handled_at=?, note=? WHERE id=?", state, self.clock.iso(), note,
                           ev["id"])

    def quiet(self) -> bool:
        return not self.store.one("SELECT 1 FROM events WHERE state='pending'") and not self.outbox.pending()

    async def until_quiet(self, ports, *, max_steps: int = 10) -> list[dict]:
        steps = []
        for _ in range(max_steps):
            steps.append(await self.step(ports))
            if self.quiet():
                break
        return steps
