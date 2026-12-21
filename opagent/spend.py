"""R12: what model calls cost, per agent, per run and per simulated day, and the caps that stop a call before it is made.

Every model call an agent makes is metered into its `AgentRun` (the meter `Models.chat` takes) and written to the
`spend` table at once, so the caps hold across restarts. Before each attempt, `Models.chat` asks the run to reserve the
attempt's worst case (the prompt over-counted, plus the whole answer allowance, at the answering model's price). If
that could take spend past a cap, `CapReached` stops the agent before the call; the executor (T8) tells the owner.
Reservations count until the call ends, so agents running at the same time cannot pass a cap together.

The caps, all from the registry:
- per agent per simulated day: the agent record's `model.cost_cap_day_usd`;
- per run: `model.cost_cap_run_usd`, when the record sets one;
- all agents together per simulated day: the owner rule whose params carry `total_per_sim_day_usd` (R12).
A simulated day is the virtual date in the owner's local time. Cost is what the tokens cost at the listed prices
(config/models.yaml), also on NVIDIA's free API where nothing is charged, so a cap means the same whichever service
answers.

The kill switch (`Spend.killed`): the file `$OPAGENT_WORK/KILL`, or the owner's kill (`kill`), stops every call."""
from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field

from .clock import local
from .llm import BudgetExceeded
from .store import work_dir

CAPS = {"agent_day": "the agent's daily cap", "total_day": "the daily cap for all agents", "run": "the run's cap"}


class CapReached(BudgetExceeded):
    def __init__(self, cap: str, agent: str, spent: float, limit: float, worst_case: float):
        self.cap, self.agent, self.spent, self.limit, self.worst_case = cap, agent, spent, limit, worst_case
        super().__init__(f"{agent}: {CAPS[cap]} of ${limit:.2f} would be passed (${spent:.4f} spent or held; this call "
                         f"could cost up to ${worst_case:.4f})")


def total_cap(owner: dict) -> float:
    """The owner's cap on all model spend per simulated day (R12)."""
    for rule in owner["rules"]:
        if "total_per_sim_day_usd" in (rule.get("params") or {}):
            return float(rule["params"]["total_per_sim_day_usd"])
    raise ValueError(f"owner {owner['id']} has no rule with total_per_sim_day_usd (R12)")


@dataclass
class Hold:
    id: int
    day: str
    agent: str
    run_id: str
    usd: float


class Spend:
    def __init__(self, store, clock, owner: dict):
        self.store, self.clock = store, clock
        self.utc_offset = owner["availability"]["utc_offset"]
        self.total_day_usd = total_cap(owner)
        self._holds: dict[int, Hold] = {}
        self._ids = itertools.count(1)

    def day(self) -> str:
        return local(self.clock.now(), self.utc_offset).date().isoformat()

    def spent(self, *, day: str | None = None, agent: str | None = None, run_id: str | None = None) -> float:
        where, args = ["day = ?"], [day or self.day()]
        if agent:
            where.append("agent = ?"); args.append(agent)
        if run_id:
            where.append("run_id = ?"); args.append(run_id)
        row = self.store.one(f"SELECT COALESCE(SUM(cost_usd), 0) AS usd FROM spend WHERE {' AND '.join(where)}", *args)
        return float(row["usd"])

    def held(self, *, day: str, agent: str | None = None, run_id: str | None = None) -> float:
        return sum(h.usd for h in self._holds.values()
                   if h.day == day and (agent is None or h.agent == agent) and (run_id is None or h.run_id == run_id))

    def start(self, agent: dict, run_id: str) -> AgentRun:
        """The meter for one run of an agent record: its route and caps come from the record's `model`."""
        m = agent["model"]
        return AgentRun(self, agent=agent["id"], agent_version=agent.get("version"), run_id=run_id, route=m["route"],
                        cap_day_usd=float(m["cost_cap_day_usd"]), cap_run_usd=m.get("cost_cap_run_usd"),
                        max_tokens=m.get("max_tokens_step"))

    def report(self) -> list[dict]:
        """Spend per simulated day and agent, for RESULTS.md and the owner's report."""
        return self.store.all("SELECT day, agent, COUNT(*) AS calls, SUM(tokens_in) AS tokens_in, "
                              "SUM(tokens_out) AS tokens_out, ROUND(SUM(cost_usd), 6) AS cost_usd, "
                              "ROUND(SUM(seconds), 1) AS seconds FROM spend GROUP BY day, agent ORDER BY day, agent")

    # --- the kill switch ----------------------------------------------------------------------------------------

    def killed(self) -> str | None:
        """Why every call is stopped, or None."""
        if (work_dir() / "KILL").exists():
            return f"the kill switch file {work_dir() / 'KILL'} exists"
        k = self.store.kv_get("kill")
        return f"stopped by {k['by']} at {k['at']}: {k['why']}" if k else None

    def kill(self, *, by: str, why: str) -> None:
        self.store.kv_set("kill", {"by": by, "why": why, "at": self.clock.iso()})

    def resume(self) -> None:
        self.store.kv_set("kill", None)


@dataclass
class AgentRun:
    """One run of one agent: the meter `Models.chat` reserves against and records into."""
    spend: Spend
    agent: str
    agent_version: int | None
    run_id: str
    route: str
    cap_day_usd: float
    cap_run_usd: float | None = None
    max_tokens: int | None = None
    model: str = ""
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    calls: int = 0
    models: list[str] = field(default_factory=list)

    def reserve(self, worst_case_usd: float) -> Hold:
        s, day = self.spend, self.spend.day()
        checks = [("agent_day", s.spent(day=day, agent=self.agent) + s.held(day=day, agent=self.agent), self.cap_day_usd),
                  ("total_day", s.spent(day=day) + s.held(day=day), s.total_day_usd)]
        if self.cap_run_usd is not None:
            checks.append(("run", self.cost_usd + s.held(day=day, run_id=self.run_id), float(self.cap_run_usd)))
        for cap, used, limit in checks:
            if used + worst_case_usd > limit + 1e-12:
                raise CapReached(cap, self.agent, used, limit, worst_case_usd)
        hold = Hold(next(s._ids), day, self.agent, self.run_id, worst_case_usd)
        s._holds[hold.id] = hold
        return hold

    def release(self, hold: Hold) -> None:
        self.spend._holds.pop(hold.id, None)

    def add(self, tokens_in: int, tokens_out: int, cost: float, *, model: str = "", seconds: float = 0.0) -> None:
        s = self.spend
        row = {"day": s.day(), "agent": self.agent, "agent_version": self.agent_version, "run_id": self.run_id,
               "route": self.route, "model": model or "?", "tokens_in": tokens_in, "tokens_out": tokens_out,
               "cost_usd": cost, "seconds": seconds, "t_virtual": s.clock.iso(), "created": round(time.time(), 3)}
        with s.store.tx():
            s.store.execute(f"INSERT INTO spend ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values())
            s.store.mirror("spend", row)
        self.cost_usd += cost
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        self.calls += 1
        if model and model not in self.models:
            self.models.append(model)
        self.model = self.model or model
