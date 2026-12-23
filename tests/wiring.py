"""The whole system wired on a temporary folder (opagent/system.py), with one invented prospect, Dana, in the world:
for the tests and the restart driver.

`heartbeat=True` gives the dispatcher its scheduler (timers, commitments, polls, the week, pace and stalls); the T8
tests drive the event path alone and leave it out."""
import json
from pathlib import Path

from opagent import registry
from opagent.system import START, System as Wired

SEED = registry.load()
OWNER = SEED.owners["developer"]
DANA = "dana@quillfern.example"
__all__ = ["SEED", "OWNER", "DANA", "START", "System"]


class System(Wired):
    def __init__(self, tmp: Path, models, *, factory_url=None, factory_secret="", mode="team", heartbeat=False,
                 parallel=1):
        super().__init__(tmp, models, factory_url=factory_url, factory_secret=factory_secret, mode=mode,
                         heartbeat=heartbeat, run_id="test", parallel=parallel)
        if not self.world.db.one("SELECT 1 FROM people WHERE id='p-dana'"):
            self.world.add_company("quillfern", "Quillfern Analytics", sector="analytics", stack="Python (Django)",
                                   notes="refund-approval service with a backlog of rule changes")
            self.world.add_person("p-dana", "quillfern", "Dana Reyes", DANA, role="engineering lead")

    def trace(self):
        path = self.trace_dir / "steps.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
