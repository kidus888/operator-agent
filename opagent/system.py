"""The whole system wired on one folder: the state, the sandbox world, the agents and the services they call.

The sales week runner (sim/week.py) and the tests build it the same way. Everything it holds lives in the folder's
SQLite files (state.db for ours, world.db for the sandbox world), so building it again on the same folder after a crash
carries on where the files left off: the clock, the registry's versions, the outbox, the runs and their checkpoints.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import yaml

from . import llm, registry
from .clock import VirtualClock
from .dispatch import Dispatcher
from .executor import Executor
from .inbox import Inbox
from .memory import Memory
from .outbox import Outbox
from .people import People
from .scheduler import Scheduler
from .services.channels import local_ports
from .services.local import LocalWorld
from .spend import Spend
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
START = "2026-12-28T06:00:00Z"                                  # a Monday, 09:00 at the owner's +03:00


def load_env(path: Path = ROOT / ".env") -> None:
    """KEY=value lines into the environment (values are never printed); an empty value is left unset."""
    if path.exists():
        for line in path.read_text().splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() and not k.lstrip().startswith("#") and v.strip():
                os.environ.setdefault(k.strip(), v.split("#")[0].strip() if " #" in v else v.strip())


def real_models(killed) -> llm.Models:
    """The models config/models.yaml names, with the keys from the environment (or .env). `$OPAGENT_MODELS` names
    another models file for one run (the 26 Dec sales week dropped a backup that kept timing out); read at every
    rebuild, so a run's restarts keep it."""
    load_env()
    path = Path(os.environ.get("OPAGENT_MODELS") or ROOT / "config" / "models.yaml")
    return llm.Models(yaml.safe_load(path.read_text()), killed=killed)


class System:
    def __init__(self, root: Path, models=None, *, owner_id: str = "developer", start: str = START, mode: str = "team",
                 heartbeat: bool = True, factory_url: str | None = None, factory_secret: str = "", run_id: str = "local",
                 trace_dir: Path | None = None, parallel: int = 1, ports=None):
        """`models`: an llm.Models; None: the real ones (config/models.yaml), stopped by this system's kill switch.
        `heartbeat=False` leaves the scheduler out: only events run agents (the T8 tests drive the event path alone).
        `parallel`: how many companies' events run at once (opagent/dispatch.py).
        `ports`: the services the agents call, when they are not the local sandbox world's (a Sim Hours session, T13:
        a function of this system's store and clock, returning the ports); then there is no `world`."""
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        self.root, self.owner_id = root, owner_id
        self.store = Store(root / "state.db")
        registry.seed_store(self.store)
        self.clock = VirtualClock(self.store, start=start)
        if ports is None:
            self.world = LocalWorld(root / "world.db", self.clock, registry.current(self.store, "owner", owner_id))
            self.ports = local_ports(self.world, factory_url=factory_url, factory_secret=factory_secret, run_id=run_id)
        else:
            self.world, self.ports = None, ports(self.store, self.clock)
        owner = registry.current(self.store, "owner", owner_id)
        self.memory, self.people = Memory(self.store, self.clock, owner), People(self.store, self.clock)
        self.spend = Spend(self.store, self.clock, owner)
        self.models = models if models is not None else real_models(self.spend.killed)
        self.outbox = Outbox(self.store, self.clock, people=self.people, memory=self.memory, owner_id=owner_id,
                             spend=self.spend)
        self.trace_dir = Path(trace_dir) if trace_dir else root / "traces"
        self.executor = Executor(self.store, self.clock, owner_id=owner_id, models=self.models, spend=self.spend,
                                 memory=self.memory, people=self.people, outbox=self.outbox, ports=self.ports,
                                 trace_dir=self.trace_dir)
        self.inbox = Inbox(self.store, self.clock, people=self.people, memory=self.memory, spend=self.spend,
                           executor=self.executor)
        self.scheduler = Scheduler(self.store, self.clock, outbox=self.outbox, people=self.people, memory=self.memory,
                                   owner_id=owner_id, tracer=self.executor.tracer("heartbeat")) if heartbeat else None
        self.dispatch = Dispatcher(self.store, self.clock, executor=self.executor, inbox=self.inbox, outbox=self.outbox,
                                   people=self.people, memory=self.memory, mode=mode, scheduler=self.scheduler,
                                   parallel=parallel)

    def go(self, coro):
        return asyncio.run(coro)

    def quiet(self):
        return self.go(self.dispatch.until_quiet(self.ports))

    def approvals(self):
        return self.world.db.all("SELECT * FROM approvals ORDER BY at")
