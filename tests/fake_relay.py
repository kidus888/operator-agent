"""Sim Hours' relay MCP server as its protocol describes it (Factory contract v1 §9, and the relay transport in Sim
Hours' endpoint contracts reference), for tests: no Sim Hours check is spent on a build that fails here.

- `offer()` puts an item in the inbox with a deadline counted from now. Offered again under the same message_id, it
  keeps its row: an item already answered is not offered again.
- `endpoint_inbox_next` hands out the oldest item not yet handed out, or one polled but neither acknowledged nor
  answered `again_s` ago (Sim Hours: 30 s), with `delivery` counting up; after `wait_s` with none, `{"item": null}`.
- `endpoint_inbox_ack`: not handed out again. `endpoint_reply`: the first answer wins (`accepted`), then `duplicate`;
  after the deadline `expired`; a message id it never offered `unknown`.
- A request without the relay key is refused with 401, as Sim Hours refuses a bad key.
- `lose_acks`: acknowledgements are lost on the way, so a slow item is handed out again while it is being worked.
- `hang_replies`: the first reply for these message ids hangs, as a call on a stuck connection does."""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from datetime import datetime, timezone

from opagent.mcpx import Tool, ToolError, http_app, make_server, obj

S = {"type": "string"}


class FakeRelay:
    def __init__(self, key: str, *, again_s: float = 30.0):
        self.key, self.again_s = key, again_s
        self.items: dict[str, dict] = {}
        self.replies: list[dict] = []          # every reply received, with the status it got
        self.webhooks: list[dict] = []
        self.refused = 0                       # requests without the key
        self.lose_acks = False
        self.hang_replies: set[str] = set()    # message ids whose first reply hangs (`hang_s`) before it is taken
        self.hang_s = 6.0
        self.lock = threading.Lock()

    def offer(self, kind: str = "call", tool: str | None = None, args: dict | None = None, *, deadline_s: float = 10,
              message_id: str | None = None, run_id: str = "run-check-1", **extra) -> str:
        mid = message_id or "msg-" + uuid.uuid4().hex[:12]
        with self.lock:
            if mid in self.items:
                return mid
            deadline = time.time() + deadline_s
            item = {"message_id": mid, "run_id": run_id, "kind": kind, "deadline_ms": int(deadline * 1000),
                    "deadline": datetime.fromtimestamp(deadline, timezone.utc).isoformat(), "sent_at": time.time(),
                    "delivery": 0, **extra}
            if tool:
                item["tool"] = tool
            if args is not None:
                item["args"] = args
            self.items[mid] = {"item": item, "state": "pending", "acked": False, "polled_at": None, "answer": None}
        return mid

    def answer(self, mid: str) -> dict | None:
        return self.items[mid]["answer"]

    # --- the relay's tools --------------------------------------------------------------------------------------------

    def _next(self) -> dict | None:
        now = time.time()
        with self.lock:
            for row in self.items.values():
                if row["state"] != "pending":
                    continue
                if now * 1000 > row["item"]["deadline_ms"]:
                    row["state"] = "expired"
                    continue
                fresh = row["polled_at"] is None
                again = not row["acked"] and row["polled_at"] is not None and now - row["polled_at"] >= self.again_s
                if fresh or again:
                    row["polled_at"] = now
                    row["item"]["delivery"] += 1
                    return dict(row["item"])
        return None

    async def inbox_next(self, a: dict) -> dict:
        until = time.time() + min(float(a.get("wait_s", 20)), 25)
        while True:
            item = self._next()
            if item or time.time() >= until:
                return {"item": item}
            await asyncio.sleep(0.02)

    async def inbox_ack(self, a: dict) -> dict:
        with self.lock:
            row = self.items.get(a["message_id"])
            if row and not self.lose_acks:
                row["acked"] = True
        return {"status": "acked"}

    async def reply(self, a: dict) -> dict:
        if a["message_id"] in self.hang_replies:
            self.hang_replies.discard(a["message_id"])
            await asyncio.sleep(self.hang_s)
        with self.lock:
            row = self.items.get(a["message_id"])
            if row is None:
                status = "unknown"
            elif row["state"] == "answered":
                status = "duplicate"
            elif time.time() * 1000 > row["item"]["deadline_ms"] or row["state"] == "expired":
                row["state"], status = "expired", "expired"
            else:
                row["state"], status = "answered", "accepted"
                row["answer"] = {k: a[k] for k in ("output", "error") if k in a}
            self.replies.append({**a, "status": status, "at": time.time()})
        return {"status": status}

    async def webhook_send(self, a: dict) -> dict:
        with self.lock:
            dup = any(w["webhook_id"] == a["webhook_id"] for w in self.webhooks)
            if not dup:
                self.webhooks.append(a)
        return {"status": "duplicate" if dup else "received"}

    def app(self):
        tools = [
            Tool("endpoint_inbox_next", "", obj({"wait_s": {"type": "number"}}), self.inbox_next),
            Tool("endpoint_inbox_ack", "", obj({"message_id": S}, ["message_id"]), self.inbox_ack),
            Tool("endpoint_reply", "", obj({"message_id": S, "output": {"type": "object"}, "error": {"type": "object"}},
                                           ["message_id"]), self.reply),
            Tool("run_webhook_send", "", obj({"run_id": S, "webhook_id": S, "type": S, "data": {"type": "object"}},
                                             ["run_id", "webhook_id", "type"]), self.webhook_send),
        ]
        inner = http_app(make_server("fake-relay", "1", tools), "/api/mcp/relay")
        relay = self

        async def app(scope, receive, send):
            if scope["type"] == "http":
                auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode()
                if auth != f"Bearer {relay.key}":
                    relay.refused += 1
                    body = b'{"error": "unauthorized"}'
                    await send({"type": "http.response.start", "status": 401,
                                "headers": [(b"content-type", b"application/json"),
                                            (b"content-length", str(len(body)).encode())]})
                    await send({"type": "http.response.body", "body": body})
                    return
            await inner(scope, receive, send)
        return app


__all__ = ["FakeRelay", "ToolError"]
