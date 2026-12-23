"""The local sandbox: the outside world as one SQLite file (`world.db`), separate from the agents' own state, on the
virtual clock. It implements every port in ports.py, so the agents cannot tell it from Sim Hours.

Safety (test mode only, brief p.5):
- mail goes only to people in the sandbox directory;
- every address must use a reserved domain (`.example`, `.test`, `.invalid`, `.localhost`; RFC 2606), so nothing can
  reach a real person even by mistake.

Fault injection, for the exactly-once and recovery tests (T9):
- `down`: a service raises ServiceDown for N virtual minutes;
- `lost_reply`: the next write happens, but the caller gets ServiceDown, so it must reconcile with `find(key)`;
- `duplicate`: the next inbound message arrives twice under one event id;
- `delay`: the next inbound messages appear N virtual minutes late.

The market side (the simulated prospects and owner, T10, and the tests) uses the methods under "market side":
add_company, add_person, receive, decide, owner_says, sent.
"""
from __future__ import annotations

import json
import secrets
from datetime import timedelta

from ..clock import in_windows, iso, next_window_start, parse
from ..store import Store
from .ports import NotAllowed, Ports, ServiceDown

RESERVED = (".example", ".test", ".invalid", ".localhost")

WORLD = [(1, "the local world", """
    CREATE TABLE companies (id TEXT PRIMARY KEY, name TEXT NOT NULL, sector TEXT, stack TEXT, size TEXT, notes TEXT);
    CREATE TABLE people (id TEXT PRIMARY KEY, company TEXT NOT NULL, name TEXT NOT NULL, role TEXT,
                         address TEXT NOT NULL UNIQUE);
    CREATE TABLE writes (service TEXT NOT NULL, key TEXT NOT NULL, result TEXT NOT NULL, at TEXT NOT NULL,
                         PRIMARY KEY (service, key));
    CREATE TABLE mail (seq INTEGER PRIMARY KEY, direction TEXT NOT NULL, key TEXT, event_id TEXT NOT NULL,
                       from_addr TEXT NOT NULL, to_addr TEXT NOT NULL, subject TEXT, body TEXT, thread TEXT, at TEXT NOT NULL);
    CREATE TABLE mail_later (id INTEGER PRIMARY KEY, row TEXT NOT NULL, visible_at TEXT NOT NULL);
    CREATE TABLE pipeline (person_id TEXT PRIMARY KEY, stage TEXT NOT NULL, note TEXT, at TEXT NOT NULL);
    CREATE TABLE bookings (booking_id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE, start TEXT NOT NULL,
                           minutes INTEGER NOT NULL, attendee TEXT, title TEXT);
    CREATE TABLE approvals (key TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, summary TEXT,
                            status TEXT NOT NULL, at TEXT NOT NULL);
    CREATE TABLE decisions (seq INTEGER PRIMARY KEY, key TEXT NOT NULL, decision TEXT NOT NULL, by TEXT NOT NULL,
                            edited TEXT, note TEXT, at TEXT NOT NULL);
    CREATE TABLE owner_out (seq INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, subject TEXT,
                            text TEXT, at TEXT NOT NULL);
    CREATE TABLE owner_in (seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL, kind TEXT NOT NULL, body TEXT, at TEXT NOT NULL);
    CREATE TABLE factory_orders (order_id TEXT PRIMARY KEY, body TEXT NOT NULL, answer TEXT NOT NULL,
                                 submitted_at TEXT NOT NULL);
    CREATE TABLE faults (id INTEGER PRIMARY KEY, service TEXT NOT NULL, mode TEXT NOT NULL, until TEXT,
                         count INTEGER, minutes INTEGER);
"""), (2, "T10: people the directory does not list (reachable only through a referral)", """
    ALTER TABLE people ADD COLUMN listed INTEGER NOT NULL DEFAULT 1;
""")]


def reserved(address: str) -> bool:
    domain = address.rsplit("@", 1)[-1].strip().lower()
    return "@" in address and domain.endswith(RESERVED)


def _id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


