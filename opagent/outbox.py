"""The outbox: every effect outside the system is a row first, written in the same transaction as the decision or state
change that implies it, under a key made from business ids. `drain` carries the rows out through the ports, each once.

States: `waiting` (for the owner's approval) -> `pending` -> `sending` -> `done` | `failed`; or `refused` (the owner
said no, or the policy said no when the approval came back).

The key is the effect's identity: the same key twice is one row, and the ports treat it as their idempotency key, so a
row carried out twice (after a crash between the port's answer and `done`) is still one message, one booking, one
order.

Crashes and outages (T9):
- A row left in `sending` (the process died between marking it and recording the answer) is **reconciled** before
  anything new goes out: the port's `find(key)` says whether the effect happened. Found: it is recorded as done, with its
  consequences, once. Not there: it goes back to `pending` and is sent. Mail, bookings and approvals are asked by key,
  a pilot order by its order id on the product's channel. Kinds whose port has no `find` (pipeline view, notes to the
  owner) are sent again, and the port's idempotency key makes the repeat the same single effect.
- `ServiceDown` on a write means "did it happen? unknown": the row asks `find` first (a lost reply is found and
  recorded), and otherwise waits `next_at` (virtual time) with backoff, 1 minute doubling to an hour, and tries again,
  however long the service stays down. `NotAllowed` fails the row at once.
- The kill switch is read before every row: once it is on, nothing more leaves.

When a row is done, its consequences land in our own records in one transaction: the pipeline of record (people), the
thread (memory.messages), the pilot's state, and a copy of the new stage for the owner's pipeline view.
"""
from __future__ import annotations

import json
import os
import time
from datetime import timedelta

from . import registry
from .clock import iso
from .services.ports import NotAllowed, ServiceDown

BACKOFF_MINUTES = (1, 2, 4, 8, 15, 30, 60)       # after the n-th failed try; then every 60 minutes until it is up


def backoff(tries: int) -> timedelta:
    """How long a row waits after its `tries`-th try failed with ServiceDown."""
    return timedelta(minutes=BACKOFF_MINUTES[min(max(tries, 1), len(BACKOFF_MINUTES)) - 1])


