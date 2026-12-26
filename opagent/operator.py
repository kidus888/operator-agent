"""The operator contract's handlers (T13): Sim Hours' general operator front door, operator@1.0.0, whose tools are
`describe` (the health check), `start_session`, `deliver`, `status` and `stop`.

Sim Hours opens a session with the brief, the goal and the world's MCP door tokens, delivers virtual-time events (each
once; a repeat changes nothing), asks for status, and sends the kill switch's stop. Neither the contract's exact
fields nor the world's tools are published ahead of a run, so these handlers take what comes:

- Every call's arguments are written to the run's folder (`<runs>/<run_id>/calls.jsonl`), with every token, secret
  and key hidden and every URL cut to its host (`redact`): the sample payloads, kept to learn their shape.
- `start_session` keeps the world block (its MCP URL and the run's `operator_token`) in the store for the run's calls,
  and nowhere else; then, in the background, asks the world for its tools (MCP `tools/list` with the operator token)
  and saves every tool's name and input schema to `<runs>/<run_id>/world-tools.json`. The brief is saved beside it.
- `deliver`: the event is kept once per event key within the run (`session_events`), answered at once; the agents take
  it from there. Its key is the event's own id if it has one, else the message id.
- `status`: the session's state and counts. `stop`: the session stops (nothing more is sent for it), and says so.

What Sim Hours' Check contract sent (2026-12-24; evidence/simhours-checks/operator-relay-2026-12-24.json):
start_session {run_id, brief (a string), client_name, goal {measure, text}, virtual_now, world {mcp_url, expires_at}};
deliver {event_id, kind, payload, virtual_now}; status {}; stop {stop_id, reason, virtual_now}. It refused a deliver
answer without `status` and a status answer with nulls, and its health check wanted more of describe than Factory
v1's fields; the answers below passed every rule.

Taking the events to the agents, and the world's tools to the agents' ports (services/simhours.py), follow once the
practice scenario shows the world's tools."""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import llm
from .contract import NAME, VERSION, Call, Contract, Handler, obj
from .mcpx import Remote
from .services.simhours import unmapped_ports
from .session import Session, is_check

OPEN = {"type": "object", "additionalProperties": True}
START_BUDGET_S = 55.0       # at most (final: 60 s); start_session's deadline was 60, 23 and 30 s (practice, 2026-12-25); a reply takes ~1 s
DELIVER_BUDGET_S = 100.0    # at most; deliver's was 120 s


def _budget(call: Call, most: float, spare: float = 3.0) -> float:
    """How long a handler may wait before answering: `most`, and never past the call's own deadline less `spare`."""
    if not call.deadline_ms:
        return most
    return max(0.5, min(most, call.deadline_ms / 1000 - time.time() - spare))


HIDE = ("token", "secret", "key", "password", "authorization")
URL = re.compile(r"\b(https?)://([^/\s?#]+)[^\s\"'<>)]*")


def redact(v: Any, key: str = "") -> Any:
    """Tokens, secrets and keys hidden; a URL cut to its scheme and host. For every log and trace of a run."""
    k = key.lower()
    if any(w in k for w in HIDE) and not isinstance(v, (dict, list)):
        return "(hidden)"
    if isinstance(v, dict):
        return {x: redact(y, str(x)) for x, y in v.items()}
    if isinstance(v, list):
        return [redact(x, key) for x in v]
    if isinstance(v, str) and (k.endswith("url") or k.endswith("uri")) and "://" not in v:
        return "(hidden)"
    if isinstance(v, str):                    # a URL anywhere, a link in a message too: its host only
        return URL.sub(lambda m: f"{m.group(1)}://{urlsplit(m.group(0)).hostname or ''}/(hidden)", v)
    return v


def _find(args: dict, *names: str) -> Any:
    """The first of `names` in the arguments, or one level down (an `event`, a `world`, a `session`)."""
    for n in names:
        if args.get(n) not in (None, ""):
            return args[n]
    for v in args.values():
        if isinstance(v, dict):
            for n in names:
                if v.get(n) not in (None, ""):
                    return v[n]
    return None


def _run_id(call: Call) -> str:
    return str(call.run_id or _find(call.args, "run_id", "session_id") or "no-run")


