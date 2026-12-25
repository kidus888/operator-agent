"""The endpoint's tools as one table, whichever carrier brought the call (T13a; the operator contract's table, T13).

Sim Hours calls tools on our endpoint, over the relay (relay.py: we pull each call as an item) or over HTTPS (it posts
each call, signed). Either way a call is a message id (the relay's `message_id`, or an HTTPS call's `webhook-id`), a
tool, its arguments and a deadline, and `Contract.answer()` takes it the same way:

- It is written down first (`endpoint_calls`), keyed by the message id. The same message id again is never acted on
  twice: its stored answer is given again (Check contract's `duplicate_message`).
- A tool with `idempotent_on` (an argument): the same value again, under any message id, gets the first answer and
  changes nothing (`idempotent`).
- The handler runs within the deadline, and its answer is stored with the call before the carrier sends it. A crash
  between answering and sending sends the stored answer again: the work is never done twice.
- An answer is `{"output": {...}}` or `{"error": {"code", "message"}}`. A handler refuses with ToolError("code:
  message"); bad arguments (against the tool's input schema) are `invalid`.

The first table is contract-check@1.0.0, Sim Hours' self-test of the plumbing (`describe` for health, then `start`,
`echo`, `change`), from Week 2's front door (delivery-harness@e1e8859, harness/frontdoor.py: the same answers, kept in
the store here, not in memory). The handlers do not know which carrier brought the call."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import jsonschema

from .mcpx import ToolError

VERSION = "0.1.0"                     # pyproject.toml's
NAME = "operator-agent"
S = {"type": "string"}


def obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": True}


@dataclass
class Call:
    """One call as the handler sees it: what it was, never how it came."""
    message_id: str
    tool: str
    args: dict
    run_id: str | None = None
    deadline_ms: int | None = None


@dataclass
class Handler:
    name: str
    description: str
    input_schema: dict
    fn: Callable[[Call, "Contract"], Awaitable[dict]]
    idempotent_on: str | None = None   # an argument: the same value again gets the first answer
    key: Callable[[Call], str | None] | None = None   # or a key made from the call (the operator's event ids)
    output_schema: dict | None = None  # what we promise to answer (checked in tests/test_contract.py)


@dataclass
class Contract:
    id: str
    version: str
    handlers: list[Handler]
    store: Any
    health_tool: str = "describe"
    margin_s: float = 1.5              # a handler's answer is due this long before the call's deadline
    background: set = field(default_factory=set)     # work a handler started after answering (asyncio tasks)
    on_start: Callable[[], Awaitable[None]] | None = None   # when the carrier starts (sessions carry on)
    on_stop: Callable[[], Awaitable[None]] | None = None    # when it stops (sessions put down)
    _inflight: dict[str, asyncio.Future] = field(default_factory=dict)

    def handler(self, tool: str) -> Handler | None:
        return next((h for h in self.handlers if h.name == tool), None)

    # --- taking a call -----------------------------------------------------------------------------------------------

    def receive(self, message_id: str, tool: str | None, args: dict | None, *, kind: str = "call",
                run_id: str | None = None, deadline_ms: int | None = None) -> dict:
        """Write the call down (the first time), before anything is done or acknowledged. Returns its row."""
        with self.store.tx():
            cur = self.store.execute(
                "INSERT OR IGNORE INTO endpoint_calls (message_id, contract, run_id, kind, tool, args, state, "
                "deadline_ms, received_at) VALUES (?, ?, ?, ?, ?, ?, 'received', ?, ?)", message_id,
                f"{self.id}@{self.version}", run_id, kind, tool, json.dumps(args or {}, sort_keys=True), deadline_ms,
                time.time())
            if cur.rowcount == 0:
                self.store.execute("UPDATE endpoint_calls SET deliveries=deliveries+1 WHERE message_id=?", message_id)
        return self.store.one("SELECT * FROM endpoint_calls WHERE message_id=?", message_id)

    async def answer(self, message_id: str) -> dict:
        """The answer to a call already received: the stored one if there is one, else the handler's, stored."""
        row = self.store.one("SELECT * FROM endpoint_calls WHERE message_id=?", message_id)
        if row is None:
            raise KeyError(message_id)
        if row["answer"] is not None:
            return json.loads(row["answer"])
        running = self._inflight.get(message_id)
        if running is not None:                       # the same message again while its first is still running
            return await asyncio.shield(running)
        fut = asyncio.get_running_loop().create_future()
        self._inflight[message_id] = fut
        try:
            out = await self._work(row)
            fut.set_result(out)
            return out
        except BaseException as e:
            fut.set_exception(e)
            fut.exception()                           # retrieved: nobody else may be waiting on it
            raise
        finally:
            self._inflight.pop(message_id, None)

    def replied(self, message_id: str, status: str) -> None:
        self.store.execute("UPDATE endpoint_calls SET state='replied', reply_status=?, replied_at=? WHERE message_id=?",
                           status, time.time(), message_id)

    def unsent(self) -> list[dict]:
        """Calls received or answered but whose answer was not sent (a crash came between): to answer again."""
        return self.store.all("SELECT * FROM endpoint_calls WHERE state IN ('received', 'answered') ORDER BY received_at")

    # --- the work ----------------------------------------------------------------------------------------------------

    async def _work(self, row: dict) -> dict:
        args = json.loads(row["args"] or "{}")
        h = self.handler(row["tool"] or "")
        idem = None
        if h is None and row["kind"] == "webhook" and getattr(self, "on_webhook", None):
            await self.on_webhook(row["run_id"], args, row["message_id"])        # kept before its args are dropped
            out = {"output": TAKEN["webhook"]}
        elif h is None and row["kind"] in TAKEN:    # a webhook or a probe this contract has no handler for
            out = {"output": TAKEN[row["kind"]]}
        elif h is None:
            out = _error("unknown_tool", f"no tool {row['tool']!r} in {self.id}@{self.version}")
        else:
            try:
                jsonschema.validate(args, h.input_schema)
                call = Call(row["message_id"], h.name, args, row["run_id"], row["deadline_ms"])
                value = h.key(call) if h.key else args.get(h.idempotent_on) if h.idempotent_on else None
                if value is not None:
                    idem = f"{h.name}:{json.dumps(value, sort_keys=True)}"
                    first = self.store.one(
                        "SELECT answer FROM endpoint_calls WHERE contract=? AND idem_key=? AND answer IS NOT NULL "
                        "ORDER BY answered_at LIMIT 1", row["contract"], idem)
                    if first:
                        return self._store(row["message_id"], json.loads(first["answer"]), idem)
                out = {"output": await asyncio.wait_for(h.fn(call, self), self._time_left(row["deadline_ms"]))}
            except jsonschema.ValidationError as e:
                out = _error("invalid", e.message)
            except ToolError as e:
                code, _, message = str(e).partition(":")
                out = _error(code.strip() if message else "refused", message.strip() or str(e))
            except TimeoutError:
                out = _error("timeout", "the work did not finish before the call's deadline")
        return self._store(row["message_id"], out, idem)

    def _time_left(self, deadline_ms: int | None) -> float | None:
        if not deadline_ms:
            return None
        return max(0.1, deadline_ms / 1000 - time.time() - self.margin_s)

    def _store(self, message_id: str, out: dict, idem: str | None) -> dict:
        with self.store.tx():
            self.store.execute("UPDATE endpoint_calls SET answer=?, idem_key=COALESCE(?, idem_key), state='answered', "
                               "answered_at=?, args=NULL WHERE message_id=? AND answer IS NULL",
                               json.dumps(out, sort_keys=True), idem, time.time(), message_id)
        stored = self.store.one("SELECT answer FROM endpoint_calls WHERE message_id=?", message_id)
        return json.loads(stored["answer"])


