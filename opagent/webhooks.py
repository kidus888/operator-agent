"""Standard Webhooks signatures on incoming calls, and redaction of secrets in anything logged.

From Week 2 (delivery-harness@e1e8859, harness/frontdoor.py: redact, call_summary, webhook_keys, webhook_signature,
Signed, signed_ok), unchanged."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import time


def redact(v):
    """Tokens and secrets (world.factory_token, app_token, webhook_secret, inbound_secret) never reach the log."""
    if isinstance(v, dict):
        return {k: "(hidden)" if any(w in str(k).lower() for w in ("token", "secret", "key")) else redact(x) for k, x in v.items()}
    return [redact(x) for x in v] if isinstance(v, list) else v


def call_summary(body: bytes) -> str:
    """One line on an MCP request for the log: method, tool, and a short excerpt of its arguments."""
    try:
        msg = json.loads(body)
    except ValueError:
        return f"(not JSON, {len(body)} bytes)"
    if not isinstance(msg, dict):
        return f"(a JSON {type(msg).__name__})"
    p = msg.get("params") or {}
    if msg.get("method") == "tools/call":
        return f"tools/call {p.get('name')} {json.dumps(redact(p.get('arguments') or {}), ensure_ascii=False)[:300]}"
    return str(msg.get("method") or "(a response)")


def webhook_keys(secret: str) -> list[bytes]:
    """The HMAC keys a Standard Webhooks secret stands for: `whsec_<base64>` is the base64-decoded key; a secret in
    another form is used as it is."""
    s = secret.strip()
    keys = []
    try:
        keys.append(base64.b64decode(s[6:] if s.startswith("whsec_") else s, validate=True))
    except (ValueError, binascii.Error):
        pass
    return keys + [s.encode()]


def webhook_signature(key: bytes, msg_id: str, timestamp: str, body: bytes) -> str:
    return base64.b64encode(hmac.new(key, f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()).decode()


class Signed:
    """Refuse calls not signed the Standard Webhooks way with the registration secret: `webhook-id`,
    `webhook-timestamp` (unix seconds, at most 5 minutes off) and `webhook-signature` (`v1,<base64 HMAC-SHA256 of
    "id.timestamp.body">`, several allowed, space-separated). A repeated `webhook-id` is not run again: it gets the
    first answer, if that answer was a success (a sender retries a failed delivery under the same id)."""

    def __init__(self, app, secret: str, max_age: int = 300):
        self.app, self.max_age, self.on = app, max_age, bool(secret)
        self.keys = webhook_keys(secret) if secret else []
        self.answers: dict[str, tuple[float, list]] = {}     # webhook-id -> (when, the first successful answer)
        self.running: dict[str, asyncio.Event] = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or not self.on:
            return await self.app(scope, receive, send)
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        t0, what = time.monotonic(), call_summary(body)
        if not self.valid(h, body):
            print(f"[call] 401 refused (bad, stale or missing signature) {what} webhook-id={h.get('webhook-id', '')[:40]}", flush=True)
            await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
            return await send({"type": "http.response.body", "body": b'{"error":"bad, stale or missing webhook signature"}'})
        wid = h["webhook-id"]
        now = time.time()
        self.answers = {k: v for k, v in self.answers.items() if now - v[0] < 2 * self.max_age}
        if wid in self.running:                              # the same id while the first is still running: wait for it
            try:
                await asyncio.wait_for(self.running[wid].wait(), 120)
            except TimeoutError:
                pass
        if wid in self.answers:
            print(f"[call] repeated webhook-id {wid[:40]}: the first answer again, not run twice ({what})", flush=True)
            for m in self.answers[wid][1]:
                await send(m)
            return
        self.running[wid] = done = asyncio.Event()
        sent_body, out = False, []

        async def replay():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def keep(m):
            out.append(m)
            await send(m)
        try:
            await self.app(scope, replay, keep)
            status = next((m["status"] for m in out if m["type"] == "http.response.start"), 500)
            if 200 <= status < 300:
                self.answers[wid] = (time.time(), out)
            answer = b"".join(m.get("body", b"") for m in out if m["type"] == "http.response.body")
            err = " TOOL ERROR " + answer.decode(errors="replace")[:300] if b'"isError":true' in answer.replace(b" ", b"") else ""
            print(f"[call] {status} {(time.monotonic() - t0) * 1000:.0f} ms {what} webhook-id={wid[:40]}{err}", flush=True)
        finally:
            self.running.pop(wid, None)
            done.set()

    def valid(self, h: dict, body: bytes) -> bool:
        return signed_ok(self.keys, h, body, self.max_age)


def signed_ok(keys: list[bytes], h: dict, body: bytes, max_age: int = 300) -> bool:
    """Standard Webhooks: a webhook-id, a timestamp at most `max_age` seconds off, and a v1 signature by one of `keys`."""
    wid, ts, sigs = h.get("webhook-id", ""), h.get("webhook-timestamp", ""), h.get("webhook-signature", "")
    try:
        if not wid or abs(time.time() - int(ts)) > max_age:
            return False
    except ValueError:
        return False
    given = [p.split(",", 1)[1] for p in sigs.split() if p.startswith("v1,")]
    return any(hmac.compare_digest(webhook_signature(k, wid, ts, body), g) for k in keys for g in given)

