"""The pipeline of record: one row per person, the only place their stage, contact counts and dates live.

Every agent reads a person's state from here, and only the outbox (when an effect is done) and the executor's internal
tools change it, so "last contact" cannot live in two places (failure scenario S4). The owner's pipeline view (the
Pipeline port) is a copy the outbox keeps up to date.

Stages: new -> qualified | unfit -> contacted -> replied -> call_booked -> pilot_agreed -> pilot_ordered, and at any
point declined, opted_out or forgotten; or handed_to_owner (the owner takes them over, with the reason told).
"""
from __future__ import annotations

import json

from .clock import parse
from .policy import Person

ACTIVE = ("contacted", "replied", "call_booked", "pilot_agreed", "pilot_ordered", "handed_to_owner")  # outreach (R4)
FINAL = ("declined", "opted_out", "forgotten", "unfit")
POLICY_STATUS = {"declined": "declined", "opted_out": "opted_out", "forgotten": "opted_out", "contacted": "contacted",
                 "replied": "replied", "call_booked": "replied", "pilot_agreed": "replied", "pilot_ordered": "replied",
                 "handed_to_owner": "handed_to_owner"}


class People:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def add(self, person_id: str, *, company: str, name: str, address: str, role: str = "",
            source: dict, referred_by: str | None = None) -> dict:
        """A new person in the pipeline; the same id again changes nothing. `source`: where the address came from,
        {kind: directory | sender | referral, event}."""
        now = self.clock.iso()
        self.store.execute(
            "INSERT OR IGNORE INTO people (id, company, name, role, address, address_source, stage, referred_by, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?, ?)", person_id, company, name, role,
            address.strip().lower(), json.dumps(source), referred_by, now, now)
        return self.get(person_id)

    def get(self, person_id: str) -> dict | None:
        r = self.store.one("SELECT * FROM people WHERE id=?", person_id)
        if r:
            r["address_source"] = json.loads(r["address_source"])
            r["fit_reasons"] = json.loads(r["fit_reasons"]) if r["fit_reasons"] else []
        return r

    def by_address(self, address: str) -> dict | None:
        r = self.store.one("SELECT id FROM people WHERE address=?", address.strip().lower())
        return self.get(r["id"]) if r else None

    def update(self, person_id: str, **fields) -> dict:
        if "fit_reasons" in fields:
            fields["fit_reasons"] = json.dumps(fields["fit_reasons"])
        fields["updated_at"] = self.clock.iso()
        sets = ", ".join(f"{k}=?" for k in fields)
        self.store.execute(f"UPDATE people SET {sets} WHERE id=?", *fields.values(), person_id)
        row = self.get(person_id)
        self.store.mirror("people", {"id": person_id, "stage": row["stage"], "at": fields["updated_at"],
                                     "changed": sorted(k for k in fields if k != "updated_at")})
        return row

    def person(self, person_id: str) -> Person | None:
        """The person as the policy reads them."""
        r = self.get(person_id)
        if not r:
            return None
        t = lambda k: parse(r[k]) if r[k] else None        # noqa: E731
        return Person(id=r["id"], company=r["company"], address=r["address"] or "",
                      status=POLICY_STATUS.get(r["stage"], "new"), fit_score=r["fit_score"],
                      fit_reasons=r["fit_reasons"], first_messages=r["first_messages"],
                      followups_since_reply=r["followups_since_reply"], last_sent_at=t("last_sent_at"),
                      last_inbound_at=t("last_inbound_at"), declined_at=t("declined_at"), referred_by=r["referred_by"],
                      role=r.get("role") or "")

    def company_active(self, company: str) -> list[str]:
        marks = ",".join("?" * len(ACTIVE))
        return [r["id"] for r in self.store.all(f"SELECT id FROM people WHERE company=? AND stage IN ({marks}) ORDER BY id",
                                                company, *ACTIVE)]

    def totals(self, owner: dict) -> dict:
        """The pipeline as the lead sees it: counts by stage, the goal measure, stalls. No message bodies, no names."""
        from .clock import business_days_between
        rows = self.store.all("SELECT id, stage, last_sent_at, last_inbound_at, calls_booked FROM people ORDER BY id")
        by_stage: dict[str, int] = {}
        for r in rows:
            by_stage[r["stage"]] = by_stage.get(r["stage"], 0) + 1
        tz, now = owner["availability"]["utc_offset"], self.clock.now()
        stalled = [r["id"] for r in rows if r["stage"] == "contacted" and r["last_sent_at"]
                   and business_days_between(parse(r["last_sent_at"]), now, tz) >= 5]
        calls = sum(r["calls_booked"] for r in rows)
        waiting = self.store.one("SELECT COUNT(*) AS n FROM outbox WHERE state='waiting'")["n"]
        pilots = self.store.one("SELECT COUNT(*) AS n FROM pilots WHERE state NOT IN ('waiting', 'failed')")["n"]
        return {"people": len(rows), "by_stage": by_stage, "calls_booked": calls, "pilots_ordered": pilots,
                "goal": owner["goal"]["measure"], "target": owner["goal"]["target"],
                "stalled_5_business_days": stalled, "waiting_for_owner": waiting}