# What a webhook or a probe gets when the contract has no handler for it: a webhook is taken (`{}`, the relay protocol's
# answer once the app has it); a probe of an HTTP path finds nothing here.
TAKEN = {"webhook": {}, "probe": {"status": 404, "body": {"error": "no such path"}}}


def _error(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message[:500]}}


# --- contract-check@1.0.0 ---------------------------------------------------------------------------------------------

async def _describe(call: Call, contract: Contract) -> dict:
    # Week 2's describe, with this system's name: the health check's fields come from this answer
    return {"contract_version": "1", "name": NAME, "version": VERSION, "repo_url": "", "harnesses": [],
            "models": [], "contract": f"{contract.id}@{contract.version}"}


async def _start(call: Call, contract: Contract) -> dict:
    return {"accepted": True, "run_id": call.args["run_id"]}


async def _echo(call: Call, contract: Contract) -> dict:
    return {"request_id": call.args["request_id"], "status": "handled", "payload": call.args.get("payload")}


async def _change(call: Call, contract: Contract) -> dict:
    return {"accepted": True, "request_id": call.args["request_id"], "change": call.args.get("change")}


def contract_check(store) -> Contract:
    return Contract("contract-check", "1.0.0", [
        Handler("describe", "contract-check@1.0.0: who this endpoint is (the health check).", obj({}), _describe,
                output_schema=obj({"contract_version": S, "name": S, "version": S},
                                  ["contract_version", "name", "version"])),
        Handler("start", "contract-check@1.0.0: start a check run.",
                obj({"run_id": S, "world": {"type": "object"}}, ["run_id"]), _start, idempotent_on="run_id",
                output_schema=obj({"accepted": {"type": "boolean"}, "run_id": S}, ["accepted", "run_id"])),
        Handler("echo", "contract-check@1.0.0: answer a request with its own payload; the same request_id twice "
                        "gets the first answer.",
                obj({"payload": {"type": "object"}, "request_id": S}, ["request_id"]), _echo, idempotent_on="request_id",
                output_schema=obj({"request_id": S, "status": S}, ["request_id", "status"])),
        Handler("change", "contract-check@1.0.0: accept a change request; the same request_id twice gets the first "
                          "answer.",
                obj({"change": S, "request_id": S}, ["request_id"]), _change, idempotent_on="request_id",
                output_schema=obj({"accepted": {"type": "boolean"}, "request_id": S}, ["accepted", "request_id"])),
    ], store)


def _operator(store) -> Contract:
    from .operator import operator_contract
    return operator_contract(store, ports="world")     # the relay's sessions act in their run's world (T13)


CONTRACTS = {"contract-check": contract_check, "operator": _operator}
