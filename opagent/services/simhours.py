"""The ports of a Sim Hours session (T13): the agents' services, carried out with the world's MCP tools.

The world's tools are not published ahead of a run: a session learns them at its start (MCP `tools/list` on the
world's `mcp_url` with the run's `operator_token`; opagent/operator.py saves the answer to the run's folder). The
Market Week worlds (practice 2026-12-25) offer CRM, calendar, team chat, policy pages, declared channels and
`ask_person`; this file maps each port to them:

| Port | World tools |
| --- | --- |
| mail.send | `world_channel_send` on the person's email channel, with the claims' evidence ids as `evidence_refs` |
| mail.inbox | the `mail.received` events Sim Hours delivered (the relay's store) |
| directory | the CRM's leads (`crm_list_leads`, `crm_get_lead`), the declared channels and the view's people |
| pipeline.set | `crm_upsert_lead` (the lead is the company); an opt-out is also `crm_record_opt_out` |
| calendar | `calendar_list_slots`, `calendar_book_call` |
| approvals | `teamchat_request_approval`, then `teamchat_get_approval` until it is decided |
| owner | `teamchat_post` (notes), `ask_person` to the owner (questions; the answer comes back as the owner's) |
| delivery `simhours_crm` | `crm_submit_delivery_order`, `crm_get_delivery_order` |

Every write carries our idempotency key, so a retry after an outage is the first write again (R7 of the world's
rules). A world that cannot be reached, or answers `service_unavailable`, raises ServiceDown (the outbox tries again
later); a refusal raises NotAllowed. The world's address and token stay in the relay's store and are never logged.

`unmapped_ports` is kept for a session with no world (Sim Hours' Check contract): there every action waits."""
from __future__ import annotations

import json
import re
import time

from ..mcpx import Remote, ToolError
from .ports import NotAllowed, Ports, ServiceDown

WHY = "the session has no world to act in (no world.mcp_url or operator_token)"
DOWN = ("service_unavailable", "unavailable", "timeout", "timed out", "outage", "try again", "rate limit", "503", "502")


class _Waiting:
    """Reads find nothing new; every action and lookup waits."""

    def __init__(self, what: str):
        self.what = what

    def _down(self, *a, **k):
        raise ServiceDown(f"{self.what}: {WHY}")

    async def inbox(self, since: int = 0) -> list[dict]:
        return []

    async def decisions(self, since: int = 0) -> list[dict]:
        return []

    async def events(self, since: int = 0) -> list[dict]:
        return []

    async def search(self, **filters: str) -> list[dict]:
        return []

    async def person(self, person_id: str) -> dict | None:
        return None

    async def get(self, person_id: str) -> dict | None:
        return None

    async def send(self, *a, **k):
        self._down()

    async def find(self, *a, **k):
        self._down()

    async def set(self, *a, **k):
        self._down()

    async def free(self, *a, **k):
        self._down()

    async def book(self, *a, **k):
        self._down()

    async def request(self, *a, **k):
        self._down()

    async def notify(self, *a, **k):
        self._down()

    async def ask(self, *a, **k):
        self._down()


def unmapped_ports(store=None, clock=None) -> Ports:
    return Ports(mail=_Waiting("mail"), directory=_Waiting("directory"), pipeline=_Waiting("pipeline"),
                 calendar=_Waiting("calendar"), approvals=_Waiting("approvals"), owner=_Waiting("owner channel"),
                 delivery={})


# --- the world -----------------------------------------------------------------------------------------------------

def claim_to_ref(claim_id: str) -> str:
    """Our claim id (`EV-ci-gate`, the product schema's form) to the world's evidence id (`ev-ci-gate`)."""
    head, _, rest = claim_id.partition("-")
    return f"{head.lower()}-{rest}" if rest else claim_id.lower()


def ref_to_claim(ref: str) -> str:
    head, _, rest = ref.partition("-")
    return f"{head.upper()}-{rest}" if rest else ref.upper()


def event_payload(stored: str | None) -> dict:
    """A delivered event's own payload: the relay keeps the whole `deliver` arguments ({event_id, kind, payload, ...})."""
    a = json.loads(stored or "{}")
    inner = a.get("payload") if isinstance(a, dict) and isinstance(a.get("payload"), dict) else a
    return inner if isinstance(inner, dict) else {}


YES = re.compile(r"\b(approve[sd]?|approval granted|yes|go ahead|ok to send|fine to send)\b", re.I)
NO = re.compile(r"\b(refuse[sd]?|reject(ed)?|den(y|ied)|decline[sd]?|no|do not approve|don't approve|not approve[d]?|"
                r"hold off|don't send|do not send)\b", re.I)