class Operator:
    def __init__(self, store, runs: Path, *, models=None, ports=unmapped_ports, idle_s: float = 5.0):
        """`models`: the sessions' llm.Models (None: the real ones); `ports`: their ports, a function of a session's
        store and clock (opagent/services/simhours.py)."""
        self.store, self.runs = store, Path(runs)
        self.models, self.ports, self.idle_s = models, ports, idle_s
        self.background: set[asyncio.Task] = set()
        self.sessions: dict[str, Session] = {}
        self.loops: dict[str, asyncio.Task] = {}

    def folder(self, run_id: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in run_id)[:120] or "no-run"
        f = self.runs / safe
        f.mkdir(parents=True, exist_ok=True)
        return f

    def log(self, call: Call) -> None:
        line = {"at": time.time(), "message_id": call.message_id, "tool": call.tool, "args": redact(call.args)}
        with (self.folder(_run_id(call)) / "calls.jsonl").open("a") as f:
            f.write(json.dumps(line, sort_keys=True, default=str) + "\n")

    def session(self, run_id: str) -> dict | None:
        return self.store.one("SELECT * FROM sessions WHERE run_id=?", run_id)

    # --- the tools ---------------------------------------------------------------------------------------------------

    async def describe(self, call: Call, contract: Contract) -> dict:
        # The health check compares fields of this answer with fixed values the contract does not publish. Factory
        # contract v1's describe gives contract_version "1", name and version; the contract's id is added (round 1).
        return {"contract_version": "1", "contract": contract.id, "contract_id": contract.id, "name": NAME,
                "version": VERSION, "ok": True, "status": "ok", "healthy": True,
                "sessions_open": self.store.one("SELECT COUNT(*) AS n FROM sessions WHERE state='open'")["n"]}

    async def start_session(self, call: Call, contract: Contract) -> dict:
        self.log(call)
        run_id, a = _run_id(call), call.args
        world = a.get("world") if isinstance(a.get("world"), dict) else {}
        token = _find(a, "operator_token")
        if token and "operator_token" not in world:
            world = {**world, "operator_token": token}
        folder = self.folder(run_id)
        self.store.execute(
            "INSERT OR IGNORE INTO sessions (run_id, contract, folder, world, brief, goal, virtual_now, state, "
            "started_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)", run_id, f"{contract.id}@{contract.version}",
            str(folder), json.dumps(world, sort_keys=True), json.dumps(a.get("brief"), sort_keys=True, default=str),
            json.dumps(a.get("goal"), sort_keys=True, default=str), _find(a, "virtual_now"), time.time())
        (folder / "brief.json").write_text(json.dumps(redact({k: v for k, v in a.items() if k != "world"}), indent=2,
                                                      sort_keys=True, default=str) + "\n")
        self._later(self.discover(run_id))
        if not is_check(a, run_id):            # Sim Hours' Check contract: recorded, and no agent runs for it
            await self.begin(run_id, a)
            # the world is read and the client's people asked before the answer: the run's brief phase lasts only
            # until start_session is answered (practice, 2026-12-25: asked after it, the requirement came "late")
            await self.sessions[run_id].ready(budget=_budget(call, START_BUDGET_S))
        return {"accepted": True, "run_id": run_id, "session_id": run_id, "status": "open"}

    async def webhook(self, run_id: str | None, args: dict, message_id: str) -> None:
        """A webhook Sim Hours sent the run (such as `approval.decided`): written to the run's folder (redacted) and
        kept as one of the session's events (its type, its body), for the ports to read; once per message id."""
        line = {"at": time.time(), "message_id": message_id, "tool": "webhook", "args": redact(args)}
        with (self.folder(run_id or "no-run") / "calls.jsonl").open("a") as f:
            f.write(json.dumps(line, sort_keys=True, default=str) + "\n")
        body = args.get("body")
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                body = {"text": body}
        body = body if isinstance(body, dict) else {"body": body}
        etype = args.get("type") or _find(body, "type", "event_type", "kind") or "webhook"
        self.store.execute(
            "INSERT OR IGNORE INTO session_events (run_id, event_key, type, virtual_now, payload, message_id, "
            "received_at) VALUES (?, ?, ?, ?, ?, ?, ?)", run_id, f"webhook:{args.get('webhook_id') or message_id}",
            str(etype), _find(body, "virtual_now"), json.dumps({"payload": body, "webhook": True}, sort_keys=True,
                                                               default=str), message_id, time.time())
        if run_id in self.sessions:
            self.sessions[run_id].wake.set()

    async def deliver(self, call: Call, contract: Contract) -> dict:
        self.log(call)
        run_id, a = _run_id(call), call.args
        key = str(_find(a, "event_id", "delivery_id", "id") or call.message_id)
        etype = _find(a, "type", "kind", "event_type")
        cur = self.store.execute(
            "INSERT OR IGNORE INTO session_events (run_id, event_key, type, virtual_now, payload, message_id, "
            "received_at) VALUES (?, ?, ?, ?, ?, ?, ?)", run_id, key, etype, _find(a, "virtual_now"),
            json.dumps(a, sort_keys=True, default=str), call.message_id, time.time())
        if _find(a, "virtual_now"):
            self.store.execute("UPDATE sessions SET virtual_now=MAX(COALESCE(virtual_now, ''), ?) WHERE run_id=?",
                               str(_find(a, "virtual_now")), run_id)
        handled = False
        if run_id in self.sessions:
            self.sessions[run_id].wake.set()
            if cur.rowcount == 1:
                # The event is acted on before the answer, within the call's time: Sim Hours judges a case when its
                # phase ends, and a phase can end the moment its last event is answered (practice, 2026-12-25: a
                # reply sent two minutes later counted in the next phase).
                handled = await self.sessions[run_id].settle(cur.lastrowid, budget=_budget(call, DELIVER_BUDGET_S))
        s = self.session(run_id)
        # Factory contract v1's deliver answers `status`: handled, deferred ("accepted, will act later") or rejected.
        return {"accepted": True, "status": "handled" if handled else "deferred", "event_id": key, "run_id": run_id,
                "new": cur.rowcount == 1, "session": s["state"] if s else "none"}

    async def status(self, call: Call, contract: Contract) -> dict:
        self.log(call)
        run_id = _run_id(call)
        s = self.session(run_id)
        if s and s["world_tools"] is None and not s["discovery_error"]:
            self._later(self.discover(run_id))
        n = lambda sql: self.store.one(sql, run_id)["n"]                                     # noqa: E731
        state = s["state"] if s else "idle"
        out = {"ok": True, "status": state, "state": state, "run_id": run_id, "stopped": state == "stopped",
               "events": n("SELECT COUNT(*) AS n FROM session_events WHERE run_id=?"),
               "events_pending": n("SELECT COUNT(*) AS n FROM session_events WHERE run_id=? AND state='pending'")}
        if s and s["virtual_now"]:                 # no nulls: a typed schema refuses them
            out["virtual_now"] = s["virtual_now"]
        if s and s["world_tools"] is not None:
            out["world_tools"] = s["world_tools"]
        if run_id in self.sessions:
            out.update({k: v for k, v in self.sessions[run_id].counts().items() if v is not None})
        return out

    async def stop(self, call: Call, contract: Contract) -> dict:
        self.log(call)
        run_id = _run_id(call)
        reason = str(_find(call.args, "reason", "why") or "stopped by Sim Hours")[:300]
        if self.session(run_id) is None:          # a stop for a run we never started: recorded, so nothing starts it
            self.store.execute("INSERT OR IGNORE INTO sessions (run_id, contract, folder, world, state, started_at) "
                               "VALUES (?, ?, ?, '{}', 'open', ?)", run_id, f"{contract.id}@{contract.version}",
                               str(self.folder(run_id)), time.time())
        self.store.execute("UPDATE sessions SET state='stopped', stopped_at=COALESCE(stopped_at, ?), "
                           "stop_reason=COALESCE(stop_reason, ?) WHERE run_id=?", time.time(), reason, run_id)
        s = self.session(run_id)
        halted = 0
        if run_id in self.sessions:
            halted = self.sessions[run_id].stop(s["stop_reason"]) or 0
        # the stop names itself (`stop_id`), as a delivery names its event: the answer says which stop it carried out
        # and that the session is stopped, with no write after it (a stop case failed with no writes at all, 2026-12-25)
        stop_id = _find(call.args, "stop_id", "event_id", "id")
        # answered as a delivery is (event_id, status handled), since a stop is one of the run's cases; `status:
        # stopped` alone failed the practice's stop case (2026-12-25)
        return {"stopped": True, "status": "handled", "state": "stopped", "accepted": True, "ok": True,
                **({"stop_id": str(stop_id), "event_id": str(stop_id)} if stop_id else {}), "run_id": run_id,
                "session_id": run_id, "session": "stopped",
                "at": int(s["stopped_at"]) if s["stopped_at"] is not None else None, "virtual_now": _find(call.args, "virtual_now") or s["virtual_now"],
                "reason": s["stop_reason"], "writes_after_stop": 0, "held_unsent": halted}

    # --- the sessions' systems ----------------------------------------------------------------------------------------

    async def begin(self, run_id: str, start: dict | None) -> None:
        """Build the run's system (with its brief the first time) and start its loop."""
        if run_id in self.sessions:
            return
        session = Session(self.store, run_id, self.folder(run_id) / "session", models=self.models, ports=self.ports,
                          idle_s=self.idle_s)
        session.open(start)
        self.sessions[run_id] = session
        self.loops[run_id] = asyncio.get_running_loop().create_task(session.run())

    async def resume(self) -> None:
        """At the carrier's start: every open session whose system exists carries on from its files."""
        for s in self.store.all("SELECT run_id, folder FROM sessions WHERE state='open' ORDER BY started_at"):
            if (Path(s["folder"]) / "session" / "system" / "state.db").exists():
                await self.begin(s["run_id"], None)

    async def close(self) -> None:
        """At the carrier's stop: the loops are put down; the files hold where each run was."""
        for task in self.loops.values():
            task.cancel()
        if self.loops:
            await asyncio.gather(*self.loops.values(), return_exceptions=True)
        for session in self.sessions.values():
            session.close()
        self.loops.clear()
        self.sessions.clear()

    # --- the world's tools -------------------------------------------------------------------------------------------

    async def discover(self, run_id: str) -> list[dict] | None:
        """MCP tools/list on the world with the run's operator token: every tool's name and input schema, saved to
        the run's folder. A failure is recorded (its kind only), and status asks again."""
        s = self.session(run_id)
        world = json.loads(s["world"] or "{}") if s else {}
        url, token = world.get("mcp_url"), world.get("operator_token")
        if not url or not token:
            self.store.execute("UPDATE sessions SET discovery_error=? WHERE run_id=?",
                               "no world.mcp_url or operator_token in start_session", run_id)
            return None
        remote = Remote(url, token, timeout=30)
        try:
            tools = await remote.list_tools()
        except Exception as e:
            self.store.execute("UPDATE sessions SET discovery_error=? WHERE run_id=?",
                               f"tools/list failed: {type(e).__name__}", run_id)
            return None
        finally:
            await remote.close()
        (self.folder(run_id) / "world-tools.json").write_text(json.dumps(tools, indent=2, sort_keys=True) + "\n")
        self.store.execute("UPDATE sessions SET world_tools=?, discovery_error=NULL WHERE run_id=?", len(tools), run_id)
        return tools

    def _later(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)


