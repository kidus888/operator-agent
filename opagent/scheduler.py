"""The scheduler and the heartbeat: what falls due in virtual time becomes an event, and only events run agents.

Each beat (`beat()`, at the start of every dispatcher step):
- **timers** whose time came (follow-ups set by `schedule_followup`) raise their event, once;
- **commitments** of ours that are open past their due time raise `commitment.due`, once each;
- every **pilot order** still in progress raises `order.status` once per `poll_hours`, so its state is read by timer;
  a pilot whose term (the offer's `pilot.weeks` from placing) is over is closed, which frees its place (R8);
- **the week**: `week.start` at the start of the owner's first working hours in a week, `week.end` after the last;
- **the goal pace**: calls booked against the target over the period. Behind pace is told to the owner in one plain
  note a week (no model call), and is in the beat's trace row either way;
- **stalls**: an event that has waited too long (its subject busy), rows waiting out a service that is down, and
  approvals the owner has not answered. Each is told to the owner once.

Every beat writes one trace row. When nothing fell due, that row is the whole cost: no model call, no agent run.
`next_due()` is the earliest time anything above falls due, so the sales week runner (T11) jumps the virtual clock there
instead of ticking.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from . import registry
from .clock import _hm, iso, local, offset, parse
from .people import FREE_PILOT, pilot_term

DONE_PILOT = ("waiting", "approved", "done", "failed", "refused", "unknown", "live")   # not placed yet, or nothing more
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class Scheduler:
    def __init__(self, store, clock, *, outbox, people, memory, owner_id: str, tracer, poll_hours: float = 2.0,
                 period_days: int = 28, stall_minutes: int = 60, approval_hours: int = 24):
        """`tracer`: a Tracer for the beat rows (the executor's `tracer("heartbeat")`)."""
        self.store, self.clock, self.outbox, self.people, self.memory = store, clock, outbox, people, memory
        self.owner_id, self.tracer = owner_id, tracer
        self.poll = timedelta(hours=poll_hours)
        self.period_days, self.stall = period_days, timedelta(minutes=stall_minutes)
        self.approval_wait = timedelta(hours=approval_hours)

    # --- one beat ------------------------------------------------------------------------------------------------

    def beat(self, *, tell: bool = True) -> dict:
        """Raise what fell due, check the pace and the stalls, and write one trace row. Returns what it did. With
        `tell=False` (the kill switch is on) nothing is told to the owner: events wait, notes would only pile up."""
        since = self._since()
        self.terms()
        raised = self.timers() + self.commitments() + self.polls() + self.weeks(since)
        pace = self.pace(since)
        stalls = self.stalls()
        told = self._tell(pace, stalls) if tell else []
        self.tracer.step(trigger="heartbeat", agent="scheduler", outcome="raised" if raised else "quiet",
                         reason=f"{len(raised)} event(s) fell due" if raised else "nothing fell due",
                         raised=raised, pace=pace, stalls={k: len(v) for k, v in stalls.items()}, told=told)
        return {"raised": raised, "pace": pace, "stalls": stalls, "told": told}

    def _since(self) -> datetime:
        """When the scheduler first beat: the start of the goal's period."""
        t = self.store.kv_get("scheduler.since")
        if t is None:
            t = self.clock.iso()
            self.store.kv_set("scheduler.since", t)
        return parse(t)

    def _emit(self, key: str, kind: str, subject: str | None, payload: dict | None = None) -> bool:
        cur = self.store.execute("INSERT OR IGNORE INTO events (key, kind, subject, payload, state, at) VALUES "
                                 "(?, ?, ?, ?, 'pending', ?)", key, kind, subject, json.dumps(payload or {}),
                                 self.clock.iso())
        return cur.rowcount == 1

    def timers(self) -> list[str]:
        out = []
        for t in self.store.all("SELECT * FROM timers WHERE state='pending' AND due_at <= ? ORDER BY due_at, key",
                                self.clock.iso()):
            with self.store.tx():                            # the event and the timer's firing are one change
                self._emit(t["key"], t["kind"], t["subject"], {**json.loads(t["payload"]), "due_at": t["due_at"]})
                self.store.execute("UPDATE timers SET state='fired' WHERE key=?", t["key"])
            out.append(t["key"])
        return out

    def commitments(self) -> list[str]:
        out = []
        for c in self.memory.overdue():
            if c["by"] == "us" and self._emit(f"due:{c['key']}", "commitment.due", c["subject"],
                                               {"commitment": c["key"], "due_at": c["due_at"]}):
                out.append(f"due:{c['key']}")
        return out

    def _slot(self, t: datetime) -> int:
        return math.floor(t.timestamp() / self.poll.total_seconds())

    def _open_pilots(self) -> list[dict]:
        marks = ", ".join("?" * len(DONE_PILOT))
        return self.store.all(f"SELECT order_id, person, state FROM pilots WHERE state NOT IN ({marks}) ORDER BY "
                              "order_id", *DONE_PILOT)

    def terms(self) -> list[str]:
        """Close the pilots whose term is over: their place is free for the next agreed pilot."""
        closed, now = [], self.clock.now()
        marks = ", ".join("?" * len(FREE_PILOT))
        for p in self.store.all(f"SELECT order_id, product, placed_at FROM pilots WHERE placed_at IS NOT NULL AND "
                                f"state NOT IN ({marks})", *FREE_PILOT):
            term = pilot_term(registry.current(self.store, "product", p["product"]) or {})
            if term and parse(p["placed_at"]) + term <= now:
                self.store.execute("UPDATE pilots SET state='done', updated_at=?, note=? WHERE order_id=?", iso(now),
                                   f"the pilot's term ended ({iso(parse(p['placed_at']) + term)})", p["order_id"])
                closed.append(p["order_id"])
        return closed

    def polls(self) -> list[str]:
        out, slot = [], self._slot(self.clock.now())
        for p in self._open_pilots():
            key = f"poll:{p['order_id']}:{slot}"
            if self._emit(key, "order.status", p["person"], {"order_id": p["order_id"], "state": p["state"]}):
                out.append(key)
        return out

    # --- the week ----------------------------------------------------------------------------------------------------

    def _owner(self) -> dict:
        return registry.current(self.store, "owner", self.owner_id)

    def _week_bounds(self, t: datetime) -> tuple[str, datetime | None, datetime | None]:
        """(the week's name, the start of its first working hours, the end of its last), for the week holding `t`."""
        av = self._owner()["availability"]
        tz = offset(av["utc_offset"])
        lt = local(t, av["utc_offset"])
        monday = (lt - timedelta(days=lt.weekday())).date()
        year, week, _ = monday.isocalendar()
        starts, ends = [], []
        for i, day in enumerate(DAYS):
            d = monday + timedelta(days=i)
            for w in av["windows"]:
                if day in w["days"]:
                    starts.append(datetime.combine(d, _hm(w["from"]), tz))
                    ends.append(datetime.combine(d, _hm(w["to"]), tz))
        return f"{year}-W{week:02d}", (min(starts) if starts else None), (max(ends) if ends else None)

    def weeks(self, since: datetime) -> list[str]:
        """`week.start` once the week's first working hours begin, `week.end` once its last end. Last week's end too, so
        a clock that jumped past it still raises it (late, and once); a start is not raised for a week already over.
        Weeks over before the first beat are skipped."""
        out, now = [], self.clock.now()
        for t in (now - timedelta(days=7), now):
            name, start, end = self._week_bounds(t)
            if end is not None and end <= since:
                continue
            if t is now and start and now >= start and \
                    self._emit(f"week.start:{name}", "week.start", None, {"week": name}):
                out.append(f"week.start:{name}")
            if end and now >= end and self._emit(f"week.end:{name}", "week.end", None, {"week": name}):
                out.append(f"week.end:{name}")
        return out

    # --- the pace and the stalls ---------------------------------------------------------------------------------

    def pace(self, since: datetime) -> dict:
        goal = self._owner()["goal"]
        totals = self.people.totals(self._owner())
        elapsed = max(0.0, (self.clock.now() - since).total_seconds() / 86400)
        expected = goal["target"] * min(1.0, elapsed / self.period_days)
        booked = totals["calls_booked"]
        return {"measure": goal["measure"], "target": goal["target"], "booked": booked,
                "day": round(elapsed, 1), "of_days": self.period_days, "expected_by_now": round(expected, 2),
                "behind": booked < math.floor(expected)}

    def stalls(self) -> dict[str, list[dict]]:
        now = self.clock.now()
        events = self.store.all("SELECT key, kind, subject, at FROM events WHERE state='pending' AND at <= ? ORDER BY id",
                                iso(now - self.stall))
        sending = self.store.all("SELECT key, kind, attempts, error, next_at FROM outbox WHERE state='pending' AND "
                                 "attempts >= 3 AND next_at IS NOT NULL ORDER BY id")
        approvals = self.store.all("SELECT key, kind, subject, created_at FROM outbox WHERE state='waiting' AND "
                                   "created_at <= ? ORDER BY id", iso(now - self.approval_wait))
        return {"events": events, "retrying": sending, "approvals": approvals}

    def _note(self, key: str, subject: str, text: str) -> bool:
        _, new = self.outbox.add(key, "notify_owner", {"subject": subject, "text": text}, agent="scheduler")
        return new

    def _tell(self, pace: dict, stalls: dict) -> list[str]:
        """One note to the owner per fact: the pace once a week, each stall once."""
        told = []
        if pace["behind"]:
            name, _, _ = self._week_bounds(self.clock.now())
            if self._note(f"pace:{name}", "Behind pace",
                          f"{pace['booked']} of {pace['target']} calls booked on day {pace['day']:g} of "
                          f"{pace['of_days']}; by now about {pace['expected_by_now']:g} would be on pace."):
                told.append(f"pace:{name}")
        for e in stalls["events"]:
            if self._note(f"stall:event:{e['key']}", "Work waiting",
                          f"{e['kind']} for {e['subject'] or 'the business'} has waited since {e['at']}."):
                told.append(f"stall:event:{e['key']}")
        by_kind: dict[str, list[dict]] = {}
        for r in stalls["retrying"]:
            by_kind.setdefault(r["kind"], []).append(r)
        for kind, rows in by_kind.items():
            day = self.clock.iso()[:10]
            if self._note(f"stall:retrying:{kind}:{day}", "A service is down",
                          f"{len(rows)} {kind} action(s) are waiting for a service that is down; the last error: "
                          f"{(rows[-1]['error'] or '')[:200]}. They go out when it is back."):
                told.append(f"stall:retrying:{kind}:{day}")
        for a in stalls["approvals"]:
            if self._note(f"stall:approval:{a['key']}", "Waiting for your decision",
                          f"A {a['kind']} for {a['subject'] or 'the business'} has waited for you since "
                          f"{a['created_at']}."):
                told.append(f"stall:approval:{a['key']}")
        return told

    # --- when to wake next -------------------------------------------------------------------------------------------

    def next_due(self) -> str | None:
        """The earliest time something falls due: a timer, a retry, a commitment of ours, a poll, a week's edge."""
        now = self.clock.now()
        times: list[datetime] = []
        t = self.store.one("SELECT MIN(due_at) AS t FROM timers WHERE state='pending'")
        if t and t["t"]:
            times.append(parse(t["t"]))
        if r := self.outbox.next_due():
            times.append(parse(r))
        for c in self.memory.open_commitments():
            if c["by"] == "us" and not self.store.one("SELECT 1 FROM events WHERE key=?", f"due:{c['key']}"):
                times.append(parse(c["due_at"]))
        if self._open_pilots():
            times.append(datetime.fromtimestamp((self._slot(now) + 1) * self.poll.total_seconds(), now.tzinfo))
        name, start, end = self._week_bounds(now)
        if start and now < start:
            times.append(start)
        elif end and now < end:
            times.append(end)
        else:
            _, nstart, _ = self._week_bounds(now + timedelta(days=7 - local(now, self._owner()["availability"]
                                                                            ["utc_offset"]).weekday()))
            if nstart:
                times.append(nstart)
        return iso(min(times)) if times else None