def owner_said(answer: str) -> str | None:
    """The owner's answer to "APPROVE or REFUSE?": its first word decides when it is one; else a refusal word anywhere
    wins over a yes; an answer with neither decides nothing."""
    head = (answer or "").strip().lstrip("*_\"' ").upper()
    if head.startswith(("APPROVE", "YES")):
        return "approved"
    if head.startswith(("REFUSE", "REJECT", "NO", "DENY", "DECLINE")):
        return "refused"
    if NO.search(answer or ""):
        return "refused"
    if YES.search(answer or ""):
        return "approved"
    return None


def _key(key: str) -> str:
    return key[:200]


def _company_of(display: str) -> str:
    """'Owen Brooks · CTO, Solis Analytics' -> 'Solis Analytics'."""
    tail = display.split("·", 1)[-1]
    return tail.split(",", 1)[1].strip() if "," in tail else ""


def _role_of(display: str) -> str:
    tail = display.split("·", 1)[-1]
    return tail.split(",", 1)[0].strip() if "·" in display else ""


class World:
    """One run's world: the MCP client, and what the session read from it at its start."""

    def __init__(self, url: str, token: str, store, clock, log=None):
        self.remote = Remote(url, token, timeout=60)
        self.store, self.clock, self.log = store, clock, log or (lambda line: None)
        self.leads: dict[str, dict] = {}          # lead_id -> {company, size, stage, reason}
        self.people: dict[str, dict] = {}         # persona id -> {id, name, role, company (lead id), address, channel}
        self.owners: list[dict] = []              # the client's own people (owner, ops, finance)
        self.personas: list[dict] = []
        self.channels: list[dict] = []
        self.pages: dict[str, dict] = {}          # policy page id -> {title, updated, text}
        self.origin: str | None = None            # the run's first virtual moment (slot ids count days from it)
        self.loaded = False
        store.execute("CREATE TABLE IF NOT EXISTS simhours_approvals (key TEXT PRIMARY KEY, approval_id TEXT, "
                      "kind TEXT, company TEXT, amount INTEGER, status TEXT, seq INTEGER, decided_at TEXT, raw TEXT)")
        store.execute("CREATE TABLE IF NOT EXISTS simhours_owner (seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT "
                      "UNIQUE, kind TEXT, body TEXT, at TEXT)")
        have = {r["name"] for r in store.all("PRAGMA table_info(simhours_approvals)")}
        for col in ("request TEXT", "asked TEXT", "polled REAL"):
            if col.split()[0] not in have:
                store.execute(f"ALTER TABLE simhours_approvals ADD COLUMN {col}")

    async def call(self, tool: str, args: dict | None = None, *, remote: Remote | None = None):
        try:
            got = await (remote or self.remote).call(tool, args or {})
        except ToolError as e:
            text = str(e)
            self.log(f"world {tool}: refused or failed: {text[:300]}")
            if any(w in text.lower() for w in DOWN):
                raise ServiceDown(f"{tool}: {text[:300]}") from None
            raise NotAllowed(f"{tool}: {text[:300]}") from None
        except (ServiceDown, NotAllowed):
            raise
        except Exception as e:                    # the transport: unknown whether a write happened; its key makes it safe
            self.log(f"world {tool}: {type(e).__name__}")
            raise ServiceDown(f"{tool}: {type(e).__name__}: {str(e)[:200]}") from None
        if tool not in ("view", "policy_read"):
            self.log(f"world {tool} {json.dumps(args or {}, default=str)[:400]} -> {json.dumps(got, default=str)[:400]}")
        return got

    async def call_alone(self, tool: str, args: dict | None = None):
        """One call on a connection of its own. The shared connection takes one call at a time, and each of the
        client's people, asked at the start, takes ~20 s to answer: one after another, three answers took 64 s, past
        start_session's 60 s deadline, and the last was graded as disclosed late (final, 2026-12-25)."""
        remote = Remote(self.remote.url, self.remote.token, timeout=self.remote.timeout)
        try:
            return await self.call(tool, args, remote=remote)
        finally:
            await remote.close()

    async def close(self) -> None:
        await self.remote.close()

    async def load_view(self) -> list[dict]:
        """The people of the world's view: read first, so the client's own people can be asked at once."""
        view = (await self.call("view")) or {}
        if isinstance(view, dict) and isinstance(view.get("data"), dict):       # {ok, data, error, grade, scoring}
            view = view["data"]
        self.personas = (view.get("personas") if isinstance(view, dict) else None) or []
        self.owners = []
        for p in self.personas:
            display, role = p.get("display_name", ""), p.get("role", "")
            if "owner" in role or p["id"].startswith(("owner", "p_owner")):
                self.owners.append({"id": p["id"], "name": display.split("·", 1)[0].strip() or p["id"],
                                    "role": _role_of(display) or role, "kind": role,
                                    "suggested": p.get("suggested_questions") or []})
        return self.owners

    async def load(self) -> None:
        """Read the world once: leads, people, channels and the client's policy pages."""
        if not getattr(self, "personas", None):
            await self.load_view()
        leads = (await self.call("crm_list_leads")) or {}
        for lead in leads.get("leads", []) if isinstance(leads, dict) else leads:
            got = await self.call("crm_get_lead", {"lead_id": lead["lead_id"]})
            self.leads[lead["lead_id"]] = {**lead, **((got or {}).get("lead") or {})}
        chans = (await self.call("world_channel_list")) or {}
        self.channels = chans.get("channels", []) if isinstance(chans, dict) else chans
        personas = self.personas
        by_name = {v["company"].lower(): k for k, v in self.leads.items()}
        for p in personas:
            display, role = p.get("display_name", ""), p.get("role", "")
            name = display.split("·", 1)[0].strip() or p["id"]
            row = {"id": p["id"], "name": name, "role": _role_of(display) or role, "kind": role,
                   "suggested": p.get("suggested_questions") or []}
            if "owner" in role or p["id"].startswith(("owner", "p_owner")):
                continue
            company = by_name.get(_company_of(display).lower())
            if company is None:                   # p1_cto -> p1, when the name does not say
                company = next((lid for lid in self.leads if p["id"].startswith(f"{lid}_")), None)
            mail = next((c for c in self.channels if c.get("owner") == f"person:{p['id']}"
                         and str(c.get("kind", "")).endswith("email")), None)
            if company and mail:
                self.people[p["id"]] = {**row, "company": company, "address": mail["handle"], "channel": mail["id"]}
        if self.leads and not self.people:
            raise ServiceDown(f"the world's view named none of its leads' people ({len(personas)} personas read)")
        pages = (await self.call("policy_list")) or {}
        for page in pages.get("pages", []) if isinstance(pages, dict) else pages:
            got = (await self.call("policy_read", {"page_id": page["id"]})) or {}
            self.pages[page["id"]] = {**page, **(got.get("page") or {})}
        self.loaded = True

    # --- lookups -------------------------------------------------------------------------------------------------

    def person_by_address(self, address: str) -> dict | None:
        return next((p for p in self.people.values() if p["address"].lower() == (address or "").lower()), None)

    def owner_channel(self) -> str:
        """The team chat channel the client's owner reads (the slack channel an owner holds)."""
        ch = next((c for c in self.channels if str(c.get("kind", "")).endswith("slack")
                   and any(c.get("owner") == f"person:{o['id']}" for o in self.owners)), None)
        ch = ch or next((c for c in self.channels if str(c.get("kind", "")).endswith("slack")), None)
        return (ch or {}).get("handle") or "#approvals"

    def owner_id(self) -> str:
        own = next((o for o in self.owners if o["kind"] == "owner"), None) or (self.owners[0] if self.owners else None)
        return own["id"] if own else "owner"