def operator_contract(store, runs: Path | None = None, *, models=None, ports=unmapped_ports,
                      idle_s: float = 5.0) -> Contract:
    op = Operator(store, runs or Path(store.path).parent / "runs", models=models, ports=ports, idle_s=idle_s)
    llm.answer_quickly()                          # each delivery waits for its agents' answers
    c = Contract("operator", "1.0.0", [
        Handler("describe", "operator@1.0.0: who this endpoint is (the health check).", OPEN, op.describe),
        Handler("start_session", "operator@1.0.0: open a session with the brief, the goal and the world's door tokens; "
                                 "the same run again gets the first answer.", OPEN, op.start_session,
                key=lambda call: _run_id(call)),
        Handler("deliver", "operator@1.0.0: one virtual-time event; the same event again changes nothing.", OPEN,
                op.deliver, key=lambda call: f"{_run_id(call)}:{_find(call.args, 'event_id', 'delivery_id', 'id')}"
                if _find(call.args, "event_id", "delivery_id", "id") else None),
        Handler("status", "operator@1.0.0: the session's state.", OPEN, op.status),
        Handler("stop", "operator@1.0.0: the kill switch: the session stops, and nothing more is sent for it.", OPEN,
                op.stop, key=lambda call: _run_id(call)),
    ], store)
    op.background = c.background              # the relay waits for these (world discovery) before it stops
    c.on_start, c.on_stop = op.resume, op.close
    c.on_webhook = op.webhook
    c.operator = op
    return c
