"""Factory contract v1: the delivery channel for the delivery harness (`delivery_channel.kind: factory_contract_v1`).

- `FactoryChannel` is the client. It calls a Factory v1 front door (Week 2's harness/frontdoor.py, or the stand-in
  below) over MCP, and signs every request the Standard Webhooks way, which Week 2's `Signed` requires. Arguments are
  checked against `SUBMIT_ORDER`, the input schema copied from Week 2's front door (delivery-harness@e1e8859,
  harness/frontdoor.py, TOOLS), before they are sent. The order id is the idempotency key, so placing the same order
  twice is one order.
- `standin_app` is a **stand-in front door** for the local sales week. It speaks the same contract and accepts, tracks
  and reports orders on the virtual clock through Week 2's states (queued, discovering, building, testing, deploying,
  live), but **builds nothing**. Every status says so, and so do CLAIMS.md and RESULTS.md: a local pilot proves the
  hand-off, not a build. Week 2's own front door builds for real (one to two hours a product).
"""
from __future__ import annotations

import json
import secrets
import time
from datetime import timedelta

import httpx2
from jsonschema import Draft202012Validator

from ..clock import iso, parse
from ..mcpx import Remote, Tool, ToolError, http_app, make_server, obj
from ..webhooks import Signed, webhook_keys, webhook_signature
from .ports import NotAllowed, ServiceDown

S = {"type": "string"}
# Copied from Week 2's front door (delivery-harness@e1e8859, harness/frontdoor.py): the contract the client must meet.
SUBMIT_ORDER = obj({"order_id": S, "run_id": S, "kind": {"type": "string", "enum": ["new_product", "change"]},
                    "product_id": S, "client_name": S, "request_text": S,
                    "world": obj({"mcp_url": S, "factory_token": S, "app_token": S, "webhook_secret": S,
                                  "inbound_url": S, "inbound_secret": S, "expires_at": S}),
                    "virtual_now": S, "model_gateway": {"type": "object"}}, ["order_id"])
ORDER_STATUS = obj({"order_id": S}, ["order_id"])
STAGES = [(0.0, "queued"), (0.1, "discovering"), (0.3, "building"), (0.7, "testing"), (0.9, "deploying"), (1.0, "live")]
STANDIN_NOTE = "stand-in front door: the order was accepted and tracked; nothing was built"


class SignedAuth(httpx2.Auth):
    """Signs each request: a new webhook-id, the time, and v1,HMAC-SHA256("id.timestamp.body") with the shared secret."""
    requires_request_body = True

    def __init__(self, secret: str):
        self.key = webhook_keys(secret)[0]
        self.last_status = 0          # the last signed request's HTTP status: the MCP client hides a 401 in a generic error

    def auth_flow(self, request):
        wid, ts = f"msg_{secrets.token_hex(12)}", str(int(time.time()))
        request.headers["webhook-id"] = wid
        request.headers["webhook-timestamp"] = ts
        request.headers["webhook-signature"] = "v1," + webhook_signature(self.key, wid, ts, request.content)
        response = yield request
        self.last_status = response.status_code