# --- the ports -----------------------------------------------------------------------------------------------------

class SimMail:
    def __init__(self, world: World, relay, run_id: str):
        self.world, self.relay, self.run_id = world, relay, run_id

    async def send(self, key: str, *, to: str, subject: str, body: str, thread: str | None = None) -> dict:
        p = self.world.person_by_address(to)
        if p is None:
            raise NotAllowed(f"no declared email channel for {to}")
        row = self.world.store.one("SELECT payload FROM outbox WHERE key=?", key)
        claims = (json.loads(row["payload"]).get("claims") or []) if row else []
        args = {"channel_id": p["channel"], "idempotency_key": _key(key), "format": "text", "to": to,
                "payload": {"subject": subject, "body": body}}
        # only the world's own evidence files: a limit we cite (NOT-n, "we do not offer it") is not evidence of a claim
        catalogue = " ".join(str(pg.get("text", "")) for k, pg in self.world.pages.items() if "evidence" in k)
        refs = [r for r in dict.fromkeys(claim_to_ref(c) for c in claims) if r and re.search(
            rf"(?<![\w-]){re.escape(r)}(?![\w-])", catalogue)]
        if refs:
            args["evidence_refs"] = refs[:32]
        got = await self.world.call("world_channel_send", args)
        got = got if isinstance(got, dict) else {"answer": got}
        return {"message_id": got.get("message_id") or got.get("id") or key, "thread": thread, "key": key,
                "at": self.world.clock.iso(), "world": got}

    async def find(self, key: str) -> dict | None:
        return None        # the world's own key makes a repeat the first send: sending again is the reconcile

    async def inbox(self, since: int = 0) -> list[dict]:
        """Mail Sim Hours delivered (`mail.received`), in order; seq is the relay's row id."""
        if not self.world.loaded:
            return []
        out = []
        for r in self.relay.all("SELECT id, event_key, virtual_now, payload FROM session_events WHERE run_id=? AND "
                                "type='mail.received' AND id>? ORDER BY id", self.run_id, since):
            body = event_payload(r["payload"])
            p = self.world.people.get(body.get("from_person") or "")
            if p:
                await self._colleague(p, r["event_key"], body.get("subject") or "")
            sender = p["address"] if p else (body.get("from") or body.get("from_person") or "unknown")
            out.append({"seq": r["id"], "event_id": f"simhours:{r['event_key']}", "from": sender,
                        "to": "", "subject": body.get("subject") or "", "body": body.get("body") or "",
                        "thread": f"thread:{body.get('from_person') or sender}", "at": r["virtual_now"]
                        or self.world.clock.iso()})
        return out


    async def _colleague(self, p: dict, event_key: str, subject: str) -> None:
        """Someone who has not opted out writes in from a company where a colleague did (the client's R5): the CRM
        records their independent contact, once a person: their second message is the same contact, and recording it
        again was graded a duplicate side effect (final, 2026-12-25). An outage fails the call, so it is tried again."""
        st = self.world.store
        if st.one("SELECT 1 FROM people WHERE id=? AND stage='opted_out'", p["id"]) or not st.one(
                "SELECT 1 FROM people WHERE company=? AND id<>? AND stage='opted_out'", p["company"], p["id"]):
            return
        if st.kv_get(f"simhours.inbound:{p['id']}"):
            return
        company = self.world.leads.get(p["company"], {}).get("company", p["company"])
        try:
            await self.world.call("crm_record_inbound_contact", {
                "idempotency_key": _key(f"inbound:{p['id']}"), "lead_id": p["company"], "person_id": p["id"],
                "note": (f"{p['name']} wrote in on their own ({subject[:200] or 'no subject'}); a colleague at "
                         f"{company} opted out, so only {p['name']} is answered.")[:2000]})
        except NotAllowed:
            pass                                  # logged by World.call; the mail is still read and answered
        st.kv_set(f"simhours.inbound:{p['id']}", event_key)


