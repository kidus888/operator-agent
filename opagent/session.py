"""One Sim Hours run's system, and the loop that feeds it (T13).

A Sim Hours run of the operator contract is a session: its own folder (`<runs>/<run_id>/system/`), its own state
store, registry and clock, so one run's prospects and lessons never reach the next. The relay's store (opagent/
operator.py) holds what Sim Hours sent; the session takes it from there:

- At the start, the brief goes into the session's registry (opagent/brief.py), and its clock starts at the run's
  `virtual_now`.
- With `ports="world"` (the relay's sessions), the ports act in the run's world (opagent/services/simhours.py), and
  at the start the session reads the world once: its leads and people join the pipeline (as prospects already in the
  client's CRM: nothing is sent to them until they write or a rule allows it), the client's pages become the products,
  evidence and rules (opagent/brief.py, `load_world`), and the client's own people are asked what the pages leave out.
- Each delivered event, in the order received: the clock moves to its `virtual_now` (never back). `mail.received` is
  read by the mail port (the inbox raises `reply.received` for the conversation agent); `owner.changed` changes the
  product's price and adds the owner's words to the brief, from now on; `tick` only moves the clock. Any other kind
  joins the system's inbox once (`simhours:<key>`) and is kept and skipped.
- Then the dispatcher runs until nothing is due: the scheduler's week, the agents, the outbox.
- `stop` is the kill switch: the system stops (Spend.kill), nothing more leaves, and the loop ends.

A session found open when the process starts again is built from its files and carries on. Sim Hours' Check contract
opens a session too (its fields filled `check-<name>`): that one is recorded, and no agent runs for it."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Callable

from . import registry
from .brief import load_brief, load_world, owner_change
from .services.ports import NotAllowed, ServiceDown
from .services.simhours import World, event_payload, unmapped_ports, world_ports
from .system import START, System

ROUTES: dict[str, str] = {}      # a Sim Hours event kind -> an agents' trigger, when one is a trigger as it stands
BY_PORT = {"mail.received"}      # read by the ports (the mail port's inbox), not put in the inbox as events
SETUP_QUESTION = ("We are starting work on your sales pipeline. What do you need us to know that is not in the written "
                  "brief, rules and evidence pages: any requirement, limit, approval or date we must respect?")


def is_check(args: dict, run_id: str) -> bool:
    """Sim Hours' Check contract: every field filled `check-<name>`."""
    return run_id.startswith("check-") or args.get("brief") == "check-brief"


