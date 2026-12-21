"""The inbox: what comes in from outside, read once each, turned into events.

- Mail: each message once by its event id (a duplicate delivery is recorded as one message); the sender is matched to
  the pipeline of record by address; the injection check tags it (heuristics, and the small model when given); its
  promises become commitments; and `reply.received` is raised for its person. Mail from an address we do not know is
  traced and left alone; mail from a forgotten person is not kept at all.
- The owner's decisions on waiting actions go to `Executor.decided`.
- The owner's messages: `kill` and `resume` commands act at once; answers raise `owner.answer`.

T9 adds the content-hash check for the same message under two event ids, and records each duplicate as such.
"""
from __future__ import annotations

import json

from . import untrusted
from .memory import MemoryRefused


class Inbox:
    def __init__(self, store, clock, *, people, memory, spend, executor, models=None, run=None):
        self.store, self.clock, self.people, self.memory = store, clock, people, memory
        self.spend, self.executor, self.models, self.run = spend, executor, models, run

    def _since(self, name: str) -> int:
        return int(self.store.kv_get(f"inbox.{name}", 0))

    def _mark(self, name: str, seq: int) -> None:
        self.store.kv_set(f"inbox.{name}", seq)

    def emit(self, key: str, kind: str, subject: str | None, payload: dict | None = None) -> bool:
        cur = self.store.execute("INSERT OR IGNORE INTO events (key, kind, subject, payload, state, at) VALUES "
                                 "(?, ?, ?, ?, 'pending', ?)", key, kind, subject, json.dumps(payload or {}),
                                 self.clock.iso())
        return cur.rowcount == 1

    async def mail(self, ports) -> list[str]:
        """Read new mail; returns the event ids that raised `reply.received`."""
        raised = []
        tracer = self.executor.tracer("inbox")
        for m in await ports.mail.inbox(self._since("mail")):
            person = self.people.by_address(m["from"])
            if person is None:
                why = ("from an address on the suppression list" if self.memory.suppressed(m["from"])
                       else "from an address not in the pipeline")
                tracer.step(trigger="mail", agent="inbox", outcome="ignored", reason=why, event_id=m["event_id"])
                self._mark("mail", m["seq"])
                continue
            if self.store.one("SELECT 1 FROM messages WHERE event_id=?", m["event_id"]):
                tracer.step(trigger="mail", agent="inbox", subject=person["id"], outcome="duplicate",
                            reason="this message was already read", event_id=m["event_id"])
                self._mark("mail", m["seq"])
                continue
            det = await untrusted.detect(m["body"] or "", sender=m["from"], models=self.models, run=self.run)
            try:
                with self.store.tx():
                    seq = self.memory.record_message(event_id=m["event_id"], subject=person["id"],
                                                     thread=m.get("thread") or person["thread"] or m["event_id"],
                                                     direction="in", title=m.get("subject", ""), body=m["body"] or "",
                                                     from_addr=m["from"], to_addr=m.get("to", ""), at=m["at"])
                    self.store.execute("INSERT OR IGNORE INTO inbound (event_id, subject, flagged, signals, model, at) "
                                       "VALUES (?, ?, ?, ?, ?, ?)", m["event_id"], person["id"], int(det.detected),
                                       json.dumps(det.signals), det.model, m["at"])
                    changes = {"last_inbound_at": m["at"], "followups_since_reply": 0,
                               "thread": person["thread"] or m.get("thread")}
                    if person["stage"] in ("new", "qualified", "contacted"):
                        changes["stage"] = "replied"
                    self.people.update(person["id"], **changes)
                    self.store.execute("UPDATE timers SET state='cancelled' WHERE subject=? AND kind='followup.due' "
                                       "AND state='pending'", person["id"])       # they wrote: no follow-up is due
                    self.emit(f"reply:{m['event_id']}", "reply.received", person["id"],
                              {"event_id": m["event_id"], "flagged": det.detected})
                    self._mark("mail", m["seq"])
            except MemoryRefused as e:
                tracer.step(trigger="mail", agent="inbox", subject=person["id"], outcome="ignored", reason=str(e),
                            event_id=m["event_id"])
                self._mark("mail", m["seq"])
                continue
            tracer.step(trigger="mail", agent="inbox", subject=person["id"], outcome="received",
                        reason="injection signals: " + ", ".join(det.signals) if det.detected else "clean",
                        event_id=m["event_id"], flagged=det.detected, signals=det.signals)
            row = self.store.one("SELECT * FROM messages WHERE seq=?", seq)
            await self.memory.extract(row, models=self.models, run=self.run)
            raised.append(m["event_id"])
        return raised

    async def decisions(self, ports) -> list[dict]:
        out = []
        for d in await ports.approvals.decisions(self._since("decisions")):
            out.append(await self.executor.decided(d))
            self._mark("decisions", d["seq"])
        return out

    async def owner(self, ports) -> list[dict]:
        out = []
        for e in await ports.owner.events(self._since("owner")):
            body = e["body"] if isinstance(e["body"], dict) else {"text": e["body"]}
            if e["kind"] == "command" and body.get("command") == "kill":
                self.spend.kill(by="owner", why=body.get("why", "the owner's command"))
            elif e["kind"] == "command" and body.get("command") == "resume":
                self.spend.resume()
            else:
                self.emit(f"owner:{e['event_id']}", "owner.answer", None, {"event_id": e["event_id"], **body})
            out.append(e)
            self._mark("owner", e["seq"])
        return out