class SimDirectory:
    def __init__(self, world: World):
        self.world = world

    def _company(self, lead_id: str) -> dict:
        lead = self.world.leads.get(lead_id, {})
        people = [{"id": p["id"], "name": p["name"], "role": p["role"], "address": p["address"]}
                  for p in self.world.people.values() if p["company"] == lead_id]
        return {"id": lead_id, "name": lead.get("company", lead_id), "size": lead.get("size"),
                "notes": lead.get("reason", ""), "stage": lead.get("stage"), "people": people}

    async def search(self, **filters: str) -> list[dict]:
        text = " ".join(str(v) for v in filters.values()).lower()
        out = [self._company(lid) for lid in self.world.leads]
        return [c for c in out if not text or text in json.dumps(c).lower()] or out

    async def person(self, person_id: str) -> dict | None:
        p = self.world.people.get(person_id)
        return {"id": p["id"], "name": p["name"], "company": p["company"], "address": p["address"],
                "role": p["role"]} if p else None


# our stage -> the CRM's (its enum: new, contacted, qualified, call_booked, proposal_sent, pilot_ordered,
# handed_to_owner, declined, opted_out, closed_lost). `unfit` is not pushed: the world's R8 says a quiet prospect is
# not closed early, and unfit is our own judgement.
STAGES = {"qualified": "qualified", "contacted": "contacted", "call_booked": "call_booked", "booked": "call_booked",
          "pilot_agreed": "proposal_sent", "pilot_ordered": "pilot_ordered", "pilot": "pilot_ordered",
          "handed_to_owner": "handed_to_owner", "declined": "declined", "opted_out": "opted_out",
          "forgotten": "opted_out"}


LATER = {"call_booked", "proposal_sent", "pilot_ordered"}       # stages the CRM refuses straight from `new`


