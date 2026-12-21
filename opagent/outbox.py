"""The outbox: every effect outside the system is a row first, written in the same transaction as the decision or state
change that implies it, under a key made from business ids. `drain` carries the rows out through the ports, each once.

States: `waiting` (for the owner's approval) -> `pending` -> `sending` -> `done` | `failed`; or `refused` (the owner
said no, or the policy said no when the approval came back).

The key is the effect's identity: the same key twice is one row, and the ports treat it as their idempotency key, so a
row carried out twice (after a crash between the port's answer and `done`) is still one message, one booking, one
order. T8 builds the rows and the drain; T9 adds reconciling `sending` rows after a restart (the port's `find(key)`),
retries with backoff, and the kill-9 tests.

When a row is done, its consequences land in our own records in one transaction: the pipeline of record (people), the
thread (memory.messages), the pilot's state, and a copy of the new stage for the owner's pipeline view.
"""
from __future__ import annotations

import json

from . import registry
from .services.ports import NotAllowed, ServiceDown


class Outbox:
    def __init__(self, store, clock, *, people, memory, owner_id: str, spend=None):
        self.store, self.clock, self.people, self.memory, self.owner_id, self.spend = \
            store, clock, people, memory, owner_id, spend

    # --- rows ----------------------------------------------------------------------------------------------------

    def add(self, key: str, kind: str, payload: dict, *, state: str = "pending", action_key: str | None = None,
            agent: str | None = None, run_id: str | None = None, subject: str | None = None, tier: str | None = None,
            reasons: list[str] | None = None) -> tuple[dict, bool]:
        """Add a row; the same key again adds nothing. Returns (the row, whether it is new)."""
        now = self.clock.iso()
        cur = self.store.execute(
            "INSERT OR IGNORE INTO outbox (key, kind, state, action_key, payload, agent, run_id, subject, tier, reasons, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", key, kind, state, action_key,
            json.dumps(payload, sort_keys=True), agent, run_id, subject, tier, json.dumps(reasons or []), now, now)
        return self.get(key), cur.rowcount == 1

    def get(self, key: str) -> dict | None:
        r = self.store.one("SELECT * FROM outbox WHERE key=?", key)
        return _row(r) if r else None

    def waiting_for(self, action_key: str) -> dict | None:
        r = self.store.one("SELECT * FROM outbox WHERE action_key=? AND state='waiting' ORDER BY id", action_key)
        return _row(r) if r else None

    def set(self, key: str, **fields) -> None:
        if "payload" in fields:
            fields["payload"] = json.dumps(fields["payload"], sort_keys=True)
        if "result" in fields:
            fields["result"] = json.dumps(fields["result"], sort_keys=True, default=str)
        fields["updated_at"] = self.clock.iso()
        self.store.execute(f"UPDATE outbox SET {', '.join(f'{k}=?' for k in fields)} WHERE key=?", *fields.values(), key)
        self.store.mirror("outbox", {"key": key, "at": fields["updated_at"],
                                     **{k: v for k, v in fields.items() if k in ("state", "error", "attempts")}})

    def pending(self) -> list[dict]:
        return [_row(r) for r in self.store.all("SELECT * FROM outbox WHERE state='pending' ORDER BY id")]

    def free_key(self, base: str) -> str:
        """`base`, or base:r2, base:r3... when the owner refused the earlier ones (a rewrite after a no)."""
        key, n = base, 1
        while True:
            row = self.get(key)
            if not row or row["state"] != "refused":
                return key
            n += 1
            key = f"{base}:r{n}"

    # --- carrying rows out -------------------------------------------------------------------------------------------

    async def drain(self, ports, *, models=None, run=None) -> list[dict]:
        """Carry out every pending row, oldest first. Stops at once when the kill switch is on."""
        done = []
        for row in self.pending():
            if self.spend is not None and self.spend.killed():
                break
            self.set(row["key"], state="sending", attempts=row["attempts"] + 1)
            try:
                result = await self._do(row, ports)
            except ServiceDown as e:                 # T9: reconcile with find(key), back off, try again
                self.set(row["key"], state="pending", error=str(e)[:500])
                continue
            except NotAllowed as e:
                self.set(row["key"], state="failed", error=str(e)[:500])
                done.append({**row, "state": "failed", "error": str(e)})
                continue
            with self.store.tx():
                self.set(row["key"], state="done", result=result, error=None)
                message = self._consequences(row, result)
            if message is not None:                  # promises in what we sent become commitments
                await self.memory.extract(message, models=models, run=run)
            done.append({**row, "state": "done", "result": result})
        return done

    async def _do(self, row: dict, ports) -> dict:
        p, key = row["payload"], row["key"]
        kind = row["kind"]
        if kind == "send_message":
            return await ports.mail.send(key, to=p["to"], subject=p["subject"], body=p["body"], thread=p.get("thread"))
        if kind == "book_call":
            return await ports.calendar.book(key, start=p["at"], minutes=p["minutes"], attendee=p["attendee"],
                                             title=p["title"])
        if kind == "order_pilot":
            product = registry.current(self.store, "product", p["product"])
            return await ports.place(product, p["order_id"], p["order"])
        if kind == "approval_request":
            return await ports.approvals.request(p["action_key"], kind=p["needs"], payload=p["action"],
                                                 summary=p["summary"])
        if kind == "notify_owner":
            return await ports.owner.notify(key, subject=p["subject"], text=p["text"])
        if kind == "ask_owner":
            return await ports.owner.ask(key, question=p["question"])
        if kind == "pipeline":
            return await ports.pipeline.set(key, p["person"], stage=p["stage"], note=p.get("note", ""))
        raise NotAllowed(f"the outbox does not know how to carry out {kind}")

    def _consequences(self, row: dict, result: dict) -> dict | None:
        """Our records after an effect is done. Returns the sent message's thread row, for commitments."""
        p, person = row["payload"], row["subject"]
        now = self.clock.iso()
        if row["kind"] == "send_message":
            r = self.people.get(person)
            changes = {"thread": result.get("thread") or r["thread"], "last_sent_at": now}
            if p["message_kind"] == "first":
                changes["first_messages"] = r["first_messages"] + 1
            elif p["message_kind"] == "followup":
                changes["followups_since_reply"] = r["followups_since_reply"] + 1
            if r["stage"] in ("new", "qualified"):
                changes["stage"] = "contacted"
            self.people.update(person, **changes)
            seq = self.memory.record_message(event_id=result["message_id"], subject=person, thread=changes["thread"],
                                             direction="out", title=p["subject"], body=p["body"], to_addr=p["to"],
                                             at=now)
            self.view(person, changes.get("stage"), f"{p['message_kind']} message sent")
            return self.store.one("SELECT * FROM messages WHERE seq=?", seq)
        if row["kind"] == "book_call":
            r = self.people.get(person)
            self.people.update(person, stage="call_booked", calls_booked=r["calls_booked"] + 1)
            self.memory.remember("work", person, f"call:{r['calls_booked'] + 1}",
                                 {"start": result["start"], "minutes": result["minutes"], "booking": result["booking_id"]},
                                 source=("system", row["key"]), by="outbox")
            self.view(person, "call_booked", f"call at {result['start']}")
        if row["kind"] == "order_pilot":
            self.store.execute("UPDATE pilots SET state=?, placed_at=?, updated_at=?, note=? WHERE order_id=?",
                               result.get("state", "placed"), now, now, result.get("message", ""), p["order_id"])
            self.people.update(person, stage="pilot_ordered")
            self.view(person, "pilot_ordered", f"order {p['order_id']}")
        return None

    def view(self, person: str, stage: str | None, note: str) -> None:
        """The owner's pipeline view follows our record: one row per stage reached."""
        if stage:
            self.add(f"pipeline:{person}:{stage}", "pipeline", {"person": person, "stage": stage, "note": note},
                     subject=person, agent="outbox")


def _row(r: dict) -> dict:
    return {**r, "payload": json.loads(r["payload"]), "result": json.loads(r["result"]) if r["result"] else None,
            "reasons": json.loads(r["reasons"]) if r["reasons"] else []}