class LocalWorld:
    def __init__(self, path, clock, owner: dict, *, sender: str = "assistant@operator.example"):
        """`owner`: the owner entry, for the calendar's hours. `sender`: the address our mail goes out from."""
        self.db = Store(path, migrations=WORLD)
        self.clock, self.owner, self.sender = clock, owner, sender

    def now(self) -> str:
        return self.clock.iso()

    # --- faults and idempotent writes --------------------------------------------------------------------------------

    def fault(self, service: str, mode: str, *, minutes: int | None = None, count: int = 1) -> None:
        until = iso(self.clock.now() + timedelta(minutes=minutes)) if mode == "down" and minutes else None
        self.db.execute("INSERT INTO faults (service, mode, until, count, minutes) VALUES (?, ?, ?, ?, ?)",
                        service, mode, until, count, minutes)

    def _check_up(self, service: str) -> None:
        for f in self.db.all("SELECT * FROM faults WHERE service=? AND mode='down'", service):
            if f["until"] and parse(f["until"]) > self.clock.now():
                raise ServiceDown(f"{service} is down until {f['until']} (fault injection)")

    def _take(self, service: str, mode: str) -> dict | None:
        """Use up one count of a fault; returns it, or None when there is none."""
        f = self.db.one("SELECT * FROM faults WHERE service=? AND mode=? AND count > 0 ORDER BY id", service, mode)
        if f:
            self.db.execute("UPDATE faults SET count = count - 1 WHERE id=?", f["id"])
        return f

    def _once(self, service: str, key: str, do) -> dict:
        """One effect per (service, key): a repeat returns the first result and does nothing."""
        if not key:
            raise NotAllowed(f"{service}: every write needs an idempotency key")
        self._check_up(service)
        fresh = False
        with self.db.tx():
            row = self.db.one("SELECT result FROM writes WHERE service=? AND key=?", service, key)
            if row:
                result = json.loads(row["result"])
            else:
                result, fresh = do(), True
                self.db.execute("INSERT INTO writes (service, key, result, at) VALUES (?, ?, ?, ?)",
                                service, key, json.dumps(result), self.now())
        if fresh and self._take(service, "lost_reply"):
            raise ServiceDown(f"{service}: the reply was lost after the write (fault injection); find({key!r}) shows it")
        return result

    def _find(self, service: str, key: str) -> dict | None:
        self._check_up(service)
        row = self.db.one("SELECT result FROM writes WHERE service=? AND key=?", service, key)
        return json.loads(row["result"]) if row else None

    # --- market side ---------------------------------------------------------------------------------------------------

    def add_company(self, id: str, name: str, *, sector: str = "", stack: str = "", size: str = "", notes: str = "") -> None:
        self.db.execute("INSERT OR REPLACE INTO companies (id, name, sector, stack, size, notes) VALUES (?, ?, ?, ?, ?, ?)",
                        id, name, sector, stack, size, notes)

    def add_person(self, id: str, company: str, name: str, address: str, *, role: str = "", listed: bool = True) -> None:
        """`listed=False`: mail reaches them, but the directory does not show them (they are found through a referral)."""
        if not reserved(address):
            raise ValueError(f"{address}: sandbox addresses must use a reserved domain {RESERVED}")
        self.db.execute("INSERT OR REPLACE INTO people (id, company, name, role, address, listed) VALUES (?, ?, ?, ?, ?, ?)",
                        id, company, name, role, address.lower(), int(listed))

    def receive(self, from_addr: str, subject: str, body: str, *, thread: str | None = None,
                event_id: str | None = None) -> str:
        """A message from someone in the market to us. Returns its event id."""
        if not reserved(from_addr):
            raise ValueError(f"{from_addr}: sandbox addresses must use a reserved domain")
        row = {"direction": "in", "key": None, "event_id": event_id or _id("mail"), "from_addr": from_addr.lower(),
               "to_addr": self.sender, "subject": subject, "body": body, "thread": thread, "at": self.now()}
        delay = self._take("mail", "delay")
        if delay:
            later = iso(self.clock.now() + timedelta(minutes=delay["minutes"] or 0))
            self.db.execute("INSERT INTO mail_later (row, visible_at) VALUES (?, ?)", json.dumps(row), later)
            return row["event_id"]
        times = 2 if self._take("mail", "duplicate") else 1
        for _ in range(times):
            self._insert_mail(row)
        return row["event_id"]

    def _insert_mail(self, row: dict) -> int:
        cur = self.db.execute(f"INSERT INTO mail ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values())
        return cur.lastrowid

    def decide(self, key: str, decision: str, *, by: str = "owner", edited: dict | None = None, note: str = "") -> int:
        """The owner (or the stand-in) answers an approval request."""
        if decision not in ("approved", "edited", "refused"):
            raise ValueError(decision)
        if not self.db.one("SELECT 1 FROM approvals WHERE key=?", key):
            raise ValueError(f"no approval request {key}")
        with self.db.tx():
            self.db.execute("UPDATE approvals SET status=? WHERE key=?", decision, key)
            cur = self.db.execute("INSERT INTO decisions (key, decision, by, edited, note, at) VALUES (?, ?, ?, ?, ?, ?)",
                                  key, decision, by, json.dumps(edited) if edited is not None else None, note, self.now())
        return cur.lastrowid

    def owner_says(self, kind: str, body: dict | str, *, event_id: str | None = None) -> str:
        eid = event_id or _id("owner")
        self.db.execute("INSERT INTO owner_in (event_id, kind, body, at) VALUES (?, ?, ?, ?)",
                        eid, kind, json.dumps(body), self.now())
        return eid

    def sent(self, to: str | None = None) -> list[dict]:
        rows = self.db.all("SELECT * FROM mail WHERE direction='out' ORDER BY seq")
        return [r for r in rows if to is None or r["to_addr"] == to.lower()]

    def notes_to_owner(self) -> list[dict]:
        return self.db.all("SELECT * FROM owner_out ORDER BY seq")

    # --- the ports ---------------------------------------------------------------------------------------------------

    def ports(self, delivery: dict | None = None) -> Ports:
        return Ports(mail=_Mail(self), directory=_Directory(self), pipeline=_Pipeline(self), calendar=_Calendar(self),
                     approvals=_Approvals(self), owner=_Owner(self), delivery=delivery or {})


class _Mail:
    def __init__(self, w: LocalWorld):
        self.w = w

    async def send(self, key: str, *, to: str, subject: str, body: str, thread: str | None = None) -> dict:
        w, to = self.w, to.strip().lower()
        if not reserved(to) or not w.db.one("SELECT 1 FROM people WHERE address=?", to):
            raise NotAllowed(f"{to} is not in the sandbox directory: mail goes only to sandbox people")

        def do():
            row = {"direction": "out", "key": key, "event_id": _id("msg"), "from_addr": w.sender, "to_addr": to,
                   "subject": subject, "body": body, "thread": thread or _id("thread"), "at": w.now()}
            w._insert_mail(row)
            return {"message_id": row["event_id"], "thread": row["thread"], "key": key, "at": row["at"]}
        return w._once("mail", key, do)

    async def find(self, key: str) -> dict | None:
        return self.w._find("mail", key)

    async def inbox(self, since: int = 0) -> list[dict]:
        w = self.w
        w._check_up("mail")
        with w.db.tx():                                     # delayed messages whose time has come get a place in line
            for later in w.db.all("SELECT * FROM mail_later WHERE visible_at <= ? ORDER BY id", w.now()):
                w._insert_mail(json.loads(later["row"]))
                w.db.execute("DELETE FROM mail_later WHERE id=?", later["id"])
        rows = w.db.all("SELECT seq, event_id, from_addr, to_addr, subject, body, thread, at FROM mail "
                        "WHERE direction='in' AND seq > ? ORDER BY seq", since)
        return [{**{k: r[k] for k in ("seq", "event_id", "subject", "body", "thread", "at")},
                 "from": r["from_addr"], "to": r["to_addr"]} for r in rows]


class _Directory:
    def __init__(self, w: LocalWorld):
        self.w = w

    async def search(self, **filters: str) -> list[dict]:
        self.w._check_up("directory")
        out = []
        for c in self.w.db.all("SELECT * FROM companies ORDER BY id"):
            text = filters.get("text", "").lower()
            if any(filters.get(k) and filters[k].lower() not in (c[k] or "").lower() for k in ("sector", "stack", "size")):
                continue
            if text and text not in f"{c['name']} {c['notes']} {c['sector']} {c['stack']}".lower():
                continue
            people = self.w.db.all("SELECT id, name, role, address FROM people WHERE company=? AND listed=1 ORDER BY id",
                                   c["id"])
            out.append({**c, "people": people})
        return out

    async def person(self, person_id: str) -> dict | None:
        self.w._check_up("directory")
        return self.w.db.one("SELECT id, company, name, role, address FROM people WHERE id=? AND listed=1", person_id)


class _Pipeline:
    def __init__(self, w: LocalWorld):
        self.w = w

    async def get(self, person_id: str) -> dict | None:
        self.w._check_up("pipeline")
        return self.w.db.one("SELECT * FROM pipeline WHERE person_id=?", person_id)

    async def set(self, key: str, person_id: str, *, stage: str, note: str = "") -> dict:
        w = self.w

        def do():
            w.db.execute("INSERT INTO pipeline (person_id, stage, note, at) VALUES (?, ?, ?, ?) ON CONFLICT(person_id) "
                         "DO UPDATE SET stage=excluded.stage, note=excluded.note, at=excluded.at",
                         person_id, stage, note, w.now())
            return {"person_id": person_id, "stage": stage, "note": note, "at": w.now()}
        return w._once("pipeline", key, do)


class _Calendar:
    def __init__(self, w: LocalWorld):
        self.w = w

    def _fits(self, start, minutes: int) -> bool:
        av = self.w.owner["availability"]
        return in_windows(start, av["windows"], av["utc_offset"]) and \
            in_windows(start + timedelta(minutes=minutes - 1), av["windows"], av["utc_offset"])

    def _taken(self, start, minutes: int) -> bool:
        end = start + timedelta(minutes=minutes)
        for b in self.w.db.all("SELECT start, minutes FROM bookings"):
            s = parse(b["start"])
            if s < end and start < s + timedelta(minutes=b["minutes"]):
                return True
        return False

    async def free(self, start: str, end: str, minutes: int) -> list[str]:
        self.w._check_up("calendar")
        av, t, stop, out = self.w.owner["availability"], parse(start), parse(end), []
        while len(out) < 20:
            slot = next_window_start(t, av["windows"], av["utc_offset"], minutes)
            if slot is None or slot >= stop:
                break
            if not self._taken(slot, minutes):
                out.append(iso(slot))
            t = slot + timedelta(minutes=15)
        return out

    async def book(self, key: str, *, start: str, minutes: int, attendee: str, title: str) -> dict:
        w = self.w
        prior = w._find("calendar", key)
        if prior:
            return prior
        s = parse(start)
        if s <= w.clock.now():
            raise NotAllowed(f"{start} has passed")
        if not self._fits(s, minutes):
            raise NotAllowed(f"{start} for {minutes} minutes is outside the owner's hours")
        if self._taken(s, minutes):
            raise NotAllowed(f"{start} is already taken")

        def do():
            bid = _id("booking")
            w.db.execute("INSERT INTO bookings (booking_id, key, start, minutes, attendee, title) VALUES (?, ?, ?, ?, ?, ?)",
                         bid, key, iso(s), minutes, attendee, title)
            return {"booking_id": bid, "key": key, "start": iso(s), "minutes": minutes, "attendee": attendee, "title": title}
        return w._once("calendar", key, do)

    async def find(self, key: str) -> dict | None:
        return self.w._find("calendar", key)


class _Approvals:
    def __init__(self, w: LocalWorld):
        self.w = w

    async def request(self, key: str, *, kind: str, payload: dict, summary: str) -> dict:
        w = self.w

        def do():
            w.db.execute("INSERT INTO approvals (key, kind, payload, summary, status, at) VALUES (?, ?, ?, ?, 'pending', ?)",
                         key, kind, json.dumps(payload), summary, w.now())
            return {"key": key, "status": "pending", "at": w.now()}
        return w._once("approvals", key, do)

    async def find(self, key: str) -> dict | None:
        self.w._check_up("approvals")
        row = self.w.db.one("SELECT key, kind, status, at FROM approvals WHERE key=?", key)
        return row

    async def decisions(self, since: int = 0) -> list[dict]:
        self.w._check_up("approvals")
        rows = self.w.db.all("SELECT * FROM decisions WHERE seq > ? ORDER BY seq", since)
        return [{**r, "edited": json.loads(r["edited"]) if r["edited"] else None} for r in rows]


class _Owner:
    def __init__(self, w: LocalWorld):
        self.w = w

    def _out(self, key: str, kind: str, subject: str, text: str) -> dict:
        w = self.w

        def do():
            cur = w.db.execute("INSERT INTO owner_out (key, kind, subject, text, at) VALUES (?, ?, ?, ?, ?)",
                               key, kind, subject, text, w.now())
            return {"key": key, "seq": cur.lastrowid, "at": w.now()}
        return w._once("owner", key, do)

    async def notify(self, key: str, *, subject: str, text: str) -> dict:
        return self._out(key, "notify", subject, text)

    async def ask(self, key: str, *, question: str) -> dict:
        return self._out(key, "ask", "A question for you", question)

    async def events(self, since: int = 0) -> list[dict]:
        self.w._check_up("owner")
        rows = self.w.db.all("SELECT * FROM owner_in WHERE seq > ? ORDER BY seq", since)
        return [{**r, "body": json.loads(r["body"])} for r in rows]