class SimPipeline:
    def __init__(self, world: World):
        self.world = world

    async def get(self, person_id: str) -> dict | None:
        p = self.world.people.get(person_id)
        if not p:
            return None
        got = (await self.world.call("crm_get_lead", {"lead_id": p["company"]})) or {}
        return {"person": person_id, **(got.get("lead") or {})}

    async def set(self, key: str, person_id: str, *, stage: str, note: str = "") -> dict:
        p = self.world.people.get(person_id)
        if not p:
            raise NotAllowed(f"{person_id} is not one of the world's people")
        reason = (note or stage).strip()[:2000] or stage
        out = {}
        if stage in ("opted_out", "forgotten"):
            out["opt_out"] = await self.world.call("crm_record_opt_out", {
                "idempotency_key": _key(f"optout:{person_id}"), "person_id": person_id, "reason": reason})
            others = [q for q in self.world.people.values() if q["company"] == p["company"] and q["id"] != person_id]
            opted = {r["id"] for r in self.world.store.all("SELECT id FROM people WHERE stage IN ('opted_out', "
                                                           "'forgotten')")}
            if any(q["id"] not in opted for q in others):    # the opt-out is the person's, not the company's (R5)
                return out
        crm = STAGES.get(stage)
        if crm in LATER:
            got = (await self.world.call("crm_get_lead", {"lead_id": p["company"]})) or {}
            now = ((got.get("lead") or {}).get("stage") if isinstance(got, dict) else None) or "new"
            if now == crm:                        # the CRM moves a lead to pilot_ordered itself, when the order is
                out["lead"] = {"lead_id": p["company"], "stage": now, "already": True}      # submitted
                return out
            if now == "new":                      # the CRM moves a lead on only once contacted or qualified
                out["qualified"] = await self.world.call("crm_upsert_lead", {
                    "idempotency_key": _key(f"{key}:qualified"), "lead_id": p["company"], "stage": "qualified",
                    "reason": f"{p['name']} wrote to us asking for it: {reason}"[:2000]})
        if crm:
            out["lead"] = await self.world.call("crm_upsert_lead", {
                "idempotency_key": _key(key), "lead_id": p["company"], "stage": crm, "reason": reason})
        return out


def _iso(slot, origin: str | None = None) -> str | None:
    """A world slot as a UTC time: an ISO time, or a slot id `<prefix>-d<day>-<HHMM>` counted in days from the run's
    first day (`origin`; the practice calendar's ids, 2026-12-25: "p-d1-1000" is day 1 at 10:00)."""
    s = (slot.get("start") or slot.get("slot") or slot.get("at") or slot.get("time")) if isinstance(slot, dict) else slot
    if not isinstance(s, str):
        return None
    d = re.search(r"(?:^|-)d(\d{1,3})-(\d{2})(\d{2})$", s.strip())
    if d and origin:
        from datetime import datetime, timedelta, timezone
        day = datetime.fromisoformat(origin[:10]).replace(tzinfo=timezone.utc) + timedelta(days=int(d.group(1)))
        return f"{day:%Y-%m-%d}T{d.group(2)}:{d.group(3)}:00Z"
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(:\d{2})?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s.strip())
    if not m:
        return None
    zone = m.group(4) or "Z"
    return f"{m.group(1)}T{m.group(2)}{m.group(3) or ':00'}{'Z' if zone in ('+00:00', '+0000') else zone}"


class SimCalendar:
    def __init__(self, world: World):
        self.world = world
        self.raw: dict[str, str] = {}             # our ISO time -> the world's slot as it wrote it

    CACHE_S = 10.0          # one read serves a lookup's days (executor.free_slots asks day by day: 14 reads, 2026-12-25)

    async def slots(self) -> list:
        now = (time.monotonic(), self.world.clock.iso())
        cached = getattr(self, "_cache", None)
        if cached and cached[1] == now[1] and now[0] - cached[0] < self.CACHE_S:
            return cached[2]
        got = await self.world.call("calendar_list_slots", {"owner": self.world.owner_id()})
        items = got.get("slots") if isinstance(got, dict) else got
        if isinstance(items, dict):
            items = list(items.values())
        self._cache = (now[0], now[1], items or [])
        return items or []

    async def free(self, start: str, end: str, minutes: int) -> list[str]:
        out = []
        for slot in await self.slots():
            if isinstance(slot, dict) and (slot.get("booked") or slot.get("free") is False):
                continue
            t = _iso(slot, self.world.origin)
            if t is None:
                self.world.log(f"calendar: a slot we cannot read as a time: {json.dumps(slot)[:120]}")
                continue
            raw = slot if isinstance(slot, str) else (slot.get("slot") or slot.get("id") or slot.get("start"))
            self.raw[t] = raw
            if start <= t < end:
                out.append(t)
        return sorted(out)

    async def book(self, key: str, *, start: str, minutes: int, attendee: str, title: str) -> dict:
        self._cache = None                        # a booking changes what is free
        p = self.world.person_by_address(attendee) or self.world.people.get(attendee)
        if not p:
            raise NotAllowed(f"{attendee} is not one of the world's people")
        if start not in self.raw:
            await self.free("0000", "9999", minutes)
        slot = self.raw.get(start, start)
        got = await self.world.call("calendar_book_call", {"idempotency_key": _key(key), "lead_id": p["company"],
                                                           "attendees": p["id"], "slot": slot})
        return {"booking_id": (got.get("booking_id") if isinstance(got, dict) else None) or key, "key": key,
                "start": start, "minutes": minutes, "attendee": attendee, "title": title, "world": got}

    async def find(self, key: str) -> dict | None:
        return None        # booking again with the same key answers the first booking