def probe(state: str, row: dict) -> None:
    """The restart test's hook (tests/e2e_restart.sh), and nothing else. With OPAGENT_TEST_PAUSE_AT=<state>:<kind>, the
    first row of that kind to reach that state writes `$OPAGENT_WORK/paused` and waits there, so a `kill -9` from
    outside lands exactly at that state. The outbox states: pending (queued, not yet tried), sending (marked, the port
    not yet called), sent (the port answered, not yet recorded), done (recorded). The executor adds `handled:<agent>`:
    a turn's actions handled, its checkpoint not yet saved. Without the variable it does nothing."""
    want = os.environ.get("OPAGENT_TEST_PAUSE_AT")
    if not want or want != f"{state}:{row['kind']}":
        return
    from .store import work_dir
    (work_dir() / "paused").write_text(f"{want} {row['key']}\n")
    time.sleep(3600)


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
        """Rows to carry out now: pending, and past their retry time if they have one."""
        return [_row(r) for r in self.store.all("SELECT * FROM outbox WHERE state='pending' AND "
                                                "(next_at IS NULL OR next_at <= ?) ORDER BY id", self.clock.iso())]

    def next_due(self) -> str | None:
        """When the earliest row that is waiting out a retry falls due (for the scheduler)."""
        r = self.store.one("SELECT MIN(next_at) AS t FROM outbox WHERE state IN ('pending', 'sending') AND next_at > ?",
                           self.clock.iso())
        return r["t"] if r else None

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
        """Reconcile what a crash left in `sending`, then carry out every pending row that is due, oldest first. Stops at
        once when the kill switch is on. Returns the rows that ended (done or failed)."""
        ended = await self.recover(ports, models=models, run=run)
        for row in self.pending():
            if self._killed():
                break
            probe("pending", row)
            tries = row["attempts"] + 1
            if not self._claim(row["key"], tries):            # carried out meanwhile: one drainer per state file
                continue
            probe("sending", row)
            try:
                result = await self._do(row, ports)
            except ServiceDown as e:
                found, result = await self._lookup(row, ports)         # the write may have happened: ask first
                if found != "found":
                    self.set(row["key"], state="pending", error=str(e)[:500],
                             next_at=iso(self.clock.now() + backoff(tries)))
                    continue
            except NotAllowed as e:
                self.set(row["key"], state="failed", error=str(e)[:500], next_at=None)
                ended.append({**row, "state": "failed", "error": str(e)})
                if row["kind"] in ("send_message", "book_call", "order_pilot"):     # never silent: the owner is told
                    self.add(f"failed:{row['key']}", "notify_owner", {
                        "subject": f"Could not be done: {row['kind']} for {row['subject']}",
                        "text": f"{row['kind']} for {row['subject']} failed and will not be tried again: {str(e)[:300]}. "
                                "Anything sent to them about it may need correcting."},
                        agent="outbox", subject=row["subject"], tier="act_notify")
                continue
            probe("sent", row)
            ended.append(await self._finish(row, result, models=models, run=run))
            probe("done", row)
        return ended

    async def recover(self, ports, *, models=None, run=None) -> list[dict]:
        """Rows left in `sending` by a crash: recorded as done if the port has them, sent again if it does not. When the
        port cannot be asked (it is down), the row stays in `sending` and is asked again after a backoff."""
        ended = []
        rows = [_row(r) for r in self.store.all("SELECT * FROM outbox WHERE state='sending' AND "
                                                "(next_at IS NULL OR next_at <= ?) ORDER BY id", self.clock.iso())]
        for row in rows:
            found, result = await self._lookup(row, ports)
            if found == "found":
                ended.append(await self._finish(row, result, models=models, run=run))
            elif found == "down":
                self.set(row["key"], next_at=iso(self.clock.now() + backoff(row["attempts"])))
            else:                         # not there, or no way to ask: send it (the key makes a repeat one effect)
                self.set(row["key"], state="pending", next_at=None,
                         error="reconciled after a restart: " + ("not sent" if found == "absent" else "sent again by key"))
        return ended

    async def _lookup(self, row: dict, ports) -> tuple[str, dict | None]:
        """Whether the row's effect happened: ("found", result) | ("absent", None) | ("unknown", None) when its port
        has no `find` | ("down", None) when the port cannot be asked."""
        kind, p = row["kind"], row["payload"]
        try:
            if kind == "send_message":                 # the sent folder, by the key the message went out with
                result = await ports.mail.find(row["key"])
            elif kind == "book_call":
                result = await ports.calendar.find(row["key"])
            elif kind == "approval_request":
                result = await ports.approvals.find(p["action_key"])
            elif kind == "order_pilot":                # the product's own channel, by the order id
                product = registry.current(self.store, "product", p["product"])
                status = await ports.channel(product).status(p["order_id"])
                result = status if status.get("state") not in (None, "unknown") else None
            else:
                return "unknown", None
        except ServiceDown:
            return "down", None
        return ("found", result) if result else ("absent", None)

    def _claim(self, key: str, tries: int) -> bool:
        """pending -> sending, only if the row is still pending."""
        now = self.clock.iso()
        cur = self.store.execute("UPDATE outbox SET state='sending', attempts=?, updated_at=? WHERE key=? AND "
                                 "state='pending'", tries, now, key)
        if cur.rowcount == 1:
            self.store.mirror("outbox", {"key": key, "at": now, "state": "sending", "attempts": tries})
        return cur.rowcount == 1

    async def _finish(self, row: dict, result: dict, *, models=None, run=None) -> dict:
        """The effect happened: the row is done and its consequences land in our records, in one transaction, once."""
        with self.store.tx():
            if self.store.one("SELECT state FROM outbox WHERE key=?", row["key"])["state"] == "done":
                return {**row, "state": "done", "result": result}
            self.set(row["key"], state="done", result=result, error=None, next_at=None)
            message = self._consequences(row, result)
        if message is not None:                  # promises in what we sent become commitments
            await self.memory.extract(message, models=models, run=run)
        return {**row, "state": "done", "result": result}

    def _killed(self) -> str | None:
        return self.spend.killed() if self.spend is not None else None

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
            return await ports.approvals.request(p["action_key"], kind=p["needs"],
                                                 payload={**p["action"], "order_id": p.get("order_id")},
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
            if p["message_kind"] == "promise" and p.get("commitment"):     # the message keeps it: closed by its sending
                self.store.execute("UPDATE commitments SET status='done', closed_by='outbox', closed_at=?, note=? "
                                   "WHERE key=? AND status='open'", now, f"kept by message {row['key']}",
                                   p["commitment"])
                # it starts no new one: each message keeping a promise said it again in new words, was read as a
                # new promise, and Elena had four messages with no reply between them (final attempt 2, 2026-12-25)
                return None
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
