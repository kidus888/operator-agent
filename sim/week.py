"""The sales week: four weeks of virtual time on the simulated market, with the owner played from a script.

    uv run python sim/week.py --model stub --seed 7                  # offline: the scripted agents, the fixed market
    uv run python sim/week.py --model real --seed 7 --out var/week/real-7
    uv run python sim/week.py --model stub --until-day 10 ...; then the same line without it: carries on from the files

Each pass, at the virtual time it is:
1. a restart due (sim/faults.yaml) drops every object and builds the system again from the run folder's files;
2. the faults due are injected into the sandbox world;
3. the people whose day came join the pipeline from the directory (`arrives` in market/companies/), and one who writes
   first does so;
4. the market's people say what fell due by time, and their planned replies are delivered;
5. the owner answers what is due (market/owner_script.yaml) and makes the changes whose time came;
6. the system runs until quiet: the inbox, the heartbeat, every agent the events start, the outbox;
7. the market reads what we sent and plans each person's answer;
8. at each week's end, memory as it stands goes to `memory/week-<n>/`.
Then the clock jumps to the earliest time anything is due (the scheduler's, the market's, the owner's, the next day's
arrivals or faults, the next week's end), as plan A7 has it: the week runs as fast as the models answer.

Every step is in `traces/steps.jsonl`; the runner's own (arrivals, faults, restarts, the market's deliveries, the
owner's decisions) are there too, as agent `week`. At the end, `results.json` and a table of every person's end state.
All state is in the run folder (`--out`), so a run stopped part-way (or killed) carries on when started again.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import secrets
import shutil
import socket
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]

from market.load import install, load as load_market    # noqa: E402
from market.owner import OwnerScript, load_script       # noqa: E402
from market.simulator import Simulator                  # noqa: E402
from opagent import llm, registry                       # noqa: E402
from opagent.clock import _hm, iso, local, offset, parse  # noqa: E402
from opagent.system import START, System, real_models   # noqa: E402
from sim.measure import measure, render                 # noqa: E402

FILES = ("state.db", "world.db", "market.db", "owner.db", "results.json", "results.txt")
DIRS = ("traces", "memory")


def stub_models() -> llm.Models:
    """Every route answers from tests/scripted_agents.py, in process (as tests/restart_drive.py does)."""
    sys.path.insert(0, str(ROOT / "tests"))
    import scripted_agents

    async def fake(m, system, user, max_tokens, temperature):
        out = scripted_agents.answer(system, user)
        text = out if isinstance(out, str) else json.dumps(out)
        return text, {"prompt_tokens": (len(system) + len(user)) // 4, "completion_tokens": len(text) // 4}, "stop"
    os.environ.setdefault("STUB_MODEL_KEY", "stub")
    llm.stream_chat = fake
    cfg = {"providers": {"stub": {"base_url": "http://unused", "key_env": "STUB_MODEL_KEY"}},
           "models": {"stub": {"provider": "stub", "id": "scripted", "in": 0.0, "out": 0.0}},
           "routes": {r: {"model": "stub"} for r in ("small", "large", "large_fast")}}
    models = llm.Models(cfg, killed=lambda: False)
    models.quiet = True
    return models


class _CurrentClock:
    """The clock of whichever system the runner holds now (it is rebuilt at each restart)."""

    def __init__(self, week):
        self.week = week

    def __getattr__(self, name):
        return getattr(self.week.s.clock, name)


class Week:
    def __init__(self, out: Path, *, model: str = "stub", seed: int = 7, days: int = 28, mode: str = "team",
                 market_dir: Path = ROOT / "market" / "companies", faults: Path | None = ROOT / "sim" / "faults.yaml",
                 script: Path = ROOT / "market" / "owner_script.yaml", start: str = START, front_door: bool = True,
                 log=print, parallel: int | None = None, min_companies: int | None = None):
        """`min_companies`: the fewest companies the market may hold (the brief's 30 by default; an eval's small market,
        evals/run.py, holds a few)."""
        self.out, self.model, self.seed, self.days, self.mode, self.log = Path(out), model, seed, days, mode, log
        # companies whose events run at once: the scripted agents answer at once, and one at a time keeps their week
        # the same on every run; a real model takes 3-100 s a call, so its week runs companies side by side
        self.parallel = parallel or (1 if model == "stub" else 4)
        self.start = parse(start)
        self.end = self.start + timedelta(days=days)
        self.market = load_market(market_dir) if min_companies is None else load_market(market_dir, min_companies=min_companies)
        self.script = load_script(script)
        self.faults = yaml.safe_load(Path(faults).read_text()) if faults else {"faults": [], "restarts": []}
        self.secret = "whsec_" + base64.b64encode(secrets.token_bytes(24)).decode()
        self.front_door = self._serve_front_door() if front_door else None
        self.build()

    # --- the system, built from the files ----------------------------------------------------------------------------

    def build(self) -> None:
        models = stub_models() if self.model == "stub" else None
        self.s = System(self.out, models, mode=self.mode, start=iso(self.start), run_id=f"week-{self.seed}",
                        factory_url=self.front_door and self.front_door + "/mcp", factory_secret=self.secret,
                        parallel=self.parallel)
        self.tracer = self.s.executor.tracer("week")
        market_models = None if self.model == "stub" else self.s.models
        self.sim = Simulator(self.market, self.out / "market.db", self.s.clock, models=market_models, seed=self.seed,
                             start=iso(self.start))
        self.owner = OwnerScript(self.script, self.out / "owner.db", self.s.clock, start=iso(self.start), seed=self.seed)
        if not self.s.store.kv_get("week.installed"):
            install(self.s.world, self.market)
            self.s.store.kv_set("week.installed", {"companies": len(self.market.companies), "seed": self.seed,
                                                   "model": self.model, "mode": self.mode})

    def _serve_front_door(self) -> str:
        """The stand-in front door (opagent/services/factory.py) for pilot orders, on a local port, on the world's
        file and the current clock; T12 puts the Week 2 front door in its place."""
        import uvicorn

        from opagent.services.factory import standin_app

        class _World:
            pass
        w = _World()
        w.db = type("P", (), {"path": self.out / "world.db"})()
        w.clock = _CurrentClock(self)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(standin_app(w, self.secret), host="127.0.0.1", port=port,
                                               log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        for _ in range(200):
            if server.started:
                return f"http://127.0.0.1:{port}"
            time.sleep(0.05)
        raise RuntimeError("the stand-in front door did not start")

    # --- when things happen ----------------------------------------------------------------------------------------

    def _local_time(self, day: int, at: str) -> datetime:
        tz = registry.current(self.s.store, "owner", self.s.owner_id)["availability"]["utc_offset"]
        d = local(self.start, tz).date() + timedelta(days=day - 1)
        return datetime.combine(d, _hm(at), offset(tz))

    def _day_start(self, day: int) -> datetime:
        return self.start + timedelta(days=day - 1)

    def _done(self, key: str) -> bool:
        return bool(self.s.store.kv_get(f"week.done.{key}"))

    def _mark(self, key: str) -> None:
        self.s.store.kv_set(f"week.done.{key}", self.s.clock.iso())

    def _note(self, what: str, outcome: str, reason: str, **extra) -> None:
        self.tracer.step(trigger="week", agent=f"week:{what}", outcome=outcome, reason=reason, **extra)

    def _schedule(self) -> list[tuple[datetime, str, dict]]:
        """Everything the runner itself does at a time: restarts, faults, arrivals, week ends."""
        items = [(self._local_time(d, "09:30"), f"restart:{d}", {}) for d in self.faults.get("restarts", [])]
        items += [(self._local_time(f["day"], f["at"]), f"fault:{i}", f) for i, f in enumerate(self.faults["faults"])]
        for d in range(1, self.days + 1):
            if self.sim.arrivals(d):
                items.append((self._day_start(d), f"arrive:{d}", {"day": d}))
        items += [(self.start + timedelta(days=7 * n), f"snapshot:{n}", {"week": n}) for n in range(1, self.days // 7 + 1)]
        return sorted(items, key=lambda x: (x[0], x[1]))

    # --- one pass ------------------------------------------------------------------------------------------------------

    async def _due_items(self) -> bool:
        did = False
        for at, key, item in self._schedule():
            if at > self.s.clock.now() or self._done(key):
                continue
            self._mark(key)
            did = True
            kind = key.split(":")[0]
            if kind == "restart":
                self._note("restart", "restarted", f"day {key.split(':')[1]}: every object dropped and built again "
                                                   "from the files")
                await self.close()
                self.build()
            elif kind == "fault":
                self._fault(item)
            elif kind == "arrive":
                await self._arrive(item["day"])
            elif kind == "snapshot":
                d = self.out / "memory" / f"week-{item['week']}"
                if d.exists():
                    shutil.rmtree(d)
                files = self.s.memory.export(d)
                self._note("snapshot", "exported", f"memory at the end of week {item['week']}: {len(files)} files")
        return did

    def _fault(self, f: dict) -> None:
        if f["mode"] == "resend":
            last = self.sim.db.one("SELECT * FROM outgoing WHERE state='delivered' ORDER BY delivered_at DESC, id DESC "
                                   "LIMIT 1")
            if last:
                p = self.market.people[last["person"]]
                self.s.world.receive(p["address"], last["subject"], last["body"], thread=last["thread"],
                                     event_id=last["event_id"] + "-again")
        else:
            self.s.world.fault(f["service"], f["mode"], minutes=f.get("minutes"), count=f.get("count", 1))
        self._note("fault", "injected", f"{f['service']} {f['mode']}: {f.get('why', '')}")

    async def _arrive(self, day: int) -> None:
        for pid in self.sim.arrivals(day):
            p = self.market.people[pid]
            if not p.get("listed", True) or self.s.people.get(pid):
                continue
            try:
                await self.s.dispatch.add_prospect(self.s.ports, pid)
                self._note("arrival", "added", f"{pid} ({p['company']}) joins the pipeline from the directory",
                           subject=pid)
            except ValueError as e:
                self._note("arrival", "skipped", str(e), subject=pid)
            planned = self.sim.arrive(pid)
            if planned:
                self._note("market", "planned", f"{pid} writes first", subject=pid)

    async def step(self) -> None:
        await self._due_items()
        await self.sim.tick(self.s.world)
        for eid in self.sim.deliver(self.s.world):
            self._note("market", "delivered", f"a message from the market arrives: {eid}", event_id=eid)
        for d in self.owner.play(self.s.world, self.s.store):
            what = d.get("change") or d.get("answered") or f"{d.get('decision')} by {d.get('by')} ({d.get('rule')})"
            self._note("owner", "change" if "change" in d else "answer" if "answered" in d else "decision", str(what),
                       key=d.get("key"))
        await self.s.dispatch.until_quiet(self.s.ports, max_steps=25)
        for planned in await self.sim.observe(self.s.world):
            self._note("market", "planned", f"{planned['person']} answers ({planned['why']}) at {planned['due_at']}",
                       subject=planned["person"])

    async def close(self) -> None:
        """Close the connections the system holds (the pilot channel's MCP session)."""
        for ch in self.s.ports.delivery.values():
            if hasattr(ch, "close"):
                try:
                    await ch.close()
                except Exception as e:                            # closing is best effort; say so
                    self.log(f"closing {type(ch).__name__}: {type(e).__name__}: {str(e)[:120]}")

    def next_time(self) -> datetime:
        now = self.s.clock.now()
        times = [self.end]
        for t in (self.s.dispatch.next_due(), self.sim.next_due(self.s.world)):
            if t:
                times.append(parse(t))
        if t := self.owner.next_due(self.s.world, self.s.store):
            times.append(t)
        times += [at for at, key, _ in self._schedule() if not self._done(key)]
        later = [t for t in times if t > now]
        return min(later) if later else now + timedelta(minutes=5)

    async def run(self, *, until_day: int | None = None, max_passes: int = 50000) -> dict | None:
        stop = self.start + timedelta(days=until_day - 1) if until_day else self.end
        passes, t0 = 0, time.monotonic()
        while passes < max_passes:
            passes += 1
            await self.step()
            now = self.s.clock.now()
            if now >= min(stop, self.end):
                break
            nxt = min(self.next_time(), stop, self.end)
            if passes % 50 == 0:
                self.log(f"  day {self.sim.day():2} {local(now, '+03:00'):%a %H:%M}  pass {passes}  "
                         f"{time.monotonic() - t0:6.0f} s")
            self.s.clock.advance_to(nxt)
        if self.s.clock.now() < self.end:
            self.log(f"stopped at {self.s.clock.iso()} (day {self.sim.day()}); run again to carry on")
            await self.close()
            return None
        await self._due_items()                                     # the last week's snapshot
        await self.close()
        result = measure(self.s, self.market, self.sim, trace_path=self.s.trace_dir / "steps.jsonl",
                         day=self.days if self.days < 28 else None)
        result["run"] = {"model": self.model, "seed": self.seed, "mode": self.mode, "days": self.days, "parallel": self.parallel,
                         "passes": passes, "seconds": round(time.monotonic() - t0, 1),
                         "market_model_calls": getattr(self.sim.run, "calls", None)}
        (self.out / "results.json").write_text(json.dumps(result, indent=1, default=str))
        (self.out / "results.txt").write_text(render(result) + "\n")
        return result


def fresh(out: Path) -> None:
    """Remove only what a run writes in its folder."""
    for name in FILES:
        for p in out.glob(name + "*"):
            p.unlink()
    for name in DIRS:
        if (out / name).is_dir():
            shutil.rmtree(out / name)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", choices=("stub", "real"), default="stub")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--mode", choices=("team", "solo"), default="team")
    ap.add_argument("--days", type=int, default=28)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--until-day", type=int, help="stop when this day begins (run again to carry on)")
    ap.add_argument("--fresh", action="store_true", help="start over: remove what an earlier run left in --out")
    ap.add_argument("--no-faults", action="store_true")
    ap.add_argument("--parallel", type=int, help="companies whose events run at once (default: 1 stub, 4 real)")
    a = ap.parse_args()
    out = a.out or ROOT / "var" / "week" / f"{a.mode}-{a.model}-seed{a.seed}"
    if a.fresh:
        fresh(out)
    w = Week(out, model=a.model, seed=a.seed, days=a.days, mode=a.mode, faults=None if a.no_faults else
             ROOT / "sim" / "faults.yaml", parallel=a.parallel)
    print(f"sales week: {a.mode}, {a.model} models, seed {a.seed}, {a.days} days, {w.parallel} at once, in {out}")
    result = asyncio.run(w.run(until_day=a.until_day))
    if result:
        print(render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