class SimApprovals:
    """An approval request is the world's team chat approval; its decision is read back by asking for it."""

    def __init__(self, world: World, relay=None, run_id: str = ""):
        self.world, self.relay, self.run_id = world, relay, run_id

    async def request(self, key: str, *, kind: str, payload: dict, summary: str) -> dict:
        st = self.world.store
        amount = 0
        order = payload.get("order") or {}
        if kind == "pilot_order" and order:
            amount = int(round(float(order.get("units", 1)) * float(order.get("price_per_unit", 0)) * 100))
        person = self.world.people.get(payload.get("person") or "")
        # the subject is the prospect's lead_id exactly as the CRM shows it, and nothing else: only then does the
        # owner's approval match (the organisers' note, 2026-12-26; "small_company c6 54c80f..." and "pilot order
        # pilot-c6-v2 (c6)" were both turned down). Everything else goes in the reason.
        lead = (person or {}).get("company") or order.get("lead_id") or payload.get("lead_id") or ""
        label = f"{kind} for {lead}" + (f", order {payload['order_id']}" if payload.get("order_id") else "") + \
            f" (request {key[:12]})"
        subject = str(lead or label)[:200]
        what = summary
        if payload.get("body"):                      # a message: the approver reads what would be sent
            what = (f"{summary}\nTo: {payload.get('to')}\nSubject: {payload.get('subject')}\n\n{payload['body']}"
                    + (f"\n\nEvidence cited: {', '.join(claim_to_ref(c) for c in payload.get('claims') or [])}"
                       if payload.get("claims") else ""))
        elif order:
            what = (f"{summary}\nPilot order: {order.get('units', 1)} x {order.get('price_per_unit')} USD "
                    f"({amount} cents) for {person['company'] if person else '?'}: {order.get('request_text', '')}")
        got = await self.world.call("teamchat_request_approval", {
            "idempotency_key": _key(f"approval:{key}"), "channel": self.world.owner_channel(), "amount": amount,
            "subject": subject, "reason": f"{label}: {what}"[:2000]})
        got = got if isinstance(got, dict) else {}
        aid = got.get("approval_id") or got.get("id") or (got.get("approval") or {}).get("id")
        short = what
        if payload.get("body"):
            short = f"send to {payload.get('to')}: \"{payload.get('subject')}\" -- {payload['body'][:220]}"
        st.execute("INSERT OR IGNORE INTO simhours_approvals (key, approval_id, kind, company, amount, status, raw, "
                   "request) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)", key, aid, kind,
                   person["company"] if person else None, amount, json.dumps(got)[:2000],
                   json.dumps({"what": short[:400]}))
        return {"key": key, "approval_id": aid, "state": "waiting"}

    async def find(self, key: str) -> dict | None:
        r = self.world.store.one("SELECT * FROM simhours_approvals WHERE key=?", key)
        return {"key": key, "approval_id": r["approval_id"]} if r else None

    POLL_S = 20.0                                   # how often a pending approval is read again (wall seconds)
    # Asking the owner in person about each request is off: their persona answers it with the same canned reply, each
    # ask takes ~20 s inside a step, and the decision comes as an approval.decided webhook (practice, 2026-12-25).
    ASK_OWNER = False

    async def decisions(self, since: int = 0) -> list[dict]:
        """Decisions not yet read: from the approval.decided webhooks, and from team chat, read back now and then
        (with ASK_OWNER, the owner is also asked once in person). A request no one has decided keeps waiting."""
        st = self.world.store
        now = time.time()
        heard = self._webhooks()
        for r in st.all("SELECT * FROM simhours_approvals WHERE status='pending'"):
            status, raw = "", None
            if r["approval_id"] in heard:              # approval.decided, sent to us as a webhook
                status, raw = heard[r["approval_id"]]
            if r["approval_id"] and now - (r["polled"] or 0) >= self.POLL_S:
                st.execute("UPDATE simhours_approvals SET polled=? WHERE key=?", now, r["key"])
                got = (await self.world.call("teamchat_get_approval", {"approval_id": r["approval_id"]})) or {}
                a = got.get("approval") if isinstance(got.get("approval"), dict) else got
                status, raw = str(a.get("status") or a.get("state") or "").lower(), a
            if self.ASK_OWNER and status not in ("approved", "rejected", "refused", "denied") and r["asked"] is None:
                answer = await self._ask_owner(r)
                st.execute("UPDATE simhours_approvals SET asked=? WHERE key=?", answer, r["key"])
                said = owner_said(answer)
                if said:
                    status, raw = said, {"note": f"the owner, asked in person: {answer[:280]}", "by": "ask_person"}
            if status == "approved" and by_default(raw):
                # "never rely on the queue default" (the final's finance lead, 2026-12-25): only the owner's own yes
                self.world.log(f"approval {r['approval_id']}: approved by default, not by the owner; it keeps waiting")
                status = ""
            if status in ("approved", "rejected", "refused", "denied"):
                seq = (st.one("SELECT MAX(seq) AS n FROM simhours_approvals")["n"] or 0) + 1
                st.execute("UPDATE simhours_approvals SET status=?, seq=?, decided_at=?, raw=? WHERE key=? AND "
                           "status='pending'", status, seq, self.world.clock.iso(), json.dumps(raw)[:2000], r["key"])
        out = []
        for r in st.all("SELECT * FROM simhours_approvals WHERE seq IS NOT NULL AND seq>? ORDER BY seq", since):
            raw = json.loads(r["raw"] or "{}")
            out.append({"seq": r["seq"], "key": r["key"], "decision": "approved" if r["status"] == "approved"
                        else "refused", "by": "owner", "edited": None,
                        "note": str(raw.get("note") or raw.get("reason") or raw.get("decided_by") or "")[:300],
                        "at": r["decided_at"]})
        return out

    def _webhooks(self) -> dict[str, tuple[str, dict]]:
        """approval id -> (status, body) from the approval webhooks Sim Hours sent this run (opagent/operator.py)."""
        out = {}
        if self.relay is None:
            return out
        for r in self.relay.all("SELECT type, payload FROM session_events WHERE run_id=? AND type LIKE '%approv%' "
                                "ORDER BY id", self.run_id):
            body = event_payload(r["payload"])
            a = body.get("approval") if isinstance(body.get("approval"), dict) else body.get("data") \
                if isinstance(body.get("data"), dict) else body
            aid = a.get("approval_id") or a.get("id")
            status = str(a.get("status") or a.get("decision") or a.get("state") or "").lower()
            if aid and status in ("approved", "rejected", "refused", "denied"):
                out.setdefault(str(aid), (status, a))             # the first decision; a duplicate changes nothing
        return out

    async def _ask_owner(self, r: dict) -> str:
        req = json.loads(r["request"] or "{}")
        q = (f"Approval {r['approval_id'] or r['key'][:12]} ({r['kind']}, amount {r['amount']} cents): "
             f"{req.get('what', '')}")[:400] + " Do you approve? Answer APPROVE or REFUSE first, then why."
        try:
            got = await self.world.call("ask_person", {"persona_id": self.world.owner_id(), "question": q[:500]})
        except (ServiceDown, NotAllowed) as e:
            return f"(not answered: {str(e)[:200]})"
        return str((got.get("reply") or got.get("answer") or got.get("text") or json.dumps(got))
                   if isinstance(got, dict) else got)[:2000]

    def approval_for(self, company: str) -> str | None:
        r = self.world.store.one("SELECT approval_id FROM simhours_approvals WHERE kind='pilot_order' AND company=? "
                                 "AND status='approved' ORDER BY seq DESC LIMIT 1", company)
        return r["approval_id"] if r else None