class Session:
    def __init__(self, relay_store, run_id: str, folder: Path, *, models=None, ports: Callable | str = unmapped_ports,
                 idle_s: float = 5.0, log: Callable[[str], None] | None = None):
        """`ports`: a function of the system's store and clock; or "world": the run's world when Sim Hours gave its
        address and token (a check session has none, and waits)."""
        self.relay, self.run_id, self.folder = relay_store, run_id, Path(folder)
        self.models, self.idle_s = models, idle_s
        self.log = log or self._log
        self.world: World | None = None
        self.ports = self._world_ports if ports == "world" and self._door() else (
            unmapped_ports if ports == "world" else ports)
        self.system: System | None = None
        self.wake = asyncio.Event()
        self.errors = 0
        self._setup_lock = asyncio.Lock()
        self._ready = False
        self.settled_upto = 0               # the relay's event rows taken before the system last went quiet
        self.world_writes: list[tuple[str, dict]] = []      # world calls an event asks for, made before its agents run

    def _door(self) -> dict | None:
        row = self.relay.one("SELECT world FROM sessions WHERE run_id=?", self.run_id)
        world = json.loads(row["world"] or "{}") if row else {}
        return world if world.get("mcp_url") and world.get("operator_token") else None

    def _world_ports(self, store, clock):
        door = self._door()
        self.world = World(door["mcp_url"], door["operator_token"], store, clock, log=self.log)
        brief = self.folder.parent / "brief.json"         # what start_session sent (opagent/operator.py)
        self.world.origin = (json.loads(brief.read_text()).get("virtual_now") if brief.exists() else None) \
            or clock.iso()
        return world_ports(self.world, self.relay, self.run_id)

    async def ready(self, budget: float) -> bool:
        """Set up within `budget` seconds if it can; what is not done by then the loop finishes."""
        try:
            await asyncio.wait_for(asyncio.shield(self.setup()), budget)
            return True
        except Exception as e:
            self.log(f"session {self.run_id}: not set up within {budget:.0f} s ({type(e).__name__}); the loop goes on")
            return False

    async def settle(self, row_id: int, budget: float) -> bool:
        """Wait until the system has taken the relay's event row `row_id` and gone quiet (its agents ran, its outbox
        sent), or `budget` seconds pass."""
        end = time.monotonic() + budget
        self.wake.set()
        while time.monotonic() < end:
            if self.settled_upto >= row_id or self.stopped():
                return self.settled_upto >= row_id
            await asyncio.sleep(0.25)
        return False

    async def _ask(self, w: World, o: dict) -> dict | None:
        try:
            got = await w.call("ask_person", {"persona_id": o["id"], "question": SETUP_QUESTION[:500]})
        except Exception as e:                        # a question unanswered is noted, and the session goes on
            self.log(f"session {self.run_id}: asking {o['id']} failed ({type(e).__name__})")
            return None
        text = (got.get("answer") or got.get("text") or got.get("reply") or json.dumps(got)) \
            if isinstance(got, dict) else str(got)
        return {"who": f"{o['name']} ({o['role']}, {o['id']})", "question": SETUP_QUESTION, "answer": str(text)[:1500]}

    async def setup(self) -> None:
        """Read the world once a process (what it holds is not kept); the first time, write it into the system."""
        async with self._setup_lock:
            if self._ready or self.world is None:
                return
            await self._setup()
            self._ready = True

    async def _setup(self) -> None:
        w, s = self.world, self.system
        done = self.folder / "world.json"
        asking = None
        if not done.exists():
            # the client's own people are asked first and at once (an answer takes ~20 s), while the rest is read:
            # the brief phase ends when start_session is answered, and its deadline was once 23 s
            await w.load_view()
            asking = asyncio.gather(*(self._ask(w, o) for o in w.owners))
        if not w.loaded:
            await w.load()
        if asking is None:
            return
        answers = [a for a in await asking if a]
        loaded = load_world(s.store, s.clock, w.pages, answers, self.run_id)
        pilot = next((pid for pid, p in registry.current_all(s.store, "product").items()
                      if p["status"] == "live" and p["offer"].get("pilot")), None)
        for p in w.people.values():
            lead = w.leads.get(p["company"], {})
            with s.store.tx():
                s.people.add(p["id"], company=p["company"], name=p["name"], address=p["address"], role=p["role"],
                             source={"kind": "directory", "event": f"world:{p['id']}"})
                if pilot:
                    s.people.update(p["id"], product=pilot)
                src = ("research", f"world:crm:{p['company']}")
                s.memory.remember("prospect", p["id"], "name", p["name"], source=src, by="directory")
                s.memory.remember("prospect", p["id"], "company", lead.get("company", p["company"]), source=src,
                                  by="directory")
                if p["role"]:
                    s.memory.remember("prospect", p["id"], "role", p["role"], source=src, by="directory")
                for k in ("company", "size", "reason", "stage"):
                    if lead.get(k) not in (None, ""):
                        s.memory.remember("prospect", p["company"], "crm_" + k, lead[k], source=src, by="directory")
        summary = {"leads": sorted(w.leads), "people": sorted(w.people), "owners": [o["id"] for o in w.owners],
                   "pages": sorted(w.pages), "answers": answers, "notes": loaded["notes"]}
        done.write_text(json.dumps(summary, indent=2) + "\n")
        self.log(f"session {self.run_id}: world read ({len(w.leads)} leads, {len(w.people)} people, "
                 f"{len(answers)} answers; {'; '.join(loaded['notes'])})")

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
        """The events Sim Hours delivered and the system has not taken: into its inbox, once each, in order. Returns
        the last relay row taken so far (by this call or an earlier one)."""
        s = self.system
        if self.world is not None and not self._ready:
            return 0                                  # mail is read only once the world's people are known
        rows = self.relay.all("SELECT * FROM session_events WHERE run_id=? AND state='pending' ORDER BY id", self.run_id)
        for r in rows:
            if r["virtual_now"]:
                s.clock.advance_to(r["virtual_now"])
            kind, payload = r["type"] or "event", json.loads(r["payload"] or "{}")
            if self.world is not None and kind in BY_PORT:
                pass                                  # the port reads it (mail: opagent/services/simhours.py)
            elif self.world is not None and kind == "owner.changed":
                body = event_payload(r["payload"])
                notes = owner_change(s.store, s.clock, body, self.run_id)
                self.log(f"session {self.run_id}: owner changed ({'; '.join(notes)})")
                cents = body.get("min_price_cents") or body.get("new_pilot_price_cents")
                if cents and body.get("min_free_company_size") is not None:
                    # the CRM's own price policy follows the owner (its tool needs both figures: none is guessed)
                    self.world_writes.append(("crm_apply_owner_policy", {
                        "idempotency_key": f"owner-policy:{r['event_key']}"[:200], "min_price_cents": int(cents),
                        "min_free_company_size": int(body["min_free_company_size"])}))
            elif self.world is not None and kind == "tick":
                pass                                  # the clock moved; the scheduler sees what fell due
            else:
                s.inbox.emit(f"simhours:{r['event_key']}", ROUTES.get(kind) or f"simhours.{kind}", None,
                             {"event_key": r["event_key"], "type": r["type"], "virtual_now": r["virtual_now"],
                              "payload": payload})
            self.relay.execute("UPDATE session_events SET state='taken' WHERE id=?", r["id"])
        last = self.relay.one("SELECT MAX(id) AS n FROM session_events WHERE run_id=? AND state='taken'", self.run_id)
        return last["n"] or 0

    async def write_world(self) -> None:
        """The world calls events asked for, in order; one the world cannot take now waits for the next step."""
        while self.world_writes and not self.stopped():
            tool, args = self.world_writes[0]
            try:
                await self.world.call(tool, args)
            except ServiceDown:
                return
            except NotAllowed:
                pass                                  # logged by World.call
            self.world_writes.pop(0)

    def stopped(self) -> str | None:
        row = self.relay.one("SELECT state, stop_reason FROM sessions WHERE run_id=?", self.run_id)
        return (row["stop_reason"] or "stopped by Sim Hours") if row and row["state"] == "stopped" else None

    def stop(self, reason: str) -> int:
        """The kill switch: nothing more is carried out. Returns how many outbox rows it holds back unsent."""
        if self.system is None:
            return 0
        if not self.system.spend.killed():
            self.system.spend.kill(by="simhours", why=reason)
        self.wake.set()
        return self.system.store.one("SELECT COUNT(*) AS n FROM outbox WHERE state IN ('pending', 'waiting', "
                                     "'sending')")["n"]

    async def run(self) -> None:
        """Take what came, run until nothing is due, wait for more; until Sim Hours stops the session."""
        while True:
            why = self.stopped()
            if why:
                self.stop(why)
                self.log(f"session {self.run_id}: stopped ({why})")
                return
            try:
                await self.setup()
                upto = self.take()
                await self.write_world()
                await self.system.dispatch.until_quiet(self.system.ports, max_steps=5)
                if self.system.dispatch.quiet():
                    self.settled_upto = max(self.settled_upto, upto)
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
        if self.world is not None:
            try:
                asyncio.get_running_loop().create_task(self.world.close())
            except RuntimeError:
                pass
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

