"""The whole system wired on a temporary folder, as the CLI wires it (T12): for the tests and the restart driver.

`heartbeat=True` gives the dispatcher its scheduler (timers, commitments, polls, the week, pace and stalls); the T8
tests drive the event path alone and leave it out. The prospects are invented."""
import asyncio
import json
from pathlib import Path

from opagent import registry
from opagent.clock import VirtualClock
from opagent.dispatch import Dispatcher
from opagent.executor import Executor
from opagent.inbox import Inbox
from opagent.memory import Memory
from opagent.outbox import Outbox
from opagent.people import People
from opagent.scheduler import Scheduler
from opagent.services.channels import local_ports
from opagent.services.local import LocalWorld
from opagent.spend import Spend
from opagent.store import Store

SEED = registry.load()
OWNER = SEED.owners["developer"]
DANA = "dana@quillfern.example"
START = "2026-12-28T06:00:00Z"                                  # Monday 09:00 at +03:00


class System:
    def __init__(self, tmp: Path, models, *, factory_url=None, factory_secret="", mode="team", heartbeat=False):
        self.store = Store(tmp / "state.db")
        registry.seed_store(self.store)
        self.clock = VirtualClock(self.store, start=START)
        self.world = LocalWorld(tmp / "world.db", self.clock, OWNER)
        self.ports = local_ports(self.world, factory_url=factory_url, factory_secret=factory_secret, run_id="test")
        self.memory, self.people = Memory(self.store, self.clock, OWNER), People(self.store, self.clock)
        self.spend = Spend(self.store, self.clock, OWNER)
        self.outbox = Outbox(self.store, self.clock, people=self.people, memory=self.memory, owner_id="developer",
                             spend=self.spend)
        self.trace_dir = tmp / "traces"
        self.executor = Executor(self.store, self.clock, owner_id="developer", models=models, spend=self.spend,
                                 memory=self.memory, people=self.people, outbox=self.outbox, ports=self.ports,
                                 trace_dir=self.trace_dir)
        self.inbox = Inbox(self.store, self.clock, people=self.people, memory=self.memory, spend=self.spend,
                           executor=self.executor)
        self.scheduler = Scheduler(self.store, self.clock, outbox=self.outbox, people=self.people, memory=self.memory,
                                   owner_id="developer", tracer=self.executor.tracer("heartbeat")) if heartbeat else None
        self.dispatch = Dispatcher(self.store, self.clock, executor=self.executor, inbox=self.inbox, outbox=self.outbox,
                                   people=self.people, memory=self.memory, mode=mode, scheduler=self.scheduler)
        if not self.world.db.one("SELECT 1 FROM people WHERE id='p-dana'"):
            self.world.add_company("quillfern", "Quillfern Analytics", sector="analytics", stack="Python (Django)",
                                   notes="refund-approval service with a backlog of rule changes")
            self.world.add_person("p-dana", "quillfern", "Dana Reyes", DANA, role="engineering lead")

    def go(self, coro):
        return asyncio.run(coro)

    def quiet(self):
        return self.go(self.dispatch.until_quiet(self.ports))

    def approvals(self):
        return self.world.db.all("SELECT * FROM approvals ORDER BY at")

    def trace(self):
        path = self.trace_dir / "steps.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