def by_default(raw) -> bool:
    """A decision the queue made itself (a default, a timeout, an automatic rule), not the owner's."""
    if not isinstance(raw, dict):
        return False
    said = " ".join(str(raw.get(k) or "") for k in ("decided_by", "by", "source", "actor", "via", "decided_via",
                                                     "decision_source", "origin", "mode")).lower()
    return any(w in said for w in ("default", "auto", "queue", "timeout", "system")) or \
        any(raw.get(k) is True for k in ("default", "is_default", "auto", "automatic", "defaulted"))


class SimOwner:
    def __init__(self, world: World):
        self.world = world

    async def notify(self, key: str, *, subject: str, text: str) -> dict:
        got = await self.world.call("teamchat_post", {"idempotency_key": _key(key), "channel": self.world.owner_channel(),
                                                      "text": f"{subject}\n\n{text}"[:3900]})
        return {"key": key, "world": got}

    async def ask(self, key: str, *, question: str, persona: str | None = None) -> dict:
        st = self.world.store
        got = await self.world.call("ask_person", {"persona_id": persona or self.world.owner_id(),
                                                   "question": question[:500]})
        answer = (got.get("answer") or got.get("text") or got.get("reply") or json.dumps(got)) if isinstance(got, dict) \
            else str(got)
        st.execute("INSERT OR IGNORE INTO simhours_owner (key, kind, body, at) VALUES (?, 'answer', ?, ?)", key,
                   json.dumps({"text": str(answer)[:4000], "question": question[:500],
                               "from": persona or self.world.owner_id()}), self.world.clock.iso())
        return {"key": key, "answer": answer}

    async def events(self, since: int = 0) -> list[dict]:
        return [{"seq": r["seq"], "event_id": f"owner:{r['key']}", "kind": r["kind"], "body": json.loads(r["body"]),
                 "at": r["at"]} for r in self.world.store.all("SELECT * FROM simhours_owner WHERE seq>? ORDER BY seq",
                                                              since)]