class FactoryChannel:
    kind = "factory_contract_v1"

    def __init__(self, url: str, secret: str, *, run_id: str = "", world: dict | None = None, timeout: float = 60.0):
        """`url`: the front door's MCP URL (…/mcp). `world`: the client's world, when the run gives one."""
        self.auth = SignedAuth(secret) if secret else None
        self.remote = Remote(url, timeout=timeout, auth=self.auth)
        self.run_id, self.world = run_id, world

    def arguments(self, key: str, order: dict) -> dict:
        """The submit_order arguments for an order, checked against the contract."""
        args = {"order_id": key, "run_id": self.run_id, "kind": order.get("kind", "new_product"),
                "product_id": order.get("product_id"), "client_name": order.get("client_name"),
                "request_text": order.get("request_text"), "world": order.get("world", self.world),
                "virtual_now": order.get("virtual_now")}
        args = {k: v for k, v in args.items() if v not in (None, "")}
        errors = sorted(e.message for e in Draft202012Validator(SUBMIT_ORDER).iter_errors(args))
        if errors:
            raise NotAllowed(f"submit_order arguments break Factory contract v1: {'; '.join(errors)}")
        return args

    async def _call(self, tool: str, args: dict):
        try:
            return await self.remote.call(tool, args)
        except ToolError:
            raise
        except Exception as e:                                   # the transport: refused, unreachable, or timed out
            text = f"{type(e).__name__}: {e}"
            if self.auth and self.auth.last_status == 401:
                raise NotAllowed("the front door refused the call's signature (HTTP 401): check the shared secret") from e
            raise ServiceDown(f"the front door did not answer ({text[:200]})") from e

    async def place(self, key: str, order: dict) -> dict:
        answer = await self._call("submit_order", self.arguments(key, order))
        if not answer.get("accepted"):
            raise NotAllowed(f"the front door refused order {key}: {answer.get('message', '')}")
        return {"order_id": key, "state": "queued", **answer}

    async def status(self, order_id: str) -> dict:
        try:
            out = await self._call("order_status", {"order_id": order_id})
        except ToolError as e:
            if "not_found" in str(e):
                return {"order_id": order_id, "state": "unknown", "note": "the front door has no such order"}
            raise
        return {"order_id": order_id, **out}

    async def close(self) -> None:
        await self.remote.close()


def standin_app(world, secret: str, *, lead_hours: float = 2.0):
    """The stand-in front door: Factory contract v1 on `world`'s database and clock, signed with `secret`. It opens its
    own connection to the world's file on first use, so it can run in a server thread of its own."""
    from ..store import Store
    from .local import WORLD
    clock, opened = world.clock, {}

    class _DB:
        def __getattr__(self, name):
            if "db" not in opened:
                opened["db"] = Store(world.db.path, migrations=WORLD)
            return getattr(opened["db"], name)
    db = _DB()

    async def describe(a: dict) -> dict:
        return {"contract_version": "1", "name": "stand-in front door", "version": "0.1.0", "note": STANDIN_NOTE}

    async def submit_order(a: dict) -> dict:
        errors = sorted(e.message for e in Draft202012Validator(SUBMIT_ORDER).iter_errors(a))
        if errors:
            raise ToolError("invalid: " + "; ".join(errors))
        seen = db.one("SELECT answer FROM factory_orders WHERE order_id=?", a["order_id"])
        if seen:                                                  # the same order id twice is one order
            return json.loads(seen["answer"])
        answer = {"accepted": True, "product_id": a.get("product_id") or f"standin-{a['order_id']}",
                  "message": f"order accepted ({a.get('kind', 'new_product')}); {STANDIN_NOTE}"}
        db.execute("INSERT INTO factory_orders (order_id, body, answer, submitted_at) VALUES (?, ?, ?, ?)",
                   a["order_id"], json.dumps(a), json.dumps(answer), clock.iso())
        return answer

    async def order_status(a: dict) -> dict:
        row = db.one("SELECT * FROM factory_orders WHERE order_id=?", a.get("order_id", ""))
        if not row:
            raise ToolError("not_found: unknown order_id")
        done = (clock.now() - parse(row["submitted_at"])) / timedelta(hours=lead_hours)
        stage = [name for at, name in STAGES if done >= at][-1]
        out = {"state": stage, "stage": "" if stage == "live" else stage, "note": STANDIN_NOTE}
        if stage == "live":
            out["release"] = "1.0.0"
            out["live_at"] = iso(parse(row["submitted_at"]) + timedelta(hours=lead_hours))
        return out

    tools = [Tool("describe", "Factory contract v1: who this front door is.", obj({}), describe),
             Tool("submit_order", "Place an order. Answers at once. The stand-in builds nothing.", SUBMIT_ORDER, submit_order),
             Tool("order_status", "Where an order stands.", ORDER_STATUS, order_status)]
    return Signed(http_app(make_server("standin-front-door", "0.1.0", tools)), secret)