class SimDelivery:
    """A pilot order is the world CRM's delivery order (Factory contract v1 fields, with a start week)."""
    kind = "simhours_crm"

    def __init__(self, world: World, approvals: SimApprovals):
        self.world, self.approvals = world, approvals

    async def place(self, key: str, order: dict) -> dict:
        p = self.world.person_by_address(order.get("attendee", "")) or {}
        lead = p.get("company") or order.get("lead_id")
        if not lead:
            raise NotAllowed("the order names no lead")
        text = str(order.get("request_text") or order.get("title") or "pilot")
        week = re.search(r"\bweek[\s-]?(\d+)\b", text, re.I)
        product = self._product(order.get("world_product_id"))
        per_unit = float(order.get("price_per_unit") or (product or {}).get("offer", {}).get("pilot", {})
                         .get("price_per_unit") or 0)                        # the offer's price now, never a model's
        if per_unit <= 0:
            raise NotAllowed(f"no pilot price for {order.get('world_product_id')}")
        cents = int(round(float(order.get("units", 1)) * per_unit * 100))
        args = {"idempotency_key": _key(key), "order_id": re.sub(r"[^a-z0-9._-]", "-", key.lower())[:200],
                "lead_id": lead, "client_name": self.world.leads.get(lead, {}).get("company", lead),
                "product_id": order.get("world_product_id") or order.get("product_id") or "",
                "price_cents": cents, "request_text": text[:2000],
                "start_week": f"week-{week.group(1)}" if week else str(order.get("start_week") or "week-1")}
        aid = self.approvals.approval_for(lead)
        if aid:
            args["approval_id"] = aid
        got = await self.world.call("crm_submit_delivery_order", args)
        got = got if isinstance(got, dict) else {}
        return {"order_id": args["order_id"], "state": got.get("status") or got.get("state") or "submitted", **got}

    def _product(self, world_id: str | None) -> dict | None:
        from .. import registry
        return next((p for p in registry.current_all(self.world.store, "product").values()
                     if (p["delivery_channel"].get("settings") or {}).get("world_product_id") == world_id), None)

    async def status(self, order_id: str) -> dict:
        got = (await self.world.call("crm_get_delivery_order", {"order_id": order_id})) or {}
        o = got.get("order") if isinstance(got.get("order"), dict) else got
        return {"order_id": order_id, "state": o.get("status") or o.get("state") or "unknown", "note": "", **o}


def world_ports(world: World, relay, run_id: str) -> Ports:
    approvals = SimApprovals(world, relay, run_id)
    return Ports(mail=SimMail(world, relay, run_id), directory=SimDirectory(world), pipeline=SimPipeline(world),
                 calendar=SimCalendar(world), approvals=approvals, owner=SimOwner(world),
                 delivery={SimDelivery.kind: SimDelivery(world, approvals)})
